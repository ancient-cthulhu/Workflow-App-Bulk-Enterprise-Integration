from __future__ import annotations

import re
import threading
import time
from collections.abc import Callable
from datetime import datetime, timezone
from typing import Any
from urllib.parse import quote

import requests

from .core import _VERACODE_MAX_PAGES, normalize_teams_for_cli, tprint
from .http import veracode_request

# ---------------------------------------------------------------------------
# Veracode API helpers
# ---------------------------------------------------------------------------

class VeracodeLookupError(RuntimeError):
    """A Veracode list call failed, so whether the object exists is unknown.

    Distinct from "not found" (None) so callers never create a duplicate
    workspace/team just because a lookup hit a 5xx, 401 or 403."""


def _veracode_list_all(
    endpoint: str,
    key: str,
    api_id: str,
    api_key: str,
    params: dict[str, Any] | None = None,
    what: str = "items",
) -> list[dict[str, Any]]:
    """Every item of a paginated Veracode HAL list (`_embedded.<key>`, `page.total_pages`).
    Raises VeracodeLookupError on any non-200 page."""
    items: list[dict[str, Any]] = []
    for page in range(_VERACODE_MAX_PAGES):
        r = veracode_request("GET", endpoint, api_id, api_key,
                             params={**(params or {}), "size": 100, "page": page})
        if r.status_code != 200:
            hint = {401: " (authentication failed - check credentials)",
                    403: " (permission denied - insufficient role/access)"}.get(r.status_code, "")
            raise VeracodeLookupError(
                f"Failed to list {what}: HTTP {r.status_code}{hint} - {(r.text or '')[:200]}")
        body = r.json()
        items.extend(_sca_embedded_items(body, key))
        page_meta = body.get("page", {}) if isinstance(body, dict) else {}
        if page >= (page_meta.get("total_pages") or 1) - 1:
            break
    return items


def _find_workspace_by_name(
    org_name: str,
    api_id: str,
    api_key: str,
    log: Callable[[str], None] = tprint,
) -> str | None:
    """Workspace id, or None when no workspace has that name.
    Raises VeracodeLookupError when the lookup itself failed."""
    try:
        workspaces = _veracode_list_all(
            "/srcclr/v3/workspaces", "workspaces", api_id, api_key,
            params={"filter[workspace]": org_name}, what="workspaces",
        )
    except VeracodeLookupError as exc:
        log(f"  [ERROR] {exc}")
        raise
    for ws in workspaces:
        if ws.get("name") == org_name:
            ws_id = ws.get("id")
            if not ws_id:
                log(f"  [WARNING] Workspace '{org_name}' matched but has no id in response - skipping")
                continue
            return ws_id
    return None


def create_veracode_workspace(
    org_name: str,
    api_id: str,
    api_key: str,
    log: Callable[[str], None] = tprint,
) -> str | None:
    try:
        existing_id = _find_workspace_by_name(org_name, api_id, api_key, log)
        if existing_id:
            return existing_id

        try:
            r = veracode_request("POST", "/srcclr/v3/workspaces", api_id, api_key, json={"name": org_name})
        except (requests.exceptions.Timeout, requests.exceptions.ConnectionError) as exc:
            # Not retried (POST may have been applied): resolve by name below.
            log(f"  [INFO] Workspace create for '{org_name}' did not answer ({type(exc).__name__}) - "
                f"checking whether it was created")
        else:
            if r.status_code in (409, 422):
                log(f"  [INFO] Workspace '{org_name}' already exists ({r.status_code}) - looking it up")
            elif r.status_code in (502, 504):
                log(f"  [INFO] Workspace create for '{org_name}' returned {r.status_code} - "
                    f"checking whether it was created")
            elif r.status_code not in (200, 201):
                log(f"  [ERROR] Failed to create workspace: {r.status_code} - {r.text[:200]}")
                return None

        for _ in range(3):
            workspace_id = _find_workspace_by_name(org_name, api_id, api_key, log)
            if workspace_id:
                return workspace_id
            time.sleep(1)
        log(f"  [ERROR] Workspace created but not found after 3 lookup attempts for: {org_name}")
        return None
    except Exception as exc:
        log(f"  [ERROR] create_veracode_workspace: {exc}")
        return None


def list_veracode_agents(workspace_id: str, api_id: str, api_key: str) -> list[dict[str, Any]] | None:
    """All agents of the workspace (every page), or None if listing failed."""
    try:
        return _veracode_list_all(f"/srcclr/v3/workspaces/{workspace_id}/agents", "agents",
                                  api_id, api_key, what="agents")
    except Exception:
        return None


def create_veracode_agent_token(
    workspace_id: str,
    org_name: str,
    api_id: str,
    api_key: str,
    log: Callable[[str], None] = tprint,
) -> str | None:
    try:
        suffix = "-agt"
        max_org_len = 20 - len(suffix)
        truncated_org = org_name[:max_org_len]
        if not truncated_org or not truncated_org[0].isalpha():
            truncated_org = "gh" + truncated_org[:max_org_len - 2]
        agent_name = f"{truncated_org}{suffix}"

        existing_agents = list_veracode_agents(workspace_id, api_id, api_key)
        if existing_agents is None:
            log(f"  [ERROR] Could not list agents for workspace {workspace_id} - aborting token creation")
            return None

        for agent in existing_agents:
            if agent.get("name") == agent_name:
                agent_id = agent.get("id")
                if not agent_id:
                    log(f"  [WARNING] Agent '{agent_name}' matched but has no id in response - skipping")
                    continue
                regen = veracode_request(
                    "POST",
                    f"/srcclr/v3/workspaces/{workspace_id}/agents/{agent_id}/token:regenerate",
                    api_id, api_key,
                )
                if regen.status_code == 200:
                    return _agent_access_token(regen, "token:regenerate", log)
                # Never log the body: it may carry a token.
                log(f"  [ERROR] token:regenerate failed: HTTP {regen.status_code}")
                return None

        r = veracode_request(
            "POST",
            f"/srcclr/v3/workspaces/{workspace_id}/agents",
            api_id, api_key,
            json={"name": agent_name, "agent_type": "CLI"},
        )
        if r.status_code not in (200, 201):
            log(f"  [ERROR] Failed to create agent: HTTP {r.status_code}")
            return None
        return _agent_access_token(r, "agent create", log)
    except Exception as exc:
        log(f"  [ERROR] create_veracode_agent_token: {type(exc).__name__}")
        return None


def _agent_access_token(r: requests.Response, what: str, log: Callable[[str], None]) -> str | None:
    """access_token from an agent create/regenerate response, either top-level
    or under `token`. Only the response's key names are ever logged, never values."""
    try:
        body = r.json() if r.content else None
    except ValueError:
        body = None
    if not isinstance(body, dict):
        log(f"  [ERROR] {what}: empty or non-JSON response")
        return None
    nested = body.get("token")
    access_token = body.get("access_token") or (nested.get("access_token") if isinstance(nested, dict) else None)
    if isinstance(access_token, str) and access_token:
        return access_token
    log(f"  [ERROR] {what}: no access_token in response (keys: {sorted(body)})")
    return None


# ---------------------------------------------------------------------------
# Veracode Identity API - Team management
# ---------------------------------------------------------------------------

_veracode_teams_cache: dict[str, dict[str, str]] = {}  # api_id -> {team_name: team_id}


_veracode_teams_lock = threading.Lock()


def _find_veracode_team_by_name(
    team_name: str,
    api_id: str,
    api_key: str,
    log: Callable[[str], None] = tprint,
    refresh: bool = False,
) -> str | None:
    """Identity API team_id, or None when no team has that name.

    The full team list (every page; the API has no name filter) is fetched
    once per run and cached; refresh=True re-reads it (e.g. after a 409).
    Raises VeracodeLookupError when the list call failed."""
    with _veracode_teams_lock:
        index = _veracode_teams_cache.get(api_id)
        if index is None or refresh:
            try:
                teams = _veracode_list_all(
                    "/api/authn/v2/teams", "teams", api_id, api_key,
                    params={"all_for_org": "true"}, what="Veracode teams (Identity API)",
                )
            except VeracodeLookupError as exc:
                log(f"  [ERROR] {exc}")
                raise
            index = {}
            for team in teams:
                name, tid = team.get("team_name"), team.get("team_id")
                if name and tid:
                    index.setdefault(name, tid)
            _veracode_teams_cache[api_id] = index
        return index.get(team_name)


def _remember_veracode_team(api_id: str, team_name: str, team_id: str) -> None:
    with _veracode_teams_lock:
        index = _veracode_teams_cache.get(api_id)
        if index is not None:
            index[team_name] = team_id


def create_veracode_team(
    team_name: str,
    api_id: str,
    api_key: str,
    log: Callable[[str], None] = tprint,
) -> str | None:
    try:
        try:
            r = veracode_request(
                "POST", "/api/authn/v2/teams", api_id, api_key,
                json={"team_name": team_name},
            )
        except (requests.exceptions.Timeout, requests.exceptions.ConnectionError) as exc:
            # Not retried (POST may have been applied): resolve by name below.
            log(f"  [INFO] Team create for '{team_name}' did not answer ({type(exc).__name__}) - "
                f"checking whether it was created")
            r = None
        if r is None:
            pass
        elif r.status_code in (200, 201):
            body = r.json()
            tid = body.get("team_id")
            if tid:
                _remember_veracode_team(api_id, team_name, tid)
                return tid
            log(f"  [WARNING] Team POST succeeded but no team_id in response: {str(body)[:200]}")
        elif r.status_code == 409:
            log(f"  [INFO] Team '{team_name}' already exists (409 conflict)")
        elif r.status_code in (502, 504):
            log(f"  [INFO] Team create for '{team_name}' returned {r.status_code} - "
                f"checking whether it was created")
        else:
            log(f"  [ERROR] Failed to create team '{team_name}': {r.status_code} - {r.text[:200]}")
            return None

        for _ in range(3):
            tid = _find_veracode_team_by_name(team_name, api_id, api_key, log, refresh=True)
            if tid:
                return tid
            time.sleep(1)
        log(f"  [ERROR] Team created/exists but not found after lookup for: {team_name}")
        return None
    except Exception as exc:
        log(f"  [ERROR] create_veracode_team: {exc}")
        return None


def ensure_veracode_team(
    team_name: str,
    api_id: str,
    api_key: str,
    log: Callable[[str], None] = tprint,
) -> tuple[str | None, str]:
    try:
        existing_id = _find_veracode_team_by_name(team_name, api_id, api_key, log)
    except VeracodeLookupError:
        return None, "error"
    if existing_id:
        return existing_id, "already_exists"

    new_id = create_veracode_team(team_name, api_id, api_key, log)
    if new_id:
        return new_id, "created"
    return None, "error"


_SA_TEMPLATE_FIELD_RE = re.compile(r"\{([^}]*)\}")


_SA_SAFE_TOKEN_RE = re.compile(r"[^A-Za-z0-9._-]+")


def _validate_sa_template(template: str, label: str, *, require_email: bool = False) -> str | None:
    if not template or not template.strip():
        return f"{label} cannot be empty"
    fields = _SA_TEMPLATE_FIELD_RE.findall(template)
    bad = [f for f in fields if f not in ("org", "team")]
    if bad:
        return f"{label} contains unsupported placeholder(s): {', '.join(bad)} (allowed: {{org}}, {{team}})"
    if require_email:
        if "@" not in template or template.startswith("@") or template.endswith("@"):
            return f"{label} must be a valid email template (e.g. 'appsec+veracode-{{org}}@company.com')"
    return None


def _render_sa_template(template: str, org: str, team: str) -> str:
    safe_org = _SA_SAFE_TOKEN_RE.sub("-", org.strip()).strip("-") or "org"
    safe_team = _SA_SAFE_TOKEN_RE.sub("-", team.strip()).strip("-") or safe_org
    return template.format(org=safe_org, team=safe_team)


def _list_veracode_roles(api_id: str, api_key: str) -> set[str] | None:
    try:
        roles = _veracode_list_all("/api/authn/v2/roles", "roles", api_id, api_key, what="Veracode roles")
    except VeracodeLookupError:
        return None
    return {str(r["role_name"]) for r in roles if r.get("role_name")}


def _find_veracode_user_by_username(
    user_name: str,
    api_id: str,
    api_key: str,
    log: Callable[[str], None] = tprint,
) -> dict[str, Any] | None:
    try:
        users = _veracode_list_all(
            "/api/authn/v2/users",
            "users",
            api_id,
            api_key,
            params={"user_name": user_name},
            what="Veracode users (Identity API)",
        )
    except VeracodeLookupError as exc:
        log(f"  [ERROR] {exc}")
        raise
    target = user_name.lower()
    for user in users:
        if str(user.get("user_name") or "").lower() == target and user.get("user_id"):
            return user
    return None


def _get_veracode_user(user_id: str, api_id: str, api_key: str) -> dict[str, Any] | None:
    r = veracode_request("GET", f"/api/authn/v2/users/{quote(user_id)}", api_id, api_key)
    if r.status_code != 200:
        return None
    body = r.json() if r.content else None
    return body if isinstance(body, dict) else None


def _extract_veracode_error_message(r: requests.Response) -> str:
    try:
        body = r.json() if r.content else None
    except ValueError:
        body = None
    if isinstance(body, dict):
        msg = body.get("message") or body.get("error") or body.get("error_description")
        if isinstance(msg, str) and msg.strip():
            return msg.strip()[:200]
    return f"HTTP {r.status_code}"


def _is_org_service_account_name(user_name: str, org: str) -> bool:
    """The org name is the whole username, or its first/last part (veracode-sa-acme, sa-gh-acme, acme-ci)."""
    u, o = user_name.lower(), org.lower()
    return bool(o) and (u == o or any(u.endswith(d + o) or u.startswith(o + d) for d in "-_."))


def find_other_org_service_accounts(
    org: str,
    user_name: str,
    team_ids: list[str],
    api_id: str,
    api_key: str,
) -> list[str]:
    """Usernames of accounts in the org's team(s) that are named for the org but aren't user_name, e.g.
    sa-gh-acme when the template now gives veracode-sa-acme. Raises VeracodeLookupError if a search failed."""
    found: set[str] = set()
    for tid in team_ids:
        for user in _veracode_list_all("/api/authn/v2/users/search", "users", api_id, api_key,
                                       params={"team_id": tid}, what="users of the org's Veracode team"):
            name = str(user.get("user_name") or "")
            if name and name.lower() != user_name.lower() and _is_org_service_account_name(name, org):
                found.add(name)
    return sorted(found)


def ensure_veracode_service_account(
    user_name: str,
    email_address: str,
    team_id: str | list[str],
    roles: tuple[str, ...],
    api_id: str,
    api_key: str,
    log: Callable[[str], None] = tprint,
    org: str = "",
) -> tuple[str | None, str]:
    """(user_id, action). action "other_name:<a,b>" (no user_id) when the account doesn't exist but the
    org's team already has an account named for the org: a username template change would otherwise
    create a second account per org and move the org secrets to it."""
    try:
        existing = _find_veracode_user_by_username(user_name, api_id, api_key, log)
    except VeracodeLookupError:
        return None, "error"

    desired_roles = [{"role_name": r} for r in roles]
    team_ids = [team_id] if isinstance(team_id, str) else list(team_id)
    desired_teams = [{"team_id": t} for t in team_ids]

    if existing is None and org:
        try:
            others = find_other_org_service_accounts(org, user_name, team_ids, api_id, api_key)
        except VeracodeLookupError as exc:
            log(f"  [ERROR] Could not check for existing service accounts of {org}, not creating '{user_name}': {exc}")
            return None, "error"
        if others:
            log(f"  [ERROR] {org} already has service account(s) {', '.join(others)} - not creating '{user_name}' "
                f"(use --sa-username-template to match the existing name)")
            return None, "other_name:" + ",".join(others)

    if existing is None:
        payload = {
            "user_name": user_name,
            "email_address": email_address,
            "first_name": "GitHub",
            "last_name": user_name[:64],
            "active": True,
            "ip_restricted": False,
            "permissions": [{"permission_name": "apiUser"}],
            "roles": desired_roles,
            "teams": desired_teams,
        }
        try:
            r = veracode_request("POST", "/api/authn/v2/users", api_id, api_key, json=payload)
        except (requests.exceptions.Timeout, requests.exceptions.ConnectionError) as exc:
            log(f"  [INFO] Service account create for '{user_name}' did not answer ({type(exc).__name__}) - checking if created")
            r = None
        if r is not None:
            if r.status_code in (200, 201):
                body = r.json() if r.content else {}
                uid = body.get("user_id") if isinstance(body, dict) else None
                if uid:
                    return str(uid), "created"
            elif r.status_code == 409:
                log(f"  [INFO] Service account '{user_name}' already exists (409 conflict)")
            elif r.status_code not in (502, 504):
                log(f"  [ERROR] Failed to create service account '{user_name}': HTTP {r.status_code} - {_extract_veracode_error_message(r)}")
                return None, "error"

        for _ in range(3):
            try:
                found = _find_veracode_user_by_username(user_name, api_id, api_key, log)
            except VeracodeLookupError:
                return None, "error"
            if found and found.get("user_id"):
                return str(found["user_id"]), "created"
            time.sleep(1)
        log(f"  [ERROR] Service account '{user_name}' created/exists but not found after lookup")
        return None, "error"

    user_id = str(existing["user_id"])
    detail = _get_veracode_user(user_id, api_id, api_key) or existing
    current_roles = {
        str(item.get("role_name"))
        for item in (detail.get("roles") or [])
        if isinstance(item, dict) and item.get("role_name")
    }
    current_teams = {
        str(item.get("team_id"))
        for item in (detail.get("teams") or [])
        if isinstance(item, dict) and item.get("team_id")
    }
    is_active = bool(detail.get("active", True))
    if is_active and current_roles == set(roles) and current_teams == set(team_ids):
        return user_id, "already_current"

    update_payload = {
        "active": True,
        "roles": desired_roles,
        "teams": desired_teams,
    }
    r = veracode_request(
        "PUT",
        f"/api/authn/v2/users/{quote(user_id)}",
        api_id,
        api_key,
        params={"partial": "true"},
        json=update_payload,
    )
    if r.status_code in (200, 204):
        return user_id, "updated"
    log(f"  [ERROR] Failed to update service account '{user_name}': HTTP {r.status_code} - {_extract_veracode_error_message(r)}")
    return None, "error"


_DEFAULT_SA_AUDIT_WARN_DAYS = 30


_TZ_OFFSET_RE = re.compile(r"([+-]\d{2})(\d{2})$")


def _parse_veracode_timestamp(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    s = value.strip()
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    else:
        s = _TZ_OFFSET_RE.sub(r"\1:\2", s)
    try:
        dt = datetime.fromisoformat(s)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def get_veracode_user_credential_expiry(
    user_id: str,
    api_id: str,
    api_key: str,
    log: Callable[[str], None] = tprint,
) -> dict[str, Any]:
    try:
        r = veracode_request(
            "GET",
            f"/api/authn/v2/api_credentials/user_id/{quote(user_id)}",
            api_id,
            api_key,
        )
    except Exception as exc:
        log(f"  [WARNING] Could not read credential expiry for user {user_id}: {type(exc).__name__}")
        return {"status": "error", "expiration_ts": None, "days_remaining": None}
    if r.status_code == 404:
        return {"status": "no_credentials", "expiration_ts": None, "days_remaining": None}
    if r.status_code != 200:
        log(
            f"  [WARNING] Credential expiry lookup for user {user_id} returned HTTP {r.status_code} - "
            f"{_extract_veracode_error_message(r)}"
        )
        return {"status": "error", "expiration_ts": None, "days_remaining": None}
    try:
        body = r.json() if r.content else None
    except ValueError:
        body = None
    if not isinstance(body, dict):
        return {"status": "no_credentials", "expiration_ts": None, "days_remaining": None}
    raw_ts = body.get("expiration_ts") or body.get("expiration_date")
    dt = _parse_veracode_timestamp(raw_ts)
    if dt is None:
        return {"status": "no_credentials", "expiration_ts": raw_ts, "days_remaining": None}
    days_remaining = int((dt - datetime.now(timezone.utc)).total_seconds() // 86400)
    return {
        "status": "expired" if days_remaining < 0 else "active",
        "expiration_ts": raw_ts,
        "days_remaining": days_remaining,
    }


def verify_veracode_credentials(
    sa_api_id: str,
    sa_api_key: str,
    log: Callable[[str], None] = tprint,
) -> bool:
    # New accounts can take up to a minute to authenticate (Identity API docs).
    delays = (2, 4, 8, 16, 30)
    for attempt in range(len(delays) + 1):
        try:
            r = veracode_request("GET", "/api/authn/v2/users/self", sa_api_id, sa_api_key)
        except Exception as exc:
            log(f"  [ERROR] Generated credential smoke test failed: {type(exc).__name__}")
            return False
        if r.status_code in (200, 403):
            return True
        if r.status_code == 401 and attempt < len(delays):
            time.sleep(delays[attempt])
            continue
        log(f"  [ERROR] Generated credential smoke test rejected (HTTP {r.status_code})")
        return False
    return False


def audit_veracode_service_account(
    user_name: str,
    team_name: str,
    roles: tuple[str, ...],
    warn_days: int,
    api_id: str,
    api_key: str,
    log: Callable[[str], None] = tprint,
    org: str = "",
) -> dict[str, Any]:
    try:
        user = _find_veracode_user_by_username(user_name, api_id, api_key, log)
    except VeracodeLookupError as exc:
        return {"user_name": user_name, "team_name": team_name, "status": "error", "error": str(exc)}
    if user is None and org:
        try:
            team_ids = [tid for tid in (_find_veracode_team_by_name(t, api_id, api_key, log=log)
                                        for t in normalize_teams_for_cli(team_name).split(",") if t) if tid]
            others = find_other_org_service_accounts(org, user_name, team_ids, api_id, api_key)
        except VeracodeLookupError as exc:
            return {"user_name": user_name, "team_name": team_name, "status": "error", "error": str(exc)}
        if others:
            return {"user_name": user_name, "team_name": team_name, "status": "other_name", "existing": others,
                    "expiration_ts": None, "days_remaining": None}
    if user is None:
        return {
            "user_name": user_name,
            "team_name": team_name,
            "status": "missing",
            "expiration_ts": None,
            "days_remaining": None,
        }
    user_id = str(user["user_id"])
    detail = _get_veracode_user(user_id, api_id, api_key) or user
    current_roles = {
        str(item.get("role_name"))
        for item in (detail.get("roles") or [])
        if isinstance(item, dict) and item.get("role_name")
    }
    current_team_names = {
        str(item.get("team_name"))
        for item in (detail.get("teams") or [])
        if isinstance(item, dict) and item.get("team_name")
    }
    is_active = bool(detail.get("active", True))
    drift_reasons: list[str] = []
    if not is_active:
        drift_reasons.append("inactive")
    if current_roles != set(roles):
        drift_reasons.append("roles_mismatch")
    if current_team_names and current_team_names != set(normalize_teams_for_cli(team_name).split(",")):
        drift_reasons.append("team_mismatch")

    expiry = get_veracode_user_credential_expiry(user_id, api_id, api_key, log)
    exp_status = expiry["status"]
    days_remaining = expiry["days_remaining"]
    if exp_status == "no_credentials":
        status = "no_credentials"
    elif exp_status == "expired":
        status = "expired"
    elif exp_status == "active" and days_remaining is not None and days_remaining <= warn_days:
        status = "expiring"
    elif exp_status == "error":
        status = "expiry_check_error"
    elif drift_reasons:
        status = "drift"
    else:
        status = "ok"

    result: dict[str, Any] = {
        "user_name": user_name,
        "user_id": user_id,
        "team_name": team_name,
        "status": status,
        "expiration_ts": expiry["expiration_ts"],
        "days_remaining": days_remaining,
    }
    if drift_reasons:
        result["drift"] = drift_reasons
    return result


def generate_veracode_user_credentials(
    user_id: str,
    api_id: str,
    api_key: str,
    log: Callable[[str], None] = tprint,
) -> tuple[str, str] | None:
    try:
        r = veracode_request(
            "POST",
            f"/api/authn/v2/api_credentials/user_id/{quote(user_id)}",
            api_id,
            api_key,
            json={},
        )
    except Exception as exc:
        log(f"  [ERROR] generate_veracode_user_credentials: {type(exc).__name__}")
        return None
    if r.status_code not in (200, 201):
        log(f"  [ERROR] Failed to generate API credentials for user {user_id}: HTTP {r.status_code} - {_extract_veracode_error_message(r)}")
        return None
    try:
        body = r.json() if r.content else None
    except ValueError:
        body = None
    if not isinstance(body, dict):
        log(f"  [ERROR] API credential generation returned empty or non-JSON response for user {user_id}")
        return None
    new_api_id = body.get("api_id")
    new_api_secret = body.get("api_secret")
    if isinstance(new_api_id, str) and new_api_id and isinstance(new_api_secret, str) and new_api_secret:
        return new_api_id, new_api_secret
    log(f"  [ERROR] API credential response missing api_id/api_secret (keys: {sorted(body)})")
    return None


# ---------------------------------------------------------------------------
# Veracode SCA API - Team <-> Workspace association
# ---------------------------------------------------------------------------

def add_team_to_workspace(
    workspace_id: str,
    team_id: str,
    api_id: str,
    api_key: str,
    log: Callable[[str], None] = tprint,
) -> tuple[bool, str]:
    """
    Associate a Veracode team with an SCA agent-based workspace so the team can
    see that workspace's scan results. Idempotent: PUT re-adds cleanly.

    Returns (success, action): 'linked' | 'already_linked' | 'error'.

    PUT /srcclr/v3/workspaces/{id}/teams/{teamId} (SCA Agent API spec, addTeam).
    team_id must be the SCA team id, not the Identity API team_id.
    """
    try:
        r = veracode_request(
            "PUT",
            f"/srcclr/v3/workspaces/{workspace_id}/teams/{team_id}",
            api_id, api_key,
        )
        if r.status_code in (200, 201, 204):
            return True, "linked"
        if r.status_code == 409:
            return True, "already_linked"
        log(f"  [ERROR] Link team {team_id} -> workspace {workspace_id}: "
            f"{r.status_code} - {r.text[:200]}")
        return False, "error"
    except Exception as exc:
        log(f"  [ERROR] add_team_to_workspace: {exc}")
        return False, "error"


def _sca_embedded_items(body: Any, key: str) -> list[dict[str, Any]]:
    """Items of a HAL list response (`_embedded.<key>`), tolerant of key naming."""
    embedded = body.get("_embedded", {}) if isinstance(body, dict) else {}
    items = embedded.get(key)
    if items is None:
        items = next((v for v in embedded.values() if isinstance(v, list)), [])
    return [i for i in items if isinstance(i, dict)]


def _find_sca_team_id(
    team_name: str,
    api_id: str,
    api_key: str,
    log: Callable[[str], None] = tprint,
    attempts: int = 1,
    wait_seconds: int = 10,
) -> str | None:
    """Resolve the SCA Agent API team id (GET /srcclr/v3/teams?name=...).

    The SCA API uses its own team ids, not the Identity API team_id (UUID), so
    linking must use this id. A team created moments ago may take a short
    time to appear here, hence the optional retries.
    """
    for attempt in range(1, attempts + 1):
        for page in range(_VERACODE_MAX_PAGES):
            r = veracode_request(
                "GET", "/srcclr/v3/teams", api_id, api_key,
                params={"name": team_name, "size": 100, "page": page},
            )
            if r.status_code in (401, 403):
                msg = f"SCA teams lookup denied ({r.status_code}) - check Veracode credentials/roles"
                log(f"  [ERROR] {msg}")
                raise VeracodeLookupError(msg)
            if r.status_code != 200:
                msg = f"SCA teams lookup failed: {r.status_code} - {(r.text or '')[:200]}"
                log(f"  [ERROR] {msg}")
                raise VeracodeLookupError(msg)
            body = r.json()
            for team in _sca_embedded_items(body, "teams"):
                if team.get("name") == team_name and team.get("id") not in (None, ""):
                    return str(team["id"])
            page_meta = body.get("page", {}) if isinstance(body, dict) else {}
            if page >= (page_meta.get("total_pages") or 1) - 1:
                break
        if attempt < attempts:
            log(f"  [INFO] Team '{team_name}' not visible in SCA yet - retrying in {wait_seconds}s "
                f"({attempt}/{attempts - 1})")
            time.sleep(wait_seconds)
    return None


def _workspace_has_team(
    workspace_id: str,
    sca_team_id: str,
    api_id: str,
    api_key: str,
    log: Callable[[str], None] = tprint,
) -> bool | None:
    """True/False if the workspace already has the team; None if unknown."""
    try:
        teams = _veracode_list_all(f"/srcclr/v3/workspaces/{workspace_id}/teams", "teams",
                                   api_id, api_key, what=f"teams of workspace {workspace_id}")
    except VeracodeLookupError as exc:
        log(f"  [WARNING] {exc}")
        return None
    return any(str(t.get("id")) == sca_team_id for t in teams)


def team_link_status(
    org_name: str,
    team_name: str,
    api_id: str,
    api_key: str,
    log: Callable[[str], None] = tprint,
) -> str:
    """Dry run: 'already_linked', 'would_link', or 'would_link_if_not_linked' when the workspace or team doesn't
    exist yet or a lookup failed. Reads only."""
    try:
        workspace_id = _find_workspace_by_name(org_name, api_id, api_key, log)
        team_id = _find_sca_team_id(team_name, api_id, api_key, log) if workspace_id else None
    except VeracodeLookupError:
        return "would_link_if_not_linked"
    if not workspace_id or not team_id:
        return "would_link_if_not_linked"
    linked = _workspace_has_team(workspace_id, team_id, api_id, api_key, log)
    return "already_linked" if linked else "would_link" if linked is False else "would_link_if_not_linked"


def ensure_team_linked_to_workspace(
    org_name: str,
    team_name: str,
    api_id: str,
    api_key: str,
    workspace_id: str | None = None,
    team_id: str | None = None,
    log: Callable[[str], None] = tprint,
    wait_for_team: bool = False,
) -> tuple[bool, str]:
    """
    Link `team_name` to the SCA workspace named `org_name`. Resolves the
    workspace id by name if it was not captured this run. Creates neither the
    workspace nor the team.

    team_id, if given, must be an SCA Agent API team id. Identity API team ids
    (UUIDs from /api/authn/v2/teams) are rejected by the SCA API with 404, so
    by default the SCA id is resolved by name. wait_for_team retries that
    lookup for a team created moments ago.

    Returns (success, action): 'linked' | 'already_linked' | 'error' |
    'workspace_not_found' | 'team_not_found'.
    """
    if not workspace_id:
        try:
            workspace_id = _find_workspace_by_name(org_name, api_id, api_key, log)
        except VeracodeLookupError:
            return False, "error"
        if not workspace_id:
            return False, "workspace_not_found"
    if not team_id:
        try:
            team_id = _find_sca_team_id(
                team_name, api_id, api_key, log,
                attempts=4 if wait_for_team else 1,
            )
        except VeracodeLookupError:
            return False, "error"
        if not team_id:
            return False, "team_not_found"
    if _workspace_has_team(workspace_id, team_id, api_id, api_key, log):
        return True, "already_linked"
    return add_team_to_workspace(workspace_id, team_id, api_id, api_key, log)
