# Veracode Bulk GitHub Integration: Enterprise Onboarding Guide

Follow this step-by-step guide to roll out the Veracode GitHub Workflow Integration across a **GitHub Enterprise** with minimal manual work and zero scan-breaking misconfigurations.

> **Rolling out to just one org or a short known list?** Use the [Per-Org Onboarding Guide](per-org-onboarding-guide.md) instead — it needs fewer permissions and only touches the orgs you list.

## Steps

1. **Prepare**: Set up your Enterprise GitHub App, Veracode credentials, and `veracode.yml` gating
2. **Discover & dry run**: Pull the enterprise org list and review it (read-only)
3. **Pilot 1 org**: Run the full automated command on a single org and verify a real scan
4. **Roll out**: Apply to your reviewed org list in parallel
5. **Verify & automate**: Confirm audit reports and enable the onboarding and key rotation workflows

-----

## Step 0: Before You Start

### Prerequisites

|Item|What you need|Environment variable|
|---|---|---|
|Enterprise GitHub App *(recommended)*|Owned by and installed on your enterprise (see [GitHub Enterprise App Setup](../docs/github-app-setup.md)). Unlocks `--enterprise` discovery, `--install-self`, `--install-app`, and `--fix-actions-allowlist` with no PAT SAML SSO gaps.|`GITHUB_APP_ID`, `GITHUB_APP_PRIVATE_KEY`|
|GitHub PAT *(fallback)*|Classic PAT with `read:enterprise`, `admin:org`, `repo`, `workflow`, SSO-authorized per org. Cannot use `--install-self` or `--install-app`.|`GITHUB_TOKEN`|
|Veracode admin credentials|API ID/key of a **human user** with the **Administrator** role (required for SCA workspaces and agent tokens; never stored in GitHub).|`VERACODE_API_ID`, `VERACODE_API_KEY`|
|Per-org service account email *(recommended)*|One shared address, or a template with `{org}`/`{team}` (e.g. `appsec+veracode-{org}@company.com`). Veracode sends a welcome email per new account — add a mail filter on `to:appsec+veracode-`.|`VERACODE_SA_EMAIL_TEMPLATE`|
|Shared SA *(optional alternative)*|Only if not using `--provision-service-accounts`. **Must** have `uploadapi`, `apisubmitanyscan`, `resultsapi`, **and** `No Team Restrictions` (`noteamrestrictionapi`).|`VERACODE_SA_API_ID`, `VERACODE_SA_API_KEY`|
|Python & Git|Python 3.9+ and `git` (>= 2.31) on `PATH` with outbound access to `github.com`|-|

### Check `veracode.yml` Build Gating First

`--import-repo` copies the local [veracode.yml](../veracode.yml) into every org's `veracode` repo. By default, **SCA scan errors (`break_build_on_error: true`) and IaC policy findings (`break_build_policy_findings: true`) break builds** while Static gating is off. Edit [veracode.yml](../veracode.yml) *before* Step 2 if you want zero build gating during initial rollout.

### Install & Export

```bash
git clone https://github.com/ancient-cthulhu/Workflow-App-Bulk-Enterprise-Integration.git
cd Workflow-App-Bulk-Enterprise-Integration
pip install -r requirements.txt

export GITHUB_APP_ID="123456"
export GITHUB_APP_PRIVATE_KEY="/path/to/app.private-key.pem"
# PAT fallback instead of App: export GITHUB_TOKEN="..."

export VERACODE_API_ID="admin_api_id"
export VERACODE_API_KEY="admin_api_key"
export VERACODE_SA_EMAIL_TEMPLATE="appsec+veracode-{org}@company.com"
# Only if using a shared SA instead of --provision-service-accounts:
# export VERACODE_SA_API_ID="service_account_api_id"
# export VERACODE_SA_API_KEY="service_account_api_key"
```

> Not supported in the Veracode US Federal Region. On GHES, add `--api-base https://HOST/api/v3 --web-base https://HOST` to every command.

-----

## Step 1: Discover Orgs & Dry Run (Read-Only)

```bash
python bulk_integrator.py --dry-run --enterprise YOUR-ENTERPRISE --workers 5
```

- **GitHub App mode:** discovers orgs via `/enterprises/{enterprise}/apps/installable_organizations`.
- **PAT mode:** discovers via GraphQL (auto-halving page size on `502`/`504`) and checks `totalCount` for SAML SSO gaps.

Copy `out/orgs.txt` outside `out/` and review it — **never edit `out/orgs.txt` in place**, because every dry run overwrites it:

```bash
cp out/orgs.txt rollout-orgs.txt
# Remove any orgs you do not want to onboard yet
```

### Choose How Veracode Teams Are Named

Every org needs a Veracode team so scan results land with the right people (and never silently fail or fall back to Security Leads only). Pick **one**:

|Flag|Resolved team name|Best for|
|---|---|---|
|`--set-teams-auto`|The org name (`acme-dev`)|Simplest; 1:1 org-to-team mapping|
|`--set-teams-file out/teams_map.csv`|CSV value; blank rows get no team|Custom team names per org|
|`--set-teams-hybrid out/teams_map.csv`|CSV value, or org name if blank|Mostly org names with a few exceptions|

- Optional: add `--team-prefix "gh-"` to prefix every team (`gh-acme-dev`).
- **Important:** Use **one team per row** in `teams_map.csv` — `--create-teams`, `--provision-service-accounts`, and `--link-teams-to-workspaces` treat the value as a single team name.
- `out/teams_map.csv` is only generated when missing; delete it to regenerate after the org list changes.

-----

## Step 2: Pilot on 1 Org First

Before touching every org in your enterprise, test the entire pipeline on **one org** (this confirms your GitHub App permissions, Veracode roles, headless service-account credential generation, and `+` email routing):

```bash
echo "your-pilot-org" > pilot.txt
FLAGS="--enterprise YOUR-ENTERPRISE --install-self --import-repo --install-app --fix-actions-allowlist \
  --set-teams-auto --create-teams --link-teams-to-workspaces \
  --set-secrets --provision-service-accounts --sa-username-template sa-gh-{org} --rotate-expiring-days 30"
python bulk_integrator.py --dry-run --orgs-file pilot.txt $FLAGS --out pilot-dry
python bulk_integrator.py --apply --orgs-file pilot.txt $FLAGS --out pilot-apply
```

Read `pilot-dry/planned_changes.csv` (file changes line by line in `planned_changes.diff`) before the apply. The guided run does the same: `python bulk_integrator.py`, **1) Onboard orgs**, then type the pilot org.

Then check the pilot org:
1. Open `pilot-apply/audit_report_<timestamp>.json` and confirm:
   - `veracode_repo.present: true`
   - `workflow_app.installed: true`
   - `actions_allowlist.status`: `all_allowed` or `selected_ok`
   - `veracode_team_platform.action`: `created` or `already_exists`
   - `veracode_service_account.credentials_verified: true`
   - `secrets.status`: `set`
   - `veracode_team_workspace_link.action`: `linked` or `already_linked`
2. Open a GitHub Issue in any repo in `your-pilot-org` titled **`Veracode All Scans`** and confirm Static, SCA, and IaC workflows run and report under the Veracode team.

> **Service accounts:** `VERACODE_SA_EMAIL_TEMPLATE` (Step 0) is required; keep `--sa-username-template` the same on every later run ([Per-Org Service Accounts](../README.md#per-org-service-accounts---provision-service-accounts)).
>
> **Using a shared SA instead?** Remove `--provision-service-accounts --sa-username-template sa-gh-{org} --rotate-expiring-days 30`, and export `VERACODE_SA_API_ID`/`KEY`.
>
> **Using a PAT?** Remove `--install-self` and `--install-app`, then install `veracode-workflow-app` from `pilot-apply/manual_install_links.csv`.

-----

## Step 3: Full Enterprise Rollout

Once the pilot scan succeeds, run the same two commands against your reviewed `rollout-orgs.txt` with `--workers 5`:

```bash
python bulk_integrator.py --dry-run --orgs-file rollout-orgs.txt $FLAGS --workers 5 --out rollout-dry
python bulk_integrator.py --apply --orgs-file rollout-orgs.txt $FLAGS --workers 5 --out rollout-apply
```

### What Each Flag Guarantees

|Flag|What it does|What breaks if you omit it|
|---|---|---|
|`--install-self`|Self-installs your rollout GitHub App on orgs missing it|Orgs without the rollout App fail with `github_app_auth: not_installed`|
|`--import-repo`|Creates private `veracode` repo, imports workflows, sets `main`, adds `veracode.yml`|No workflows exist; nothing scans|
|`--install-app`|Installs `veracode-workflow-app` (`All repositories`) via Enterprise Apps API|App must be installed manually from `manual_install_links.csv`|
|`--fix-actions-allowlist`|Merges Veracode patterns into `selected` policies & enables `veracode` repo|Workflows fail to start on orgs with `selected` allowlists|
|`--set-teams-*`|Writes `teams:` into Static workflows and enables IaC/Secrets CLI RBAC|Results are unassigned; IaC/Secrets results hidden from devs|
|`--create-teams`|Creates the Veracode team before workflows/SAs reference it|**Scans and SA provisioning fail** because the team does not exist|
|`--set-secrets`|Creates SCA workspace + agent token and writes org Actions secrets|Scans fail with missing credentials|
|`--provision-service-accounts`|Creates/updates per-org `sa-gh-{org}` scoped to its team, generates + verifies HMAC creds|All orgs share one broad service account credential|
|`--sa-email-template` / `VERACODE_SA_EMAIL_TEMPLATE`|Email Veracode sends each new service account's welcome mail to (one address, or with `{org}`)|`--provision-service-accounts` stops at startup|
|`--sa-username-template sa-gh-{org}`|Names each org's service account; later runs and rotation find it by this name|With another name later, Bulk stops for orgs whose account has the old name|
|`--rotate-expiring-days 30`|Rotates only missing, expired, or expiring (`<= 30d`) keys; skips fresh orgs|Every re-run needlessly rotates fresh credentials|
|`--link-teams-to-workspaces`|Links each org's team to its SCA workspace|Team members cannot see SCA agent-based results|
|`--workers 5`|Runs 5 orgs in parallel (~70 orgs/hour cap due to GitHub write limits)|Sequential (~1 org at a time)|

If the run is interrupted or any org fails (exit code `3` or `130`), re-run the same apply command with `--continue`.

-----

## Step 4: Verify & Clear Remaining Manual Items

Re-run the Step 3 dry run with `--out verify-dry`; `verify-dry/planned_changes.csv` should list nothing:

```bash
python bulk_integrator.py --dry-run --orgs-file rollout-orgs.txt $FLAGS --workers 5 --out verify-dry
```

Check the output CSVs in `verify-dry/`:
- `missing_veracode_repo.csv` — should be empty.
- `missing_workflow_app.csv` — should be empty (with PAT mode, send org owners their links from `manual_install_links.csv`).
- `actions_allowlist_issues.csv` — any remaining rows are `local_only` or `actions_disabled` (never weakened automatically); update those in `Settings > Actions > General`.
- `expiring_service_accounts.csv` — should be empty.

-----

## Step 5: Ongoing Maintenance & Automation

### Option A: Unattended Workflows (Recommended)

Copy [examples/onboard-new-orgs.yml](../examples/github-app/onboard-new-orgs.yml) and [examples/rotate-keys.yml](../examples/github-app/rotate-keys.yml) into `.github/workflows/` of a central platform repo and set the secrets and variables listed at the top of each file (see [Automated Ongoing Maintenance](../README.md#automated-ongoing-maintenance)):
- **Daily:** onboards orgs that aren't onboarded yet; already onboarded orgs are not touched.
- **Weekly:** rotates only per-org service account keys that are missing, expired or expire within 30 days.

### Option B: Manual Operations Quick Reference

|Situation|Command|
|---|---|
|Interrupted or partial failures|The Step 3 apply command + `--continue`|
|Onboard new orgs only (no `veracode` repo yet)|`python bulk_integrator.py` → **1) Onboard orgs** (default: every org not onboarded yet), or the Step 3 commands with `--new-orgs-only` instead of `--orgs-file`|
|Rotate expiring per-org SA keys|`python bulk_integrator.py` → **3) Rotate**, or the commands under *Rotate keys later* in [Per-Org Service Accounts](../README.md#per-org-service-accounts---provision-service-accounts)|
|Fix whatever is missing in every org (repo, app, allowlist, teams, secrets)|`python bulk_integrator.py` → **2) Fix orgs**, or the Step 3 commands without `--orgs-file`: each step changes only what's missing|
|Rotate a shared SA|Export new `VERACODE_SA_API_ID`/`KEY`, then `--apply --orgs-file rollout-orgs.txt --set-secrets --skip-agent-token`|
|Rotate only SCA agent tokens (leave service accounts and API keys untouched)|`--dry-run --orgs-file rollout-orgs.txt --agent-token-only`, then `--apply --orgs-file rollout-orgs.txt --agent-token-only`|
|Repair existing repos (default branch, `veracode.yml`, teams)|`--dry-run --fix-repos --orgs-file rollout-orgs.txt`, then `--apply --fix-repos ...` (mutually exclusive with `--import-repo`)|
|Enable static build gating later|Edit `veracode.yml`, then `--apply --orgs-file rollout-orgs.txt --update-veracode-yml my-veracode.yml`|

If something fails, keep `out/audit_report_<timestamp>.json`, the exact command, and whether you are on GitHub.com or GHES.
