from __future__ import annotations

import csv
import json
import os
import re
import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Literal

from .auth import AppAuthError, AppNotInstalledError, GitHubAppAuth, GitHubLogin
from .core import (
    _DEFAULT_SA_ROLES,
    _DEFAULT_SA_USERNAME_TEMPLATE,
    APP_SLUG,
    INTEGRATION_REPO_NAME,
    normalize_teams_for_cli,
    tprint,
)
from .delivery import (
    _dry_writes,
    _pr_lock,
    _pr_writes,
    add_app_bypass,
    check_merge_rules,
    merge_bulk_pr,
    merge_rules_summary,
    note_pr_merge,
    preview_delivery,
)
from .github import (
    check_actions_allowlist,
    check_app_installed,
    check_veracode_secrets_status,
    fix_actions_allowlist,
    get_org_public_key,
    install_enterprise_app,
    install_workflow_app,
    repo_exists,
    repo_is_empty,
    set_veracode_secrets,
)
from .output import OrgBuffer, RunStats, _csv_safe, append_report_entry, write_csv
from .plan import plan_rows
from .repair import check_repo_health, ensure_veracode_repo_imported
from .veracode import (
    _DEFAULT_SA_AUDIT_WARN_DAYS,
    VeracodeLookupError,
    _find_veracode_team_by_name,
    _render_sa_template,
    audit_veracode_service_account,
    create_veracode_agent_token,
    create_veracode_workspace,
    ensure_team_linked_to_workspace,
    ensure_veracode_service_account,
    ensure_veracode_team,
    generate_veracode_user_credentials,
    get_veracode_user_credential_expiry,
    team_link_status,
    verify_veracode_credentials,
)
from .veracode_yml import update_veracode_yml_in_repo
from .workflows import inject_teams_into_workflows, read_existing_org_teams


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
    new_orgs_only: bool = False
    dry_team_check: tuple[str, str] | None = None
    dry_link_check: tuple[str, str] | None = None
    do_fix_actions_allowlist: bool = False
    do_add_app_bypass: bool = False
    dry_flags: frozenset[str] = frozenset()
    plan_rows: list[list[str]] = field(default_factory=list)
    app_numeric_id: int | None = None
    bulk_app_slug: str | None = None
    bulk_author: str | None = None
    merge_rules_rows: list[list[str]] = field(default_factory=list)
    enterprise: str | None = None
    app_client_id: str | None = None
    self_client_id: str | None = None
    self_app_slug: str | None = None
    do_provision_sa: bool = False
    do_audit_sa: bool = False
    do_skip_agent_token: bool = False
    do_agent_token_only: bool = False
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
        return GitHubLogin(self.app, self.token).token_for(org)

    def enterprise_token(self) -> str:
        return GitHubLogin(self.app, self.token).enterprise_token(self.enterprise)

    def __post_init__(self) -> None:
        if self.do_set_secrets:
            if self.do_skip_agent_token and self.do_agent_token_only:
                raise ValueError("do_skip_agent_token and do_agent_token_only are mutually exclusive")
            if self.do_agent_token_only and self.do_provision_sa:
                raise ValueError("do_agent_token_only cannot be combined with do_provision_sa")
            if not self.do_skip_agent_token and (not self.veracode_api_id or not self.veracode_api_key):
                raise ValueError("do_set_secrets requires veracode_api_id and veracode_api_key")
            if self.do_provision_sa:
                if not self.identity_api_id or not self.identity_api_key:
                    raise ValueError("do_provision_sa requires identity_api_id and identity_api_key")
                if not self.sa_email_template:
                    raise ValueError("do_provision_sa requires sa_email_template")
            elif not self.do_agent_token_only and (not self.veracode_sa_api_id or not self.veracode_sa_api_key):
                raise ValueError("do_set_secrets requires veracode_sa_api_id and veracode_sa_api_key")
        if self.do_create_teams:
            if not self.identity_api_id or not self.identity_api_key:
                raise ValueError("do_create_teams requires identity_api_id and identity_api_key")
        if self.do_link_teams:
            if not self.veracode_api_id or not self.veracode_api_key:
                raise ValueError("do_link_teams requires veracode_api_id and veracode_api_key")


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
    "org_settings_not_kept",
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
    return bool(entry_problems(entry))


def entry_problems(entry: dict[str, Any]) -> list[tuple[str, str]]:
    """(where, what) for every failed step in a per-org report entry, e.g.
    ("secrets.results.VERACODE_API_KEY", "error:HTTP 403")."""
    out: list[tuple[str, str]] = []

    def walk(node: Any, key: str | None, path: str) -> None:
        if isinstance(node, dict):
            if node.get("error"):
                state = node.get("status") or node.get("action")
                what = str(node["error"])
                if isinstance(state, str) and state and not state.startswith("error"):
                    what = f"{state}: {what}"
                out.append((path or "org", what))
                return
            if key == "results":
                out.extend((f"{path}.{k}", v) for k, v in node.items()
                           if isinstance(v, str) and (v == "failed" or v.startswith("error")))
                return
            for k, v in node.items():
                sub = f"{path}.{k}" if path else str(k)
                if k == "actions_allowlist":
                    if isinstance(v, dict) and str(v.get("fix_action", "")).startswith("failed"):
                        out.append((sub, f"{v.get('fix_action')}: {v.get('detail', '')}".rstrip(": ")))
                else:
                    walk(v, "files_item" if key in ("files", "teams_files") else k, sub)
        elif isinstance(node, str) and (key in _STATUS_KEYS or key == "files_item"):
            if node.startswith(_FAILED_ACTION_PREFIXES) or node in _FAILED_EXACT_VALUES:
                out.append((path, node))

    walk(entry, None, "")
    for c in (entry.get("merge_rules") or {}).get("changes") or []:
        if str(c.get("action", "")).startswith("failed"):
            out.append((f"merge_rules.{c.get('source')}.{c.get('name')}", f"{c['action']}: {c.get('error', '')}"))
    return out


_ATTENTION_FILE_ACTIONS = frozenset({"block_customized", "teams_updated_block_customized"})


_ATTENTION_ALLOWLIST = frozenset({"local_only", "selected_missing", "actions_disabled", "repo_not_enabled"})


_ATTENTION_SA = frozenset({"expiring", "expired", "no_credentials", "missing", "drift", "other_name"})


def entry_attention(entry: dict[str, Any]) -> list[tuple[str, str]]:
    """(where, what) for things that are not failures but need a person (app missing, Actions allowlist
    incomplete, hand-edited IaC step, ...). Steps already listed by entry_problems are left out."""
    out: list[tuple[str, str]] = []
    app = entry.get("workflow_app") or {}
    if app.get("installed") is False:
        out.append(("workflow_app", f"not installed ({app.get('status') or 'missing'})"))
    repo = entry.get("veracode_repo") or {}
    if repo.get("present") is False:
        out.append(("veracode_repo", str(repo.get("status") or "missing")))
    allow = entry.get("actions_allowlist") or {}
    if allow.get("status") in _ATTENTION_ALLOWLIST:
        out.append(("actions_allowlist", f"{allow['status']}: {allow.get('detail', '')}".rstrip(": ")))
    teams = entry.get("teams_injection") or {}
    if teams.get("action") == "repo_not_ready":
        out.append(("teams_injection", "repo_not_ready"))
    for section, key in (("teams_injection", "files"), ("fix_repos", "teams_files")):
        files = (entry.get(section) or {}).get(key) or {}
        out.extend((f"{section}.{key}.{f}", a) for f, a in files.items() if a in _ATTENTION_FILE_ACTIONS)
    yml = entry.get("veracode_yml_update") or {}
    if yml.get("action") in ("repo_not_found", "repo_empty"):
        out.append(("veracode_yml_update", str(yml["action"])))
    sa = entry.get("veracode_service_account") or {}
    if sa.get("status") in _ATTENTION_SA:
        existing = f" (existing: {', '.join(sa['existing'])})" if sa.get("existing") else ""
        out.append(("veracode_service_account", f"{sa['status']}{existing}"))
    rules = entry.get("merge_rules") or {}
    will_merge = ((entry.get("dry_run_plan") or {}).get("delivery") or {}).get("merge")
    if rules.get("status") == "blocked" and not entry.get("pr_merge") and not will_merge:
        out.append(("merge_rules", f"Bulk can't merge its own PR: {merge_rules_summary(rules)}"))
    for c in rules.get("changes") or []:
        if str(c.get("action", "")).startswith("not_changed:"):
            detail = f" ({c['detail']})" if c.get("detail") else ""
            out.append((f"merge_rules.{c.get('source')}.{c.get('name')}", f"{c['action']}{detail}"))
    secrets = entry.get("secrets") or {}
    if secrets.get("status") in ("all_missing", "partial", "skipped"):
        out.append(("secrets", str(secrets.get("detail") or secrets["status"])))
    failed_paths = {where for where, _ in entry_problems(entry)}
    return [(w, a) for w, a in out if w not in failed_paths]


def _problem_kind(org: str, where: str, what: str) -> str:
    """The same problem on different orgs groups together: the org name and PR numbers are generalised."""
    text = " ".join(f"{where}: {what}".split())
    if org:
        text = re.sub(rf"(?<![A-Za-z0-9]){re.escape(org)}(?![A-Za-z0-9])", "{org}", text, flags=re.IGNORECASE)
    text = re.sub(r"/pull/\d+", "/pull/N", text)
    text = re.sub(r',?\s*"documentation_url"\s*:\s*"[^"]*"', "", text)
    return text[:300]


def write_run_summary(
    outdir: Path,
    stamp: str,
    entries: list[dict[str, Any]],
    summary_text: str = "",
    pr_rows: list[list[str]] | None = None,
) -> tuple[Path, int, int]:
    """Write run_summary_<stamp>.txt (problems grouped by kind, then per org) and run_problems_<stamp>.csv.
    Returns (summary path, failed orgs, orgs needing attention)."""
    latest: dict[str, dict[str, Any]] = {}
    for e in entries:
        if isinstance(e, dict) and e.get("org"):
            latest[str(e["org"])] = e
    rows: list[list[str]] = []
    for org, e in latest.items():
        log = " | ".join(e.get("log_problems") or [])
        rows += [[org, "failed", w, a, log] for w, a in entry_problems(e)]
        rows += [[org, "attention", w, a, ""] for w, a in entry_attention(e)]
    for org, _repo, file, note in pr_rows or []:
        rows.append([org, "attention", f"pull_request.{file}", f"main requires PRs - merge {note}", ""])

    def grouped(kind: str) -> list[str]:
        groups: dict[str, list[str]] = {}
        for org, k, w, a, _ in rows:
            if k == kind:
                orgs = groups.setdefault(_problem_kind(org, w, a), [])
                if org not in orgs:
                    orgs.append(org)
        lines: list[str] = []
        for text, orgs in sorted(groups.items(), key=lambda kv: (-len(kv[1]), kv[0])):
            lines.append(f"  [{len(orgs)} org{'s' if len(orgs) != 1 else ''}] {text}")
            lines += [f"      {o}" for o in sorted(orgs)]
        return lines

    failed = sorted({r[0] for r in rows if r[1] == "failed"})
    attention = sorted({r[0] for r in rows if r[1] == "attention"})
    out = [f"Run {stamp}: {len(latest)} org(s) in the report, {len(failed)} failed, {len(attention)} need attention", ""]
    if summary_text.strip():
        out += [summary_text.strip("\n"), ""]
    out.append(f"FAILED: {len(failed)} org(s)" + (" - fix the cause, then re-run with the same flags plus --continue"
                                                   if failed else ""))
    out += grouped("failed") + [""]
    out.append(f"NEEDS ATTENTION (not failures): {len(attention)} org(s)")
    out += grouped("attention") + [""]
    if failed:
        out.append("FAILED ORGS (each problem and the org's error lines from the run)")
        for org in failed:
            out.append(f"  {org}")
            out += [f"    {w}: {a}" for o, k, w, a, _ in rows if o == org and k == "failed"]
            out += [f"    log: {ln}" for ln in latest.get(org, {}).get("log_problems") or []]
        out.append("")
    summary_path = outdir / f"run_summary_{stamp}.txt"
    _atomic_write_text(summary_path, "\n".join(out))
    write_csv(outdir / f"run_problems_{stamp}.csv", ["organization", "type", "where", "detail", "log"], rows)
    return summary_path, len(failed), len(attention)


class _Tee:
    def __init__(self, *streams: Any) -> None:
        self.streams = streams

    def write(self, text: str) -> int:
        for stream in self.streams:
            stream.write(text)
        return len(text)

    def flush(self) -> None:
        for stream in self.streams:
            stream.flush()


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
    wlog = (lambda m: buf.add(m.replace("] ", "] [dry run] ", 1))) if ctx.dry_run else buf.add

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
                    if buf.problem_lines:
                        entry["log_problems"] = buf.problem_lines[-20:]
                    with ctx.report_lock:
                        append_report_entry(ctx.report_path, entry)
                    with ctx.stats_lock:
                        ctx.stats.processed += 1
                        ctx.stats.orgs_failed += 1
                    record_org_result(ctx, org, True, log=buf.add)
                    return

    if ctx.new_orgs_only and has_org_token:
        try:
            onboarded: bool | None = (
                repo_exists(ctx.api_base, org, INTEGRATION_REPO_NAME, ctx.token_for(org))
                and not repo_is_empty(ctx.api_base, org, INTEGRATION_REPO_NAME, ctx.token_for(org)))
            reason = f"already onboarded: the {INTEGRATION_REPO_NAME} repo exists"
        except Exception as exc:
            onboarded, reason = None, f"could not check the {INTEGRATION_REPO_NAME} repo: {str(exc)[:120]}"
        if onboarded is not False:
            entry["new_orgs_only"] = {"action": "skipped" if onboarded else "error", "reason": reason}
            buf.add(f"  Skipped, nothing changed ({reason})")
            with ctx.report_lock:
                append_report_entry(ctx.report_path, entry)
            with ctx.stats_lock:
                ctx.stats.processed += 1
                if onboarded:
                    ctx.stats.new_orgs_skipped += 1
                else:
                    ctx.stats.orgs_failed += 1
            record_org_result(ctx, org, not onboarded, log=buf.add)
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
    if teams_value and not ctx.overwrite_teams and (ctx.do_create_teams or ctx.do_provision_sa or ctx.do_audit_sa
                                                    or "create_teams" in ctx.dry_flags):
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
                log=wlog,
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
                elif ya.startswith(("failed", "put_failed", "get_failed", "backup_failed", "invalid_yaml",
                                    "org_settings_not_kept")):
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
                log=wlog,
                preview="import_repo" in ctx.dry_flags,
            )
            repo_confirmed_present = repo_details.pop("_repo_confirmed_present", False)
            entry["veracode_repo"] = {"present": repo_ok, **repo_details}
            if not repo_ok and "import_repo" in ctx.dry_flags:
                entry["veracode_repo"]["would"] = f"create and import {INTEGRATION_REPO_NAME} from upstream"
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
    if "create_teams" in ctx.dry_flags and teams_value:
        team_action, found_id = "skipped_existing_teams" if existing_org_teams else "would_create_if_missing", None
        if not existing_org_teams and ctx.dry_team_check:
            try:
                found_id = _find_veracode_team_by_name(teams_value, *ctx.dry_team_check, log=buf.add)
                team_action = "already_exists" if found_id else "would_create"
            except VeracodeLookupError:
                pass
        entry["veracode_team_platform"] = {"team_name": teams_value, "team_id": found_id, "action": team_action}
    elif ctx.do_create_teams and existing_org_teams:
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
                    log=wlog,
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
        if not app_ok and "install_app" in ctx.dry_flags:
            entry["workflow_app"]["would"] = f"install {APP_SLUG} through the enterprise"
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
            elif "fix_actions_allowlist" in ctx.dry_flags and allow.get("status") in blocking:
                fixable = allow["status"] not in ("local_only", "actions_disabled")
                allow = {**allow, "fix_action": "would_fix" if fixable else f"not_auto_fixable:{allow['status']}"}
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

        try:
            rules = check_merge_rules(ctx.api_base, org, INTEGRATION_REPO_NAME, ctx.token_for(org), ctx.bulk_app_slug)
            if rules["status"] == "blocked" and ctx.do_add_app_bypass and ctx.app_numeric_id and ctx.bulk_app_slug:
                changes = add_app_bypass(ctx.api_base, org, INTEGRATION_REPO_NAME, ctx.token_for(org), rules,
                                         ctx.app_numeric_id, ctx.bulk_app_slug, log=buf.add)
                rules = {**check_merge_rules(ctx.api_base, org, INTEGRATION_REPO_NAME, ctx.token_for(org),
                                             ctx.bulk_app_slug), "changes": changes}
                with ctx.stats_lock:
                    ctx.stats.bypass_added += sum(c.get("action") == "bypass_added" for c in changes)
                    ctx.stats.bypass_failed += sum(str(c.get("action", "")).startswith("failed") for c in changes)
            entry["merge_rules"] = rules
            if rules["status"] == "blocked":
                detail = merge_rules_summary(rules)
                buf.add(f"  [WARNING] main's rules stop Bulk merging its own PR: {detail}")
                with ctx.stats_lock:
                    ctx.stats.merge_rules_blocked += 1
            with ctx.rows_lock:
                for e in rules["rules"]:
                    change = next((c for c in rules.get("changes", []) if c["id"] == e["id"]
                                   and c["source"] == e["source"]), {})
                    ctx.merge_rules_rows.append([
                        org, rules["status"], e["source"], e["name"], ", ".join(e["needs"]) or "pull request",
                        str(e.get("bypass") or ""),
                        f"{change.get('action', '')} ({change['detail']})" if change.get("detail")
                        else str(change.get("action", "")),
                        json.dumps(change["bypass_before"]) if "bypass_before" in change else "",
                    ])
        except Exception as exc:
            entry["merge_rules"] = {"status": "error", "rules": [], "error": str(exc)[:120]}
            buf.add(f"  Branch rules check error: {str(exc)[:80]}")

    # --- veracode.yml update --------------------------------------------------
    if ctx.do_update_yml and ctx.yml_content and not ctx.do_fix_repos:
        try:
            yml_ok, yml_action = update_veracode_yml_in_repo(
                ctx.api_base, org, INTEGRATION_REPO_NAME, ctx.token_for(org), ctx.yml_content,
                repo_is_known_present=repo_confirmed_present,
                log=wlog,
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
                            org=org,
                        )
                        entry["veracode_service_account"] = sa_audit
                        audit_status = sa_audit.get("status", "error")
                        with ctx.stats_lock:
                            if audit_status == "ok":
                                ctx.stats.sa_already_current += 1
                            elif audit_status in ("expiring", "expired", "no_credentials", "missing", "drift", "other_name"):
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
                if "set_secrets" in ctx.dry_flags:
                    if "agent_token_only" in ctx.dry_flags:
                        names = ["VERACODE_AGENT_TOKEN"]
                    else:
                        names = ["VERACODE_API_ID", "VERACODE_API_KEY"]
                        if "skip_agent_token" not in ctx.dry_flags:
                            names.append("VERACODE_AGENT_TOKEN")
                        sa_now = entry.get("veracode_service_account") or {}
                        if ("provision_service_accounts" in ctx.dry_flags and ctx.rotate_expiring_days is not None
                                and sa_now.get("status") == "ok" and all(results.get(n) == "exists" for n in names[:2])):
                            names = [n for n in names[2:] if results.get(n) != "exists"]
                    entry["secrets"]["would"] = f"set {', '.join(names)}" if names else ""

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
                    sa_api_id = None if ctx.do_agent_token_only else ctx.veracode_sa_api_id
                    sa_api_key = None if ctx.do_agent_token_only else ctx.veracode_sa_api_key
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
                                    org=org,
                                )
                                if not sa_user_id and sa_action.startswith("other_name:"):
                                    others = sa_action.split(":", 1)[1]
                                    entry["veracode_service_account"] = {
                                        "user_name": sa_username,
                                        "team_name": platform_teams,
                                        "action": "exists_under_other_name",
                                        "existing": others.split(","),
                                    }
                                    entry["secrets"] = {
                                        "status": "error",
                                        "error": f"Org already has service account(s) {others} - not creating "
                                                 f"'{sa_username}'; use --sa-username-template to match",
                                    }
                                    with ctx.stats_lock:
                                        ctx.stats.sa_failed += 1
                                        ctx.stats.secrets_fail += 1
                                    sa_ready = False
                                elif not sa_user_id:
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
    if "link_teams_to_workspaces" in ctx.dry_flags and teams_value:
        link_action = "would_link_if_not_linked"
        if ctx.dry_link_check:
            link_action = team_link_status(org, teams_value, *ctx.dry_link_check, log=buf.add)
        entry["veracode_team_workspace_link"] = {"workspace": org, "team_name": teams_value, "action": link_action}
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

    # --- Merge Bulk's own PR (main requires PRs) -------------------------------
    pr_key = f"{org}/{INTEGRATION_REPO_NAME}"
    with _pr_lock:
        pr_written = _pr_writes.get(pr_key)
    if pr_written is not None and not ctx.dry_run:
        try:
            merged = merge_bulk_pr(ctx.api_base, org, INTEGRATION_REPO_NAME, ctx.token_for(org), pr_written,
                                   ctx.bulk_author, log=buf.add)
        except Exception as exc:
            merged = {"action": "not_merged", "reason": f"error: {str(exc)[:120]}"}
        entry["pr_merge"] = merged
        with ctx.stats_lock:
            if merged["action"] == "merged":
                ctx.stats.prs_merged += 1
            elif merged["action"] == "not_merged":
                ctx.stats.prs_not_merged += 1
        note_pr_merge(org, merged)

    if ctx.dry_run:
        with _pr_lock:
            planned = dict(_dry_writes.get(pr_key) or {})
        delivery = None
        if planned:
            try:
                delivery = preview_delivery(ctx.api_base, org, INTEGRATION_REPO_NAME, ctx.token_for(org),
                                            entry.get("merge_rules") or {}, ctx.bulk_author)
            except Exception as exc:
                delivery = {"to": "unknown", "merge": False, "reason": f"error: {str(exc)[:120]}"}
            entry["dry_run_plan"] = {"files": {p: w["message"] for p, w in planned.items()}, "delivery": delivery}
        rows = plan_rows(org, entry, planned, delivery)
        if rows:
            with ctx.rows_lock:
                ctx.plan_rows.extend(rows)
            buf.add(f"  [dry run] would change: {'; '.join(f'{r[1]} {r[2]}'.strip() for r in rows)}")
            if rows[0][4]:
                buf.add(f"  [dry run] files: {rows[0][4]}")

    # --- Write report + checkpoint --------------------------------------------
    if buf.problem_lines:
        entry["log_problems"] = buf.problem_lines[-20:]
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
