# Veracode Bulk GitHub Workflow Integration

Rolls out and maintains the [Veracode GitHub Workflow Integration](https://github.com/veracode/github-actions-integration) across GitHub organizations. In one idempotent, resumable pass per org it can self-install your rollout GitHub App, create and import the `veracode` repo, install `veracode-workflow-app`, fix `selected` Actions allowlists, create Veracode teams, wire teams into scan workflows, provision and rotate per-org team-scoped Veracode API service accounts, set org Actions secrets and SCA workspaces, and link teams to workspaces. The dry run lists every change line by line, and `--apply --plan` makes exactly those changes.

> Community tool, not officially supported by Veracode. Not supported in the Veracode US Federal Region.

## Start Here: Pick Your Guide

New to this tool? Run `python bulk_integrator.py` in a terminal for a guided run (choose orgs and changes, review the dry run, type the org count to apply), or follow the guide for your scope:

|Scenario|Guide|Auth|Automation level|
|---|---|---|---|
|Roll out across a GitHub Enterprise (or central platform team)|[Enterprise Onboarding Guide](onboarding-guide/enterprise-onboarding-guide.md) ([PAT version](onboarding-guide/pat/enterprise-onboarding-guide.md))|Enterprise GitHub App *(recommended)*, or classic PAT|App: zero-click (self-installs apps, fixes `selected` allowlists, provisions & rotates per-org Veracode service accounts). PAT: same, except `veracode-workflow-app` is installed by hand|
|Roll out to one org or a known list of orgs|[Per-Org Onboarding Guide](onboarding-guide/per-org-onboarding-guide.md) ([PAT version](onboarding-guide/pat/per-org-onboarding-guide.md))|GitHub App or classic PAT|Scoped strictly to your `orgs.txt`|
|Onboard new orgs + rotate service account keys|App: [onboard-new-orgs.yml](examples/github-app/onboard-new-orgs.yml), [rotate-keys.yml](examples/github-app/rotate-keys.yml). PAT: [onboard-new-orgs.yml](examples/pat/onboard-new-orgs.yml), [rotate-keys.yml](examples/pat/rotate-keys.yml)|Enterprise GitHub App, or classic PAT|Unattended GitHub Actions cron|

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
6. **Re-running `--set-secrets` rotates `VERACODE_AGENT_TOKEN`:** Pass `--skip-agent-token` when rotating only `VERACODE_API_ID`/`KEY`, or pass `--rotate-expiring-days 30` with `--provision-service-accounts` to leave healthy orgs untouched.
7. **Human Veracode Administrator required for SCA:** Creating SCA workspaces, rotating agent tokens, and linking teams require a **human** Veracode Administrator. Identity-only runs (`--create-teams`, or `--set-secrets --provision-service-accounts --skip-agent-token`) also accept an API service account with `Admin API`.
8. **Pilot 1 org first:** Dry-run your full command against a 1-org `pilot.txt`, read `planned_changes.diff`, then apply that plan with `--apply --plan` before rolling out to the whole enterprise.

-----

## Requirements

|Requirement|Needed for|
|---|---|
|Python 3.9+|Always|
|`requests`, `PyYAML`|Always (edited workflows and `veracode.yml` are validated before writing)|
|`veracode-api-signing`|`--create-teams`, `--set-secrets`, `--provision-service-accounts`, `--link-teams-to-workspaces`|
|`pynacl`|`--set-secrets` (checked at startup)|
|`PyJWT[crypto]>=2.15.1`|GitHub App auth (`GITHUB_APP_ID` / `GITHUB_APP_PRIVATE_KEY`)|
|`git` (>= 2.31) on `PATH`|`--import-repo`, and `--fix-repos` when re-importing a broken repo|
|`veracode.yml` in the repo root|`--import-repo` and `--fix-repos`|
|Enterprise GitHub App *(recommended)* or classic PAT|GitHub API access (see [GitHub Enterprise App Setup](#github-enterprise-app-setup) / [GitHub Token](#github-token-pat-fallback))|
|Veracode Administrator account|Veracode API flags (see [Credentials](#credentials))|

Run it from a clone: `bulk_integrator.py` is only the entry point, the code is in `bulk_integration/`.

```bash
git clone https://github.com/ancient-cthulhu/Workflow-App-Bulk-Enterprise-Integration.git
cd Workflow-App-Bulk-Enterprise-Integration
pip install -r requirements.txt
```

-----

## Quick Start

This is the recommended setup using an [Enterprise GitHub App](#github-enterprise-app-setup) and per-org Veracode service accounts:

1. **Configure credentials:**

   ```bash
   export GITHUB_APP_ID="123456"
   export GITHUB_APP_PRIVATE_KEY="/path/to/app.private-key.pem"
   export VERACODE_API_ID="admin_api_id"        # human Administrator
   export VERACODE_API_KEY="admin_api_key"
   export VERACODE_SA_EMAIL_TEMPLATE="appsec+veracode-{org}@company.com"   # welcome email for each new service account
   ```

   Service accounts are named `sa-gh-{org}` unless you pass `--sa-username-template`; use the same name on every later run ([Per-Org Service Accounts](#per-org-service-accounts---provision-service-accounts)).

2. **Discover orgs (read-only):** Writes `out/orgs.txt`, `out/teams_map.csv`, and audit CSVs without changing anything.

   ```bash
   python bulk_integrator.py --dry-run --enterprise YOUR-ENTERPRISE --workers 5
   cp out/orgs.txt rollout-orgs.txt
   ```

3. **Pilot on 1 org first:** Put a single test org in `pilot.txt`, dry-run the full command, read `pilot-dry/planned_changes.diff`, then apply exactly that plan.

   ```bash
   FLAGS="--enterprise YOUR-ENTERPRISE --install-self --import-repo --install-app --fix-actions-allowlist \
     --set-teams-auto --create-teams --set-secrets --provision-service-accounts --rotate-expiring-days 30 \
     --link-teams-to-workspaces"
   python bulk_integrator.py --dry-run --orgs-file pilot.txt $FLAGS --out pilot-dry
   python bulk_integrator.py --apply --plan pilot-dry/plan.json --orgs-file pilot.txt $FLAGS --out pilot-apply
   ```

4. **Roll out to all reviewed orgs:** Same two commands with `--orgs-file rollout-orgs.txt --workers 5`. If interrupted, re-run the apply with `--continue`.

5. **Verify:** Re-run the dry run: `planned_changes.csv` should only list what is still left (for example orgs that failed). Open an issue titled `Veracode All Scans` in a repo to confirm scans run end-to-end.

> **Using a shared service account instead?** Omit `--provision-service-accounts` and export `VERACODE_SA_API_ID`/`VERACODE_SA_API_KEY` (with `No Team Restrictions`).
>
> **Using a classic PAT instead of a GitHub App?** Omit `--install-self` and `--install-app`, and install `veracode-workflow-app` manually from `out/manual_install_links.csv`.

-----

## Guided Run

Run `python bulk_integrator.py` with no options in a terminal. Export the credentials first ([Credentials](#credentials)); the run checks them before it starts.

```text
What do you want to do? Nothing changes before you review the dry run.
  1) Onboard orgs (recommended setup; you can change it next)
  2) Rotate the Veracode keys in the org secrets
  3) Pick the changes myself
```

Then it asks which orgs (an `orgs.txt`, typed names, or every org the login can reach) and shows a checklist with the recommended items ticked. Press Enter to keep it, or type item numbers to switch them on or off:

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

**Rotate** rotates each org's service account key if it is missing, expired or expires soon, and leaves the agent token and the IaC workflow alone (switch on "Also replace the SCA agent token" to rotate that too). **Pick the changes myself** shows the same checklist with nothing ticked, plus repairing the repo (`--fix-repos`) and, with a GitHub App, the bypass for Bulk's PR (`--add-app-bypass`).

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

It then runs the dry run, lists every change per org, and applies exactly that list with `--plan` after you type the number of orgs. Each command it runs is printed first, so you can repeat it without the questions.

-----

## Dry Run, Plan and Apply

A dry run takes the same flags as the apply it previews and makes the same decisions, reading only: every write is recorded instead of sent, and any write that would slip through is refused.

|Output (dry run)|Content|
|---|---|
|`planned_changes.csv`|One row per change: `organization,step,target,change,how`. `how` says where a file change lands: `commit to main`, `open a PR; Bulk merges it`, `open a PR; left open: <GitHub's reason>`, or `add to open PR <url> (the PR also carries <files>)`. Other steps (`repo`, `app`, `org secrets`, `actions allowlist`, `veracode team`, `team link`, `branch rule`, `repo fix`) say what would be created or changed.|
|`planned_changes.diff`|Every file change as a unified diff, per org and file.|
|`plan.json`|What `--apply --plan` may change: per org, the steps and each file's blob sha before and after.|

`--apply --plan DRY_DIR/plan.json` with the dry run's flags then:
- processes only the orgs the plan lists, and for each org runs repo import, app install, org secrets, Actions allowlist fix, team creation, team link and bypass only where the plan lists them;
- writes a file only if it still has the content the dry run read and the new content is byte for byte what it showed. Anything else is left alone, the org fails (exit `3`), and `plan_check.csv` says why (`the file changed after the dry run`, `the dry run did not list this change`);
- refuses to start when the flags differ from the dry run's (exit `1`, naming the differing flags).

A dry run with action flags also prints `[WARNING] --apply with these flags would stop at startup: ...` when a Veracode credential the apply needs isn't set, and stops (exit `1`) on App-only flags without GitHub App auth, as the apply would.

`plan_check.csv` lists each planned file change as `made`, `failed: HTTP <status>` or `not made: <reason>`. Not previewed: files rewritten after a `--fix-repos` re-import (the plan says to dry-run again), and what Veracode returns for teams and service accounts that don't exist yet (listed as `would_create_if_missing`).

The guided run is described in [Guided Run](#guided-run). Scheduled runs (no terminal) are unaffected: no options still means a read-only dry run.

-----

## What Runs Per Org (Execution Order)

The script orders every step automatically so dependencies exist before later steps reference them:

1. **Auth / `--install-self`**: Mints the org's GitHub App token. If the rollout App is not installed on the org yet and `--install-self` is set, installs it via the Enterprise Apps API (`repository_selection: all`) and continues in the same run.
2. **`--import-repo`** *(or `--fix-repos`)*: Creates the private `veracode` repo, imports the current files of `veracode/github-actions-integration` as one commit (no history: upstream's history holds every past CLI binary, ~1.8 GB vs ~130 MB), sets `main` as default branch, and adds the onboarding `veracode.yml` (backing up upstream's as `default-veracode.yml`).
3. **`--create-teams`**: Creates the org's resolved Veracode team if missing.
4. **`--set-teams-*`**: Writes `teams:` into the policy and sandbox workflows and converts the IaC/Secrets workflow to the Veracode CLI with RBAC (unless `--skip-iac-rbac`).
5. **`--install-app` + app check**: Checks if `veracode-workflow-app` is installed; installs (or unsuspends) it via the Enterprise Apps API if missing.
6. **Actions allowlist check + `--fix-actions-allowlist`**: Checks `/orgs/{org}/actions/permissions`; with `--fix-actions-allowlist`, enables `veracode` on selected-repo policies and merges missing Veracode patterns into `selected` allowlists.
7. **`--update-veracode-yml`**: Updates `veracode.yml` if requested.
8. **`--set-secrets`** *(+ `--provision-service-accounts`, `--rotate-expiring-days`, `--skip-agent-token`)*: Fetches the GitHub Actions public key first, resolves/creates the SCA workspace (unless `--skip-agent-token`), provisions/updates the per-org API service account, generates and smoke-tests fresh credentials, and encrypts/writes the org secrets.
9. **`--link-teams-to-workspaces`**: Links the org's Veracode team to its SCA workspace.

An import that finished after a timeout is detected on the next run (no `default-veracode.yml` yet), and the missing post-import steps complete automatically.

-----

## Credentials

|Variable|Used for|Account|
|---|---|---|
|`GITHUB_APP_ID` / `GITHUB_APP_PRIVATE_KEY`|All GitHub calls (per-org + enterprise installation tokens)|Enterprise GitHub App, see [GitHub Enterprise App Setup](#github-enterprise-app-setup)|
|`GITHUB_TOKEN`|Fallback when App variables are not set (`--token-env NAME` overrides)|Classic PAT, see [GitHub Token](#github-token-pat-fallback)|
|`VERACODE_API_ID` / `VERACODE_API_KEY`|Veracode API calls: teams, service accounts, SCA workspaces, agent tokens, links. Never stored in GitHub.|**Human user** with **Administrator** role|
|`VERACODE_ADMIN_API_ID` / `VERACODE_ADMIN_API_KEY` *(optional)*|Identity API only: teams (`--create-teams`), service accounts and their API keys (`--provision-service-accounts`, `--audit-service-accounts`). `VERACODE_API_ID`/`KEY` is then only needed for SCA (workspaces, agent tokens, `--link-teams-to-workspaces`). Use when the human account can't manage users (e.g. Security Lead), since SCA APIs don't accept API service accounts.|API service account with **Admin API**, or human **Administrator**|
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

## GitHub Enterprise App Setup

Using an **enterprise-owned GitHub App** is the recommended auth mode. It replaces classic PATs (no per-org SAML SSO authorization), mints short-lived 1-hour installation tokens automatically, and unlocks the Enterprise Apps API (`--enterprise` discovery, `--install-self`, and automatic `veracode-workflow-app` installation via `--install-app`).

> **Ownership requirement:** GitHub only allows the **Enterprise organization installations** permission on a GitHub App **owned by the enterprise itself**. An App owned by a personal account or a single organization cannot use `--install-app` or `--install-self`.

### 1. Create the App under your Enterprise

Open `https://github.com/enterprises/YOUR-ENTERPRISE/settings/apps` (**Enterprise Settings > GitHub Apps > New GitHub App**) and set:

|Setting|Value|
|---|---|
|GitHub App name|Any unique name (e.g. `veracode-rollout-app`)|
|Homepage URL|Your internal docs or central platform repo URL|
|Webhook|**Uncheck Active** (not used)|
|Where can this GitHub App be installed?|**Only on this account** (required for enterprise installation permissions)|

### 2. Grant Permissions

Set the permissions below under **Permissions & events**. Startup validation checks both the App manifest (`GET /app`) and the live enterprise installation token and warns about any gaps.

|Category|Permission (UI)|Access|API key|Needed for|
|---|---|---|---|---|
|Repository|Administration|Read and write|`administration`|Create `veracode` repo, set default branch to `main`; repo rulesets and branch protection for `--add-app-bypass`|
|Repository|Contents|Read and write|`contents`|Mirror import, `veracode.yml`, repo files|
|Repository|Metadata|Read-only *(auto)*|`metadata`|Repo ID lookups for secret visibility and Actions repo enablement|
|Repository|Workflows|Read and write|`workflows`|Push/edit `.github/workflows/*` (`--import-repo`, `--set-teams-*`, `--fix-repos`)|
|Repository|Pull requests|Read and write|`pull_requests`|Open and merge the PR when `main` requires pull requests (without it the changes stay on the `veracode-bulk-integration` branch)|
|Organization|Administration|Read-only *(**Read and write** for `--fix-actions-allowlist`, `--add-app-bypass`)*|`organization_administration`|Check `veracode-workflow-app` & Actions policy (write to auto-fix `selected` allowlists and enable `veracode`, and to add the App to org rulesets' bypass lists)|
|Organization|Secrets|Read and write *(Read-only for dry run)*|`organization_secrets`|Read/write `VERACODE_API_ID`, `VERACODE_API_KEY`, `VERACODE_AGENT_TOKEN`|
|Enterprise|Enterprise organization installations|Read and write *(Read-only for `--enterprise` discovery only)*|`enterprise_organization_installations`|`--enterprise` org discovery, `--install-self`, and `--install-app` (`veracode-workflow-app`)|

### 3. Generate a Private Key

On the App's **General** settings page:
1. Copy the **App ID**.
2. Under **Private keys**, click **Generate a private key** to download the `.pem` file.

### 4. Install the App (Enterprise vs. Organizations)

In GitHub, an **enterprise installation** and **organization installations** are separate scopes:

1. **Install on your Enterprise account (required once):** From the App's **Install App** tab, install it on your enterprise. This grants the `Enterprise organization installations` token used for `--enterprise` discovery, `--install-self`, and `--install-app`.
2. **Install on target Organizations (automatic or manual):** An enterprise installation does not grant repository/org access inside child orgs. Choose either:
   - **Automatic (recommended):** Pass `--install-self` on your `--apply` run. Whenever an org does not have the rollout App yet, the script installs itself on that org (**All repositories**) and processes the org in the same run.
   - **Manual:** Install the App on each target org and select **All repositories** (required so the App can access the `veracode` repo it creates).

> **If you add permissions later** (for example upgrading Organization Administration to `Read and write` for `--fix-actions-allowlist`), approve the pending permission update on the Enterprise and organization installations or existing tokens will keep the old permissions.

### 5. Configure and Verify

```bash
export GITHUB_APP_ID=123456
export GITHUB_APP_PRIVATE_KEY=/path/to/app.private-key.pem   # or PEM text, or single-line PEM with \n

# Verify JWT auth, enterprise installation token, and org discovery (read-only)
python bulk_integrator.py --enterprise YOUR-ENTERPRISE
```

**Runtime behavior:**
- Tokens are minted per org (`GET /orgs/{org}/installation` -> `POST /app/installations/{id}/access_tokens`) and per enterprise (`GET /enterprises/{enterprise}/installation`), cached in memory, renewed 10 minutes before their 1-hour expiry, and re-minted automatically on `401`.
- Without `--orgs-file` or `--enterprise`, the script targets every org the App is currently installed on (`GET /app/installations`).
- If `--enterprise` is omitted with `--install-app` or `--install-self`, the enterprise slug is auto-detected from the App's enterprise installation.
- For standalone `--apply --install-app` runs (no other org-scoped apply flags), orgs do not need the rollout App installed individually. Otherwise, orgs without the App (when `--install-self` is not set) get a `github_app_auth` failure entry and are retried by `--continue`.

-----

## GitHub Token (PAT Fallback)

Used only when `GITHUB_APP_ID` / `GITHUB_APP_PRIVATE_KEY` are not set. Requires a **classic personal access token** belonging to an **owner** of every target org. Cannot use `--install-app` or `--install-self`.

|Scope|Needed for|Endpoints|
|---|---|---|
|`admin:org`|Always (includes `read:org`): secrets, Actions policy, app installation check, org details|`/orgs/{org}/actions/secrets/*`, `/orgs/{org}/actions/permissions*`, `/orgs/{org}/installations`, `/orgs/{org}`|
|`repo`|Always: read and create the `veracode` repo, write `veracode.yml`, set default branch, mirror push|`/orgs/{org}/repos`, `/repos/{org}/veracode/*`|
|`workflow`|Apply runs: writing `.github/workflows/*` (teams, IaC RBAC, import, `--fix-repos`). GitHub rejects the mirror push of workflow files without it.|`/repos/{org}/veracode/contents/.github/workflows/*`|
|`read:enterprise`|`--enterprise` discovery|GraphQL `enterprise { organizations }`|

If orgs enforce SAML SSO, authorize the token per org (`Settings > Developer settings > Personal access tokens > Configure SSO`). Unauthorized orgs are hidden from discovery and reported in the [completeness check](#discovery).

-----

## Command-Line Reference

### Modes

|Flag|Behavior|
|---|---|
|`--dry-run` *(default)*|Read-only. Makes every decision the apply would, writes `planned_changes.csv`, `planned_changes.diff` and `plan.json` (see [Dry Run, Plan and Apply](#dry-run-plan-and-apply)), plus the SA expiry audit if `--provision-service-accounts` or `--rotate-expiring-days` is passed.|
|`--apply`|Makes changes for the action flags given. Asks for `yes` unless `--yes` is set or `--continue` resumes from a matching checkpoint.|
|`--plan PLAN_JSON`|With `--apply`: make only the changes in a dry run's `plan.json`, on the orgs it lists. Needs the dry run's flags.|
|*(no options, in a terminal)*|Guided run: dry run, review, typed confirmation, then `--apply --plan`.|

### Action flags (need `--apply`, except `--fix-repos` and dry-run SA audit)

|Flag|Description|
|---|---|
|`--import-repo`|Create and import the `veracode` repo. See [What Runs Per Org](#what-runs-per-org-execution-order).|
|`--install-self`|Install this rollout GitHub App itself (`repository_selection: all`) onto any org missing it via the Enterprise Apps API, then process that org in the same run.|
|`--install-app`|Install `veracode-workflow-app` (`repository_selection: all`) on orgs missing it via the Enterprise Apps API. Requires enterprise-installed GitHub App auth.|
|`--app-client-id CLIENT_ID`|Override the target app `client_id` for `--install-app` (default: auto-resolved from `GET /apps/veracode-workflow-app`).|
|`--fix-actions-allowlist`|Merge missing Veracode patterns into `selected` Actions allowlists and enable `veracode` on selected-repo policies. Never weakens `local_only` or `actions_disabled`.|
|`--add-app-bypass`|When rules on the `veracode` repo's `main` stop Bulk merging its own PR, add the App to each rule's bypass list (**For pull requests only**). Only rules that apply to `veracode` alone are changed. See [Protected `main`](#protected-main).|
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
|`--enterprise SLUG`|-|Discover orgs from the enterprise (`/enterprises/{enterprise}/apps/installable_organizations` in App mode; GraphQL in PAT mode). Also selects the enterprise for `--install-app` / `--install-self` (auto-detected if omitted).|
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

- every commit on the branch is Bulk's (the App's bot), and every file it committed this run is still what it wrote;
- GitHub accepts the merge: the rules ask for nothing more than a pull request, or Bulk is on the rule's bypass list.

A branch behind `main` is updated first. Otherwise the PR stays open, with GitHub's reason (e.g. `At least 1 approving review is required`) in `pr_fallbacks.csv` and the run summary.

Every run also reads the rules on the `veracode` repo's `main` (org, repo and enterprise rulesets, classic branch protection) into `branch_rules.csv`: `pr_merge` means Bulk can merge its own PR, `blocked` lists what it can't get past (required reviews, status checks, merge queue, ...).

`--add-app-bypass` adds the App to the bypass list of each blocking rule as **For pull requests only**: Bulk still opens a PR for every change, then merges it past the rule. Only the App is added; every other bypass entry and rule setting stays. `branch_rules.csv` keeps each rule's previous bypass list (`bypass_before`) to undo it.

- Only rules that apply to the `veracode` repo alone are changed: its own rulesets, its branch protection, and org rulesets that target `veracode` and nothing else (by name or repo id). An org ruleset's bypass list applies to every repo it covers, so one that also covers other repos (`~ALL`, patterns, other names or ids, custom properties) is reported in `branch_rules.csv` and left alone. To let Bulk through, an org admin excludes `veracode` from it and gives `veracode` a ruleset of its own.
- Enterprise rulesets need an enterprise owner: Bulk reports them and changes nothing.
- Classic branch protection: the App is added to "Allow specified actors to bypass required pull requests" and to push restrictions. Required status checks there have no App bypass: an admin merges, or the rule moves to a ruleset.
- Needs Organization administration: write (org rulesets) and Repository administration: write (repo rulesets, branch protection).

### Existing teams

Teams already set in an org's workflows are kept, so a rollout never changes who sees existing results:
- A non-empty `teams:` in `veracode-policy-scan.yml` / `veracode-sandbox-scan.yml`, or `VERACODE_TEAMS` in a converted IaC workflow, is left as is (`kept_existing` in the report, with the old value under `teams_injection.existing`).
- A newly converted IaC workflow takes the teams already in the policy scan workflow (else the sandbox one), so all scan types of a repo use the same teams. Only files without teams get the resolved value.
- `--overwrite-teams` replaces every value with the resolved one (use it to move orgs to new teams).
- When the policy (else sandbox) workflow already has teams, `--create-teams` does not create the org-named team (`skipped_existing_teams`) and `--provision-service-accounts` puts the account in those existing team(s), which must exist on the platform. Orgs without teams get the resolved team (created with `--create-teams`). `--link-teams-to-workspaces` still uses the resolved value.

### Platform Team Creation (`--create-teams`)

Searches `/api/authn/v2/teams` for an exact name match and creates the team if missing (`created`, `already_exists`, or `error`). Always run alongside `--set-teams-*` so teams exist before scans run.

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

The dry run only reads Veracode. `sa-dry/expiring_service_accounts.csv` lists each org whose account isn't `ok` (`expiring`, `expired`, `no_credentials`, `missing`, `other_name`, `drift`), and `planned_changes.csv` lists the orgs whose secrets would be set. For each of those orgs the apply finds or creates the account in the team, generates a new key, tests it (retrying for about a minute while Veracode activates it), and only then writes the two org secrets, readable by the `veracode` repo only (`--secret-visibility`). With `--rotate-expiring-days 30`, orgs whose key has more than 30 days left and whose secrets exist are skipped.

**Rotate keys later**, with the same username; agent tokens and the IaC workflow are left alone:

```bash
FLAGS="--orgs-file orgs.txt --set-teams-auto --skip-iac-rbac --set-secrets --provision-service-accounts \
  --sa-username-template sa-gh-{org} --rotate-expiring-days 30 --skip-agent-token"
python bulk_integrator.py --dry-run $FLAGS --out rotate-dry
python bulk_integrator.py --apply --plan rotate-dry/plan.json $FLAGS --out rotate-apply
```

The same run is **2) Rotate** in the [guided run](#guided-run), and weekly in `rotate-keys.yml` ([App](examples/github-app/rotate-keys.yml), [PAT](examples/pat/rotate-keys.yml)). Drop `--rotate-expiring-days 30` to rotate every org's key. Orgs whose scan workflows have no team yet get it added; the dry run lists those files.

**One shared account instead:** leave out `--provision-service-accounts` and its options, and export `VERACODE_SA_API_ID`/`VERACODE_SA_API_KEY` of one account with `uploadapi`, `apisubmitanyscan`, `resultsapi` and `No Team Restrictions`.

### Link Teams to Workspaces (`--link-teams-to-workspaces`)

Grants each org's team visibility into its agent-based SCA workspace (`Manage Workspace > Teams > Add Teams`). Finds the workspace by **org name** and the team by the **resolved team value** (different names under `--team-prefix` are expected). Creates neither (`workspace_not_found` / `team_not_found`).

### IaC/Secrets RBAC

With a `--set-teams-*` flag, replaces the `veracode/container_iac_secrets_scanning` step in `veracode-iac-secrets-scan.yml` with a Veracode CLI step (`veracode scan ... --app-name "<org/repo>" --create-app --teams "<resolved teams>"`) so IaC/Secrets results appear under **Container & IaC Analysis** for the team instead of Security Leads only. Requires CLI 2.55.0+ from `tools.veracode.com` and a service account belonging to the assigned team (or with `noteamrestrictionapi`). Pass `--skip-iac-rbac` to leave the workflow untouched.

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

Copy one pair of workflows into `.github/workflows/` of a central platform repo that holds a clone of this repo (`bulk_integrator.py`, `bulk_integration/`, `requirements.txt`) and your `veracode.yml`:

|Workflow|Schedule|What it does|
|---|---|---|
|`onboard-new-orgs.yml` ([App](examples/github-app/onboard-new-orgs.yml), [PAT](examples/pat/onboard-new-orgs.yml))|Daily|Read-only dry run, then onboards only orgs that need it (no `veracode` repo or Veracode secrets missing; App version also: rollout App not installed, `veracode-workflow-app` missing). Onboarded orgs are not touched.|
|`rotate-keys.yml` ([App](examples/github-app/rotate-keys.yml), [PAT](examples/pat/rotate-keys.yml))|Weekly|Rotates per-org service account keys that are missing, expired or expire within 30 days, on orgs with a `veracode` repo. Leaves fresh keys, agent tokens and the IaC workflow alone.|

- **Secrets (App):** `VERACODE_ROLLOUT_APP_ID`, `VERACODE_ROLLOUT_APP_PRIVATE_KEY`, `VERACODE_API_ID`, `VERACODE_API_KEY`. **Secrets (PAT):** `VERACODE_ROLLOUT_PAT` (classic PAT of an owner of every org: `admin:org`, `repo`, `workflow`, plus `read:enterprise` with `ENTERPRISE_SLUG`; SSO-authorized), `VERACODE_API_ID`, `VERACODE_API_KEY`. A PAT can't install GitHub Apps: install `veracode-workflow-app` from `manual_install_links.csv` (artifact). Onboarding needs a human Veracode Administrator (SCA workspaces, agent tokens, team links); rotation also works with an API service account with the Admin API role. Neither workflow can renew its own Veracode key: renew it before it expires.
- **Variables:** `ENTERPRISE_SLUG` (required for App, optional for PAT: without it, the orgs the PAT's user belongs to), `VERACODE_SA_EMAIL_TEMPLATE`, and `VERACODE_SA_USERNAME_TEMPLATE`, which must be the username template the orgs were onboarded with. A different template creates a second account per org and moves the org secrets to it, so both workflows stop if it is not set.
- **Exclusions:** orgs listed in `exclude-orgs.txt` (one per line, `#` comments) at the repo root are never onboarded or rotated.
- **Manual runs:** both default to read-only (the step summary lists the orgs it would onboard, or the key audit); tick `apply` to make changes.
- Run summaries are shown in the job summary; `out/` folders are uploaded as artifacts.

-----

## veracode.yml

`--import-repo` (and `--fix-repos` without `--update-veracode-yml`) pushes the `veracode.yml` in the repo root. Default build-gating settings in that file:

|Section|`break_build_policy_findings`|`break_build_invalid_policy`|`break_build_on_error`|
|---|---|---|---|
|`veracode_static_scan` (`Veracode Recommended Medium + SCA`)|`false`|`false`|`false`|
|`veracode_sca_scan`|-|-|**`true`**|
|`veracode_iac_secrets_scan`|**`true`**|-|`false`|

> **Warning:** IaC policy findings and SCA scan errors **do break builds** with the included `veracode.yml`. Edit it *before* `--import-repo` if onboarding should not gate builds.

For the IaC/Secrets scan, `break_build_policy_findings` makes the step exit `3` when the application did not pass policy, and `break_build_on_error` makes it exit with the Veracode CLI's own error code (see [IaC/Secrets RBAC](#iacsecrets-rbac)).

Update `veracode.yml` across all orgs later (original kept in `default-veracode.yml`):

```bash
python bulk_integrator.py --apply --enterprise YOUR-ENTERPRISE --update-veracode-yml                    # latest release tag
python bulk_integrator.py --apply --enterprise YOUR-ENTERPRISE --update-veracode-yml --upstream-ref v1.2.3
python bulk_integrator.py --apply --enterprise YOUR-ENTERPRISE --update-veracode-yml /path/to/veracode.yml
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
1. **`--enterprise`**: `/enterprises/{enterprise}/apps/installable_organizations` in GitHub App mode, or GraphQL in PAT mode; filtered by `--orgs-file` if given.
2. **`--orgs-file`**: Used as the org list.
3. **Neither**: `/app/installations` in GitHub App mode, or `/user/orgs` in PAT mode.

In PAT mode, GraphQL timeouts (`502`/`504`) retry from the same cursor with halved page size (`100` -> `5`), and discovered count is compared against `totalCount` (warning on SAML SSO gaps). Review `out/orgs.txt` and pass a reviewed copy via `--orgs-file` before applying.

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
|`missing_workflow_app.csv`|Orgs without `veracode-workflow-app`.|
|`manual_install_links.csv`|Manual install URLs (for PAT runs or failed `--install-app` fallback).|
|`actions_allowlist_issues.csv`|Orgs whose Actions policy still blocks required Veracode actions.|
|`branch_rules.csv`|Rules on each `veracode` repo's `main`: `pr_merge` (Bulk merges its PR) or `blocked` (what it can't get past), plus `--add-app-bypass` changes and the previous bypass list.|
|`expiring_service_accounts.csv`|Dry-run SA audit: missing, drifted, expired, or expiring per-org service accounts.|
|`checkpoint.json`|Resume state for `--continue`.|
|`run_summary_<ts>.txt`|This run's execution summary, each failure grouped by kind with the orgs it hit, what needs a person but isn't a failure (app not installed, Actions allowlist incomplete, hand-edited IaC step, PRs to merge), and each failed org with its error lines.|
|`run_problems_<ts>.csv`|One row per org and problem: `organization,type(failed/attention),where,detail,log`.|
|`planned_changes.csv`, `planned_changes.diff`, `plan.json`|Dry run only: every change the apply would make, line by line, and the plan for `--apply --plan`. See [Dry Run, Plan and Apply](#dry-run-plan-and-apply).|
|`plan_check.csv`|`--apply --plan` only: each planned file change and whether it was made.|

|Report field|Values|
|---|---|
|`self_app_install.status`|`installed`, `already_installed`, `install_failed:<status>`|
|`veracode_repo.status`|`repo_exists`, `repo_exists_post_import_incomplete`, `repo_created_and_imported`, `repo_created_import_incomplete`, `repo_created_manual_import_required`, `missing`|
|`workflow_app.status`|`already_installed`, `installed`, `missing`, `suspended`, `install_failed:<status>`, `error`|
|`actions_allowlist.status`|`all_allowed`, `selected_ok`, `local_only`, `selected_missing`, `actions_disabled`, `repo_not_enabled`, `no_permission`, `error` (`fix_action` added when `--fix-actions-allowlist` runs)|
|`veracode_team_platform.action`|`created`, `already_exists`, `skipped_existing_teams`, `error`. Dry run: `would_create_if_missing`|
|`teams_injection.action`|`teams_updated_<N>_files`, `teams_kept_existing_<N>_files`, `teams_already_current`, `no_workflow_files_found`, `repo_not_ready`, `error:<msg>`|
|`teams_injection.files.<file>`|`converted` / `block_upgraded` / `block_customized` / `teams_updated_block_customized` (IaC), `teams_updated`, `kept_existing`, `already_current`, `not_found`, `action_step_not_found`, `uploadandscan_step_not_found`, `unrecognized_teams_value`, `invalid_yaml`, `failed:<status>`, `error:<msg>`|
|`log_problems`|The org's error/warning lines from the run.|
|`teams_injection.existing`|Teams each file had before the run (files without teams omitted).|
|`veracode_service_account.action` / `.status`|Apply: `created`, `updated`, `already_current`, `skipped_no_team`, `team_not_found`, `exists_under_other_name`, `error` (`credentials_action: fresh_skipped` when skipped by `--rotate-expiring-days`). Dry run: `ok`, `expiring`, `expired`, `no_credentials`, `missing`, `other_name`, `drift`, `error`|
|`secrets.status`|Apply: `set`, `partial`, `skipped_fresh`, `skipped`, `error`. Dry run: `all_exist`, `all_missing`, `partial`, `no_permission`|
|`veracode_team_workspace_link.action`|`linked`, `already_linked`, `workspace_not_found`, `team_not_found`, `error`. Dry run: `would_link_if_not_linked`|
|`veracode_yml_update.action`|`updated_with_backup`, `already_current`, `created`, `repo_not_found`, `repo_empty`, `backup_failed:<status>`, `invalid_yaml`, `put_failed:<status>`|
|`fix_repos.reimport_action`|`not_needed`, `would_reimport`, `reimported`, `git_not_available`, `reimport_main_not_visible`, `unknown:workflow_check_<status>`, `failed:<msg>`|

-----

## GitHub Enterprise Server

Add `--api-base https://HOST/api/v3 --web-base https://HOST` (or set `GITHUB_API_BASE` / `GITHUB_WEB_BASE`) to every command. Outbound access is required from the runner to `github.com` (`--import-repo`), `raw.githubusercontent.com` (`--update-veracode-yml` without `FILE`), and `api.veracode.com` / `api.veracode.eu` (or `VERACODE_API_BASE`).

-----

## Troubleshooting

|Symptom|Fix|
|---|---|
|`Set GITHUB_APP_ID and GITHUB_APP_PRIVATE_KEY, or GITHUB_TOKEN`|Export your GitHub App credentials or a classic PAT (`--token-env`).|
|`GitHub App lacks '...'` / `Enterprise installation token lacks ...`|Grant the permission on the App and **approve the updated permissions** on the enterprise/org installations.|
|`--install-app` / `--install-self requires GitHub App auth`|PATs cannot install GitHub Apps; configure an [enterprise-owned GitHub App](#github-enterprise-app-setup).|
|`--set-secrets requires pynacl`|`pip install pynacl`|
|`--set-secrets requires VERACODE_SA_API_ID and VERACODE_SA_API_KEY`|Export the shared service account pair, or pass `--provision-service-accounts --sa-email-template "..."`.|
|`--provision-service-accounts requires ...`|Pass `--set-secrets`, a `--set-teams-*` flag, and `--sa-email-template`.|
|`Failed to generate API credentials` / `Generated credentials failed smoke test`|Verify `VERACODE_API_ID`/`KEY` has Administrator or Admin API role, check role names (`GET /api/authn/v2/roles`), and test on 1 pilot org first.|
|`--link-teams-to-workspaces requires a teams mode`|Add a `--set-teams-*` flag.|
|No teams created although `--create-teams` was set|Add a `--set-teams-*` flag; without one `--create-teams` is ignored.|
|`workspace_not_found`|Run `--set-secrets` (without `--skip-agent-token`) first, or create a workspace named after the org.|
|`409 conflict after retry` / `protected branch`|Branch protection on `veracode/main` blocks direct pushes; relax the rule or apply via PR.|
|Scans fail with team/permission error|Ensure the Veracode team exists (`--create-teams`) and the org's service account is in that team (or has `noteamrestrictionapi` if shared).|
|IaC scan fails: `Veracode CLI ... Version 2.55.0 or later is required`|Check runner outbound access to `tools.veracode.com`.|
|Team cannot see IaC results|Confirm the team is assigned to the profile and users belong to the team; check **Container & IaC Analysis**.|
|`--plan was made with other options`|Run the apply with exactly the dry run's flags (the error lists the differing ones), or dry-run again with the new flags.|
|`not made: the file changed after the dry run` in `plan_check.csv`|Someone changed the file after the review: dry-run again, review the new diff, apply that plan.|
|`ModuleNotFoundError: No module named 'bulk_integration'`|Run `bulk_integrator.py` from a clone of the repo; copied on its own it can't find its package.|

-----

## Security Notes

- Default mode is read-only (`--dry-run`), and a dry run refuses any write that reaches the HTTP layer; changes require `--apply` and typed `yes` (or `--yes`, or matching `--continue`). `--plan` limits an apply to the reviewed changes.
- Admin Veracode credentials (`VERACODE_API_ID`/`KEY`) are never stored in GitHub.
- Service account credentials (from env vars or `--provision-service-accounts`) are encrypted in memory with each org's Actions public key (libsodium sealed box) and never written to disk or reports.
- Per-org service accounts are scoped strictly to their org's Veracode team (least privilege) and smoke-tested before overwriting GitHub secrets.
- All credentials come from environment variables.

For issues, include `out/audit_report_<timestamp>.json`, the platform (`GitHub.com`, GHEC, or GHES), and the command used.

-----

## Code Layout

`bulk_integrator.py` only starts `bulk_integration.cli`. Each module imports only from modules above it in this table.

|Module|Responsibility|
|---|---|
|`core.py`|Constants, environment helpers, team-name and YAML helpers|
|`output.py`|Per-org log buffer, progress display, run counters, CSV/JSON writers|
|`http.py`|One session, retries, GitHub and Veracode rate limiters, pagination, the dry-run write guard|
|`auth.py`|GitHub sign-in (`GitHubLogin`: App installation tokens per org and enterprise, or a PAT)|
|`github.py`|Git, repos, default branch, secrets, app installations, Actions allowlist|
|`discovery.py`|Org discovery: PAT, App installations, enterprise (GraphQL or Enterprise Apps API), `--orgs-file`|
|`veracode.py`|Veracode Identity (teams, users, API keys) and SCA (workspaces, agent tokens, links)|
|`delivery.py`|Writing files to the `veracode` repo: direct commit or Bulk's PR, branch rules, merge, bypass, `--plan` check|
|`workflows.py`|Teams in the scan workflows and the IaC/Secrets CLI step|
|`veracode_yml.py`|`veracode.yml` updates that keep each org's own settings|
|`repair.py`|Repo import and `--fix-repos`|
|`validation.py`|Startup credential checks|
|`plan.py`|`planned_changes.csv`, `planned_changes.diff`, `plan.json`, `plan_check.csv`|
|`run.py`|Run context, checkpoint, teams map, the per-org pipeline|
|`cli.py`|Options, `main`, guided run, summary and reports|

## Migrating from the Old Branches

`main` (PAT), `feat/multi-org-github-app-auth` (GitHub App) and `feat/separate-admin-api-creds` are one tool now. Flags are unchanged:
- `script.py` is now `bulk_integrator.py`: replace `python script.py` with `python bulk_integrator.py` in your commands and scheduled workflows.
- GitHub App when `GITHUB_APP_ID` and `GITHUB_APP_PRIVATE_KEY` are set, otherwise the PAT in `--token-env`. App-only flags (`--install-app`, `--install-self`, `--add-app-bypass`) stop with an error on a PAT.
- `VERACODE_ADMIN_API_ID/KEY` is optional: without it, Identity API calls use `VERACODE_API_ID/KEY`, as on `main` and the App branch.
- The scheduled examples moved to `examples/github-app/` and `examples/pat/`; the PAT onboarding guides are in `onboarding-guide/pat/`.
- `python bulk_integrator.py` with no options in a terminal starts the guided run; pass `--dry-run` for the old read-only report.
- Copying `bulk_integrator.py` alone doesn't work: use the whole repo.
- IaC steps Bulk already wrote keep their `managed by ... script.py` comment line; Bulk still recognizes them and doesn't rewrite them for the new name.
