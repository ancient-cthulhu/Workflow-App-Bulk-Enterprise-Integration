from __future__ import annotations

import os
import re
import threading
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from .auth import GitHubAppAuth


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


_LF = chr(10)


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


_VERACODE_MAX_PAGES = 1000


def normalize_teams_for_cli(teams_value: str) -> str:
    """CLI --teams wants comma-separated names with no spaces around the commas."""
    parts = [p.strip() for p in teams_value.replace("\r", "").replace("\n", "").split(",")]
    return ",".join(p for p in parts if p)
