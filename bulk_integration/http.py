from __future__ import annotations

import os
import random
import threading
import time
from collections import deque
from collections.abc import Callable, Iterator
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from http import cookiejar
from typing import Any

import requests

from .core import AppToken, gh_headers, tprint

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


class DryRunWriteError(RuntimeError):
    """A dry run reached a write; dry runs only read."""


_DRY_RUN = threading.Event()


_READ_METHODS = frozenset({"GET", "HEAD"})


def _dry_response() -> requests.Response:
    r = requests.Response()
    r.status_code = 200
    r._content = b'{"content": {"sha": ""}}'
    r.encoding = "utf-8"
    return r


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
    if _DRY_RUN.is_set() and method.upper() not in _READ_METHODS and not graphql:
        raise DryRunWriteError(f"dry run: refused {method} {url}")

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
    if _DRY_RUN.is_set() and method.upper() not in _READ_METHODS:
        raise DryRunWriteError(f"dry run: refused Veracode {method} {endpoint}")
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
