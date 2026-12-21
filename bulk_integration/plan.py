from __future__ import annotations

from pathlib import Path
from typing import Any

from .core import _LF, APP_SLUG, INTEGRATION_REPO_NAME
from .delivery import _dry_writes, _pr_lock


def write_planned_diff(outdir: Path, rows: list[list[str]]) -> None:
    """planned_changes.diff: every file change, line by line."""
    how = {org: row_how for org, step, _target, _change, row_how in rows if step == "file"}
    with _pr_lock:
        writes = {k: dict(v) for k, v in _dry_writes.items()}
    parts = [f"### {org}: {p} ({how[org]}){_LF}{w['diff']}" for org in sorted(how)
             for p, w in sorted((writes.get(f"{org}/{INTEGRATION_REPO_NAME}") or {}).items())]
    (outdir / "planned_changes.diff").write_text("".join(parts) or "No file changes." + _LF, encoding="utf-8",
                                                newline="")


def plan_rows(org: str, entry: dict[str, Any], writes: dict[str, dict[str, str]],
              delivery: dict[str, Any] | None) -> list[list[str]]:
    """planned_changes.csv rows (organization, step, target, change, how) for one org's dry-run entry."""
    how = ""
    if delivery:
        if delivery["to"] == "main":
            how = "commit to main"
        elif delivery["to"] == "unknown":
            how = f"commit to main, or a PR if main requires one; {delivery['reason']}"
        else:
            pr = f"add to open PR {delivery['pr']}" if delivery.get("pr") else "open a PR"
            extra = sorted(set(delivery.get("pr_files") or []) - set(writes))
            carries = f" (the PR also carries {', '.join(extra)})" if extra else ""
            how = (f"{pr}{carries}; Bulk merges it" if delivery.get("merge")
                   else f"{pr}{carries}; left open: {delivery.get('reason', '')}")
    rows = [[org, "file", path, w["message"], how] for path, w in writes.items()]
    fix = entry.get("fix_repos") or {}
    for section in (fix, entry.get("veracode_repo") or {}):
        branch = str(section.get("default_branch_action", ""))
        if branch.startswith("needs_fix:"):
            rows.append([org, "repo fix", INTEGRATION_REPO_NAME,
                         f"set the default branch to main (now {branch.split(':', 1)[1]})", ""])
    if fix.get("reimport_action") == "would_reimport":
        rows.append([org, "repo fix", INTEGRATION_REPO_NAME,
                     "re-import main from upstream; file changes after it show on the next dry run", ""])
    for c in (entry.get("merge_rules") or {}).get("changes") or []:
        if c.get("action") == "would_add_bypass":
            rows.append([org, "branch rule", f"{c.get('source')} {c.get('name')}",
                         "add the App to the bypass list (pull requests only)", ""])
    for section, step, target in (("veracode_repo", "repo", INTEGRATION_REPO_NAME), ("workflow_app", "app", APP_SLUG),
                                  ("secrets", "org secrets", "")):
        would = (entry.get(section) or {}).get("would")
        if would:
            rows.append([org, step, target, would, ""])
    allow = entry.get("actions_allowlist") or {}
    if allow.get("fix_action") == "would_fix":
        rows.append([org, "actions allowlist", org, f"allow {', '.join(allow.get('missing') or []) or allow['status']}",
                     ""])
    for section, step in (("veracode_team_platform", "veracode team"), ("veracode_team_workspace_link", "team link")):
        info = entry.get(section) or {}
        if str(info.get("action", "")).startswith("would_"):
            rows.append([org, step, str(info.get("team_name") or ""), str(info["action"]), ""])
    return rows
