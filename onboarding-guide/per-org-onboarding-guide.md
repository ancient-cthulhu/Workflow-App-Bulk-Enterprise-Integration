# Veracode Bulk GitHub Integration: Per-Org Onboarding Guide

Use this guide when onboarding **one org or a known list of orgs**. You only touch the orgs in your `orgs.txt` file and do not need enterprise-wide discovery.

> **Onboarding a whole GitHub Enterprise?** Use the [Enterprise Onboarding Guide](enterprise-onboarding-guide.md) instead.

## Main Steps (4 Steps)

1. **Prepare**: Set up credentials, review `veracode.yml` gating, and build `orgs.txt`
2. **Dry run**: Read-only audit of your orgs and team naming choice
3. **Onboarding run**: One apply with all required flags (no missing teams or broken scans)
4. **Verify**: Confirm everything is green and trigger one test scan

-----

## Step 0: Before You Start

|Item|What you need|Environment variable|
|---|---|---|
|GitHub App *(recommended)*|Installed on each target org (**All repositories**). If owned by and installed on your enterprise (see [GitHub Enterprise App Setup](../README.md#github-enterprise-app-setup)), also unlocks `--install-self` and `--install-app`.|`GITHUB_APP_ID`, `GITHUB_APP_PRIVATE_KEY`|
|GitHub PAT *(fallback)*|Classic PAT with `admin:org`, `repo`, `workflow`, belonging to an **owner** of every org in `orgs.txt`. Authorize SSO per org if SAML is enforced. Cannot use `--install-self` or `--install-app`.|`GITHUB_TOKEN`|
|Veracode admin credentials|API ID/key of a **human user** with the **Administrator** role (needed for SCA workspaces & agent tokens; never stored in GitHub).|`VERACODE_API_ID`, `VERACODE_API_KEY`|
|Per-org SA email *(recommended)*|Email template for `--provision-service-accounts` (e.g. `appsec+veracode-{org}@company.com`). Creates one team-scoped API service account per org (`sa-gh-{org}`).|`VERACODE_SA_EMAIL_TEMPLATE`|
|Shared placeholder SA *(alternative)*|Only if not using `--provision-service-accounts`. **Must** have `uploadapi`, `apisubmitanyscan`, `resultsapi`, **and** `No Team Restrictions` (`noteamrestrictionapi`) — or be a member of every team being assigned.|`VERACODE_SA_API_ID`, `VERACODE_SA_API_KEY`|
|Python & Git|Python 3.9+ and `git` (>= 2.31) on `PATH` with outbound access to `github.com`|-|

### Check `veracode.yml` Build Gating First

`--import-repo` pushes the local [veracode.yml](../veracode.yml). By default, **SCA scan errors (`break_build_on_error: true`) and IaC policy findings (`break_build_policy_findings: true`) break builds** while Static gating is off. Edit [veracode.yml](../veracode.yml) *before* Step 2 if onboarding should not gate builds.

```bash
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

### Build Your `orgs.txt`

Create `orgs.txt` with one org login per line (`#` comments ignored; one line for a single org):

```text
# Payments business unit
acme-payments
acme-payments-mobile
```

Don't know your org list? Run `python script.py` (read-only) to write all visible orgs to `out/orgs.txt`, copy it outside `out/`, and trim it to only the orgs you own:

```bash
python script.py
cp out/orgs.txt orgs.txt
```

**Avoid these mistakes with `orgs.txt`:**
- **Membership is not ownership** (PAT mode): remove any orgs where you are not an owner.
- **Never edit `out/orgs.txt` in place:** every dry run overwrites `out/orgs.txt`.
- **Always pass `--orgs-file orgs.txt` on `--apply`:** without it, apply targets every org your App/PAT can see.

-----

## Step 1: Dry Run & Team Naming

```bash
python script.py --orgs-file orgs.txt
```

Review `out/`:
- `missing_veracode_repo.csv` — orgs needing the `veracode` repo (Step 2 creates them).
- `actions_allowlist_issues.csv` — orgs blocking required Veracode actions (`--fix-actions-allowlist` fixes `selected` policies; `local_only` / `actions_disabled` must be changed in `Settings > Actions > General`).
- `manual_install_links.csv` — manual install links for `veracode-workflow-app` (only needed if you are not using `--install-app`).
- `teams_map.csv` — created only if missing; fill in the `teams` column if teams are not named after orgs.

Pick **one** team naming flag:

|Flag|Resolved team name|Best for|
|---|---|---|
|`--set-teams-auto`|The org name (`acme-payments`)|Simplest; 1:1 org-to-team|
|`--set-teams-file out/teams_map.csv`|CSV value; blank rows get no team|Custom team names|
|`--set-teams-hybrid out/teams_map.csv`|CSV value, or org name if blank|Mostly org names with exceptions|

Add `--team-prefix "gh-"` if your Veracode teams use a prefix (`gh-acme-payments`). Use **one team per row** in `teams_map.csv` when using `--create-teams`, `--provision-service-accounts`, or `--link-teams-to-workspaces`.

-----

## Step 2: Onboarding Run

### With an Enterprise GitHub App (Fully Automated)

```bash
python script.py --apply \
  --orgs-file orgs.txt \
  --install-self \
  --import-repo \
  --install-app \
  --fix-actions-allowlist \
  --set-teams-auto \
  --create-teams \
  --set-secrets \
  --provision-service-accounts \
  --rotate-expiring-days 30 \
  --link-teams-to-workspaces \
  --workers 3
```

### With a Classic PAT (or Shared Service Account)

```bash
python script.py --apply \
  --orgs-file orgs.txt \
  --import-repo \
  --fix-actions-allowlist \
  --set-teams-auto \
  --create-teams \
  --set-secrets \
  --link-teams-to-workspaces \
  --workers 3
```

Swap `--set-teams-auto` for `--set-teams-file out/teams_map.csv` or `--set-teams-hybrid out/teams_map.csv` if needed. The script prints a summary and waits for you to type `yes`.

### Why Every Flag Matters

|Flag|What it does|What goes wrong without it|
|---|---|---|
|`--apply` + `--orgs-file orgs.txt`|Applies changes strictly to your org list|Without `--apply`: dry run. Without `--orgs-file`: hits every visible org|
|`--import-repo`|Creates private `veracode` repo, imports workflows, sets `main`, adds `veracode.yml`|No workflows exist; nothing scans|
|`--install-self` / `--install-app`|Installs rollout App and `veracode-workflow-app` via Enterprise Apps API|Must install manually (`out/manual_install_links.csv`)|
|`--fix-actions-allowlist`|Merges Veracode patterns into `selected` policies & enables `veracode` repo|Workflows blocked on orgs with `selected` Actions policies|
|`--set-teams-*`|Adds `teams:` to Static workflows and enables CLI RBAC on IaC/Secrets|Scan results unassigned; IaC/Secrets hidden from devs|
|`--create-teams`|Creates each team on Veracode before workflows/SAs reference it|**Scans and SA provisioning fail** because the team does not exist|
|`--set-secrets`|Creates SCA workspace + agent token and writes org Actions secrets|Scans fail with missing credentials|
|`--provision-service-accounts`|Creates/updates per-org `sa-gh-{org}` scoped to its team, generates + verifies HMAC creds|All orgs share the single `VERACODE_SA_API_*` account|
|`--rotate-expiring-days 30`|Rotates only missing, expired, or expiring (`<= 30d`) keys; skips fresh orgs|Re-runs rotate fresh credentials unnecessarily|
|`--skip-agent-token`|Writes only `VERACODE_API_ID` / `VERACODE_API_KEY`|Re-running `--set-secrets` also rotates `VERACODE_AGENT_TOKEN`|
|`--link-teams-to-workspaces`|Links each org's team to its SCA workspace|Team cannot see agent-based SCA results|

-----

## Step 3: Verify & Test a Scan

If you used a **PAT** (without `--install-app`), open each link in `out/manual_install_links.csv` as an org owner and install `veracode-workflow-app` on **All repositories**.

Then re-run the dry run:

```bash
python script.py --orgs-file orgs.txt \
  --set-teams-auto --provision-service-accounts --rotate-expiring-days 30
```

*(Omit `--provision-service-accounts --rotate-expiring-days 30` if using a shared SA.)*

An org is ready when `out/audit_report_<timestamp>.json` shows:
- [ ] `veracode_repo.present`: `true`
- [ ] `workflow_app.installed`: `true`
- [ ] `actions_allowlist.status`: `all_allowed` or `selected_ok`
- [ ] `secrets.status`: `all_exist`
- [ ] `veracode_team_platform.action`: `created` or `already_exists` *(Step 2 report)*
- [ ] `veracode_team_workspace_link.action`: `linked` or `already_linked` *(Step 2 report)*
- [ ] `veracode_service_account.credentials_verified`: `true` *(Step 2 report, if using per-org SAs)*

**End-to-end proof:** Open an issue in any repository in the org with the title **`Veracode All Scans`** and confirm Static, SCA, and IaC scans complete and show under the Veracode team.

-----

## After Onboarding

Every operation is safe to re-run. Keep the same `--orgs-file` and teams flag you used in Step 2.

|Situation|What to run|
|---|---|
|Run was interrupted or had failures|Same Step 2 command + `--continue`|
|Start from a specific org|Same Step 2 command + `--skip-to ORG`|
|Repos look wrong (default branch, `veracode.yml`, teams)|`--dry-run --fix-repos --orgs-file orgs.txt`, then `--apply --fix-repos` with your teams flag|
|Turn on static build gating later|Edit `veracode.yml`, then `--apply --orgs-file orgs.txt --update-veracode-yml my-veracode.yml`|
|Cut over from placeholder SA to per-org SAs|`--apply --orgs-file orgs.txt --set-teams-auto --set-secrets --provision-service-accounts --sa-email-template "appsec+veracode-{org}@company.com" --skip-agent-token`|
|Rotate expiring per-org SA keys|`--apply --orgs-file orgs.txt --set-teams-auto --set-secrets --provision-service-accounts --sa-email-template "appsec+veracode-{org}@company.com" --rotate-expiring-days 30 --skip-agent-token`|
|Rotate shared SA credentials|Export new `VERACODE_SA_API_ID`/`KEY`, then `--apply --orgs-file orgs.txt --set-secrets --skip-agent-token`|
|Onboard additional orgs|Put **only the new orgs** in a new file (or pass `--rotate-expiring-days 30` with `--provision-service-accounts` so existing orgs are untouched)|

If something fails, keep `out/audit_report_<timestamp>.json` and the exact command you ran.
