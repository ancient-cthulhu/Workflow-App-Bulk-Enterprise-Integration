from __future__ import annotations

import argparse
import contextlib
import csv
import io
import json
import os
import re
import shutil
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
from pathlib import Path
from typing import Any

from .auth import AppAuthError, github_login_from_env
from .core import (
    _DEFAULT_SA_ROLES,
    _DEFAULT_SA_USERNAME_TEMPLATE,
    _LF,
    APP_SLUG,
    INTEGRATION_SOURCE_URL,
    AppToken,
    env,
    tprint,
)
from .delivery import (
    _dry_writes,
    _pr_branch_ready,
    _pr_lock,
    _pr_writes,
    pr_fallback_rows,
)
from .discovery import OrgDiscoveryError, _read_orgs_file, list_orgs, list_orgs_for_app
from .github import SECRET_VISIBILITIES, check_git_available, get_app_client_id, git_clone_bare
from .http import _DRY_RUN, _rate_limiter, _veracode_rate_limiter, request
from .output import (
    EXIT_FAILURES,
    EXIT_INTERRUPTED,
    EXIT_OK,
    OrgBuffer,
    ProgressDisplay,
    RunStats,
    append_report_entry,
    finalize_report,
    run_failure_count,
    write_csv,
)
from .plan import write_planned_diff
from .run import (
    RunContext,
    _Tee,
    checkpoint_meta_for,
    load_checkpoint,
    load_teams_map,
    process_org,
    record_org_result,
    write_orgs_txt,
    write_run_summary,
    write_teams_map_csv,
)
from .validation import _PERMISSION_LEVEL, required_app_permissions, required_github_scopes, validate_credentials
from .veracode import _DEFAULT_SA_AUDIT_WARN_DAYS, _validate_sa_template
from .veracode_yml import fetch_upstream_veracode_yml, resolve_upstream_ref

# ---------------------------------------------------------------------------
# main()
# ---------------------------------------------------------------------------

def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(description="Veracode GitHub Workflow Integration rollout helper")
    mode = ap.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true",
                      help="Show every change --apply would make with the same flags (planned_changes.csv); "
                           "writes nothing (default).")
    mode.add_argument("--apply", action="store_true", help="Apply changes (requires action flags below).")

    ap.add_argument("--import-repo", action="store_true",
                    help="[apply] Create and import the 'veracode' repo if missing.")
    ap.add_argument("--new-orgs-only", action="store_true",
                    help="Only orgs that aren't onboarded yet: no 'veracode' repo (or an empty one). Orgs that "
                         "have it are skipped and left as they are. With --install-self, orgs missing this App "
                         "get it first and are then checked the same way. Needs --import-repo.")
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
    ap.add_argument("--add-app-bypass", action="store_true",
                    help="[apply, GitHub App] When rules on the veracode repo's main stop Bulk merging its own PR "
                         "(required reviews, status checks, ...), add this GitHub App to each rule's bypass list "
                         "('For pull requests only'). Only rules that apply to the veracode repo alone are changed; "
                         "org rulesets that also cover other repos are reported, not changed. Nothing else in the "
                         "rule changes. See branch_rules.csv.")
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
                         "and VERACODE_API_KEY (replaces VERACODE_SA_API_ID/KEY). Safe to re-run to rotate. "
                         "In --dry-run, audits service accounts into expiring_service_accounts.csv.")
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
    token_scope_group = ap.add_mutually_exclusive_group()
    token_scope_group.add_argument(
        "--skip-agent-token", action="store_true",
        help="[apply] With --set-secrets, write only VERACODE_API_ID and VERACODE_API_KEY "
             "and skip SCA workspace lookup and VERACODE_AGENT_TOKEN rotation.",
    )
    token_scope_group.add_argument(
        "--agent-token-only", action="store_true",
        help="[apply] Rotate only VERACODE_AGENT_TOKEN using human VERACODE_API_ID and "
             "VERACODE_API_KEY (leaves service accounts, VERACODE_API_ID and VERACODE_API_KEY "
             "untouched). Implies --set-secrets.",
    )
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
            "The current file is backed up as default-veracode.yml before overwriting. "
            "Each org's own runner and build settings (runs_on, packager_image, predependency_command, "
            "use_custom_workflow, actions.ruby) are kept."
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
    args = ap.parse_args(argv)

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

    if args.new_orgs_only and not args.import_repo:
        print("ERROR: --new-orgs-only needs --import-repo (a new org gets the veracode repo first).", file=sys.stderr)
        sys.exit(1)

    if args.agent_token_only:
        if args.provision_service_accounts:
            print("ERROR: --agent-token-only cannot be combined with --provision-service-accounts "
                  "(it leaves service accounts and VERACODE_API_ID/VERACODE_API_KEY untouched).", file=sys.stderr)
            sys.exit(1)
        if args.rotate_expiring_days is not None:
            print("ERROR: --agent-token-only cannot be combined with --rotate-expiring-days.", file=sys.stderr)
            sys.exit(1)
        args.set_secrets = True

    if args.apply and args.set_secrets:
        try:
            import nacl  # noqa: F401
        except ImportError:
            print("ERROR: --set-secrets requires pynacl.  Install with: pip install pynacl", file=sys.stderr)
            sys.exit(1)

    api_base = args.api_base.rstrip("/")
    web_base = args.web_base.rstrip("/")

    login, login_error = github_login_from_env(api_base, args.token_env)
    if login is None:
        print(f"ERROR: {login_error}", file=sys.stderr)
        sys.exit(1)
    app, token = login.app, login.token
    do_apply_repo = bool(args.apply and args.import_repo)
    do_install_app = bool(args.apply and args.install_app)
    do_install_self = bool(args.apply and args.install_self)
    do_fix_actions_allowlist = bool(args.apply and args.fix_actions_allowlist)
    do_add_app_bypass = bool(args.add_app_bypass)
    if args.add_app_bypass and app is None:
        print("ERROR: --add-app-bypass adds the GitHub App to bypass lists, so it needs GitHub App auth "
              "(GITHUB_APP_ID and GITHUB_APP_PRIVATE_KEY).", file=sys.stderr)
        sys.exit(1)
    do_set_secrets = bool(args.apply and args.set_secrets)
    do_provision_sa = bool(args.apply and args.provision_service_accounts)
    do_skip_agent_token = bool(args.apply and args.skip_agent_token)
    do_agent_token_only = bool(args.apply and args.agent_token_only)
    rotate_expiring_days: int | None = args.rotate_expiring_days
    do_audit_sa = bool(args.dry_run and (args.provision_service_accounts or rotate_expiring_days is not None))
    do_set_teams = bool(args.set_teams_auto or args.set_teams_file or args.set_teams_hybrid)
    do_update_yml = args.update_veracode_yml is not None
    do_create_teams = bool(args.apply and args.create_teams and (args.set_teams_auto or args.set_teams_file or args.set_teams_hybrid))
    do_link_teams = bool(args.apply and args.link_teams_to_workspaces and (args.set_teams_auto or args.set_teams_file or args.set_teams_hybrid))
    do_fix_repos = bool(args.fix_repos)
    dry_flags = frozenset() if args.apply else frozenset(name for name in (
        "import_repo", "install_app", "fix_actions_allowlist", "set_secrets", "provision_service_accounts",
        "skip_agent_token", "agent_token_only", "create_teams", "link_teams_to_workspaces") if getattr(args, name, False))
    if not do_set_teams:
        dry_flags -= {"create_teams", "link_teams_to_workspaces"}
    if args.dry_run:
        _DRY_RUN.set()
    else:
        _DRY_RUN.clear()
    with _pr_lock:
        _dry_writes.clear()
        _pr_writes.clear()
        _pr_branch_ready.clear()
        pr_fallback_rows.clear()

    if rotate_expiring_days is not None and rotate_expiring_days < 0:
        print("ERROR: --rotate-expiring-days must be >= 0.", file=sys.stderr)
        sys.exit(1)
    if args.apply and rotate_expiring_days is not None and not do_provision_sa:
        print("ERROR: --rotate-expiring-days in --apply mode requires --provision-service-accounts.", file=sys.stderr)
        sys.exit(1)

    if (args.install_app or args.install_self) and app is None:
        flag_name = "--install-self" if args.install_self and not args.install_app else "--install-app"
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
    if do_apply_repo or do_fix_repos or "import_repo" in dry_flags:
        onboarding_yml_path = Path(__file__).resolve().parent.parent / "veracode.yml"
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

    if do_provision_sa or (args.dry_run and args.provision_service_accounts and args.set_secrets):
        if not args.set_secrets:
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
    need_veracode_sa_env = do_set_secrets and not do_provision_sa and not do_agent_token_only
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
    if args.dry_run:
        for stop in apply_startup_stops(args, teams_mode != "none"):
            print(f"[WARNING] --apply with these flags would stop at startup: {stop}")
    dry_team_check = dry_link_check = None
    if "create_teams" in dry_flags:
        pair = (env("VERACODE_ADMIN_API_ID"), env("VERACODE_ADMIN_API_KEY"))
        pair = pair if all(pair) else (env("VERACODE_API_ID"), env("VERACODE_API_KEY"))
        dry_team_check = pair if all(pair) else None
    if "link_teams_to_workspaces" in dry_flags:
        pair = (env("VERACODE_API_ID"), env("VERACODE_API_KEY"))
        dry_link_check = pair if all(pair) else None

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
        if args.new_orgs_only:
            print("  Orgs                  : only orgs without a veracode repo (the rest are skipped, nothing changed)")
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
        if do_add_app_bypass:
            print("  Add App bypass        : YES (rules on veracode main that stop Bulk merging its PR)")
        print(f"  Set Veracode secrets  : {'YES' if do_set_secrets else 'NO (--set-secrets)'}")
        if do_provision_sa:
            print(f"    Service accounts    : YES (per-org via Identity API, username='{sa_username_template}', email='{sa_email_template}')")
            print(f"    Service acct roles  : {', '.join(sa_roles)}")
            if rotate_expiring_days is not None:
                print(f"    Rotate threshold    : <= {rotate_expiring_days} day(s) remaining (skip fresh)")
        if do_set_secrets and do_skip_agent_token:
            print("    SCA agent token     : SKIPPED (--skip-agent-token)")
        elif do_set_secrets and do_agent_token_only:
            print("    Secrets scope       : VERACODE_AGENT_TOKEN only (--agent-token-only; API ID/KEY untouched)")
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
            adds_app_bypass=do_add_app_bypass,
        ),
        agent_token_only=do_agent_token_only,
    )
    if not validation_ok:
        print("\n[ERROR] Credential validation failed:", file=sys.stderr)
        for error in validation_errors:
            print(f"  - {error}", file=sys.stderr)
        print("\nPlease fix the credential issues and try again.", file=sys.stderr)
        sys.exit(1)

    app_client_id: str | None = (args.app_client_id or "").strip() or None
    self_client_id: str | None = None
    # Who Bulk's commits come from: its PR is merged only when every commit on it is Bulk's own.
    app_numeric_id: int | None = None
    bulk_app_slug: str | None = None
    bulk_author: str | None = None
    try:
        if app is not None:
            bulk_info = app.app()
            app_numeric_id = int(bulk_info["id"]) if bulk_info.get("id") else None
            bulk_app_slug = str(bulk_info.get("slug") or "") or None
            bulk_author = f"{bulk_app_slug}[bot]" if bulk_app_slug else None
        else:
            me = request("GET", f"{api_base}/user", token)
            bulk_author = str(me.json().get("login") or "") or None if me.status_code == 200 else None
    except Exception as exc:
        print(f"[WARNING] Could not read the GitHub identity Bulk commits as ({exc}); "
              f"Bulk's PRs are left open this run.")
    if do_add_app_bypass and not (app_numeric_id and bulk_app_slug):
        print("ERROR: --add-app-bypass needs the App's id and slug from GET /app.", file=sys.stderr)
        sys.exit(1)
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
        ("agent-token-only", do_set_secrets and do_agent_token_only),
        ("rotate-expiring-days=" + str(rotate_expiring_days), rotate_expiring_days is not None),
        ("sa-username=" + sa_username_template, do_provision_sa or do_audit_sa),
        ("sa-email=" + (sa_email_template or ""), do_provision_sa),
        ("sa-roles=" + ",".join(sa_roles), do_provision_sa or do_audit_sa),
        (f"set-teams-{teams_mode}", teams_mode != "none" and (do_set_teams or do_fix_repos or do_audit_sa)),
        ("team-prefix=" + args.team_prefix, bool(args.team_prefix)),
        ("skip-iac-rbac", bool(args.skip_iac_rbac)), ("update-veracode-yml", do_update_yml),
        ("overwrite-teams", bool(args.overwrite_teams) and teams_mode != "none"),
        ("create-teams", do_create_teams), ("link-teams-to-workspaces", do_link_teams),
        ("fix-repos", do_fix_repos), ("new-orgs-only", bool(args.new_orgs_only)),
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
        if do_add_app_bypass:
            print(f"  - Add {bulk_app_slug} to the bypass list (pull requests only) of rules that stop it "
                  f"merging its PR on veracode main")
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
            elif do_agent_token_only:
                print("  - Rotate/overwrite VERACODE_AGENT_TOKEN org secret only (service accounts and VERACODE_API_ID/KEY untouched)")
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
        new_orgs_only=bool(args.new_orgs_only),
        dry_team_check=dry_team_check,
        dry_link_check=dry_link_check,
        do_fix_actions_allowlist=do_fix_actions_allowlist,
        do_add_app_bypass=do_add_app_bypass,
        dry_flags=dry_flags,
        app_numeric_id=app_numeric_id,
        bulk_app_slug=bulk_app_slug,
        bulk_author=bulk_author,
        enterprise=enterprise,
        app_client_id=app_client_id,
        self_client_id=self_client_id,
        self_app_slug=self_app_slug,
        do_provision_sa=do_provision_sa,
        do_audit_sa=do_audit_sa,
        do_skip_agent_token=do_skip_agent_token,
        do_agent_token_only=do_agent_token_only,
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
                        with ctx.report_lock:
                            append_report_entry(ctx.report_path, {"org": org_name, "error": f"unhandled exception: {exc}",
                                                                  "log_problems": org_buf.problem_lines[-20:]})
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
                    with ctx.report_lock:
                        append_report_entry(ctx.report_path, {"org": org, "error": f"unhandled exception: {exc}"})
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
    if ctx.merge_rules_rows:
        _write_or_merge_csv(outdir / "branch_rules.csv",
                            ["organization", "status", "source", "rule", "needs", "can_bypass", "change",
                             "bypass_before"], ctx.merge_rules_rows)
    if args.dry_run:
        _write_or_merge_csv(outdir / "planned_changes.csv", ["organization", "step", "target", "change", "how"],
                            ctx.plan_rows)
        write_planned_diff(outdir, ctx.plan_rows)
    if do_audit_sa or ctx.expiring_sa_rows:
        _write_or_merge_csv(
            outdir / "expiring_service_accounts.csv",
            ["organization", "user_name", "team_name", "status", "expiration_ts", "days_remaining"],
            ctx.expiring_sa_rows,
        )

    st = ctx.stats
    st.end_time = datetime.now()
    duration_str = str(st.end_time - st.start_time).split(".")[0]

    summary_out = io.StringIO()
    real_stdout = sys.stdout
    sys.stdout = _Tee(real_stdout, summary_out)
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
    if args.new_orgs_only:
        print(f"New orgs only   : {st.new_orgs_skipped} already onboarded, skipped (nothing changed)")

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

    if st.prs_merged or st.prs_not_merged or st.merge_rules_blocked or st.bypass_added or st.bypass_failed:
        bypass = (f", App bypass added to {st.bypass_added} rule(s)" if st.bypass_added else "") + \
                 (f", {st.bypass_failed} bypass change(s) failed" if st.bypass_failed else "")
        print(f"Bulk PRs        : {st.prs_merged} merged, {st.prs_not_merged} left open; "
              f"{st.merge_rules_blocked} org(s) with rules Bulk can't get past{bypass} (see branch_rules.csv)")

    if args.dry_run:
        print(f"Planned changes : {len({r[0] for r in ctx.plan_rows})} org(s) would change with --apply "
              f"(see planned_changes.csv, planned_changes.diff)")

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
        print(f"Teams Injection : {st.teams_updated} {'would update' if args.dry_run else 'updated'}, "
              f"{st.teams_kept} kept existing, "
              f"{st.teams_skipped} already current/skipped, {st.teams_failed} failed (of {teams_total} orgs)")

    if do_update_yml or (do_fix_repos and (st.yml_updated or st.yml_skipped or st.yml_failed)):
        yml_total = st.yml_updated + st.yml_skipped + st.yml_failed
        print(f"veracode.yml    : {st.yml_updated} {'would update' if args.dry_run else 'updated'}, "
              f"{st.yml_skipped} skipped, {st.yml_failed} failed (of {yml_total} orgs)")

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
    print(f" - run_summary_{run_timestamp}.txt, run_problems_{run_timestamp}.csv (this run's errors, by kind and by org)")
    print(" - missing_veracode_repo.csv")
    print(" - missing_workflow_app.csv")
    print(" - manual_install_links.csv")
    if pr_fallback_rows:
        prs = sorted({(r[0], r[3]) for r in pr_fallback_rows})
        print(f" - pr_fallbacks.csv ({len(prs)} org(s): main requires PRs - merge them to apply)")
    print(" - actions_allowlist_issues.csv")
    if ctx.merge_rules_rows:
        print(" - branch_rules.csv (rules on veracode main; 'change' and 'bypass_before' when --add-app-bypass ran)")
    if args.dry_run:
        print(" - planned_changes.csv (every change --apply would make with these flags, and how it would land)")
        print(" - planned_changes.diff (each file change, line by line)")
    if do_audit_sa or ctx.expiring_sa_rows:
        print(" - expiring_service_accounts.csv")

    if ctx.missing_repo_rows or ctx.missing_app_rows:
        print(f"\n  Note: {len(ctx.missing_repo_rows)} org(s) have missing repos, "
              f"{len(ctx.missing_app_rows)} org(s) need app installation")
        print("    See CSV files above for details and actions needed.")
    sys.stdout = real_stdout

    try:
        report_entries = json.loads(report_path.read_text(encoding="utf-8")) if report_path.exists() else []
        summary_path, failed_n, attention_n = write_run_summary(
            outdir, run_timestamp, report_entries if isinstance(report_entries, list) else [],
            summary_out.getvalue(), pr_fallback_rows,
        )
        print(f"\nRun summary: {failed_n} failed org(s), {attention_n} need attention - {summary_path}")
    except (OSError, ValueError) as exc:
        print(f"\n[WARNING] Could not write the run summary: {exc}")

    failures = run_failure_count(st, do_apply_repo)
    if interrupted:
        print(f"\n[INTERRUPTED] Exit code {EXIT_INTERRUPTED}. Resume with --continue.")
        sys.exit(EXIT_INTERRUPTED)
    if failures:
        print(f"\n[FAILED] {failures} failed step(s); {st.orgs_failed + st.orgs_raised} org(s) recorded as failed "
              f"in checkpoint.json (retried by --continue). Exit code {EXIT_FAILURES}.")
        sys.exit(EXIT_FAILURES)
    sys.exit(EXIT_OK)


def apply_startup_stops(args: argparse.Namespace, teams_on: bool) -> list[str]:
    """Dry run: the credential errors an --apply with the same flags would stop on before touching any org."""
    identity = bool((args.create_teams and teams_on) or args.provision_service_accounts)
    sca = bool((args.set_secrets and not args.skip_agent_token) or (args.link_teams_to_workspaces and teams_on))
    admin_pair = bool(env("VERACODE_ADMIN_API_ID") and env("VERACODE_ADMIN_API_KEY"))
    stops = []
    if (sca or (identity and not admin_pair)) and not (env("VERACODE_API_ID") and env("VERACODE_API_KEY")):
        stops.append("Veracode API operations require VERACODE_API_ID and VERACODE_API_KEY env vars.")
    if args.set_secrets and not args.provision_service_accounts and not getattr(args, "agent_token_only", False) and not (
            env("VERACODE_SA_API_ID") and env("VERACODE_SA_API_KEY")):
        stops.append("--set-secrets requires VERACODE_SA_API_ID and VERACODE_SA_API_KEY env vars "
                     "(or pass --provision-service-accounts, or --agent-token-only).")
    return stops


_UI = {"color": False, "tick": "x", "cross": "x", "dot": "-", "arrow": ">"}


def _ui_setup() -> None:
    try:
        "\u2713\u2717\u00b7\u203a".encode(sys.stdout.encoding or "ascii")
        _UI.update(tick="\u2713", cross="\u2717", dot="\u00b7", arrow="\u203a")
    except (UnicodeEncodeError, LookupError):
        pass
    if os.environ.get("NO_COLOR") or not sys.stdout.isatty():
        return
    if os.name == "nt":
        try:
            import ctypes

            kernel = ctypes.windll.kernel32
            handle = kernel.GetStdHandle(-11)
            mode = ctypes.c_uint32()
            if not kernel.GetConsoleMode(handle, ctypes.byref(mode)):
                return
            if not mode.value & 4 and not kernel.SetConsoleMode(handle, mode.value | 4):
                return
        except Exception:
            return
    _UI["color"] = True


def _c(text: str, *codes: str) -> str:
    return f"\033[{';'.join(codes)}m{text}\033[0m" if _UI["color"] and text else text


def _step(n: int, title: str, hint: str = "") -> None:
    print(f"{_LF}{_c(f'[{n}/4]', '36', '1')} {_c(title, '1')}" + (f"   {_c(hint, '2')}" if hint else ""))


def _menu(options: list[tuple[str, str]]) -> None:
    width = max(len(label) for label, _hint in options)
    for i, (label, hint) in enumerate(options, 1):
        print(f"  {_c(str(i), '36')}  {label.ljust(width)}   {_c(hint, '2')}".rstrip())


def _note(text: str, code: str = "33") -> None:
    print(f"  {_c(text, code)}")


def _ask(prompt: str, default: str = "") -> str:
    pad = prompt[:len(prompt) - len(prompt.lstrip())]
    shown = f"{pad}{_c(_UI['arrow'], '36')} {prompt.lstrip()}{_c(f' [{default}]', '2') if default else ''}: "
    try:
        answer = input(shown).strip()
    except EOFError:
        answer = ""
    return answer or default


def _shown(argv: list[str]) -> str:
    return " ".join(f'"{a}"' if " " in a or not a else a for a in argv)


class _RunLog:
    """main()'s output for the guided run: all of it to a log file, one progress line on the terminal."""

    _ORG = re.compile(r"\[(\d+)/(\d+) \([\d.]+%\)\] (?:Processing: )?(\S+)\s*$")

    def __init__(self, path: Path, label: str) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self.file = path.open("w", encoding="utf-8")
        self.term, self.label = sys.stdout, label
        self.live = sys.stdout.isatty()
        self.lock = threading.Lock()
        self.pending = ""
        self.width = 0
        self.started = time.monotonic()
        self._status(f"{label}...")

    def _status(self, text: str) -> None:
        if self.live:
            self.term.write("\r" + text.ljust(self.width))
            self.term.flush()
            self.width = len(text)

    def write(self, text: str) -> int:
        with self.lock:
            self.file.write(text)
            self.pending += text
            *lines, self.pending = self.pending.split("\n")
            for line in lines:
                m = self._ORG.search(line)
                if m and "starting:" not in line:
                    self._status(f"{self.label}: org {m.group(1)} of {m.group(2)} ({m.group(3)})")
        return len(text)

    def flush(self) -> None:
        self.file.flush()

    def close(self) -> int:
        self.file.close()
        self._status("")
        if self.live:
            self.term.write("\r")
        return int(time.monotonic() - self.started)


def _run_main(argv: list[str], log: Path | None = None, label: str = "") -> int:
    print(_c(f"{_LF}> python {Path(sys.argv[0]).name} {_shown(argv)}", "2"))
    if log is None:
        print()
    run_log = _RunLog(log, label) if log else None
    code = 0
    try:
        with contextlib.redirect_stdout(run_log) if run_log else contextlib.nullcontext():
            main(argv)
    except SystemExit as exc:
        code = exc.code if isinstance(exc.code, int) else (0 if exc.code is None else 1)
    finally:
        if run_log:
            secs = run_log.close()
            mark = _c(_UI["tick"], "32") if code == 0 else _c("!", "33", "1")
            print(f"{mark} {label} finished in {secs // 60}:{secs % 60:02d}   {_c(f'full output: {log}', '2')}")
    return code


def _latest(folder: Path, pattern: str) -> Path | None:
    found = sorted(folder.glob(pattern))
    return found[-1] if found else None


def _report_entries(folder: Path) -> list[dict[str, Any]]:
    path = _latest(folder, "audit_report_*.json")
    try:
        data = json.loads(path.read_text(encoding="utf-8")) if path else []
    except (OSError, ValueError):
        return []
    return data if isinstance(data, list) else []


def _failed_rows(folder: Path) -> list[list[str]]:
    path = _latest(folder, "run_problems_*.csv")
    return [r for r in _read_rows(path) if len(r) > 3 and r[1] == "failed"] if path else []


def _outcome(entry: dict[str, Any]) -> str:
    """What one org got in the apply, from its audit report entry."""
    got = []
    if (entry.get("veracode_repo") or {}).get("status") == "repo_created_and_imported":
        got.append("repo imported")
    if str((entry.get("teams_injection") or {}).get("action", "")).startswith("teams_updated"):
        got.append("workflows updated")
    if (entry.get("veracode_team_platform") or {}).get("action") == "created":
        got.append("team created")
    sa = entry.get("veracode_service_account") or {}
    if sa.get("action") == "created":
        got.append("service account created")
    elif sa.get("credentials_generated"):
        got.append("new service account key")
    sec = entry.get("secrets") or {}
    if sec.get("status") == "set":
        if list(sec.get("results") or {}) == ["VERACODE_AGENT_TOKEN"]:
            got.append("agent token rotated")
        else:
            got.append("secrets set")
    if str((entry.get("actions_allowlist") or {}).get("fix_action", "")).startswith("added"):
        got.append("allowlist fixed")
    if (entry.get("veracode_team_workspace_link") or {}).get("action") == "linked":
        got.append("team linked")
    return ", ".join(got)


def _describe(step: str, target: str, change: str, how: str) -> tuple[str, str]:
    """(mark, text) for one planned_changes.csv row in the guided review."""
    if step == "file":
        return "~", change
    if step == "repo":
        return "+", f"Create and import the {target} repo (its files are set up right after the import)"
    if step == "org secrets":
        return "+", f"Org secrets: {change}"
    if step == "actions allowlist":
        n = len(change[len("allow "):].split(", ")) if change.startswith("allow ") else 0
        return "+", f"Actions allowlist: allow {n} Veracode action(s)" if n else f"Actions allowlist: {change}"
    if step == "veracode team":
        return "+", (f"Create Veracode team {target}" if change == "would_create"
                     else f"Veracode team {target} (created if it doesn't exist)")
    if step == "team link":
        return "+", (f"Link team {target} to the org's SCA workspace" if change == "would_link"
                     else f"Link team {target} to the org's SCA workspace (if not linked yet)")
    return "+", f"{step[:1].upper()}{step[1:]}: {change or target}"


def _read_rows(path: Path) -> list[list[str]]:
    if not path.exists():
        return []
    with path.open(newline="", encoding="utf-8") as f:
        return [[c.lstrip("'") for c in row] for row in list(csv.reader(f))[1:]]


def _guided_orgs(run_dir: Path, task: str = "custom") -> list[str]:
    onboard = task == "onboard"
    _step(2, "Which orgs?")
    options = [("Orgs listed in a file", "one name per line"), ("Type the org names", ""),
               ("Every org this login can reach", "")]
    if onboard:
        options.append(("Every org not onboarded yet", "orgs that have the veracode repo are left as they are"))
    _menu(options)
    while True:
        choice = _ask("Choose", "4" if onboard else "3" if task == "fix" else "1")
        if choice == "1":
            path = _ask("Orgs file", "orgs.txt")
            if Path(path).is_file():
                return ["--orgs-file", path]
            _note(f"No file at {path}.")
        elif choice == "2":
            names = _ask("Org names (separated by spaces or commas)").replace(",", " ").split()
            if names:
                run_dir.mkdir(parents=True, exist_ok=True)
                (run_dir / "orgs.txt").write_text(_LF.join(names) + _LF, encoding="utf-8")
                return ["--orgs-file", str(run_dir / "orgs.txt")]
        elif choice == "3":
            return []
        elif choice == "4" and onboard:
            return ["--new-orgs-only"]


_GUIDED_FLAGS = {
    "repo": ["--import-repo"],
    "allowlist": ["--fix-actions-allowlist"],
    "fix_repos": ["--fix-repos"],
    "create_teams": ["--create-teams"],
    "link": ["--link-teams-to-workspaces"],
    "bypass": ["--add-app-bypass"],
}
_NEEDS_TEAM = {"create_teams", "secrets", "link"}


def _guided_task() -> str:
    _step(1, "What do you want to do?")
    _menu([("Onboard orgs", "new orgs, the recommended setup; you can change it next"),
           ("Fix orgs", "check every org and fix only what's missing"),
           ("Rotate Veracode keys", "the service account keys in each org's secrets"),
           ("Pick the changes myself", "")])
    while True:
        choice = _ask("Choose", "1")
        if choice in ("1", "2", "3", "4"):
            return {"1": "onboard", "2": "fix", "3": "rotate", "4": "custom"}[choice]


def _guided_items(task: str, app: bool) -> list[list[Any]]:
    if task == "rotate":
        return [["rotate", "Rotate each org's service account key if it is missing, expired or expires soon", True],
                ["agent", "Replace each org's SCA agent token (VERACODE_AGENT_TOKEN)", False]]
    on = task in ("onboard", "fix")
    items: list[list[Any]] = [["repo", "Create and import the veracode repo where it is missing", on]]
    if app:
        items.append(["install", "Install the Veracode Workflow App and this App through the enterprise", on])
    items += [
        ["allowlist", "Let Veracode actions run (fix the org's Actions allowlist)", on],
        ["teams", "Add each org's team to the scan workflows and update the IaC step (teams already set are kept)", on],
        ["create_teams", "Create the org's team on Veracode where it has none", on],
        ["secrets", "Set the org secrets with a Veracode service account per org", on],
        ["link", "Link each org's team to its SCA workspace", on],
        ["yml", "Push the latest veracode.yml (each org's runner and build settings are kept)", False],
    ]
    if task == "custom":
        items.append(["fix_repos", "Repair the veracode repo (default branch, missing veracode.yml)", False])
        if app:
            items.append(["bypass", "Let this App merge its own PR past review rules (adds it to their bypass list)",
                          False])
    return items


def _edit_items(title: str, items: list[list[Any]], hint: str = "") -> set[str]:
    keys = {item[0] for item in items}
    _step(3, title, hint)
    while True:
        for i, (_key, label, on) in enumerate(items, 1):
            mark = _c(_UI["tick"], "32") if on else _c(_UI["dot"], "2")
            print(f"  {_c(str(i), '36')}  {mark}  {label if on else _c(label, '2')}")
        picked = _ask("Numbers to switch on or off, or Enter to go on").replace(",", " ").split()
        on = {key for key, _label, is_on in items if is_on}
        if not picked:
            if {"repo", "fix_repos"} <= on:
                _note("Importing and repairing the repo don't run together: switch one off.")
                continue
            return on
        if not all(p.isdigit() and 1 <= int(p) <= len(items) for p in picked):
            _note(f"Use numbers from 1 to {len(items)}.")
            continue
        for p in {int(p) for p in picked}:
            items[p - 1][2] = not items[p - 1][2]
        on = {key for key, _label, is_on in items if is_on}
        if "teams" in keys and "teams" not in on and on & _NEEDS_TEAM:
            next(item for item in items if item[0] == "teams")[2] = True
            _note("Team creation, service accounts and team links need each org's team, so adding it stays on.")


def _ask_valid(prompt: str, default: str, problem: Any) -> str:
    while True:
        value = _ask(prompt, default)
        error = problem(value)
        if not error:
            return value
        _note(error)


def _guided_settings(task: str, on: set[str]) -> list[str]:
    rotate = task == "rotate"
    if rotate and not (on & {"rotate", "agent"}):
        return []
    if rotate and "rotate" not in on:
        return ["--set-secrets", "--agent-token-only"]
    _step(4, "Settings", "Enter keeps the value in brackets")
    argv: list[str] = []
    if "install" in on:
        slug = _ask("  Enterprise slug (Enter = the enterprise this App is installed on)")
        argv += (["--enterprise", slug] if slug else []) + ["--install-self", "--install-app"]
    argv += [flag for key in ("repo", "allowlist", "fix_repos") if key in on for flag in _GUIDED_FLAGS[key]]
    if rotate or "teams" in on:
        print(f"  Team for each org   {_c('a team already in its workflows is kept and used instead', '2')}")
        print(f"    {_c('1', '36')}  the org name   {_c('2', '36')}  a CSV file (org,teams); orgs not in it use their name")
        if _ask("  Choose", "1") == "2":
            argv += ["--set-teams-hybrid", _ask_valid("  Teams CSV file", "teams.csv",
                                                      lambda v: None if Path(v).is_file() else f"No file at {v}.")]
        else:
            argv.append("--set-teams-auto")
    if rotate:
        argv.append("--skip-iac-rbac")
    argv += [flag for key in ("create_teams", "link") if key in on for flag in _GUIDED_FLAGS[key]]
    per_org = rotate
    agent_only = False
    if "secrets" in on:
        print("  Org secrets")
        print(f"    {_c('1', '36')}  a service account per org, created and rotated by Bulk   {_c('recommended', '2')}")
        print(f"    {_c('2', '36')}  one shared service account from VERACODE_SA_API_ID / VERACODE_SA_API_KEY")
        print(f"    {_c('3', '36')}  only the SCA agent token (leave service accounts and VERACODE_API_ID/KEY untouched)")
        sec_choice = _ask("  Choose", "1")
        per_org = sec_choice not in ("2", "3")
        agent_only = sec_choice == "3"
    if rotate or "secrets" in on:
        argv.append("--set-secrets")
    if agent_only:
        argv.append("--agent-token-only")
    if per_org:
        email_default = env("VERACODE_SA_EMAIL_TEMPLATE") or ""
        email = _ask_valid("  Service account email (one address, or with {org})" +
                           ("" if email_default else ", e.g. appsec+veracode-{org}@company.com"), email_default,
                           lambda v: _validate_sa_template(v, "The email", require_email=True))
        if rotate:
            _note("Use the username your orgs were onboarded with: Bulk finds each org's account by it.", "2")
        user = _ask_valid("  Service account username", env("VERACODE_SA_USERNAME_TEMPLATE") or
                          _DEFAULT_SA_USERNAME_TEMPLATE, lambda v: _validate_sa_template(v, "The username"))
        days = _ask_valid("  Rotate existing keys that expire within how many days (all = every key)", "30",
                          lambda v: None if v == "all" or v.isdigit() else "Type a number of days, or all.")
        argv += ["--provision-service-accounts", "--sa-email-template", email, "--sa-username-template", user]
        if days != "all":
            argv += ["--rotate-expiring-days", days]
        if rotate and "agent" not in on:
            argv.append("--skip-agent-token")
    if "yml" in on:
        path = _ask("  veracode.yml to push (Enter = the latest upstream release)")
        argv += ["--update-veracode-yml", path] if path else ["--update-veracode-yml"]
    argv += _GUIDED_FLAGS["bypass"] if "bypass" in on else []
    return argv


def _guided_changes(task: str) -> list[str]:
    titles = {"onboard": ("Onboarding steps", "Enter runs them like this; numbers switch them"),
              "fix": ("Fix steps", "each changes only what's missing; numbers switch them"),
              "rotate": ("Key rotation steps", "Enter runs them like this; numbers switch them"),
              "custom": ("What should change?", "numbers switch items on, Enter goes on")}
    title, hint = titles[task]
    on = _edit_items(title, _guided_items(task, bool(os.environ.get("GITHUB_APP_ID"))), hint)
    return _guided_settings(task, on)


def _guided_credential_stops(argv: list[str]) -> list[str]:
    flags = argparse.Namespace(**{name: f"--{name.replace('_', '-')}" in argv for name in (
        "create_teams", "provision_service_accounts", "set_secrets", "skip_agent_token",
        "agent_token_only", "link_teams_to_workspaces")})
    if flags.agent_token_only:
        flags.set_secrets = True
    return apply_startup_stops(flags, any(a.startswith("--set-teams") for a in argv))


def guided() -> None:
    """`python bulk_integrator.py` in a terminal with no options: choose orgs and changes, review the dry run, then
    apply to the orgs it listed."""
    _ui_setup()
    print(f"{_c('Veracode Bulk Integration', '1')}{_c(' - guided run', '2')}")
    if os.environ.get("GITHUB_APP_ID"):
        print(f"Signed in with GitHub App {os.environ['GITHUB_APP_ID']} (GITHUB_APP_ID)")
    elif os.environ.get("GITHUB_TOKEN"):
        print("Signed in with the token in GITHUB_TOKEN")
    else:
        print(_c("No GitHub login found: set GITHUB_APP_ID and GITHUB_APP_PRIVATE_KEY, or GITHUB_TOKEN, in this window, "
                 "then run it again.", "31"))
        sys.exit(1)
    print(_c("Nothing changes until you have reviewed the dry run and typed the number of orgs.", "2"))
    run_dir = Path("bulk-runs") / datetime.now().strftime("%Y%m%d_%H%M%S")
    task = _guided_task()
    scope, changes = _guided_orgs(run_dir, task), _guided_changes(task)
    workers = _ask("  Orgs to work on at once (1-10)", "4")
    if workers.isdigit() and 1 < int(workers) <= 10:
        changes += ["--workers", workers]
    argv = scope + changes
    stops = _guided_credential_stops(argv)
    if stops:
        print(f"{_LF}{_c('Before this can run:', '31', '1')}")
        for stop in stops:
            print(f"  - {stop}")
        print("Set them in this window, then run it again.")
        sys.exit(1)
    dry, applied = run_dir / "dry-run", run_dir / "apply"
    code = _run_main(["--dry-run", *argv, "--out", str(dry)], run_dir / "dry-run.log", "Dry run (reads only)")
    if not (dry / "planned_changes.csv").exists():
        tail = (run_dir / "dry-run.log").read_text(encoding="utf-8").splitlines()[-15:]
        print(_LF.join(f"  {_c(line, '2')}" for line in tail))
        print(_c(f"The dry run stopped before it finished (exit code {code}); see {run_dir / 'dry-run.log'}.", "31"))
        sys.exit(code or 1)
    by_org: dict[str, list[list[str]]] = {}
    for row in _read_rows(dry / "planned_changes.csv"):
        by_org.setdefault(row[0], []).append(row)
    orgs = sorted(by_org)
    entries = _report_entries(dry)
    skipped = [e.get("org") for e in entries if (e.get("new_orgs_only") or {}).get("action") == "skipped"]
    failed = _failed_rows(dry)
    same = len(entries) - len(orgs) - len(skipped) - len({r[0] for r in failed} - set(orgs))
    parts = [f"{len(orgs)} org(s) to change"]
    parts += [f"{len(skipped)} already onboarded, left as they are"] if skipped else []
    parts += [f"{same} with nothing to change"] if same > 0 else []
    parts += [_c(f"{len({r[0] for r in failed})} with problems", "31")] if failed else []
    print(f"{_LF}{_c('Review', '36', '1')}   {' - '.join(parts)}")
    if not orgs:
        print("Nothing to change. Every org already matches.")
        sys.exit(code)
    for org in orgs[:25]:
        print(f"{_LF}  {_c(org, '1')}")
        rows = sorted(by_org.get(org, []), key=lambda r: r[1] == "file")
        for _org, step, target, change, how in rows:
            mark, text = _describe(step, target, change, how)
            print(f"    {_c(mark, '32' if mark == '+' else '33')} {text}")
        how = next((r[4] for r in rows if r[1] == "file" and r[4]), "")
        if how:
            print(f"      {_c(f'files: {how}', '2')}")
    if len(orgs) > 25:
        print(f"{_LF}  ... {len(orgs) - 25} more in {dry / 'planned_changes.csv'}")
    if failed:
        print(f"{_LF}  {_c('Problems (these orgs need a look; see run_summary_*.txt):', '31')}")
        for org, _kind, where, detail, *_rest in failed[:10]:
            print(f"    {_c('!', '31')} {org}: {where}: {detail}")
    print(f"{_LF}  {_c('Details:', '2')} {dry / 'planned_changes.csv'}")
    diff_path = dry / "planned_changes.diff"
    if not any(row[1] == "file" for rows in by_org.values() for row in rows):
        pass
    elif _ask("Show every file change line by line? (y/n)", "n").lower().startswith("y"):
        print(diff_path.read_text(encoding="utf-8"))
    else:
        print(f"  {_c('Line by line:', '2')} {diff_path}")
    reviewed = run_dir / "orgs-to-change.txt"
    reviewed.write_text(_LF.join(orgs) + _LF, encoding="utf-8")
    argv = [*(["--new-orgs-only"] if "--new-orgs-only" in scope else []), "--orgs-file", str(reviewed), *changes,
            "--out", str(applied)]
    answer = _ask(f"{_LF}Type {len(orgs)} to make these changes in {len(orgs)} org(s), or press Enter to stop")
    if answer != str(len(orgs)):
        print(f"Stopped; nothing was changed. To apply later:{_LF}"
              f"  python {Path(sys.argv[0]).name} --apply {_shown(argv)}")
        sys.exit(0)
    code = _run_main(["--apply", "--yes", *argv], run_dir / "apply.log", "Apply")
    problems: dict[str, list[str]] = {}
    for org, _kind, where, detail, *_rest in _failed_rows(applied):
        problems.setdefault(org, []).append(f"{where}: {detail}")
    done = [o for o in orgs if o not in problems]
    got = {e.get("org"): _outcome(e) for e in _report_entries(applied)}
    summary = f"{len(done)} org(s) changed" + (f" - {len(problems)} failed" if problems else "")
    print(f"{_LF}{_c('Done', '32' if not problems else '33', '1')}   {summary}")
    for org in orgs[:25]:
        if org in problems:
            print(f"  {_c(_UI['cross'], '31')} {org}: {problems[org][0]}")
        else:
            print(f"  {_c(_UI['tick'], '32')} {org}" + (f"   {_c(got[org], '2')}" if got.get(org) else ""))
    if len(orgs) > 25:
        print(f"  ... {len(orgs) - 25} more in {applied}")
    if problems:
        print("  Run the guided run again to review what is left.")
    print(f"  {_c('Reports:', '2')} {applied}")
    sys.exit(code)


def entry() -> None:
    if len(sys.argv) == 1 and sys.stdin.isatty() and sys.stdout.isatty():
        try:
            guided()
        except KeyboardInterrupt:
            print(f"{_LF}Stopped.")
            sys.exit(130)
    else:
        main()
