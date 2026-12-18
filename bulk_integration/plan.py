from __future__ import annotations

import argparse
import copy
import json
from pathlib import Path
from typing import TYPE_CHECKING, Any

from .core import _LF, APP_SLUG, INTEGRATION_REPO_NAME
from .delivery import PLAN_VERSION, _dry_writes, _plan_results, _pr_lock

if TYPE_CHECKING:
    from .run import RunContext


_PLAN_STEP_FLAGS: dict[str, tuple[str, ...]] = {
    "repo": ("do_apply_repo",), "app": ("do_install_app",), "org secrets": ("do_set_secrets", "do_provision_sa"),
    "actions allowlist": ("do_fix_actions_allowlist",), "veracode team": ("do_create_teams",),
    "team link": ("do_link_teams",), "branch rule": ("do_add_app_bypass",),
}


_PLAN_IGNORED_ARGS = frozenset({"dry_run", "apply", "plan", "out", "yes", "workers", "resume", "skip_to", "orgs_file",
                                "token_env"})


def _plan_flags(args: argparse.Namespace) -> list[str]:
    """The options that decide what a run changes; --apply --plan must use the dry run's."""
    out = []
    for k, v in sorted(vars(args).items()):
        if k in _PLAN_IGNORED_ARGS or v is None or v is False:
            continue
        flag = "--" + k.replace("_", "-")
        out.append(flag if v is True else f"{flag} {v}")
    return out


def load_plan(path: str, flags: list[str]) -> tuple[dict[str, Any] | None, str]:
    try:
        plan = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return None, f"could not read --plan {path}: {exc}"
    if not isinstance(plan, dict) or plan.get("version") != PLAN_VERSION or not isinstance(plan.get("orgs"), dict):
        return None, f"--plan {path} is not a plan.json written by this version's dry run"
    dry_only = sorted(set(plan.get("flags") or []) - set(flags))
    here_only = sorted(set(flags) - set(plan.get("flags") or []))
    if dry_only or here_only:
        return None, ("--plan was made with other options; use the dry run's options "
                      f"(dry run only: {', '.join(dry_only) or '-'}; this run only: {', '.join(here_only) or '-'})")
    return plan, ""


def plan_scoped_ctx(ctx: RunContext, org: str) -> RunContext:
    """--plan: run only the steps the dry run listed for this org (file changes are checked in put_contents)."""
    steps = set(((ctx.plan or {}).get("orgs", {}).get(org) or {}).get("steps") or [])
    scoped = copy.copy(ctx)
    for step, flags in _PLAN_STEP_FLAGS.items():
        if step not in steps:
            for flag in flags:
                setattr(scoped, flag, False)
    return scoped


def write_plan_files(outdir: Path, args: argparse.Namespace, rows: list[list[str]], created: str,
                     keep: set[str]) -> None:
    """plan.json (what --apply --plan may change) and planned_changes.diff (every file change, line by line)."""
    path = outdir / "plan.json"
    orgs: dict[str, Any] = {}
    if keep and path.exists():
        try:
            orgs = {o: v for o, v in (json.loads(path.read_text(encoding="utf-8")).get("orgs") or {}).items()
                    if o in keep}
        except (OSError, ValueError):
            orgs = {}
    how: dict[str, str] = {}
    for org, step, _target, _change, row_how in rows:
        o = orgs.setdefault(org, {"steps": [], "files": {}})
        if step not in o["steps"]:
            o["steps"].append(step)
        if step == "file":
            how[org] = row_how
    with _pr_lock:
        writes = {k: dict(v) for k, v in _dry_writes.items()}
    parts = []
    for org in sorted(how):
        for p, w in sorted((writes.get(f"{org}/{INTEGRATION_REPO_NAME}") or {}).items()):
            orgs[org]["files"][p] = {"before": w["before"], "after": w["after"]}
            parts.append(f"### {org}: {p} ({how[org]}){_LF}{w['diff']}")
    path.write_text(json.dumps({"version": PLAN_VERSION, "created": created, "flags": _plan_flags(args),
                                "orgs": orgs}, indent=1, sort_keys=True), encoding="utf-8")
    (outdir / "planned_changes.diff").write_text("".join(parts) or "No file changes." + _LF, encoding="utf-8",
                                                newline="")


def plan_check_rows(plan: dict[str, Any]) -> list[list[str]]:
    """plan_check.csv: every planned file change and what the --plan run did with it, plus refused extras."""
    with _pr_lock:
        done = {(o, p): res for o, p, res in _plan_results}
    rows = [[o, p, res] for (o, p), res in done.items()]
    for org, info in plan["orgs"].items():
        for p in info.get("files") or {}:
            if (org, p) not in done:
                rows.append([org, p, "not made: nothing to write any more, or the org stopped earlier"])
    return sorted(rows)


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
    if str(fix.get("default_branch_action", "")).startswith("needs_fix:"):
        rows.append([org, "repo fix", INTEGRATION_REPO_NAME,
                     f"set the default branch to main (now {fix['default_branch_action'].split(':', 1)[1]})", ""])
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
