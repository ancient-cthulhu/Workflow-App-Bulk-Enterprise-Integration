from __future__ import annotations

import difflib
import hashlib
import json
import re
import threading
import time
from base64 import b64decode
from collections.abc import Callable
from typing import Any

import requests

from .core import _LF, INTEGRATION_REPO_NAME, tprint
from .http import _DRY_RUN, _dry_response, request

# ---------------------------------------------------------------------------
# veracode.yml helpers
# ---------------------------------------------------------------------------

PR_BRANCH = "veracode-bulk-integration"


_CONTENTS_URL_RE = re.compile(r"^(?P<base>.+)/repos/(?P<org>[^/]+)/(?P<repo>[^/]+)/contents/(?P<path>.+)$")


_pr_lock = threading.Lock()


_pr_branch_ready: set[str] = set()  # org/repo branches prepared this run (never reset twice)


_pr_writes: dict[str, dict[str, str]] = {}  # org/repo -> {path: blob sha committed to PR_BRANCH this run}


_dry_writes: dict[str, dict[str, dict[str, str]]] = {}  # org/repo -> {path: {message, before, after, diff}}


_plan: dict[str, Any] | None = None  # --plan: the reviewed dry run; file writes must match it exactly


_plan_results: list[list[str]] = []  # [org, file, result] in a --plan run


_new_repos: set[str] = set()  # orgs whose veracode repo this run created and imported


def mark_new_repo(org: str) -> None:
    with _pr_lock:
        _new_repos.add(org)


PLAN_VERSION = 1


def set_plan(plan: dict[str, Any] | None) -> None:
    global _plan
    _plan = plan


pr_fallback_rows: list[list[str]] = []  # [org, repo, file, pr_url_or_note]


def _pr_required(r: requests.Response) -> bool:
    """main rejects direct commits (branch protection or ruleset)."""
    if r.status_code not in (403, 409, 422):
        return False
    text = (r.text or "").lower()
    return any(k in text for k in ("pull request", "protected branch", "repository rule", "rule violation"))


def _blob_sha(data: bytes) -> str:
    return hashlib.sha1(b"blob %d" % len(data) + bytes(1) + data, usedforsecurity=False).hexdigest()


def _payload_shas(payload: dict[str, Any]) -> tuple[str, str]:
    """(blob sha the write replaces, blob sha it writes) for a contents API PUT."""
    return str(payload.get("sha") or ""), _blob_sha(b64decode(payload.get("content") or ""))


def _diff_lines(text: str) -> list[str]:
    return [line if line.endswith(_LF) else line + _LF for line in text.splitlines(keepends=True)]


def _record_dry_write(m: re.Match[str], url: str, token: str, payload: dict[str, Any]) -> None:
    before, after = _payload_shas(payload)
    old = ""
    if before:
        cur = request("GET", url, token, params={"ref": payload.get("branch") or "main"})
        if cur.status_code == 200:
            old = b64decode((cur.json() or {}).get("content") or "").decode("utf-8", "replace")
    new = b64decode(payload.get("content") or "").decode("utf-8", "replace")
    diff = "".join(difflib.unified_diff(_diff_lines(old), _diff_lines(new), f"a/{m['path']}", f"b/{m['path']}"))
    with _pr_lock:
        _dry_writes.setdefault(f"{m['org']}/{m['repo']}", {})[m["path"]] = {
            "message": str(payload.get("message") or ""), "before": before, "after": after, "diff": diff}


def _refused_response(reason: str) -> requests.Response:
    r = requests.Response()
    r.status_code = 412
    r._content = json.dumps({"message": f"--plan: {reason}"}).encode()
    r.encoding = "utf-8"
    return r


def put_contents(url: str, token: str, payload: dict[str, Any],
                 log: Callable[[str], None] = tprint) -> requests.Response:
    """PUT a file on main (or Bulk's PR when main requires one). A dry run records the change and sends
    nothing; with --plan only a change the reviewed dry run listed, byte for byte, is sent."""
    m = _CONTENTS_URL_RE.match(url)
    if _DRY_RUN.is_set():
        if m:
            _record_dry_write(m, url, token, payload)
        return _dry_response()
    if _plan is None or not m:
        return _put_contents_live(url, token, payload, log)
    org, path = m["org"], m["path"]
    before, after = _payload_shas(payload)
    planned = None
    if m["repo"] == INTEGRATION_REPO_NAME:
        planned = ((_plan["orgs"].get(org) or {}).get("files") or {}).get(path)
    if planned is None and org in _new_repos and "repo" in ((_plan["orgs"].get(org) or {}).get("steps") or []):
        r = _put_contents_live(url, token, payload, log)
        with _pr_lock:
            _plan_results.append([org, path, "made (new repo)" if r.status_code in (200, 201)
                                  else f"failed: HTTP {r.status_code}"])
        return r
    if planned is None:
        reason = "the dry run did not list this change"
    elif planned.get("before") != before:
        reason = "the file changed after the dry run"
    elif planned.get("after") != after:
        reason = "the new content is not what the dry run showed"
    else:
        r = _put_contents_live(url, token, payload, log)
        with _pr_lock:
            _plan_results.append([org, path, "made" if r.status_code in (200, 201) else f"failed: HTTP {r.status_code}"])
        return r
    with _pr_lock:
        _plan_results.append([org, path, f"not made: {reason}"])
    log(f"  [{org}] {path}: not changed, {reason}; run the dry run again to review it")
    return _refused_response(reason)


def _put_contents_live(url: str, token: str, payload: dict[str, Any],
                       log: Callable[[str], None] = tprint) -> requests.Response:
    """PUT a file on main; when main requires PRs, commit it to PR_BRANCH and open
    (or reuse) one PR into main for the org instead."""
    r = request("PUT", url, token, json=payload)
    if not _pr_required(r):
        return r
    m = _CONTENTS_URL_RE.match(url)
    if not m:
        return r
    base, org, repo, path = m["base"], m["org"], m["repo"], m["path"]
    rp = f"{base}/repos/{org}/{repo}"
    key = f"{org}/{repo}"
    pulls = request("GET", f"{rp}/pulls", token, params={"head": f"{org}:{PR_BRANCH}", "base": "main", "state": "open"})
    open_pr = pulls.json()[0] if pulls.status_code == 200 and pulls.json() else None
    with _pr_lock:
        ready = key in _pr_branch_ready
        _pr_branch_ready.add(key)
    if not ready:
        main_ref = request("GET", f"{rp}/git/ref/heads/main", token)
        if main_ref.status_code != 200:
            return r
        main_sha = main_ref.json()["object"]["sha"]
        branch = request("GET", f"{rp}/git/ref/heads/{PR_BRANCH}", token)
        if branch.status_code == 404:
            made = request("POST", f"{rp}/git/refs", token, json={"ref": f"refs/heads/{PR_BRANCH}", "sha": main_sha})
            if made.status_code not in (200, 201):
                return made
        elif not open_pr:  # leftover bot branch with no open PR: restart it from main
            request("PATCH", f"{rp}/git/refs/heads/{PR_BRANCH}", token, json={"sha": main_sha, "force": True})

    current = request("GET", url, token, params={"ref": PR_BRANCH})
    body = {**payload, "branch": PR_BRANCH}
    body.pop("sha", None)
    if current.status_code == 200:
        if current.json().get("content", "").replace("\n", "") == payload.get("content", "").replace("\n", ""):
            r_put = current  # already on the branch (re-run)
        else:
            body["sha"] = current.json().get("sha")
            r_put = request("PUT", url, token, json=body)
    else:
        r_put = request("PUT", url, token, json=body)
    if r_put.status_code not in (200, 201):
        log(f"  [{org}] {path}: main requires a PR and commit to '{PR_BRANCH}' failed: HTTP {r_put.status_code}")
        return r_put
    try:
        put_body = r_put.json() or {}
    except ValueError:
        put_body = {}
    content = put_body.get("content") if isinstance(put_body, dict) else None
    blob = str((content.get("sha") if isinstance(content, dict)
                else put_body.get("sha") if isinstance(put_body, dict) else "") or "")
    with _pr_lock:
        _pr_writes.setdefault(key, {})[path] = blob

    if open_pr:
        note = open_pr.get("html_url", "")
    else:
        made = request("POST", f"{rp}/pulls", token, json={
            "title": "Veracode integration update",
            "head": PR_BRANCH,
            "base": "main",
            "body": "Opened by Workflow-App-Bulk-Enterprise-Integration because `main` requires pull requests. "
                    "Merge to apply the Veracode workflow, teams and veracode.yml changes.",
        })
        if made.status_code in (200, 201):
            note = made.json().get("html_url", "")
        elif made.status_code == 422 and "already exists" in made.text.lower():
            again = request("GET", f"{rp}/pulls", token,
                            params={"head": f"{org}:{PR_BRANCH}", "base": "main", "state": "open"})
            note = again.json()[0].get("html_url", "") if again.status_code == 200 and again.json() else ""
        else:
            note = (f"branch '{PR_BRANCH}' only, PR not opened (HTTP {made.status_code}; "
                    f"App needs Pull requests: Read and write)")
    log(f"  [{org}] {path}: main requires a PR - committed to '{PR_BRANCH}': {note}")
    with _pr_lock:
        pr_fallback_rows.append([org, repo, path, note])
    return r_put


# ---------------------------------------------------------------------------
# Branch rules on the veracode repo's main: what stops Bulk merging its own PR,
# --add-app-bypass, and the merge itself
# ---------------------------------------------------------------------------
# Rule types that hold a PR back. "Changes must be made through a pull request" alone (0 approvals) does not:
# Bulk opens its PR and merges it. GitHub lets a bypass actor ("For pull requests only") merge past all of these.
_RULE_NEEDS = {
    "required_status_checks": "status checks",
    "merge_queue": "a merge queue",
    "required_deployments": "deployments",
    "code_scanning": "code scanning results",
    "workflows": "required workflows",
    "update": "restricted updates",
}


_CAN_BYPASS = ("always", "pull_requests_only", "exempt")


_RULE_SOURCES = {"Organization": "org", "Repository": "repo", "Enterprise": "enterprise"}


def _pr_rule_needs(params: dict[str, Any]) -> list[str]:
    needs = []
    n = int(params.get("required_approving_review_count") or 0)
    if n:
        needs.append(f"{n} approving review{'s' if n != 1 else ''}")
    if params.get("require_code_owner_review"):
        needs.append("code owner review")
    if params.get("require_last_push_approval") and not n:
        needs.append("approval of the last push")
    return needs


def check_merge_rules(api_base: str, org: str, repo: str, token: str, app_slug: str | None = None) -> dict[str, Any]:
    """Rules on main that hold back a PR Bulk opens. status: none (no PR needed), pr_merge (a PR is needed and
    Bulk can merge it), blocked (rules list what is missing), repo_not_found, error."""
    rp = f"{api_base}/repos/{org}/{repo}"
    r = request("GET", f"{rp}/rules/branches/main", token, params={"per_page": 100})
    if r.status_code == 404:
        return {"status": "repo_not_found", "rules": []}
    if r.status_code != 200:
        return {"status": "error", "rules": [], "error": f"rules for main: HTTP {r.status_code}"}
    found: dict[Any, dict[str, Any]] = {}
    listed = r.json()
    for rule in listed if isinstance(listed, list) else []:
        rid = rule.get("ruleset_id")
        e = found.setdefault(rid, {"source": _RULE_SOURCES.get(rule.get("ruleset_source_type") or "", "repo"),
                                   "id": rid, "name": f"#{rid}", "pr_required": False, "needs": []})
        kind = rule.get("type")
        if kind == "pull_request":
            e["pr_required"] = True
            e["needs"] += _pr_rule_needs(rule.get("parameters") or {})
        elif kind in _RULE_NEEDS:
            e["needs"].append(_RULE_NEEDS[kind])
    rules: list[dict[str, Any]] = []
    for e in found.values():
        if not e["pr_required"] and not e["needs"]:
            continue
        e["bypass"] = None
        rs = request("GET", f"{rp}/rulesets/{e['id']}", token)
        if rs.status_code == 200:
            e["name"] = str(rs.json().get("name") or e["name"])
            e["bypass"] = rs.json().get("current_user_can_bypass")
        e["blocks_merge"] = bool(e["needs"]) and e["bypass"] not in _CAN_BYPASS
        rules.append(e)

    cp = request("GET", f"{rp}/branches/main/protection", token)
    if cp.status_code == 200:
        prot = cp.json() or {}
        e = {"source": "classic", "id": None, "name": "branch protection", "pr_required": False, "needs": [],
             "bypass": None}
        reviews = prot.get("required_pull_request_reviews")
        if reviews:
            e["pr_required"] = True
            allowed = [a.get("slug") for a in (reviews.get("bypass_pull_request_allowances") or {}).get("apps") or []]
            e["bypass"] = "pull_requests_only" if app_slug and app_slug in allowed else None
            if not e["bypass"]:
                e["needs"] += _pr_rule_needs(reviews)
        checks = prot.get("required_status_checks") or {}
        if checks.get("contexts") or checks.get("checks"):
            e["needs"].append("status checks")
        restrictions = prot.get("restrictions")
        if restrictions and app_slug and app_slug not in [a.get("slug") for a in restrictions.get("apps") or []]:
            e["needs"].append("push restrictions")
        if e["pr_required"] or e["needs"]:
            e["blocks_merge"] = bool(e["needs"])
            rules.append(e)
    elif cp.status_code not in (404,):
        rules.append({"source": "classic", "id": None, "name": "branch protection", "pr_required": False,
                      "needs": [], "bypass": None, "blocks_merge": False, "unread": f"HTTP {cp.status_code}"})

    if any(x.get("blocks_merge") for x in rules):
        status = "blocked"
    elif any(x["pr_required"] or x["needs"] for x in rules):
        status = "pr_merge"
    else:
        status = "none"
    return {"status": status, "rules": rules}


def merge_rules_summary(check: dict[str, Any]) -> str:
    """One line per blocking rule, e.g. "org ruleset 'Protect main' needs 1 approving review, status checks"."""
    parts = []
    for e in check.get("rules") or []:
        if e.get("blocks_merge"):
            where = "classic branch protection" if e["source"] == "classic" else f"{e['source']} ruleset '{e['name']}'"
            parts.append(f"{where} needs {', '.join(e['needs'])}")
    return "; ".join(parts)


def _org_ruleset_other_repos(api_base: str, org: str, repo: str, token: str, conditions: dict[str, Any]) -> str:
    """'' when an org ruleset applies to `repo` alone, else what else it covers. Anything not recognised counts as
    covering other repos."""
    names = conditions.get("repository_name")
    ids = conditions.get("repository_id")
    if conditions.get("repository_property"):
        return "repos picked by custom property"
    if names is not None and ids is None:
        include = [str(n) for n in names.get("include") or []]
        return "" if [n.lower() for n in include] == [repo.lower()] else f"repos matching {', '.join(include) or '(none)'}"
    if ids is not None and names is None:
        wanted = list(ids.get("repository_ids") or [])
        me = request("GET", f"{api_base}/repos/{org}/{repo}", token)
        repo_id = me.json().get("id") if me.status_code == 200 else None
        if repo_id is None:
            return f"repo ids {wanted} (could not read the {repo} repo's id)"
        others = [i for i in wanted if i != repo_id]
        return f"{len(others)} other repo(s) by id" if others or not wanted else ""
    return "repo conditions Bulk does not recognise"


def add_app_bypass(
    api_base: str, org: str, repo: str, token: str, check: dict[str, Any], app_id: int, app_slug: str,
    log: Callable[[str], None] = tprint,
) -> list[dict[str, Any]]:
    """Add the GitHub App to the bypass list ("For pull requests only") of each rule that blocks Bulk's PR.
    Only adds the App: every other bypass entry and rule setting stays as it is. Only rules that apply to the
    veracode repo alone are changed: its own rulesets, its branch protection, and org rulesets that target it and
    nothing else. Returns one change per rule, with the bypass list from before the change."""
    if repo != INTEGRATION_REPO_NAME:
        raise ValueError(f"--add-app-bypass changes rules only for the {INTEGRATION_REPO_NAME} repo, not {repo}")
    ours = {"actor_id": app_id, "actor_type": "Integration", "bypass_mode": "pull_request"}
    changes: list[dict[str, Any]] = []
    for e in check.get("rules") or []:
        if not e.get("blocks_merge"):
            continue
        change: dict[str, Any] = {"source": e["source"], "id": e["id"], "name": e["name"]}
        changes.append(change)
        if e["source"] == "enterprise":
            change["action"] = "not_changed:enterprise_ruleset"
            log(f"  [{org}] enterprise ruleset '{e['name']}' blocks Bulk's PR: an enterprise owner must add the "
                f"App to its bypass list")
            continue
        if e["source"] == "classic":
            change.update(_classic_bypass(api_base, org, repo, token, app_slug, e, log))
            continue
        url = (f"{api_base}/orgs/{org}/rulesets/{e['id']}" if e["source"] == "org"
               else f"{api_base}/repos/{org}/{repo}/rulesets/{e['id']}")
        got = request("GET", url, token)
        if got.status_code != 200 or "bypass_actors" not in (got.json() or {}):
            need = "Organization" if e["source"] == "org" else "Repository"
            change["action"] = f"failed:read HTTP {got.status_code}"
            change["error"] = f"can't read the ruleset (the App needs {need} administration: write)"
            log(f"  [{org}] {e['source']} ruleset '{e['name']}': {change['error']}")
            continue
        if e["source"] == "org":
            other = _org_ruleset_other_repos(api_base, org, repo, token, got.json().get("conditions") or {})
            if other:
                change["action"] = "not_changed:covers_other_repos"
                change["detail"] = other
                log(f"  [{org}] org ruleset '{e['name']}' also applies to {other}: not changed (its bypass list "
                    f"would apply to those repos too). An org admin can exclude {repo} from it and give {repo} a "
                    f"ruleset of its own.")
                continue
        before = got.json().get("bypass_actors") or []
        change["bypass_before"] = before
        if any(a.get("actor_type") == "Integration" and a.get("actor_id") == app_id for a in before):
            change["action"] = "already_listed"
            continue
        if _DRY_RUN.is_set():
            change["action"] = "would_add_bypass"
            log(f"  [{org}] {e['source']} ruleset '{e['name']}': would add the App to the bypass list "
                f"(for pull requests only)")
            continue
        put = request("PUT", url, token, json={"bypass_actors": before + [ours]})
        after = (put.json() or {}).get("bypass_actors") or [] if put.status_code == 200 else []
        if put.status_code == 200 and any(a.get("actor_type") == "Integration" and a.get("actor_id") == app_id
                                          for a in after):
            change["action"] = "bypass_added"
            log(f"  [{org}] {e['source']} ruleset '{e['name']}': added the App to the bypass list "
                f"(for pull requests only)")
        else:
            change["action"] = f"failed:HTTP {put.status_code}"
            change["error"] = (put.text or "")[:200]
            log(f"  [{org}] {e['source']} ruleset '{e['name']}': adding the App to the bypass list failed: "
                f"HTTP {put.status_code}")
    return changes


def _classic_bypass(
    api_base: str, org: str, repo: str, token: str, app_slug: str, e: dict[str, Any], log: Callable[[str], None],
) -> dict[str, Any]:
    """Classic branch protection: the App is added to "Allow specified actors to bypass required pull requests"
    and to the push restrictions. Required status checks have no bypass for Apps there; they stay."""
    base = f"{api_base}/repos/{org}/{repo}/branches/main/protection"
    done: list[str] = []
    out: dict[str, Any] = {}
    prot = request("GET", base, token)
    if prot.status_code != 200:
        return {"action": f"failed:read HTTP {prot.status_code}",
                "error": "can't read branch protection (the App needs Repository administration: write)"}
    reviews = (prot.json() or {}).get("required_pull_request_reviews")
    if reviews:
        allow = reviews.get("bypass_pull_request_allowances") or {}
        before = {"users": [u.get("login") for u in allow.get("users") or []],
                  "teams": [t.get("slug") for t in allow.get("teams") or []],
                  "apps": [a.get("slug") for a in allow.get("apps") or []]}
        out["bypass_before"] = before
        if app_slug not in before["apps"]:
            if not _DRY_RUN.is_set():
                r = request("PATCH", f"{base}/required_pull_request_reviews", token,
                            json={"bypass_pull_request_allowances": {**before, "apps": before["apps"] + [app_slug]}})
                if r.status_code != 200:
                    return {**out, "action": f"failed:HTTP {r.status_code}", "error": (r.text or "")[:200]}
            done.append("pull request bypass")
    restrictions = (prot.json() or {}).get("restrictions")
    if restrictions and app_slug not in [a.get("slug") for a in restrictions.get("apps") or []]:
        if not _DRY_RUN.is_set():
            r = request("POST", f"{base}/restrictions/apps", token, json={"apps": [app_slug]})
            if r.status_code != 200:
                return {**out, "action": f"failed:restrictions HTTP {r.status_code}", "error": (r.text or "")[:200]}
        done.append("push restrictions")
    if "status checks" in e.get("needs", []):
        out["note"] = "required status checks in classic branch protection have no App bypass; not changed"
        log(f"  [{org}] classic branch protection requires status checks: Apps can't bypass them there - "
            f"an admin has to merge, or move the rule to a ruleset")
    if done:
        log(f"  [{org}] classic branch protection: {'would add' if _DRY_RUN.is_set() else 'added'} the App "
            f"({', '.join(done)})")
    out["action"] = ("would_add_bypass" if _DRY_RUN.is_set() else "bypass_added") if done else "not_changed"
    return out


def note_pr_merge(org: str, merged: dict[str, Any]) -> None:
    """pr_fallbacks.csv: drop the veracode repo's rows once Bulk merged its PR, or add why it didn't.
    Rows for other repos stay as they are."""
    with _pr_lock:
        if merged.get("action") == "merged":
            pr_fallback_rows[:] = [r for r in pr_fallback_rows if (r[0], r[1]) != (org, INTEGRATION_REPO_NAME)]
        elif merged.get("action") == "not_merged":
            for r in pr_fallback_rows:
                if (r[0], r[1]) == (org, INTEGRATION_REPO_NAME):
                    r[3] = f"{r[3]} (not merged: {merged['reason']})"


def _merge_refusal(r: requests.Response) -> str:
    try:
        msg = str((r.json() or {}).get("message") or "")
    except ValueError:
        msg = r.text or ""
    lines = [ln.strip() for ln in msg.splitlines() if ln.strip() and ln.strip() != "Repository rule violations found"]
    return "; ".join(lines)[:300] or f"HTTP {r.status_code}"


def merge_bulk_pr(
    api_base: str, org: str, repo: str, token: str, writes: dict[str, str], author: str | None,
    log: Callable[[str], None] = tprint,
) -> dict[str, Any]:
    """Merge Bulk's open PR (PR_BRANCH into main) when it holds only Bulk's commits and, for every file this run
    committed, exactly that content. GitHub's rules decide the rest: a refusal is returned with its reasons."""
    if repo != INTEGRATION_REPO_NAME:
        raise ValueError(f"Bulk merges PRs only in the {INTEGRATION_REPO_NAME} repo, not {repo}")
    rp = f"{api_base}/repos/{org}/{repo}"
    pulls = request("GET", f"{rp}/pulls", token, params={"head": f"{org}:{PR_BRANCH}", "base": "main", "state": "open"})
    if pulls.status_code != 200 or not pulls.json():
        return {"action": "no_pr"}
    pr = pulls.json()[0]
    number, url, head = pr["number"], pr.get("html_url", ""), pr["head"]["sha"]
    out: dict[str, Any] = {"pr": url}
    cmp = request("GET", f"{rp}/compare/main...{head}", token)
    if cmp.status_code != 200:
        return {**out, "action": "not_merged", "reason": f"compare main...{PR_BRANCH}: HTTP {cmp.status_code}"}
    body = cmp.json() or {}
    if not author:
        return {**out, "action": "not_merged", "reason": "could not read the GitHub identity Bulk commits as"}
    others = sorted({(c.get("author") or {}).get("login") or (c.get("commit") or {}).get("author", {}).get("name", "?")
                     for c in body.get("commits") or []} - {author})
    if others:
        return {**out, "action": "not_merged", "reason": f"the PR branch has commits by {', '.join(others)}"}
    on_branch = {f.get("filename"): f.get("sha") for f in body.get("files") or []}
    changed = [p for p, sha in writes.items() if sha and p in on_branch and on_branch[p] != sha]
    if changed:
        return {**out, "action": "not_merged", "reason": f"{', '.join(changed)} on the PR branch differ from this run's"}
    if int(body.get("behind_by") or 0):
        upd = request("PUT", f"{rp}/pulls/{number}/update-branch", token, json={"expected_head_sha": head})
        if upd.status_code != 202:
            return {**out, "action": "not_merged", "reason": f"branch is behind main and can't be updated: "
                                                             f"{_merge_refusal(upd)}"}
        for _ in range(15):
            time.sleep(2)
            now = request("GET", f"{rp}/pulls/{number}", token)
            if now.status_code == 200 and now.json()["head"]["sha"] != head:
                head = now.json()["head"]["sha"]
                break
        else:
            return {**out, "action": "not_merged", "reason": "branch update with main did not finish"}
    for _ in range(5):
        state = request("GET", f"{rp}/pulls/{number}", token)
        if state.status_code == 200 and state.json().get("mergeable") is not None:
            break
        time.sleep(2)
    if state.status_code == 200 and state.json().get("mergeable") is False:
        return {**out, "action": "not_merged", "reason": "merge conflicts with main"}
    reason = ""
    for method in ("merge", "squash", "rebase"):
        r = request("PUT", f"{rp}/pulls/{number}/merge", token, json={"merge_method": method, "sha": head})
        if r.status_code == 200 and r.json().get("merged"):
            request("DELETE", f"{rp}/git/refs/heads/{PR_BRANCH}", token)
            log(f"  [{org}] merged Bulk's PR ({method}): {url}")
            return {**out, "action": "merged", "method": method}
        if r.status_code >= 500 or r.status_code == 409:
            again = request("GET", f"{rp}/pulls/{number}", token)
            if again.status_code == 200 and again.json().get("merged"):
                return {**out, "action": "merged", "method": method}
        reason = reason or _merge_refusal(r)
    log(f"  [{org}] Bulk's PR was not merged: {reason} - {url}")
    return {**out, "action": "not_merged", "reason": reason}


def preview_delivery(
    api_base: str, org: str, repo: str, token: str, rules: dict[str, Any], author: str | None,
) -> dict[str, Any]:
    """Dry run: where this run's file writes would land (main, or Bulk's PR) and whether Bulk would merge
    the PR, from the rules on main, an open Bulk PR and the bypass entries --add-app-bypass would add."""
    status = rules.get("status")
    if status == "none":
        return {"to": "main"}
    if status != "pr_merge" and status != "blocked":
        return {"to": "unknown", "merge": False, "reason": f"rules on main unreadable ({rules.get('error') or status})"}
    out: dict[str, Any] = {"to": "pull request"}
    rp = f"{api_base}/repos/{org}/{repo}"
    pulls = request("GET", f"{rp}/pulls", token, params={"head": f"{org}:{PR_BRANCH}", "base": "main", "state": "open"})
    others: list[str] = []
    if pulls.status_code == 200 and pulls.json():
        pr = pulls.json()[0]
        out["pr"] = pr.get("html_url", "")
        cmp = request("GET", f"{rp}/compare/main...{pr['head']['sha']}", token)
        if cmp.status_code == 200:
            body = cmp.json() or {}
            out["pr_files"] = [f.get("filename") for f in body.get("files") or []]
            others = sorted({(c.get("author") or {}).get("login") or (c.get("commit") or {}).get("author", {})
                             .get("name", "?") for c in body.get("commits") or []} - {author})
    changes = {(c.get("source"), c.get("id")): c.get("action") for c in rules.get("changes") or []}
    left = [e for e in rules.get("rules") or [] if e.get("blocks_merge") and (
        changes.get((e.get("source"), e.get("id"))) not in ("would_add_bypass", "already_listed")
        or (e.get("source") == "classic" and "status checks" in e.get("needs", [])))]
    if not author:
        out.update(merge=False, reason="could not read the GitHub identity Bulk commits as")
    elif others:
        out.update(merge=False, reason=f"the PR branch has commits by {', '.join(others)}")
    elif left:
        out.update(merge=False, reason=merge_rules_summary({"rules": left}))
    else:
        out["merge"] = True
    return out
