from __future__ import annotations

import fnmatch
import functools
import os
import shutil
import subprocess
import tempfile
import time
from base64 import b64encode
from collections.abc import Callable, Iterator
from typing import Any
from urllib.parse import quote

import requests

from .core import (
    _GITHUB_OWNED_PREFIX,
    _REQUIRED_ACTION_PATTERNS,
    _VERACODE_SECRET_NAMES,
    APP_SLUG,
    INTEGRATION_REPO_NAME,
    INTEGRATION_SOURCE_URL,
    AppToken,
    gh_headers,
    tprint,
)
from .http import _MAX_BRANCH_POLL_INTERVAL, _session, parse_link_next, request

# ---------------------------------------------------------------------------
# Git helpers
# ---------------------------------------------------------------------------

# Ceiling for a git clone or push; without it a stall blocks a worker forever.
_GIT_SUBPROCESS_TIMEOUT = 900


@functools.lru_cache(maxsize=1)
def check_git_available() -> bool:
    try:
        result = subprocess.run(["git", "--version"], capture_output=True, timeout=10)
        return result.returncode == 0
    except Exception:
        return False


def _git_clone_env() -> dict[str, str]:
    """Non-interactive git env for cloning without terminal prompts."""
    return {**os.environ, "GIT_TERMINAL_PROMPT": "0"}


def git_clone_bare(source_url: str, shallow: bool = False) -> tuple[bool, str, str | None]:
    """shallow: main's latest commit only (enough for new-repo imports; --fix-repos needs history)."""
    temp_dir: str | None = None
    try:
        temp_dir = tempfile.mkdtemp(prefix="veracode-clone-")
        bare_repo = os.path.join(temp_dir, "repo.git")
        depth = ["--depth", "1", "--single-branch", "--branch", "main"] if shallow else []
        result = subprocess.run(
            ["git", "-c", f"core.hooksPath={os.devnull}", "clone", "--bare", *depth, source_url, bare_repo],
            capture_output=True, text=True, env=_git_clone_env(), timeout=_GIT_SUBPROCESS_TIMEOUT,
        )
        if result.returncode != 0:
            return False, f"Clone failed: {result.stderr}", None
        out = temp_dir
        temp_dir = None
        return True, "Clone successful", out
    except subprocess.TimeoutExpired:
        return False, f"Clone timed out after {_GIT_SUBPROCESS_TIMEOUT}s", None
    except Exception as exc:
        return False, str(exc), None
    finally:
        if temp_dir:
            shutil.rmtree(temp_dir, ignore_errors=True)


_GIT_TRACE_ENV_VARS = (
    "GIT_CURL_VERBOSE", "GIT_TRACE_CURL", "GIT_TRACE", "GIT_TRACE_PACKET",
    "GIT_TRACE2", "GIT_TRACE2_EVENT", "GIT_TRACE2_PERF",
)


def _git_push_env(host: str, token: str, scheme: str = "https") -> dict[str, str]:
    """Auth via GIT_CONFIG_* (Git >= 2.31) so the token stays out of argv/URLs; strips trace vars."""
    env = {k: v for k, v in os.environ.items() if k not in _GIT_TRACE_ENV_VARS}
    env["GIT_TERMINAL_PROMPT"] = "0"
    basic = b64encode(f"x-access-token:{token}".encode()).decode()
    settings = [
        ("core.hooksPath", os.devnull),
        (f"http.{scheme}://{host}/.extraheader", ""),
        (f"http.{scheme}://{host}/.extraheader", f"Authorization: Basic {basic}"),
    ]
    try:
        n = int(env.get("GIT_CONFIG_COUNT") or 0)
    except ValueError:
        n = 0
    for i, (key, value) in enumerate(settings, n):
        env[f"GIT_CONFIG_KEY_{i}"], env[f"GIT_CONFIG_VALUE_{i}"] = key, value
    env["GIT_CONFIG_COUNT"] = str(n + len(settings))
    return env


def _redact_git_secrets(text: str, token: str) -> str:
    basic = b64encode(f"x-access-token:{token}".encode()).decode()
    return text.replace(token, "***").replace(basic, "***")


def _snapshot_commit(bare_repo: str) -> str:
    """Parentless commit with upstream main's files. Upstream history holds every past
    CLI binary (~1.8 GB); the files alone are ~130 MB. Same author/dates as upstream's
    tip, so parallel workers create the same object in the shared cache."""
    def git(*args: str, env: dict[str, str] | None = None) -> str:
        r = subprocess.run(["git", "-C", bare_repo, *args], capture_output=True, text=True,
                           env=env, timeout=_GIT_SUBPROCESS_TIMEOUT)
        if r.returncode != 0:
            raise RuntimeError(f"git {args[0]} failed: {(r.stderr or '').strip()[:200]}")
        return (r.stdout or "").strip()

    tip = git("rev-parse", "refs/heads/main^{commit}")
    fields = git("show", "-s", "--date=raw", "--format=%an%n%ae%n%ad%n%cn%n%ce%n%cd", tip).split("\n")
    keys = ("GIT_AUTHOR_NAME", "GIT_AUTHOR_EMAIL", "GIT_AUTHOR_DATE",
            "GIT_COMMITTER_NAME", "GIT_COMMITTER_EMAIL", "GIT_COMMITTER_DATE")
    env = {**os.environ, **dict(zip(keys, fields))}
    source = INTEGRATION_SOURCE_URL.removesuffix(".git")
    return git("commit-tree", f"{tip}^{{tree}}", "-m", f"Import {source} at {tip} (without history)", env=env)


def git_mirror_import(
    source_url: str,
    target_org: str,
    target_repo: str,
    token: str,
    web_base: str = "https://github.com",
    cached_clone_dir: str | None = None,
    mirror: bool = True,
) -> tuple[bool, str]:
    """Push the upstream integration repo to target_org/target_repo.

    mirror=True is for a new or empty target only: pushes one parentless commit
    with upstream main's files as `main` (no history, see _snapshot_commit).
    For a non-empty repo pass mirror=False, which pushes upstream refs/heads/main
    with history, without force, and reports a rejection instead of overwriting.

    With cached_clone_dir the push runs straight from the cached bare clone;
    a push to a URL does not modify the local repo, so no per-org copy is needed.
    """
    temp_dir: str | None = None
    active_token = token
    try:
        if cached_clone_dir:
            bare_repo = os.path.join(cached_clone_dir, "repo.git")
        else:
            temp_dir = tempfile.mkdtemp(prefix="veracode-import-")
            bare_repo = os.path.join(temp_dir, "repo.git")
            depth = ["--depth", "1", "--single-branch", "--branch", "main"] if mirror else []
            clone_result = subprocess.run(
                ["git", "-c", f"core.hooksPath={os.devnull}", "clone", "--bare", *depth, source_url, bare_repo],
                capture_output=True, text=True, env=_git_clone_env(), timeout=_GIT_SUBPROCESS_TIMEOUT,
            )
            if clone_result.returncode != 0:
                return False, f"Clone failed: {clone_result.stderr}"

        active_token = token.fresh() if isinstance(token, AppToken) else token
        base = web_base.rstrip("/")
        if base.startswith("http://"):
            scheme, host = "http", base.removeprefix("http://")
        else:
            scheme, host = "https", base.removeprefix("https://")
        target_url = f"{scheme}://{host}/{target_org}/{target_repo}.git"

        if mirror:
            push_args = [target_url, f"{_snapshot_commit(bare_repo)}:refs/heads/main"]
        else:
            push_args = [target_url, "refs/heads/main:refs/heads/main"]
        push_result = subprocess.run(
            [
                "git", "-C", bare_repo,
                "-c", "credential.helper=",
                "push", *push_args,
            ],
            capture_output=True, text=True, env=_git_push_env(host, active_token, scheme=scheme),
            timeout=_GIT_SUBPROCESS_TIMEOUT,
        )
        if push_result.returncode != 0:
            safe_stderr = _redact_git_secrets(push_result.stderr, active_token)
            if not mirror and "rejected" in safe_stderr.lower():
                return False, ("Push rejected: 'main' has diverged from upstream; not forcing "
                               f"(re-import manually if intended): {safe_stderr}")
            return False, f"Push failed: {safe_stderr}"

        return True, "Import successful"

    except subprocess.TimeoutExpired as exc:
        stage = "Push" if "push" in (exc.cmd or []) else "Clone"
        return False, f"{stage} timed out after {_GIT_SUBPROCESS_TIMEOUT}s"
    except Exception as exc:
        return False, _redact_git_secrets(str(exc), active_token)
    finally:
        if temp_dir and os.path.exists(temp_dir):
            shutil.rmtree(temp_dir, ignore_errors=True)


# ---------------------------------------------------------------------------
# GitHub secrets helpers
# ---------------------------------------------------------------------------

def get_org_public_key(
    api_base: str,
    org: str,
    token: str,
    log: Callable[[str], None] = tprint,
) -> tuple[str, str] | None:
    try:
        r = request("GET", f"{api_base}/orgs/{org}/actions/secrets/public-key", token)
        if r.status_code != 200:
            log(f"  [{org}] Failed to get public key: HTTP {r.status_code}")
            return None
        data = r.json()
        key_id = str(data.get("key_id") or "")
        key = str(data.get("key") or "")
        if not key_id or not key:
            log(f"  [{org}] Public key response missing key_id or key: {data}")
            return None
        return key_id, key
    except Exception as exc:
        log(f"  [{org}] Exception fetching public key: {exc}")
        return None


def encrypt_secret(public_key: str, secret_value: str) -> str:
    from nacl import encoding
    from nacl import public as nacl_public
    pk = nacl_public.PublicKey(public_key.encode("utf-8"), encoding.Base64Encoder())
    sealed_box = nacl_public.SealedBox(pk)
    encrypted = sealed_box.encrypt(secret_value.encode("utf-8"))
    return b64encode(encrypted).decode("utf-8")


def check_veracode_secrets_status(api_base: str, org: str, github_token: str) -> dict[str, str]:
    """exists/missing/no_permission/error per Veracode secret, from one
    paginated list of the org's secret names (no per-secret GETs)."""
    names: set[str] = set()
    next_url: str | None = f"{api_base}/orgs/{org}/actions/secrets"
    params: dict[str, Any] | None = {"per_page": 100}
    try:
        while next_url:
            r = request("GET", next_url, github_token, params=params)
            if r.status_code in (403, 404):
                # 404 here means the token cannot see org secrets (admin:org missing).
                return {s: "no_permission" for s in _VERACODE_SECRET_NAMES}
            if r.status_code != 200:
                return {s: "error" for s in _VERACODE_SECRET_NAMES}
            names.update(str(s.get("name")) for s in (r.json() or {}).get("secrets", []) if isinstance(s, dict))
            link = r.headers.get("Link") or r.headers.get("link")
            next_url = parse_link_next(link) if link else None
            params = None
    except Exception:
        return {s: "error" for s in _VERACODE_SECRET_NAMES}
    return {s: ("exists" if s in names else "missing") for s in _VERACODE_SECRET_NAMES}


SECRET_VISIBILITIES = ("selected", "private", "all")


def _secret_visibility_fields(
    api_base: str,
    org: str,
    token: str,
    visibility: str,
    log: Callable[[str], None] = tprint,
) -> dict[str, Any]:
    """Visibility part of the org-secret PUT. 'selected' scopes the secrets to
    the org's veracode repo only; if its id cannot be read, falls back to
    'private' (never widens to 'all')."""
    if visibility != "selected":
        return {"visibility": visibility}
    try:
        r = request("GET", f"{api_base}/repos/{org}/{INTEGRATION_REPO_NAME}", token)
        repo_id = r.json().get("id") if r.status_code == 200 else None
    except Exception:
        repo_id = None
    if isinstance(repo_id, int):
        return {"visibility": "selected", "selected_repository_ids": [repo_id]}
    log(f"  [{org}] [WARNING] '{INTEGRATION_REPO_NAME}' repo id not available - "
        f"setting secrets with visibility 'private' instead of 'selected'")
    return {"visibility": "private"}


def set_veracode_secrets(
    api_base: str,
    org: str,
    github_token: str,
    veracode_sa_api_id: str | None = None,
    veracode_sa_api_key: str | None = None,
    veracode_agent_token: str | None = None,
    log: Callable[[str], None] = tprint,
    key_info: tuple[str, str] | None = None,
    visibility: str = "selected",
) -> tuple[bool, dict[str, str]]:
    secrets_to_set: dict[str, str] = {}
    if veracode_sa_api_id is not None and veracode_sa_api_key is not None:
        secrets_to_set["VERACODE_API_ID"] = veracode_sa_api_id
        secrets_to_set["VERACODE_API_KEY"] = veracode_sa_api_key
    if veracode_agent_token is not None:
        secrets_to_set["VERACODE_AGENT_TOKEN"] = veracode_agent_token
    if not secrets_to_set:
        return True, {}
    if key_info is None:
        key_info = get_org_public_key(api_base, org, github_token, log)
    if not key_info:
        log(f"  [{org}] Could not fetch org public key - skipping secrets")
        return False, {s: "failed" for s in secrets_to_set}
    key_id, public_key = key_info
    visibility_fields = _secret_visibility_fields(api_base, org, github_token, visibility, log)

    results: dict[str, str] = {}
    for secret_name, secret_value in secrets_to_set.items():
        try:
            payload = {
                "encrypted_value": encrypt_secret(public_key, secret_value),
                "key_id": key_id,
                **visibility_fields,
            }
            r = request("PUT", f"{api_base}/orgs/{org}/actions/secrets/{secret_name}", github_token, json=payload)
            ok = r.status_code in (201, 204)
            if not ok:
                log(f"    [ERROR] Secret {secret_name} PUT failed: {r.status_code} {(r.text or '')[:200]}")
        except Exception as exc:
            log(f"    [ERROR] Exception setting secret {secret_name}: {exc}")
            ok = False
        results[secret_name] = "set" if ok else "failed"

    all_ok = all(v == "set" for v in results.values())
    return all_ok, results


# ---------------------------------------------------------------------------
# Default branch helpers
# ---------------------------------------------------------------------------

def get_repo_default_branch(api_base: str, org: str, repo: str, token: str) -> str | None:
    """Return the current default branch name, or None on error."""
    try:
        r = request("GET", f"{api_base}/repos/{org}/{repo}", token)
        if r.status_code == 200:
            return r.json().get("default_branch")
        return None
    except Exception:
        return None


def set_default_branch(
    api_base: str,
    org: str,
    repo: str,
    token: str,
    branch: str = "main",
    log: Callable[[str], None] = tprint,
    current_branch: str | None = None,
) -> tuple[bool, str]:
    """
    Set the default branch for a repo.
    Returns (success, action) where action is one of:
    'already_main', 'set_to_main', 'branch_not_found' (caller should re-import),
    'failed'.
    `current_branch`: pass a already-read default_branch to skip a duplicate GET.
    """
    current = current_branch if current_branch is not None else get_repo_default_branch(api_base, org, repo, token)
    if current is None:
        log(f"  [{org}] Could not read default_branch for {repo}")
        return False, "failed"

    if current == branch:
        return True, "already_main"

    target_exists_r = request("GET", f"{api_base}/repos/{org}/{repo}/branches/{branch}", token)
    if target_exists_r.status_code == 404:
        log(f"  [{org}] Branch '{branch}' does not exist in {repo} - repo needs re-import from upstream")
        return False, "branch_not_found"
    if target_exists_r.status_code != 200:
        log(f"  [{org}] Could not check branch '{branch}' in {repo}: HTTP {target_exists_r.status_code}")
        return False, "failed"

    r = request("PATCH", f"{api_base}/repos/{org}/{repo}", token, json={"default_branch": branch})
    if r.status_code == 200:
        log(f"  [{org}] Default branch changed: {current!r} -> {branch!r}")
        return True, "set_to_main"

    if r.status_code == 422:
        body = r.json()
        msg = str(body).lower()
        if "does not exist" in msg or "not found" in msg or "invalid" in msg:
            log(f"  [{org}] Branch '{branch}' does not exist in {repo} - repo needs re-import from upstream")
            return False, "branch_not_found"

    log(f"  [{org}] PATCH default_branch failed: {r.status_code} - {r.text[:200]}")
    return False, "failed"


def check_and_fix_default_branch(
    api_base: str,
    org: str,
    repo: str,
    token: str,
    dry_run: bool = False,
    log: Callable[[str], None] = tprint,
) -> tuple[bool, str]:
    """
    Check if default branch is 'main'; fix it if not (unless dry_run).
    Returns (is_main, action).
    """
    current = get_repo_default_branch(api_base, org, repo, token)
    if current is None:
        return False, "read_failed"
    if current == "main":
        return True, "already_main"
    if dry_run:
        main_r = request("GET", f"{api_base}/repos/{org}/{repo}/branches/main", token)
        if main_r.status_code != 200:
            log(f"  [{org}] Default branch is '{current}' and 'main' does not exist - would re-import in apply mode")
            return False, "branch_not_found"
        log(f"  [{org}] Default branch is '{current}' (not 'main') - would fix in apply mode")
        return False, f"needs_fix:{current}"
    return set_default_branch(api_base, org, repo, token, "main", log, current_branch=current)


# ---------------------------------------------------------------------------
# Repo helpers
# ---------------------------------------------------------------------------

def repo_exists(api_base: str, org: str, repo: str, token: str) -> bool:
    r = request("GET", f"{api_base}/repos/{org}/{repo}", token)
    if r.status_code == 200:
        return True
    if r.status_code == 404:
        return False
    raise RuntimeError(f"{org}/{repo}: repo check failed {r.status_code} {r.text}")


def repo_is_empty(api_base: str, org: str, repo: str, token: str) -> bool:
    try:
        r = request("GET", f"{api_base}/repos/{org}/{repo}/commits", token, params={"per_page": 1})
        if r.status_code == 409:
            return True
        if r.status_code == 200:
            return len(r.json()) == 0
        return False
    except Exception:
        return False


def create_repo(api_base: str, org: str, repo: str, token: str) -> None:
    payload = {
        "name": repo,
        "private": True,
        "auto_init": False,
        "description": "Veracode GitHub Workflow Integration (imported template workflows & config).",
    }
    try:
        r = request("POST", f"{api_base}/orgs/{org}/repos", token, json=payload)
    except (requests.exceptions.Timeout, requests.exceptions.ConnectionError):
        # POSTs are not retried once possibly sent: check whether it landed.
        if repo_exists(api_base, org, repo, token):
            return
        raise
    if r.status_code == 422 and "already exists" in (r.text or "").lower():
        return  # created by an earlier attempt or run: same end state
    if r.status_code not in (200, 201):
        raise RuntimeError(f"{org}/{repo}: repo create failed {r.status_code} {r.text}")


def check_main_branch_exists(api_base: str, org: str, repo: str, token: str) -> bool:
    try:
        r = request("GET", f"{api_base}/repos/{org}/{repo}/branches/main", token)
        return r.status_code == 200
    except Exception:
        return False


def wait_for_main_branch(
    api_base: str,
    org: str,
    repo: str,
    token: str,
    timeout: int = 900,
    poll_interval: int = 10,
    log: Callable[[str], None] = tprint,
) -> bool:
    """Poll for 'main' after import. Interval doubles to _MAX_BRANCH_POLL_INTERVAL:
    a flat 10s poll costs up to 90 requests per slow org, backoff costs ~17.
    """
    start = time.monotonic()
    deadline = start + timeout
    interval = float(poll_interval)
    while time.monotonic() < deadline:
        if check_main_branch_exists(api_base, org, repo, token):
            return True
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        sleep = min(interval, remaining)
        log(f"  [{org}] Waiting for main branch... ({int(time.monotonic() - start)}s elapsed, "
            f"up to {int(remaining)}s remaining)")
        time.sleep(sleep)
        interval = min(interval * 2, float(_MAX_BRANCH_POLL_INTERVAL))
    return False


# ---------------------------------------------------------------------------
# App installation helpers
# ---------------------------------------------------------------------------

def paginate_wrapped(url: str, token: str, key: str, params: dict[str, Any] | None = None) -> Iterator[dict[str, Any]]:
    """Like paginate_list, for endpoints that wrap the page in an object
    (`{"total_count": N, "<key>": [...]}`), following Link rel="next"."""
    next_url: str | None = url
    params = {"per_page": 100, **(params or {})}
    while next_url:
        r = request("GET", next_url, token, params=params)
        if r.status_code >= 400:
            raise RuntimeError(f"GET {next_url} failed: {r.status_code} {(r.text or '')[:200]}")
        data = r.json() or {}
        yield from (i for i in data.get(key, []) if isinstance(i, dict))
        link = r.headers.get("Link") or r.headers.get("link")
        next_url = parse_link_next(link) if link else None
        params = None


def list_org_installations(api_base: str, org: str, token: str) -> list[dict[str, Any]]:
    try:
        return list(paginate_wrapped(f"{api_base}/orgs/{org}/installations", token, "installations"))
    except RuntimeError as exc:
        raise RuntimeError(f"{org}: cannot list installations ({exc})") from None


def find_app_installation(api_base: str, org: str, token: str, app_slug: str) -> dict[str, Any] | None:
    for inst in list_org_installations(api_base, org, token):
        slug = inst.get("app_slug") or inst.get("app", {}).get("slug")
        if slug == app_slug:
            return inst
    return None


def get_org_id(api_base: str, org: str, token: str) -> int | None:
    try:
        r = request("GET", f"{api_base}/orgs/{org}", token)
        if r.status_code == 200:
            return r.json().get("id")
    except Exception:
        pass
    return None


def manual_install_url(web_base: str, org: str, org_id: int | None = None) -> str:
    if org_id is not None:
        return f"{web_base}/apps/{APP_SLUG}/installations/new/permissions?target_id={org_id}"
    return f"{web_base}/apps/{APP_SLUG}/installations/new"


def list_enterprise_org_installations(
    api_base: str, enterprise: str, org: str, token: str,
) -> list[dict[str, Any]]:
    try:
        url = f"{api_base}/enterprises/{quote(enterprise)}/apps/organizations/{quote(org)}/installations"
        return list(paginate_wrapped(url, token, "installations"))
    except RuntimeError as exc:
        raise RuntimeError(f"{org}: cannot list enterprise org installations ({exc})") from None


def find_enterprise_app_installation(
    api_base: str,
    enterprise: str,
    org: str,
    token: str,
    app_slug: str,
    client_id: str | None = None,
) -> dict[str, Any] | None:
    for inst in list_enterprise_org_installations(api_base, enterprise, org, token):
        if client_id and inst.get("client_id") == client_id:
            return inst
        slug = inst.get("app_slug") or inst.get("app", {}).get("slug")
        if slug == app_slug:
            return inst
    return None


def get_app_client_id(api_base: str, app_slug: str, token: str) -> str:
    url = f"{api_base}/apps/{quote(app_slug)}"
    r = request("GET", url, token)
    if r.status_code in (401, 403):
        headers = {k: v for k, v in gh_headers("").items() if k != "Authorization"}
        r = _session().request("GET", url, headers=headers, timeout=45)
    if r.status_code != 200:
        raise RuntimeError(f"GET /apps/{app_slug} returned HTTP {r.status_code}: {r.text[:200]}")
    client_id = (r.json() or {}).get("client_id")
    if not client_id:
        raise RuntimeError(f"GET /apps/{app_slug} did not return a client_id")
    return str(client_id)


def install_enterprise_app(
    api_base: str,
    enterprise: str,
    org: str,
    token: str,
    client_id: str,
    *,
    app_label: str = APP_SLUG,
    repository_selection: str = "all",
    log: Callable[[str], None] = tprint,
) -> tuple[bool, dict[str, Any]]:
    url = f"{api_base}/enterprises/{quote(enterprise)}/apps/organizations/{quote(org)}/installations"
    r = request(
        "POST",
        url,
        token,
        json={"client_id": client_id, "repository_selection": repository_selection},
    )
    if r.status_code in (200, 201):
        data = r.json() if r.content else {}
        status = "installed" if r.status_code == 201 else "already_installed"
        inst_id = data.get("id")
        repo_sel = data.get("repository_selection", repository_selection)
        if status == "installed":
            log(f"  [OK] Installed {app_label} (installation_id={inst_id}, repository_selection={repo_sel})")
        else:
            log(f"  [OK] {app_label} already installed (installation_id={inst_id})")
        return True, {
            "status": status,
            "installation_id": inst_id,
            "repository_selection": repo_sel,
        }
    try:
        body = r.json()
        err_msg = body.get("message") or r.text[:200]
        if body.get("errors"):
            err_msg = f"{err_msg} ({body['errors']})"
    except ValueError:
        err_msg = r.text[:200]
    log(f"  [ERROR] Failed to install {app_label} (HTTP {r.status_code}): {err_msg}")
    return False, {
        "status": f"install_failed:{r.status_code}",
        "error": err_msg,
    }


def install_workflow_app(
    api_base: str,
    enterprise: str,
    org: str,
    token: str,
    client_id: str,
    repository_selection: str = "all",
    log: Callable[[str], None] = tprint,
) -> tuple[bool, dict[str, Any]]:
    return install_enterprise_app(
        api_base,
        enterprise,
        org,
        token,
        client_id,
        app_label=APP_SLUG,
        repository_selection=repository_selection,
        log=log,
    )


def check_app_installed(
    api_base: str,
    web_base: str,
    org: str,
    token: str | None,
    *,
    enterprise: str | None = None,
    enterprise_token: str | None = None,
    client_id: str | None = None,
) -> tuple[bool, dict[str, Any]]:
    if token is not None:
        inst = find_app_installation(api_base, org, token, APP_SLUG)
    elif enterprise and enterprise_token:
        inst = find_enterprise_app_installation(
            api_base, enterprise, org, enterprise_token, APP_SLUG, client_id=client_id,
        )
    else:
        raise RuntimeError(f"{org}: no token available to check app installation")
    if inst and not inst.get("suspended_at"):
        return True, {
            "status": "already_installed",
            "installation_id": inst.get("id"),
            "repository_selection": inst.get("repository_selection"),
        }
    org_id = get_org_id(api_base, org, token) if token is not None else None
    details: dict[str, Any] = {
        "status": "suspended" if inst else "missing",
        "install_url": manual_install_url(web_base, org, org_id),
    }
    if inst:
        details["installation_id"] = inst.get("id")
    return False, details


# ---------------------------------------------------------------------------
# Actions allowlist prerequisite check
# ---------------------------------------------------------------------------

def _action_allowed(required: str, patterns: list[str]) -> bool:
    """GitHub-style allowlist match for a required `owner/repo@*` action.

    GitHub matches case-insensitively and supports `owner/*`, `owner/repo`,
    `owner/repo@*` and `owner/repo@ref` (plus `*` wildcards). The integration
    pins its own refs, so any entry whose name part matches owner/repo covers it."""
    name = required.split("@", 1)[0].lower()
    for pat in patterns:
        if not isinstance(pat, str) or not pat.strip():
            continue
        pat_name = pat.strip().lower().split("@", 1)[0]
        if fnmatch.fnmatchcase(name, pat_name):
            return True
    return False


def _veracode_repo_enabled_for_actions(api_base: str, org: str, token: str) -> bool | None:
    """With enabled_repositories=selected: is the veracode repo in the list?
    None when the list cannot be read."""
    try:
        for repo in paginate_wrapped(f"{api_base}/orgs/{org}/actions/permissions/repositories",
                                     token, "repositories"):
            if str(repo.get("name", "")).lower() == INTEGRATION_REPO_NAME:
                return True
        return False
    except RuntimeError:
        return None


def check_actions_allowlist(api_base: str, org: str, token: str) -> dict[str, Any]:
    """
    Verify the org's GitHub Actions policy permits the actions the integration needs.

    Returns a dict with:
      status: 'all_allowed' | 'local_only' | 'selected_ok' | 'selected_missing'
              | 'actions_disabled' | 'repo_not_enabled' | 'no_permission' | 'error'
      missing: list of required patterns not allowlisted (only for selected_missing)
      detail: short human-readable note
    """
    try:
        r = request("GET", f"{api_base}/orgs/{org}/actions/permissions", token)
        if r.status_code == 403:
            return {"status": "no_permission", "missing": [], "detail": "token lacks admin:org to read Actions policy"}
        if r.status_code != 200:
            return {"status": "error", "missing": [], "detail": f"permissions GET {r.status_code}"}

        perms = r.json()
        enabled = perms.get("enabled_repositories")
        if enabled == "none":
            return {"status": "actions_disabled", "missing": [],
                    "detail": "GitHub Actions is disabled for all repositories in the org"}
        if enabled == "selected":
            in_list = _veracode_repo_enabled_for_actions(api_base, org, token)
            if in_list is None:
                return {"status": "no_permission", "missing": [],
                        "detail": "cannot read the org's Actions-enabled repository list"}
            if not in_list:
                return {"status": "repo_not_enabled", "missing": [],
                        "detail": f"Actions is enabled only for selected repos and "
                                  f"'{INTEGRATION_REPO_NAME}' is not one of them"}

        allowed = perms.get("allowed_actions")

        if allowed == "all":
            return {"status": "all_allowed", "missing": [], "detail": "all actions permitted"}

        if allowed == "local_only":
            return {
                "status": "local_only",
                "missing": list(_REQUIRED_ACTION_PATTERNS),
                "detail": "policy is local_only - third-party Veracode actions are blocked",
            }

        if allowed == "selected":
            sr = request("GET", f"{api_base}/orgs/{org}/actions/permissions/selected-actions", token)
            if sr.status_code == 403:
                return {"status": "no_permission", "missing": [], "detail": "token lacks admin:org to read selected-actions"}
            if sr.status_code != 200:
                return {"status": "error", "missing": [], "detail": f"selected-actions GET {sr.status_code}"}

            body = sr.json()
            github_owned_allowed = bool(body.get("github_owned_allowed"))
            patterns = list(body.get("patterns_allowed") or [])

            missing: list[str] = []
            for pat in _REQUIRED_ACTION_PATTERNS:
                if pat.startswith(_GITHUB_OWNED_PREFIX) and github_owned_allowed:
                    continue
                if not _action_allowed(pat, patterns):
                    missing.append(pat)

            if missing:
                return {
                    "status": "selected_missing",
                    "missing": missing,
                    "detail": f"{len(missing)} required action(s) not allowlisted",
                }
            return {"status": "selected_ok", "missing": [], "detail": "all required actions allowlisted"}

        return {"status": "error", "missing": [], "detail": f"unknown allowed_actions value: {allowed}"}

    except Exception as exc:
        return {"status": "error", "missing": [], "detail": str(exc)[:120]}


def fix_actions_allowlist(
    api_base: str,
    org: str,
    token: str,
    allow: dict[str, Any],
    log: Callable[[str], None] = tprint,
) -> tuple[bool, dict[str, Any]]:
    status = allow.get("status")
    actions_taken: list[str] = []

    if status in ("local_only", "actions_disabled"):
        updated = dict(allow)
        updated["fix_action"] = f"not_auto_fixable:{status}"
        return False, updated

    current = dict(allow)
    if current.get("status") == "repo_not_enabled":
        r_repo = request("GET", f"{api_base}/repos/{org}/{INTEGRATION_REPO_NAME}", token)
        if r_repo.status_code != 200:
            updated = dict(current)
            updated["fix_action"] = f"failed:repo_lookup_{r_repo.status_code}"
            updated["error"] = f"cannot read '{INTEGRATION_REPO_NAME}' repo id (HTTP {r_repo.status_code})"
            log(f"  [ERROR] Actions allowlist fix: {updated['error']}")
            return False, updated
        repo_id = (r_repo.json() or {}).get("id")
        if not isinstance(repo_id, int):
            updated = dict(current)
            updated["fix_action"] = "failed:missing_repo_id"
            updated["error"] = f"'{INTEGRATION_REPO_NAME}' repo response had no integer id"
            return False, updated
        r_enable = request("PUT", f"{api_base}/orgs/{org}/actions/permissions/repositories/{repo_id}", token)
        if r_enable.status_code not in (200, 201, 204):
            updated = dict(current)
            updated["fix_action"] = f"failed:enable_repo_{r_enable.status_code}"
            updated["error"] = f"PUT actions/permissions/repositories/{repo_id} returned HTTP {r_enable.status_code}"
            log(f"  [ERROR] Actions allowlist fix: {updated['error']}")
            return False, updated
        actions_taken.append("enabled_veracode_repo")
        log(f"  [OK] Enabled GitHub Actions on '{INTEGRATION_REPO_NAME}' repo")
        current = check_actions_allowlist(api_base, org, token)

    if current.get("status") == "selected_missing":
        missing = list(current.get("missing") or [])
        sr = request("GET", f"{api_base}/orgs/{org}/actions/permissions/selected-actions", token)
        if sr.status_code != 200:
            updated = dict(current)
            updated["fix_action"] = f"failed:selected_get_{sr.status_code}"
            updated["error"] = f"GET selected-actions returned HTTP {sr.status_code}"
            log(f"  [ERROR] Actions allowlist fix: {updated['error']}")
            return False, updated
        body = sr.json() or {}
        github_owned_allowed = bool(body.get("github_owned_allowed"))
        verified_allowed = bool(body.get("verified_allowed"))
        patterns = list(body.get("patterns_allowed") or [])
        added: list[str] = []
        for pat in missing:
            if pat.startswith(_GITHUB_OWNED_PREFIX) and github_owned_allowed:
                continue
            if not _action_allowed(pat, patterns):
                patterns.append(pat)
                added.append(pat)
        payload = {
            "github_owned_allowed": github_owned_allowed,
            "verified_allowed": verified_allowed,
            "patterns_allowed": patterns,
        }
        pr = request("PUT", f"{api_base}/orgs/{org}/actions/permissions/selected-actions", token, json=payload)
        if pr.status_code not in (200, 201, 204):
            updated = dict(current)
            updated["fix_action"] = f"failed:selected_put_{pr.status_code}"
            updated["error"] = f"PUT selected-actions returned HTTP {pr.status_code}"
            log(f"  [ERROR] Actions allowlist fix: {updated['error']}")
            return False, updated
        actions_taken.append(f"added_{len(added)}_patterns")
        log(f"  [OK] Added {len(added)} Veracode pattern(s) to Actions selected-actions allowlist")
        current = {
            "status": "selected_ok",
            "missing": [],
            "detail": f"allowlisted {len(added)} missing required action(s)",
        }

    if actions_taken:
        current["fix_action"] = "+".join(actions_taken)
        ok = current.get("status") in ("all_allowed", "selected_ok")
        return ok, current
    return False, current
