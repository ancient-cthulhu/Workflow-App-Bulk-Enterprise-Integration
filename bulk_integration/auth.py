from __future__ import annotations

import http.client
import json
import os
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from .core import _VERACODE_MAX_PAGES, AppToken, env
from .http import parse_retry_after


# ---------------------------------------------------------------------------
# GitHub App auth: one installation token per org, minted on demand and cached
# ---------------------------------------------------------------------------
class AppAuthError(RuntimeError):
    """The GitHub App could not get a token (bad key/ID, suspended, API error)."""


class AppNotInstalledError(AppAuthError):
    """The GitHub App is not installed on the org."""


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None  # never forward the JWT/token; a 3xx surfaces as HTTPError


def _load_app_private_key(value: str) -> str:
    """PEM text, a one-line PEM with literal \\n (common in .env files), or a path to a .pem file."""
    text = value.strip()
    if "-----BEGIN" not in text:
        path = Path(text).expanduser()
        if not path.is_file():
            raise AppAuthError("GITHUB_APP_PRIVATE_KEY must be a PEM private key or the path to a .pem file")
        text = path.read_text(encoding="utf-8").strip()
    if "\\n" in text and "\n" not in text:
        text = text.replace("\\n", "\n")
    return text + "\n"


class GitHubAppAuth:
    """Installation tokens for a GitHub App installed on many orgs.

    JWT (RS256) -> GET /orgs/{org}/installation -> POST
    /app/installations/{id}/access_tokens. Tokens are cached per org and
    re-minted REFRESH_MARGIN seconds before their 1h expiry. Thread-safe.
    """

    REFRESH_MARGIN = 600  # renew 10 min early so a long git push or paginated read never outlives the token
    JWT_TTL = 540  # GitHub rejects app JWTs that live longer than 10 min
    TIMEOUT = 30

    def __init__(self, app_id: str, private_key: str, api_base: str, user_agent: str = "github-app-auth"):
        self.app_id = str(app_id).strip()
        self.private_key = private_key
        self.api_base = api_base.rstrip("/")
        self.user_agent = user_agent
        self._lock = threading.Lock()
        self._org_locks: dict = {}
        self._jwt: tuple = ("", 0.0)
        self._installation_ids: dict = {}
        self._tokens: dict = {}
        self._not_installed: dict = {}
        self._enterprise_installation_ids: dict = {}
        self._enterprise_tokens: dict = {}
        self._enterprise_not_installed: dict = {}
        self._app: dict = {}
        self._opener = urllib.request.build_opener(_NoRedirect())

    @classmethod
    def from_env(cls, api_base: str, user_agent: str = "github-app-auth") -> "GitHubAppAuth | None":
        """None when neither GITHUB_APP_ID nor GITHUB_APP_PRIVATE_KEY is set (PAT fallback)."""
        app_id = (os.environ.get("GITHUB_APP_ID") or "").strip()
        key = os.environ.get("GITHUB_APP_PRIVATE_KEY") or ""
        if not app_id and not key.strip():
            return None
        if not app_id or not key.strip():
            raise AppAuthError("set both GITHUB_APP_ID and GITHUB_APP_PRIVATE_KEY")
        auth = cls(app_id, _load_app_private_key(key), api_base, user_agent)
        auth.jwt()  # fail fast on a bad key or a missing PyJWT
        return auth

    # -- JWT --------------------------------------------------------------- #
    def jwt(self) -> str:
        with self._lock:
            token, exp = self._jwt
            if token and exp - time.time() > 60:
                return token
            try:
                import jwt as pyjwt
            except ImportError:
                raise AppAuthError("GitHub App auth needs PyJWT with crypto: pip install 'PyJWT[crypto]>=2.15.1'") from None
            now = int(time.time())
            payload = {"iat": now - 60, "exp": now + self.JWT_TTL, "iss": self.app_id}  # iat back-dated for clock skew
            try:
                token = pyjwt.encode(payload, self.private_key, algorithm="RS256")
            except Exception as e:  # bad PEM, wrong key type
                raise AppAuthError(f"cannot sign the GitHub App JWT: {type(e).__name__}") from None
            token = token.decode() if isinstance(token, bytes) else token
            self._jwt = (token, float(now + self.JWT_TTL))
            return token

    # -- HTTP -------------------------------------------------------------- #
    def _call(self, method: str, path: str, bearer: str | Callable[[], str] | None, ok404: bool = False):
        url = path if path.startswith(("https://", "http://")) else self.api_base + path
        if not url.startswith(self.api_base + "/"):
            raise AppAuthError(f"refusing to send credentials outside {self.api_base}")
        for attempt in range(4):
            headers = {
                "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": "2022-11-28",
                "User-Agent": self.user_agent,
            }
            tok = bearer() if callable(bearer) else bearer
            if tok:
                headers["Authorization"] = f"Bearer {tok}"
            req = urllib.request.Request(url, data=b"" if method == "POST" else None, method=method, headers=headers)
            try:
                with self._opener.open(req, timeout=self.TIMEOUT) as resp:
                    raw = resp.read()
                    try:
                        return (json.loads(raw) if raw else None), resp.headers
                    except ValueError as e:
                        raise AppAuthError(f"{method} {path}: invalid JSON response: {e}") from None
            except urllib.error.HTTPError as e:
                status, hdrs, raw = e.code, e.headers, e.read()
            except (OSError, http.client.HTTPException) as e:
                if attempt == 3:
                    raise AppAuthError(f"{method} {path}: network error: {e}") from None
                time.sleep(2**attempt)
                continue
            if status == 404 and ok404:
                return None, hdrs
            retry_after = parse_retry_after(hdrs, default=0)
            limited = status == 429 or (status == 403 and (retry_after > 0 or hdrs.get("X-RateLimit-Remaining") == "0"))
            if attempt < 3 and (status >= 500 or limited):
                wait = retry_after if retry_after > 0 else 2**attempt
                if hdrs.get("X-RateLimit-Remaining") == "0" and (hdrs.get("X-RateLimit-Reset") or "").isdigit():
                    wait = int(hdrs["X-RateLimit-Reset"]) - int(time.time()) + 1
                time.sleep(min(max(wait, 1), 300))
                continue
            try:
                msg = json.loads(raw).get("message", "")
            except (ValueError, AttributeError):
                msg = raw[:200].decode(errors="replace")
            raise AppAuthError(f"{method} {path}: HTTP {status} {msg}".rstrip())
        raise AppAuthError(f"{method} {path}: gave up after retries")

    def _org_lock(self, key: str) -> threading.Lock:
        with self._lock:
            return self._org_locks.setdefault(key, threading.Lock())

    # -- App / installations ----------------------------------------------- #
    def app(self) -> dict:
        """GET /app: validates the App ID and key; slug and html_url for messages."""
        with self._lock:
            if self._app:
                return self._app
        try:
            info = self._call("GET", "/app", self.jwt)[0] or {}
        except AppAuthError as e:
            if "HTTP 401" in str(e) or "HTTP 404" in str(e):  # GitHub: "Integration not found"
                raise AppAuthError(f"{e} (check GITHUB_APP_ID matches the private key, and the clock)") from None
            raise
        with self._lock:
            self._app = info
            return self._app

    def installation_id(self, org: str) -> int:
        key = org.lower()
        if key in self._not_installed:
            raise AppNotInstalledError(self._not_installed[key])
        if key not in self._installation_ids:
            data, _ = self._call("GET", f"/orgs/{urllib.parse.quote(org)}/installation", self.jwt, ok404=True)
            if not data or not data.get("id"):
                self.app()  # a wrong App ID also 404s here: report that, not "not installed"
                self._not_installed[key] = (
                    f"GitHub App {self.app_id} is not installed on org '{org}'; install it on the org "
                    f"({self._app.get('html_url') or 'App settings'}/installations/new) and re-run"
                )
                raise AppNotInstalledError(self._not_installed[key])
            if data.get("suspended_at"):
                self._not_installed[key] = f"GitHub App {self.app_id} installation on org '{org}' is suspended"
                raise AppNotInstalledError(self._not_installed[key])
            self._installation_ids[key] = int(data["id"])
        return self._installation_ids[key]

    def installed_orgs(self) -> list:
        """Logins of every org the App is installed on (not suspended), for 'all orgs' runs."""
        orgs: list[str] = []
        seen: set[str] = set()
        url = "/app/installations?per_page=100"
        for _ in range(_VERACODE_MAX_PAGES):
            if not url:
                break
            data, hdrs = self._call("GET", url, self.jwt)
            for inst in data or []:
                account = inst.get("account") or {}
                login = account.get("login")
                if inst.get("target_type") == "Organization" and not inst.get("suspended_at") and login:
                    key = login.lower()
                    self._installation_ids[key] = int(inst["id"])
                    if key not in seen:
                        seen.add(key)
                        orgs.append(login)
            m = re.search(r'<([^>]+)>;\s*rel="next"', hdrs.get("Link") or "")
            url = m.group(1) if m else ""
        return orgs

    def installed_enterprises(self) -> list[str]:
        enterprises: list[str] = []
        seen: set[str] = set()
        url = "/app/installations?per_page=100"
        for _ in range(_VERACODE_MAX_PAGES):
            if not url:
                break
            data, hdrs = self._call("GET", url, self.jwt)
            for inst in data or []:
                account = inst.get("account") or {}
                slug = account.get("slug") or account.get("login")
                if inst.get("target_type") == "Enterprise" and not inst.get("suspended_at") and slug:
                    key = slug.lower()
                    self._enterprise_installation_ids[key] = int(inst["id"])
                    if key not in seen:
                        seen.add(key)
                        enterprises.append(slug)
            m = re.search(r'<([^>]+)>;\s*rel="next"', hdrs.get("Link") or "")
            url = m.group(1) if m else ""
        return enterprises

    def enterprise_installation_id(self, enterprise: str) -> int:
        key = enterprise.lower()
        if key in self._enterprise_not_installed:
            raise AppNotInstalledError(self._enterprise_not_installed[key])
        if key not in self._enterprise_installation_ids:
            data, _ = self._call(
                "GET", f"/enterprises/{urllib.parse.quote(enterprise)}/installation", self.jwt, ok404=True,
            )
            if data and data.get("id"):
                if data.get("suspended_at"):
                    self._enterprise_not_installed[key] = (
                        f"GitHub App {self.app_id} installation on enterprise '{enterprise}' is suspended"
                    )
                    raise AppNotInstalledError(self._enterprise_not_installed[key])
                self._enterprise_installation_ids[key] = int(data["id"])
            else:
                self.app()
                self.installed_enterprises()
                if key not in self._enterprise_installation_ids:
                    self._enterprise_not_installed[key] = (
                        f"GitHub App {self.app_id} is not installed on enterprise '{enterprise}'; "
                        f"install it on the enterprise account and re-run"
                    )
                    raise AppNotInstalledError(self._enterprise_not_installed[key])
        return self._enterprise_installation_ids[key]

    # -- Installation tokens ----------------------------------------------- #
    def _cached(self, key: str):
        entry = self._tokens.get(key)
        return entry if entry and entry[1] - time.time() > self.REFRESH_MARGIN else None

    def token(self, org: str) -> str:
        """A valid installation token (ghs_...) for org, minted at most once per ~50 min."""
        return self._entry(org)[0]

    def permissions(self, org: str) -> dict:
        """Permissions granted to the org's token, e.g. {'contents': 'write', 'workflows': 'write'}."""
        return dict(self._entry(org)[2])

    def _entry(self, org: str):
        key = org.lower()
        entry = self._cached(key)
        if entry:
            return entry
        with self._org_lock(key):  # one mint per org even with many worker threads
            entry = self._cached(key)
            if entry:
                return entry
            for attempt in (0, 1):
                inst = self.installation_id(org)
                try:
                    data, _ = self._call("POST", f"/app/installations/{inst}/access_tokens", self.jwt)
                    break
                except AppAuthError as e:
                    if attempt == 0 and "HTTP 404" in str(e):  # uninstalled and maybe reinstalled since lookup
                        self._installation_ids.pop(key, None)
                        continue
                    raise AppAuthError(f"cannot mint a token for org '{org}': {e}") from None
            token = (data or {}).get("token")
            if not token:
                raise AppAuthError(f"cannot mint a token for org '{org}': no token in the response")
            try:
                expires = self._epoch((data or {}).get("expires_at"))
            except (TypeError, ValueError):
                expires = time.time() + 3600
            entry = (token, expires, (data or {}).get("permissions") or {})
            self._tokens[key] = entry
            return entry

    def invalidate(self, org: str) -> None:
        key = org.lower()
        with self._org_lock(key):
            self._tokens.pop(key, None)

    def register_installation(self, org: str, installation_id: int | None = None) -> None:
        key = org.lower()
        with self._org_lock(key):
            self._not_installed.pop(key, None)
            self._tokens.pop(key, None)
            if installation_id is not None:
                self._installation_ids[key] = int(installation_id)
            else:
                self._installation_ids.pop(key, None)

    def _cached_enterprise(self, key: str):
        entry = self._enterprise_tokens.get(key)
        return entry if entry and entry[1] - time.time() > self.REFRESH_MARGIN else None

    def enterprise_token(self, enterprise: str) -> str:
        return self._enterprise_entry(enterprise)[0]

    def enterprise_permissions(self, enterprise: str) -> dict:
        return dict(self._enterprise_entry(enterprise)[2])

    def _enterprise_entry(self, enterprise: str):
        key = enterprise.lower()
        entry = self._cached_enterprise(key)
        if entry:
            return entry
        with self._org_lock(f"enterprise:{key}"):
            entry = self._cached_enterprise(key)
            if entry:
                return entry
            for attempt in (0, 1):
                inst = self.enterprise_installation_id(enterprise)
                try:
                    data, _ = self._call("POST", f"/app/installations/{inst}/access_tokens", self.jwt)
                    break
                except AppAuthError as e:
                    if attempt == 0 and "HTTP 404" in str(e):
                        self._enterprise_installation_ids.pop(key, None)
                        continue
                    raise AppAuthError(f"cannot mint a token for enterprise '{enterprise}': {e}") from None
            token = (data or {}).get("token")
            if not token:
                raise AppAuthError(f"cannot mint a token for enterprise '{enterprise}': no token in the response")
            try:
                expires = self._epoch((data or {}).get("expires_at"))
            except (TypeError, ValueError):
                expires = time.time() + 3600
            entry = (token, expires, (data or {}).get("permissions") or {})
            self._enterprise_tokens[key] = entry
            return entry

    def invalidate_enterprise(self, enterprise: str) -> None:
        key = enterprise.lower()
        with self._org_lock(f"enterprise:{key}"):
            self._enterprise_tokens.pop(key, None)

    def bot_identity(self, token: str | None = None) -> tuple:
        """(login, noreply email) of the App's bot user, for commit authorship.
        Pass an installation token where anonymous API reads are disabled (GHES private mode)."""
        slug = self.app().get("slug") or ""
        if not slug:
            raise AppAuthError("GET /app returned no slug")
        login = f"{slug}[bot]"
        data, _ = self._call("GET", f"/users/{urllib.parse.quote(login)}", token, ok404=True)
        if not data or not data.get("id"):
            raise AppAuthError(f"cannot look up the bot user {login}")
        return login, f"{data['id']}+{login}@users.noreply.github.com"

    @staticmethod
    def _epoch(value) -> float:
        """Epoch seconds from GitHub's ISO-8601 timestamp ('2026-01-01T00:00:00Z')."""
        from datetime import datetime as _datetime

        return _datetime.fromisoformat(str(value).replace("Z", "+00:00")).timestamp()


@dataclass(frozen=True)
class GitHubLogin:
    """How a run signs in to GitHub: a GitHub App (an installation token per org, refreshed on 401) or a PAT.
    `--enterprise` is discovery, not sign-in: GraphQL with a PAT, the Enterprise Apps API with the App."""

    app: GitHubAppAuth | None
    token: str = ""

    @property
    def kind(self) -> str:
        return "app" if self.app is not None else "pat"

    def token_for(self, org: str) -> str:
        if self.app is None:
            return self.token
        return AppToken(self.app.token(org), self.app, org)

    def enterprise_token(self, enterprise: str | None) -> str:
        if self.app is None or not enterprise:
            raise RuntimeError("Enterprise token requires GitHub App auth and an enterprise slug")
        return AppToken(self.app.enterprise_token(enterprise), self.app, enterprise, enterprise=True)


def github_login_from_env(api_base: str, token_env: str) -> tuple[GitHubLogin | None, str]:
    """The GitHub App when GITHUB_APP_ID and GITHUB_APP_PRIVATE_KEY are set, else the PAT in token_env."""
    try:
        app = GitHubAppAuth.from_env(api_base, "veracode-workflow-rollout-helper")
    except AppAuthError as exc:
        return None, f"GitHub App auth: {exc}"
    if app is not None:
        return GitHubLogin(app), ""
    token = env(token_env) or ""
    if not token:
        return None, f"Set GITHUB_APP_ID and GITHUB_APP_PRIVATE_KEY, or {token_env}."
    return GitHubLogin(None, token), ""
