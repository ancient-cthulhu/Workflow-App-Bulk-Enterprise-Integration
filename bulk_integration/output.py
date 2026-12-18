from __future__ import annotations

import csv
import json
import re
import sys
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

from .core import _print_lock, tprint

# ---------------------------------------------------------------------------
# Per-org output buffer
# ---------------------------------------------------------------------------

_PROBLEM_LINE_RE = re.compile(r"\[(?:ERROR|FAIL|WARN|WARNING)\]|\berror\b", re.IGNORECASE)


class OrgBuffer:
    def __init__(self, org: str, org_idx: int, total_orgs: int, flush_on_add: bool = False) -> None:
        self.org = org
        self.org_idx = org_idx
        self.total_orgs = total_orgs
        self.flush_on_add = flush_on_add
        self._lines: list[str] = []
        self.problem_lines: list[str] = []

    def add(self, msg: str) -> None:
        if _PROBLEM_LINE_RE.search(msg):
            self.problem_lines.append(" ".join(msg.split()))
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
    new_orgs_skipped: int = 0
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
    prs_merged: int = 0
    prs_not_merged: int = 0
    merge_rules_blocked: int = 0
    bypass_added: int = 0
    bypass_failed: int = 0
    orgs_failed: int = 0      # orgs with at least one failed step (retried by --continue)
    orgs_raised: int = 0      # orgs whose processing raised an unhandled exception


# Step failure counters; any > 0 (or orgs_failed > 0) exits with EXIT_FAILURES.
_FAILURE_COUNTERS: tuple[str, ...] = (
    "secrets_fail", "yml_failed", "teams_failed", "teams_create_failed_on_platform",
    "teams_link_failed", "sa_failed", "default_branch_failed", "reimports_failed",
    "app_install_failed", "self_app_install_failed", "actions_fix_failed", "orgs_raised", "bypass_failed",
)


EXIT_OK = 0


EXIT_FAILURES = 3


EXIT_INTERRUPTED = 130


def run_failure_count(stats: RunStats, import_requested: bool) -> int:
    """Failed steps/orgs in this run. A missing repo is only a failure when --import-repo was asked to fix it."""
    step_total = sum(getattr(stats, name) for name in _FAILURE_COUNTERS) + (stats.repo_fail if import_requested else 0)
    return max(step_total, stats.orgs_failed)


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
