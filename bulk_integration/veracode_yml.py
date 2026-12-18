from __future__ import annotations

import copy
import random
import re
import sys
import time
from base64 import b64decode, b64encode
from collections.abc import Callable
from typing import Any
from urllib.parse import quote

import requests
import yaml

from .core import _CRLF, INTEGRATION_SOURCE_URL, tprint
from .delivery import put_contents
from .github import repo_exists, repo_is_empty
from .http import _MAX_BACKOFF_SLEEP_SECONDS, _fault_backoff, _session, parse_retry_after, request
from .workflows import _load_yaml

# ---------------------------------------------------------------------------
# Keep each org's own build settings when Bulk writes veracode.yml
# ---------------------------------------------------------------------------
# Settings an org sets for its own environment (Veracode docs, veracode.yml configurations):
# runs_on (default.runs_on, actions.<scan>.build.runs_on: which runners), packager_image and
# predependency_command (actions.<scan>.build: how the build runs), use_custom_workflow (the org's own
# build workflow) and actions.ruby (Ruby/bundler versions). A template that lacks them silently moves
# the org to hosted runners / default builds and breaks its scans, so the org's values are copied into
# the template line by line (comments and quoting kept). The result must parse to the template plus
# exactly those values, without duplicate keys; otherwise nothing is written.
_ORG_SETTING_KEYS = frozenset({"runs_on", "packager_image", "predependency_command", "use_custom_workflow"})


_ORG_SETTING_NODES = frozenset({("actions", "ruby")})


_UPSTREAM_PLACEHOLDERS = frozenset({"WORKFLOW_NAME", "ENTER_WORKFLOW_NAME"})  # old upstream use_custom_workflow values


_RO_KEY_RE = re.compile(r"^(?P<indent>[ ]*)(?P<key>[A-Za-z0-9_\-]+)[ ]*:(?:[ ]|$)")


def _ro_blank(line: str) -> bool:
    s = line.strip()
    return not s or s.startswith("#")


def _ro_indent(line: str) -> int:
    return len(line) - len(line.lstrip(" "))


def _ro_end(lines: list[str], idx: int) -> int:
    """End (exclusive) of the node whose key is on lines[idx]."""
    ind = _ro_indent(lines[idx])
    j = idx + 1
    while j < len(lines):
        ln = lines[j]
        if not _ro_blank(ln):
            li = _ro_indent(ln)
            if li < ind or (li == ind and not ln.lstrip(" ").startswith("- ")):
                break
        j += 1
    # Trailing blank lines and comments at or left of the key belong to the next node; deeper ones
    # (e.g. a shell comment closing a predependency_command block) stay with this one.
    while j > idx + 1 and (not lines[j - 1].strip() or (_ro_blank(lines[j - 1]) and _ro_indent(lines[j - 1]) <= ind)):
        j -= 1
    return j


def _ro_locate(lines: list[str], path: tuple) -> list[tuple[int, int]]:
    """[(key_idx, end)] for the leading keys of path found in lines."""
    found: list[tuple[int, int]] = []
    lo, hi, parent = 0, len(lines), -1
    for key in path:
        child = None
        for j in range(lo, hi):
            if _ro_blank(lines[j]):
                continue
            ind = _ro_indent(lines[j])
            if ind <= parent:
                continue
            if child is None:
                child = ind
            m = _RO_KEY_RE.match(lines[j].rstrip("\r\n"))
            if ind == child and m and m["key"] == key:
                e = _ro_end(lines, j)
                found.append((j, e))
                lo, hi, parent = j + 1, e, ind
                break
        else:
            return found
    return found


def _ro_node_lines(text: str, path: tuple) -> list[str] | None:
    lines = text.splitlines(keepends=True)
    loc = _ro_locate(lines, path)
    if len(loc) != len(path):
        return None
    i, e = loc[-1]
    return [ln.rstrip("\r\n") for ln in lines[i:e]]


def _ro_set_node(text: str, path: tuple, node: list[str]) -> str:
    """Replace (or insert, with any missing parent keys) the node at path."""
    eol = _CRLF if _CRLF in text else "\n"
    lines = text.splitlines(keepends=True)
    if lines and not lines[-1].endswith(("\n", "\r")):
        lines[-1] += eol
    loc = _ro_locate(lines, path)
    shift_from = _ro_indent(node[0])
    keys: list[str] = []
    if len(loc) == len(path):
        i, e = loc[-1]
        at, ind = i, _ro_indent(lines[i])
        del lines[i:e]
    else:
        keys = list(path[len(loc):-1])
        if loc:
            pi, pe = loc[-1]
            kids = [ln for ln in lines[pi + 1:pe] if not _ro_blank(ln)]
            ind = _ro_indent(kids[0]) if kids else _ro_indent(lines[pi]) + 2
            at = pe  # after existing children, so a re-run rebuilds the same order
        else:
            ind, at = 0, len(lines)
    new = []
    for k in keys:
        new.append(" " * ind + k + ":" + eol)
        ind += 2
    new += [" " * ind + ln[shift_from:] + eol if ln.strip() else eol for ln in node]
    lines[at:at] = new
    return "".join(lines)


class _RoStrictLoader(yaml.SafeLoader):
    """SafeLoader that rejects duplicate keys (last-wins would hide a bad edit)."""


def _ro_strict_mapping(loader: yaml.SafeLoader, node: yaml.MappingNode) -> dict:
    loader.flatten_mapping(node)
    seen = set()
    for k, _ in node.value:
        key = loader.construct_object(k, deep=True)
        if key in seen:
            raise yaml.constructor.ConstructorError(None, None, f"duplicate key {key!r}", k.start_mark)
        seen.add(key)
    return loader.construct_mapping(node, deep=True)


_RoStrictLoader.add_constructor(yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, _ro_strict_mapping)


def _ro_load(text: str, strict: bool = False) -> dict | None:
    try:
        d = yaml.load(text, Loader=_RoStrictLoader if strict else yaml.SafeLoader)  # noqa: S506 - SafeLoader subclass
    except yaml.YAMLError:
        return None
    return d if isinstance(d, dict) else ({} if d is None else None)


def _ro_paths(d: Any, prefix: tuple = ()) -> list[tuple]:
    """Paths of the org settings in a parsed veracode.yml (upstream placeholders excluded)."""
    out: list[tuple] = []
    if isinstance(d, dict):
        for k, v in d.items():
            p = prefix + (k,)
            if k in _ORG_SETTING_KEYS or p in _ORG_SETTING_NODES:
                if not (isinstance(v, str) and v.strip() in _UPSTREAM_PLACEHOLDERS):
                    out.append(p)
            else:
                out += _ro_paths(v, p)
    return out


_RO_MISSING = object()


def _ro_get(d: Any, path: tuple) -> Any:
    for k in path:
        if not isinstance(d, dict) or k not in d:
            return _RO_MISSING
        d = d[k]
    return d


def keep_org_settings(current_text: str | None, new_text: str) -> tuple[str, list[str], str]:
    """new_text with the org's own settings from current_text carried over: (text, ["path=value", ...], problem).

    problem is "" or "org_settings_not_kept" (they couldn't be carried over safely: write nothing).
    """
    if current_text is None:
        return new_text, [], ""
    src = current_text.replace(_CRLF, "\n")
    cur, new = _ro_load(src), _ro_load(new_text)
    if cur is None:  # unreadable org file: only safe to replace when it holds none of these settings
        return new_text, [], ("org_settings_not_kept" if any(k in src for k in _ORG_SETTING_KEYS | {"ruby"}) else "")
    if new is None:
        return new_text, [], "org_settings_not_kept"
    text, want, kept = new_text, copy.deepcopy(new), []
    for path in _ro_paths(cur):
        value = _ro_get(cur, path)
        if _ro_get(new, path) == value:
            continue
        node = _ro_node_lines(src, path)
        if node is None:
            return new_text, [], "org_settings_not_kept"
        text = _ro_set_node(text, path, node)
        d = want
        for k in path[:-1]:
            if not isinstance(d.get(k), dict):
                d[k] = {}
            d = d[k]
        d[path[-1]] = value
        shown = " ".join(str(value).split())
        kept.append(f"{'.'.join(map(str, path))}={shown[:60] + '...' if len(shown) > 60 else shown}")
    if kept and (_ro_load(text) != want or _ro_load(text, strict=True) != want):
        return new_text, [], "org_settings_not_kept"
    return text, kept, ""


def _put_veracode_yml_with_backup(
    api_base: str,
    org: str,
    repo: str,
    token: str,
    yml_content: str,
    update_message: str = "Update veracode.yml with new configuration",
    preread: requests.Response | None = None,
    log: Callable[[str], None] | None = None,
) -> tuple[bool, str]:
    """`preread`: reuse an existing GET of this same URL at ref=main (its sha is
    used for the update). Only valid if no write happened in between.

    The template is parsed first and never written unless it is a YAML
    mapping (`invalid_yaml`). Nothing is written when veracode.yml already has
    the template's content (`already_current`). The customer's original is
    copied to default-veracode.yml only when no backup exists yet, so re-runs
    never replace it with an earlier Bulk template; if that backup cannot be
    written (or its existence checked) veracode.yml is left untouched and
    `backup_failed:<status>` is returned.
    The org's own settings in its current file (runs_on, packager_image, predependency_command,
    use_custom_workflow, actions.ruby) are kept (keep_org_settings); when that can't be done
    safely nothing is written and `org_settings_not_kept` is returned.
    """
    ok_yaml, parsed = _load_yaml(yml_content)
    if not ok_yaml or not isinstance(parsed, dict):
        return False, "invalid_yaml"
    veracode_url = f"{api_base}/repos/{org}/{repo}/contents/veracode.yml"
    default_veracode_url = f"{api_base}/repos/{org}/{repo}/contents/default-veracode.yml"

    r = preread if preread is not None else request("GET", veracode_url, token, params={"ref": "main"})
    if r.status_code == 200:
        original_data = r.json()
        original_sha = original_data.get("sha")
        original_content_b64 = original_data.get("content", "")
        try:
            original_text = b64decode(original_content_b64).decode("utf-8")
        except (ValueError, UnicodeDecodeError):
            original_text = None
        kept_settings: list[str] = []
        problem = "org_settings_not_kept" if original_text is None else ""  # unreadable: settings unknown
        if not problem:
            yml_content, kept_settings, problem = keep_org_settings(original_text, yml_content)
        if problem:
            if log:
                log(f"  [{org}] veracode.yml NOT updated: its own settings (runners/build) could not be kept "
                    "in the new file safely - update it by hand")
            return False, problem
        if original_text.replace(_CRLF, "\n") == yml_content.replace(_CRLF, "\n"):
            return True, "already_current"

        r_default = request("GET", default_veracode_url, token, params={"ref": "main"})
        if r_default.status_code == 404:
            r_backup = put_contents(default_veracode_url, token, {
                "message": "Preserve current veracode.yml as default-veracode.yml before update",
                "content": original_content_b64,
                "branch": "main",
            })
            if r_backup.status_code not in (200, 201):
                return False, f"backup_failed:{r_backup.status_code}"
        elif r_default.status_code != 200:
            return False, f"backup_failed:{r_default.status_code}"

        r_put = put_contents(veracode_url, token, {
            "message": update_message,
            "content": b64encode(yml_content.encode("utf-8")).decode("utf-8"),
            "branch": "main",
            "sha": original_sha,
        })
        if r_put.status_code not in (200, 201):
            return False, f"put_failed:{r_put.status_code}"
        if kept_settings and log:
            log(f"  [{org}] veracode.yml: kept the org's settings: {'; '.join(kept_settings)}")
        return True, "updated_with_backup"

    if r.status_code == 404:
        r_put = put_contents(veracode_url, token, {
            "message": "Add veracode.yml configuration",
            "content": b64encode(yml_content.encode("utf-8")).decode("utf-8"),
            "branch": "main",
        })
        return (True, "created") if r_put.status_code in (200, 201) else (False, f"put_failed:{r_put.status_code}")

    return False, f"get_failed:{r.status_code}"


UPSTREAM_REPO_SLUG = INTEGRATION_SOURCE_URL.removeprefix("https://github.com/").removesuffix(".git")


_UPSTREAM_REF_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9._/-]*$")


def resolve_upstream_ref(ref: str | None) -> str | None:
    """Ref to fetch upstream files from: the given branch/tag, or (None/'latest')
    the latest release tag of the upstream integration repo. None on error."""
    if ref and ref != "latest":
        if not _UPSTREAM_REF_RE.match(ref) or ".." in ref:
            print(f"  [ERROR] Invalid --upstream-ref {ref!r}", file=sys.stderr)
            return None
        return ref
    url = f"https://api.github.com/repos/{UPSTREAM_REPO_SLUG}/releases/latest"
    try:
        r = _session().get(url, timeout=30, headers={"Accept": "application/vnd.github+json"})
        tag = r.json().get("tag_name") if r.status_code == 200 else None
    except (requests.exceptions.RequestException, ValueError, AttributeError):
        tag = None
    if not isinstance(tag, str) or not _UPSTREAM_REF_RE.match(tag):
        print(f"  [ERROR] Could not determine the latest release of {UPSTREAM_REPO_SLUG}. "
              f"Pass --upstream-ref TAG (or 'main').", file=sys.stderr)
        return None
    return tag


def fetch_upstream_veracode_yml(ref: str = "main") -> str | None:
    url = f"https://raw.githubusercontent.com/{UPSTREAM_REPO_SLUG}/{quote(ref, safe='/')}/veracode.yml"
    # Different host, own budget: not routed through the GitHub limiter.
    for attempt in range(3):
        try:
            r = _session().get(url, timeout=30)
            if r.status_code == 200:
                return r.text
            if r.status_code == 429:
                wait = parse_retry_after(r.headers)
                print(f"  [WARNING] Upstream rate limited (429), waiting {wait}s, attempt {attempt + 1}/3", file=sys.stderr)
                if attempt < 2:
                    time.sleep(min(wait, _MAX_BACKOFF_SLEEP_SECONDS) + random.uniform(0, 2))
                continue
            if r.status_code < 500:
                print(f"  [ERROR] Failed to fetch upstream veracode.yml: HTTP {r.status_code}", file=sys.stderr)
                return None
            print(f"  [WARNING] Upstream returned {r.status_code}, attempt {attempt + 1}/3", file=sys.stderr)
            if attempt < 2:
                time.sleep(_fault_backoff(attempt))
        except requests.exceptions.RequestException as exc:
            print(f"  [WARNING] Network error fetching upstream veracode.yml: {exc}, attempt {attempt + 1}/3", file=sys.stderr)
            if attempt < 2:
                time.sleep(_fault_backoff(attempt))
    print("  [ERROR] Failed to fetch upstream veracode.yml after 3 attempts", file=sys.stderr)
    return None


def inject_veracode_yml(
    api_base: str, org: str, repo: str, token: str, yml_content: str | None,
    log: Callable[[str], None] = tprint,
) -> tuple[bool, str]:
    if yml_content is None:
        log(f"  [{org}] Warning: veracode.yml not found next to script, skipping injection")
        return False, "template_not_found"
    return _put_veracode_yml_with_backup(
        api_base, org, repo, token, yml_content,
        update_message="Update Veracode workflow configuration with custom settings",
        log=log,
    )


def update_veracode_yml_in_repo(
    api_base: str,
    org: str,
    repo: str,
    token: str,
    yml_content: str,
    repo_is_known_present: bool = False,
    log: Callable[[str], None] = tprint,
) -> tuple[bool, str]:
    if not repo_is_known_present:
        if not repo_exists(api_base, org, repo, token):
            log(f"  [{org}] Skipping veracode.yml update - repo '{repo}' not found")
            return False, "repo_not_found"
        if repo_is_empty(api_base, org, repo, token):
            log(f"  [{org}] Skipping veracode.yml update - repo '{repo}' is empty (not yet imported)")
            return False, "repo_empty"
    return _put_veracode_yml_with_backup(api_base, org, repo, token, yml_content, log=log)
