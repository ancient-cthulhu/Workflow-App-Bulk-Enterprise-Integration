from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from .core import INTEGRATION_REPO_NAME, INTEGRATION_SOURCE_URL, tprint
from .github import (
    check_and_fix_default_branch,
    check_git_available,
    create_repo,
    get_repo_default_branch,
    git_mirror_import,
    repo_exists,
    repo_is_empty,
    set_default_branch,
    wait_for_main_branch,
)
from .http import request
from .veracode_yml import _put_veracode_yml_with_backup, inject_veracode_yml
from .workflows import inject_teams_into_workflows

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
        yml_ok, yml_action = _put_veracode_yml_with_backup(
            api_base, org, repo, token, effective_yml,
            update_message="Add missing veracode.yml during fix-repos remediation",
            preread=r,
            log=log,
        )
        if not dry_run:
            result.veracode_yml_action = yml_action if yml_ok else f"failed:{yml_action}"
            log(f"  [{org}] veracode.yml: {result.veracode_yml_action}")
        else:
            result.veracode_yml_action = "missing_would_add"
            log(f"  [{org}] veracode.yml missing - would add in apply mode")
    elif result.veracode_yml_present and yml_content:
        yml_ok, yml_action = _put_veracode_yml_with_backup(
            api_base, org, repo, token, yml_content,
            update_message="Update veracode.yml during fix-repos remediation",
            preread=r,
            log=log,
        )
        result.veracode_yml_action = (yml_action if yml_ok else f"failed:{yml_action}") if not dry_run else (
            "would_update" if yml_ok and yml_action != "already_current" else yml_action)
    else:
        result.veracode_yml_action = "present_no_update" if result.veracode_yml_present else "missing_no_template"

    # --- Teams injection -------------------------------------------------------
    if teams_value:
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
        result.teams_action = "no_teams_configured"

    return result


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
    preview: bool = False,
) -> tuple[bool, dict[str, Any]]:
    details: dict[str, Any] = {"repo": INTEGRATION_REPO_NAME}
    exists = repo_exists(api_base, org, INTEGRATION_REPO_NAME, token)
    is_empty = exists and repo_is_empty(api_base, org, INTEGRATION_REPO_NAME, token)

    def _run_post_import_steps() -> None:
        # Ensure default branch is 'main' before any content operations
        if preview:
            db_ok, db_action = check_and_fix_default_branch(api_base, org, INTEGRATION_REPO_NAME, token,
                                                            dry_run=True, log=log)
        else:
            db_ok, db_action = set_default_branch(api_base, org, INTEGRATION_REPO_NAME, token, "main", log)
        details["default_branch_action"] = db_action
        if not db_ok and db_action != "already_main" and not preview:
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
        elif preview:
            _run_post_import_steps()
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
