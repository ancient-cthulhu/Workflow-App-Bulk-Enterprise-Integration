from __future__ import annotations

from typing import Any

from .auth import AppAuthError, GitHubAppAuth
from .http import request, veracode_request
from .veracode import _list_veracode_roles

# ---------------------------------------------------------------------------
# Credential validation
# ---------------------------------------------------------------------------

_SCOPE_IMPLIED_BY: dict[str, tuple[str, ...]] = {
    "read:org": ("admin:org", "write:org"),
    "read:enterprise": ("admin:enterprise",),
}


def required_github_scopes(
    *, enterprise: bool, writes_workflows: bool,
) -> dict[str, str]:
    """Classic PAT scopes the run needs -> what they are needed for."""
    scopes = {
        "admin:org": "org secrets, Actions policy, app installation check",
        "repo": "reading/creating the veracode repo",
    }
    if writes_workflows:
        scopes["workflow"] = "writing .github/workflows/* in the veracode repo"
    if enterprise:
        scopes["read:enterprise"] = "--enterprise org discovery"
    return scopes


def missing_github_scopes(granted_header: str, required: dict[str, str]) -> list[str]:
    granted = {s.strip() for s in granted_header.split(",") if s.strip()}
    return [s for s in required
            if s not in granted and not any(g in granted for g in _SCOPE_IMPLIED_BY.get(s, ()))]


def _probe_veracode(
    label: str,
    endpoint: str,
    api_id: str,
    api_key: str,
    errors: list[str],
    params: dict[str, Any] | None = None,
    forbidden_msg: str | None = None,
    forbidden_is_error: bool = True,
    username_field: str | None = None,
) -> None:
    try:
        r = veracode_request("GET", endpoint, api_id, api_key, params=params)
        if r.status_code == 200:
            if username_field:
                try:
                    username = r.json().get(username_field, "unknown")
                except ValueError:
                    username = "unknown"
                print(f"  [OK] {label} valid (user: {username})")
            else:
                print(f"  [OK] {label} valid")
        elif r.status_code == 401:
            errors.append(f"{label} are invalid")
            print(f"  [FAIL] {label}: authentication failed")
        elif r.status_code == 403 and not forbidden_is_error:
            print(f"  [WARN] {label}: authenticated, but this probe is not permitted (HTTP 403)")
        elif r.status_code == 403:
            errors.append(forbidden_msg or f"{label} lack required permissions")
            print(f"  [FAIL] {label}: permission denied")
        else:
            errors.append(f"{label}: Veracode API returned unexpected status {r.status_code}")
            print(f"  [FAIL] {label}: Veracode API error {r.status_code}")
    except Exception as exc:
        errors.append(f"{label}: Veracode API connection failed: {str(exc)[:100]}")
        print(f"  [FAIL] {label}: connection error: {str(exc)[:80]}")


_PERMISSION_LEVEL = {"read": 1, "write": 2, "admin": 3}


def required_app_permissions(
    *,
    writes_workflows: bool,
    sets_secrets: bool,
    creates_repo: bool,
    installs_app: bool = False,
    installs_self: bool = False,
    fixes_actions_allowlist: bool = False,
    enterprise_discovery: bool = False,
    adds_app_bypass: bool = False,
) -> dict[str, tuple[str, str]]:
    org_admin_writes = [f for f, on in (("--fix-actions-allowlist", fixes_actions_allowlist),
                                        ("--add-app-bypass", adds_app_bypass)) if on]
    perms = {
        "contents": ("write", "veracode.yml and the veracode repo contents"),
        "pull_requests": ("write", "opening and merging Bulk's PR when main requires pull requests"),
        "organization_administration": (
            "write" if org_admin_writes else "read",
            "Workflow App installation check, Actions policy"
            + (f" (and {', '.join(org_admin_writes)})" if org_admin_writes else ""),
        ),
        "organization_secrets": ("write" if sets_secrets else "read", "org secrets"),
    }
    if writes_workflows:
        perms["workflows"] = ("write", "writing .github/workflows/* in the veracode repo")
    if creates_repo or writes_workflows or adds_app_bypass:
        perms["administration"] = ("write", "creating the veracode repo, setting its default branch"
                                   + (", repo rulesets and branch protection (--add-app-bypass)"
                                      if adds_app_bypass else ""))
    if installs_app or installs_self:
        perms["enterprise_organization_installations"] = (
            "write", "installing GitHub Apps via the Enterprise Apps API",
        )
    elif enterprise_discovery:
        perms["enterprise_organization_installations"] = (
            "read", "--enterprise org discovery via the Enterprise Apps API",
        )
    return perms


def _validate_github_app(app: GitHubAppAuth, required: dict[str, tuple[str, str]], errors: list[str]) -> None:
    try:
        info = app.app()
    except AppAuthError as exc:
        errors.append(f"GitHub App authentication failed: {exc}")
        print("  [FAIL] GitHub App authentication failed (check GITHUB_APP_ID / GITHUB_APP_PRIVATE_KEY)")
        return
    print(f"  [OK] GitHub App valid (app: {info.get('slug') or app.app_id}); tokens are minted per org")
    granted = info.get("permissions") or {}
    for perm, (level, why) in required.items():
        if _PERMISSION_LEVEL.get(granted.get(perm, ""), 0) < _PERMISSION_LEVEL[level]:
            print(f"  [WARN] GitHub App lacks '{perm}: {level}', needed for {why} - those steps will fail")


def _validate_github_token(
    api_base: str, token: str, required_scopes: dict[str, str] | None, errors: list[str],
) -> None:
    try:
        r = request("GET", f"{api_base}/user", token)
        if r.status_code == 200:
            username = r.json().get("login", "unknown")
            print(f"  [OK] GitHub token valid (user: {username})")
            scopes = r.headers.get("X-OAuth-Scopes")
            if scopes is None:
                print("  [WARN] Could not determine GitHub token scopes (not a classic PAT?)")
            else:
                print(f"  [OK] GitHub token scopes: {scopes}")
                for scope in missing_github_scopes(scopes, required_scopes or {}):
                    print(f"  [WARN] GitHub token lacks the '{scope}' scope, needed for "
                          f"{(required_scopes or {})[scope]} - those steps will fail")
        elif r.status_code == 401:
            errors.append("GitHub token is invalid or expired")
            print("  [FAIL] GitHub token authentication failed")
        elif r.status_code == 403:
            errors.append("GitHub token lacks required permissions")
            print("  [FAIL] GitHub token permission denied")
        else:
            errors.append(f"GitHub API returned unexpected status: {r.status_code}")
            print(f"  [FAIL] GitHub API error: {r.status_code}")
    except Exception as exc:
        errors.append(f"GitHub API connection failed: {str(exc)[:100]}")
        print(f"  [FAIL] GitHub API connection error: {str(exc)[:80]}")


def validate_credentials(
    api_base: str,
    token: str,
    veracode_api_id: str | None,
    veracode_api_key: str | None,
    check_veracode: bool,
    veracode_sa_api_id: str | None = None,
    veracode_sa_api_key: str | None = None,
    check_teams_api: bool = False,
    check_users_api: bool = False,
    sa_roles: tuple[str, ...] | None = None,
    identity_api_id: str | None = None,
    identity_api_key: str | None = None,
    required_scopes: dict[str, str] | None = None,
    app: GitHubAppAuth | None = None,
    required_app_permissions: dict[str, tuple[str, str]] | None = None,
    agent_token_only: bool = False,
) -> tuple[bool, list[str]]:
    errors: list[str] = []
    print("\n[VALIDATION] Checking credentials...")

    if app is not None:
        _validate_github_app(app, required_app_permissions or {}, errors)
    else:
        _validate_github_token(api_base, token, required_scopes, errors)

    if veracode_api_id and veracode_api_key and check_veracode:
        skip_hint = "" if agent_token_only else "; or pass --skip-agent-token"
        _probe_veracode("Veracode credentials (SCA workspaces)", "/srcclr/v3/workspaces",
                        veracode_api_id, veracode_api_key, errors, params={"size": 1, "page": 0},
                        forbidden_msg="VERACODE_API_ID/KEY cannot list SCA workspaces (HTTP 403): agent tokens "
                                      "need a human user with Administrator, Security Lead or Workspace "
                                      f"Administrator (SCA APIs don't accept API service accounts){skip_hint}")
    separate = bool(identity_api_id and identity_api_key)
    iid, ikey = (identity_api_id, identity_api_key) if separate else (veracode_api_id, veracode_api_key)
    ilabel = "Veracode admin credentials (VERACODE_ADMIN_API_*)" if separate else "Veracode credentials"
    ienv = "VERACODE_ADMIN_API_ID/KEY" if separate else "VERACODE_API_ID/KEY"
    if not separate and veracode_api_id and veracode_api_key and (
            check_veracode or check_teams_api or check_users_api):
        _probe_veracode("Veracode credentials (identity)", "/api/authn/v2/users/self",
                        veracode_api_id, veracode_api_key, errors,
                        forbidden_is_error=False, username_field="user_name")
    if separate and (check_teams_api or check_users_api):
        _probe_veracode(f"{ilabel} (identity)", "/api/authn/v2/users/self", iid, ikey, errors,
                        forbidden_is_error=False, username_field="user_name")
    if iid and ikey:
        if check_teams_api:
            _probe_veracode(
                f"{ilabel} (Identity API teams)", "/api/authn/v2/teams",
                iid, ikey, errors, params={"size": 1},
                forbidden_msg=f"{ienv} cannot list teams (HTTP 403): --create-teams / "
                              "--provision-service-accounts needs an Administrator or Admin API account",
            )
        if check_users_api:
            _probe_veracode(
                f"{ilabel} (Identity API users)", "/api/authn/v2/users",
                iid, ikey, errors, params={"size": 1},
                forbidden_msg=f"{ienv} cannot list users (HTTP 403): "
                              "--provision-service-accounts needs an Administrator or Admin API account",
            )
            if sa_roles and not errors:
                available_roles = _list_veracode_roles(iid, ikey)
                if available_roles is not None:
                    missing_roles = [r for r in sa_roles if r not in available_roles]
                    if missing_roles:
                        print(
                            f"  [WARN] --sa-roles contains unrecognized role_name(s): {', '.join(missing_roles)} "
                            f"(verify exact role_name values via GET /api/authn/v2/roles)"
                        )

    if veracode_sa_api_id and veracode_sa_api_key:
        _probe_veracode("Veracode service account credentials (VERACODE_SA_API_*)",
                        "/api/authn/v2/users/self", veracode_sa_api_id, veracode_sa_api_key, errors,
                        forbidden_is_error=False, username_field="user_name")

    if errors:
        print(f"\n[VALIDATION] Failed with {len(errors)} error(s)")
        return False, errors
    print("[VALIDATION] All credentials validated successfully\n")
    return True, []
