from __future__ import annotations

import random
import re
import sys
import time
from typing import Any
from urllib.parse import quote

import requests

from .auth import AppAuthError, GitHubAppAuth, GitHubLogin
from .core import tprint
from .http import _MAX_RATE_LIMIT_TOTAL_WAIT, _RATE_LIMIT_MAX_ATTEMPTS, _fault_backoff, paginate_list, request

# ---------------------------------------------------------------------------
# Org discovery
# ---------------------------------------------------------------------------

# GitHub kills any GraphQL request that takes >10s server-side and returns
# 502/504 "We couldn't respond to your request in time" (and bills extra
# points for it). A timed-out page is retried from the SAME cursor with a
# halved page size, so progress is never lost and a large enterprise degrades
# to smaller pages instead of failing discovery.
_ORG_PAGE_SIZE_DEFAULT = 100          # GraphQL max for first/last


_ORG_PAGE_SIZE_MIN = 5


_ORG_PAGE_MAX_ATTEMPTS = 8            # consecutive failures on one page before giving up


_GRAPHQL_TIMEOUT_MARKERS = ("couldn't respond to your request in time", "timeout", "timedout")


class OrgDiscoveryError(RuntimeError):
    """Org discovery failed in a way that is not 'slug wrong / no orgs'."""


def _warn_if_discovery_incomplete(
    found: int,
    hidden: int,
    duplicates: int,
    total_first: int | None,
    total_last: int | None,
) -> None:
    """Compare what pagination returned with GitHub's organizations.totalCount
    and warn (never stop) if the list cannot be verified as complete."""
    problems: list[str] = []
    if total_first is None or total_last is None:
        problems.append("GitHub did not return organizations.totalCount, so completeness "
                        "cannot be verified")
    else:
        if total_first != total_last:
            problems.append(f"totalCount changed during pagination ({total_first} -> "
                            f"{total_last}); orgs were added or removed mid-run")
        if found + hidden != total_last:
            problems.append(f"GitHub reports totalCount={total_last} but pagination returned "
                            f"{found} visible + {hidden} hidden = {found + hidden}")
    if duplicates:
        problems.append(f"{duplicates} duplicate org(s) seen across pages (list shifted "
                        f"during pagination)")
    if hidden:
        problems.append(f"{hidden} org(s) are hidden from this token (usually SAML SSO not "
                        f"authorized for the PAT on those orgs) and will NOT be processed")

    if not problems:
        tprint(f"[OK] Discovery verified complete: {found} orgs == totalCount {total_last}")
        return
    tprint("  [WARNING] Org discovery could not be verified as complete:\n"
           + "\n".join(f"    - {p}" for p in problems))
    tprint("  [WARNING] Orgs not in the discovered list are out of scope for this run. "
           "Re-run, or review out/orgs.txt and use --orgs-file.")


def graphql_url_for(api_base: str) -> str:
    """GitHub.com: api.github.com/graphql. GHES: https://HOST/api/graphql
    (NOT /api/v3/graphql). GHE.com data residency: api.SUB.ghe.com/graphql."""
    base = api_base.rstrip("/")
    if "api.github.com" in base:
        return "https://api.github.com/graphql"
    if base.endswith("/api/v3"):
        return base[: -len("/v3")] + "/graphql"
    return f"{base}/graphql"


def _looks_like_graphql_timeout(errors: list[Any]) -> bool:
    for e in errors:
        text = f"{(e or {}).get('type', '')} {(e or {}).get('message', '')}".lower()
        if any(m in text for m in _GRAPHQL_TIMEOUT_MARKERS):
            return True
    return False


def _graphql_rate_limited(errors: list[Any]) -> bool:
    return any(isinstance(e, dict) and str(e.get("type", "")).upper() == "RATE_LIMITED" for e in errors)


def _graphql_reset_wait(r: requests.Response) -> float:
    """Seconds until X-RateLimit-Reset (+ jitter), capped; 60s when unknown."""
    reset_hdr = r.headers.get("X-RateLimit-Reset") or r.headers.get("x-ratelimit-reset")
    try:
        base = float(reset_hdr) - time.time() + 1 if reset_hdr else 60.0
    except ValueError:
        base = 60.0
    base = min(max(base, 1.0), float(_MAX_RATE_LIMIT_TOTAL_WAIT))
    return base + random.uniform(0, 5.0)


def list_orgs_graphql(
    api_base: str,
    token: str,
    enterprise: str,
    page_size: int = _ORG_PAGE_SIZE_DEFAULT,
) -> list[str] | None:
    """Return all org logins in the enterprise.

    After pagination the result is checked against GitHub's totalCount and a
    warning is printed if it cannot be verified complete.

    Returns None only when GitHub says the enterprise is not visible (wrong
    slug or missing read:enterprise). Raises OrgDiscoveryError on timeouts or
    other failures that persist after adaptive retries.
    """
    graphql_url = graphql_url_for(api_base)
    query = """
    query($enterprise: String!, $first: Int!, $cursor: String) {
      enterprise(slug: $enterprise) {
        organizations(first: $first, after: $cursor) {
          totalCount
          nodes { login }
          pageInfo { hasNextPage endCursor }
        }
      }
    }
    """
    page_size = max(_ORG_PAGE_SIZE_MIN, min(int(page_size), _ORG_PAGE_SIZE_DEFAULT))
    all_orgs: list[str] = []
    seen: set[str] = set()
    skipped_null = 0
    duplicates = 0
    total_first: int | None = None
    total_last: int | None = None
    cursor: str | None = None
    attempts = 0
    rate_limit_waits = 0
    page_no = 0

    def fail_or_backoff(reason: str, shrink: bool) -> None:
        nonlocal attempts, page_size
        attempts += 1
        if attempts >= _ORG_PAGE_MAX_ATTEMPTS:
            raise OrgDiscoveryError(
                f"Enterprise org discovery failed on page {page_no + 1} after {attempts} attempts "
                f"(last: {reason}; page size {page_size}; {len(all_orgs)} orgs fetched so far). "
                f"Retry later, or pass --orgs-file to bypass discovery."
            )
        if shrink and page_size > _ORG_PAGE_SIZE_MIN:
            new_size = max(_ORG_PAGE_SIZE_MIN, page_size // 2)
            tprint(f"  [GRAPHQL] {reason} at page size {page_size}; retrying same page "
                   f"with page size {new_size} (attempt {attempts + 1}/{_ORG_PAGE_MAX_ATTEMPTS})")
            page_size = new_size
        else:
            tprint(f"  [GRAPHQL] {reason}; retrying same page "
                   f"(attempt {attempts + 1}/{_ORG_PAGE_MAX_ATTEMPTS})")
        time.sleep(_fault_backoff(min(attempts - 1, 4)))

    while True:
        variables: dict[str, Any] = {"enterprise": enterprise, "first": page_size}
        if cursor:
            variables["cursor"] = cursor
        try:
            # max_retries=1: 5xx is handled here so a timed-out page is not
            # re-sent at the same size (each timeout costs extra points).
            # 403/429 rate limits are still retried inside request().
            r = request("POST", graphql_url, token, max_retries=1, graphql=True,
                        json={"query": query, "variables": variables})
        except requests.exceptions.Timeout:
            fail_or_backoff("client-side timeout", shrink=True)
            continue
        except requests.exceptions.RequestException as exc:
            fail_or_backoff(f"network error: {str(exc)[:80]}", shrink=False)
            continue

        if r.status_code in (502, 504):
            fail_or_backoff(f"HTTP {r.status_code} (GitHub 10s GraphQL timeout)", shrink=True)
            continue
        if r.status_code >= 500:
            fail_or_backoff(f"HTTP {r.status_code}", shrink=False)
            continue
        if r.status_code in (401, 403):
            raise OrgDiscoveryError(
                f"GraphQL returned HTTP {r.status_code}: {r.text[:200]}. "
                f"Check the token and its 'read:enterprise' scope / SSO authorization."
            )
        if r.status_code != 200:
            raise OrgDiscoveryError(f"GraphQL returned HTTP {r.status_code}: {r.text[:200]}")

        try:
            payload = r.json()
        except ValueError:
            fail_or_backoff("non-JSON response", shrink=False)
            continue

        errors = payload.get("errors") or []
        ent = (payload.get("data") or {}).get("enterprise")
        conn = (ent or {}).get("organizations")
        remaining = r.headers.get("X-RateLimit-Remaining") or r.headers.get("x-ratelimit-remaining")
        if _graphql_rate_limited(errors) or (conn is None and str(remaining).strip() == "0"):
            # GraphQL reports an exhausted budget as HTTP 200 + errors[RATE_LIMITED];
            # wait for the window to reset and re-request the same cursor.
            rate_limit_waits += 1
            if rate_limit_waits > _RATE_LIMIT_MAX_ATTEMPTS:
                raise OrgDiscoveryError(
                    f"GraphQL rate limit still exhausted after {rate_limit_waits - 1} waits "
                    f"({len(all_orgs)} orgs fetched so far). Retry later or pass --orgs-file."
                )
            wait = _graphql_reset_wait(r)
            tprint(f"  [GRAPHQL] Rate limited on page {page_no + 1}; waiting {wait:.0f}s for the "
                   f"limit to reset ({rate_limit_waits}/{_RATE_LIMIT_MAX_ATTEMPTS})")
            time.sleep(wait)
            continue
        if conn is None:
            if _looks_like_graphql_timeout(errors):
                fail_or_backoff("GraphQL timeout error", shrink=True)
                continue
            if ent is None:
                # NOT_FOUND / FORBIDDEN on the enterprise itself: slug or scope.
                if errors:
                    tprint(f"  [GRAPHQL] {'; '.join(str(e.get('message', e))[:160] for e in errors[:3])}")
                if all_orgs:
                    raise OrgDiscoveryError(
                        f"Enterprise became unreadable mid-pagination after {len(all_orgs)} orgs."
                    )
                return None
            raise OrgDiscoveryError(f"Unexpected GraphQL response: {str(payload)[:300]}")

        # Partial data: GitHub nulls individual nodes it will not show this
        # token (e.g. SAML SSO not authorized for that org) and lists them in
        # `errors`. Keep the visible orgs instead of discarding the whole run.
        for node in conn.get("nodes") or []:
            login = (node or {}).get("login")
            if not login:
                skipped_null += 1
                continue
            if login in seen:
                duplicates += 1
                continue
            seen.add(login)
            all_orgs.append(login)

        tc = conn.get("totalCount")
        if isinstance(tc, int):
            if total_first is None:
                total_first = tc
            total_last = tc

        attempts = 0
        rate_limit_waits = 0
        page_no += 1
        page_info = conn.get("pageInfo") or {}
        if not page_info.get("hasNextPage"):
            break
        next_cursor = page_info.get("endCursor")
        if not next_cursor or next_cursor == cursor:
            raise OrgDiscoveryError(
                f"GraphQL reported hasNextPage but no new cursor after {len(all_orgs)} orgs."
            )
        cursor = next_cursor
        if page_no % 10 == 0:
            tprint(f"  [GRAPHQL] ...{len(all_orgs)} orgs discovered so far")

    if not all_orgs and not skipped_null:
        return None
    _warn_if_discovery_incomplete(len(all_orgs), skipped_null, duplicates,
                                  total_first, total_last)
    return all_orgs or None


_ORG_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,99}$")


def _read_orgs_file(orgs_file: str) -> list[str]:
    """Read, validate, and deduplicate org logins from a file (one per line)."""
    try:
        with open(orgs_file, encoding="utf-8-sig") as f:
            raw = [ln.strip() for ln in f if ln.strip() and not ln.strip().startswith("#")]
    except OSError as exc:
        raise OrgDiscoveryError(f"Could not read orgs file '{orgs_file}': {exc}") from exc
    if not raw:
        raise OrgDiscoveryError(f"Orgs file '{orgs_file}' contains no valid org names")

    orgs: list[str] = []
    seen: set[str] = set()
    invalid: list[str] = []
    dupes = 0
    for name in raw:
        if not _ORG_NAME_RE.match(name) or ".." in name:
            invalid.append(name)
            continue
        if name in seen:
            dupes += 1
            continue
        seen.add(name)
        orgs.append(name)
    if invalid:
        sample = ", ".join(repr(x) for x in invalid[:5])
        raise OrgDiscoveryError(
            f"Orgs file '{orgs_file}' contains {len(invalid)} invalid org name(s): {sample}"
        )
    if dupes:
        tprint(f"  [WARNING] Removed {dupes} duplicate org(s) from {orgs_file}")
    return orgs


def list_enterprise_installable_orgs(api_base: str, enterprise: str, token: str) -> list[str]:
    url = f"{api_base}/enterprises/{quote(enterprise)}/apps/installable_organizations"
    orgs = [
        o["login"]
        for o in paginate_list(url, token, params={"per_page": 100})
        if "login" in o
    ]
    return orgs


def list_orgs_for_app(
    api_base: str,
    app: GitHubAppAuth,
    enterprise: str | None,
    orgs_file: str | None,
) -> list[str]:
    if enterprise:
        print(f"Discovering orgs via Enterprise Apps API: /enterprises/{enterprise}/apps/installable_organizations")
        try:
            ent_tok = GitHubLogin(app).enterprise_token(enterprise)
            orgs = list_enterprise_installable_orgs(api_base, enterprise, ent_tok)
        except (AppAuthError, RuntimeError) as exc:
            raise OrgDiscoveryError(
                f"Cannot list installable orgs for enterprise '{enterprise}': {exc}"
            ) from None
        if not orgs:
            raise OrgDiscoveryError(f"Enterprise '{enterprise}' returned no installable organizations")
        print(f"[OK] Found {len(orgs)} orgs via Enterprise Apps API")
        return orgs
    if orgs_file:
        print(f"Reading orgs from file: {orgs_file}")
        orgs = _read_orgs_file(orgs_file)
        print(f"[OK] Found {len(orgs)} orgs from file")
        return orgs
    print("Discovering orgs via /app/installations (every org the GitHub App is installed on)")
    try:
        orgs = app.installed_orgs()
    except AppAuthError as exc:
        raise OrgDiscoveryError(f"Cannot list the GitHub App's installations: {exc}") from None
    if not orgs:
        raise OrgDiscoveryError("The GitHub App is not installed on any organization")
    print(f"[OK] Found {len(orgs)} orgs with the GitHub App installed")
    return orgs


def list_orgs(api_base: str, token: str, enterprise: str | None, orgs_file: str | None) -> list[str]:
    errors: list[str] = []

    if enterprise:
        print(f'Discovering orgs via enterprise GraphQL: enterprise(slug: "{enterprise}")')
        try:
            orgs = list_orgs_graphql(api_base, token, enterprise)
            if orgs:
                print(f"[OK] Found {len(orgs)} orgs via GraphQL")
                return orgs
            print("\n[ERROR] Enterprise GraphQL returned 0 organizations", file=sys.stderr)
            for line in [
                f"Enterprise slug '{enterprise}' may be wrong, or token lacks 'read:enterprise' scope.",
                "Verify: gh auth status",
                f"Check:  https://github.com/enterprises/{enterprise}",
                "Retry without --enterprise to see accessible orgs: python bulk_integrator.py --dry-run",
            ]:
                print(f"  {line}", file=sys.stderr)
            raise OrgDiscoveryError(f"Enterprise '{enterprise}' returned no organizations")
        except OrgDiscoveryError:
            raise
        except requests.exceptions.RequestException as exc:
            raise OrgDiscoveryError(f"Network/API error accessing enterprise: {exc}") from exc
        except Exception as exc:
            raise OrgDiscoveryError(f"Enterprise API failed: {exc}") from exc

    if orgs_file:
        print(f"Reading orgs from file: {orgs_file}")
        orgs = _read_orgs_file(orgs_file)
        print(f"[OK] Found {len(orgs)} orgs from file")
        return orgs

    try:
        print("Discovering orgs via /user/orgs (all orgs the token user belongs to)")
        orgs = [
            o["login"]
            for o in paginate_list(f"{api_base}/user/orgs", token, params={"per_page": 100})
            if "login" in o
        ]
        if orgs:
            print(f"[OK] Found {len(orgs)} orgs via user API")
            return orgs
        errors.append("User API returned no orgs")
    except Exception as exc:
        errors.append(f"User API failed: {exc}")

    print("\n[ERROR] Unable to determine org list. Tried:", file=sys.stderr)
    for i, error in enumerate(errors, 1):
        print(f"   {i}. {error}", file=sys.stderr)
    print("\nTroubleshooting:", file=sys.stderr)
    print("  - Ensure GITHUB_TOKEN is set with a valid token", file=sys.stderr)
    print("  - Verify token has 'read:org' scope", file=sys.stderr)
    print("  - Provide --enterprise <slug> if using GHEC", file=sys.stderr)
    print("  - Provide --orgs-file <path> with one org per line", file=sys.stderr)
    raise OrgDiscoveryError("Unable to determine org list. See errors above.")
