# Veracode Bulk GitHub Workflow Integration

`script.py` automates rolling out and maintaining the [Veracode GitHub Workflow Integration](https://github.com/veracode/github-actions-integration) across GitHub organizations. In one idempotent, resumable pass per org it can create and import the `veracode` repo, fix `selected` Actions allowlists, create Veracode teams, wire teams into scan workflows, provision and rotate per-org team-scoped Veracode API service accounts, set org Actions secrets and SCA workspaces, and link teams to workspaces.

> Community tool, not officially supported by Veracode. Not supported in the Veracode US Federal Region.

## Start Here: Pick Your Guide

New to this tool? Follow the step-by-step guide that matches your scope:

|Scenario|Guide|Scope|
|---|---|---|
|Roll out across a GitHub Enterprise (or central platform team)|[Enterprise Onboarding Guide](onboarding-guide/enterprise-onboarding-guide.md)|`--enterprise` discovery -> reviewed `rollout-orgs.txt`|
|Roll out to one org or a known list of orgs|[Per-Org Onboarding Guide](onboarding-guide/per-org-onboarding-guide.md)|Scoped strictly to your `orgs.txt`|
|Onboard new orgs + rotate service account keys|[examples/onboard-new-orgs.yml](examples/onboard-new-orgs.yml), [examples/rotate-keys.yml](examples/rotate-keys.yml)|Unattended GitHub Actions cron|

-----

## Before You Run: Critical Caveats

Read these before your first `--apply` — they are the mistakes that break scans or expose unintended scope:

1. **Missing Veracode teams break scans:** Whenever you pass `--set-teams-*`, also pass `--create-teams` so the team exists on Veracode before workflows reference it.
2. **Service account scoping matters:**
   - **Per-org service accounts (`--provision-service-accounts`, recommended):** Created per org (`sa-gh-{org}`), restricted strictly to that org's Veracode team, with `uploadapi`, `apisubmitanyscan`, and `resultsapi`.
   - **Shared service account (`VERACODE_SA_API_*`):** Must have `uploadapi`, `apisubmitanyscan`, `resultsapi`, **and** `No Team Restrictions` (`noteamrestrictionapi`) — or be a member of every team it assigns — otherwise scans assigning `--teams` will fail.
3. **One team per org for Veracode API flags:** `--create-teams`, `--link-teams-to-workspaces`, and `--provision-service-accounts` treat the resolved team value as a **single** team name. Do not use comma-separated values with those flags.
4. **Default `veracode.yml` gates SCA errors and IaC policy findings:** Edit [veracode.yml](veracode.yml) *before* `--import-repo` if onboarding should not break builds (see [veracode.yml](#veracodeyml)).
5. **Actions policies can block scans:** `--fix-actions-allowlist` fixes `selected` allowlists and enables `veracode` on selected-repo policies automatically, but never overrides `local_only` or `actions_disabled` — fix those manually in `Settings > Actions > General`.
6. **App installation is manual with a PAT:** GitHub's PAT APIs cannot install third-party GitHub Apps. After `--apply`, install `veracode-workflow-app` on each org using `out/manual_install_links.csv`.
7. **Re-running `--set-secrets` rotates `VERACODE_AGENT_TOKEN`:** Pass `--skip-agent-token` when rotating only `VERACODE_API_ID`/`KEY`, or pass `--rotate-expiring-days 30` with `--provision-service-accounts` to leave healthy orgs untouched.
8. **Human Veracode Administrator required for SCA:** Creating SCA workspaces, rotating agent tokens, and linking teams require a **human** Veracode Administrator. Identity-only runs (`--create-teams`, or `--set-secrets --provision-service-accounts --skip-agent-token`) also accept an API service account with `Admin API`.
9. **Pilot 1 org first:** Always test your full command against a 1-org `pilot.txt` before rolling out to the whole enterprise.

-----

## Requirements

|Requirement|Needed for|
|---|---|
|Python 3.9+|Always|
|`requests`, `PyYAML`|Always (edited workflows and `veracode.yml` are validated before writing)|
|`veracode-api-signing`|`--create-teams`, `--set-secrets`, `--provision-service-accounts`, `--link-teams-to-workspaces`|
|`pynacl`|`--set-secrets` (checked at startup)|
|`git` (>= 2.31) on `PATH`|`--import-repo`, and `--fix-repos` when re-importing a broken repo|
|`veracode.yml` next to `script.py`|`--import-repo` and `--fix-repos`|
|Classic GitHub PAT (org owner)|GitHub API access (see [GitHub Token](#github-token))|
|Veracode Administrator account|Veracode API flags (see [Credentials](#credentials))|

```bash
pip install -r requirements.txt
```

-----

## Quick Start

This is the recommended setup using a [classic PAT](#github-token) and per-org Veracode service accounts:

1. **Configure credentials:**

   ```bash
   export GITHUB_TOKEN="ghp_..."
   export VERACODE_API_ID="admin_api_id"        # human Administrator
   export VERACODE_API_KEY="admin_api_key"
   export VERACODE_SA_EMAIL_TEMPLATE="appsec+veracode-{org}@company.com"
   ```

2. **Discover orgs & dry run (read-only):** Writes `out/orgs.txt`, `out/teams_map.csv`, and audit CSVs without changing anything.

   ```bash
   python script.py --enterprise YOUR-ENTERPRISE --workers 5
   cp out/orgs.txt rollout-orgs.txt
   ```

3. **Pilot on 1 org first:** Put a single test org in `pilot.txt` and run the full apply. The script prints a plan and asks for `yes`.

   ```bash
   python script.py --apply --enterprise YOUR-ENTERPRISE \
     --orgs-file pilot.txt \
     --import-repo \
     --fix-actions-allowlist \
     --set-teams-auto \
     --create-teams \
     --set-secrets \
     --provision-service-accounts \
     --rotate-expiring-days 30 \
     --link-teams-to-workspaces
   ```

4. **Install `veracode-workflow-app`:** Open the org's URL from `out/manual_install_links.csv` as an org owner and install on **All repositories**.

5. **Roll out to all reviewed orgs:** Swap `pilot.txt` for `rollout-orgs.txt` and add `--workers 5`. If interrupted, re-run the same command with `--continue`. Then install `veracode-workflow-app` on the remaining orgs using `out/manual_install_links.csv`.

6. **Verify:** Re-run the dry run (with `--set-teams-auto --provision-service-accounts --rotate-expiring-days 30`) and open an issue titled `Veracode All Scans` in a repo to confirm scans run end-to-end.

> **Using a shared service account instead?** Omit `--provision-service-accounts` and export `VERACODE_SA_API_ID`/`VERACODE_SA_API_KEY` (with `No Team Restrictions`).

-----

## What Runs Per Org (Execution Order)

The script orders every step automatically so dependencies exist before later steps reference them:

1. **`--import-repo`** *(or `--fix-repos`)*: Creates the private `veracode` repo, imports the current files of `veracode/github-actions-integration` as one commit (no history: upstream's history holds every past CLI binary, ~1.8 GB vs ~130 MB), sets `main` as default branch, and adds the onboarding `veracode.yml` (backing up upstream's as `default-veracode.yml`).
2. **`--create-teams`**: Creates the org's resolved Veracode team if missing.
3. **`--set-teams-*`**: Writes `teams:` into the policy and sandbox workflows and converts the IaC/Secrets workflow to the Veracode CLI with RBAC (unless `--skip-iac-rbac`).
4. **App check**: Checks whether `veracode-workflow-app` is installed (and not suspended). Missing or suspended orgs are written to `out/missing_workflow_app.csv` and `out/manual_install_links.csv`.
5. **Actions allowlist check + `--fix-actions-allowlist`**: Checks `/orgs/{org}/actions/permissions`; with `--fix-actions-allowlist`, enables `veracode` on selected-repo policies and merges missing Veracode patterns into `selected` allowlists.
6. **`--update-veracode-yml`**: Updates `veracode.yml` if requested.
7. **`--set-secrets`** *(+ `--provision-service-accounts`, `--rotate-expiring-days`, `--skip-agent-token`)*: Fetches the GitHub Actions public key first, resolves/creates the SCA workspace (unless `--skip-agent-token`), provisions/updates the per-org API service account, generates and smoke-tests fresh credentials, and encrypts/writes the org secrets.
8. **`--link-teams-to-workspaces`**: Links the org's Veracode team to its SCA workspace.

An import that finished after a timeout is detected on the next run (no `default-veracode.yml` yet), and the missing post-import steps complete automatically.

-----

## Credentials

|Variable|Used for|Account|
|---|---|---|
|`GITHUB_TOKEN`|All GitHub calls (`--token-env NAME` overrides)|Classic PAT, see [GitHub Token](#github-token)|
|`VERACODE_API_ID` / `VERACODE_API_KEY`|Veracode API calls: teams, service accounts, SCA workspaces, agent tokens, links. Never stored in GitHub.|**Human user** with **Administrator** role|
|`VERACODE_SA_API_ID` / `VERACODE_SA_API_KEY`|Stored as `VERACODE_API_ID` / `VERACODE_API_KEY` org secrets. **Not required** when `--provision-service-accounts` is set.|API service account|
|`VERACODE_SA_EMAIL_TEMPLATE`|Default for `--sa-email-template` (e.g. `appsec+veracode-{org}@company.com`)|-|

|Flag|Admin `VERACODE_API_*`|Service account `VERACODE_SA_API_*`|
|---|---|---|
|`--create-teams`|Required (Admin or Admin API)|-|
|`--set-secrets` *(shared SA)*|Required (unless `--skip-agent-token`)|Required|
|`--set-secrets --provision-service-accounts`|Required (Human Admin; or Admin API with `--skip-agent-token`)|-|
|`--link-teams-to-workspaces`|Required (Human Admin)|-|
|Dry-run SA audit (`--dry-run` + `--provision-service-accounts` or `--rotate-expiring-days`)|Required (Admin or Admin API)|-|
|Everything else|-|-|

Missing variables abort at startup, and credentials are validated against GitHub and Veracode before any org is touched.

-----

## GitHub Token

Requires a **classic personal access token** belonging to an **owner** of every target org.

|Scope|Needed for|Endpoints|
|---|---|---|
|`admin:org`|Always (includes `read:org`): secrets, Actions policy, app installation check, org details|`/orgs/{org}/actions/secrets/*`, `/orgs/{org}/actions/permissions*`, `/orgs/{org}/installations`, `/orgs/{org}`|
|`repo`|Always: read and create the `veracode` repo, write `veracode.yml`, set default branch, mirror push|`/orgs/{org}/repos`, `/repos/{org}/veracode/*`|
|`workflow`|Apply runs: writing `.github/workflows/*` (teams, IaC RBAC, import, `--fix-repos`). GitHub rejects the mirror push of workflow files without it.|`/repos/{org}/veracode/contents/.github/workflows/*`|
|`read:enterprise`|`--enterprise` discovery|GraphQL `enterprise { organizations }`|

If orgs enforce SAML SSO, authorize the token per org (`Settings > Developer settings > Personal access tokens > Configure SSO`). Unauthorized orgs are hidden from discovery and reported in the [completeness check](#discovery).

At startup the script validates the PAT (and warns on missing scopes for the chosen flags), admin Veracode credentials, shared service account credentials (if used), and Veracode roles/permissions before modifying any org.

-----

## Command-Line Reference

### Modes

|Flag|Behavior|
|---|---|
|`--dry-run` *(default)*|Read-only. Reports state and writes output files (plus SA expiry audit if `--provision-service-accounts` or `--rotate-expiring-days` is passed).|
|`--apply`|Makes changes for the action flags given. Asks for `yes` unless `--yes` is set or `--continue` resumes from a matching checkpoint.|

### Action flags (need `--apply`, except `--fix-repos` and dry-run SA audit)

|Flag|Description|
|---|---|
|`--import-repo`|Create and import the `veracode` repo. See [What Runs Per Org](#what-runs-per-org-execution-order).|
|`--fix-actions-allowlist`|Merge missing Veracode patterns into `selected` Actions allowlists and enable `veracode` on selected-repo policies. Never weakens `local_only` or `actions_disabled`.|
|`--set-teams-auto`|Team = org name.|
|`--set-teams-file FILE`|Team from `teams_map.csv`; blank rows get no team.|
|`--set-teams-hybrid FILE`|Team from `teams_map.csv`; blank rows fall back to the org name.|
|`--team-prefix PREFIX`|Prepend `PREFIX` to every resolved team (`gh-` + `acme-dev` = `gh-acme-dev`). Blank teams are unaffected.|
|`--overwrite-teams`|Replace teams already set in the scan workflows with the resolved value. Without it they are kept. See [Existing teams](#existing-teams).|
|`--skip-iac-rbac`|Leave the IaC/Secrets workflow unchanged. See [IaC/Secrets RBAC](#iacsecrets-rbac).|
|`--create-teams`|Create the resolved team on Veracode if missing. **Ignored without a `--set-teams-*` flag.**|
|`--set-secrets`|Set `VERACODE_API_ID`, `VERACODE_API_KEY`, and `VERACODE_AGENT_TOKEN` org secrets. Fetches the org public key first so a permission error never rotates live credentials.|
|`--provision-service-accounts`|With `--set-secrets` and `--set-teams-*`, creates/updates a per-org team-scoped Veracode API user, generates and verifies fresh HMAC creds, and writes them instead of `VERACODE_SA_API_*`.|
|`--sa-email-template TEMPLATE`|Email for `--provision-service-accounts`: one address shared by every account, or a template with `{org}`/`{team}` (also reads `VERACODE_SA_EMAIL_TEMPLATE`).|
|`--sa-username-template TEMPLATE`|Username template for `--provision-service-accounts` (default: `sa-gh-{org}`; supports `{org}` and `{team}`).|
|`--sa-roles ROLES`|Comma-separated Veracode Identity API `role_name` values for provisioned service accounts (default: `uploadapi,apisubmitanyscan,resultsapi`).|
|`--rotate-expiring-days N`|With `--apply --provision-service-accounts`, rotates only missing, expired, or expiring keys (`<= N` days left), skipping fresh orgs and existing agent tokens. With `--dry-run`, audits SAs into `expiring_service_accounts.csv`.|
|`--skip-agent-token`|With `--set-secrets`, writes only `VERACODE_API_ID` and `VERACODE_API_KEY`, leaving `VERACODE_AGENT_TOKEN` untouched.|
|`--link-teams-to-workspaces`|Add the resolved team to the org's SCA workspace. **Rejected at startup without a `--set-teams-*` flag.**|
|`--update-veracode-yml [FILE]`|Push `veracode.yml` to every org after backing up the current file as `default-veracode.yml`. The org's own runner and build settings (`runs_on`, `packager_image`, `predependency_command`, `use_custom_workflow`, `actions.ruby`) are kept. Omit `FILE` to fetch from upstream at `--upstream-ref`.|
|`--upstream-ref REF`|Upstream tag/branch for `--update-veracode-yml` without `FILE`. Default: latest release tag; `main` allowed.|
|`--fix-repos`|Audit (`--dry-run`) or repair (`--apply`) already-imported repos. See [Fix Existing Repos](#fix-existing-repos).|

### Configuration flags

|Flag|Default|Description|
|---|---|---|
|`--enterprise SLUG`|-|Discover orgs from the enterprise (GraphQL).|
|`--orgs-file FILE`|-|One org per line, `#` comments allowed. Alone: the org list. With `--enterprise`: a filter.|
|`--api-base URL`|`$GITHUB_API_BASE` or `https://api.github.com`|GHES: `https://HOST/api/v3`|
|`--web-base URL`|`$GITHUB_WEB_BASE` or `https://github.com`|GHES: `https://HOST` (used for install links)|
|`--token-env NAME`|`GITHUB_TOKEN`|Environment variable holding the PAT.|
|`--out DIR`|`out`|Output directory.|
|`--skip-to ORG`|-|Start at this org. Warns and processes all orgs if not found.|
|`--continue`|-|Resume from a matching `out/checkpoint.json`: skips completed orgs, retries failed orgs, skips confirmation prompt.|
|`--yes`|-|Skip the `--apply` confirmation prompt (unattended runs).|
|`--workers N`|`1`|Parallel orgs (`>= 1`; 3-5 recommended; warns above 10).|
|`--secret-visibility {selected,private,all}`|`selected`|Repos that can read org secrets. `selected`: only `veracode` (falls back to `private` if repo ID unavailable).|

**Mutually exclusive:** `--dry-run` vs `--apply` · `--set-teams-auto` vs `--set-teams-file` vs `--set-teams-hybrid` · `--fix-repos` vs `--import-repo`.

-----

## Teams, Service Accounts & RBAC

The resolved team value (mode, then `--team-prefix`) drives workflow injection, `--create-teams`, `--provision-service-accounts`, and `--link-teams-to-workspaces`.

**`teams_map.csv`:**
- Columns: `org,teams`. Dry runs only create it **if missing**, so manual edits are preserved.
- Lookup table only (not a scope filter): only orgs in the current run are processed.
- Use **one team per org** when using `--create-teams`, `--link-teams-to-workspaces`, or `--provision-service-accounts`.

### Protected `main`

When `main` rejects direct commits (branch protection or a ruleset requiring pull requests), the workflow, teams and `veracode.yml` changes go to the `veracode-bulk-integration` branch and one PR per org is opened into `main`. Re-runs reuse the open PR and skip files already on the branch.

Bulk then merges its own PR (merge, else squash, else rebase) when:

- every commit on the branch is Bulk's (the token's user), and every file it committed this run is still what it wrote;
- GitHub accepts the merge: the rules ask for nothing more than a pull request, or Bulk is on the rule's bypass list.

A branch behind `main` is updated first. Otherwise the PR stays open, with GitHub's reason (e.g. `At least 1 approving review is required`) in `pr_fallbacks.csv` and the run summary.

Every run also reads the rules on the `veracode` repo's `main` (org, repo and enterprise rulesets, classic branch protection) into `branch_rules.csv`: `pr_merge` means Bulk can merge its own PR, `blocked` lists what it can't get past (required reviews, status checks, merge queue, ...).

To let Bulk merge past required reviews or checks, an org admin adds the token's user (or a team or role it has) to the rule's bypass list as **For pull requests only**. With the GitHub App version, `--add-app-bypass` does this for the App.

### Existing teams

Teams already set in an org's workflows are kept, so a rollout never changes who sees existing results:
- A non-empty `teams:` in `veracode-policy-scan.yml` / `veracode-sandbox-scan.yml`, or `VERACODE_TEAMS` in a converted IaC workflow, is left as is (`kept_existing` in the report, with the old value under `teams_injection.existing`).
- A newly converted IaC workflow takes the teams already in the policy scan workflow (else the sandbox one), so all scan types of a repo use the same teams. Only files without teams get the resolved value.
- `--overwrite-teams` replaces every value with the resolved one (use it to move orgs to new teams).
- When the policy (else sandbox) workflow already has teams, `--create-teams` does not create the org-named team (`skipped_existing_teams`) and `--provision-service-accounts` puts the account in those existing team(s), which must exist on the platform. Orgs without teams get the resolved team (created with `--create-teams`). `--link-teams-to-workspaces` still uses the resolved value.

### Platform Team Creation (`--create-teams`)

Searches `/api/authn/v2/teams` for an exact name match and creates the team if missing (`created`, `already_exists`, or `error`). Always run alongside `--set-teams-*` so teams exist before scans run.

### Per-Org Service Accounts (`--provision-service-accounts`)

Creates or updates one Veracode non-human API user (`apiUser`) per org, assigns it to the org's resolved team, generates fresh HMAC credentials (`POST /api/authn/v2/api_credentials/user_id/{user_id}`), smoke-tests them (`GET /api/authn/v2/users/self`), and encrypts them straight into `VERACODE_API_ID` / `VERACODE_API_KEY` org secrets (never written to disk or reports).

- **Naming & email:** Username defaults to `sa-gh-{org}` (`--sa-username-template`), keyed per org so two orgs sharing a Veracode team do not overwrite each other's HMAC key. Email uses `--sa-email-template`: one shared address (Veracode allows the same email on several users; usernames stay unique) or a template such as `appsec+veracode-{org}@company.com`; Veracode sends a welcome email per newly created account (a mail rule on `to:appsec+veracode-` keeps inboxes clean).
- **Existing accounts:** Before creating an account, the org's team is searched for an account already named for the org under another name (for example `sa-gh-acme` when the template gives `veracode-sa-acme`). If one exists, nothing is created and the org fails with `exists_under_other_name` (dry-run audit: `other_name`), so a changed `--sa-username-template` never creates a second account per org. Set the template to the existing name, or remove the old account.
- **Roles:** Defaults to `uploadapi,apisubmitanyscan,resultsapi` (`--sa-roles`), scoped strictly to the org's team (no `noteamrestrictionapi`). Startup validation checks these against `GET /api/authn/v2/roles` and warns on mismatches.
- **Expiration-aware rotation & dry-run audit:** Pass `--rotate-expiring-days 30` to inspect `GET /api/authn/v2/api_credentials/user_id/{user_id}` (`expiration_ts`) and rotate only missing, expired, or expiring keys (fresh orgs with existing secrets are untouched). In `--dry-run`, `--provision-service-accounts` or `--rotate-expiring-days N` writes `out/expiring_service_accounts.csv`.

```bash
# Read-only audit of per-org service accounts & keys expiring within 30 days
python script.py --dry-run --orgs-file rollout-orgs.txt \
  --set-teams-auto --provision-service-accounts --rotate-expiring-days 30

# Rotate only expiring keys without touching SCA agent tokens
python script.py --apply --orgs-file rollout-orgs.txt \
  --set-teams-auto --set-secrets --provision-service-accounts \
  --sa-email-template "appsec+veracode-{org}@company.com" \
  --rotate-expiring-days 30 --skip-agent-token
```

### Link Teams to Workspaces (`--link-teams-to-workspaces`)

Grants each org's team visibility into its agent-based SCA workspace (`Manage Workspace > Teams > Add Teams`). Finds the workspace by **org name** and the team by the **resolved team value** (different names under `--team-prefix` are expected). Creates neither (`workspace_not_found` / `team_not_found`).

### IaC/Secrets RBAC

With a `--set-teams-*` flag, replaces the `veracode/container_iac_secrets_scanning` step in `veracode-iac-secrets-scan.yml` with a Veracode CLI step (`veracode scan ... --app-name "<org/repo>" --create-app --teams "<resolved teams>"`) so IaC/Secrets results appear under **Container & IaC Analysis** for the team instead of Security Leads only. Requires CLI 2.55.0+ from `tools.veracode.com` (x64 Linux, Windows, or macOS runner — no Linux ARM build) and a service account belonging to the assigned team (or with `noteamrestrictionapi`). Pass `--skip-iac-rbac` to leave the workflow untouched.

Re-runs upgrade an IaC step that an earlier version of this script wrote to the current one, keeping its `VERACODE_TEAMS` (`block_upgraded`). A step edited by hand is left as it is (`block_customized`).

- **Application profile:** `profile` under `veracode_iac_secrets_scan` (or else `veracode_static_scan`) in the scanned repo's own `veracode.yml` wins over the default `<org>/<repo>`, so a repo mapped to an existing profile doesn't get a second one. The workflow app doesn't pass that value to the IaC workflow, so the step reads the file itself.
- **Self-hosted runners:** the Veracode CLI installer unpacks into `$TMPDIR` (default `/tmp`) and never deletes it (about 216 MB per run). The step points it at `$RUNNER_TEMP` and removes it. On runners that ran an earlier version, clear the leftovers once: `sudo rm -rf /tmp/veracode-cli.*`.
- **CLI download:** the install is tried up to 3 times (20 s, then 40 s apart), because tools.veracode.com can answer 5xx and the installer doesn't check its own downloads. After the third failure the step stops with `Veracode CLI installation failed after 3 attempts` and prints `df -h` for the runner temp folder.

Exit codes of the IaC/Secrets step ([Veracode CLI exit codes](https://docs.veracode.com/r/CLI_exit_codes)):

|Exit code|When|
|---|---|
|`0`|Passed, or a failure that isn't gating (shown as a warning).|
|`1`, `2`, ...|The Veracode CLI failed (1 generic error, 2 parser error: check command input and user permissions) and `break_build_on_error` is `true`. The CLI's own code is passed through and wins over a policy failure, because the results may be incomplete. Install, CLI version and policy download failures always fail the step.|
|`3`|The scan completed, but the application did not pass policy, and `break_build_policy_findings` is `true`.|

Step outputs for later steps: `cli_exit_code` (last scan's raw code), `policy_passed` (`true`/`false`/`unknown`) and `scan_error` (`true`/`false`).

-----

## Automated Ongoing Maintenance

Copy both workflows into `.github/workflows/` of a central platform repo that holds `script.py`, `requirements.txt` and your `veracode.yml`:

|Workflow|Schedule|What it does|
|---|---|---|
|[onboard-new-orgs.yml](examples/onboard-new-orgs.yml)|Daily|Read-only dry run (`--enterprise` when `ENTERPRISE_SLUG` is set, else the PAT user's orgs), then onboards only orgs that need it (no `veracode` repo, or Veracode secrets missing). Onboarded orgs are not touched. A PAT can't install GitHub Apps: install `veracode-workflow-app` from `manual_install_links.csv` in the artifact.|
|[rotate-keys.yml](examples/rotate-keys.yml)|Weekly|Rotates per-org service account keys that are missing, expired or expire within 30 days, on orgs with a `veracode` repo. Leaves fresh keys, agent tokens and the IaC workflow alone.|

- **Secrets:** `VERACODE_ROLLOUT_PAT` (classic PAT of an owner of every org with `admin:org`, `repo`, `workflow`, plus `read:enterprise` for `ENTERPRISE_SLUG`; SSO-authorized per org), `VERACODE_API_ID`, `VERACODE_API_KEY`. Onboarding needs a human Veracode Administrator (SCA workspaces, agent tokens, team links); rotation also works with an API service account with the Admin API role. Neither workflow can renew its own keys: renew them before they expire.
- **Variables:** `VERACODE_SA_EMAIL_TEMPLATE`, `ENTERPRISE_SLUG` (optional), and `VERACODE_SA_USERNAME_TEMPLATE`, which must be the username template the orgs were onboarded with; both workflows stop if it is not set. An account already in the org's team under another name blocks creation anyway (see [Per-Org Service Accounts](#per-org-service-accounts---provision-service-accounts)).
- **Exclusions:** orgs listed in `exclude-orgs.txt` (one per line, `#` comments) at the repo root are never onboarded or rotated.
- **Manual runs:** both default to read-only (the step summary lists the orgs it would onboard, or the key audit); tick `apply` to make changes.
- Run summaries are shown in the job summary; `out/` folders are uploaded as artifacts.

-----

## veracode.yml

`--import-repo` (and `--fix-repos` without `--update-veracode-yml`) pushes the `veracode.yml` next to `script.py`. Default build-gating settings in that file:

|Section|`break_build_policy_findings`|`break_build_invalid_policy`|`break_build_on_error`|
|---|---|---|---|
|`veracode_static_scan` (`Veracode Recommended Medium + SCA`)|`false`|`false`|`false`|
|`veracode_sca_scan`|-|-|**`true`**|
|`veracode_iac_secrets_scan`|**`true`**|-|`false`|

> **Warning:** IaC policy findings and SCA scan errors **do break builds** with the included `veracode.yml`. Edit it *before* `--import-repo` if onboarding should not gate builds.

For the IaC/Secrets scan, `break_build_policy_findings` makes the step exit `3` when the application did not pass policy, and `break_build_on_error` makes it exit with the Veracode CLI's own error code (see [IaC/Secrets RBAC](#iacsecrets-rbac)).

Update `veracode.yml` across all orgs later (original kept in `default-veracode.yml`):

```bash
python script.py --apply --enterprise YOUR-ENTERPRISE --update-veracode-yml                    # latest release tag
python script.py --apply --enterprise YOUR-ENTERPRISE --update-veracode-yml --upstream-ref v1.2.3
python script.py --apply --enterprise YOUR-ENTERPRISE --update-veracode-yml /path/to/veracode.yml
```

-----

## Fix Existing Repos

`--fix-repos` audits (`--dry-run`) or repairs (`--apply`) already-imported `veracode` repos (use `--import-repo` for missing/empty repos):

|Check|Repair (with `--apply`)|
|---|---|
|Default branch|Sets `main`.|
|`veracode.yml`|Adds if missing; with `--update-veracode-yml`, also replaces existing (backing up to `default-veracode.yml`). The org's own settings are kept: `runs_on` (`default`, `actions.<scan>.build`), `packager_image`, `predependency_command`, `use_custom_workflow` and `actions.ruby`; if they can't be kept safely the file isn't touched (`org_settings_not_kept`).|
|Teams (with `--set-teams-*`)|Injects `teams:` where none is set (existing values kept unless `--overwrite-teams`) and converts IaC workflow (unless `--skip-iac-rbac`).|
|Broken import (no `main`, or both policy and sandbox workflows `404`)|Pushes upstream `main` without force, then runs the checks above. Diverged `main` is rejected (`failed:Push rejected ...`) and never overwritten.|

-----

## Discovery

The org list is resolved in this order:
1. **`--enterprise`**: GraphQL, filtered by `--orgs-file` if given.
2. **`--orgs-file`**: Used as the org list.
3. **Neither**: `/user/orgs` (all orgs the token can see).

GraphQL timeouts (`502`/`504`) retry from the same cursor with halved page size (`100` -> `5`). Discovered org count is compared against `totalCount` — any mismatch warns about SAML SSO gaps or hidden orgs. Review `out/orgs.txt` and pass a reviewed copy via `--orgs-file` before applying.

-----

## Actions Allowlist Check & Auto-Fix

Every run reads `/orgs/{org}/actions/permissions`:

|Org policy|Result|With `--fix-actions-allowlist`|
|---|---|---|
|`all`|OK|-|
|`selected` (all required actions allowed)|OK|-|
|`selected` (missing required actions)|Flagged as `selected_missing`|Appends missing Veracode patterns while preserving existing entries|
|`enabled_repositories: selected` (missing `veracode`)|Flagged as `repo_not_enabled`|Enables `veracode` repo, then re-checks & fixes `selected_missing` if needed|
|`local_only` / `actions_disabled`|Flagged|Left untouched (`not_auto_fixable`); fix manually in `Settings > Actions > General`|

Remaining issues go to `out/actions_allowlist_issues.csv`.

-----

## Large Deployments, Checkpoints & Rate Limits

- **Checkpoint & resume (`out/checkpoint.json`):** Written atomically per org with mode + action flags. `--continue` skips completed orgs, retries failed orgs, and skips confirmation when resuming a matching checkpoint.
- **Workers (`--workers N`):** `1` sequential (default), `3-5` recommended for large rollouts, `10` practical max. GitHub's content-creation write limit caps full onboarding at ~70 orgs/hour regardless of worker count.
- **Global rate limiter:** Stays under 4,000 req/hr, 60 writes/min, 400 writes/hr, 720 REST points/min, 1,600 GraphQL points/min, 50 concurrent requests, and 200 Veracode REST req/min.

|Exit code|Meaning|
|---|---|
|`0`|Every org processed without a failed step.|
|`1`|Usage, configuration, or credential error (nothing processed).|
|`2`|Org discovery failed.|
|`3`|At least one step failed or an org raised an error. Report and CSVs are written; `--continue` retries failed orgs.|
|`130`|Interrupted (`Ctrl+C`). Report finalized and checkpoint kept; resume with `--continue`.|

-----

## Output Files

Written to `--out` (default `out/`). CSV cells starting with `=`, `+`, `-`, `@`, tab, or CR are prefixed with `'` to block spreadsheet formula injection.

|File|Content|
|---|---|
|`orgs.txt`|Discovered orgs (rewritten on dry runs; on apply only if missing).|
|`teams_map.csv`|`org,teams` template (created only if missing).|
|`audit_report_<timestamp>.json`|Full per-org JSON audit report (crash-safe JSONL finalized to JSON array).|
|`missing_veracode_repo.csv`|Orgs without the `veracode` repo.|
|`missing_workflow_app.csv`|Orgs without `veracode-workflow-app` (or where it is suspended).|
|`manual_install_links.csv`|Manual install URLs for `veracode-workflow-app`.|
|`actions_allowlist_issues.csv`|Orgs whose Actions policy still blocks required Veracode actions.|
|`branch_rules.csv`|Rules on each `veracode` repo's `main`: `pr_merge` (Bulk merges its PR) or `blocked` (what it can't get past).|
|`expiring_service_accounts.csv`|Dry-run SA audit: missing, drifted, expired, or expiring per-org service accounts.|
|`checkpoint.json`|Resume state for `--continue`.|
|`run_summary_<ts>.txt`|This run's execution summary, each failure grouped by kind with the orgs it hit, what needs a person but isn't a failure (app not installed, Actions allowlist incomplete, hand-edited IaC step, PRs to merge), and each failed org with its error lines.|
|`run_problems_<ts>.csv`|One row per org and problem: `organization,type(failed/attention),where,detail,log`.|

|Report field|Values|
|---|---|
|`veracode_repo.status`|`repo_exists`, `repo_exists_post_import_incomplete`, `repo_created_and_imported`, `repo_created_import_incomplete`, `repo_created_manual_import_required`, `missing`|
|`workflow_app.status`|`already_installed`, `missing`, `suspended`, `error`|
|`actions_allowlist.status`|`all_allowed`, `selected_ok`, `local_only`, `selected_missing`, `actions_disabled`, `repo_not_enabled`, `no_permission`, `error` (`fix_action` added when `--fix-actions-allowlist` runs)|
|`veracode_team_platform.action`|`created`, `already_exists`, `error`|
|`teams_injection.action`|`teams_updated_<N>_files`, `teams_kept_existing_<N>_files`, `teams_already_current`, `no_workflow_files_found`, `repo_not_ready`, `error:<msg>`|
|`teams_injection.files.<file>`|`converted` / `block_upgraded` / `block_customized` / `teams_updated_block_customized` (IaC), `teams_updated`, `kept_existing`, `already_current`, `not_found`, `action_step_not_found`, `uploadandscan_step_not_found`, `unrecognized_teams_value`, `invalid_yaml`, `failed:<status>`, `error:<msg>`|
|`log_problems`|The org's error/warning lines from the run.|
|`teams_injection.existing`|Teams each file had before the run (files without teams omitted).|
|`veracode_service_account.action` / `.status`|Apply: `created`, `updated`, `already_current`, `skipped_no_team`, `team_not_found`, `exists_under_other_name`, `error` (`credentials_action: fresh_skipped` when skipped by `--rotate-expiring-days`). Dry run: `ok`, `expiring`, `expired`, `no_credentials`, `missing`, `other_name`, `drift`, `error`|
|`secrets.status`|Apply: `set`, `partial`, `skipped_fresh`, `skipped`, `error`. Dry run: `all_exist`, `all_missing`, `partial`, `no_permission`|
|`veracode_team_workspace_link.action`|`linked`, `already_linked`, `workspace_not_found`, `team_not_found`, `error`|
|`veracode_yml_update.action`|`updated_with_backup`, `already_current`, `created`, `repo_not_found`, `repo_empty`, `backup_failed:<status>`, `invalid_yaml`, `put_failed:<status>`|
|`fix_repos.reimport_action`|`not_needed`, `would_reimport`, `reimported`, `git_not_available`, `reimport_main_not_visible`, `unknown:workflow_check_<status>`, `failed:<msg>`|

-----

## GitHub Enterprise Server

Add `--api-base https://HOST/api/v3 --web-base https://HOST` (or set `GITHUB_API_BASE` / `GITHUB_WEB_BASE`) to every command. Outbound access is required from the runner to `github.com` (`--import-repo`), `raw.githubusercontent.com` (`--update-veracode-yml` without `FILE`), and `api.veracode.com` / `api.veracode.eu` (or `VERACODE_API_BASE`).

-----

## Troubleshooting

|Symptom|Fix|
|---|---|
|`ERROR: Set GITHUB_TOKEN environment variable.`|Export your classic PAT, or point `--token-env` at the variable holding it.|
|`GitHub token is invalid or expired` / `lacks required permissions`|Check [token scopes](#github-token) (`admin:org`, `repo`, `workflow`, `read:enterprise`) and SAML SSO authorization per org.|
|`--set-secrets requires pynacl`|`pip install pynacl`|
|`--set-secrets requires VERACODE_SA_API_ID and VERACODE_SA_API_KEY`|Export the shared service account pair, or pass `--provision-service-accounts --sa-email-template "..."`.|
|`--provision-service-accounts requires ...`|Pass `--set-secrets`, a `--set-teams-*` flag, and `--sa-email-template`.|
|`Failed to generate API credentials` / `Generated credentials failed smoke test`|Verify `VERACODE_API_ID`/`KEY` has Administrator or Admin API role, check role names (`GET /api/authn/v2/roles`), and test on 1 pilot org first.|
|`--link-teams-to-workspaces requires a teams mode`|Add a `--set-teams-*` flag.|
|No teams created although `--create-teams` was set|Add a `--set-teams-*` flag; without one `--create-teams` is ignored.|
|Discovery completeness warning|Review `out/orgs.txt` and pass a reviewed copy via `--orgs-file` (check SAML SSO authorization).|
|`workspace_not_found`|Run `--set-secrets` (without `--skip-agent-token`) first, or create a workspace named after the org.|
|`409 conflict after retry` / `protected branch`|Branch protection on `veracode/main` blocks direct pushes; relax the rule or apply via PR.|
|Scans fail with team/permission error|Ensure the Veracode team exists (`--create-teams`) and the org's service account is in that team (or has `noteamrestrictionapi` if shared).|
|IaC scan fails: `Veracode CLI ... Version 2.55.0 or later is required`|Check runner outbound access to `tools.veracode.com`.|
|Team cannot see IaC results|Confirm the team is assigned to the profile and users belong to the team; check **Container & IaC Analysis**.|

-----

## Security Notes

- Default mode is read-only (`--dry-run`); changes require `--apply` and typed `yes` (or `--yes`, or matching `--continue`).
- Admin Veracode credentials (`VERACODE_API_ID`/`KEY`) are never stored in GitHub.
- Service account credentials (from env vars or `--provision-service-accounts`) are encrypted in memory with each org's Actions public key (libsodium sealed box) and never written to disk or reports.
- Per-org service accounts are scoped strictly to their org's Veracode team (least privilege) and smoke-tested before overwriting GitHub secrets.
- All credentials come from environment variables.

For issues, include `out/audit_report_<timestamp>.json`, the platform (`GitHub.com`, GHEC, or GHES), and the command used.
