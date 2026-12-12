# Veracode Bulk GitHub Workflow Integration

`script.py` automates rolling out and maintaining the [Veracode GitHub Workflow Integration](https://github.com/veracode/github-actions-integration) across GitHub organizations. In one idempotent, resumable pass per org it can self-install your rollout GitHub App, create and import the `veracode` repo, install `veracode-workflow-app`, fix `selected` Actions allowlists, create Veracode teams, wire teams into scan workflows, provision and rotate per-org team-scoped Veracode API service accounts, set org Actions secrets and SCA workspaces, and link teams to workspaces.

> Community tool, not officially supported by Veracode. Not supported in the Veracode US Federal Region.

## Start Here: Pick Your Guide

New to this tool? Follow the step-by-step guide that matches your scope:

|Scenario|Guide|Auth|Automation level|
|---|---|---|---|
|Roll out across a GitHub Enterprise (or central platform team)|[Enterprise Onboarding Guide](onboarding-guide/enterprise-onboarding-guide.md)|Enterprise GitHub App *(recommended)*|Zero-click: self-installs apps, fixes `selected` allowlists, provisions & rotates per-org Veracode service accounts|
|Roll out to one org or a known list of orgs|[Per-Org Onboarding Guide](onboarding-guide/per-org-onboarding-guide.md)|GitHub App or classic PAT|Scoped strictly to your `orgs.txt`|
|Ongoing new-org onboarding + monthly key rotation|[examples/scheduled-maintenance.yml](examples/scheduled-maintenance.yml)|Enterprise GitHub App|Unattended GitHub Actions cron|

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
8. **Pilot 1 org first:** Always test your full command against a 1-org `pilot.txt` before rolling out to the whole enterprise.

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
|`veracode.yml` next to `script.py`|`--import-repo` and `--fix-repos`|
|Enterprise GitHub App *(recommended)* or classic PAT|GitHub API access (see [GitHub Enterprise App Setup](#github-enterprise-app-setup) / [GitHub Token](#github-token-pat-fallback))|
|Veracode Administrator account|Veracode API flags (see [Credentials](#credentials))|

```bash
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
     --install-self \
     --import-repo \
     --install-app \
     --fix-actions-allowlist \
     --set-teams-auto \
     --create-teams \
     --set-secrets \
     --provision-service-accounts \
     --rotate-expiring-days 30 \
     --link-teams-to-workspaces
   ```

4. **Roll out to all reviewed orgs:** Swap `pilot.txt` for `rollout-orgs.txt` and add `--workers 5`. If interrupted, re-run the same command with `--continue`.

5. **Verify:** Re-run the dry run (with `--set-teams-auto --provision-service-accounts --rotate-expiring-days 30`) and open an issue titled `Veracode All Scans` in a repo to confirm scans run end-to-end.

> **Using a shared service account instead?** Omit `--provision-service-accounts` and export `VERACODE_SA_API_ID`/`VERACODE_SA_API_KEY` (with `No Team Restrictions`).
>
> **Using a classic PAT instead of a GitHub App?** Omit `--install-self` and `--install-app`, and install `veracode-workflow-app` manually from `out/manual_install_links.csv`.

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
|Repository|Administration|Read and write|`administration`|Create `veracode` repo, set default branch to `main`|
|Repository|Contents|Read and write|`contents`|Mirror import, `veracode.yml`, repo files|
|Repository|Metadata|Read-only *(auto)*|`metadata`|Repo ID lookups for secret visibility and Actions repo enablement|
|Repository|Workflows|Read and write|`workflows`|Push/edit `.github/workflows/*` (`--import-repo`, `--set-teams-*`, `--fix-repos`)|
|Repository|Pull requests|Read and write|`pull_requests`|Open the fallback PR when `main` requires pull requests (without it the changes stay on the `veracode-bulk-integration` branch)|
|Organization|Administration|Read-only *(**Read and write** for `--fix-actions-allowlist`)*|`organization_administration`|Check `veracode-workflow-app` & Actions policy (write to auto-fix `selected` allowlists and enable `veracode`)|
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
python script.py --enterprise YOUR-ENTERPRISE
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
|`--dry-run` *(default)*|Read-only. Reports state and writes output files (plus SA expiry audit if `--provision-service-accounts` or `--rotate-expiring-days` is passed).|
|`--apply`|Makes changes for the action flags given. Asks for `yes` unless `--yes` is set or `--continue` resumes from a matching checkpoint.|

### Action flags (need `--apply`, except `--fix-repos` and dry-run SA audit)

|Flag|Description|
|---|---|
|`--import-repo`|Create and import the `veracode` repo. See [What Runs Per Org](#what-runs-per-org-execution-order).|
|`--install-self`|Install this rollout GitHub App itself (`repository_selection: all`) onto any org missing it via the Enterprise Apps API, then process that org in the same run.|
|`--install-app`|Install `veracode-workflow-app` (`repository_selection: all`) on orgs missing it via the Enterprise Apps API. Requires enterprise-installed GitHub App auth.|
|`--app-client-id CLIENT_ID`|Override the target app `client_id` for `--install-app` (default: auto-resolved from `GET /apps/veracode-workflow-app`).|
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
|`--update-veracode-yml [FILE]`|Push `veracode.yml` to every org after backing up the current file as `default-veracode.yml`. Omit `FILE` to fetch from upstream at `--upstream-ref`.|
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

When `main` rejects direct commits (branch protection or a ruleset requiring pull requests), the workflow, teams and `veracode.yml` changes go to the `veracode-bulk-integration` branch and one PR per org is opened into `main`. Re-runs reuse the open PR and skip files already on the branch. The PRs are listed in `pr_fallbacks.csv`; merge them to apply.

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

With a `--set-teams-*` flag, replaces the `veracode/container_iac_secrets_scanning` step in `veracode-iac-secrets-scan.yml` with a Veracode CLI step (`veracode scan ... --app-name "<org/repo>" --create-app --teams "<resolved teams>"`) so IaC/Secrets results appear under **Container & IaC Analysis** for the team instead of Security Leads only. Requires CLI 2.55.0+ from `tools.veracode.com` and a service account belonging to the assigned team (or with `noteamrestrictionapi`). Pass `--skip-iac-rbac` to leave the workflow untouched.

-----

## Automated Ongoing Maintenance

Copy [examples/scheduled-maintenance.yml](examples/scheduled-maintenance.yml) into `.github/workflows/` of a central platform repo to run unattended on a monthly schedule (plus manual dry-run / apply triggers):

- Automatically onboards newly created enterprise orgs (`--install-self --import-repo --install-app --fix-actions-allowlist --set-teams-auto --create-teams --set-secrets --provision-service-accounts --link-teams-to-workspaces`).
- Rotates only per-org Veracode service account keys expiring within 30 days (`--rotate-expiring-days 30`), leaving healthy orgs untouched.
- Uploads `out/` audit reports and CSVs as workflow artifacts.

-----

## veracode.yml

`--import-repo` (and `--fix-repos` without `--update-veracode-yml`) pushes the `veracode.yml` next to `script.py`. Default build-gating settings in that file:

|Section|`break_build_policy_findings`|`break_build_invalid_policy`|`break_build_on_error`|
|---|---|---|---|
|`veracode_static_scan` (`Veracode Recommended Medium + SCA`)|`false`|`false`|`false`|
|`veracode_sca_scan`|-|-|**`true`**|
|`veracode_iac_secrets_scan`|**`true`**|-|`false`|

> **Warning:** IaC policy findings and SCA scan errors **do break builds** with the included `veracode.yml`. Edit it *before* `--import-repo` if onboarding should not gate builds.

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
|`veracode.yml`|Adds if missing; with `--update-veracode-yml`, also replaces existing (backing up to `default-veracode.yml`).|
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
|`expiring_service_accounts.csv`|Dry-run SA audit: missing, drifted, expired, or expiring per-org service accounts.|
|`checkpoint.json`|Resume state for `--continue`.|

|Report field|Values|
|---|---|
|`self_app_install.status`|`installed`, `already_installed`, `install_failed:<status>`|
|`veracode_repo.status`|`repo_exists`, `repo_exists_post_import_incomplete`, `repo_created_and_imported`, `repo_created_import_incomplete`, `repo_created_manual_import_required`, `missing`|
|`workflow_app.status`|`already_installed`, `installed`, `missing`, `suspended`, `install_failed:<status>`, `error`|
|`actions_allowlist.status`|`all_allowed`, `selected_ok`, `local_only`, `selected_missing`, `actions_disabled`, `repo_not_enabled`, `no_permission`, `error` (`fix_action` added when `--fix-actions-allowlist` runs)|
|`veracode_team_platform.action`|`created`, `already_exists`, `error`|
|`teams_injection.action`|`teams_updated_<N>_files`, `teams_kept_existing_<N>_files`, `teams_already_current`, `no_workflow_files_found`, `repo_not_ready`, `error:<msg>`|
|`teams_injection.files.<file>`|`converted` (IaC), `teams_updated`, `kept_existing`, `already_current`, `not_found`, `action_step_not_found`, `uploadandscan_step_not_found`, `unrecognized_teams_value`, `invalid_yaml`, `failed:<status>`, `error:<msg>`|
|`teams_injection.existing`|Teams each file had before the run (files without teams omitted).|
|`veracode_service_account.action` / `.status`|Apply: `created`, `updated`, `already_current`, `skipped_no_team`, `team_not_found`, `error` (`credentials_action: fresh_skipped` when skipped by `--rotate-expiring-days`). Dry run: `ok`, `expiring`, `expired`, `no_credentials`, `missing`, `drift`, `error`|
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

-----

## Security Notes

- Default mode is read-only (`--dry-run`); changes require `--apply` and typed `yes` (or `--yes`, or matching `--continue`).
- Admin Veracode credentials (`VERACODE_API_ID`/`KEY`) are never stored in GitHub.
- Service account credentials (from env vars or `--provision-service-accounts`) are encrypted in memory with each org's Actions public key (libsodium sealed box) and never written to disk or reports.
- Per-org service accounts are scoped strictly to their org's Veracode team (least privilege) and smoke-tested before overwriting GitHub secrets.
- All credentials come from environment variables.

For issues, include `out/audit_report_<timestamp>.json`, the platform (`GitHub.com`, GHEC, or GHES), and the command used.
