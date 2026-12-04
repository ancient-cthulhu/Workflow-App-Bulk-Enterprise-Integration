# Veracode Bulk GitHub Workflow Integration

`script.py` rolls out the [Veracode GitHub Workflow Integration](https://github.com/veracode/github-actions-integration) across many GitHub organizations. For each org it can create the `veracode` repo, assign Veracode teams to scan results, create Veracode teams, set Actions secrets and SCA workspaces, and link teams to workspaces. Every action is idempotent and logged to an audit report. The script resumes after interruption and can run orgs in parallel.

Step-by-step guides: [enterprise onboarding](onboarding-guide/enterprise-onboarding-guide.md) (`--enterprise`) and [per-org onboarding](onboarding-guide/per-org-onboarding-guide.md) (`--orgs-file`).

> Community tool, not officially supported by Veracode. Not supported in the Veracode US Federal Region.

-----

## Requirements

|Requirement|Needed for|
|---|---|
|Python 3.9+|Always|
|`pip install requests`|Always|
|`pip install PyYAML`|Always (edited workflows and `veracode.yml` are parsed before they are written)|
|`pip install veracode-api-signing`|`--create-teams`, `--set-secrets`, `--link-teams-to-workspaces`|
|`pip install pynacl`|`--set-secrets` (checked at startup)|
|`pip install "PyJWT[crypto]>=2.15.1"`|GitHub App auth (`GITHUB_APP_ID` / `GITHUB_APP_PRIVATE_KEY`)|
|`git` (>= 2.31) on `PATH`|`--import-repo`, and `--fix-repos` when it re-imports a broken repo|
|`veracode.yml` next to `script.py`|`--import-repo` (onboarding config; without it the repo is imported but the file is skipped) and `--fix-repos`|
|GitHub org owner rights|Installing the workflow app, org secrets, Actions policy|
|Veracode Administrator account|Veracode API flags (see [Credentials](#credentials))|

```bash
pip install requests PyYAML veracode-api-signing pynacl "PyJWT[crypto]>=2.15.1"
# or: pip install -r requirements.txt
```

-----

## Quick Start

1. Run a dry run (read-only). It writes `out/orgs.txt`, `out/teams_map.csv` and the CSV reports.

   ```bash
   export GITHUB_TOKEN="..."
   python script.py --enterprise YOUR-ENTERPRISE
   ```

2. If teams are not simply the org names, fill in the `teams` column of `out/teams_map.csv`.

3. Apply. The script prints a summary and waits for you to type `yes`.

   ```bash
   export VERACODE_API_ID="admin_api_id"          # human Administrator account
   export VERACODE_API_KEY="admin_api_key"
   export VERACODE_SA_API_ID="service_account_api_id"
   export VERACODE_SA_API_KEY="service_account_api_key"

   python script.py --apply --enterprise YOUR-ENTERPRISE \
     --import-repo \
     --set-teams-file out/teams_map.csv \
     --create-teams \
     --set-secrets \
     --link-teams-to-workspaces
   ```

4. Install `veracode-workflow-app` in each org: with an enterprise-installed GitHub App, pass `--install-app` in Step 3 to install it automatically. With a PAT, use `out/manual_install_links.csv` (PATs cannot install third-party apps).

5. Re-run the dry run to confirm. If the apply was interrupted, re-run the same command with `--continue`.

-----

## What Runs Per Org

1. **`--import-repo`**: creates the private `veracode` repo, mirror-imports `github.com/veracode/github-actions-integration`, sets `main` as the default branch as soon as it is visible, and adds the onboarding `veracode.yml`.
2. **`--create-teams`**: creates the Veracode team if it does not exist.
3. **`--set-teams-*`**: writes `teams:` into the policy and sandbox scan workflows and converts the IaC/Secrets workflow to the Veracode CLI with RBAC.
4. **`--set-secrets`**: creates or reuses the org's SCA workspace and agent, regenerates the agent token, and sets the `VERACODE_API_ID`, `VERACODE_API_KEY` and `VERACODE_AGENT_TOKEN` org secrets.
5. **`--link-teams-to-workspaces`**: adds the team to the org's SCA workspace.
6. **`--install-app`** *(GitHub App mode)*: installs `veracode-workflow-app` on orgs missing it (with `repository_selection: all`) via the GitHub Enterprise Apps API.
7. **Always**: checks whether the app is installed and whether the Actions policy allows the required actions.

An import that finished after a timeout is detected on the next run (no `default-veracode.yml` yet), and the missing post-import steps run then.

-----

## Credentials

|Variable|Used for|Account|
|---|---|---|
|`GITHUB_APP_ID` / `GITHUB_APP_PRIVATE_KEY`|All GitHub calls, with a token minted per org|GitHub App, see [GitHub App](#github-app)|
|`GITHUB_TOKEN`|Fallback when the App variables are not set. Use `--token-env NAME` to read another variable.|Classic PAT, see [GitHub token](#github-token)|
|`VERACODE_API_ID` / `VERACODE_API_KEY`|Script calls to Veracode APIs: teams, workspaces, agent tokens, links. Never stored in GitHub.|**Human user** with the **Administrator** role|
|`VERACODE_SA_API_ID` / `VERACODE_SA_API_KEY`|Stored as `VERACODE_API_ID` / `VERACODE_API_KEY` org secrets and used by workflows at scan time|API service account|

|Flag|Admin `VERACODE_API_*`|Service account `VERACODE_SA_API_*`|
|---|---|---|
|`--create-teams`|Required|-|
|`--set-secrets`|Required|Required|
|`--link-teams-to-workspaces`|Required|-|
|Everything else|-|-|

Missing required variables stop the run at startup. Credentials are also validated against GitHub and Veracode before any org is processed.

The admin pair must be a human Administrator account: SCA workspace and agent-token operations require it. The Identity API (`--create-teams`) alone would also accept an API service account with the Admin API role.

-----

## GitHub App

```bash
export GITHUB_APP_ID=123456
export GITHUB_APP_PRIVATE_KEY="$(cat app.private-key.pem)"
```

`GITHUB_APP_PRIVATE_KEY` takes the PEM text, the PEM on one line with `\n`, or a path to the `.pem` file. The script signs a JWT, looks up each org's installation (`GET /orgs/{org}/installation`), mints a 1-hour installation token per org and caches it, renewing 10 minutes before expiry. Orgs where the App is not installed (or suspended) are reported and skipped; the run continues. Needs `pip install "PyJWT[crypto]>=2.15.1"`. Without `--orgs-file` or `--enterprise`, every org the App is installed on is processed. An org without the App gets a `github_app_auth` entry in the report and is retried by `--continue`. Install the App on **All repositories** so it can reach the `veracode` repo it creates.

When the App is owned by and installed on your **GitHub Enterprise** account with **Enterprise organization installations**, it also mints an enterprise installation token (`GET /enterprises/{enterprise}/installation`) to support `--enterprise` org discovery (`GET /enterprises/{enterprise}/apps/installable_organizations`) and automatic installation of `veracode-workflow-app` via `--install-app` (`POST /enterprises/{enterprise}/apps/organizations/{org}/installations`). If `--enterprise` is omitted with `--install-app`, the script auto-detects the enterprise from the App's enterprise installation. For standalone `--apply --install-app` runs (no other org-scoped apply flags), orgs do not need the rollout App installed individually.

|Permission|Access|Needed for|
|---|---|---|
|Administration (repository)|Read and write|create the `veracode` repo, set its default branch|
|Contents|Read and write|`veracode.yml`, repo contents, mirror push|
|Workflows|Read and write|`.github/workflows/*` (teams, IaC RBAC, import, `--fix-repos`)|
|Administration (organization)|Read|Workflow App installation check, Actions policy|
|Secrets (organization)|Read and write|`--set-secrets` (read for the status check)|
|Enterprise organization installations (enterprise)|Read and write|`--install-app` (read for `--enterprise` discovery)|

Startup validation checks these against the App's configured permissions and warns about gaps.

-----

## GitHub Token

Fallback when the App variables are not set. Use a **classic personal access token**. The token's user must be an **owner** of each org.

|Scope|Needed for|Endpoints|
|---|---|---|
|`admin:org`|Always (includes `read:org`): secrets, Actions policy, app installation check, org details|`/orgs/{org}/actions/secrets/*`, `/orgs/{org}/actions/permissions*`, `/orgs/{org}/installations`, `/orgs/{org}`|
|`repo`|Always: read and create the `veracode` repo, write `veracode.yml`, set default branch, mirror push|`/orgs/{org}/repos`, `/repos/{org}/veracode/*`|
|`workflow`|Apply runs: writing `.github/workflows/*` (teams, IaC RBAC, import, `--fix-repos`). GitHub rejects the mirror push of workflow files without it.|`/repos/{org}/veracode/contents/.github/workflows/*`|
|`read:enterprise`|`--enterprise` discovery|GraphQL `enterprise { organizations }`|

If orgs enforce SAML SSO, authorize the token for each one (`Settings > Developer settings > Personal access tokens > Configure SSO`). Unauthorized orgs are hidden from discovery and reported in the [completeness check](#discovery).

At startup the script validates credentials before touching any org: the GitHub token (and warns about any scope above that the chosen flags need but the classic PAT lacks), `VERACODE_API_ID`/`KEY`, `VERACODE_SA_API_ID`/`KEY` with `--set-secrets` (invalid ones abort the run instead of being written into every org), and, with `--create-teams`, that the Veracode account can list teams (Administrator role).

-----

## Command-Line Reference

### Modes

|Flag|Behavior|
|---|---|
|`--dry-run` *(default)*|Read-only. Reports state and writes the output files.|
|`--apply`|Makes changes for the action flags given. Asks for `yes` unless `--yes` is set or `--continue` resumes from a matching checkpoint.|

### Action flags (need `--apply`, except `--fix-repos`)

|Flag|Description|
|---|---|
|`--import-repo`|Create and import the `veracode` repo. See [What Runs Per Org](#what-runs-per-org).|
|`--install-app`|Install `veracode-workflow-app` (`repository_selection: all`) on orgs missing it via the GitHub Enterprise Apps API. Requires an enterprise-installed GitHub App (`GITHUB_APP_ID` / `GITHUB_APP_PRIVATE_KEY`) with `Enterprise organization installations: write`.|
|`--app-client-id CLIENT_ID`|Override the target app `client_id` for `--install-app` (default: auto-resolved from `GET /apps/veracode-workflow-app`).|
|`--set-teams-auto`|Team = org name.|
|`--set-teams-file FILE`|Team from `teams_map.csv`; blank rows get no team.|
|`--set-teams-hybrid FILE`|Team from `teams_map.csv`; blank rows fall back to the org name.|
|`--team-prefix PREFIX`|Prepend `PREFIX` to every resolved team (`gh-` + `acme-dev` = `gh-acme-dev`). Orgs without a team are not affected.|
|`--skip-iac-rbac`|Leave the IaC/Secrets workflow unchanged. See [IaC/Secrets RBAC](#iacsecrets-rbac).|
|`--create-teams`|Create the resolved team on the Veracode platform. **Ignored without a `--set-teams-*` flag.**|
|`--set-secrets`|Set the three org secrets. Always overwrites them and regenerates the SCA agent token (`token:regenerate`), which invalidates the old one. The org's Actions public key is fetched first; if that fails the token is **not** rotated and the org is reported as an error.|
|`--link-teams-to-workspaces`|Add the resolved team to the org's SCA workspace. **Rejected at startup without a `--set-teams-*` flag.**|
|`--update-veracode-yml [FILE]`|Push `veracode.yml` to every org, after backing up the current one as `default-veracode.yml`. Without `FILE`, fetches it from `raw.githubusercontent.com` (upstream integration repo) at `--upstream-ref`.|
|`--upstream-ref REF`|Upstream tag/branch for `--update-veracode-yml` without `FILE`. Default: latest release tag; `main` allowed.|
|`--fix-repos`|Audit (dry run) or repair (apply) already-imported repos. See [Fix Existing Repos](#fix-existing-repos).|

### Configuration flags

|Flag|Default|Description|
|---|---|---|
|`--enterprise SLUG`|-|Discover orgs from the enterprise (GraphQL in PAT mode; `/enterprises/{enterprise}/apps/installable_organizations` in GitHub App mode). Also selects the enterprise for `--install-app` (auto-detected if omitted).|
|`--orgs-file FILE`|-|One org per line, `#` comments allowed. Alone: the org list. With `--enterprise`: a filter.|
|`--api-base URL`|`$GITHUB_API_BASE` or `https://api.github.com`|GHES: `https://HOST/api/v3`|
|`--web-base URL`|`$GITHUB_WEB_BASE` or `https://github.com`|GHES: `https://HOST` (used for install links)|
|`--token-env NAME`|`GITHUB_TOKEN`|Environment variable that holds the PAT.|
|`--out DIR`|`out`|Output directory.|
|`--skip-to ORG`|-|Start at this org. Warns and processes all orgs if not found.|
|`--continue`|-|Resume from `out/checkpoint.json` written by a run with the same mode and action flags: skip completed orgs, retry failed ones, skip the confirmation prompt. See [Checkpoint and resume](#large-deployments).|
|`--yes`|-|Skip the `--apply` confirmation prompt (unattended runs).|
|`--workers N`|`1`|Parallel orgs. Must be >= 1; above 10 prints a warning. See [Large Deployments](#large-deployments).|
|`--secret-visibility {selected,private,all}`|`selected`|Which repos can read the secrets set by `--set-secrets`. `selected`: only the org's `veracode` repo (falls back to `private`, with a warning, if its id can't be read). `private`: private and internal repos. `all`: every repo, including public ones.|

**Mutually exclusive:**
- `--dry-run` and `--apply`
- `--set-teams-auto`, `--set-teams-file` and `--set-teams-hybrid`
- `--fix-repos` and `--import-repo`

-----

## Teams

The resolved team value (mode, then `--team-prefix`) is used for workflow injection, `--create-teams` and `--link-teams-to-workspaces`.

**`teams_map.csv`:**
- Columns are `org,teams`.
- The dry run only creates the file **if it does not exist**, so your edits are never overwritten. Delete it to regenerate it after the org list changes.
- It is a lookup table, not a scope filter: only orgs in the current run are processed.

```csv
org,teams
acme-dev,acme-developers
acme-ops,
```

**Workflow injection:**
- Writes `teams: "<value>"` into the `veracode/uploadandscan-action` step of `veracode-policy-scan.yml` and `veracode-sandbox-scan.yml`.
- Existing values are **updated** to the resolved value on every apply.
- Skipped for orgs with no resolved value (a blank row in file mode).

**Comma-separated values:** workflow injection and IaC RBAC pass all names through. `--create-teams` and `--link-teams-to-workspaces` treat the whole value as **one** team name. Use a single team per org if you use those flags.

### Platform Team Creation (`--create-teams`)

Searches `/api/authn/v2/teams` for an exact name match and creates the team if missing. Result: `created`, `already_exists` or `error`. Run it in the same apply as the `--set-teams-*` flag so the team exists before scans reference it.

### Link Teams to Workspaces (`--link-teams-to-workspaces`)

Grants the team visibility into the org's agent-based SCA workspace results. This is the API equivalent of **Manage Workspace > Teams > Add Teams**.

- Finds the workspace by **org name** and the team by the **resolved team value**. With `--team-prefix`, the team (`gh-acme-dev`) and the workspace (`acme-dev`) have different names, which is expected.
- Creates neither. A missing workspace is reported as `workspace_not_found` (run `--set-secrets` first); a missing team as `team_not_found`.
- In the same run as `--set-secrets`, it reuses the captured workspace ID without an extra lookup; the SCA team ID is resolved by name via `/srcclr/v3/teams` (with automatic retry when `--create-teams` ran in the same run).
- Summary line: `Team<->Workspace: 142 linked, 11 already linked, 3 failed (of 156 orgs)`.

### IaC/Secrets RBAC

With a `--set-teams-*` flag, the script replaces the `veracode/container_iac_secrets_scanning` step in `veracode-iac-secrets-scan.yml` with a Veracode CLI step, so IaC/secrets results are linked to the app profile and its teams instead of being visible only to Security Leads:

```bash
veracode scan ... --app-name "<profile_name, default org/repo>" --create-app --teams "<resolved teams>"
```

- Policy, build-break settings and the results artifact behave as before. The step needs CLI 2.55.0+, installed from `tools.veracode.com` on each run.
- Re-runs only update `VERACODE_TEAMS` in the step (a trailing `# comment` on that line is kept). Use `--skip-iac-rbac` to leave the workflow untouched.
- The step is named `Run Veracode IaC/Secrets Scanning (team RBAC)` (id `veracode_iac_scan`, marker comment `# veracode-iac-rbac`) so Workflow-App-Upstream-Sync sees it as a customised step rather than upstream's. Files converted by older versions (step without the suffix) are recognised as already converted.
- The file's line endings (LF or CRLF) are preserved.
- The org's service account must be a member of the teams it assigns. Results appear under **Container & IaC Analysis**.

-----

## veracode.yml

`--import-repo` (and `--fix-repos` without `--update-veracode-yml`) pushes the `veracode.yml` next to the script. Build gating per section in that file:

|Section|`break_build_policy_findings`|`break_build_invalid_policy`|`break_build_on_error`|
|---|---|---|---|
|`veracode_static_scan` (policy `Veracode Recommended Medium + SCA`)|`false`|`false`|`false`|
|`veracode_sca_scan`|-|-|**`true`**|
|`veracode_iac_secrets_scan`|**`true`**|-|`false`|

> IaC policy findings and SCA scan errors **do break builds** with this file. Edit it before `--import-repo` if onboarding should not gate at all.

To change the configuration across all orgs later (policy, triggers, enable static gating):

```bash
# Upstream veracode.yml from the latest release tag (from raw.githubusercontent.com)
python script.py --apply --enterprise YOUR-ENTERPRISE --update-veracode-yml

# Upstream veracode.yml from a specific tag, or from the unreleased main branch
python script.py --apply --enterprise YOUR-ENTERPRISE --update-veracode-yml --upstream-ref v1.2.3
python script.py --apply --enterprise YOUR-ENTERPRISE --update-veracode-yml --upstream-ref main

# Custom file
python script.py --apply --enterprise YOUR-ENTERPRISE --update-veracode-yml /path/to/veracode.yml
```

Without `FILE`, the file is fetched from the latest release of `veracode/github-actions-integration` (`GET /repos/veracode/github-actions-integration/releases/latest`), not from `main`, so an unreleased upstream change is never pushed to every org by accident. If the release cannot be looked up, the run stops; pass `--upstream-ref`. `--import-repo` still mirrors the whole upstream repository (its `main` is upstream's `main`); `--upstream-ref` does not pin the import.

The current file is kept as `default-veracode.yml`. Orgs without an imported repo are skipped and counted in the summary.

-----

## Fix Existing Repos

`--fix-repos` covers already-imported repos only. Use `--import-repo` for orgs whose `veracode` repo is missing or empty.

|Check|Repair (with `--apply`)|
|---|---|
|Default branch|Sets `main`.|
|`veracode.yml`|Adds it if missing (from `--update-veracode-yml` if given, otherwise the local `veracode.yml`). With `--update-veracode-yml`, also replaces an existing file (backup in `default-veracode.yml`).|
|Teams (with a `--set-teams-*` flag)|Injects/updates `teams:` and converts the IaC workflow (unless `--skip-iac-rbac`).|
|Broken import (no `main`, or both policy and sandbox workflows return `404` on `main`)|Re-imports from upstream (needs `git`) by pushing upstream `main` only, without force, then runs the checks above. Other branches and tags are never touched. If the existing `main` has diverged the push is rejected and reported as `failed:Push rejected ...`; nothing is overwritten. Any other status (`403`, `5xx`) is reported as `unknown:workflow_check_<status>` and no re-import is attempted.|

```bash
python script.py --dry-run --fix-repos --enterprise YOUR-ENTERPRISE    # audit
python script.py --apply --fix-repos --enterprise YOUR-ENTERPRISE \
  --set-teams-auto --update-veracode-yml /path/to/veracode.yml       # repair
```

-----

## Discovery

The org list is resolved in this order:
1. **`--enterprise`**: GraphQL, filtered by `--orgs-file` if given.
2. **`--orgs-file`**: used as the org list.
3. **Neither**: `/user/orgs` (all orgs the token can see).

**GraphQL timeouts** (GitHub returns `502`/`504` after 10 s):
- A timed-out page is retried from the same cursor with the page size halved (100, 50, 25, 12, 6, 5).
- After 8 consecutive failures the run stops with an explicit error.
- Orgs hidden from the token are skipped with a warning.
- On GHES the endpoint `https://HOST/api/graphql` is derived from `--api-base`.

**Completeness check:** the script compares the orgs it received with the enterprise's `totalCount`. A match prints `[OK] Discovery verified complete: N orgs == totalCount N`. Otherwise it warns and continues. Possible causes:
- `totalCount` missing or changed during the run
- visible + hidden orgs not equal to `totalCount`
- duplicate orgs
- orgs hidden by SAML SSO

Before an apply, review `out/orgs.txt` and pass it with `--orgs-file` (without `--enterprise`) if the warning appears.

-----

## Actions Allowlist Check

On every run the script reads `/orgs/{org}/actions/permissions` and warns (never blocks) when the required actions are not allowed:

|Org policy|Result|
|---|---|
|`all`|OK|
|`local_only`|Flagged: Veracode actions are blocked.|
|`selected`|Each required action is matched against `patterns_allowed` the way GitHub does: case-insensitive, with `owner/*`, `owner/repo`, `owner/repo@*` and `owner/repo@ref` entries all accepted. `actions/*` passes when `github_owned_allowed` is true.|
|Actions disabled (`enabled_repositories: none`)|Flagged as `actions_disabled`.|
|Actions enabled for selected repos only|Flagged as `repo_not_enabled` unless the `veracode` repo is in `/orgs/{org}/actions/permissions/repositories`.|

Flagged orgs go to `actions_allowlist_issues.csv`. Without `admin:org` the status is `no_permission`. Fix in `Settings > Actions > General`.

-----

## Large Deployments

```bash
python script.py --apply --enterprise YOUR-ENTERPRISE \
  --import-repo --set-teams-auto --create-teams --set-secrets \
  --link-teams-to-workspaces --workers 5

# After an interruption: same command plus --continue
```

**Checkpoint and resume:**
- `out/checkpoint.json` is written atomically (temp file + rename) after each org. It records the mode (`apply`/`dry-run`), the action flags, the orgs that `completed` and the orgs that `failed` (any step errored or failed, or the org raised).
- `--continue` skips completed orgs (including from parallel runs), retries failed orgs, and restarts an interrupted org from the beginning. Progress from every earlier resumed run is kept.
- A checkpoint is only used when it was written with the same mode and action flags. A dry-run checkpoint never marks orgs as done for `--apply` (and vice versa); a mismatching checkpoint is ignored with a message and the run starts from the beginning.
- `--continue` skips the confirmation prompt only when it actually resumes from a matching checkpoint. Use `--yes` for unattended runs.
- `--skip-to ORG` starts at an org without a checkpoint.

**Exit codes:**

|Code|Meaning|
|---|---|
|`0`|Every org processed without a failed step.|
|`1`|Usage, configuration or credential error (nothing processed).|
|`2`|Org discovery failed.|
|`3`|At least one step failed (failure counters in the summary, e.g. teams/veracode.yml/secrets/team creation/link/default branch/re-import, or `--import-repo` could not import a repo) or an org raised an unexpected error. The report and CSVs are still written; `--continue` retries the failed orgs.|
|`130`|Interrupted (Ctrl+C). The report is finalized and the checkpoint kept; re-run with `--continue`.|

**Workers:**

|Workers|Use|
|---|---|
|`1`|Default, sequential, easiest logs.|
|`3`|Safe start.|
|`5`|Large enterprises (100+ orgs). More workers mostly wait on the shared write budget.|
|`10`|Practical maximum.|

**Rate limits:** the binding limit is GitHub's content-creation budget. A full apply averages about 6-7 writes per org, about 70 orgs/hour at any worker count. A global limiter shared by all workers keeps every window below GitHub's limits:

|Window|GitHub limit|Script target|
|---|---|---|
|Primary requests|5,000/hour|4,000/hour|
|Content-creating writes|80/min, 500/hour|60/min, 400/hour|
|REST secondary points|900/min|720/min|
|GraphQL secondary points|2,000/min|1,600/min|
|Concurrent requests|100|50|
|Veracode REST|500/min per IP|200/min|

Veracode calls (`api.veracode.com` or `api.veracode.eu`, auto-detected from the API ID prefix, or overridden via `VERACODE_API_BASE`) do not count against the GitHub budget. With several workers, log lines arrive out of order. The `[N/TOTAL]` prefix shows the submission order, and the report has one entry per org.

-----

## Output Files

All files are written to `--out` (default `out/`). In the CSV files, any cell that starts with `=`, `+`, `-`, `@`, a tab or a carriage return is prefixed with `'` so spreadsheet apps show it as text instead of running it as a formula.

|File|Content|
|---|---|
|`orgs.txt`|Discovered orgs. Rewritten on dry runs; on apply only if missing.|
|`teams_map.csv`|`org,teams` template. Only created if missing.|
|`audit_report_<timestamp>.json`|Per-org results (see below).|
|`missing_veracode_repo.csv`|Orgs without the `veracode` repo.|
|`missing_workflow_app.csv`|Orgs without the workflow app.|
|`manual_install_links.csv`|App install URL per org that needs it.|
|`actions_allowlist_issues.csv`|Orgs whose Actions policy blocks required actions, with the missing patterns.|
|`checkpoint.json`|Resume state for `--continue`.|

The audit report is written as JSON Lines during the run (crash-safe) and converted to a JSON array at the end. Example entry:

```json
{
  "org": "acme-dev",
  "veracode_repo": {"present": true, "status": "repo_created_and_imported", "import_method": "git_cli_auto",
                    "default_branch_action": "set_to_main", "veracode_yml_injected": "created"},
  "veracode_team_platform": {"team_name": "gh-acme-dev", "team_id": "7336556f-...", "action": "created"},
  "teams_injection": {"success": true, "action": "teams_updated_3_files", "value": "gh-acme-dev",
                      "files": {"veracode-sandbox-scan.yml": "teams_updated", "veracode-policy-scan.yml": "teams_updated",
                                "veracode-iac-secrets-scan.yml": "converted"}},
  "workflow_app": {"installed": true, "status": "already_installed", "installation_id": 12345678},
  "actions_allowlist": {"status": "selected_missing", "missing": ["veracode/veracode-sca@*"],
                        "detail": "1 required action(s) not allowlisted"},
  "veracode_yml_update": {"success": true, "action": "updated_with_backup"},
  "secrets": {"status": "set", "results": {"VERACODE_API_ID": "set", "VERACODE_API_KEY": "set", "VERACODE_AGENT_TOKEN": "set"}},
  "veracode_team_workspace_link": {"workspace": "acme-dev", "team_name": "gh-acme-dev", "action": "linked"}
}
```

|Field|Values|
|---|---|
|`veracode_repo.status`|`repo_exists`, `repo_exists_post_import_incomplete` (self-healed this run), `repo_created_and_imported`, `repo_created_import_incomplete` (`main` not visible yet), `repo_created_manual_import_required`, `missing`|
|`workflow_app.status`|`already_installed`, `installed` (newly installed via `--install-app`), `missing`, `suspended`, `install_failed:<status>`, `error`|
|`veracode_repo.default_branch_action`|`already_main`, `set_to_main`, `branch_not_found`, `failed`|
|`teams_injection.action`|`teams_updated_<N>_files`, `teams_already_current`, `no_workflow_files_found`, `repo_not_ready`, `error:<msg>`|
|`teams_injection.files.<file>`|`converted` (IaC only), `teams_updated`, `already_current`, `action_step_not_found`, `uploadandscan_step_not_found`, `unrecognized_teams_value` (existing `teams:` is not a string or list; left alone), `invalid_yaml` (the edit would not parse or would change other keys; nothing written), `not_found`, `failed:<status>`, `error:<msg>`|
|`veracode_team_platform.action`|`created`, `already_exists`, `error`|
|`veracode_team_workspace_link.action`|`linked`, `already_linked`, `workspace_not_found`, `team_not_found`, `error`|
|`veracode_yml_update.action`|`updated_with_backup` (customer original kept in `default-veracode.yml`, written only if it does not exist yet), `already_current` (no write), `created`, `repo_not_found`, `repo_empty`, `backup_failed:<status>` (backup could not be written; `veracode.yml` left unchanged), `invalid_yaml` (template is not a YAML mapping; nothing written), `put_failed:<status>`|
|`actions_allowlist.status`|`all_allowed`, `selected_ok`, `local_only`, `selected_missing`, `actions_disabled`, `repo_not_enabled`, `no_permission`, `error`|
|`secrets.status` (dry run)|`all_exist`, `all_missing`, `partial`, `no_permission`|
|`fix_repos.reimport_action`|`not_needed`, `would_reimport`, `reimported`, `git_not_available`, `reimport_main_not_visible`, `unknown:workflow_check_<status>`, `failed:<msg>`|

-----

## GitHub Enterprise Server

```bash
python script.py --apply --enterprise your-enterprise-slug \
  --api-base https://github.company.com/api/v3 \
  --web-base https://github.company.com \
  --import-repo --set-teams-file out/teams_map.csv --create-teams \
  --set-secrets --link-teams-to-workspaces
```

**Outbound access needed from the machine running the script:**
- `github.com` for `--import-repo`, which clones the upstream template. Without it, mirror the template internally or create the repos manually.
- `raw.githubusercontent.com` for `--update-veracode-yml` without `FILE`.
- `api.veracode.com` (or `api.veracode.eu` for EU credentials, or `VERACODE_API_BASE` if overridden) for `--create-teams`, `--set-secrets` and `--link-teams-to-workspaces`.

-----

## Troubleshooting

|Symptom|Fix|
|---|---|
|`ERROR: Set GITHUB_TOKEN environment variable.`|Export the token, or point `--token-env` at the variable that holds it.|
|`GitHub token is invalid or expired` / `lacks required permissions`|Check the [token scopes](#github-token) and SSO authorization.|
|`--set-secrets requires pynacl`|`pip install pynacl`|
|`--set-secrets requires VERACODE_SA_API_ID and VERACODE_SA_API_KEY`|Export the service account pair.|
|`--link-teams-to-workspaces requires a teams mode`|Add a `--set-teams-*` flag.|
|No teams created although `--create-teams` was set|Add a `--set-teams-*` flag; without one `--create-teams` is ignored.|
|Discovery completeness warning|Review `out/orgs.txt` and run with `--orgs-file`.|
|`workspace_not_found`|Run `--set-secrets` first, or create the workspace (named after the org).|
|`409 conflict after retry` / `protected branch`|A branch protection rule on `veracode/main` blocks direct pushes. Apply the change through a PR or relax the rule.|
|`action_step_not_found` for the IaC workflow|The workflow was customized. Convert it manually or re-import with `--fix-repos`.|
|`reimport_action` is `failed:Push rejected ...`|`veracode/main` has diverged from upstream. `--fix-repos` never force-pushes; reset `main` manually (or delete and re-create the repo with `--import-repo`) if you really want the upstream content.|
|`reimport_action` is `unknown:workflow_check_<status>`|GitHub returned an error instead of `200`/`404` for the workflow files. Re-run later; check token scopes if it is `403`.|
|IaC scan fails: `Veracode CLI ... Version 2.55.0 or later is required`|The runner got an old CLI. Check runner access to `tools.veracode.com`.|
|Team cannot see IaC results|Check the team is assigned to the profile and the user is in the team. Results are under **Container & IaC Analysis**.|

-----

## Security Notes

- Default mode is read-only. Every change needs `--apply` and a typed `yes` (or `--yes`, or `--continue` resuming a matching apply checkpoint).
- Admin Veracode credentials are only used for API calls and never stored in GitHub.
- Service account credentials are encrypted with the org's Actions public key (libsodium sealed box) before being written as secrets.
- Agent tokens are unique per org and regenerated on each `--set-secrets` run.
- Linking a team to a workspace grants that team read access to the workspace's SCA results. No credentials are written.
- All credentials come from environment variables.

For issues, include `out/audit_report_<timestamp>.json`, the platform (GitHub.com, GHEC or GHES) and the command used.
