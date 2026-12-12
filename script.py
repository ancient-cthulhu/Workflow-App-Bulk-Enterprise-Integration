from __future__ import annotations

import argparse
import copy
import csv
import fnmatch
import functools
import http.client
import json
import os
import random
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from base64 import b64decode, b64encode
from collections import deque
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from http import cookiejar
from pathlib import Path
from typing import Any, Literal
from urllib.parse import quote

import requests
import yaml

APP_SLUG = "veracode-workflow-app"
INTEGRATION_REPO_NAME = "veracode"
INTEGRATION_SOURCE_URL = "https://github.com/veracode/github-actions-integration.git"
API_VER = "2022-11-28"

# Teams injection walks lines (see _edit_uploadandscan_teams); every pattern
# here is anchored to a single line, so nothing can backtrack across lines.
_UAS_USES_RE = re.compile(
    r"^[ \t]*(?:-[ \t]+)?uses:[ \t]*[\"']?veracode/(?:veracode-)?uploadandscan-action@",
    re.IGNORECASE,
)
_UAS_USES_VALUE_RE = re.compile(r"^veracode/(?:veracode-)?uploadandscan-action@", re.IGNORECASE)
_WITH_KEY_RE = re.compile(r"^[ \t]*(?:-[ \t]+)?(?P<key>with)[ \t]*:[ \t]*(?:#.*)?$")
_TEAMS_KEY_RE = re.compile(r"^(?P<prefix>[ \t]*teams[ \t]*:)(?P<rest>.*)$")
_INLINE_COMMENT_RE = re.compile(r"[ \t]+#")
# Spelled with chr() so no editor/tool can turn the escape into a raw CR.
_CRLF = chr(13) + chr(10)
_EOL_CHARS = _CRLF

_VERACODE_SECRET_NAMES: tuple[str, ...] = (
    "VERACODE_API_ID",
    "VERACODE_API_KEY",
    "VERACODE_AGENT_TOKEN",
)
_DEFAULT_SA_ROLES: tuple[str, ...] = (
    "uploadapi",
    "apisubmitanyscan",
    "resultsapi",
)
_DEFAULT_SA_USERNAME_TEMPLATE = "sa-gh-{org}"

# Required actions under the "selected" policy (actions/* skipped when github_owned_allowed is true).
_REQUIRED_ACTION_PATTERNS: tuple[str, ...] = (
    "actions/checkout@*",
    "actions/download-artifact@*",
    "actions/setup-java@*",
    "actions/upload-artifact@*",
    "android-actions/setup-android@*",
    "flutter-actions/setup-flutter@*",
    "octokit/request-action@*",
    "veracode/container_iac_secrets_scanning@*",
    "veracode/github-actions-integration-helper@*",
    "veracode/uploadandscan-action@*",
    "veracode/veracode-flaws-to-issues@*",
    "veracode/Veracode-pipeline-scan-action@*",
    "veracode/veracode-pipeline-scan-results-to-sarif@*",
    "veracode/veracode-sca@*",
)

# actions/* patterns are satisfied by github_owned_allowed=true, so they do not
# need to appear in patterns_allowed.
_GITHUB_OWNED_PREFIX = "actions/"

_print_lock = threading.Lock()


# ---------------------------------------------------------------------------
# Global rate limiter (primary + secondary GitHub limits)
# ---------------------------------------------------------------------------
# See README "Rate Limits" for the full budget table and what is / is not
# modelled proactively.

# Safety margins:
_SAFE_FRACTION_HOURLY = 0.80          # 4,000/hour of 5,000
_SAFE_FRACTION_CONTENT_PER_MIN = 0.75 # 60/min of 80
_SAFE_FRACTION_CONTENT_PER_HOUR = 0.80  # 400/hour of 500
_SAFE_FRACTION_POINTS_PER_MIN = 0.80  # 720 points/min of 900

# Secondary-limit point costs (README: Rate Limits).
_POINTS_LIMIT_REST_PER_MIN = 900
_POINTS_LIMIT_GRAPHQL_PER_MIN = 2000
_POINT_COST_READ = 1
_POINT_COST_WRITE = 5

# Backstop against GitHub's 100 concurrent limit. --workers is not hard-capped.
_MAX_CONCURRENT_REQUESTS = 50

_MAX_BACKOFF_SLEEP_SECONDS = 300    # cap on any single backoff sleep
_MAX_RATE_LIMIT_TOTAL_WAIT = 3900   # cap on total wait for a window reset
_MAX_BRANCH_POLL_INTERVAL = 60      # ceiling for post-import branch poll backoff

_RATE_LIMIT_MAX_ATTEMPTS = 6        # rate-limit retries; 5xx/network use max_retries

# Veracode REST is 500/min per IP; we pace off 250 (README: Rate Limits).
_VERACODE_REST_LIMIT_PER_MIN = 500
_VERACODE_PACE_BASE_PER_MIN = 250
_VERACODE_SAFE_FRACTION_PER_MIN = 0.80  # 200/min
_VERACODE_MAX_CONCURRENT_REQUESTS = 4

_CONTENT_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})


class _SlidingWindow:
    """Thread-safe sliding window counter over `window_seconds`.

    Uses a deque so left-side pruning during long-running sessions is O(1)
    per removed item, rather than O(n) with list.pop(0).
    """
    __slots__ = ("window", "_events", "_lock")

    def __init__(self, window_seconds: float) -> None:
        self.window = window_seconds
        self._events: deque[float] = deque()
        self._lock = threading.Lock()

    def _prune_locked(self, cutoff: float) -> None:
        events = self._events
        while events and events[0] < cutoff:
            events.popleft()

    def add(self) -> None:
        now = time.monotonic()
        with self._lock:
            self._events.append(now)
            self._prune_locked(now - self.window)

    def count(self) -> int:
        cutoff = time.monotonic() - self.window
        with self._lock:
            self._prune_locked(cutoff)
            return len(self._events)

    def oldest_in_window(self) -> float | None:
        cutoff = time.monotonic() - self.window
        with self._lock:
            self._prune_locked(cutoff)
            return self._events[0] if self._events else None


class _WeightedSlidingWindow:
    """Sliding window where each event carries a point cost; count() sums costs."""
    __slots__ = ("window", "_events", "_total", "_lock")

    def __init__(self, window_seconds: float) -> None:
        self.window = window_seconds
        self._events: deque[tuple[float, int]] = deque()
        self._total = 0
        self._lock = threading.Lock()

    def _prune_locked(self, cutoff: float) -> None:
        events = self._events
        while events and events[0][0] < cutoff:
            self._total -= events.popleft()[1]

    def add(self, points: int) -> None:
        now = time.monotonic()
        with self._lock:
            self._events.append((now, points))
            self._total += points
            self._prune_locked(now - self.window)

    def count(self) -> int:
        cutoff = time.monotonic() - self.window
        with self._lock:
            self._prune_locked(cutoff)
            return self._total

    def oldest_in_window(self) -> float | None:
        cutoff = time.monotonic() - self.window
        with self._lock:
            self._prune_locked(cutoff)
            return self._events[0][0] if self._events else None


class _RateLimiter:
    """
    Global rate limiter shared across worker threads.

    Tracks:
      - hourly request count vs primary 5,000/hour budget
      - content-creating writes per minute and per hour
      - in-flight concurrent request count
    """
    def __init__(self) -> None:
        self.hourly = _SlidingWindow(3600)
        self.content_minute = _SlidingWindow(60)
        self.content_hour = _SlidingWindow(3600)
        self.points_minute = _WeightedSlidingWindow(60)
        self.graphql_points_minute = _WeightedSlidingWindow(60)
        self.concurrent = threading.Semaphore(_MAX_CONCURRENT_REQUESTS)

        self.hourly_cap = int(5000 * _SAFE_FRACTION_HOURLY)
        self.content_min_cap = int(80 * _SAFE_FRACTION_CONTENT_PER_MIN)
        self.content_hour_cap = int(500 * _SAFE_FRACTION_CONTENT_PER_HOUR)
        self.points_min_cap = int(_POINTS_LIMIT_REST_PER_MIN * _SAFE_FRACTION_POINTS_PER_MIN)
        self.graphql_points_min_cap = int(
            _POINTS_LIMIT_GRAPHQL_PER_MIN * _SAFE_FRACTION_POINTS_PER_MIN
        )
        # Guards hourly_cap, which observe_limit re-derives from the token's
        # real limit once the first response header arrives.
        self._limit_lock = threading.Lock()

        self._warn_lock = threading.Lock()
        self._last_warn_ts: float = 0.0

    def _warn(self, msg: str) -> None:
        now = time.monotonic()
        with self._warn_lock:
            if self._last_warn_ts and now - self._last_warn_ts < 10:
                return
            self._last_warn_ts = now
        tprint(msg)

    def acquire(self, method: str, graphql: bool = False) -> None:
        """Block until safe. `graphql` bills to the GraphQL bucket, not REST
        core hourly or REST content-creation, even though it is an HTTP POST.

        Caps are checked then incremented without a lock across both steps, so
        N workers can overshoot by at most N-1. The 0.75-0.80 safety fractions
        absorb that.
        """
        is_content = (not graphql) and method.upper() in _CONTENT_METHODS
        points = _POINT_COST_WRITE if method.upper() in _CONTENT_METHODS else _POINT_COST_READ
        if graphql:
            # Non-mutating GraphQL queries cost 1 point. This tool issues only
            # queries over GraphQL; if a mutation is ever added, charge 5.
            points = _POINT_COST_READ
        points_window = self.graphql_points_minute if graphql else self.points_minute
        points_cap = self.graphql_points_min_cap if graphql else self.points_min_cap
        points_label = "GraphQL" if graphql else "REST"

        # REST hourly primary budget (GraphQL uses its own hourly bucket)
        if not graphql:
            while True:
                with self._limit_lock:
                    hourly_cap = self.hourly_cap
                if self.hourly.count() < hourly_cap:
                    break
                oldest = self.hourly.oldest_in_window()
                wait = max((oldest + 3600) - time.monotonic(), 1.0) if oldest is not None else 5.0
                self._warn(f"  [RATE LIMIT] Hourly safe budget reached ({hourly_cap} req/hour). "
                           f"Waiting {int(wait)}s.")
                time.sleep(min(wait, 30))

        if is_content:
            # Per-minute content creation budget (the binding constraint)
            while True:
                if self.content_minute.count() < self.content_min_cap:
                    break
                oldest = self.content_minute.oldest_in_window()
                wait = max((oldest + 60) - time.monotonic(), 1.0) if oldest is not None else 2.0
                self._warn(f"  [RATE LIMIT] Content-write minute budget reached "
                           f"({self.content_min_cap}/min). Pacing for {wait:.1f}s.")
                time.sleep(min(wait, 10))

            # Per-hour content creation budget
            while True:
                if self.content_hour.count() < self.content_hour_cap:
                    break
                oldest = self.content_hour.oldest_in_window()
                wait = max((oldest + 3600) - time.monotonic(), 1.0) if oldest is not None else 30.0
                self._warn(f"  [RATE LIMIT] Content-write hourly budget reached "
                           f"({self.content_hour_cap}/hour). Waiting {int(wait)}s.")
                time.sleep(min(wait, 60))

        # Per-minute secondary points budget (REST and GraphQL are separate
        # buckets; see _POINTS_LIMIT_* above).
        while True:
            if points_window.count() + points <= points_cap:
                break
            oldest = points_window.oldest_in_window()
            wait = max((oldest + 60) - time.monotonic(), 1.0) if oldest is not None else 2.0
            self._warn(f"  [RATE LIMIT] {points_label} points-per-minute budget reached "
                       f"({points_cap} points/min). Pacing for {wait:.1f}s.")
            time.sleep(min(wait, 10))

        self.concurrent.acquire()
        if not graphql:
            self.hourly.add()
        points_window.add(points)
        if is_content:
            self.content_minute.add()
            self.content_hour.add()

    def release(self) -> None:
        self.concurrent.release()

    def observe_limit(self, limit: int, resource: str | None) -> None:
        """
        Re-derive the hourly cap from x-ratelimit-limit. No-op for a PAT on
        github.com (5000*0.8 == the 4000 default); only moves on --api-base
        (GHES), where the site admin sets the limit. 'core' resource only.
        """
        if limit <= 0:
            return
        if resource is not None and resource != "core":
            return
        new_cap = int(limit * _SAFE_FRACTION_HOURLY)
        with self._limit_lock:
            if new_cap == self.hourly_cap:
                return
            old_cap = self.hourly_cap
            self.hourly_cap = new_cap
        tprint(f"  [INFO] Adjusting hourly budget to {new_cap} "
               f"(GitHub reports a limit of {limit} for this token; was {old_cap}).")

    def snapshot(self) -> dict[str, Any]:
        return {
            "requests_last_hour": self.hourly.count(),
            "hourly_cap": self.hourly_cap,
            "content_writes_last_minute": self.content_minute.count(),
            "content_min_cap": self.content_min_cap,
            "content_writes_last_hour": self.content_hour.count(),
            "content_hour_cap": self.content_hour_cap,
            "points_last_minute": self.points_minute.count(),
            "points_min_cap": self.points_min_cap,
            "graphql_points_last_minute": self.graphql_points_minute.count(),
            "graphql_points_min_cap": self.graphql_points_min_cap,
        }


class _VeracodeRateLimiter:
    """Proactive pacing for Veracode REST. Separate counters from GitHub's."""
    def __init__(self) -> None:
        self.minute = _SlidingWindow(60)
        self.minute_cap = int(_VERACODE_PACE_BASE_PER_MIN * _VERACODE_SAFE_FRACTION_PER_MIN)
        self.concurrent = threading.Semaphore(_VERACODE_MAX_CONCURRENT_REQUESTS)

        self._total_lock = threading.Lock()
        self._total = 0

        self._warn_lock = threading.Lock()
        self._last_warn_ts: float = 0.0

    def _warn(self, msg: str) -> None:
        now = time.monotonic()
        with self._warn_lock:
            if self._last_warn_ts and now - self._last_warn_ts < 10:
                return
            self._last_warn_ts = now
        tprint(msg)

    def acquire(self) -> None:
        while True:
            if self.minute.count() < self.minute_cap:
                break
            oldest = self.minute.oldest_in_window()
            wait = max((oldest + 60) - time.monotonic(), 1.0) if oldest is not None else 2.0
            self._warn(f"  [RATE LIMIT] Veracode minute budget reached "
                       f"({self.minute_cap}/min). Pacing for {wait:.1f}s.")
            time.sleep(min(wait, 10))

        self.concurrent.acquire()
        self.minute.add()
        with self._total_lock:
            self._total += 1

    def release(self) -> None:
        self.concurrent.release()

    @property
    def total_requests(self) -> int:
        with self._total_lock:
            return self._total

    def snapshot(self) -> dict[str, Any]:
        return {
            "requests_last_minute": self.minute.count(),
            "minute_cap": self.minute_cap,
            "total_requests": self.total_requests,
            "documented_rest_limit_per_min": _VERACODE_REST_LIMIT_PER_MIN,
        }


_rate_limiter = _RateLimiter()
_veracode_rate_limiter = _VeracodeRateLimiter()


# ---------------------------------------------------------------------------
# Per-org output buffer
# ---------------------------------------------------------------------------

class OrgBuffer:
    def __init__(self, org: str, org_idx: int, total_orgs: int, flush_on_add: bool = False) -> None:
        self.org = org
        self.org_idx = org_idx
        self.total_orgs = total_orgs
        self.flush_on_add = flush_on_add
        self._lines: list[str] = []

    def add(self, msg: str) -> None:
        if self.flush_on_add:
            with _print_lock:
                print(msg, flush=True)
        else:
            self._lines.append(msg)

    def flush(self) -> None:
        if self.flush_on_add or not self._lines:
            return
        pct = (self.org_idx / self.total_orgs * 100) if self.total_orgs else 100.0
        header = f"\n[{self.org_idx}/{self.total_orgs} ({pct:.1f}%)] {self.org}"
        block = "\n".join([header] + self._lines)
        try:
            with _print_lock:
                print(block, flush=True)
        finally:
            self._lines.clear()


# ---------------------------------------------------------------------------
# Live progress display for parallel mode
# ---------------------------------------------------------------------------

class ProgressDisplay:
    def __init__(self, workers: int) -> None:
        self._active = workers > 1

    def start(self, org: str, idx: int, total: int) -> None:
        if not self._active:
            return
        pct = (idx / total * 100) if total else 100.0
        tprint(f"  --> [{idx}/{total} ({pct:.1f}%)] starting: {org}")

    def stop(self) -> None:
        pass


# ---------------------------------------------------------------------------
# Typed stats container
# ---------------------------------------------------------------------------

@dataclass
class RunStats:
    start_time: datetime = field(default_factory=datetime.now)
    end_time: datetime | None = None
    total_orgs: int = 0
    processed: int = 0
    repo_success: int = 0
    repo_fail: int = 0
    app_installed: int = 0
    app_newly_installed: int = 0
    app_install_failed: int = 0
    app_missing: int = 0
    self_app_installed: int = 0
    self_app_install_failed: int = 0
    secrets_success: int = 0
    secrets_fail: int = 0
    secrets_checked: int = 0
    secrets_all_exist: int = 0
    secrets_partial: int = 0
    secrets_all_missing: int = 0
    secrets_no_permission: int = 0
    yml_updated: int = 0
    yml_skipped: int = 0
    yml_failed: int = 0
    teams_updated: int = 0
    teams_kept: int = 0
    teams_skipped: int = 0
    teams_failed: int = 0
    teams_created_on_platform: int = 0
    teams_already_exist_on_platform: int = 0
    teams_create_failed_on_platform: int = 0
    teams_linked_to_workspace: int = 0
    teams_link_already: int = 0
    teams_link_failed: int = 0
    sa_created: int = 0
    sa_updated: int = 0
    sa_already_current: int = 0
    sa_rotated: int = 0
    sa_fresh_skipped: int = 0
    sa_expiring: int = 0
    sa_failed: int = 0
    default_branch_fixed: int = 0
    default_branch_ok: int = 0
    default_branch_failed: int = 0
    fix_repos_checked: int = 0
    fix_repos_remediated: int = 0
    fix_repos_skipped: int = 0
    reimports_done: int = 0
    reimports_failed: int = 0
    actions_allowed: int = 0
    actions_fixed: int = 0
    actions_fix_failed: int = 0
    actions_missing: int = 0
    actions_no_permission: int = 0
    orgs_failed: int = 0      # orgs with at least one failed step (retried by --continue)
    orgs_raised: int = 0      # orgs whose processing raised an unhandled exception


# Step failure counters; any > 0 (or orgs_failed > 0) exits with EXIT_FAILURES.
_FAILURE_COUNTERS: tuple[str, ...] = (
    "secrets_fail", "yml_failed", "teams_failed", "teams_create_failed_on_platform",
    "teams_link_failed", "sa_failed", "default_branch_failed", "reimports_failed",
    "app_install_failed", "self_app_install_failed", "actions_fix_failed", "orgs_raised",
)
EXIT_OK = 0
EXIT_FAILURES = 3
EXIT_INTERRUPTED = 130


def run_failure_count(stats: RunStats, import_requested: bool) -> int:
    """Failed steps/orgs in this run. A missing repo is only a failure when --import-repo was asked to fix it."""
    step_total = sum(getattr(stats, name) for name in _FAILURE_COUNTERS) + (stats.repo_fail if import_requested else 0)
    return max(step_total, stats.orgs_failed)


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


# ---------------------------------------------------------------------------
# Shared run context
# ---------------------------------------------------------------------------

class AppToken(str):
    def __new__(cls, value: str, app: GitHubAppAuth, org: str, *, enterprise: bool = False) -> AppToken:
        obj = super().__new__(cls, value)
        obj.app, obj.org, obj.is_enterprise = app, org, enterprise
        return obj

    def fresh(self) -> str:
        return self.app.enterprise_token(self.org) if self.is_enterprise else self.app.token(self.org)

    def invalidate(self) -> None:
        if self.is_enterprise:
            self.app.invalidate_enterprise(self.org)
        else:
            self.app.invalidate(self.org)


@dataclass
class RunContext:
    api_base: str
    web_base: str
    token: str
    do_apply_repo: bool
    do_set_secrets: bool
    do_set_teams: bool
    do_update_yml: bool
    do_create_teams: bool
    do_fix_repos: bool
    do_link_teams: bool
    dry_run: bool
    teams_mode: Literal["auto", "file", "hybrid", "none"]
    yml_content: str | None
    onboarding_yml_content: str | None
    teams_map: dict[str, str]
    team_prefix: str
    veracode_api_id: str | None
    veracode_api_key: str | None
    veracode_sa_api_id: str | None
    veracode_sa_api_key: str | None
    total_orgs: int
    report_path: Path
    checkpoint_file: Path
    do_iac_rbac: bool = True
    overwrite_teams: bool = False
    # Identity API (users, teams, API keys): VERACODE_ADMIN_API_* when set, else VERACODE_API_*.
    identity_api_id: str | None = None
    identity_api_key: str | None = None
    secret_visibility: str = "selected"
    app: GitHubAppAuth | None = None
    do_install_app: bool = False
    do_install_self: bool = False
    do_fix_actions_allowlist: bool = False
    enterprise: str | None = None
    app_client_id: str | None = None
    self_client_id: str | None = None
    self_app_slug: str | None = None
    do_provision_sa: bool = False
    do_audit_sa: bool = False
    do_skip_agent_token: bool = False
    rotate_expiring_days: int | None = None
    sa_email_template: str | None = None
    sa_username_template: str = _DEFAULT_SA_USERNAME_TEMPLATE
    sa_roles: tuple[str, ...] = _DEFAULT_SA_ROLES
    expiring_sa_rows: list[list[str]] = field(default_factory=list)
    stats: RunStats = field(default_factory=RunStats)
    stats_lock: threading.Lock = field(default_factory=threading.Lock)
    rows_lock: threading.Lock = field(default_factory=threading.Lock)
    report_lock: threading.Lock = field(default_factory=threading.Lock)
    checkpoint_lock: threading.Lock = field(default_factory=threading.Lock)
    missing_repo_rows: list[list[str]] = field(default_factory=list)
    missing_app_rows: list[list[str]] = field(default_factory=list)
    manual_links_rows: list[list[str]] = field(default_factory=list)
    actions_allowlist_rows: list[list[str]] = field(default_factory=list)
    completed_orgs: list[str] = field(default_factory=list)
    failed_orgs: list[str] = field(default_factory=list)
    checkpoint_meta: dict[str, Any] = field(default_factory=dict)
    stop_event: threading.Event = field(default_factory=threading.Event)

    def token_for(self, org: str) -> str:
        if self.app is None:
            return self.token
        return AppToken(self.app.token(org), self.app, org)

    def enterprise_token(self) -> str:
        if self.app is None or not self.enterprise:
            raise RuntimeError("Enterprise token requires GitHub App auth and an enterprise slug")
        return AppToken(self.app.enterprise_token(self.enterprise), self.app, self.enterprise, enterprise=True)

    def __post_init__(self) -> None:
        if self.do_set_secrets:
            if not self.do_skip_agent_token and (not self.veracode_api_id or not self.veracode_api_key):
                raise ValueError("do_set_secrets requires veracode_api_id and veracode_api_key")
            if self.do_provision_sa:
                if not self.identity_api_id or not self.identity_api_key:
                    raise ValueError("do_provision_sa requires identity_api_id and identity_api_key")
                if not self.sa_email_template:
                    raise ValueError("do_provision_sa requires sa_email_template")
            elif not self.veracode_sa_api_id or not self.veracode_sa_api_key:
                raise ValueError("do_set_secrets requires veracode_sa_api_id and veracode_sa_api_key")
        if self.do_create_teams:
            if not self.identity_api_id or not self.identity_api_key:
                raise ValueError("do_create_teams requires identity_api_id and identity_api_key")
        if self.do_link_teams:
            if not self.veracode_api_id or not self.veracode_api_key:
                raise ValueError("do_link_teams requires veracode_api_id and veracode_api_key")


# ---------------------------------------------------------------------------
# Utilities
# ---------------------------------------------------------------------------

def tprint(*args: Any, **kwargs: Any) -> None:
    with _print_lock:
        print(*args, **kwargs)


def env(name: str, default: str | None = None) -> str | None:
    v = os.getenv(name)
    return v if v not in (None, "") else default


def gh_headers(token: str) -> dict[str, str]:
    return {
        "Accept": "application/vnd.github+json",
        "Authorization": f"Bearer {token}",
        "X-GitHub-Api-Version": API_VER,
        "User-Agent": "veracode-workflow-rollout-helper",
    }


# ---------------------------------------------------------------------------
# Rate limit (shared across all threads)
# ---------------------------------------------------------------------------

def check_rate_limit(response: requests.Response) -> None:
    """
    Reactive check based on GitHub's response headers. The proactive
    _rate_limiter handles steady-state pacing; this catches edge cases where
    GitHub's reported remaining is lower than our local estimate (other tools
    sharing the token, or undisclosed secondary budgets).
    """
    remaining_hdr = response.headers.get("X-RateLimit-Remaining")
    reset_hdr = response.headers.get("X-RateLimit-Reset")

    limit_hdr = response.headers.get("X-RateLimit-Limit")
    if limit_hdr:
        try:
            _rate_limiter.observe_limit(
                int(limit_hdr), response.headers.get("X-RateLimit-Resource")
            )
        except ValueError:
            pass

    if not remaining_hdr or not reset_hdr:
        return

    try:
        remaining = int(remaining_hdr)
        reset_time = int(reset_hdr)
    except ValueError:
        return

    if remaining < 200 and remaining % 50 == 0:
        reset_dt = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(reset_time))
        tprint(f"  [INFO] Primary rate limit: {remaining} requests remaining (resets at {reset_dt})")

    # 403/429 waits are handled once by _retry_request/_rate_limit_wait.
    if response.status_code in (403, 429):
        return

    # Backstop: loop and re-check against x-ratelimit-reset rather than
    # proceeding after one truncated sleep. Total wait is bounded so a bogus
    # reset header cannot wedge the process.
    if remaining < 50:
        deadline = time.monotonic() + _MAX_RATE_LIMIT_TOTAL_WAIT
        while True:
            until_reset = reset_time - int(time.time())
            if until_reset <= 0:
                break
            if time.monotonic() >= deadline:
                tprint(f"  [RATE LIMIT] x-ratelimit-reset is still {until_reset}s out after waiting "
                       f"{_MAX_RATE_LIMIT_TOTAL_WAIT}s; treating it as unreliable and continuing.")
                break
            wait_seconds = until_reset + 5
            tprint(f"  [RATE LIMIT] GitHub reports {remaining} remaining; sleeping {wait_seconds}s "
                   f"until window reset to be safe.")
            time.sleep(min(wait_seconds, _MAX_BACKOFF_SLEEP_SECONDS))


# ---------------------------------------------------------------------------
# Unified retry core
# ---------------------------------------------------------------------------

def parse_retry_after(headers: Any, default: int = 60) -> int:
    """Parse Retry-After as delay-seconds or HTTP-date. Falls back to `default`."""
    raw = None
    try:
        raw = headers.get("Retry-After")
        if raw is None:
            raw = headers.get("retry-after")
    except AttributeError:
        return default
    if raw is None:
        return default

    raw = str(raw).strip()
    if not raw:
        return default

    try:
        return max(int(raw), 0)
    except ValueError:
        pass

    try:
        when = parsedate_to_datetime(raw)
    except (TypeError, ValueError, IndexError):
        return default
    if when is None:
        return default
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    return max(int((when - datetime.now(timezone.utc)).total_seconds()), 0)


def _is_primary_rate_limited(r: requests.Response) -> bool:
    """403/429 with x-ratelimit-remaining 0 is primary exhaustion, not a perms error."""
    if r.status_code not in (403, 429):
        return False
    remaining = r.headers.get("X-RateLimit-Remaining") or r.headers.get("x-ratelimit-remaining")
    if remaining is not None:
        try:
            if int(remaining) <= 0:
                return True
        except ValueError:
            pass
    return "api rate limit exceeded" in (r.text or "").lower()


def _rate_limit_wait(r: requests.Response, rl_attempt: int) -> float:
    """Wait before retrying a rate-limited response.

    Precedence per GitHub docs: Retry-After, then x-ratelimit-reset but only
    when remaining is 0, else a 60s floor. Escalates 2**attempt, capped, with
    upward-only jitter so the wait is never below what the server asked for.
    """
    base = float(parse_retry_after(r.headers, default=0))

    if base <= 0:
        remaining_hdr = (r.headers.get("X-RateLimit-Remaining")
                         or r.headers.get("x-ratelimit-remaining"))
        reset_hdr = r.headers.get("X-RateLimit-Reset") or r.headers.get("x-ratelimit-reset")
        exhausted = False
        reset_passed = False
        if remaining_hdr is not None:
            try:
                exhausted = int(remaining_hdr) <= 0
            except ValueError:
                exhausted = False
        if exhausted and reset_hdr:
            try:
                base = (int(reset_hdr) - time.time()) + 5
                reset_passed = base <= 0
            except ValueError:
                base = 0.0
        if reset_passed:
            # check_rate_limit() has already slept past the reset: retry
            # right away instead of adding the 60s floor on top.
            return random.uniform(0, 1.0)

    if base <= 0:
        base = 60.0

    escalated = min(base * (2 ** rl_attempt), float(_MAX_BACKOFF_SLEEP_SECONDS))
    return escalated + random.uniform(0, min(escalated * 0.25, 5.0))


def _fault_backoff(attempt: int) -> float:
    """Backoff for 5xx and network faults, with full upward jitter."""
    base = float((2 ** attempt) * 2)
    return base + random.uniform(0, base)


def _request_never_sent(exc: BaseException) -> bool:
    """True when the request provably never reached the server (connect
    timeout, refused connection, DNS failure), so even a POST is safe to resend."""
    if isinstance(exc, requests.exceptions.ConnectTimeout):
        return True
    if isinstance(exc, requests.exceptions.ConnectionError):
        text = str(exc)
        return any(m in text for m in ("NewConnectionError", "Failed to establish a new connection",
                                       "NameResolutionError", "getaddrinfo failed"))
    return False


def _retry_request(
    make_request: Callable[[], requests.Response],
    label: str,
    max_retries: int = 3,
    idempotent: bool = True,
) -> requests.Response:
    """idempotent=False (POST): a timeout or connection error after the
    request may have been sent is raised, not retried, so a create is never
    applied twice. Callers resolve the outcome (e.g. look the object up)."""
    if max_retries < 1:
        raise ValueError(f"max_retries must be >= 1, got {max_retries}")
    rate_limit_attempts = max(max_retries, _RATE_LIMIT_MAX_ATTEMPTS)
    attempt = 0
    rl_attempt = 0
    while True:
        try:
            r = make_request()

            is_secondary = (
                r.status_code in (403, 429)
                and "secondary rate limit" in (r.text or "").lower()
            )
            is_primary = (not is_secondary) and _is_primary_rate_limited(r)

            if r.status_code == 429 or is_secondary or is_primary:
                if rl_attempt < rate_limit_attempts - 1:
                    wait = _rate_limit_wait(r, rl_attempt)
                    if is_secondary:
                        kind = "secondary rate limit"
                    elif is_primary:
                        kind = "primary rate limit"
                    else:
                        kind = "429"
                    tprint(f"  [{label}] {kind}, waiting {wait:.0f}s "
                           f"(retry {rl_attempt + 1}/{rate_limit_attempts})...")
                    time.sleep(wait)
                    rl_attempt += 1
                    continue
                return r
            if r.status_code >= 500:
                if idempotent and attempt < max_retries - 1:
                    wait = _fault_backoff(attempt)
                    tprint(f"  [{label}] {r.status_code}, waiting {wait:.0f}s (retry {attempt + 1}/{max_retries})...")
                    time.sleep(wait)
                    attempt += 1
                    continue
                return r
            return r
        except (requests.exceptions.Timeout, requests.exceptions.RequestException) as exc:
            if not idempotent and not _request_never_sent(exc):
                raise
            if attempt < max_retries - 1:
                wait = _fault_backoff(attempt)
                label_exc = "timeout" if isinstance(exc, requests.exceptions.Timeout) else str(exc)[:50]
                tprint(f"  [{label}] {label_exc}, waiting {wait:.0f}s (retry {attempt + 1}/{max_retries})...")
                time.sleep(wait)
                attempt += 1
                continue
            raise


_thread_local = threading.local()


class _BlockAllCookies(cookiejar.DefaultCookiePolicy):
    """Accept and return no cookies (matches the old per-call session behaviour)."""
    def set_ok(self, cookie: Any, request: Any) -> bool:
        return False

    def return_ok(self, cookie: Any, request: Any) -> bool:
        return False


def _session() -> requests.Session:
    """One Session per thread: pooled connections, no cross-thread sharing.
    Cookies blocked so behaviour matches the old per-call requests.request().
    """
    sess = getattr(_thread_local, "session", None)
    if sess is None:
        sess = requests.Session()
        sess.cookies.set_policy(_BlockAllCookies())
        _thread_local.session = sess
    return sess


def request(
    method: str,
    url: str,
    token: str,
    max_retries: int = 3,
    *,
    graphql: bool = False,
    **kwargs: Any,
) -> requests.Response:
    """`graphql=True` bills to the GraphQL bucket, skips content-creation
    accounting, and skips check_rate_limit (its headers are GraphQL-bucket
    values, not REST primary).
    """
    def make() -> requests.Response:
        refreshed = False
        while True:
            _rate_limiter.acquire(method, graphql=graphql)
            headers = gh_headers(token.fresh() if isinstance(token, AppToken) else token)
            try:
                r = _session().request(method, url, headers=headers, timeout=45, **kwargs)
            finally:
                _rate_limiter.release()
            if r.status_code == 401 and isinstance(token, AppToken) and not refreshed:
                token.invalidate()
                refreshed = True
                continue
            if not graphql:
                check_rate_limit(r)
            return r
    # GraphQL POSTs here are read queries; any other POST creates something.
    return _retry_request(make, "GITHUB", max_retries,
                          idempotent=graphql or method.upper() != "POST")


def _veracode_auth(api_id: str, api_key: str) -> Any:
    """HMAC auth cached per credential pair per thread (not shared: the plugin
    signs each request and is not documented thread-safe). Import stays local so
    the "not installed" error still surfaces at first Veracode use.
    """
    cache = getattr(_thread_local, "veracode_auth", None)
    if cache is None:
        cache = {}
        _thread_local.veracode_auth = cache
    key = (api_id, api_key)
    auth = cache.get(key)
    if auth is None:
        from veracode_api_signing.plugin_requests import RequestsAuthPluginVeracodeHMAC
        auth = RequestsAuthPluginVeracodeHMAC(api_key_id=api_id, api_key_secret=api_key)
        cache[key] = auth
    return auth


# Veracode API ID prefixes ("vera01ei-...") carry the region in their 7th
# character, the same rule veracode-api-signing uses to sign for that region.
_VERACODE_REGION_BASES = {
    "g": "https://api.veracode.com",
    "e": "https://api.veracode.eu",
}


def veracode_api_base(api_id: str) -> str:
    """API base for the credential's region. VERACODE_API_BASE overrides it."""
    override = os.environ.get("VERACODE_API_BASE", "").strip().rstrip("/")
    if override:
        return override
    region = "g"
    if "-" in api_id:
        prefix = api_id.split("-", 1)[0]
        if len(prefix) == 8:
            region = prefix[6].lower()
    if region == "f":
        raise RuntimeError("Veracode US Federal (FedRAMP) credentials are not supported by this tool")
    if region not in _VERACODE_REGION_BASES:
        raise RuntimeError(f"Veracode API ID prefix does not map to a known region ({api_id.split('-', 1)[0]}-)")
    return _VERACODE_REGION_BASES[region]


def veracode_request(
    method: str,
    endpoint: str,
    api_id: str,
    api_key: str,
    max_retries: int = 3,
    **kwargs: Any,
) -> requests.Response:
    url = f"{veracode_api_base(api_id)}{endpoint}"
    auth = _veracode_auth(api_id, api_key)

    def make() -> requests.Response:
        _veracode_rate_limiter.acquire()
        try:
            return _session().request(method, url, auth=auth, timeout=45, **kwargs)
        finally:
            _veracode_rate_limiter.release()
    return _retry_request(make, "VERACODE", max_retries, idempotent=method.upper() != "POST")


# ---------------------------------------------------------------------------
# Pagination
# ---------------------------------------------------------------------------

def parse_link_next(link_header: str) -> str | None:
    for part in (p.strip() for p in link_header.split(",")):
        if 'rel="next"' in part:
            left = part.split(";")[0].strip()
            if left.startswith("<") and left.endswith(">"):
                return left[1:-1]
    return None


def paginate_list(url: str, token: str, params: dict[str, Any] | None = None) -> Iterator[dict[str, Any]]:
    next_url: str | None = url
    while next_url:
        r = request("GET", next_url, token, params=params)
        if r.status_code >= 400:
            raise RuntimeError(f"GET {next_url} failed: {r.status_code} {r.text}")
        data = r.json()
        if not isinstance(data, list):
            raise RuntimeError(f"Expected list from {next_url}, got {type(data)}")
        yield from data
        link = r.headers.get("Link") or r.headers.get("link")
        next_url = parse_link_next(link) if link else None
        params = None


# ---------------------------------------------------------------------------
# I/O helpers
# ---------------------------------------------------------------------------

# Cells starting with these are run as formulas by Excel/LibreOffice/Sheets.
_CSV_FORMULA_PREFIXES = ("=", "+", "-", "@", chr(9), chr(13))


def _csv_safe(value: Any) -> Any:
    """Prefix a single quote to a string cell a spreadsheet would treat as a formula."""
    if isinstance(value, str) and value.startswith(_CSV_FORMULA_PREFIXES):
        return "'" + value
    return value


def write_csv(path: Path, header: list[str], rows: list[list[Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="", encoding="utf-8") as f:
        writer = csv.writer(f, quoting=csv.QUOTE_ALL)
        writer.writerow(header)
        writer.writerows([_csv_safe(c) for c in row] for row in rows)


def append_report_entry(report_path: Path, entry: dict[str, Any]) -> None:
    with report_path.open("a", encoding="utf-8", newline="\n") as f:
        f.write(json.dumps(entry) + "\n")


def finalize_report(report_path: Path) -> None:
    if not report_path.exists():
        return
    entries: list[Any] = []
    with report_path.open(encoding="utf-8") as f:
        for lineno, line in enumerate(f, 1):
            line = line.strip()
            if line:
                try:
                    entries.append(json.loads(line))
                except json.JSONDecodeError as exc:
                    print(f"  [WARNING] Skipping corrupt report line {lineno}: {exc} - {line[:80]}", file=sys.stderr)
    tmp = report_path.with_suffix(".tmp")
    with tmp.open("w", encoding="utf-8", newline="\n") as f:
        json.dump(entries, f, indent=2)
        f.write("\n")
    tmp.replace(report_path)


# ---------------------------------------------------------------------------
# Checkpoint (--continue)
# ---------------------------------------------------------------------------
# checkpoint.json records the mode and action flags of the run that wrote it,
# the orgs that completed cleanly and the orgs that had a failed step. A
# resumed run only uses a checkpoint written with the same mode and actions
# (so a dry run never marks orgs as done for --apply) and retries failed orgs.
CHECKPOINT_VERSION = 2
_FAILED_ACTION_PREFIXES = (
    "error", "failed", "put_failed", "get_failed", "backup_failed", "invalid_yaml", "read_failed",
    "install_failed",
)
_FAILED_EXACT_VALUES = frozenset({
    "workspace_not_found",
    "team_not_found",
    "no_workflow_files_found",
    "git_not_available",
    "reimport_main_not_visible",
    "repo_created_manual_import_required",
    "repo_created_import_incomplete",
})
_STATUS_KEYS = frozenset({
    "action", "status", "teams_action", "veracode_yml_action", "veracode_yml_injected",
    "reimport_action", "default_branch_action",
})


def _atomic_write_text(path: Path, text: str) -> None:
    """Write via a temp file + os.replace so a crash never leaves a truncated file."""
    tmp = path.with_name(f"{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    try:
        with tmp.open("w", encoding="utf-8", newline="\n") as f:
            f.write(text)
        os.replace(tmp, path)
    finally:
        if tmp.exists():
            tmp.unlink()


def entry_failed(entry: dict[str, Any]) -> bool:
    """True when any step in a per-org report entry errored or failed.

    The Actions allowlist check is warn-only and never fails an org.
    """
    def walk(node: Any, key: str | None) -> bool:
        if isinstance(node, dict):
            if node.get("error"):
                return True
            if key == "results":
                return any(
                    isinstance(v, str) and (v == "failed" or v.startswith("error"))
                    for v in node.values()
                )
            return any(
                (
                    isinstance(v, dict) and str(v.get("fix_action", "")).startswith("failed")
                    if k == "actions_allowlist"
                    else walk(v, "files_item" if key in ("files", "teams_files") else k)
                )
                for k, v in node.items()
            )
        if isinstance(node, str) and (key in _STATUS_KEYS or key == "files_item"):
            return node.startswith(_FAILED_ACTION_PREFIXES) or node in _FAILED_EXACT_VALUES
        return False
    return walk(entry, None)


def checkpoint_meta_for(apply: bool, actions: list[str]) -> dict[str, Any]:
    return {"version": CHECKPOINT_VERSION, "mode": "apply" if apply else "dry-run", "actions": sorted(actions)}


def load_checkpoint(path: Path, meta: dict[str, Any]) -> tuple[list[str], list[str]] | None:
    """(completed, failed) from a checkpoint written by a run with the same mode and actions, else None."""
    if not path.exists():
        print("[RESUME] No checkpoint.json found - starting from the beginning.\n")
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        print(f"[WARNING] Failed to load checkpoint ({exc}) - starting from the beginning.\n")
        return None
    if not isinstance(data, dict):
        print("[WARNING] Corrupt checkpoint.json (expected JSON object) - starting from the beginning.\n")
        return None
    theirs = {k: data.get(k) for k in ("version", "mode", "actions")}
    if theirs != meta:
        print(f"[RESUME] Ignoring checkpoint.json: it was written by a {theirs.get('mode') or 'older'} run "
              f"with actions {theirs.get('actions') or '(unknown)'}; this is a {meta['mode']} run with "
              f"actions {meta['actions'] or '(none)'}. Starting from the beginning.\n")
        return None
    completed = [o for o in data.get("completed", []) if isinstance(o, str)]
    completed_set = set(completed)
    failed = [o for o in data.get("failed", []) if isinstance(o, str) and o not in completed_set]
    return completed, failed


def record_org_result(ctx: RunContext, org: str, failed: bool, log: Callable[[str], None] = tprint) -> None:
    """Mark org completed or failed and persist the checkpoint atomically."""
    with ctx.checkpoint_lock:
        for lst in (ctx.completed_orgs, ctx.failed_orgs):
            if org in lst:
                lst.remove(org)
        (ctx.failed_orgs if failed else ctx.completed_orgs).append(org)
        data = {
            **ctx.checkpoint_meta,
            "last_org": org,
            "processed": len(ctx.completed_orgs),
            "completed": ctx.completed_orgs,
            "failed": ctx.failed_orgs,
        }
        try:
            _atomic_write_text(ctx.checkpoint_file, json.dumps(data, indent=2))
        except OSError as exc:
            log(f"  [WARNING] Failed to save checkpoint: {exc}")


def write_teams_map_csv(path: Path, orgs: list[str]) -> None:
    with path.open("w", newline="", encoding="utf-8") as f:
        writer = csv.writer(f, quoting=csv.QUOTE_ALL)
        writer.writerow(["org", "teams"])
        writer.writerows([_csv_safe(org), ""] for org in orgs)


def write_orgs_txt(path: Path, orgs: list[str]) -> None:
    with path.open("w", encoding="utf-8") as f:
        f.writelines(org + "\n" for org in orgs)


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
# Veracode API helpers
# ---------------------------------------------------------------------------

class VeracodeLookupError(RuntimeError):
    """A Veracode list call failed, so whether the object exists is unknown.

    Distinct from "not found" (None) so callers never create a duplicate
    workspace/team just because a lookup hit a 5xx, 401 or 403."""


_VERACODE_MAX_PAGES = 1000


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


def ensure_veracode_service_account(
    user_name: str,
    email_address: str,
    team_id: str | list[str],
    roles: tuple[str, ...],
    api_id: str,
    api_key: str,
    log: Callable[[str], None] = tprint,
) -> tuple[str | None, str]:
    try:
        existing = _find_veracode_user_by_username(user_name, api_id, api_key, log)
    except VeracodeLookupError:
        return None, "error"

    desired_roles = [{"role_name": r} for r in roles]
    team_ids = [team_id] if isinstance(team_id, str) else list(team_id)
    desired_teams = [{"team_id": t} for t in team_ids]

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
) -> dict[str, Any]:
    try:
        user = _find_veracode_user_by_username(user_name, api_id, api_key, log)
    except VeracodeLookupError as exc:
        return {"user_name": user_name, "team_name": team_name, "status": "error", "error": str(exc)}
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
    from nacl import encoding, public as nacl_public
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
# Repo health check for --fix-repos
# ---------------------------------------------------------------------------

@dataclass
class RepoHealthResult:
    org: str
    repo_exists: bool = False
    repo_empty: bool = False
    default_branch: str | None = None
    default_branch_ok: bool = False
    default_branch_action: str = "not_checked"
    veracode_yml_present: bool = False
    veracode_yml_action: str = "not_checked"
    teams_action: str = "not_checked"
    teams_files: dict[str, str] = field(default_factory=dict)
    teams_existing: dict[str, str] = field(default_factory=dict)
    reimport_action: str = "not_needed"
    needs_remediation: bool = False


def check_repo_health(
    api_base: str,
    org: str,
    repo: str,
    token: str,
    yml_content: str | None,
    teams_value: str | None,
    onboarding_yml_content: str | None,
    dry_run: bool,
    web_base: str = "https://github.com",
    cached_clone_dir: str | None = None,
    log: Callable[[str], None] = tprint,
    include_iac_rbac: bool = False,
    overwrite_teams: bool = False,
) -> RepoHealthResult:
    result = RepoHealthResult(org=org)

    if not repo_exists(api_base, org, repo, token):
        log(f"  [{org}] Repo '{repo}' does not exist - skipping health check")
        return result

    result.repo_exists = True

    if repo_is_empty(api_base, org, repo, token):
        result.repo_empty = True
        log(f"  [{org}] Repo '{repo}' exists but is empty - skipping health checks")
        return result

    # --- Default branch -------------------------------------------------------
    db_ok, db_action = check_and_fix_default_branch(api_base, org, repo, token, dry_run, log)
    # Only re-read when the outcome leaves the branch genuinely unknown.
    if db_action in ("already_main", "set_to_main"):
        result.default_branch = "main"
    elif db_action == "read_failed":
        result.default_branch = None
    else:
        result.default_branch = get_repo_default_branch(api_base, org, repo, token)
    result.default_branch_ok = db_ok
    result.default_branch_action = db_action
    if not db_ok:
        result.needs_remediation = True

    # --- Re-import trigger: main missing OR workflow files missing -----------
    needs_reimport = db_action == "branch_not_found"

    if not needs_reimport:
        sandbox_url = f"{api_base}/repos/{org}/{repo}/contents/.github/workflows/veracode-sandbox-scan.yml"
        policy_url = f"{api_base}/repos/{org}/{repo}/contents/.github/workflows/veracode-policy-scan.yml"
        sandbox_r = request("GET", sandbox_url, token, params={"ref": "main"})
        policy_r = request("GET", policy_url, token, params={"ref": "main"})
        statuses = (sandbox_r.status_code, policy_r.status_code)
        # Only a definite 404 for both means "missing". 5xx/403/etc. leave the
        # state unknown, and re-importing on a guess risks clobbering the repo.
        if statuses == (404, 404):
            log(f"  [{org}] Workflow files missing on 'main' - triggering re-import from upstream")
            needs_reimport = True
        elif 200 not in statuses:
            bad = next(s for s in statuses if s != 404)
            result.reimport_action = f"unknown:workflow_check_{bad}"
            log(f"  [{org}] Could not verify workflow files on 'main' (HTTP {bad}) - "
                f"skipping re-import; re-run later")

    if needs_reimport:
        result.needs_remediation = True
        if dry_run:
            result.reimport_action = "would_reimport"
            log(f"  [{org}] Would re-import {repo} from upstream in apply mode")
        elif not check_git_available():
            result.reimport_action = "git_not_available"
            log(f"  [{org}] Git CLI not available - cannot re-import")
        else:
            # The repo is non-empty here: never --mirror (it would delete the
            # customer's other branches and tags). Push main only, no force.
            ok, msg = git_mirror_import(
                INTEGRATION_SOURCE_URL, org, repo, token, web_base, cached_clone_dir,
                mirror=False,
            )
            if not ok:
                result.reimport_action = f"failed:{msg[:120]}"
                log(f"  [{org}] Re-import failed: {msg[:200]}")
                return result

            log(f"  [{org}] Re-import push succeeded - waiting for GitHub to publish 'main'...")
            if not wait_for_main_branch(api_base, org, repo, token, log=log):
                result.reimport_action = "reimport_main_not_visible"
                log(f"  [{org}] 'main' branch not visible after re-import - re-run later")
                return result

            db_ok, db_action = set_default_branch(api_base, org, repo, token, "main", log)
            if db_action in ("already_main", "set_to_main"):
                result.default_branch = "main"
            else:
                result.default_branch = get_repo_default_branch(api_base, org, repo, token)
            result.default_branch_ok = db_ok
            result.default_branch_action = db_action
            result.reimport_action = "reimported"
            log(f"  [{org}] Re-import complete; default branch action: {db_action}")

    # --- veracode.yml presence ------------------------------------------------
    yml_url = f"{api_base}/repos/{org}/{repo}/contents/veracode.yml"
    r = request("GET", yml_url, token, params={"ref": "main"})
    result.veracode_yml_present = r.status_code == 200

    effective_yml = yml_content or onboarding_yml_content
    if not result.veracode_yml_present and effective_yml:
        result.needs_remediation = True
        if not dry_run:
            yml_ok, yml_action = _put_veracode_yml_with_backup(
                api_base, org, repo, token, effective_yml,
                update_message="Add missing veracode.yml during fix-repos remediation",
                preread=r,
            )
            result.veracode_yml_action = yml_action if yml_ok else f"failed:{yml_action}"
            log(f"  [{org}] veracode.yml: {result.veracode_yml_action}")
        else:
            result.veracode_yml_action = "missing_would_add"
            log(f"  [{org}] veracode.yml missing - would add in apply mode")
    elif result.veracode_yml_present and yml_content and not dry_run:
        yml_ok, yml_action = _put_veracode_yml_with_backup(
            api_base, org, repo, token, yml_content,
            update_message="Update veracode.yml during fix-repos remediation",
            preread=r,
        )
        result.veracode_yml_action = yml_action if yml_ok else f"failed:{yml_action}"
    else:
        result.veracode_yml_action = "present_no_update" if result.veracode_yml_present else "missing_no_template"

    # --- Teams injection -------------------------------------------------------
    if teams_value:
        if not dry_run:
            teams_ok, teams_msg = inject_teams_into_workflows(
                api_base, org, repo, token, teams_value,
                update_existing=overwrite_teams,
                log=log,
                include_iac_rbac=include_iac_rbac,
                file_actions=result.teams_files,
                existing_teams=result.teams_existing,
            )
            result.teams_action = teams_msg
            if not teams_ok and teams_msg not in ("no_workflow_files_found", "teams_already_current"):
                result.needs_remediation = True
        else:
            result.teams_action = "would_check_teams"
    else:
        result.teams_action = "no_teams_configured"

    return result


# ---------------------------------------------------------------------------
# Workflow file injection
# ---------------------------------------------------------------------------

def _is_blank_or_comment(line: str) -> bool:
    s = line.strip()
    return not s or s.startswith("#")


def _enclosing_item(lines: list[str], idx: int) -> tuple[int, int] | None:
    """(start, indent) of the YAML sequence item (`- ...`) that holds lines[idx]."""
    m = _YAML_ITEM_RE.match(lines[idx])
    if m:
        return idx, len(m.group("indent"))
    key_indent = _indent_of(lines[idx])
    for i in range(idx - 1, -1, -1):
        ln = lines[i]
        if _is_blank_or_comment(ln):
            continue
        m = _YAML_ITEM_RE.match(ln)
        if m and len(m.group("indent")) < key_indent:
            return i, len(m.group("indent"))
        if _indent_of(ln) < key_indent:
            return None
    return None


def _block_end(lines: list[str], start: int, indent: int) -> int:
    """Index just past the last content line after `start` indented deeper than `indent`.

    Blank and comment lines never end the block and are not counted as its end.
    """
    last = start
    for i in range(start + 1, len(lines)):
        ln = lines[i]
        if _is_blank_or_comment(ln):
            continue
        if _indent_of(ln) <= indent:
            break
        last = i
    return last + 1


def _parse_inline_scalar(rest: str) -> tuple[str | None, str]:
    """Parse the text after `key:` on one line.

    Returns (value, comment). value is the scalar as a string ("" for an empty
    value) or None when it is not a scalar (flow mapping/sequence, invalid).
    comment is the trailing `  # ...` including its leading whitespace, or "".
    """
    text = rest.rstrip(" \t" + _EOL_CHARS)
    try:
        loaded = yaml.safe_load("k:" + text)
    except yaml.YAMLError:
        return None, ""
    if not isinstance(loaded, dict) or set(loaded) != {"k"} or isinstance(loaded["k"], (dict, list)):
        return None, ""
    comment_at = len(text)
    for m in _INLINE_COMMENT_RE.finditer(text):
        try:
            if yaml.safe_load("k:" + text[:m.start()]) == loaded:
                comment_at = m.start()
                break
        except yaml.YAMLError:
            continue
    v = loaded["k"]
    if v is None:
        value = ""
    elif isinstance(v, str):
        value = v
    else:  # number, bool, date: keep the literal text
        value = text[:comment_at].strip()
    return value, text[comment_at:]


def _edit_uploadandscan_teams(content: str, teams_value: str, update_existing: bool) -> tuple[str, bool, str]:
    """Set `teams` in the `with:` block of every uploadandscan-action step.

    Walks lines instead of matching one regex over the whole step, so it is
    linear, handles CRLF and `with:  # comment`, and never looks outside the
    step's own `with:` block (a `teams:` elsewhere is neither changed nor
    mistaken for this one). Returns (content, changed, action); action is
    teams_updated, already_current, kept_existing (a different non-empty value
    is left alone because update_existing is False), unrecognized_teams_value or
    uploadandscan_step_not_found.
    """
    eol = _CRLF if _CRLF in content else "\n"
    lines = content.splitlines(keepends=True)
    found = changed = unrecognized = kept = False
    i = 0
    while i < len(lines):
        if not _UAS_USES_RE.match(lines[i]):
            i += 1
            continue
        uses_idx = i
        i += 1
        item = _enclosing_item(lines, uses_idx)
        if item is None:
            continue
        start, item_indent = item
        step_end = _block_end(lines, start, item_indent)
        key_col = re.match(r"[ \t]*(?:-[ \t]+)?", lines[uses_idx]).end()  # type: ignore[union-attr]
        with_idx = None
        for j in range(start, step_end):
            wm = _WITH_KEY_RE.match(lines[j].rstrip(_EOL_CHARS))
            if wm and wm.start("key") == key_col:
                with_idx = j
                break
        if with_idx is None:
            i = step_end
            continue
        found = True
        body_end = _block_end(lines, with_idx, key_col)
        params = [j for j in range(with_idx + 1, body_end) if not _is_blank_or_comment(lines[j])]
        p_indent = min(_indent_of(lines[j]) for j in params) if params else key_col + 2
        teams_idx = next(
            (j for j in params if _indent_of(lines[j]) == p_indent and _TEAMS_KEY_RE.match(lines[j].rstrip(_EOL_CHARS))),
            None,
        )
        if teams_idx is None:
            lines.insert(with_idx + 1, " " * p_indent + "teams: " + _yaml_dq(teams_value) + eol)
            changed = True
            i = step_end + 1
            continue
        i = step_end
        tm = _TEAMS_KEY_RE.match(lines[teams_idx].rstrip(_EOL_CHARS))
        assert tm is not None
        val_end = _block_end(lines, teams_idx, p_indent)
        comment = ""
        current: str | None
        if val_end > teams_idx + 1:
            # Block value (sequence or block scalar) on the following lines.
            snippet = "teams:" + tm.group("rest") + "\n" + "".join(
                ln.rstrip(_EOL_CHARS) + "\n" for ln in lines[teams_idx + 1:val_end])
            try:
                v = yaml.safe_load(snippet)["teams"]
            except (yaml.YAMLError, TypeError, KeyError):
                v = {}
            if isinstance(v, list) and all(isinstance(x, str) for x in v):
                current = ", ".join(v) if v else ""
                current = None if current == teams_value else current  # list -> scalar is a change
            elif isinstance(v, str):
                current = v
            else:
                unrecognized = True
                continue
        else:
            current, comment = _parse_inline_scalar(tm.group("rest"))
            if current is None:
                unrecognized = True
                continue
        if current == teams_value:
            continue
        if current and not update_existing:
            kept = True
            continue
        line_eol = _CRLF if lines[teams_idx].endswith(_CRLF) else eol
        lines[teams_idx:val_end] = [tm.group("prefix") + " " + _yaml_dq(teams_value) + comment + line_eol]
        changed = True
        i = step_end + 1 - (val_end - teams_idx)
    if changed:
        return "".join(lines), True, "teams_updated"
    if unrecognized:
        return content, False, "unrecognized_teams_value"
    if kept:
        return content, False, "kept_existing"
    return content, False, ("already_current" if found else "uploadandscan_step_not_found")


def existing_workflow_teams(workflow_path: str, content: str) -> str:
    """Teams already set in a workflow ("" if none): `teams` of the first
    uploadandscan-action step, or VERACODE_TEAMS of the IaC RBAC step."""
    ok, doc = _load_yaml(content)
    if not ok:
        return ""
    for _, st in _iter_steps(doc):
        if workflow_path == IAC_WORKFLOW_PATH:
            env_ = st.get("env") if st.get("id") == "veracode_iac_scan" else None
            value = env_.get("VERACODE_TEAMS") if isinstance(env_, dict) else None
        else:
            with_ = st.get("with") if _is_uas_step(st) else None
            value = with_.get("teams") if isinstance(with_, dict) else None
        if isinstance(value, list) and all(isinstance(x, str) for x in value):
            value = ", ".join(value)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ""


def read_existing_org_teams(api_base: str, org: str, token: str) -> str:
    """Teams set in the org's policy (else sandbox) scan workflow on main; "" when none,
    unreadable, or a ${{ }} expression (can't be resolved to platform teams)."""
    for path in (".github/workflows/veracode-policy-scan.yml", ".github/workflows/veracode-sandbox-scan.yml"):
        try:
            r = request("GET", f"{api_base}/repos/{org}/{INTEGRATION_REPO_NAME}/contents/{path}", token,
                        params={"ref": "main"})
            if r.status_code != 200:
                continue
            teams = existing_workflow_teams(path, b64decode(r.json().get("content", "")).decode("utf-8"))
        except Exception:
            continue
        if teams and "${{" not in teams:
            return teams
    return ""


def _load_yaml(text: str) -> tuple[bool, Any]:
    try:
        return True, yaml.safe_load(text)
    except yaml.YAMLError:
        return False, None


def _iter_steps(doc: Any) -> Iterator[tuple[str, dict[str, Any]]]:
    jobs = doc.get("jobs") if isinstance(doc, dict) else None
    if not isinstance(jobs, dict):
        return
    for job_name, job in jobs.items():
        steps = job.get("steps") if isinstance(job, dict) else None
        if isinstance(steps, list):
            for st in steps:
                if isinstance(st, dict):
                    yield job_name, st


def _is_uas_step(step: dict[str, Any]) -> bool:
    return bool(_UAS_USES_VALUE_RE.match(str(step.get("uses", ""))))


def _workflow_edit_is_valid(workflow_path: str, old: str, new: str, teams_value: str) -> bool:
    """The edited workflow must parse and differ from the original only in the managed key."""
    ok_old, d_old = _load_yaml(old)
    ok_new, d_new = _load_yaml(new)
    if not (ok_old and ok_new and isinstance(d_old, dict) and isinstance(d_new, dict)):
        return False
    if workflow_path == IAC_WORKFLOW_PATH:
        hits = [(j, s) for j, s in _iter_steps(d_new) if s.get("id") == "veracode_iac_scan"]
        if len(hits) != 1:
            return False
        job, step = hits[0]
        step_env = step.get("env")
        if not isinstance(step_env, dict) or step_env.get("VERACODE_TEAMS") != normalize_teams_for_cli(teams_value):
            return False
        if _IAC_RBAC_MARKER in old:  # teams update: nothing but VERACODE_TEAMS may change
            a, b = copy.deepcopy(d_old), copy.deepcopy(d_new)
            for d in (a, b):
                for _, s in _iter_steps(d):
                    if s.get("id") == "veracode_iac_scan" and isinstance(s.get("env"), dict):
                        s["env"].pop("VERACODE_TEAMS", None)
            return a == b
        # conversion: only the job holding the scanner step may change
        if not isinstance(d_old.get("jobs"), dict):
            return False
        return ({k: v for k, v in d_old.items() if k != "jobs"} == {k: v for k, v in d_new.items() if k != "jobs"}
                and {j: v for j, v in d_old["jobs"].items() if j != job}
                == {j: v for j, v in d_new["jobs"].items() if j != job})
    a, b = copy.deepcopy(d_old), copy.deepcopy(d_new)
    for d in (a, b):
        for _, s in _iter_steps(d):
            if _is_uas_step(s) and isinstance(s.get("with"), dict):
                s["with"].pop("teams", None)
    if a != b:
        return False
    return any(_is_uas_step(s) and isinstance(s.get("with"), dict) and s["with"].get("teams") == teams_value
               for _, s in _iter_steps(d_new))


# ---------------------------------------------------------------------------
# IaC/Secrets workflow: Veracode CLI with RBAC (--app-name/--create-app/--teams)
# ---------------------------------------------------------------------------
# The upstream workflow runs veracode/container_iac_secrets_scanning, which has
# no way to link results to an application profile. RBAC for container and IaC
# scans needs `veracode scan --app-name ... --create-app --teams ...` (CLI
# 2.55.0+), so the action step is replaced with the CLI step block below. The
# block is identical to the one in the reference
# .github/workflows/veracode-iac-secrets-scan.yml shipped with this script.

IAC_WORKFLOW_PATH = ".github/workflows/veracode-iac-secrets-scan.yml"
_IAC_RBAC_MARKER = "# veracode-iac-rbac"
_IAC_BLOCK_INDENT = 6
_IAC_TEAMS_PLACEHOLDER = '          VERACODE_TEAMS: ""\n'
_IAC_ACTION_USES_RE = re.compile(
    r"^(?P<lead>[ \t]*(?:-[ \t]+)?)uses:[ \t]*[\"']?veracode/container_iac_secrets_scanning@",
    re.IGNORECASE,
)
_YAML_ITEM_RE = re.compile(r"^(?P<indent>[ \t]*)-(?:[ \t]|$)")
_IAC_TEAMS_LINE_RE = re.compile(r"^(?P<prefix>[ \t]+VERACODE_TEAMS:[ \t]*)(?P<value>[^\n\x0d]*?)[ \t]*(?=\x0d?$)", re.MULTILINE)

_IAC_RBAC_STEP_BLOCK = r"""      # veracode-iac-rbac (managed by Workflow-App-Bulk-Enterprise-Integration script.py)
      # Runs the Veracode CLI directly instead of veracode/container_iac_secrets_scanning so
      # IaC/secrets results are linked to the application profile and its teams (RBAC).
      # Requires Veracode CLI 2.55.0 or later; the latest CLI is installed on every run.
      - name: Run Veracode IaC/Secrets Scanning (team RBAC)
        id: veracode_iac_scan
        shell: bash
        env:
          VERACODE_API_KEY_ID: ${{ secrets.VERACODE_API_ID }}
          VERACODE_API_KEY_SECRET: ${{ secrets.VERACODE_API_KEY }}
          # Application profile used by the static and SCA scans (default: <org>/<repo>).
          VERACODE_APP_NAME: ${{ github.event.client_payload.user_config.profile_name || github.event.client_payload.repository.full_name }}
          # Comma-separated Veracode team names. Empty: the profile is assigned to all teams of the API user.
          VERACODE_TEAMS: ""
          VERACODE_POLICY: ${{ github.event.client_payload.policy_name }}
          FAIL_BUILD: ${{ github.event.client_payload.user_config.break_build_policy_findings }}
          FAIL_BUILD_ON_ERROR: ${{ github.event.client_payload.user_config.break_build_on_error }}
          DEBUG: ${{ github.event.client_payload.user_config.debug }}
          MIN_CLI_VERSION: "2.55.0"
        run: |
          # GitHub runs bash with -e; exit codes are handled explicitly below.
          set +e
          set -uo pipefail

          lower() { printf '%s' "$1" | tr '[:upper:]' '[:lower:]'; }
          is_true() { [ "$(lower "${1:-}")" = "true" ]; }
          trim() { local s="$1"; s="${s#"${s%%[![:space:]]*}"}"; s="${s%"${s##*[![:space:]]}"}"; printf '%s' "$s"; }
          esc() { local s="$1"; s="${s//%/%25}"; s="${s//$'\r'/%0D}"; s="${s//$'\n'/%0A}"; printf '%s' "$s"; }
          debug() { if is_true "${DEBUG:-false}"; then echo "[debug] $*"; fi; }

          SCAN_ERROR=false
          POLICY_EXIT_FAILED=false
          POLICY_FAILED=false
          scan_error() { echo "::error::$(esc "$1")"; SCAN_ERROR=true; }

          # Same encoding as the action (JavaScript encodeURIComponent).
          urlencode() {
            local LC_ALL=C
            local s="$1" out="" c hex i
            for (( i = 0; i < ${#s}; i++ )); do
              c="${s:i:1}"
              case "$c" in
                [A-Za-z0-9_.~*\'\(\)!-]) out="$out$c" ;;
                *) printf -v hex '%02X' "'$c"; out="$out%${hex: -2}" ;;
              esac
            done
            printf '%s' "$out"
          }

          # Returns 0 when version $1 >= version $2 (major.minor.patch).
          version_ge() {
            local a b i x y
            IFS=. read -r -a a <<< "$1"
            IFS=. read -r -a b <<< "$2"
            for i in 0 1 2; do
              x="${a[i]:-0}"; y="${b[i]:-0}"
              x="${x%%[!0-9]*}"; y="${y%%[!0-9]*}"
              x="${x:-0}"; y="${y:-0}"
              if (( 10#$x > 10#$y )); then return 0; fi
              if (( 10#$x < 10#$y )); then return 1; fi
            done
            return 0
          }

          native_path() {
            if command -v cygpath >/dev/null 2>&1; then cygpath -m "$1"; else printf '%s' "$1"; fi
          }

          BASE_DIR="$(native_path "${RUNNER_TEMP:-${TMPDIR:-/tmp}}")"
          RESULTS_DIR="$BASE_DIR/veracode-iac-results"
          POLICY_DIR="$BASE_DIR/veracode-iac-policy"
          CACHE_DIR="$BASE_DIR/veracode-iac-cache"
          rm -rf "$RESULTS_DIR" "$POLICY_DIR" "$CACHE_DIR"
          mkdir -p "$RESULTS_DIR" "$POLICY_DIR" "$CACHE_DIR"

          # --- Install the Veracode CLI (same source as the action) -------------------
          if [ "${RUNNER_OS:-}" = "Windows" ]; then
            CLI="$(native_path "${APPDATA:-}")/veracode/veracode.exe"
            rm -f "$CLI"
            if ! powershell.exe -NoProfile -Command "Set-ExecutionPolicy AllSigned -Scope Process -Force; iex ((New-Object System.Net.WebClient).DownloadString('https://tools.veracode.com/veracode-cli/install.ps1'))"; then
              echo "::error::Veracode CLI Windows installation failed."
              exit 1
            fi
          else
            CLI_DIR="$BASE_DIR/veracode-cli"
            rm -rf "$CLI_DIR"
            mkdir -p "$CLI_DIR"
            (cd "$CLI_DIR" && curl -fsS https://tools.veracode.com/veracode-cli/install | sh)
            CLI="$CLI_DIR/veracode"
          fi
          if [ ! -f "$CLI" ]; then
            echo "::error::Veracode CLI installation failed: $(esc "$CLI") not found."
            exit 1
          fi

          CLI_VERSION="$("$CLI" version 2>/dev/null | grep -oE 'v[0-9]+\.[0-9]+\.[0-9]+' | head -n 1)"
          CLI_VERSION="${CLI_VERSION#v}"
          echo "Veracode CLI version: ${CLI_VERSION:-unknown}"
          if [ -z "$CLI_VERSION" ] || ! version_ge "$CLI_VERSION" "$MIN_CLI_VERSION"; then
            echo "::error::Veracode CLI ${CLI_VERSION:-unknown} does not support --app-name/--create-app/--teams. Version $MIN_CLI_VERSION or later is required."
            exit 1
          fi

          # --- RBAC: link the scan to the application profile and its teams ----------
          APP_NAME="$(trim "${VERACODE_APP_NAME:-}")"
          TEAMS="$(printf '%s' "${VERACODE_TEAMS:-}" | tr -d '\r\n' | sed -e 's/[[:space:]]*,[[:space:]]*/,/g' -e 's/,,*/,/g' -e 's/^[[:space:]]*,*//' -e 's/,*[[:space:]]*$//')"
          rbac_args=()
          if [ -n "$APP_NAME" ]; then
            rbac_args=(--app-name "$APP_NAME" --create-app)
            if [ -n "$TEAMS" ]; then
              rbac_args+=(--teams "$TEAMS")
            fi
            echo "Application profile: $APP_NAME"
            echo "Teams: ${TEAMS:-<none: all teams of the API user>}"
          else
            echo "::warning::No application profile name available; results will only be visible to Security Leads."
          fi

          # --- Policy (same handling as the action) -----------------------------------
          POLICY="$(trim "${VERACODE_POLICY:-}")"
          policy_args=()
          POLICY_FILE=""
          if [ -n "$POLICY" ]; then
            ENCODED_POLICY="$(urlencode "$POLICY")"
            debug "Policy command: veracode policy get $ENCODED_POLICY"
            if ! (cd "$POLICY_DIR" && "$CLI" policy get "$ENCODED_POLICY"); then
              echo "::error::Failed to download policy $(esc "$POLICY")"
              exit 1
            fi
            if [ -f "$POLICY_DIR/$POLICY.rego" ]; then
              POLICY_FILE="$POLICY_DIR/$POLICY.rego"
            elif [ -f "$POLICY_DIR/$ENCODED_POLICY.rego" ]; then
              POLICY_FILE="$POLICY_DIR/$ENCODED_POLICY.rego"
            else
              echo "::warning::No matching IaC rules available in policy $(esc "$POLICY"). Proceeding without policy evaluation."
            fi
            if [ -n "$POLICY_FILE" ]; then
              policy_args=(--policy "$POLICY_FILE")
            fi
          fi

          # Exit code 3 = scan completed but did not pass policy. Anything else non-zero is an error.
          # --create-app creates the profile on the first scan and links to it when it already exists.
          run_scan() {
            local label="$1"; shift
            echo "Running: veracode $* ${rbac_args[*]-}"
            "$CLI" "$@" ${rbac_args[@]+"${rbac_args[@]}"}
            local rc=$?
            debug "$label exit code: $rc"
            if [ "$rc" -eq 3 ]; then
              POLICY_EXIT_FAILED=true
            elif [ "$rc" -ne 0 ]; then
              scan_error "Veracode CLI scan failed. Exit code: $rc, Command: veracode $*"
            fi
          }
          run_cli() {
            echo "Running: veracode $*"
            "$CLI" "$@"
            local rc=$?
            if [ "$rc" -ne 0 ]; then
              scan_error "Veracode CLI command failed. Exit code: $rc, Command: veracode $*"
            fi
          }

          # --- Scans --------------------------------------------------------------------
          run_scan "json" scan --source ./ --type directory --format json --output "$RESULTS_DIR/results.json" --temp "$CACHE_DIR" ${policy_args[@]+"${policy_args[@]}"}
          run_scan "table" scan --source ./ --type directory --format table --output "$RESULTS_DIR/results.txt" --temp "$CACHE_DIR" ${policy_args[@]+"${policy_args[@]}"}

          for sbom in "cyclonedx-xml:sbom_cyclonedx_xml.xml" "cyclonedx-json:sbom_cyclonedx_json.json" "spdx-tag-value:sbom_spdx_tag_value.json" "spdx-json:sbom_spdx_json.json" "github:sbom_github.json"; do
            run_cli sbom --source ./ --type directory --format "${sbom%%:*}" --output "$RESULTS_DIR/${sbom#*:}"
          done

          # --- Results ------------------------------------------------------------------
          if [ -f "$RESULTS_DIR/results.txt" ]; then
            echo "Veracode Container/IaC/Secrets Scan Summary"
            cat "$RESULTS_DIR/results.txt"
          else
            scan_error "Unable to locate scan results file: results.txt"
          fi

          if is_true "${FAIL_BUILD:-false}"; then
            if [ "$POLICY_EXIT_FAILED" = true ]; then
              POLICY_FAILED=true
            elif [ -f "$RESULTS_DIR/results.txt" ]; then
              if [ -n "$POLICY_FILE" ]; then
                if grep -Eq '^[[:space:]]+Failed[[:space:]]+│|│[[:space:]]+Failed[[:space:]]+│' "$RESULTS_DIR/results.txt"; then POLICY_FAILED=true; fi
              else
                if grep -Fq 'Policy Passed = false' "$RESULTS_DIR/results.txt"; then POLICY_FAILED=true; fi
              fi
            fi
          fi

          EXIT_CODE=0
          if [ "$POLICY_FAILED" = true ]; then
            echo "::error::Veracode Container Scanning failed"
            EXIT_CODE=1
          elif is_true "${FAIL_BUILD:-false}"; then
            echo "Veracode Container Scanning passed"
          fi
          if [ "$SCAN_ERROR" = true ] && is_true "${FAIL_BUILD_ON_ERROR:-false}"; then
            echo "Note: Build failed due to break_build_on_error flag being set to true."
            EXIT_CODE=1
          fi
          exit "$EXIT_CODE"

      # Upload problems never fail the job (same as the action, which ignored upload errors).
      - name: Store Veracode IaC/Secrets Scanning results
        if: ${{ !cancelled() }}
        continue-on-error: true
        uses: actions/upload-artifact@v7
        with:
          name: Veracode Container IaC Secrets Scanning Results
          path: ${{ runner.temp }}/veracode-iac-results/
          if-no-files-found: ignore
"""


def _yaml_dq(value: str) -> str:
    """YAML double-quoted scalar (backslash, quote and line breaks escaped)."""
    out = value.replace("\\", "\\\\").replace('"', '\\"')
    for ch, esc in ((chr(10), "n"), (chr(13), "r"), (chr(9), "t")):
        out = out.replace(ch, "\\" + esc)
    return '"' + out + '"'


def _yaml_scalar_value(raw: str) -> str:
    """Value of a one-line YAML scalar; a trailing ` # comment` is not part of it."""
    value, _ = _parse_inline_scalar(" " + raw)
    if value is not None:
        return value
    raw = raw.strip()
    if len(raw) >= 2 and raw[0] == raw[-1] == '"':
        return raw[1:-1].replace('\\"', '"').replace("\\\\", "\\")
    if len(raw) >= 2 and raw[0] == raw[-1] == "'":
        return raw[1:-1].replace("''", "'")
    return raw


def normalize_teams_for_cli(teams_value: str) -> str:
    """CLI --teams wants comma-separated names with no spaces around the commas."""
    parts = [p.strip() for p in teams_value.replace("\r", "").replace("\n", "").split(",")]
    return ",".join(p for p in parts if p)


def _indent_of(line: str) -> int:
    return len(line) - len(line.lstrip(" \t"))


def _render_iac_block(teams_value: str, item_indent: int, eol: str = "\n") -> str:
    block = _IAC_RBAC_STEP_BLOCK.replace(
        _IAC_TEAMS_PLACEHOLDER,
        f"          VERACODE_TEAMS: {_yaml_dq(normalize_teams_for_cli(teams_value))}\n",
        1,
    )
    delta = item_indent - _IAC_BLOCK_INDENT
    if delta != 0:
        out: list[str] = []
        for line in block.splitlines(keepends=True):
            if not line.strip():
                out.append(line)
            elif delta > 0:
                out.append(" " * delta + line)
            else:
                out.append(line[min(-delta, _indent_of(line)):])
        block = "".join(out)
    return block if eol == "\n" else block.replace("\n", eol)


def _replace_iac_action_step(content: str, teams_value: str) -> tuple[str, bool]:
    """Replace the veracode/container_iac_secrets_scanning step with the CLI block.

    Returns (content, changed). Leaves the content untouched when the action
    step is not found or the surrounding YAML is not shaped as expected.
    """
    lines = content.splitlines(keepends=True)
    uses_idx = next((i for i, ln in enumerate(lines) if _IAC_ACTION_USES_RE.match(ln)), None)
    if uses_idx is None:
        return content, False

    uses_line = lines[uses_idx]
    item_m = _YAML_ITEM_RE.match(uses_line)
    if item_m:
        start, item_indent = uses_idx, len(item_m.group("indent"))
    else:
        key_indent = _indent_of(uses_line)
        start = -1
        item_indent = -1
        for i in range(uses_idx - 1, -1, -1):
            ln = lines[i]
            if not ln.strip() or ln.lstrip().startswith("#"):
                continue
            m = _YAML_ITEM_RE.match(ln)
            if m and len(m.group("indent")) < key_indent:
                start, item_indent = i, len(m.group("indent"))
                break
            if _indent_of(ln) < key_indent:
                return content, False
        if start < 0:
            return content, False

    end = start + 1
    last_content = start
    while end < len(lines):
        ln = lines[end]
        if ln.strip():
            if _indent_of(ln) <= item_indent:
                break
            last_content = end
        end += 1
    end = last_content + 1

    rest = "".join(lines[end:])
    before = "".join(lines[:start])
    eol = _CRLF if _CRLF in content else "\n"
    block = _render_iac_block(teams_value, item_indent, eol)
    # Keep a blank line between the block and whatever followed the old step.
    sep = eol if rest and rest.split("\n", 1)[0].strip() else ""
    return before + block + sep + rest, True


def _update_iac_teams_value(content: str, teams_value: str, update_existing: bool) -> tuple[str, bool, bool]:
    """(content, changed, kept): kept when a different non-empty value is left alone."""
    desired = normalize_teams_for_cli(teams_value)
    changed = kept = False

    def replacer(m: re.Match) -> str:
        nonlocal changed, kept
        current, comment = _parse_inline_scalar(" " + m.group("value"))
        if current is None:
            current, comment = _yaml_scalar_value(m.group("value")), ""
        if current == desired:
            return m.group(0)
        if current and not update_existing:
            kept = True
            return m.group(0)
        changed = True
        prefix = m.group("prefix")
        if not prefix.endswith((" ", "\t")):
            prefix += " "
        return prefix + _yaml_dq(desired) + comment

    new_content = _IAC_TEAMS_LINE_RE.sub(replacer, content, count=1)
    return new_content, changed, kept


def apply_iac_rbac(content: str, teams_value: str, update_existing: bool = True) -> tuple[str, bool, str]:
    """Convert the IaC workflow to the CLI-with-RBAC step and/or set its teams.

    Returns (content, changed, action) where action is one of:
    converted, teams_updated, already_current, kept_existing, action_step_not_found.
    """
    if _IAC_RBAC_MARKER in content:
        new_content, changed, kept = _update_iac_teams_value(content, teams_value, update_existing)
        return new_content, changed, "teams_updated" if changed else "kept_existing" if kept else "already_current"
    new_content, converted = _replace_iac_action_step(content, teams_value)
    if converted:
        return new_content, True, "converted"
    return content, False, "action_step_not_found"


def _apply_teams_to_workflow(
    workflow_path: str, content: str, teams_value: str, update_existing: bool,
) -> tuple[str, bool, str]:
    """Return (new_content, changed, action) for one workflow file.

    A change is only returned when the result parses as YAML and differs from
    the original in nothing but the managed teams key (or, for an IaC
    conversion, the scanner job); otherwise action is invalid_yaml.
    """
    if workflow_path == IAC_WORKFLOW_PATH:
        new_content, changed, action = apply_iac_rbac(content, teams_value, update_existing)
    else:
        new_content, changed, action = _edit_uploadandscan_teams(content, teams_value, update_existing)
    if changed and not _workflow_edit_is_valid(workflow_path, content, new_content, teams_value):
        return content, False, "invalid_yaml"
    return new_content, changed, action


def inject_teams_into_workflows(
    api_base: str, org: str, repo: str, token: str, teams_value: str,
    update_existing: bool = False,
    log: Callable[[str], None] = tprint,
    include_iac_rbac: bool = False,
    file_actions: dict[str, str] | None = None,
    existing_teams: dict[str, str] | None = None,
) -> tuple[bool, str]:
    """Inject/update teams in the policy and sandbox scan workflows and, with
    include_iac_rbac, convert the IaC/Secrets workflow to the Veracode CLI with
    RBAC (--app-name/--create-app/--teams) and keep its teams in sync.

    Without update_existing, a non-empty teams value already in a file is kept,
    and a new IaC step takes the teams already in the policy (else sandbox) scan
    workflow, so all scan types of a repo keep the same teams.

    file_actions / existing_teams, when given, receive per-file actions and the
    teams each file had before this run, for the report.
    """
    workflow_files = [
        ".github/workflows/veracode-policy-scan.yml",
        ".github/workflows/veracode-sandbox-scan.yml",
    ]
    if include_iac_rbac:
        workflow_files.append(IAC_WORKFLOW_PATH)
    modified_count = 0
    kept_count = 0
    failed_count = 0
    files_checked = 0
    found_teams: dict[str, str] = {}

    def record(path: str, action: str) -> None:
        if file_actions is not None:
            file_actions[path.split("/")[-1]] = action

    for workflow_path in workflow_files:
        file_name = workflow_path.split("/")[-1]
        url = f"{api_base}/repos/{org}/{repo}/contents/{workflow_path}"
        r = request("GET", url, token, params={"ref": "main"})
        if r.status_code == 404:
            record(workflow_path, "not_found")
            continue
        if r.status_code != 200:
            failed_count += 1
            record(workflow_path, f"get_failed:{r.status_code}")
            log(f"  [{org}] Failed to fetch {workflow_path} on main: HTTP {r.status_code}")
            continue

        files_checked += 1
        file_data = r.json()
        sha = file_data.get("sha")
        raw_content = b64decode(file_data.get("content", "")).decode("utf-8")
        found_teams[workflow_path] = existing_workflow_teams(workflow_path, raw_content)
        if existing_teams is not None and found_teams[workflow_path]:
            existing_teams[file_name] = found_teams[workflow_path]
        file_teams = teams_value
        if workflow_path == IAC_WORKFLOW_PATH and not update_existing:
            file_teams = (found_teams.get(".github/workflows/veracode-policy-scan.yml")
                          or found_teams.get(".github/workflows/veracode-sandbox-scan.yml")
                          or teams_value)

        try:
            new_content, changed, action = _apply_teams_to_workflow(
                workflow_path, raw_content, file_teams, update_existing,
            )
            if not changed:
                if action == "action_step_not_found":
                    log(f"  [{org}] {file_name}: veracode/container_iac_secrets_scanning step not found - "
                        f"IaC RBAC not applied, manual review needed.")
                elif action == "invalid_yaml":
                    failed_count += 1
                    log(f"  [{org}] {file_name}: edit would not produce valid YAML (or would change "
                        f"other keys) - not written, manual review needed.")
                elif action == "unrecognized_teams_value":
                    log(f"  [{org}] {file_name}: existing 'teams' value is not a plain string or list - "
                        f"not changed, manual review needed.")
                elif action == "kept_existing":
                    kept_count += 1
                    log(f"  [{org}] {file_name}: kept existing teams "
                        f"'{found_teams[workflow_path]}' (--overwrite-teams replaces them)")
                record(workflow_path, action)
                continue

        except Exception as exc:
            failed_count += 1
            log(f"  [{org}] Regex injection error for {workflow_path}: {exc}")
            record(workflow_path, f"error:{exc}")
            continue

        if action == "converted":
            message = f"Convert {file_name} to Veracode CLI with RBAC (app profile and teams)"
        else:
            message = f"Update teams parameter in {file_name}"
        payload = {
            "message": message,
            "content": b64encode(new_content.encode("utf-8")).decode("utf-8"),
            "sha": sha,
            "branch": "main",
        }
        r = put_contents(url, token, payload, log)

        if r.status_code == 409 and not _pr_required(r):
            # Stale sha race: re-fetch and retry once with fresh sha.
            log(f"  [{org}] PUT {workflow_path} returned 409 (stale sha) - refetching and retrying")
            r_refetch = request("GET", url, token, params={"ref": "main"})
            if r_refetch.status_code == 200:
                fresh_sha = r_refetch.json().get("sha")
                fresh_content = b64decode(r_refetch.json().get("content", "")).decode("utf-8")
                fresh_new, fresh_changed, fresh_action = _apply_teams_to_workflow(
                    workflow_path, fresh_content, file_teams, update_existing,
                )
                if not fresh_changed:
                    if fresh_action == "invalid_yaml":
                        failed_count += 1
                    elif fresh_action == "kept_existing":
                        kept_count += 1
                    record(workflow_path, fresh_action)
                    continue
                action = fresh_action
                payload["sha"] = fresh_sha
                payload["content"] = b64encode(fresh_new.encode("utf-8")).decode("utf-8")
                r = put_contents(url, token, payload, log)

        if r.status_code in (200, 201):
            modified_count += 1
            record(workflow_path, action)
            if action == "converted":
                source = "" if file_teams == teams_value else ", from the policy/sandbox workflow"
                log(f"  [{org}] {file_name}: converted to Veracode CLI with RBAC "
                    f"(teams: {normalize_teams_for_cli(file_teams) or 'none'}{source})")
        elif r.status_code == 409:
            failed_count += 1
            record(workflow_path, "failed:409")
            log(f"  [{org}] {workflow_path} on main: 409 conflict after retry. "
                f"Likely a branch protection rule requires PRs - manual fix needed.")
        elif r.status_code == 422 and "protected branch" in r.text.lower():
            failed_count += 1
            record(workflow_path, "failed:protected_branch")
            log(f"  [{org}] {workflow_path} on main: protected branch - direct push rejected. "
                f"Manual fix or PR required.")
        else:
            failed_count += 1
            record(workflow_path, f"failed:{r.status_code}")
            log(f"  [{org}] Failed to update {workflow_path} on main: {r.status_code} {r.text[:200]}")

    if failed_count > 0:
        if modified_count > 0:
            return False, f"failed_{failed_count}_files_updated_{modified_count}"
        return False, f"failed_{failed_count}_files"
    if modified_count > 0:
        return True, f"teams_updated_{modified_count}_files"
    if kept_count > 0:
        return True, f"teams_kept_existing_{kept_count}_files"
    if files_checked == 0:
        return False, "no_workflow_files_found"
    return True, "teams_already_current"


# ---------------------------------------------------------------------------
# veracode.yml helpers
# ---------------------------------------------------------------------------

PR_BRANCH = "veracode-bulk-integration"
_CONTENTS_URL_RE = re.compile(r"^(?P<base>.+)/repos/(?P<org>[^/]+)/(?P<repo>[^/]+)/contents/(?P<path>.+)$")
_pr_lock = threading.Lock()
_pr_branch_ready: set[str] = set()  # org/repo branches prepared this run (never reset twice)
pr_fallback_rows: list[list[str]] = []  # [org, repo, file, pr_url_or_note]


def _pr_required(r: requests.Response) -> bool:
    """main rejects direct commits (branch protection or ruleset)."""
    if r.status_code not in (403, 409, 422):
        return False
    text = (r.text or "").lower()
    return any(k in text for k in ("pull request", "protected branch", "repository rule", "rule violation"))


def put_contents(url: str, token: str, payload: dict[str, Any],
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


def _put_veracode_yml_with_backup(
    api_base: str,
    org: str,
    repo: str,
    token: str,
    yml_content: str,
    update_message: str = "Update veracode.yml with new configuration",
    preread: requests.Response | None = None,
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
        if original_text is not None and original_text.replace(_CRLF, "\n") == yml_content.replace(_CRLF, "\n"):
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
        return (True, "updated_with_backup") if r_put.status_code in (200, 201) else (False, f"put_failed:{r_put.status_code}")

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
    return _put_veracode_yml_with_backup(api_base, org, repo, token, yml_content)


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
            ent_tok = AppToken(app.enterprise_token(enterprise), app, enterprise, enterprise=True)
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
                "Retry without --enterprise to see accessible orgs: python script.py --dry-run",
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


def ensure_veracode_repo_imported(
    api_base: str,
    org: str,
    token: str,
    do_apply: bool,
    onboarding_yml_content: str | None,
    auto_import: bool = False,
    web_base: str = "https://github.com",
    cached_clone_dir: str | None = None,
    log: Callable[[str], None] = tprint,
) -> tuple[bool, dict[str, Any]]:
    details: dict[str, Any] = {"repo": INTEGRATION_REPO_NAME}
    exists = repo_exists(api_base, org, INTEGRATION_REPO_NAME, token)
    is_empty = exists and repo_is_empty(api_base, org, INTEGRATION_REPO_NAME, token)

    def _run_post_import_steps() -> None:
        # Ensure default branch is 'main' before any content operations
        db_ok, db_action = set_default_branch(api_base, org, INTEGRATION_REPO_NAME, token, "main", log)
        details["default_branch_action"] = db_action
        if not db_ok and db_action != "already_main":
            log(f"  [{org}] Warning: could not set default branch to main ({db_action})")

        default_yml_url = f"{api_base}/repos/{org}/{INTEGRATION_REPO_NAME}/contents/default-veracode.yml"
        r_default = request("GET", default_yml_url, token, params={"ref": "main"})
        if r_default.status_code == 200:
            return
        if r_default.status_code != 404:
            details["veracode_yml_injected"] = f"get_failed:{r_default.status_code}"
            log(f"  [{org}] Warning: could not check default-veracode.yml on 'main' "
                f"(HTTP {r_default.status_code}) - skipping onboarding veracode.yml injection")
            return
        _, yml_action = inject_veracode_yml(api_base, org, INTEGRATION_REPO_NAME, token, onboarding_yml_content, log)
        details["veracode_yml_injected"] = yml_action

    if exists and not is_empty:
        details["status"] = "repo_exists"
        details["_repo_confirmed_present"] = True
        if do_apply:
            _run_post_import_steps()
            if details.get("veracode_yml_injected") not in (None, "already_current"):
                details["status"] = "repo_exists_post_import_incomplete"
        return True, details

    if is_empty:
        details["was_empty"] = True

    details["status"] = "missing"
    if not do_apply:
        details["note"] = "dry_run_only"
        return False, details

    if not exists:
        create_repo(api_base, org, INTEGRATION_REPO_NAME, token)
        details["created"] = True

    if auto_import:
        if not check_git_available():
            log(f"  [{org}] Git CLI not available - skipping auto import")
        else:
            ok, message = git_mirror_import(
                INTEGRATION_SOURCE_URL, org, INTEGRATION_REPO_NAME, token, web_base, cached_clone_dir,
                mirror=True,  # new or empty repo only: nothing to prune
            )
            if ok:
                log(f"  [{org}] Push succeeded - waiting for GitHub to process the import (up to 15 min)...")
                branch_visible = wait_for_main_branch(api_base, org, INTEGRATION_REPO_NAME, token, log=log)
                if branch_visible:
                    details["status"] = "repo_created_and_imported"
                    details["import_method"] = "git_cli_auto"
                    details["_repo_confirmed_present"] = True
                    _run_post_import_steps()
                    return True, details
                log(f"  [{org}] Warning: main branch not visible after 15 minutes - "
                    f"GitHub may still be processing. Re-run to complete post-import steps.")
                details["status"] = "repo_created_import_incomplete"
                details["import_method"] = "git_cli_auto"
                return True, details
            else:
                log(f"  [{org}] Auto import failed: {message}")

    details["status"] = "repo_created_manual_import_required"
    details["import_instructions"] = {
        "web_importer_url": f"{web_base.rstrip('/')}/{org}/{INTEGRATION_REPO_NAME}/import",
        "source_url": INTEGRATION_SOURCE_URL,
        "note": "Manual import required - use GitHub web UI",
    }
    return False, details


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
) -> None:
    try:
        r = veracode_request("GET", endpoint, api_id, api_key, params=params)
        if r.status_code == 200:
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
) -> dict[str, tuple[str, str]]:
    perms = {
        "contents": ("write", "veracode.yml and the veracode repo contents"),
        "organization_administration": (
            "write" if fixes_actions_allowlist else "read",
            "Workflow App installation check, Actions policy"
            + (" (and --fix-actions-allowlist)" if fixes_actions_allowlist else ""),
        ),
        "organization_secrets": ("write" if sets_secrets else "read", "org secrets"),
    }
    if writes_workflows:
        perms["workflows"] = ("write", "writing .github/workflows/* in the veracode repo")
    if creates_repo or writes_workflows:
        perms["administration"] = ("write", "creating the veracode repo, setting its default branch")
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
) -> tuple[bool, list[str]]:
    errors: list[str] = []
    print("\n[VALIDATION] Checking credentials...")

    if app is not None:
        _validate_github_app(app, required_app_permissions or {}, errors)
    else:
        _validate_github_token(api_base, token, required_scopes, errors)

    if veracode_api_id and veracode_api_key and check_veracode:
        _probe_veracode("Veracode credentials (SCA workspaces)", "/srcclr/v3/workspaces",
                        veracode_api_id, veracode_api_key, errors, params={"size": 1, "page": 0},
                        forbidden_msg="VERACODE_API_ID/KEY cannot list SCA workspaces (HTTP 403): agent tokens "
                                      "need a human user with Security Lead or Workspace Administrator (SCA "
                                      "APIs don't accept API service accounts); or pass --skip-agent-token")
    separate = bool(identity_api_id and identity_api_key)
    iid, ikey = (identity_api_id, identity_api_key) if separate else (veracode_api_id, veracode_api_key)
    ilabel = "Veracode admin credentials (VERACODE_ADMIN_API_*)" if separate else "Veracode credentials"
    ienv = "VERACODE_ADMIN_API_ID/KEY" if separate else "VERACODE_API_ID/KEY"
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
                        forbidden_is_error=False)

    if errors:
        print(f"\n[VALIDATION] Failed with {len(errors)} error(s)")
        return False, errors
    print("[VALIDATION] All credentials validated successfully\n")
    return True, []


# ---------------------------------------------------------------------------
# Teams map loading
# ---------------------------------------------------------------------------

def load_teams_map(teams_file: str) -> dict[str, str]:
    teams_map: dict[str, str] = {}
    with open(teams_file, newline="", encoding="utf-8-sig") as f:
        reader = csv.DictReader(f)
        fieldnames = [fn.strip() for fn in (reader.fieldnames or [])]
        if "org" not in fieldnames or "teams" not in fieldnames:
            raise ValueError(
                f"CSV '{teams_file}' must have 'org' and 'teams' columns (found: {fieldnames})"
            )
        reader.fieldnames = fieldnames
        for row in reader:
            org_name = (row.get("org") or "").strip()
            teams_value = (row.get("teams") or "").strip()
            if org_name:
                teams_map[org_name] = teams_value
    print(f"[teams-map] Loaded {len(teams_map)} org->teams mappings from {teams_file}")
    return teams_map


# ---------------------------------------------------------------------------
# Per-org processing
# ---------------------------------------------------------------------------

def process_org(
    org: str,
    org_idx: int,
    ctx: RunContext,
    cached_clone_dir: str | None = None,
    buf: OrgBuffer | None = None,
) -> None:
    if buf is None:
        buf = OrgBuffer(org, org_idx, ctx.total_orgs, flush_on_add=True)

    progress_pct = (org_idx / ctx.total_orgs) * 100 if ctx.total_orgs else 100.0
    if buf.flush_on_add:
        buf.add(f"\n[{org_idx}/{ctx.total_orgs} ({progress_pct:.1f}%)] Processing: {org}")

    now = datetime.now()
    entry: dict[str, Any] = {
        "org": org,
        "timestamp": now.isoformat(),
        "timestamp_readable": now.strftime("%Y-%m-%d %H:%M:%S %A"),
    }

    has_org_token = True
    if ctx.app is not None:
        try:
            ctx.app.token(org)
        except AppAuthError as exc:
            if ctx.do_install_self and isinstance(exc, AppNotInstalledError) and ctx.enterprise and ctx.self_client_id:
                self_ok, self_details = install_enterprise_app(
                    ctx.api_base,
                    ctx.enterprise,
                    org,
                    ctx.enterprise_token(),
                    ctx.self_client_id,
                    app_label=ctx.self_app_slug or f"app:{ctx.app.app_id}",
                    log=buf.add,
                )
                entry["self_app_install"] = {"installed": self_ok, **self_details}
                if self_ok:
                    ctx.app.register_installation(org, self_details.get("installation_id"))
                    with ctx.stats_lock:
                        ctx.stats.self_app_installed += 1
                    try:
                        ctx.app.token(org)
                        exc = None
                    except AppAuthError as retry_exc:
                        exc = retry_exc
                        entry["self_app_install"]["token_error"] = str(retry_exc)
                else:
                    with ctx.stats_lock:
                        ctx.stats.self_app_install_failed += 1
            if exc is not None:
                only_enterprise_actions = (
                    ctx.do_install_app
                    and not ctx.do_install_self
                    and not ctx.do_fix_repos
                    and not ctx.do_apply_repo
                    and not ctx.do_set_teams
                    and not ctx.do_update_yml
                    and not ctx.do_set_secrets
                    and not ctx.do_fix_actions_allowlist
                )
                if only_enterprise_actions and isinstance(exc, AppNotInstalledError):
                    has_org_token = False
                else:
                    status = "not_installed" if isinstance(exc, AppNotInstalledError) else "auth_failed"
                    entry["github_app_auth"] = {"status": status, "error": str(exc)}
                    buf.add(f"  [ERROR] {exc}")
                    with ctx.report_lock:
                        append_report_entry(ctx.report_path, entry)
                    with ctx.stats_lock:
                        ctx.stats.processed += 1
                        ctx.stats.orgs_failed += 1
                    record_org_result(ctx, org, True, log=buf.add)
                    return

    if ctx.do_set_teams or ctx.do_create_teams or ctx.do_provision_sa or ctx.do_audit_sa:
        if ctx.teams_mode == "auto":
            teams_value: str | None = org
        elif ctx.teams_mode == "hybrid":
            teams_value = ctx.teams_map.get(org, "").strip() or org
        else:
            teams_value = ctx.teams_map.get(org, "").strip() or None
        if teams_value and ctx.team_prefix:
            teams_value = ctx.team_prefix + teams_value
    else:
        teams_value = None

    # Teams already in the org's workflows win for platform steps unless --overwrite-teams.
    existing_org_teams = ""
    if teams_value and not ctx.overwrite_teams and (ctx.do_create_teams or ctx.do_provision_sa or ctx.do_audit_sa):
        existing_org_teams = read_existing_org_teams(ctx.api_base, org, ctx.token_for(org))
        if existing_org_teams:
            buf.add(f"  Existing workflow teams '{existing_org_teams}': used for the service account; "
                    f"team '{teams_value}' not created")
    platform_teams = existing_org_teams or teams_value

    # IDs captured during this run so the team<->workspace link step can reuse
    # them instead of re-resolving by name.
    captured_team_id: str | None = None
    captured_workspace_id: str | None = None

    # --- Fix existing repos (compensatory pass) -------------------------------
    if ctx.do_fix_repos:
        try:
            fix_teams_value: str | None = None
            if ctx.teams_mode != "none":
                if ctx.teams_mode == "auto":
                    fix_teams_value = org
                elif ctx.teams_mode == "hybrid":
                    fix_teams_value = ctx.teams_map.get(org, "").strip() or org
                else:
                    fix_teams_value = ctx.teams_map.get(org, "").strip() or None
                if fix_teams_value and ctx.team_prefix:
                    fix_teams_value = ctx.team_prefix + fix_teams_value

            health = check_repo_health(
                ctx.api_base, org, INTEGRATION_REPO_NAME, ctx.token_for(org),
                yml_content=ctx.yml_content,
                teams_value=fix_teams_value,
                onboarding_yml_content=ctx.onboarding_yml_content,
                dry_run=ctx.dry_run,
                web_base=ctx.web_base,
                cached_clone_dir=cached_clone_dir,
                log=buf.add,
                include_iac_rbac=ctx.do_iac_rbac,
                overwrite_teams=ctx.overwrite_teams,
            )
            fix_entry: dict[str, Any] = {
                "repo_exists": health.repo_exists,
                "repo_empty": health.repo_empty,
                "default_branch": health.default_branch,
                "default_branch_ok": health.default_branch_ok,
                "default_branch_action": health.default_branch_action,
                "veracode_yml_present": health.veracode_yml_present,
                "veracode_yml_action": health.veracode_yml_action,
                "teams_action": health.teams_action,
                "reimport_action": health.reimport_action,
                "needs_remediation": health.needs_remediation,
            }
            if health.teams_files:
                fix_entry["teams_files"] = health.teams_files
            if health.teams_existing:
                fix_entry["teams_existing"] = health.teams_existing
            entry["fix_repos"] = fix_entry
            with ctx.stats_lock:
                ctx.stats.fix_repos_checked += 1
                if not health.repo_exists or health.repo_empty:
                    ctx.stats.fix_repos_skipped += 1
                elif health.needs_remediation:
                    ctx.stats.fix_repos_remediated += 1
                if health.default_branch_action == "already_main":
                    ctx.stats.default_branch_ok += 1
                elif health.default_branch_action == "set_to_main":
                    ctx.stats.default_branch_fixed += 1
                elif health.default_branch_action in ("failed", "read_failed") or (
                    not ctx.dry_run and health.default_branch_action == "branch_not_found"
                ):
                    ctx.stats.default_branch_failed += 1

                ta = health.teams_action
                if ta.startswith("teams_updated"):
                    ctx.stats.teams_updated += 1
                elif ta.startswith("teams_kept_existing"):
                    ctx.stats.teams_kept += 1
                elif ta == "teams_already_current":
                    ctx.stats.teams_skipped += 1
                elif ta in ("no_workflow_files_found",):
                    ctx.stats.teams_failed += 1
                elif ta.startswith("error") or ta.startswith("failed"):
                    ctx.stats.teams_failed += 1

                ya = health.veracode_yml_action
                if ya in ("created", "updated_with_backup"):
                    ctx.stats.yml_updated += 1
                elif ya in ("present_no_update", "already_current"):
                    ctx.stats.yml_skipped += 1
                elif ya.startswith(("failed", "put_failed", "get_failed", "backup_failed", "invalid_yaml")):
                    ctx.stats.yml_failed += 1

                ra = health.reimport_action
                if ra == "reimported":
                    ctx.stats.reimports_done += 1
                elif ra.startswith("failed") or ra in ("git_not_available", "reimport_main_not_visible"):
                    ctx.stats.reimports_failed += 1
        except Exception as exc:
            entry["fix_repos"] = {"error": str(exc)}
            with ctx.stats_lock:
                ctx.stats.fix_repos_checked += 1
            buf.add(f"  Fix-repos error: {str(exc)[:80]}")

    repo_confirmed_present = False
    if not ctx.do_fix_repos and has_org_token:
        try:
            repo_ok, repo_details = ensure_veracode_repo_imported(
                ctx.api_base, org, ctx.token_for(org),
                do_apply=ctx.do_apply_repo,
                onboarding_yml_content=ctx.onboarding_yml_content,
                auto_import=ctx.do_apply_repo,
                web_base=ctx.web_base,
                cached_clone_dir=cached_clone_dir,
                log=buf.add,
            )
            repo_confirmed_present = repo_details.pop("_repo_confirmed_present", False)
            entry["veracode_repo"] = {"present": repo_ok, **repo_details}
            with ctx.stats_lock:
                if repo_ok:
                    ctx.stats.repo_success += 1
                else:
                    ctx.stats.repo_fail += 1
            if not repo_ok:
                with ctx.rows_lock:
                    ctx.missing_repo_rows.append([org, INTEGRATION_REPO_NAME, repo_details.get("status", "missing")])
        except Exception as exc:
            entry["veracode_repo"] = {"present": None, "status": "error", "error": str(exc)}
            with ctx.rows_lock:
                ctx.missing_repo_rows.append([org, INTEGRATION_REPO_NAME, f"error:{exc}"])
            with ctx.stats_lock:
                ctx.stats.repo_fail += 1
            buf.add(f"  Repo error: {str(exc)[:80]}")

    # --- Veracode platform team creation (Identity API) -----------------------
    if ctx.do_create_teams and existing_org_teams:
        entry["veracode_team_platform"] = {"team_name": teams_value, "team_id": None,
                                           "action": "skipped_existing_teams", "existing": existing_org_teams}
    elif ctx.do_create_teams and teams_value and ctx.identity_api_id and ctx.identity_api_key:
        try:
            team_id, team_action = ensure_veracode_team(
                teams_value, ctx.identity_api_id, ctx.identity_api_key, log=buf.add,
            )
            captured_team_id = team_id
            entry["veracode_team_platform"] = {
                "team_name": teams_value,
                "team_id": team_id,
                "action": team_action,
            }
            with ctx.stats_lock:
                if team_action == "created":
                    ctx.stats.teams_created_on_platform += 1
                elif team_action == "already_exists":
                    ctx.stats.teams_already_exist_on_platform += 1
                else:
                    ctx.stats.teams_create_failed_on_platform += 1
        except Exception as exc:
            entry["veracode_team_platform"] = {
                "team_name": teams_value,
                "team_id": None,
                "action": f"error:{exc}",
            }
            with ctx.stats_lock:
                ctx.stats.teams_create_failed_on_platform += 1
            buf.add(f"  Platform team creation error: {str(exc)[:80]}")

    # --- Teams injection (independent, idempotent) ----------------------------
    if ctx.do_set_teams and teams_value and not ctx.do_fix_repos:
        try:
            if repo_confirmed_present or (
                repo_exists(ctx.api_base, org, INTEGRATION_REPO_NAME, ctx.token_for(org)) and
                not repo_is_empty(ctx.api_base, org, INTEGRATION_REPO_NAME, ctx.token_for(org))
            ):
                file_actions: dict[str, str] = {}
                existing: dict[str, str] = {}
                teams_ok, teams_msg = inject_teams_into_workflows(
                    ctx.api_base, org, INTEGRATION_REPO_NAME, ctx.token_for(org), teams_value,
                    update_existing=ctx.overwrite_teams,
                    log=buf.add,
                    include_iac_rbac=ctx.do_iac_rbac,
                    file_actions=file_actions,
                    existing_teams=existing,
                )
                entry["teams_injection"] = {"success": teams_ok, "action": teams_msg, "value": teams_value,
                                            "files": file_actions, "existing": existing}
                with ctx.stats_lock:
                    if teams_ok:
                        if "updated" in teams_msg:
                            ctx.stats.teams_updated += 1
                        elif teams_msg.startswith("teams_kept_existing"):
                            ctx.stats.teams_kept += 1
                        else:
                            ctx.stats.teams_skipped += 1
                    else:
                        ctx.stats.teams_failed += 1
            else:
                entry["teams_injection"] = {"success": False, "action": "repo_not_ready", "value": teams_value}
                with ctx.stats_lock:
                    ctx.stats.teams_skipped += 1
        except Exception as exc:
            entry["teams_injection"] = {"success": False, "action": f"error:{exc}", "value": teams_value}
            with ctx.stats_lock:
                ctx.stats.teams_failed += 1
            buf.add(f"  Teams injection error: {str(exc)[:80]}")

    try:
        org_tok = ctx.token_for(org) if has_org_token else None
        ent_tok = ctx.enterprise_token() if (ctx.enterprise and ctx.app is not None) else None
        app_ok, app_details = check_app_installed(
            ctx.api_base,
            ctx.web_base,
            org,
            org_tok,
            enterprise=ctx.enterprise,
            enterprise_token=ent_tok,
            client_id=ctx.app_client_id,
        )
        if not app_ok and ctx.do_install_app and ctx.enterprise and ctx.app_client_id:
            fallback_url = app_details.get("install_url")
            app_ok, install_details = install_workflow_app(
                ctx.api_base,
                ctx.enterprise,
                org,
                ent_tok or ctx.enterprise_token(),
                ctx.app_client_id,
                log=buf.add,
            )
            if not app_ok and fallback_url:
                install_details.setdefault("install_url", fallback_url)
            app_details = install_details
        entry["workflow_app"] = {"installed": app_ok, **app_details}
        with ctx.stats_lock:
            if app_ok:
                ctx.stats.app_installed += 1
                if app_details.get("status") == "installed":
                    ctx.stats.app_newly_installed += 1
            else:
                ctx.stats.app_missing += 1
                if str(app_details.get("status", "")).startswith("install_failed"):
                    ctx.stats.app_install_failed += 1
        if not app_ok:
            note = str(app_details.get("status") or "missing")
            if app_details.get("error"):
                note = f"{note}: {app_details['error']}"
            with ctx.rows_lock:
                ctx.missing_app_rows.append([org, APP_SLUG, note])
                if app_details.get("install_url"):
                    reason = "install_failed_manual_fallback" if ctx.do_install_app else "manual_install_required"
                    ctx.manual_links_rows.append([org, app_details["install_url"], reason])
    except Exception as exc:
        entry["workflow_app"] = {"installed": None, "status": "error", "error": str(exc)}
        with ctx.rows_lock:
            ctx.missing_app_rows.append([org, APP_SLUG, f"error:{exc}"])
        with ctx.stats_lock:
            ctx.stats.app_missing += 1
            if ctx.do_install_app:
                ctx.stats.app_install_failed += 1
        buf.add(f"  App check error: {str(exc)[:80]}")

    if has_org_token:
        try:
            allow = check_actions_allowlist(ctx.api_base, org, ctx.token_for(org))
            blocking = ("local_only", "selected_missing", "actions_disabled", "repo_not_enabled")
            if ctx.do_fix_actions_allowlist and allow.get("status") in blocking:
                fixed_ok, allow = fix_actions_allowlist(
                    ctx.api_base, org, ctx.token_for(org), allow, log=buf.add,
                )
                with ctx.stats_lock:
                    if fixed_ok:
                        ctx.stats.actions_fixed += 1
                    elif str(allow.get("fix_action", "")).startswith("failed"):
                        ctx.stats.actions_fix_failed += 1
            entry["actions_allowlist"] = allow
            status = allow["status"]
            with ctx.stats_lock:
                if status in ("all_allowed", "selected_ok"):
                    ctx.stats.actions_allowed += 1
                elif status == "no_permission":
                    ctx.stats.actions_no_permission += 1
                elif status in blocking:
                    ctx.stats.actions_missing += 1
            if status in blocking:
                missing = allow.get("missing", [])
                preview = ", ".join(missing[:4]) + (f" (+{len(missing) - 4} more)" if len(missing) > 4 else "")
                buf.add(f"  [WARNING] Actions allowlist incomplete - integration will break: {allow['detail']}")
                if preview:
                    buf.add(f"            Missing: {preview}")
                with ctx.rows_lock:
                    ctx.actions_allowlist_rows.append(
                        [org, status, "; ".join(missing) if missing else allow.get("detail", "")]
                    )
        except Exception as exc:
            entry["actions_allowlist"] = {"status": "error", "missing": [], "detail": str(exc)[:120]}
            buf.add(f"  Actions allowlist check error: {str(exc)[:80]}")

    # --- veracode.yml update --------------------------------------------------
    if ctx.do_update_yml and ctx.yml_content and not ctx.do_fix_repos:
        try:
            yml_ok, yml_action = update_veracode_yml_in_repo(
                ctx.api_base, org, INTEGRATION_REPO_NAME, ctx.token_for(org), ctx.yml_content,
                repo_is_known_present=repo_confirmed_present,
                log=buf.add,
            )
            entry["veracode_yml_update"] = {"success": yml_ok, "action": yml_action}
            with ctx.stats_lock:
                if yml_ok and yml_action == "already_current":
                    ctx.stats.yml_skipped += 1
                elif yml_ok:
                    ctx.stats.yml_updated += 1
                elif yml_action in ("repo_not_found", "repo_empty"):
                    ctx.stats.yml_skipped += 1
                else:
                    ctx.stats.yml_failed += 1
        except Exception as exc:
            entry["veracode_yml_update"] = {"success": False, "action": f"error:{exc}"}
            with ctx.stats_lock:
                ctx.stats.yml_failed += 1
            buf.add(f"  veracode.yml update error: {str(exc)[:80]}")

    if (ctx.dry_run and has_org_token) or ctx.do_set_secrets:
        try:
            if ctx.dry_run:
                results = check_veracode_secrets_status(ctx.api_base, org, ctx.token_for(org))
                counts = {
                    v: sum(1 for x in results.values() if x == v)
                    for v in ("no_permission", "missing", "exists", "error")
                }
                with ctx.stats_lock:
                    ctx.stats.secrets_checked += 1
                    if counts["no_permission"] == 3:
                        status = "no_permission"
                        ctx.stats.secrets_no_permission += 1
                    elif counts["error"] == 3:
                        status = "error"
                        ctx.stats.secrets_fail += 1
                    elif counts["missing"] == 0 and counts["no_permission"] == 0 and counts["error"] == 0:
                        status = "all_exist"
                        ctx.stats.secrets_all_exist += 1
                    elif counts["exists"] == 0 and counts["no_permission"] == 0 and counts["error"] == 0:
                        status = "all_missing"
                        ctx.stats.secrets_all_missing += 1
                    else:
                        status = "partial"
                        ctx.stats.secrets_partial += 1
                entry["secrets"] = {"status": status, "results": results}
                if ctx.do_audit_sa and ctx.identity_api_id and ctx.identity_api_key:
                    if not teams_value:
                        entry["veracode_service_account"] = {"status": "skipped_no_team"}
                    else:
                        warn_days = (
                            ctx.rotate_expiring_days
                            if ctx.rotate_expiring_days is not None
                            else _DEFAULT_SA_AUDIT_WARN_DAYS
                        )
                        sa_username = _render_sa_template(ctx.sa_username_template, org, teams_value)
                        sa_audit = audit_veracode_service_account(
                            sa_username,
                            platform_teams,
                            ctx.sa_roles,
                            warn_days,
                            ctx.identity_api_id,
                            ctx.identity_api_key,
                            log=buf.add,
                        )
                        entry["veracode_service_account"] = sa_audit
                        audit_status = sa_audit.get("status", "error")
                        with ctx.stats_lock:
                            if audit_status == "ok":
                                ctx.stats.sa_already_current += 1
                            elif audit_status in ("expiring", "expired", "no_credentials", "missing", "drift"):
                                ctx.stats.sa_expiring += 1
                            else:
                                ctx.stats.sa_failed += 1
                        if audit_status != "ok":
                            days_str = "" if sa_audit.get("days_remaining") is None else str(sa_audit["days_remaining"])
                            with ctx.rows_lock:
                                ctx.expiring_sa_rows.append([
                                    org,
                                    sa_username,
                                    platform_teams,
                                    audit_status,
                                    str(sa_audit.get("expiration_ts") or ""),
                                    days_str,
                                ])

            elif ctx.do_set_secrets:
                key_info = get_org_public_key(ctx.api_base, org, ctx.token_for(org), buf.add)
                if not key_info:
                    entry["secrets"] = {
                        "status": "error",
                        "error": "Could not fetch org Actions public key (admin:org?) - credentials not rotated",
                    }
                    with ctx.stats_lock:
                        ctx.stats.secrets_fail += 1
                else:
                    sa_api_id = ctx.veracode_sa_api_id
                    sa_api_key = ctx.veracode_sa_api_key
                    sa_ready = True

                    if ctx.do_provision_sa:
                        if not teams_value:
                            entry["veracode_service_account"] = {"action": "skipped_no_team"}
                            entry["secrets"] = {"status": "skipped", "detail": "no team configured for org"}
                            sa_ready = False
                        else:
                            sa_team_id: str | list[str] | None = None if existing_org_teams else captured_team_id
                            if not sa_team_id:
                                ids: list[str] = []
                                for name in normalize_teams_for_cli(platform_teams).split(","):
                                    try:
                                        tid = _find_veracode_team_by_name(
                                            name, ctx.identity_api_id, ctx.identity_api_key, log=buf.add,
                                        )
                                    except VeracodeLookupError:
                                        tid = None
                                    if not tid:
                                        ids = []
                                        break
                                    ids.append(tid)
                                sa_team_id = (ids[0] if len(ids) == 1 else ids) or None
                            if not sa_team_id:
                                entry["veracode_service_account"] = {
                                    "team_name": platform_teams,
                                    "action": "team_not_found",
                                }
                                hint = "" if existing_org_teams else " - run with --create-teams"
                                entry["secrets"] = {
                                    "status": "error",
                                    "error": f"Veracode team(s) '{platform_teams}' not found{hint}",
                                }
                                with ctx.stats_lock:
                                    ctx.stats.sa_failed += 1
                                    ctx.stats.secrets_fail += 1
                                sa_ready = False
                            else:
                                sa_username = _render_sa_template(ctx.sa_username_template, org, teams_value)
                                sa_email = _render_sa_template(ctx.sa_email_template or "", org, teams_value)
                                sa_user_id, sa_action = ensure_veracode_service_account(
                                    sa_username,
                                    sa_email,
                                    sa_team_id,
                                    ctx.sa_roles,
                                    ctx.identity_api_id,
                                    ctx.identity_api_key,
                                    log=buf.add,
                                )
                                if not sa_user_id:
                                    entry["veracode_service_account"] = {
                                        "user_name": sa_username,
                                        "email": sa_email,
                                        "team_name": platform_teams,
                                        "team_id": sa_team_id,
                                        "action": "error",
                                    }
                                    entry["secrets"] = {
                                        "status": "error",
                                        "error": f"Failed to provision Veracode service account '{sa_username}'",
                                    }
                                    with ctx.stats_lock:
                                        ctx.stats.sa_failed += 1
                                        ctx.stats.secrets_fail += 1
                                    sa_ready = False
                    workspace_id: str | None = None
                    if sa_ready and not ctx.do_skip_agent_token:
                        workspace_id = create_veracode_workspace(
                            org, ctx.veracode_api_id, ctx.veracode_api_key, log=buf.add,
                        )
                        captured_workspace_id = workspace_id
                        if not workspace_id:
                            entry["secrets"] = {
                                "status": "error",
                                "error": "Failed to create or find Veracode workspace",
                            }
                            with ctx.stats_lock:
                                ctx.stats.secrets_fail += 1
                            sa_ready = False

                    should_rotate_sa = True
                    sa_expiry_info: dict[str, Any] | None = None
                    if sa_ready and ctx.do_provision_sa and ctx.rotate_expiring_days is not None and sa_action != "created":
                        sa_expiry_info = get_veracode_user_credential_expiry(
                            sa_user_id, ctx.identity_api_id, ctx.identity_api_key, log=buf.add,
                        )
                        days_rem = sa_expiry_info.get("days_remaining")
                        if (
                            sa_expiry_info.get("status") == "active"
                            and days_rem is not None
                            and days_rem > ctx.rotate_expiring_days
                        ):
                            # The key can't be read back: only skip if the org already holds it.
                            have = check_veracode_secrets_status(ctx.api_base, org, ctx.token_for(org))
                            if all(have.get(n) == "exists" for n in ("VERACODE_API_ID", "VERACODE_API_KEY")):
                                should_rotate_sa = False
                            else:
                                buf.add(f"  Service account '{sa_username}' has valid credentials but the org "
                                        f"secrets are missing - generating new credentials")

                    if sa_ready and ctx.do_provision_sa and not should_rotate_sa:
                        entry["veracode_service_account"] = {
                            "user_name": sa_username,
                            "email": sa_email,
                            "user_id": sa_user_id,
                            "team_name": platform_teams,
                            "team_id": sa_team_id,
                            "roles": list(ctx.sa_roles),
                            "action": sa_action,
                            "credentials_generated": False,
                            "credentials_action": "fresh_skipped",
                            "expiration_ts": (sa_expiry_info or {}).get("expiration_ts"),
                            "days_remaining": (sa_expiry_info or {}).get("days_remaining"),
                        }
                        with ctx.stats_lock:
                            ctx.stats.sa_fresh_skipped += 1
                            if sa_action == "updated":
                                ctx.stats.sa_updated += 1
                            else:
                                ctx.stats.sa_already_current += 1
                        sa_api_id = None
                        sa_api_key = None
                    elif sa_ready and ctx.do_provision_sa:
                        generated = generate_veracode_user_credentials(
                            sa_user_id, ctx.identity_api_id, ctx.identity_api_key, log=buf.add,
                        )
                        if not generated:
                            entry["veracode_service_account"] = {
                                "user_name": sa_username,
                                "email": sa_email,
                                "user_id": sa_user_id,
                                "team_name": platform_teams,
                                "team_id": sa_team_id,
                                "roles": list(ctx.sa_roles),
                                "action": sa_action,
                                "credentials_generated": False,
                                "error": "Failed to generate API credentials",
                            }
                            entry["secrets"] = {
                                "status": "error",
                                "error": f"Failed to generate API credentials for '{sa_username}'",
                            }
                            with ctx.stats_lock:
                                ctx.stats.sa_failed += 1
                                ctx.stats.secrets_fail += 1
                            sa_ready = False
                        elif not verify_veracode_credentials(generated[0], generated[1], log=buf.add):
                            entry["veracode_service_account"] = {
                                "user_name": sa_username,
                                "email": sa_email,
                                "user_id": sa_user_id,
                                "team_name": platform_teams,
                                "team_id": sa_team_id,
                                "roles": list(ctx.sa_roles),
                                "action": sa_action,
                                "credentials_generated": True,
                                "credentials_verified": False,
                                "error": "Generated credentials failed smoke test (GET /api/authn/v2/users/self)",
                            }
                            entry["secrets"] = {
                                "status": "error",
                                "error": f"Generated credentials for '{sa_username}' failed verification - GitHub secrets not overwritten",
                            }
                            with ctx.stats_lock:
                                ctx.stats.sa_failed += 1
                                ctx.stats.secrets_fail += 1
                            sa_ready = False
                        else:
                            sa_api_id, sa_api_key = generated
                            entry["veracode_service_account"] = {
                                "user_name": sa_username,
                                "email": sa_email,
                                "user_id": sa_user_id,
                                "team_name": platform_teams,
                                "team_id": sa_team_id,
                                "roles": list(ctx.sa_roles),
                                "action": sa_action,
                                "credentials_generated": True,
                                "credentials_verified": True,
                            }
                            with ctx.stats_lock:
                                ctx.stats.sa_rotated += 1
                                if sa_action == "created":
                                    ctx.stats.sa_created += 1
                                elif sa_action == "updated":
                                    ctx.stats.sa_updated += 1
                                else:
                                    ctx.stats.sa_already_current += 1

                    if sa_ready:
                        agent_token: str | None = None
                        agent_ok = True
                        need_agent_token = not ctx.do_skip_agent_token and workspace_id is not None
                        if need_agent_token and ctx.do_provision_sa and not should_rotate_sa:
                            existing_sec = check_veracode_secrets_status(ctx.api_base, org, ctx.token_for(org))
                            if existing_sec.get("VERACODE_AGENT_TOKEN") == "exists":
                                need_agent_token = False
                        if need_agent_token and workspace_id:
                            agent_token = create_veracode_agent_token(
                                workspace_id, org, ctx.veracode_api_id, ctx.veracode_api_key, log=buf.add,
                            )
                            if not agent_token:
                                entry["secrets"] = {
                                    "status": "error",
                                    "error": "Failed to generate agent token",
                                }
                                with ctx.stats_lock:
                                    ctx.stats.secrets_fail += 1
                                agent_ok = False
                        if agent_ok:
                            if sa_api_id is None and agent_token is None:
                                entry["secrets"] = {"status": "skipped_fresh"}
                            else:
                                ok, set_results = set_veracode_secrets(
                                    ctx.api_base,
                                    org,
                                    ctx.token_for(org),
                                    sa_api_id,
                                    sa_api_key,
                                    agent_token,
                                    log=buf.add,
                                    key_info=key_info,
                                    visibility=ctx.secret_visibility,
                                )
                                entry["secrets"] = {"status": "set" if ok else "partial", "results": set_results}
                                with ctx.stats_lock:
                                    if ok:
                                        ctx.stats.secrets_success += 1
                                    else:
                                        ctx.stats.secrets_fail += 1
        except Exception as exc:
            entry["secrets"] = {"status": "error", "error": str(exc)}
            with ctx.stats_lock:
                ctx.stats.secrets_fail += 1
                if ctx.dry_run:
                    ctx.stats.secrets_checked += 1
            buf.add(f"  Secrets error: {str(exc)[:80]}")

    # --- Link team to SCA workspace (independent, idempotent) -----------------
    if ctx.do_link_teams and teams_value and ctx.veracode_api_id and ctx.veracode_api_key:
        try:
            _link_ok, link_action = ensure_team_linked_to_workspace(
                org_name=org,
                team_name=teams_value,
                api_id=ctx.veracode_api_id,
                api_key=ctx.veracode_api_key,
                workspace_id=captured_workspace_id,
                # captured_team_id is an Identity API id; the SCA API needs its own,
                # resolved by name. Wait for it when the team was handled this run.
                log=buf.add,
                wait_for_team=captured_team_id is not None,
            )
            entry["veracode_team_workspace_link"] = {
                "workspace": org,
                "team_name": teams_value,
                "action": link_action,
            }
            with ctx.stats_lock:
                if link_action == "linked":
                    ctx.stats.teams_linked_to_workspace += 1
                elif link_action == "already_linked":
                    ctx.stats.teams_link_already += 1
                else:
                    ctx.stats.teams_link_failed += 1
        except Exception as exc:
            entry["veracode_team_workspace_link"] = {
                "workspace": org,
                "team_name": teams_value,
                "action": f"error:{exc}",
            }
            with ctx.stats_lock:
                ctx.stats.teams_link_failed += 1
            buf.add(f"  Team->workspace link error: {str(exc)[:80]}")

    # --- Write report + checkpoint --------------------------------------------
    with ctx.report_lock:
        append_report_entry(ctx.report_path, entry)

    with ctx.stats_lock:
        ctx.stats.processed += 1

    org_failed = entry_failed(entry)
    if org_failed:
        with ctx.stats_lock:
            ctx.stats.orgs_failed += 1
    record_org_result(ctx, org, org_failed, log=buf.add)

    # --- Console summary line -------------------------------------------------
    if ctx.do_fix_repos:
        fix_info = entry.get("fix_repos", {})
        db_action = fix_info.get("default_branch_action", "?")
        yml_action = fix_info.get("veracode_yml_action", "?")
        teams_action = fix_info.get("teams_action", "?")
        reimport_action = fix_info.get("reimport_action", "not_needed")
        app_status = "[OK]" if entry.get("workflow_app", {}).get("installed") else "[FAIL]"
        reimport_detail = f"  Reimport: [{reimport_action}]" if reimport_action != "not_needed" else ""
        buf.add(
            f"  DefaultBranch: [{db_action}]{reimport_detail}  YML: [{yml_action}]  "
            f"Teams: [{teams_action}]  App: {app_status}"
        )
        return

    wf_info = entry.get("workflow_app", {})
    if wf_info.get("installed"):
        app_status = "[OK] (installed)" if wf_info.get("status") == "installed" else "[OK]"
    else:
        app_status = "[FAIL]"
    repo_part = ""
    if "veracode_repo" in entry:
        repo_status = "[OK]" if entry.get("veracode_repo", {}).get("present") else "[FAIL]"
        repo_part = f"Repo: {repo_status}"

    teams_detail = ""
    if ctx.do_set_teams:
        teams_info = entry.get("teams_injection", {})
        if teams_info:
            action = teams_info.get("action", "")
            if teams_info.get("success"):
                teams_detail = f" Teams: [OK] ({action})"
            else:
                teams_detail = f" Teams: [FAIL] ({action})"
        elif not teams_value:
            teams_detail = " Teams: (no teams configured)"

    platform_team_detail = ""
    if ctx.do_create_teams:
        pt_info = entry.get("veracode_team_platform", {})
        if pt_info:
            pt_action = pt_info.get("action", "")
            platform_team_detail = f" PlatformTeam: [{pt_action}]"

    link_detail = ""
    if ctx.do_link_teams:
        lk = entry.get("veracode_team_workspace_link", {})
        if lk:
            link_detail = f" Link: [{lk.get('action', '')}]"

    yml_status = ""
    if ctx.do_update_yml:
        yml_info = entry.get("veracode_yml_update", {})
        yml_status = f"  YML: {'[OK]' if yml_info.get('success') else '[FAIL]'} ({yml_info.get('action', 'error')})"

    secrets_status = ""
    if "secrets" in entry:
        s = entry["secrets"]
        sec_status = s.get("status", "")
        if sec_status == "no_permission":
            secrets_status = "  Secrets: [WARN] (no_permission - needs admin:org scope, or the App's Secrets org permission)"
        elif sec_status == "all_exist":
            secrets_status = "  Secrets: [OK] (all exist)"
        elif sec_status == "all_missing":
            secrets_status = "  Secrets: [FAIL] (all missing)"
        elif sec_status == "partial":
            r_map = s.get("results", {})
            if any(v in ("set", "failed") for v in r_map.values()):
                sc = sum(1 for v in r_map.values() if v == "set")
                fc = sum(1 for v in r_map.values() if v == "failed")
                secrets_status = f"  Secrets: [FAIL] ({sc} set, {fc} failed)"
            else:
                ec = sum(1 for v in r_map.values() if v == "exists")
                mc = sum(1 for v in r_map.values() if v == "missing")
                secrets_status = f"  Secrets: [WARN] ({ec} exist, {mc} missing)"
        elif sec_status == "set":
            secrets_status = "  Secrets: [OK]"
        elif sec_status == "skipped_fresh":
            secrets_status = "  Secrets: [OK] (fresh, rotation skipped)"
        elif sec_status == "skipped":
            secrets_status = "  Secrets: [SKIP] (no team)"
        elif sec_status == "error":
            secrets_status = "  Secrets: [FAIL] (error)"
        else:
            secrets_status = "  Secrets: [FAIL]"

    sa_detail = ""
    if (ctx.do_provision_sa or ctx.do_audit_sa) and "veracode_service_account" in entry:
        sa_info = entry["veracode_service_account"]
        sa_tag = sa_info.get("credentials_action") or sa_info.get("action") or sa_info.get("status") or "error"
        sa_detail = f"  SA: [{sa_tag}]"

    prefix_part = f"  {repo_part}{teams_detail}{platform_team_detail}{link_detail}  " if repo_part else f"  {teams_detail.lstrip()}{platform_team_detail}{link_detail}"
    if prefix_part.strip():
        buf.add(f"{prefix_part.rstrip()}  App: {app_status}{yml_status}{sa_detail}{secrets_status}")
    else:
        buf.add(f"  App: {app_status}{yml_status}{sa_detail}{secrets_status}")


# ---------------------------------------------------------------------------
# main()
# ---------------------------------------------------------------------------

def main() -> None:
    ap = argparse.ArgumentParser(description="Veracode GitHub Workflow Integration rollout helper")
    mode = ap.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", help="Report status only, no changes (default).")
    mode.add_argument("--apply", action="store_true", help="Apply changes (requires action flags below).")

    ap.add_argument("--import-repo", action="store_true",
                    help="[apply] Create and import the 'veracode' repo if missing.")
    ap.add_argument("--install-app", action="store_true",
                    help=f"[apply] Install {APP_SLUG} on each org missing it via the GitHub Enterprise "
                         "Apps API. Requires GitHub App auth (GITHUB_APP_ID / GITHUB_APP_PRIVATE_KEY) "
                         "installed on the enterprise with 'Enterprise organization installations: write'.")
    ap.add_argument("--install-self", action="store_true",
                    help="[apply] Install this rollout GitHub App itself onto any target org where it is "
                         "not installed yet via the Enterprise Apps API (repository_selection: all). "
                         "Requires GitHub App auth installed on the enterprise with "
                         "'Enterprise organization installations: write'.")
    ap.add_argument("--app-client-id", default=None, metavar="CLIENT_ID",
                    help=f"Override the GitHub App client_id for --install-app "
                         f"(default: resolved from GET /apps/{APP_SLUG}).")
    ap.add_argument("--fix-actions-allowlist", action="store_true",
                    help="[apply] Auto-fix org Actions policies blocking Veracode: merges missing required "
                         "patterns into 'selected' allowlists and enables the 'veracode' repo when Actions "
                         "is restricted to selected repos. Never weakens 'local_only' or 'actions_disabled'.")

    teams_group = ap.add_mutually_exclusive_group()
    teams_group.add_argument("--set-teams-auto", action="store_true",
                             help="[apply] Inject teams parameter using the org name.")
    teams_group.add_argument("--set-teams-file", metavar="FILE",
                             help="[apply] CSV file (org,teams) for per-org team injection.")
    teams_group.add_argument("--set-teams-hybrid", metavar="FILE",
                             help="[apply] CSV file (org,teams); orgs with blank teams fall back to org name.")

    ap.add_argument("--team-prefix", default="", metavar="PREFIX",
                    help="[apply] Prepend PREFIX to every injected teams value.")

    ap.add_argument("--create-teams", action="store_true",
                    help="[apply] Create teams on the Veracode platform (Identity API) if they "
                         "do not already exist. Requires VERACODE_API_ID and VERACODE_API_KEY.")

    ap.add_argument("--overwrite-teams", action="store_true",
                    help="[apply] Replace teams already set in the scan workflows with the resolved "
                         "value. By default a non-empty teams value is kept, and a newly converted "
                         "IaC step takes the teams already in the policy (else sandbox) scan workflow.")

    ap.add_argument("--skip-iac-rbac", action="store_true",
                    help="[apply] Do not touch the IaC/Secrets workflow. By default, --set-teams-* "
                         "(and --fix-repos with a teams mode) replace the "
                         "veracode/container_iac_secrets_scanning step with a Veracode CLI step "
                         "(CLI 2.55.0+) that links results to the application profile with "
                         "--app-name, --create-app and --teams, and keep its teams in sync.")

    ap.add_argument("--link-teams-to-workspaces", action="store_true",
                    help="[apply] Associate each org's team with its SCA workspace so the team "
                         "can see scan results. Resolves workspace by org name and team by teams "
                         "value; creates neither. Requires VERACODE_API_ID and VERACODE_API_KEY "
                         "and an active teams mode (--set-teams-*). Composes with --create-teams "
                         "and --set-secrets.")

    ap.add_argument("--set-secrets", action="store_true",
                    help="[apply] Set VERACODE_API_ID, VERACODE_API_KEY, VERACODE_AGENT_TOKEN. "
                         "Always overwrites - safe to re-run for credential rotation.")
    ap.add_argument("--provision-service-accounts", action="store_true",
                    help="[apply] With --set-secrets and a teams mode (--set-teams-*), create or update "
                         "a per-org Veracode API service account assigned to the org's team, generate "
                         "fresh HMAC credentials via the Identity API, and store them as VERACODE_API_ID "
                         "and VERACODE_API_KEY (replaces VERACODE_SA_API_ID/KEY). Safe to re-run to rotate.")
    ap.add_argument("--sa-email-template", default=env("VERACODE_SA_EMAIL_TEMPLATE"), metavar="TEMPLATE",
                    help="Email for --provision-service-accounts: one address for every account, or a "
                         "template with {org}/{team} (e.g. 'appsec+veracode-{org}@company.com'). "
                         "Also reads VERACODE_SA_EMAIL_TEMPLATE.")
    ap.add_argument("--sa-username-template", default=_DEFAULT_SA_USERNAME_TEMPLATE, metavar="TEMPLATE",
                    help=f"Username template for --provision-service-accounts "
                         f"(default: '{_DEFAULT_SA_USERNAME_TEMPLATE}'; supports {{org}} and {{team}}).")
    ap.add_argument("--sa-roles", default=",".join(_DEFAULT_SA_ROLES), metavar="ROLES",
                    help=f"Comma-separated Veracode Identity API role_name values for provisioned "
                         f"service accounts (default: {','.join(_DEFAULT_SA_ROLES)}).")
    ap.add_argument("--skip-agent-token", action="store_true",
                    help="[apply] With --set-secrets, write only VERACODE_API_ID and VERACODE_API_KEY "
                         "and skip SCA workspace lookup and VERACODE_AGENT_TOKEN rotation.")
    ap.add_argument("--rotate-expiring-days", type=int, default=None, metavar="DAYS",
                    help="With --provision-service-accounts, only rotate credentials that are missing, "
                         "expired, or expiring within DAYS days (skips fresh accounts). In --dry-run, "
                         "audits service accounts and flags those expiring within DAYS in "
                         "expiring_service_accounts.csv.")
    ap.add_argument("--secret-visibility", choices=SECRET_VISIBILITIES, default="selected",
                    help="Which repos can read the org secrets set by --set-secrets "
                         "(default: selected = only the org's 'veracode' repo; falls back to "
                         "private if that repo is missing).")

    ap.add_argument(
        "--update-veracode-yml", metavar="FILE", nargs="?", const="",
        help=(
            "[apply] Push a veracode.yml to the 'veracode' repo in every org, overwriting the "
            "current file. Omit FILE to fetch from upstream; pass a local FILE path for custom. "
            "The current file is backed up as default-veracode.yml before overwriting."
        ),
    )
    ap.add_argument(
        "--upstream-ref", metavar="REF", default=None,
        help=(
            "Upstream branch or tag used when --update-veracode-yml has no FILE. Default: the latest "
            "release tag of veracode/github-actions-integration ('latest'); 'main' is allowed. "
            "--import-repo still mirrors the whole upstream repo."
        ),
    )

    ap.add_argument(
        "--fix-repos", action="store_true",
        help=(
            "[apply|dry-run] Compensatory pass for already-imported repos. For each org, checks "
            "that the 'veracode' repo: (1) has 'main' as its default branch and fixes it if not, "
            "(2) has veracode.yml present and adds/updates it if missing (uses --update-veracode-yml "
            "FILE if supplied, otherwise falls back to the local veracode.yml next to this script), "
            "(3) has teams injected into workflow files if a teams mode is active. "
            "Skips orgs where the repo does not exist or is empty. "
            "Compatible with --dry-run to audit without making changes. "
            "Mutually exclusive with --import-repo during a single run."
        ),
    )

    ap.add_argument("--enterprise", help="GitHub Enterprise slug.")
    ap.add_argument("--orgs-file", help="Path to a file with one org login per line.")
    ap.add_argument("--out", default="out", help="Output directory (default: ./out).")
    ap.add_argument("--api-base", default=env("GITHUB_API_BASE", "https://api.github.com"),
                    help="GitHub API base URL.")
    ap.add_argument("--web-base", default=env("GITHUB_WEB_BASE", "https://github.com"),
                    help="GitHub web base URL (used for manual install links).")
    ap.add_argument("--token-env", default="GITHUB_TOKEN",
                    help="Environment variable holding a GitHub PAT, used only when GITHUB_APP_ID and "
                         "GITHUB_APP_PRIVATE_KEY are not set (default: GITHUB_TOKEN).")
    ap.add_argument("--skip-to", help="Skip all orgs before this one and start from here.")
    ap.add_argument("--continue", dest="resume", action="store_true",
                    help="Resume from checkpoint.json: skip orgs that completed and retry orgs that failed. "
                         "Only a checkpoint written by a run with the same mode (--apply/--dry-run) and "
                         "action flags is used; otherwise the run starts from the beginning.")
    ap.add_argument("--yes", action="store_true",
                    help="[apply] Do not ask for confirmation. Without it, --apply asks unless "
                         "--continue resumes from a matching checkpoint.")
    ap.add_argument("--workers", type=int, default=1, metavar="N",
                    help="Number of parallel worker threads (default: 1). Recommended: 3-5.")
    args = ap.parse_args()

    if args.workers < 1:
        print("ERROR: --workers must be at least 1.", file=sys.stderr)
        sys.exit(1)
    if args.workers > 10:
        print(f"[WARNING] --workers {args.workers} is high. The global rate limiter will pace "
              "writes to stay within content-creation limits (~60 writes/min, ~400 writes/hour), "
              "so extra workers above ~5 give diminishing returns and may stall waiting on the "
              "shared budget. Consider 3-5 workers.")

    if not args.dry_run and not args.apply:
        args.dry_run = True

    if args.fix_repos and args.import_repo:
        print("ERROR: --fix-repos and --import-repo are mutually exclusive in a single run.", file=sys.stderr)
        sys.exit(1)

    if args.apply and args.set_secrets:
        try:
            import nacl  # noqa: F401
        except ImportError:
            print("ERROR: --set-secrets requires pynacl.  Install with: pip install pynacl", file=sys.stderr)
            sys.exit(1)

    api_base = args.api_base.rstrip("/")
    web_base = args.web_base.rstrip("/")

    try:
        app = GitHubAppAuth.from_env(api_base, "veracode-workflow-rollout-helper")
    except AppAuthError as exc:
        print(f"ERROR: GitHub App auth: {exc}", file=sys.stderr)
        sys.exit(1)
    token = "" if app is not None else (env(args.token_env) or "")
    if app is None and not token:
        print(f"ERROR: Set GITHUB_APP_ID and GITHUB_APP_PRIVATE_KEY, or {args.token_env}.", file=sys.stderr)
        sys.exit(1)
    do_apply_repo = bool(args.apply and args.import_repo)
    do_install_app = bool(args.apply and args.install_app)
    do_install_self = bool(args.apply and args.install_self)
    do_fix_actions_allowlist = bool(args.apply and args.fix_actions_allowlist)
    do_set_secrets = bool(args.apply and args.set_secrets)
    do_provision_sa = bool(args.apply and args.provision_service_accounts)
    do_skip_agent_token = bool(args.apply and args.skip_agent_token)
    rotate_expiring_days: int | None = args.rotate_expiring_days
    do_audit_sa = bool(args.dry_run and (args.provision_service_accounts or rotate_expiring_days is not None))
    do_set_teams = bool(args.apply and (args.set_teams_auto or args.set_teams_file or args.set_teams_hybrid))
    do_update_yml = bool(args.apply and args.update_veracode_yml is not None)
    do_create_teams = bool(args.apply and args.create_teams and (args.set_teams_auto or args.set_teams_file or args.set_teams_hybrid))
    do_link_teams = bool(args.apply and args.link_teams_to_workspaces and (args.set_teams_auto or args.set_teams_file or args.set_teams_hybrid))
    do_fix_repos = bool(args.fix_repos)

    if rotate_expiring_days is not None and rotate_expiring_days < 0:
        print("ERROR: --rotate-expiring-days must be >= 0.", file=sys.stderr)
        sys.exit(1)
    if args.apply and rotate_expiring_days is not None and not do_provision_sa:
        print("ERROR: --rotate-expiring-days in --apply mode requires --provision-service-accounts.", file=sys.stderr)
        sys.exit(1)

    if (do_install_app or do_install_self) and app is None:
        flag_name = "--install-self" if do_install_self and not do_install_app else "--install-app"
        print(
            f"ERROR: {flag_name} requires GitHub App auth (GITHUB_APP_ID and GITHUB_APP_PRIVATE_KEY) "
            "installed on the enterprise with 'Enterprise organization installations: write' permission. "
            "PATs cannot install GitHub Apps.",
            file=sys.stderr,
        )
        sys.exit(1)

    enterprise: str | None = (args.enterprise or "").strip() or None

    if args.set_teams_auto:
        teams_mode = "auto"
    elif args.set_teams_hybrid:
        teams_mode = "hybrid"
    elif args.set_teams_file:
        teams_mode = "file"
    else:
        teams_mode = "none"

    onboarding_yml_content: str | None = None
    onboarding_yml_path: Path | None = None
    if do_apply_repo or do_fix_repos:
        onboarding_yml_path = Path(__file__).parent / "veracode.yml"
        if onboarding_yml_path.exists():
            onboarding_yml_content = onboarding_yml_path.read_text(encoding="utf-8")
            print(f"[import-repo] Onboarding veracode.yml: {onboarding_yml_path.resolve()}")
        else:
            if do_apply_repo:
                print("[WARNING] veracode.yml not found next to script - repo will be imported but yml injection will be skipped.")
                print(f"          Expected: {onboarding_yml_path.resolve()}", file=sys.stderr)
            onboarding_yml_path = None

    yml_content: str | None = None
    yml_source_label: str | None = None
    if do_update_yml or do_fix_repos:
        raw_path = getattr(args, "update_veracode_yml", None)
        if raw_path:
            local_path = Path(raw_path)
            if not local_path.exists():
                print(f"ERROR: --update-veracode-yml file not found: {local_path}", file=sys.stderr)
                sys.exit(1)
            yml_content = local_path.read_text(encoding="utf-8")
            yml_source_label = str(local_path.resolve())
        elif do_update_yml:
            upstream_ref = resolve_upstream_ref(args.upstream_ref)
            if not upstream_ref:
                sys.exit(1)
            print(f"[update-veracode-yml] Fetching veracode.yml from upstream integration repo @ {upstream_ref}...")
            yml_content = fetch_upstream_veracode_yml(upstream_ref)
            if not yml_content:
                print("ERROR: Could not fetch veracode.yml from upstream repo. "
                      "Pass a local file with --update-veracode-yml FILE.", file=sys.stderr)
                sys.exit(1)
            yml_source_label = f"{INTEGRATION_SOURCE_URL} @ {upstream_ref}"
        if yml_source_label:
            print(f"[update-veracode-yml] Source: {yml_source_label}")

    sa_roles = tuple(r.strip() for r in (args.sa_roles or "").split(",") if r.strip())
    sa_email_template = (args.sa_email_template or "").strip() or None
    sa_username_template = (args.sa_username_template or "").strip() or _DEFAULT_SA_USERNAME_TEMPLATE

    if do_provision_sa:
        if not do_set_secrets:
            print("ERROR: --provision-service-accounts requires --set-secrets.", file=sys.stderr)
            sys.exit(1)
        if teams_mode == "none":
            print("ERROR: --provision-service-accounts requires a teams mode (--set-teams-auto/-file/-hybrid).",
                  file=sys.stderr)
            sys.exit(1)
        if not sa_email_template:
            print("ERROR: --provision-service-accounts requires --sa-email-template "
                  "(e.g. 'appsec+veracode-{org}@company.com') or VERACODE_SA_EMAIL_TEMPLATE.", file=sys.stderr)
            sys.exit(1)
        email_err = _validate_sa_template(sa_email_template, "--sa-email-template", require_email=True)
        if email_err:
            print(f"ERROR: {email_err}", file=sys.stderr)
            sys.exit(1)
        user_err = _validate_sa_template(sa_username_template, "--sa-username-template")
        if user_err:
            print(f"ERROR: {user_err}", file=sys.stderr)
            sys.exit(1)
        if not sa_roles:
            print("ERROR: --sa-roles must contain at least one role name.", file=sys.stderr)
            sys.exit(1)

    if do_audit_sa:
        if teams_mode == "none":
            print("ERROR: Dry-run service account audit (--provision-service-accounts / --rotate-expiring-days) "
                  "requires a teams mode (--set-teams-auto/-file/-hybrid).", file=sys.stderr)
            sys.exit(1)
        user_err = _validate_sa_template(sa_username_template, "--sa-username-template")
        if user_err:
            print(f"ERROR: {user_err}", file=sys.stderr)
            sys.exit(1)
        if not sa_roles:
            print("ERROR: --sa-roles must contain at least one role name.", file=sys.stderr)
            sys.exit(1)

    need_veracode_identity = do_create_teams or do_provision_sa or do_audit_sa
    need_veracode_sca = (do_set_secrets and not do_skip_agent_token) or do_link_teams
    # Optional Admin API (or Administrator) pair for the Identity API only.
    admin_api_id = env("VERACODE_ADMIN_API_ID") if need_veracode_identity else None
    admin_api_key = env("VERACODE_ADMIN_API_KEY") if need_veracode_identity else None
    if bool(admin_api_id) != bool(admin_api_key):
        print("ERROR: set both VERACODE_ADMIN_API_ID and VERACODE_ADMIN_API_KEY, or neither.", file=sys.stderr)
        sys.exit(1)
    need_veracode_admin = need_veracode_sca or (need_veracode_identity and not admin_api_id)
    need_veracode_sa_env = do_set_secrets and not do_provision_sa
    veracode_api_id = env("VERACODE_API_ID") if need_veracode_admin else None
    veracode_api_key = env("VERACODE_API_KEY") if need_veracode_admin else None
    veracode_sa_api_id = env("VERACODE_SA_API_ID") if need_veracode_sa_env else None
    veracode_sa_api_key = env("VERACODE_SA_API_KEY") if need_veracode_sa_env else None

    if need_veracode_admin and (not veracode_api_id or not veracode_api_key):
        print("ERROR: Veracode API operations require VERACODE_API_ID and VERACODE_API_KEY env vars.", file=sys.stderr)
        sys.exit(1)
    if need_veracode_sa_env and (not veracode_sa_api_id or not veracode_sa_api_key):
        print("ERROR: --set-secrets requires VERACODE_SA_API_ID and VERACODE_SA_API_KEY env vars "
              "(or pass --provision-service-accounts to generate per-org accounts).", file=sys.stderr)
        sys.exit(1)
    if args.apply and args.link_teams_to_workspaces and teams_mode == "none":
        print("ERROR: --link-teams-to-workspaces requires a teams mode "
              "(--set-teams-auto/-file/-hybrid).", file=sys.stderr)
        sys.exit(1)

    if admin_api_id:
        print("[veracode] Identity API (users, teams, API keys): VERACODE_ADMIN_API_ID"
              + ("; SCA (workspaces, agent tokens): VERACODE_API_ID" if need_veracode_sca else ""))
    if need_veracode_admin or admin_api_id or need_veracode_sa_env:
        try:
            import veracode_api_signing  # noqa: F401
        except ImportError:
            print("ERROR: Veracode API flags require veracode-api-signing.  "
                  "Install with: pip install veracode-api-signing", file=sys.stderr)
            sys.exit(1)

    teams_map: dict[str, str] = {}
    teams_file = args.set_teams_file or args.set_teams_hybrid
    if teams_file:
        try:
            teams_map = load_teams_map(teams_file)
        except Exception as exc:
            print(f"[ERROR] Failed to load teams file '{teams_file}': {exc}", file=sys.stderr)
            sys.exit(1)

    print(f"\n{'=' * 60}")
    print(f"MODE: {'APPLY' if args.apply else 'DRY-RUN'}")
    print(f"{'=' * 60}")
    if args.apply:
        if do_fix_repos:
            print("  Fix existing repos    : YES")
            print("    - Check/fix default branch to 'main'")
            print("    - Add/update veracode.yml if missing")
            if teams_mode != "none":
                print("    - " + ("Set teams in workflow files, replacing existing ones (--overwrite-teams)" if args.overwrite_teams else "Add teams to workflow files that have none (existing teams kept)"))
                if not args.skip_iac_rbac:
                    print("    - Convert IaC/Secrets workflow to Veracode CLI with RBAC")
        else:
            print(f"  Import missing repos  : {'YES' if do_apply_repo else 'NO (--import-repo)'}")
            if do_apply_repo:
                yml_note = str(onboarding_yml_path.resolve()) if onboarding_yml_path else "NOT FOUND - import only, yml injection skipped"
                print(f"    Onboarding YML      : {yml_note}")
        if do_set_teams:
            if args.set_teams_auto:
                print("  Set teams in workflows: YES (auto - org name)")
            elif args.set_teams_hybrid:
                print(f"  Set teams in workflows: YES (hybrid - from {args.set_teams_hybrid}, org name fallback)")
            else:
                print(f"  Set teams in workflows: YES (from {args.set_teams_file})")
            if args.team_prefix:
                print(f"    Team prefix         : '{args.team_prefix}'")
            print(f"    IaC/Secrets RBAC    : {'NO (--skip-iac-rbac)' if args.skip_iac_rbac else 'YES (Veracode CLI --app-name --create-app --teams)'}")
            print(f"    Existing teams      : {'REPLACED (--overwrite-teams)' if args.overwrite_teams else 'kept'}")
        if do_create_teams:
            print("  Create platform teams : YES (via Veracode Identity API)")
        if do_link_teams:
            print("  Link teams->workspaces: YES (via Veracode SCA API)")
        if do_update_yml:
            print(f"  Update veracode.yml   : YES (source: {yml_source_label})")
        if do_install_self:
            ent_label = enterprise or "auto-detect from Enterprise App installation"
            print(f"  Self-install App      : YES (via Enterprise Apps API, enterprise: {ent_label})")
        if do_install_app:
            ent_label = enterprise or "auto-detect from Enterprise App installation"
            print(f"  Install workflow app  : YES ({APP_SLUG} via Enterprise Apps API, enterprise: {ent_label})")
        else:
            print("  Install workflow app  : NO (--install-app)")
        if do_fix_actions_allowlist:
            print("  Fix Actions allowlist : YES (selected patterns + veracode repo enable)")
        print(f"  Set Veracode secrets  : {'YES' if do_set_secrets else 'NO (--set-secrets)'}")
        if do_provision_sa:
            print(f"    Service accounts    : YES (per-org via Identity API, username='{sa_username_template}', email='{sa_email_template}')")
            print(f"    Service acct roles  : {', '.join(sa_roles)}")
            if rotate_expiring_days is not None:
                print(f"    Rotate threshold    : <= {rotate_expiring_days} day(s) remaining (skip fresh)")
        if do_set_secrets and do_skip_agent_token:
            print("    SCA agent token     : SKIPPED (--skip-agent-token)")
    elif do_fix_repos:
        print("  Fix existing repos    : DRY-RUN (audit only, no changes)")
        print("    - Check default branch (report only)")
        print("    - Check veracode.yml presence (report only)")
        if teams_mode != "none":
            print("    - Check teams injection (report only)")
    else:
        print("  No changes will be made (use --apply to enable changes)")
        if do_audit_sa:
            warn_d = rotate_expiring_days if rotate_expiring_days is not None else _DEFAULT_SA_AUDIT_WARN_DAYS
            print(f"  Audit service accts   : YES (username='{sa_username_template}', warn <= {warn_d} day(s))")
    print(f"  Workers               : {args.workers}{' (parallel)' if args.workers > 1 else ' (sequential)'}")
    print(f"{'=' * 60}")

    print("\nPREREQUISITES (verify before relying on scan results):")
    print("  Auto-checked per org (warn-only): GitHub Actions allowlist permits the")
    print("    required Veracode actions. See actions_allowlist_issues.csv after the run.")
    print("  Manual - confirm yourself:")
    print("    - GitHub: you have organization owner or admin permissions to install")
    print("      third-party apps.")
    print("    - Veracode Platform: you have the Administrator or Security Lead role.")
    print("    - Veracode Platform: valid API credentials (static scans) and/or a valid")
    print("      SCA agent token (agent-based SCA scans).")
    print("    - The Veracode GitHub Workflow Integration is NOT supported in the United")
    print("      States Federal Region.")
    if "fed" in api_base.lower() or "fedramp" in web_base.lower():
        print("    [WARNING] api-base/web-base looks like a US Federal endpoint - this")
        print("              integration is not supported there.")
    print(f"{'=' * 60}\n")

    validation_ok, validation_errors = validate_credentials(
        api_base=api_base,
        token=token,
        veracode_api_id=veracode_api_id,
        veracode_api_key=veracode_api_key,
        check_veracode=need_veracode_sca,
        veracode_sa_api_id=veracode_sa_api_id if need_veracode_sa_env else None,
        veracode_sa_api_key=veracode_sa_api_key if need_veracode_sa_env else None,
        check_teams_api=do_create_teams or do_provision_sa,
        check_users_api=do_provision_sa or do_audit_sa,
        sa_roles=sa_roles if (do_provision_sa or do_audit_sa) else None,
        identity_api_id=admin_api_id,
        identity_api_key=admin_api_key,
        required_scopes=required_github_scopes(
            enterprise=bool(args.enterprise),
            writes_workflows=bool(args.apply and (do_apply_repo or do_set_teams or do_fix_repos)),
        ),
        app=app,
        required_app_permissions=required_app_permissions(
            writes_workflows=bool(args.apply and (do_apply_repo or do_set_teams or do_fix_repos)),
            sets_secrets=do_set_secrets,
            creates_repo=do_apply_repo,
            installs_app=do_install_app,
            installs_self=do_install_self,
            fixes_actions_allowlist=do_fix_actions_allowlist,
            enterprise_discovery=bool(args.enterprise),
        ),
    )
    if not validation_ok:
        print("\n[ERROR] Credential validation failed:", file=sys.stderr)
        for error in validation_errors:
            print(f"  - {error}", file=sys.stderr)
        print("\nPlease fix the credential issues and try again.", file=sys.stderr)
        sys.exit(1)

    app_client_id: str | None = (args.app_client_id or "").strip() or None
    self_client_id: str | None = None
    self_app_slug: str | None = None
    need_enterprise_install = do_install_app or do_install_self
    if app is not None and (need_enterprise_install or enterprise):
        if need_enterprise_install and not enterprise:
            try:
                detected_enterprises = app.installed_enterprises()
            except AppAuthError as exc:
                print(f"\n[ERROR] Could not detect enterprise installation for GitHub App: {exc}", file=sys.stderr)
                sys.exit(1)
            if not detected_enterprises:
                print(
                    "\n[ERROR] --install-app / --install-self requires the GitHub App to be installed on your enterprise account. "
                    "No active Enterprise installation was found (install it on the enterprise and pass --enterprise SLUG if needed).",
                    file=sys.stderr,
                )
                sys.exit(1)
            if len(detected_enterprises) > 1:
                print(
                    f"\n[ERROR] GitHub App is installed on multiple enterprises ({', '.join(detected_enterprises)}). "
                    "Pass --enterprise SLUG to choose one.",
                    file=sys.stderr,
                )
                sys.exit(1)
            enterprise = detected_enterprises[0]
            print(f"[enterprise-app] Detected enterprise from GitHub App installation: {enterprise}")

        assert enterprise is not None
        try:
            ent_token_str = app.enterprise_token(enterprise)
            ent_perms = app.enterprise_permissions(enterprise)
        except AppAuthError as exc:
            print(f"\n[ERROR] Enterprise GitHub App auth failed for '{enterprise}': {exc}", file=sys.stderr)
            sys.exit(1)
        print(f"  [OK] GitHub App enterprise installation valid (enterprise: {enterprise})")
        needed_ent_level = "write" if need_enterprise_install else "read"
        granted_ent_level = ent_perms.get("enterprise_organization_installations", "")
        if _PERMISSION_LEVEL.get(granted_ent_level, 0) < _PERMISSION_LEVEL[needed_ent_level]:
            print(
                f"  [WARN] Enterprise installation token lacks 'enterprise_organization_installations: {needed_ent_level}' "
                f"(granted: {granted_ent_level or 'none'}) - enterprise app calls will fail"
            )

        ent_tok = AppToken(ent_token_str, app, enterprise, enterprise=True)
        if do_install_self:
            app_info = app.app()
            self_app_slug = app_info.get("slug") or f"app:{app.app_id}"
            self_client_id = str(app_info.get("client_id") or "").strip() or None
            if not self_client_id and app_info.get("slug"):
                try:
                    self_client_id = get_app_client_id(api_base, str(app_info["slug"]), ent_tok)
                except RuntimeError as exc:
                    print(f"\n[ERROR] Could not resolve client_id for rollout app '{self_app_slug}': {exc}", file=sys.stderr)
                    sys.exit(1)
            if not self_client_id:
                print(f"\n[ERROR] GET /app did not return client_id for rollout app '{self_app_slug}'.", file=sys.stderr)
                sys.exit(1)
            print(f"[install-self] Rollout app: {self_app_slug} (client_id: {self_client_id}, enterprise: {enterprise})")

        if do_install_app:
            if not app_client_id:
                try:
                    app_client_id = get_app_client_id(api_base, APP_SLUG, ent_tok)
                except RuntimeError as exc:
                    print(
                        f"\n[ERROR] Could not resolve client_id for '{APP_SLUG}': {exc}\n"
                        "        Pass --app-client-id CLIENT_ID explicitly if needed.",
                        file=sys.stderr,
                    )
                    sys.exit(1)
            print(f"[install-app] Target app: {APP_SLUG} (client_id: {app_client_id}, enterprise: {enterprise})\n")

    outdir = Path(args.out)
    outdir.mkdir(parents=True, exist_ok=True)

    try:
        if app is not None:
            all_orgs = list_orgs_for_app(api_base, app, enterprise if args.enterprise else None, args.orgs_file)
        else:
            all_orgs = list_orgs(api_base, token, enterprise, args.orgs_file)
    except OrgDiscoveryError as exc:
        print(f"\n[ERROR] {exc}", file=sys.stderr)
        sys.exit(2)

    if args.orgs_file and args.enterprise:
        try:
            filter_orgs = set(_read_orgs_file(args.orgs_file))
            filtered = [o for o in all_orgs if o in filter_orgs]
            print(f"[OK] Filtered to {len(filtered)} orgs from {args.orgs_file}")
            orgs = filtered
        except Exception as exc:
            print(f"[ERROR] Could not apply orgs-file filter: {exc}", file=sys.stderr)
            sys.exit(1)
    else:
        orgs = all_orgs

    orgs_txt_path = outdir / "orgs.txt"
    teams_map_csv_path = outdir / "teams_map.csv"

    if args.dry_run or not orgs_txt_path.exists():
        write_orgs_txt(orgs_txt_path, orgs)
    if not teams_map_csv_path.exists():
        write_teams_map_csv(teams_map_csv_path, orgs)

    checkpoint_file = outdir / "checkpoint.json"
    start_index = 0
    run_actions = [name for name, on in (
        ("import-repo", do_apply_repo), ("install-self", do_install_self),
        ("install-app", do_install_app), ("fix-actions-allowlist", do_fix_actions_allowlist),
        ("set-secrets", do_set_secrets), ("provision-service-accounts", do_provision_sa),
        ("audit-service-accounts", do_audit_sa),
        ("skip-agent-token", do_set_secrets and do_skip_agent_token),
        ("rotate-expiring-days=" + str(rotate_expiring_days), rotate_expiring_days is not None),
        ("sa-username=" + sa_username_template, do_provision_sa or do_audit_sa),
        ("sa-email=" + (sa_email_template or ""), do_provision_sa),
        ("sa-roles=" + ",".join(sa_roles), do_provision_sa or do_audit_sa),
        (f"set-teams-{teams_mode}", teams_mode != "none" and (do_set_teams or do_fix_repos or do_audit_sa)),
        ("team-prefix=" + args.team_prefix, bool(args.team_prefix)),
        ("skip-iac-rbac", bool(args.skip_iac_rbac)), ("update-veracode-yml", do_update_yml),
        ("overwrite-teams", bool(args.overwrite_teams) and teams_mode != "none"),
        ("create-teams", do_create_teams), ("link-teams-to-workspaces", do_link_teams),
        ("fix-repos", do_fix_repos),
        ("secret-visibility=" + args.secret_visibility, do_set_secrets),
        ("upstream-ref=" + str(args.upstream_ref), do_update_yml or do_fix_repos),
    ) if on]
    checkpoint_meta = checkpoint_meta_for(bool(args.apply), run_actions)
    resumed: tuple[list[str], list[str]] | None = None

    if args.resume:
        resumed = load_checkpoint(checkpoint_file, checkpoint_meta)
        if resumed is not None:
            completed_set = set(resumed[0])
            retry = [o for o in orgs if o in set(resumed[1])]
            before = len(orgs)
            orgs = [o for o in orgs if o not in completed_set]
            print(f"[RESUME] Skipping {before - len(orgs)} already-completed orgs; "
                  f"retrying {len(retry)} that failed last time\n")

    if args.skip_to:
        if args.skip_to in orgs:
            start_index = orgs.index(args.skip_to)
            print(f"[SKIP] Starting from: {args.skip_to}  (skipping {start_index} orgs)\n")
        else:
            print(f"[WARNING] --skip-to org '{args.skip_to}' not found in org list")

    if start_index > 0:
        orgs = orgs[start_index:]
        print(f"Processing {len(orgs)} remaining organizations\n")

    total_orgs = len(orgs)

    if args.apply and resumed is None and not args.yes:
        print(f"\n{'=' * 60}")
        print("   CONFIRMATION REQUIRED")
        print(f"{'=' * 60}")
        print(f"About to modify {total_orgs} organizations in APPLY mode.")
        print("Actions enabled:")
        if do_fix_repos:
            print("  - Check and fix default branch to 'main' in veracode repos")
            print("  - Add/update veracode.yml where missing")
            if teams_mode != "none":
                print("  - " + ("Set teams in workflow files, replacing existing ones (--overwrite-teams)" if args.overwrite_teams else "Add teams to workflow files that have none (existing teams kept)"))
        if do_apply_repo:
            print("  - Create and import veracode repos")
        if do_create_teams:
            print("  - Create teams on Veracode platform via Identity API")
        if do_link_teams:
            print("  - Link teams to SCA workspaces on Veracode platform")
        if do_set_teams:
            print("  - " + ("Set teams in workflow files, replacing existing ones (--overwrite-teams)" if args.overwrite_teams else "Add teams to workflow files that have none (existing teams kept)"))
            if not args.skip_iac_rbac:
                print("  - Convert IaC/Secrets workflow to Veracode CLI with RBAC (--app-name --create-app --teams)")
        if do_update_yml:
            print(f"  - Push veracode.yml from {yml_source_label}")
        if do_install_self:
            print(f"  - Self-install rollout GitHub App ({self_app_slug}) on orgs missing it (enterprise: {enterprise})")
        if do_install_app:
            print(f"  - Install {APP_SLUG} on orgs missing it (enterprise: {enterprise})")
        if do_fix_actions_allowlist:
            print("  - Auto-fix selected Actions allowlists and enable 'veracode' repo for Actions")
        if do_set_secrets:
            if do_provision_sa:
                rot_note = (
                    f"rotating only keys expiring within {rotate_expiring_days} day(s)"
                    if rotate_expiring_days is not None
                    else "rotating credentials"
                )
                print(
                    f"  - Provision/update per-org Veracode API service accounts ({sa_username_template}, "
                    f"roles: {', '.join(sa_roles)}), {rot_note}"
                )
            if do_skip_agent_token:
                print("  - Set/overwrite VERACODE_API_ID and VERACODE_API_KEY org secrets (skipping VERACODE_AGENT_TOKEN)")
            else:
                print("  - Set/overwrite Veracode org secrets (VERACODE_API_ID, VERACODE_API_KEY, VERACODE_AGENT_TOKEN)")
        print("\nType 'yes' to continue (anything else will cancel): ", end="")
        if input().strip().lower() != "yes":
            print("\n[CANCELLED] Operation cancelled by user.")
            sys.exit(0)
        print(f"{'=' * 60}\n")

    run_timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    report_path = outdir / f"audit_report_{run_timestamp}.json"

    ctx = RunContext(
        api_base=api_base,
        web_base=web_base,
        token=token,
        do_apply_repo=do_apply_repo,
        do_set_secrets=do_set_secrets,
        do_set_teams=do_set_teams,
        do_update_yml=do_update_yml,
        do_create_teams=do_create_teams,
        do_fix_repos=do_fix_repos,
        do_link_teams=do_link_teams,
        dry_run=args.dry_run,
        teams_mode=teams_mode,
        yml_content=yml_content,
        onboarding_yml_content=onboarding_yml_content,
        teams_map=teams_map,
        team_prefix=args.team_prefix,
        veracode_api_id=veracode_api_id,
        veracode_api_key=veracode_api_key,
        veracode_sa_api_id=veracode_sa_api_id,
        veracode_sa_api_key=veracode_sa_api_key,
        identity_api_id=admin_api_id or veracode_api_id,
        identity_api_key=admin_api_key or veracode_api_key,
        total_orgs=total_orgs,
        report_path=report_path,
        checkpoint_file=checkpoint_file,
        do_iac_rbac=not args.skip_iac_rbac,
        overwrite_teams=bool(args.overwrite_teams),
        secret_visibility=args.secret_visibility,
        stats=RunStats(total_orgs=total_orgs),
        app=app,
        do_install_app=do_install_app,
        do_install_self=do_install_self,
        do_fix_actions_allowlist=do_fix_actions_allowlist,
        enterprise=enterprise,
        app_client_id=app_client_id,
        self_client_id=self_client_id,
        self_app_slug=self_app_slug,
        do_provision_sa=do_provision_sa,
        do_audit_sa=do_audit_sa,
        do_skip_agent_token=do_skip_agent_token,
        rotate_expiring_days=rotate_expiring_days,
        sa_email_template=sa_email_template,
        sa_username_template=sa_username_template,
        sa_roles=sa_roles,
    )
    # Seed from the checkpoint so a resumed run keeps the earlier runs' progress.
    ctx.checkpoint_meta = checkpoint_meta
    if resumed is not None:
        ctx.completed_orgs, ctx.failed_orgs = list(resumed[0]), list(resumed[1])

    workers = args.workers

    _cached_clone_dir: str | None = None
    if (do_apply_repo or (do_fix_repos and args.apply)) and check_git_available():
        label = "[PARALLEL]" if workers > 1 else ("[fix-repos]" if do_fix_repos else "[import-repo]")
        print(f"{label} Pre-cloning integration repo...")
        clone_ok, clone_msg, _cached_clone_dir = git_clone_bare(INTEGRATION_SOURCE_URL, shallow=not do_fix_repos)
        if clone_ok:
            print(f"{label} Pre-clone successful\n")
        else:
            print(f"[WARNING] Pre-clone failed ({clone_msg}) - will clone per org\n")
            _cached_clone_dir = None

    interrupted = False
    try:
        if workers > 1:
            print(f"[PARALLEL] Running with {workers} workers\n")
            progress = ProgressDisplay(workers)

            def _process_org_task(org: str, idx: int, org_buf: OrgBuffer) -> OrgBuffer:
                if ctx.stop_event.is_set():
                    return org_buf
                progress.start(org, idx, total_orgs)
                process_org(org, idx, ctx, _cached_clone_dir, org_buf)
                return org_buf

            executor = ThreadPoolExecutor(max_workers=workers)
            interrupted_in_pool = False
            try:
                all_futures: dict[Any, tuple[str, OrgBuffer]] = {}
                for idx, org in enumerate(orgs, 1):
                    org_buf = OrgBuffer(org, idx, total_orgs, flush_on_add=False)
                    f = executor.submit(_process_org_task, org, idx, org_buf)
                    all_futures[f] = (org, org_buf)

                for future in as_completed(all_futures):
                    org_name, org_buf = all_futures[future]
                    try:
                        future.result()
                    except Exception as exc:
                        tprint(f"[ERROR] Unhandled exception for org {org_name}: {exc}")
                        with ctx.stats_lock:
                            ctx.stats.orgs_raised += 1
                        record_org_result(ctx, org_name, failed=True)
                    org_buf.flush()
            except KeyboardInterrupt:
                interrupted_in_pool = True
                ctx.stop_event.set()
                executor.shutdown(wait=False, cancel_futures=True)
                raise
            finally:
                if not interrupted_in_pool:
                    executor.shutdown(wait=True)
                progress.stop()
        else:
            for idx, org in enumerate(orgs, 1):
                try:
                    process_org(org, idx, ctx, _cached_clone_dir)
                except Exception as exc:  # one broken org must not stop the run
                    tprint(f"[ERROR] Unhandled exception for org {org}: {exc}")
                    with ctx.stats_lock:
                        ctx.stats.orgs_raised += 1
                    record_org_result(ctx, org, failed=True)
    except KeyboardInterrupt:
        interrupted = True
        print("\n[INTERRUPTED] Stopping. Progress is saved in checkpoint.json; "
              "re-run with the same flags plus --continue to resume.", file=sys.stderr)
    finally:
        if _cached_clone_dir and os.path.exists(_cached_clone_dir):
            shutil.rmtree(_cached_clone_dir, ignore_errors=True)
        # Always turn the JSONL report into a JSON array, even on interrupt/crash.
        with ctx.report_lock:
            finalize_report(report_path)

    resumed_completed = set(resumed[0]) if resumed is not None else set()

    def _write_or_merge_csv(path: Path, header: list[str], rows: list[list[Any]]) -> None:
        if resumed_completed and path.exists():
            kept: list[list[Any]] = []
            try:
                with path.open("r", newline="", encoding="utf-8") as f:
                    reader = csv.reader(f)
                    next(reader, None)  # skip header
                    for prev_row in reader:
                        if prev_row and prev_row[0].lstrip("'") in resumed_completed:
                            kept.append(prev_row)
            except OSError:
                kept = []
            rows = kept + rows
        write_csv(path, header, rows)

    _write_or_merge_csv(outdir / "missing_veracode_repo.csv", ["organization", "repo_name", "note"], ctx.missing_repo_rows)
    _write_or_merge_csv(outdir / "missing_workflow_app.csv", ["organization", "app_slug", "note"], ctx.missing_app_rows)
    _write_or_merge_csv(outdir / "manual_install_links.csv", ["organization", "install_link", "reason"], ctx.manual_links_rows)
    if pr_fallback_rows:
        _write_or_merge_csv(outdir / "pr_fallbacks.csv", ["organization", "repo", "file", "pull_request"],
                            pr_fallback_rows)
    _write_or_merge_csv(outdir / "actions_allowlist_issues.csv", ["organization", "status", "missing_or_detail"], ctx.actions_allowlist_rows)
    if do_audit_sa or ctx.expiring_sa_rows:
        _write_or_merge_csv(
            outdir / "expiring_service_accounts.csv",
            ["organization", "user_name", "team_name", "status", "expiration_ts", "days_remaining"],
            ctx.expiring_sa_rows,
        )

    st = ctx.stats
    st.end_time = datetime.now()
    duration_str = str(st.end_time - st.start_time).split(".")[0]

    print(f"\n{'=' * 70}")
    print("EXECUTION SUMMARY")
    print(f"{'=' * 70}")
    print(f"Mode            : {'APPLY' if args.apply else 'DRY-RUN'}")
    if workers > 1:
        print(f"Workers         : {workers}")
    print(f"Start Time      : {st.start_time.strftime('%Y-%m-%d %H:%M:%S')}")
    print(f"End Time        : {st.end_time.strftime('%Y-%m-%d %H:%M:%S')}")
    print(f"Duration        : {duration_str}")
    print()
    print(f"Organizations   : {st.processed}/{st.total_orgs} processed")
    print()

    if do_fix_repos:
        fix_total = st.fix_repos_checked
        print(f"Fix-Repos       : {fix_total} checked, {st.fix_repos_remediated} remediated, {st.fix_repos_skipped} skipped (no repo)")
        db_total = st.default_branch_ok + st.default_branch_fixed + st.default_branch_failed
        if db_total > 0:
            print(f"Default Branch  : {st.default_branch_ok} already main, {st.default_branch_fixed} fixed, {st.default_branch_failed} failed (of {db_total})")
        if st.reimports_done > 0 or st.reimports_failed > 0:
            print(f"Re-imports      : {st.reimports_done} done, {st.reimports_failed} failed")
    else:
        repo_total = st.repo_success + st.repo_fail
        if repo_total > 0:
            repo_pct = (st.repo_success / repo_total) * 100
            print(f"Veracode Repos  : {st.repo_success} success, {st.repo_fail} failed ({repo_pct:.1f}% success)")

    if do_install_self and (st.self_app_installed or st.self_app_install_failed):
        print(f"Self App Install: {st.self_app_installed} installed, {st.self_app_install_failed} failed")

    app_total = st.app_installed + st.app_missing
    if app_total > 0:
        installed_detail = f" ({st.app_newly_installed} newly installed)" if st.app_newly_installed else ""
        failed_detail = f", {st.app_install_failed} install failed" if st.app_install_failed else ""
        missing_hint = " (see manual_install_links.csv)" if st.app_missing else ""
        print(
            f"Workflow App    : {st.app_installed} installed{installed_detail}, "
            f"{st.app_missing} missing{failed_detail}{missing_hint}"
        )

    actions_total = st.actions_allowed + st.actions_missing + st.actions_no_permission
    if actions_total > 0:
        fixed_suffix = f" ({st.actions_fixed} fixed)" if st.actions_fixed else ""
        fix_fail_suffix = f", {st.actions_fix_failed} fix failed" if st.actions_fix_failed else ""
        np_suffix = "" if st.actions_no_permission == 0 else f", {st.actions_no_permission} unverifiable (no admin:org)"
        print(f"Actions Allowlist: {st.actions_allowed} ok{fixed_suffix}, {st.actions_missing} incomplete{fix_fail_suffix}{np_suffix} "
              f"(see actions_allowlist_issues.csv)")

    if do_create_teams:
        pt_total = st.teams_created_on_platform + st.teams_already_exist_on_platform + st.teams_create_failed_on_platform
        print(f"Platform Teams  : {st.teams_created_on_platform} created, "
              f"{st.teams_already_exist_on_platform} already exist, "
              f"{st.teams_create_failed_on_platform} failed (of {pt_total} orgs)")

    if do_link_teams:
        link_total = st.teams_linked_to_workspace + st.teams_link_already + st.teams_link_failed
        print(f"Team<->Workspace: {st.teams_linked_to_workspace} linked, "
              f"{st.teams_link_already} already linked, "
              f"{st.teams_link_failed} failed (of {link_total} orgs)")

    if do_set_teams or (do_fix_repos and (st.teams_updated or st.teams_kept or st.teams_skipped or st.teams_failed)):
        teams_total = st.teams_updated + st.teams_kept + st.teams_skipped + st.teams_failed
        print(f"Teams Injection : {st.teams_updated} updated, {st.teams_kept} kept existing, "
              f"{st.teams_skipped} already current/skipped, {st.teams_failed} failed (of {teams_total} orgs)")

    if do_update_yml or (do_fix_repos and (st.yml_updated or st.yml_skipped or st.yml_failed)):
        yml_total = st.yml_updated + st.yml_skipped + st.yml_failed
        print(f"veracode.yml    : {st.yml_updated} updated, {st.yml_skipped} skipped, {st.yml_failed} failed (of {yml_total} orgs)")

    if do_provision_sa:
        sa_total = st.sa_created + st.sa_updated + st.sa_already_current + st.sa_failed
        rot_detail = (
            f" [{st.sa_rotated} rotated, {st.sa_fresh_skipped} fresh skipped]"
            if rotate_expiring_days is not None
            else ""
        )
        print(
            f"Service Accounts: {st.sa_created} created, {st.sa_updated} updated, "
            f"{st.sa_already_current} already current, {st.sa_failed} failed{rot_detail} (of {sa_total} orgs)"
        )
    elif do_audit_sa:
        sa_total = st.sa_already_current + st.sa_expiring + st.sa_failed
        print(
            f"Service Accounts: {st.sa_already_current} ok, {st.sa_expiring} need attention/expiring, "
            f"{st.sa_failed} error (of {sa_total} orgs; see expiring_service_accounts.csv)"
        )

    if args.dry_run and st.secrets_checked > 0:
        suffix = "" if st.secrets_no_permission == 0 else " - add admin:org scope to check secrets"
        print(
            f"Secrets (check) : {st.secrets_all_exist} all exist, {st.secrets_partial} partial, "
            f"{st.secrets_all_missing} all missing, {st.secrets_no_permission} no_permission "
            f"(of {st.secrets_checked} orgs checked){suffix}"
        )
    elif st.secrets_success > 0 or st.secrets_fail > 0:
        secrets_total = st.secrets_success + st.secrets_fail
        secrets_pct = (st.secrets_success / secrets_total) * 100
        print(f"Secrets         : {st.secrets_success} success, {st.secrets_fail} failed ({secrets_pct:.1f}% success)")

    snap = _rate_limiter.snapshot()
    print(f"Rate Limits     : {snap['requests_last_hour']}/{snap['hourly_cap']} req in last hour, "
          f"{snap['content_writes_last_hour']}/{snap['content_hour_cap']} writes in last hour, "
          f"{snap['content_writes_last_minute']}/{snap['content_min_cap']} writes in last minute")

    vc_snap = _veracode_rate_limiter.snapshot()
    if vc_snap["total_requests"]:
        print(f"Veracode Limits : {vc_snap['requests_last_minute']}/{vc_snap['minute_cap']} req in last minute, "
              f"{vc_snap['total_requests']} total this run")

    print(f"{'=' * 70}")
    print("\nOutputs written to:", outdir.resolve())
    print(" - orgs.txt")
    print(" - teams_map.csv")
    print(f" - audit_report_{run_timestamp}.json (this run)")
    print(" - missing_veracode_repo.csv")
    print(" - missing_workflow_app.csv")
    print(" - manual_install_links.csv")
    if pr_fallback_rows:
        prs = sorted({(r[0], r[3]) for r in pr_fallback_rows})
        print(f" - pr_fallbacks.csv ({len(prs)} org(s): main requires PRs - merge them to apply)")
    print(" - actions_allowlist_issues.csv")
    if do_audit_sa or ctx.expiring_sa_rows:
        print(" - expiring_service_accounts.csv")

    if ctx.missing_repo_rows or ctx.missing_app_rows:
        print(f"\n  Note: {len(ctx.missing_repo_rows)} org(s) have missing repos, "
              f"{len(ctx.missing_app_rows)} org(s) need app installation")
        print("    See CSV files above for details and actions needed.")

    failures = run_failure_count(st, do_apply_repo)
    if interrupted:
        print(f"\n[INTERRUPTED] Exit code {EXIT_INTERRUPTED}. Resume with --continue.")
        sys.exit(EXIT_INTERRUPTED)
    if failures:
        print(f"\n[FAILED] {failures} failed step(s); {st.orgs_failed + st.orgs_raised} org(s) recorded as failed "
              f"in checkpoint.json (retried by --continue). Exit code {EXIT_FAILURES}.")
        sys.exit(EXIT_FAILURES)
    sys.exit(EXIT_OK)


if __name__ == "__main__":
    main()
