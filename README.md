# Veracode Bulk GitHub Workflow Integration

Rolls out and maintains the [Veracode GitHub Workflow Integration](https://github.com/veracode/github-actions-integration) across GitHub organizations, in one idempotent, resumable pass per org.

> Community tool, not officially supported by Veracode. Not supported in the Veracode US Federal Region.

## Overview

For each org it can:

- **Install the apps:** self-install your rollout GitHub App and install `veracode-workflow-app` through the Enterprise Apps API.
- **Create the `veracode` repo:** import the integration's workflows and add your `veracode.yml`.
- **Unblock Actions:** fix `selected` Actions allowlists so the Veracode actions can run.
- **Assign Veracode teams:** create the team on Veracode, write it into the scan workflows, and switch the IaC/Secrets scan to a CLI step that files results under the team.
- **Set credentials:** provision and rotate a team-scoped Veracode API service account per org, set the org Actions secrets and the SCA workspace and agent token, and link the team to the workspace.
- **Repair and update:** fix the default branch, missing files and `veracode.yml` in orgs onboarded earlier.

Nothing is written without `--apply` (the guided run adds it after you confirm). The dry run lists every change line by line, `--apply --plan` makes exactly those changes, and teams and runner settings an org already has are kept.

|Scenario|Start with|Auth|Automation|
|---|---|---|---|
|Roll out across a GitHub Enterprise|[Enterprise Onboarding Guide](onboarding-guide/enterprise-onboarding-guide.md) ([PAT version](onboarding-guide/pat/enterprise-onboarding-guide.md))|Enterprise GitHub App *(recommended)*, or classic PAT|App: zero-click (installs the apps, fixes `selected` allowlists, provisions and rotates per-org service accounts). PAT: the same, except `veracode-workflow-app` is installed by hand|
|Roll out to one org or a known list of orgs|[Per-Org Onboarding Guide](onboarding-guide/per-org-onboarding-guide.md) ([PAT version](onboarding-guide/pat/per-org-onboarding-guide.md))|GitHub App or classic PAT|Scoped strictly to your `orgs.txt`|
|Onboard new orgs and rotate service account keys on a schedule|[Automated Ongoing Maintenance](#automated-ongoing-maintenance)|Enterprise GitHub App, or classic PAT|Unattended GitHub Actions cron|
|Try it interactively|`python bulk_integrator.py` ([Guided Run](#guided-run))|Either|Asks for the orgs and changes, shows the dry run, applies after you confirm|

-----

## Requirements

|Requirement|Needed for|
|---|---|
|Python 3.9+|Always|
|`requests`, `PyYAML`|Always (edited workflows and `veracode.yml` are validated before writing)|
|`veracode-api-signing`|`--create-teams`, `--set-secrets`, `--provision-service-accounts`, `--link-teams-to-workspaces`|
|`pynacl`|`--set-secrets` (checked at startup)|
|`PyJWT[crypto]>=2.15.1`|GitHub App sign-in|
|`git` (>= 2.31) on `PATH`|`--import-repo`, and `--fix-repos` when it re-imports a broken repo|
|`veracode.yml` in the repo root|`--import-repo` and `--fix-repos`|
|Enterprise GitHub App *(recommended)* or classic PAT|GitHub API access ([Authentication](#authentication))|
|Veracode Administrator account|Veracode API steps ([Veracode Credentials](#veracode-credentials))|
|Outbound network access|`github.com` (`--import-repo`), `raw.githubusercontent.com` (`--update-veracode-yml` without `FILE`), `api.veracode.com` / `api.veracode.eu` (or `VERACODE_API_BASE`)|

## Installation

```bash
git clone https://github.com/ancient-cthulhu/Workflow-App-Bulk-Enterprise-Integration.git
cd Workflow-App-Bulk-Enterprise-Integration
pip install -r requirements.txt
```

Run it from the clone: `bulk_integrator.py` only starts the `bulk_integration/` package next to it, so the file on its own fails with `ModuleNotFoundError`. Module overview: [docs/development.md](docs/development.md).

-----

## Authentication

Bulk signs in to GitHub with a GitHub App when `GITHUB_APP_ID` and `GITHUB_APP_PRIVATE_KEY` are set, otherwise with the classic PAT in `GITHUB_TOKEN` (`--token-env NAME` reads another variable). App-only flags (`--install-app`, `--install-self`, `--add-app-bypass`) stop with an error on a PAT, in a dry run too. All credentials come from environment variables.

### GitHub Enterprise App Setup

Recommended. An **enterprise-owned** App needs no per-org SAML SSO authorization, uses 1-hour installation tokens minted automatically, and unlocks `--enterprise` discovery through the Enterprise Apps API, `--install-self` and `--install-app`. An App owned by a personal account or a single organization can't install apps.

Create it, grant its permissions and install it with [docs/github-app-setup.md](docs/github-app-setup.md) (permission table included), then:

```bash
export GITHUB_APP_ID=123456
export GITHUB_APP_PRIVATE_KEY=/path/to/app.private-key.pem   # or PEM text, or a one-line PEM with \n
python bulk_integrator.py --dry-run --enterprise YOUR-ENTERPRISE   # read-only check of App sign-in and discovery
```

### GitHub Token (PAT Fallback)

Used only when the App variables aren't set. A **classic personal access token** of an **owner** of every target org. It can't install GitHub Apps: install `veracode-workflow-app` from `manual_install_links.csv`.

|Scope|Needed for|Endpoints|
|---|---|---|
|`admin:org`|Always (includes `read:org`): secrets, Actions policy, app installation check, org details|`/orgs/{org}/actions/secrets/*`, `/orgs/{org}/actions/permissions*`, `/orgs/{org}/installations`, `/orgs/{org}`|
|`repo`|Always: read and create the `veracode` repo, write `veracode.yml`, set the default branch, mirror push|`/orgs/{org}/repos`, `/repos/{org}/veracode/*`|
|`workflow`|Apply runs that write `.github/workflows/*` (teams, IaC RBAC, import, `--fix-repos`). GitHub rejects the mirror push of workflow files without it.|`/repos/{org}/veracode/contents/.github/workflows/*`|
|`read:enterprise`|`--enterprise` discovery|GraphQL `enterprise { organizations }`|

If orgs enforce SAML SSO, authorize the token for each one (`Settings > Developer settings > Personal access tokens > Configure SSO`). Unauthorized orgs are hidden from discovery and reported by the [completeness check](#discovery).

### Veracode Credentials

|Variable|Used for|Account|
|---|---|---|
|`VERACODE_API_ID` / `VERACODE_API_KEY`|Veracode API calls: teams, service accounts, SCA workspaces, agent tokens, team links. Never stored in GitHub.|**Human user** with the **Administrator** role|
|`VERACODE_ADMIN_API_ID` / `VERACODE_ADMIN_API_KEY` *(optional)*|Identity API only: teams (`--create-teams`), service accounts and their keys (`--provision-service-accounts`, the dry-run service account audit). Without it those calls use `VERACODE_API_ID`/`KEY`; with it, `VERACODE_API_ID`/`KEY` is only needed for SCA (workspaces, agent tokens, `--link-teams-to-workspaces`). Use it when the human account can't manage users (for example a Security Lead), since SCA APIs don't accept API service accounts.|API service account with **Admin API**, or a human **Administrator**|
|`VERACODE_SA_API_ID` / `VERACODE_SA_API_KEY`|One shared service account, written to the `VERACODE_API_ID` / `VERACODE_API_KEY` org secrets. Not needed with `--provision-service-accounts`.|API service account with `uploadapi`, `apisubmitanyscan`, `resultsapi` **and** No Team Restrictions (`noteamrestrictionapi`), or a member of every team it assigns; otherwise scans that assign teams fail|
|`VERACODE_SA_EMAIL_TEMPLATE`|Default for `--sa-email-template` (e.g. `appsec+veracode-{org}@company.com`)|-|
|`VERACODE_SA_USERNAME_TEMPLATE`|Default username in the [guided run](#guided-run) (commands use `--sa-username-template`)|-|
|`VERACODE_API_BASE`|Veracode API URL. By default it follows the API ID's region (`api.veracode.com` or `api.veracode.eu`); US Federal credentials are refused.|-|

|Flag|Admin `VERACODE_API_*`|Shared `VERACODE_SA_API_*`|
|---|---|---|
|`--create-teams`|Required (Administrator or Admin API)|-|
|`--set-secrets` *(shared account)*|Required (unless `--skip-agent-token`)|Required|
|`--set-secrets --provision-service-accounts`|Required (human Administrator; or Admin API with `--skip-agent-token`)|-|
|`--link-teams-to-workspaces`|Required (human Administrator)|-|
|Dry-run service account audit (`--dry-run` with `--provision-service-accounts` or `--rotate-expiring-days`)|Required (Administrator or Admin API)|-|
|Everything else|-|-|

Missing variables stop the run at startup, and credentials are checked against GitHub and Veracode before any org is touched. A dry run prints `[WARNING] --apply with these flags would stop at startup: ...` for credentials the apply would need.

-----

## Quick Start

Recommended setup: an enterprise GitHub App and a Veracode service account per org.

1. **Set credentials:**

   ```bash
   export GITHUB_APP_ID="123456"
   export GITHUB_APP_PRIVATE_KEY="/path/to/app.private-key.pem"
   export VERACODE_API_ID="admin_api_id"        # human Administrator
   export VERACODE_API_KEY="admin_api_key"
   export VERACODE_SA_EMAIL_TEMPLATE="appsec+veracode-{org}@company.com"   # welcome email for each new service account
   ```

   Service accounts are named `sa-gh-{org}` unless you pass `--sa-username-template`; keep the same name on every later run ([Per-Org Service Accounts](#per-org-service-accounts---provision-service-accounts)).

2. **Easiest:** run `python bulk_integrator.py` and choose **1) Onboard orgs** ([Guided Run](#guided-run)). Steps 3-6 are the same run as commands.

3. **Discover orgs (read-only):** writes `out/orgs.txt`, `out/teams_map.csv` and audit CSVs.

   ```bash
   python bulk_integrator.py --dry-run --enterprise YOUR-ENTERPRISE --workers 5
   cp out/orgs.txt rollout-orgs.txt   # review this copy; every dry run rewrites out/orgs.txt
   ```

4. **Pilot one org:** put it in `pilot.txt`, dry-run the full command, read `pilot-dry/planned_changes.diff`, then apply exactly that plan.

   ```bash
   FLAGS="--enterprise YOUR-ENTERPRISE --install-self --import-repo --install-app --fix-actions-allowlist \
     --set-teams-auto --create-teams --set-secrets --provision-service-accounts --rotate-expiring-days 30 \
     --link-teams-to-workspaces"
   python bulk_integrator.py --dry-run --orgs-file pilot.txt $FLAGS --out pilot-dry
   python bulk_integrator.py --apply --plan pilot-dry/plan.json --orgs-file pilot.txt $FLAGS --out pilot-apply
   ```

5. **Roll out:** the same two commands with `--orgs-file rollout-orgs.txt --workers 5`. If the apply is interrupted, re-run it with `--continue`.

6. **Verify:** dry-run again; `planned_changes.csv` should list only what is left (for example orgs that failed). Open an issue titled `Veracode All Scans` in a repo to confirm the scans run end to end.

7. **New orgs later:** the same two commands with `--new-orgs-only` instead of `--orgs-file`. Only orgs without a `veracode` repo are onboarded; every other org is skipped and left as it is.

   ```bash
   python bulk_integrator.py --dry-run --new-orgs-only $FLAGS --workers 5 --out new-dry
   python bulk_integrator.py --apply --plan new-dry/plan.json --new-orgs-only $FLAGS --workers 5 --out new-apply
   ```

8. **Fix gaps in every org:** the same two commands without `--orgs-file` (the guided run's **2) Fix orgs**). Each step changes only what's missing (repo, app, Actions allowlist, teams, platform team, secrets and service account, team link), so healthy orgs get no changes and the dry run lists only the orgs that need something. A repo that exists but is broken (no `main`, workflows deleted) needs a separate [`--fix-repos`](#fix-existing-repos) run.

   ```bash
   python bulk_integrator.py --dry-run $FLAGS --workers 5 --out fix-dry
   python bulk_integrator.py --apply --plan fix-dry/plan.json $FLAGS --workers 5 --out fix-apply
   ```

> **Shared service account instead?** Leave out `--provision-service-accounts` and `--rotate-expiring-days 30`, and export `VERACODE_SA_API_ID`/`VERACODE_SA_API_KEY`.
>
> **Classic PAT instead of an App?** Leave out `--install-self` and `--install-app`, and install `veracode-workflow-app` from `out/manual_install_links.csv`.

### Before Your First `--apply`

These are the mistakes that break scans or reach further than intended:

1. **Pass `--create-teams` with `--set-teams-*`:** scans fail when a team they reference doesn't exist on Veracode.
2. **Scope the service account:** per-org accounts (`--provision-service-accounts`) are limited to their org's team; a shared account needs No Team Restrictions or membership of every team ([Veracode Credentials](#veracode-credentials)).
3. **One team per org** for `--create-teams`, `--link-teams-to-workspaces` and `--provision-service-accounts`: they treat the value as a single team name, so don't use comma-separated teams with them.
4. **Build gating:** the included `veracode.yml` breaks builds on SCA scan errors and IaC policy findings; edit it before `--import-repo` ([veracode.yml](#veracodeyml)).
5. **Actions policies:** `--fix-actions-allowlist` never changes `local_only` or `actions_disabled`; fix those in `Settings > Actions > General`.
6. **Agent token rotation:** re-running `--set-secrets` replaces `VERACODE_AGENT_TOKEN`. Pass `--skip-agent-token` to rotate only `VERACODE_API_ID`/`KEY`, or `--rotate-expiring-days 30` with `--provision-service-accounts` to leave healthy orgs alone.
7. **Human Veracode Administrator:** SCA workspaces, agent tokens and team links need one. Identity-only runs (`--create-teams`, or `--set-secrets --provision-service-accounts --skip-agent-token`) also accept an API service account with Admin API.
8. **Pilot one org first:** dry-run your full command on a one-org `pilot.txt`, read `planned_changes.diff`, and apply that plan with `--apply --plan`.

### Guided Run

Run `python bulk_integrator.py` with no options in a terminal. Export the credentials first; the run checks them before it starts.

```text
What do you want to do? Nothing changes before you review the dry run.
  1) Onboard orgs (recommended setup; you can change it next)
  2) Fix orgs (check every org and fix only what's missing)
  3) Rotate the Veracode keys in the org secrets
  4) Pick the changes myself
```

Then it asks which orgs (an `orgs.txt`, typed names, or every org the login can reach; **Onboard** adds "every org not onboarded yet", its default, which is `--new-orgs-only`) and shows a checklist with the recommended items ticked. Press Enter to keep it, or type item numbers to switch them on or off:

|Onboarding item|On by default|Flags|
|---|---|---|
|Create and import the `veracode` repo where it is missing|Yes|`--import-repo`|
|Install the Veracode Workflow App and this App through the enterprise (GitHub App login only)|Yes|`--install-app --install-self`|
|Let Veracode actions run (fix the org's Actions allowlist)|Yes|`--fix-actions-allowlist`|
|Add each org's team to the scan workflows and update the IaC step (teams already set are kept)|Yes|`--set-teams-auto` or `--set-teams-hybrid FILE`|
|Create the org's team on Veracode where it has none|Yes|`--create-teams`|
|Set the org secrets with a Veracode service account per org|Yes|`--set-secrets --provision-service-accounts`|
|Link each org's team to its SCA workspace|Yes|`--link-teams-to-workspaces`|
|Push the latest `veracode.yml` (each org's runner and build settings are kept)|No|`--update-veracode-yml`|

**Fix orgs** runs the same steps on every org; each changes only what's missing, so healthy orgs get no changes and the review lists only the orgs that need something. **Rotate** rotates each org's service account key if it is missing, expired or expires soon, and leaves the agent token and the IaC workflow alone (switch on "Also replace the SCA agent token" to rotate that too). **Pick the changes myself** shows the same checklist with nothing ticked, plus repairing the repo (`--fix-repos`) and, with a GitHub App, the bypass for Bulk's PR (`--add-app-bypass`).

Next come only the settings the ticked items need, each with a default you keep by pressing Enter:

|Setting|Default|
|---|---|
|Team for each org|The org name (or a CSV `org,teams`; orgs not in it use their name). A team already in the org's workflows is kept and used instead.|
|Org secrets|A service account per org (or one shared account from `VERACODE_SA_API_ID`/`KEY`)|
|Service account email|`VERACODE_SA_EMAIL_TEMPLATE`; asked for, and checked, when it isn't set|
|Service account username|`VERACODE_SA_USERNAME_TEMPLATE`, else `sa-gh-{org}`|
|Rotate existing keys that expire within|30 days (`all` rotates every key)|
|Enterprise slug (App installs)|The enterprise the App is installed on|
|Orgs to work on at once|4|

It then runs the dry run, lists every change per org, and applies exactly that list with `--plan` after you type the number of orgs. Each command it runs is printed first, so you can repeat it without the questions. While they run you see one progress line; their full output goes to `bulk-runs/<time>/dry-run.log` and `apply.log`, and the end shows what each org got. Colors are off when `NO_COLOR` is set.

-----

## Configuration Reference

### Modes

|Flag|Behavior|
|---|---|
|`--dry-run` *(default)*|Read-only. Makes every decision the apply would and writes `planned_changes.csv`, `planned_changes.diff` and `plan.json` ([Dry Run, Plan and Apply](#dry-run-plan-and-apply)), plus the service account expiry audit with `--provision-service-accounts` or `--rotate-expiring-days`.|
|`--apply`|Makes the changes for the action flags given. Asks for `yes` unless `--yes` is set or `--continue` resumes from a matching checkpoint.|
|`--plan PLAN_JSON`|With `--apply`: make only the changes in a dry run's `plan.json`, on the orgs it lists. Needs the dry run's flags.|
|*(no options, in a terminal)*|[Guided run](#guided-run): dry run, review, typed confirmation, then `--apply --plan`. Without a terminal (scheduled runs), no options means a read-only dry run.|

### Action Flags

All need `--apply`, except `--fix-repos` and the dry-run service account audit.

|Flag|Description|
|---|---|
|`--import-repo`|Create and import the `veracode` repo ([Repo Import](#repo-import---import-repo)).|
|`--new-orgs-only`|Process only orgs that aren't onboarded yet: no `veracode` repo, or an empty one. Orgs that have it are skipped with no changes (`new_orgs_only: skipped` in the report). With `--install-self`, orgs missing the rollout App get it first and are then checked the same way. Needs `--import-repo`.|
|`--install-self`|Install this rollout GitHub App on any org missing it (`repository_selection: all`) through the Enterprise Apps API, then process that org in the same run.|
|`--install-app`|Install `veracode-workflow-app` (`repository_selection: all`) on orgs missing it through the Enterprise Apps API. Needs an enterprise-installed GitHub App.|
|`--app-client-id CLIENT_ID`|Override the `client_id` used by `--install-app` (default: from `GET /apps/veracode-workflow-app`).|
|`--fix-actions-allowlist`|Merge missing Veracode patterns into `selected` Actions allowlists and enable `veracode` on selected-repo policies. Never weakens `local_only` or `actions_disabled`.|
|`--add-app-bypass`|When rules on the `veracode` repo's `main` stop Bulk merging its own PR, add the App to each rule's bypass list (**For pull requests only**). Only rules that apply to `veracode` alone are changed ([Protected `main`](#protected-main)).|
|`--set-teams-auto`|Team = org name.|
|`--set-teams-file FILE`|Team from `teams_map.csv`; blank rows get no team.|
|`--set-teams-hybrid FILE`|Team from `teams_map.csv`; blank rows fall back to the org name.|
|`--team-prefix PREFIX`|Prepend `PREFIX` to every resolved team (`gh-` + `acme-dev` = `gh-acme-dev`). Blank teams are unaffected.|
|`--overwrite-teams`|Replace teams already set in the scan workflows with the resolved value. Without it they are kept ([Existing teams](#existing-teams)).|
|`--skip-iac-rbac`|Leave the IaC/Secrets workflow unchanged ([IaC/Secrets RBAC](#iacsecrets-rbac)).|
|`--create-teams`|Create the resolved team on Veracode if missing.|
|`--set-secrets`|Set the `VERACODE_API_ID`, `VERACODE_API_KEY` and `VERACODE_AGENT_TOKEN` org secrets ([Org Secrets](#org-secrets---set-secrets)).|
|`--provision-service-accounts`|With `--set-secrets` and `--set-teams-*`: create or update a per-org, team-scoped Veracode API user, generate and verify fresh HMAC credentials, and write them instead of `VERACODE_SA_API_*`.|
|`--sa-email-template TEMPLATE`|Email for `--provision-service-accounts`: one address for every account, or a template with `{org}`/`{team}` (default: `VERACODE_SA_EMAIL_TEMPLATE`).|
|`--sa-username-template TEMPLATE`|Username template for `--provision-service-accounts` (default `sa-gh-{org}`; supports `{org}` and `{team}`).|
|`--sa-roles ROLES`|Comma-separated Veracode Identity API `role_name` values for provisioned accounts (default `uploadapi,apisubmitanyscan,resultsapi`).|
|`--rotate-expiring-days N`|With `--apply --provision-service-accounts`: rotate only missing, expired or expiring keys (`<= N` days left), skipping fresh orgs and existing agent tokens. With `--dry-run`: audit service accounts into `expiring_service_accounts.csv`.|
|`--skip-agent-token`|With `--set-secrets`: write only `VERACODE_API_ID` and `VERACODE_API_KEY`, skipping the SCA workspace and `VERACODE_AGENT_TOKEN`.|
|`--link-teams-to-workspaces`|Add the resolved team to the org's SCA workspace.|
|`--update-veracode-yml [FILE]`|Push `veracode.yml` to every org after backing up the current file as `default-veracode.yml`, keeping the org's own runner and build settings ([veracode.yml](#veracodeyml)). Omit `FILE` to fetch it from upstream at `--upstream-ref`.|
|`--upstream-ref REF`|Upstream tag or branch for `--update-veracode-yml` without `FILE`. Default: the latest release tag; `main` is allowed.|
|`--fix-repos`|Audit (`--dry-run`) or repair (`--apply`) repos imported earlier ([Fix Existing Repos](#fix-existing-repos)).|

**Flag rules:**
- Mutually exclusive: `--dry-run` / `--apply`; `--set-teams-auto` / `--set-teams-file` / `--set-teams-hybrid`; `--fix-repos` / `--import-repo`.
- `--create-teams` is ignored without a `--set-teams-*` flag; `--link-teams-to-workspaces` is rejected at startup without one.
- `--provision-service-accounts` needs `--set-secrets`, a `--set-teams-*` flag and an email template.
- `--rotate-expiring-days` with `--apply` needs `--provision-service-accounts`.

### Configuration Flags

|Flag|Default|Description|
|---|---|---|
|`--enterprise SLUG`|-|Discover orgs from the enterprise ([Discovery](#discovery)). Also selects the enterprise for `--install-app` / `--install-self` (auto-detected if omitted).|
|`--orgs-file FILE`|-|One org per line, `#` comments allowed. Alone: the org list. With `--enterprise`: a filter.|
|`--api-base URL`|`$GITHUB_API_BASE` or `https://api.github.com`|GHES: `https://HOST/api/v3`|
|`--web-base URL`|`$GITHUB_WEB_BASE` or `https://github.com`|GHES: `https://HOST` (used for install links)|
|`--token-env NAME`|`GITHUB_TOKEN`|Environment variable holding the PAT.|
|`--out DIR`|`out`|Output directory.|
|`--skip-to ORG`|-|Start at this org. Warns and processes all orgs if it isn't found.|
|`--continue`|-|Resume from a matching `out/checkpoint.json`: skips completed orgs, retries failed ones, skips the confirmation prompt.|
|`--yes`|-|Skip the `--apply` confirmation prompt (unattended runs).|
|`--workers N`|`1`|Orgs processed in parallel (`>= 1`; 3-5 recommended; warns above 10).|
|`--secret-visibility {selected,private,all}`|`selected`|Repos that can read the org secrets. `selected`: only `veracode` (falls back to `private` if the repo ID is unavailable).|

-----

## Supported Operations

Each org's steps run in this order, so what a later step needs already exists:

|#|Step|Flags|
|---|---|---|
|1|Mint the org's App token; install the rollout App first if it's missing|`--install-self`|
|2|Create and import the `veracode` repo|`--import-repo` (or `--fix-repos`)|
|3|Create the org's Veracode team|`--create-teams`|
|4|Write teams into the scan workflows; convert the IaC/Secrets step|`--set-teams-*` (unless `--skip-iac-rbac`)|
|5|Check `veracode-workflow-app`; install or unsuspend it|`--install-app`|
|6|Check the Actions policy; fix it|`--fix-actions-allowlist`|
|7|Update `veracode.yml`|`--update-veracode-yml`|
|8|SCA workspace, service account and new key, org secrets|`--set-secrets` (+ `--provision-service-accounts`, `--rotate-expiring-days`, `--skip-agent-token`)|
|9|Link the team to its SCA workspace|`--link-teams-to-workspaces`|

### Repo Import (`--import-repo`)

Creates the private `veracode` repo, imports the current files of `veracode/github-actions-integration` as one commit (no history: upstream's history holds every past CLI binary, ~1.8 GB vs ~130 MB), sets `main` as the default branch, and adds the onboarding `veracode.yml` (upstream's is backed up as `default-veracode.yml`). With `--new-orgs-only`, only orgs without the repo are processed. An import that finished after a timeout is detected on the next run (no `default-veracode.yml` yet), and the missing post-import steps complete then.

### App Installs (`--install-self`, `--install-app`)

- **`--install-self`:** if the rollout App isn't installed on an org, installs it there through the Enterprise Apps API (`repository_selection: all`) and continues with that org in the same run.
- **`--install-app`:** checks whether `veracode-workflow-app` is installed, and installs (or unsuspends) it through the Enterprise Apps API if not. Without App sign-in, `manual_install_links.csv` lists the install links.
- Both need an enterprise-owned App installed on the enterprise ([setup](docs/github-app-setup.md), including token behavior per org).

### Actions Allowlist (`--fix-actions-allowlist`)

Every run reads `/orgs/{org}/actions/permissions`:

|Org policy|Result|With `--fix-actions-allowlist`|
|---|---|---|
|`all`|OK|-|
|`selected` (all required actions allowed)|OK|-|
|`selected` (missing required actions)|Flagged as `selected_missing`|Appends the missing Veracode patterns, keeping existing entries|
|`enabled_repositories: selected` (missing `veracode`)|Flagged as `repo_not_enabled`|Enables the `veracode` repo, then re-checks and fixes `selected_missing` if needed|
|`local_only` / `actions_disabled`|Flagged|Left untouched (`not_auto_fixable`); fix in `Settings > Actions > General`|

Remaining issues go to `out/actions_allowlist_issues.csv`.

### Teams in Workflows (`--set-teams-*`)

The resolved team (the mode, then `--team-prefix`) drives workflow injection, `--create-teams`, `--provision-service-accounts` and `--link-teams-to-workspaces`. It is written as `teams:` into `veracode-policy-scan.yml` and `veracode-sandbox-scan.yml`, and the IaC/Secrets workflow is converted ([IaC/Secrets RBAC](#iacsecrets-rbac)).

`teams_map.csv` (for `--set-teams-file` / `--set-teams-hybrid`):
- Columns `org,teams`. Dry runs create it only **if missing**, so your edits are kept.
- A lookup table, not a scope filter: only orgs in the current run are processed.
- One team per org when using `--create-teams`, `--link-teams-to-workspaces` or `--provision-service-accounts`.

#### Existing teams

Teams already set in an org's workflows are kept, so a rollout never changes who sees existing results:
- A non-empty `teams:` in `veracode-policy-scan.yml` / `veracode-sandbox-scan.yml`, or `VERACODE_TEAMS` in a converted IaC workflow, is left as is (`kept_existing` in the report, with the old value under `teams_injection.existing`).
- A newly converted IaC workflow takes the teams already in the policy scan workflow (else the sandbox one), so all scan types of a repo use the same teams. Only files without teams get the resolved value.
- `--overwrite-teams` replaces every value with the resolved one (to move orgs to new teams).
- When the policy (else sandbox) workflow already has teams, `--create-teams` doesn't create the org-named team (`skipped_existing_teams`) and `--provision-service-accounts` puts the account in those existing teams, which must exist on Veracode. Orgs without teams get the resolved team (created with `--create-teams`). `--link-teams-to-workspaces` still uses the resolved value.

### Platform Teams (`--create-teams`)

Searches `/api/authn/v2/teams` for an exact name match and creates the team if missing (`created`, `already_exists` or `error`). Run it with `--set-teams-*` so teams exist before scans reference them.

### Org Secrets (`--set-secrets`)

Sets `VERACODE_API_ID` and `VERACODE_API_KEY` (the shared `VERACODE_SA_API_*` account, or a per-org account with `--provision-service-accounts`) and `VERACODE_AGENT_TOKEN` (SCA agent token). It always overwrites, so re-running rotates them. Per org it:

1. fetches the org's Actions public key first, so a permission error never rotates live credentials;
2. resolves or creates the SCA workspace and a new agent token (skipped with `--skip-agent-token`);
3. with `--provision-service-accounts`, provisions or updates the service account, generates a new key and smoke-tests it;
4. encrypts and writes the secrets, readable by the `veracode` repo only by default (`--secret-visibility`).

### Per-Org Service Accounts (`--provision-service-accounts`)

Gives each org its own Veracode API service account, in that org's team, and writes its key to the org's `VERACODE_API_ID` / `VERACODE_API_KEY` secrets, so each org's scans reach only its own team's results. It needs `--set-secrets` and a teams mode.

**Set these before the first run**

|What|How|Notes|
|---|---|---|
|Veracode admin credentials|`VERACODE_API_ID` / `VERACODE_API_KEY`|A human Administrator (SCA workspaces and agent tokens need one). Identity calls can use a separate `VERACODE_ADMIN_API_ID`/`KEY` pair. Never stored in GitHub.|
|Email|`VERACODE_SA_EMAIL_TEMPLATE` or `--sa-email-template`|Required. Veracode sends each new account a welcome email here: one shared mailbox (`appsec@company.com`) or one address per org (`appsec+veracode-{org}@company.com`; a mail rule on `to:appsec+veracode-` keeps inboxes clean). Placeholders: `{org}`, `{team}`.|
|Username|`--sa-username-template` (default `sa-gh-{org}`)|Pick it once and keep it: later runs and rotation find each org's account by this name. If the org's team already has an account named for the org under another name, Bulk creates nothing for that org and reports `exists_under_other_name`.|
|Team|`--set-teams-auto` or `--set-teams-hybrid FILE`, plus `--create-teams`|The account joins the org's team: a team already in the org's scan workflows wins, else the org name (or the CSV value). `--create-teams` makes sure that team exists on Veracode.|
|Roles|`--sa-roles` (default `uploadapi,apisubmitanyscan,resultsapi`)|No `noteamrestrictionapi`, so the account sees only its team. Startup validation checks the names against `GET /api/authn/v2/roles`.|

**Onboard**

```bash
export VERACODE_SA_EMAIL_TEMPLATE="appsec+veracode-{org}@company.com"
FLAGS="--orgs-file orgs.txt --set-teams-auto --create-teams --set-secrets --provision-service-accounts \
  --sa-username-template sa-gh-{org} --rotate-expiring-days 30"
python bulk_integrator.py --dry-run $FLAGS --out sa-dry
python bulk_integrator.py --apply --plan sa-dry/plan.json $FLAGS --out sa-apply
```

The dry run only reads Veracode. `sa-dry/expiring_service_accounts.csv` lists each org whose account isn't `ok` (`expiring`, `expired`, `no_credentials`, `missing`, `other_name`, `drift`), and `planned_changes.csv` lists the orgs whose secrets would be set. For each of those orgs the apply finds or creates the account in the team, generates a new key, tests it (retrying for about a minute while Veracode activates it), and only then writes the two org secrets. With `--rotate-expiring-days 30`, orgs whose key has more than 30 days left and whose secrets exist are skipped.

**Rotate keys later**, with the same username; agent tokens and the IaC workflow are left alone:

```bash
FLAGS="--orgs-file orgs.txt --set-teams-auto --skip-iac-rbac --set-secrets --provision-service-accounts \
  --sa-username-template sa-gh-{org} --rotate-expiring-days 30 --skip-agent-token"
python bulk_integrator.py --dry-run $FLAGS --out rotate-dry
python bulk_integrator.py --apply --plan rotate-dry/plan.json $FLAGS --out rotate-apply
```

The same run is **3) Rotate** in the [guided run](#guided-run), and weekly in `rotate-keys.yml` ([App](examples/github-app/rotate-keys.yml), [PAT](examples/pat/rotate-keys.yml)). Drop `--rotate-expiring-days 30` to rotate every org's key. Orgs whose scan workflows have no team yet get it added; the dry run lists those files.

**One shared account instead:** leave out `--provision-service-accounts` and its options, and export `VERACODE_SA_API_ID`/`VERACODE_SA_API_KEY` ([Veracode Credentials](#veracode-credentials) lists the roles it needs).

### Link Teams to Workspaces (`--link-teams-to-workspaces`)

Gives each org's team access to its agent-based SCA workspace (`Manage Workspace > Teams > Add Teams`). The workspace is found by **org name** and the team by the **resolved team value** (different names under `--team-prefix` are expected). Creates neither (`workspace_not_found` / `team_not_found`).

### IaC/Secrets RBAC

With a `--set-teams-*` flag, replaces the `veracode/container_iac_secrets_scanning` step in `veracode-iac-secrets-scan.yml` with a Veracode CLI step (`veracode scan ... --app-name "<org/repo>" --create-app --teams "<resolved teams>"`), so IaC/Secrets results appear under **Container & IaC Analysis** for the team instead of Security Leads only. Needs CLI 2.55.0+ from `tools.veracode.com` and a service account in the assigned team (or with `noteamrestrictionapi`). `--skip-iac-rbac` leaves the workflow untouched.

Re-runs upgrade a step an earlier version of Bulk wrote to the current one, keeping its `VERACODE_TEAMS` (`block_upgraded`). A step edited by hand is left as it is (`block_customized`).

<details>
<summary><b>Step details:</b> application profile, self-hosted runners, CLI download, exit codes and outputs</summary>

- **Application profile:** `profile` under `veracode_iac_secrets_scan` (else `veracode_static_scan`) in the scanned repo's own `veracode.yml` wins over the default `<org>/<repo>`, so a repo mapped to an existing profile doesn't get a second one. The workflow app doesn't pass that value to the IaC workflow, so the step reads the file itself.
- **Self-hosted runners:** the Veracode CLI installer unpacks into `$TMPDIR` (default `/tmp`) and never deletes it (about 216 MB per run). The step points it at `$RUNNER_TEMP` and removes it, and deletes the installer's `veracode-cli.XXXXXX` folders that earlier runs (or the upstream `container_iac_secrets_scanning` action) left in `$TMPDIR`: only folders the runner user owns that are more than an hour old, each listed in the log. A `/tmp` filled by them also breaks the jobs that run in a container (SCA, Linux static build) with `/tmp/runc-process...: no space left on device`.
- **CLI download:** the install is tried up to 3 times (20 s, then 40 s apart), because tools.veracode.com can answer 5xx and the installer doesn't check its own downloads. After the third failure the step stops with `Veracode CLI installation failed after 3 attempts` and prints `df -h` for the runner temp folder.

Exit codes of the step ([Veracode CLI exit codes](https://docs.veracode.com/r/CLI_exit_codes)):

|Exit code|When|
|---|---|
|`0`|Passed, or a failure that isn't gating (shown as a warning).|
|`1`, `2`, ...|The Veracode CLI failed (1 generic error, 2 parser error: check command input and user permissions) and `break_build_on_error` is `true`. The CLI's own code is passed through and wins over a policy failure, because the results may be incomplete. Install, CLI version and policy download failures always fail the step.|
|`3`|The scan completed, the application did not pass policy, and `break_build_policy_findings` is `true`.|

Step outputs for later steps: `cli_exit_code` (last scan's raw code), `policy_passed` (`true`/`false`/`unknown`) and `scan_error` (`true`/`false`).

</details>

### veracode.yml

`--import-repo` (and `--fix-repos` without `--update-veracode-yml`) pushes the `veracode.yml` in the repo root. Its build gating:

|Section|`break_build_policy_findings`|`break_build_invalid_policy`|`break_build_on_error`|
|---|---|---|---|
|`veracode_static_scan` (`Veracode Recommended Medium + SCA`)|`false`|`false`|`false`|
|`veracode_sca_scan`|-|-|**`true`**|
|`veracode_iac_secrets_scan`|**`true`**|-|`false`|

> **Warning:** IaC policy findings and SCA scan errors **break builds** with the included `veracode.yml`. Edit it *before* `--import-repo` if onboarding shouldn't gate builds. For IaC/Secrets, `break_build_policy_findings` gives exit `3` and `break_build_on_error` the CLI's own error code ([IaC/Secrets RBAC](#iacsecrets-rbac)).

`--update-veracode-yml` replaces the file in every org later, keeping the original in `default-veracode.yml` and the org's own runner and build settings (`runs_on`, `packager_image`, `predependency_command`, `use_custom_workflow`, `actions.ruby`):

```bash
python bulk_integrator.py --apply --enterprise YOUR-ENTERPRISE --update-veracode-yml                    # latest release tag
python bulk_integrator.py --apply --enterprise YOUR-ENTERPRISE --update-veracode-yml --upstream-ref v1.2.3
python bulk_integrator.py --apply --enterprise YOUR-ENTERPRISE --update-veracode-yml /path/to/veracode.yml
```

### Fix Existing Repos

`--fix-repos` audits (`--dry-run`) or repairs (`--apply`) `veracode` repos imported earlier (use `--import-repo` for missing or empty repos):

|Check|Repair (with `--apply`)|
|---|---|
|Default branch|Sets `main`.|
|`veracode.yml`|Adds it if missing; with `--update-veracode-yml`, also replaces an existing one (backed up to `default-veracode.yml`). The org's own settings are kept: `runs_on` (`default`, `actions.<scan>.build`), `packager_image`, `predependency_command`, `use_custom_workflow` and `actions.ruby`; if they can't be kept safely the file isn't touched (`org_settings_not_kept`).|
|Teams (with `--set-teams-*`)|Injects `teams:` where none is set (existing values kept unless `--overwrite-teams`) and converts the IaC workflow (unless `--skip-iac-rbac`).|
|Broken import (no `main`, or both policy and sandbox workflows `404`)|Pushes upstream `main` without force, then runs the checks above. A diverged `main` is rejected (`failed:Push rejected ...`) and never overwritten.|

### Protected `main`

When `main` rejects direct commits (branch protection or a ruleset requiring pull requests), the workflow, teams and `veracode.yml` changes go to the `veracode-bulk-integration` branch and one PR per org is opened into `main`. Re-runs reuse the open PR and skip files already on the branch.

Bulk then merges its own PR (merge, else squash, else rebase) when:
- every commit on the branch is Bulk's (the App's bot), and every file it committed this run is still what it wrote;
- GitHub accepts the merge: the rules ask for nothing more than a pull request, or Bulk is on the rule's bypass list.

A branch behind `main` is updated first. Otherwise the PR stays open, with GitHub's reason (e.g. `At least 1 approving review is required`) in `pr_fallbacks.csv` and the run summary.

Every run also reads the rules on the `veracode` repo's `main` (org, repo and enterprise rulesets, classic branch protection) into `branch_rules.csv`: `pr_merge` means Bulk can merge its own PR, `blocked` lists what it can't get past (required reviews, status checks, merge queue, ...).

<details>
<summary><b><code>--add-app-bypass</code></b>: which rules it changes and what it needs</summary>

`--add-app-bypass` adds the App to the bypass list of each blocking rule as **For pull requests only**: Bulk still opens a PR for every change, then merges it past the rule. Only the App is added; every other bypass entry and rule setting stays, and `branch_rules.csv` keeps each rule's previous bypass list (`bypass_before`) to undo it.
- Only rules that apply to the `veracode` repo alone are changed: its own rulesets, its branch protection, and org rulesets that target `veracode` and nothing else (by name or repo id). An org ruleset's bypass list applies to every repo it covers, so one that also covers other repos (`~ALL`, patterns, other names or ids, custom properties) is reported in `branch_rules.csv` and left alone. To let Bulk through, an org admin excludes `veracode` from it and gives `veracode` a ruleset of its own.
- Enterprise rulesets need an enterprise owner: Bulk reports them and changes nothing.
- Classic branch protection: the App is added to "Allow specified actors to bypass required pull requests" and to push restrictions. Required status checks there have no App bypass: an admin merges, or the rule moves to a ruleset.
- Needs Organization administration: write (org rulesets) and Repository administration: write (repo rulesets, branch protection).

</details>

### Discovery

The org list is resolved in this order:
1. **`--enterprise`**: `/enterprises/{enterprise}/apps/installable_organizations` with a GitHub App, GraphQL with a PAT; filtered by `--orgs-file` if given.
2. **`--orgs-file`**: used as the org list.
3. **Neither**: `/app/installations` with a GitHub App (every org it is installed on), `/user/orgs` with a PAT.

With a PAT, GraphQL timeouts (`502`/`504`) retry from the same cursor with a halved page size (`100` down to `5`), and the discovered count is compared with `totalCount` (a warning flags SAML SSO gaps). Review `out/orgs.txt` and pass a reviewed copy with `--orgs-file` before applying.

### Automated Ongoing Maintenance

Copy one pair of workflows into `.github/workflows/` of a central platform repo that holds a clone of this repo (`bulk_integrator.py`, `bulk_integration/`, `requirements.txt`) and your `veracode.yml`:

|Workflow|Schedule|What it does|
|---|---|---|
|`onboard-new-orgs.yml` ([App](examples/github-app/onboard-new-orgs.yml), [PAT](examples/pat/onboard-new-orgs.yml))|Daily|Read-only dry run, then onboards only orgs that need it (no `veracode` repo or Veracode secrets missing; App version also: rollout App not installed, `veracode-workflow-app` missing). Onboarded orgs are not touched.|
|`rotate-keys.yml` ([App](examples/github-app/rotate-keys.yml), [PAT](examples/pat/rotate-keys.yml))|Weekly|Rotates per-org service account keys that are missing, expired or expire within 30 days, on orgs with a `veracode` repo. Leaves fresh keys, agent tokens and the IaC workflow alone.|

- **Secrets (App):** `VERACODE_ROLLOUT_APP_ID`, `VERACODE_ROLLOUT_APP_PRIVATE_KEY`, `VERACODE_API_ID`, `VERACODE_API_KEY`. **Secrets (PAT):** `VERACODE_ROLLOUT_PAT` (classic PAT of an owner of every org: `admin:org`, `repo`, `workflow`, plus `read:enterprise` with `ENTERPRISE_SLUG`; SSO-authorized), `VERACODE_API_ID`, `VERACODE_API_KEY`. A PAT can't install GitHub Apps: install `veracode-workflow-app` from `manual_install_links.csv` (artifact).
- **Veracode account:** onboarding needs a human Veracode Administrator (SCA workspaces, agent tokens, team links); rotation also works with an API service account with the Admin API role. Neither workflow can renew its own Veracode key: renew it before it expires.
- **Variables:** `ENTERPRISE_SLUG` (required for App; optional for PAT, where without it the run covers the orgs the PAT's user belongs to), `VERACODE_SA_EMAIL_TEMPLATE`, and `VERACODE_SA_USERNAME_TEMPLATE`, which must be the username template the orgs were onboarded with. A different template creates a second account per org and moves the org secrets to it, so both workflows stop if it isn't set.
- **Exclusions:** orgs listed in `exclude-orgs.txt` (one per line, `#` comments) at the repo root are never onboarded or rotated.
- **Manual runs:** both default to read-only (the step summary lists the orgs it would onboard, or the key audit); tick `apply` to make changes.
- Run summaries appear in the job summary; `out/` folders are uploaded as artifacts.

-----

## Execution and Safety

### Dry Run, Plan and Apply

A dry run takes the same flags as the apply it previews and makes the same decisions, but only reads: every write is recorded instead of sent, and any write that would slip through is refused.

|Output (dry run)|Content|
|---|---|
|`planned_changes.csv`|One row per change: `organization,step,target,change,how`. `how` says where a file change lands: `commit to main`, `open a PR; Bulk merges it`, `open a PR; left open: <GitHub's reason>`, or `add to open PR <url> (the PR also carries <files>)`. Other steps (`repo`, `app`, `org secrets`, `actions allowlist`, `veracode team`, `team link`, `branch rule`, `repo fix`) say what would be created or changed.|
|`planned_changes.diff`|Every file change as a unified diff, per org and file.|
|`plan.json`|What `--apply --plan` may change: per org, the steps and each file's blob sha before and after.|

`--apply --plan DRY_DIR/plan.json` with the dry run's flags then:
- processes only the orgs the plan lists, and for each org runs repo import, app install, org secrets, Actions allowlist fix, team creation, team link and bypass only where the plan lists them;
- in a `veracode` repo it created and imported itself (the plan lists the org's `repo` step), also makes the import's follow-up file changes (onboarding `veracode.yml`, teams, IaC step), which the dry run can't show because the repo doesn't exist yet; `plan_check.csv` lists them as `made (new repo)`;
- writes any other file only if it still has the content the dry run read and the new content is byte for byte what it showed. Anything else is left alone, the org fails (exit `3`), and `plan_check.csv` says why (`the file changed after the dry run`, `the dry run did not list this change`);
- refuses to start when the flags differ from the dry run's (exit `1`, naming the differing flags).

A dry run with action flags also warns when a Veracode credential the apply needs isn't set ([Veracode Credentials](#veracode-credentials)), and stops (exit `1`) on App-only flags without GitHub App sign-in, and on `--set-secrets --provision-service-accounts` without a service account email, as the apply would.

`plan_check.csv` lists each planned file change as `made`, `failed: HTTP <status>` or `not made: <reason>`, plus `made (new repo)` for the follow-up changes in a repo the run imported. Not previewed: files rewritten after a `--fix-repos` re-import (the plan says to dry-run again), and what Veracode returns for teams and service accounts that don't exist yet. With Veracode credentials set, the dry run looks up each org's team and team link and lists only missing ones (`would_create`, `would_link`); without credentials, or when the org's workspace or team doesn't exist yet, they are listed as `would_create_if_missing` / `would_link_if_not_linked`.

### Checkpoints, Workers and Rate Limits

- **Checkpoint (`out/checkpoint.json`):** written atomically per org with the mode and action flags. `--continue` skips completed orgs, retries failed ones, and skips the confirmation when it resumes a matching checkpoint; with other flags the run starts from the beginning.
- **Workers (`--workers N`):** `1` sequential (default), `3-5` recommended for large rollouts, `10` practical maximum. GitHub's content-creation limit caps full onboarding at ~70 orgs/hour whatever the worker count.
- **Rate limiter (shared by all workers):** stays under 4,000 requests/hour, 60 writes/minute, 400 writes/hour, 720 REST points/minute, 1,600 GraphQL points/minute and 50 concurrent requests on GitHub, and 200 requests/minute on the Veracode REST API.

### Exit Codes

|Exit code|Meaning|
|---|---|
|`0`|Every org processed without a failed step.|
|`1`|Usage, configuration or credential error (nothing processed).|
|`2`|Org discovery failed.|
|`3`|At least one step failed or an org raised an error. Report and CSVs are written; `--continue` retries the failed orgs.|
|`130`|Interrupted (`Ctrl+C`). Report finalized and checkpoint kept; resume with `--continue`.|

### GitHub Enterprise Server

Add `--api-base https://HOST/api/v3 --web-base https://HOST` (or set `GITHUB_API_BASE` / `GITHUB_WEB_BASE`) to every command. The runner still needs the outbound access listed in [Requirements](#requirements).

### Security

- Default mode is read-only (`--dry-run`), and a dry run refuses any write that reaches the HTTP layer. Changes need `--apply` and a typed `yes` (or `--yes`, or a matching `--continue`); `--plan` limits an apply to the reviewed changes.
- Admin Veracode credentials (`VERACODE_API_ID`/`KEY`) are never stored in GitHub.
- Service account credentials (from environment variables or `--provision-service-accounts`) are encrypted in memory with each org's Actions public key (libsodium sealed box) and never written to disk or reports.
- Per-org service accounts are scoped strictly to their org's Veracode team (least privilege) and smoke-tested before they replace GitHub secrets.

-----

## Reporting and Recovery

### Output Files

Written to `--out` (default `out/`). CSV cells starting with `=`, `+`, `-`, `@`, tab or CR get a leading `'` to block spreadsheet formula injection.

|File|Content|
|---|---|
|`orgs.txt`|Discovered orgs (rewritten on dry runs; on apply only if missing).|
|`teams_map.csv`|`org,teams` template (created only if missing).|
|`audit_report_<timestamp>.json`|Full per-org JSON report (written as crash-safe JSONL, finalized to a JSON array).|
|`run_summary_<ts>.txt`|This run's summary: each failure grouped by kind with the orgs it hit, what needs a person but isn't a failure (app not installed, Actions allowlist incomplete, hand-edited IaC step, PRs to merge), and each failed org with its error lines.|
|`run_problems_<ts>.csv`|One row per org and problem: `organization,type(failed/attention),where,detail,log`.|
|`missing_veracode_repo.csv`|Orgs without the `veracode` repo.|
|`missing_workflow_app.csv`|Orgs without `veracode-workflow-app`.|
|`manual_install_links.csv`|Manual install URLs (PAT runs, or when `--install-app` fails).|
|`actions_allowlist_issues.csv`|Orgs whose Actions policy still blocks required Veracode actions.|
|`branch_rules.csv`|Rules on each `veracode` repo's `main`: `pr_merge` (Bulk merges its PR) or `blocked` (what it can't get past), plus `--add-app-bypass` changes and the previous bypass list.|
|`pr_fallbacks.csv`|Orgs where changes went through Bulk's PR, and why a PR was left open.|
|`expiring_service_accounts.csv`|Dry-run service account audit: missing, drifted, expired or expiring per-org accounts.|
|`planned_changes.csv`, `planned_changes.diff`, `plan.json`|Dry run only: every change the apply would make, and the plan for `--apply --plan` ([Dry Run, Plan and Apply](#dry-run-plan-and-apply)).|
|`plan_check.csv`|`--apply --plan` only: each planned file change and whether it was made.|
|`checkpoint.json`|Resume state for `--continue`.|

<details>
<summary><b>Report fields</b> in <code>audit_report_&lt;timestamp&gt;.json</code></summary>

|Report field|Values|
|---|---|
|`self_app_install.status`|`installed`, `already_installed`, `install_failed:<status>`|
|`veracode_repo.status`|`repo_exists`, `repo_exists_post_import_incomplete`, `repo_created_and_imported`, `repo_created_import_incomplete`, `repo_created_manual_import_required`, `missing`|
|`workflow_app.status`|`already_installed`, `installed`, `missing`, `suspended`, `install_failed:<status>`, `error`|
|`actions_allowlist.status`|`all_allowed`, `selected_ok`, `local_only`, `selected_missing`, `actions_disabled`, `repo_not_enabled`, `no_permission`, `error` (`fix_action` added when `--fix-actions-allowlist` runs)|
|`veracode_team_platform.action`|`created`, `already_exists`, `skipped_existing_teams`, `error`. Dry run: `would_create_if_missing`|
|`teams_injection.action`|`teams_updated_<N>_files`, `teams_kept_existing_<N>_files`, `teams_already_current`, `no_workflow_files_found`, `repo_not_ready`, `error:<msg>`|
|`teams_injection.files.<file>`|`converted` / `block_upgraded` / `block_customized` / `teams_updated_block_customized` (IaC), `teams_updated`, `kept_existing`, `already_current`, `not_found`, `action_step_not_found`, `uploadandscan_step_not_found`, `unrecognized_teams_value`, `invalid_yaml`, `failed:<status>`, `error:<msg>`|
|`teams_injection.existing`|Teams each file had before the run (files without teams omitted).|
|`log_problems`|The org's error and warning lines from the run.|
|`veracode_service_account.action` / `.status`|Apply: `created`, `updated`, `already_current`, `skipped_no_team`, `team_not_found`, `exists_under_other_name`, `error` (`credentials_action: fresh_skipped` when skipped by `--rotate-expiring-days`). Dry run: `ok`, `expiring`, `expired`, `no_credentials`, `missing`, `other_name`, `drift`, `error`|
|`secrets.status`|Apply: `set`, `partial`, `skipped_fresh`, `skipped`, `error`. Dry run: `all_exist`, `all_missing`, `partial`, `no_permission`|
|`veracode_team_workspace_link.action`|`linked`, `already_linked`, `workspace_not_found`, `team_not_found`, `error`. Dry run: `would_link_if_not_linked`|
|`veracode_yml_update.action`|`updated_with_backup`, `already_current`, `created`, `repo_not_found`, `repo_empty`, `backup_failed:<status>`, `invalid_yaml`, `put_failed:<status>`|
|`fix_repos.reimport_action`|`not_needed`, `would_reimport`, `reimported`, `git_not_available`, `reimport_main_not_visible`, `unknown:workflow_check_<status>`, `failed:<msg>`|

</details>

### Resume and Retry

- **Interrupted or failed orgs:** re-run the same command with `--continue` (exit `3` or `130`). Failed orgs are retried, completed ones skipped.
- **Start later in the list:** `--skip-to ORG`.
- **What failed:** `run_summary_<ts>.txt` groups failures by kind; `run_problems_<ts>.csv` has one row per org and problem.
- **A planned change wasn't made** (`plan_check.csv`): dry-run again, review the new diff, and apply that plan.
- Re-running is safe: finished steps report `already_*` or `kept_existing` and change nothing. The exception is `--set-secrets`, which writes new secrets on every run unless `--rotate-expiring-days` skips healthy orgs.

For issues, include `out/audit_report_<timestamp>.json`, the platform (`GitHub.com`, GHEC or GHES) and the command you ran.

-----

## Troubleshooting

|Symptom|Fix|
|---|---|
|`Set GITHUB_APP_ID and GITHUB_APP_PRIVATE_KEY, or GITHUB_TOKEN`|Export your GitHub App credentials or a classic PAT (`--token-env`).|
|`GitHub App lacks '...'` / `Enterprise installation token lacks ...`|Grant the permission on the App and **approve the updated permissions** on the enterprise and org installations.|
|`--install-app requires GitHub App auth` (or `--install-self ...`) / `--add-app-bypass ... needs GitHub App auth`|These need an [enterprise-owned GitHub App](docs/github-app-setup.md); a PAT can't install apps or be added to bypass lists.|
|`--set-secrets requires pynacl`|`pip install pynacl`|
|`--set-secrets requires VERACODE_SA_API_ID and VERACODE_SA_API_KEY`|Export the shared service account pair, or pass `--provision-service-accounts --sa-email-template "..."`.|
|`--provision-service-accounts requires ...`|Pass `--set-secrets`, a `--set-teams-*` flag and `--sa-email-template`.|
|`Failed to generate API credentials` / `Generated credentials failed smoke test`|Check that `VERACODE_API_ID`/`KEY` has the Administrator or Admin API role and the role names (`GET /api/authn/v2/roles`), and test on one pilot org first.|
|`--link-teams-to-workspaces requires a teams mode`|Add a `--set-teams-*` flag.|
|No teams created although `--create-teams` was set|Add a `--set-teams-*` flag; without one `--create-teams` is ignored.|
|`workspace_not_found`|Run `--set-secrets` (without `--skip-agent-token`) first, or create a workspace named after the org.|
|`409 conflict after retry` / `protected branch`|A rule on `veracode/main` rejected the direct commit; check `branch_rules.csv` and [Protected `main`](#protected-main), or relax the rule.|
|Scans fail with a team or permission error|Make sure the Veracode team exists (`--create-teams`) and the org's service account is in it (or has `noteamrestrictionapi` if shared).|
|IaC step: `Veracode CLI installation failed after 3 attempts`|The runner can't download from `tools.veracode.com`, or its temp folder is full (the step prints `df -h`).|
|IaC step: `... Version 2.55.0 or later is required`|An older Veracode CLI was installed; check the runner's access to `tools.veracode.com`.|
|Team can't see IaC results|Confirm the team is assigned to the profile and users belong to the team; check **Container & IaC Analysis**.|
|`--plan was made with other options`|Run the apply with exactly the dry run's flags (the error lists the differing ones), or dry-run again with the new flags.|
|`not made: the file changed after the dry run` in `plan_check.csv`|The file changed after the review: dry-run again, review the new diff, apply that plan.|
|`ModuleNotFoundError: No module named 'bulk_integration'`|Run `bulk_integrator.py` from a clone of the repo; copied on its own it can't find its package.|
