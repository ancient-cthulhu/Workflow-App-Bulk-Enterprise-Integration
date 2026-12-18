# GitHub App Setup

An **enterprise-owned GitHub App** is the recommended way to sign in. Compared with a classic PAT it needs no per-org SAML SSO authorization, uses short-lived 1-hour installation tokens minted automatically, and unlocks the Enterprise Apps API: `--enterprise` discovery, `--install-self` and `--install-app`. Back to the [README](../README.md#authentication).

> **Ownership requirement:** GitHub only allows the **Enterprise organization installations** permission on an App **owned by the enterprise itself**. An App owned by a personal account or a single organization can't use `--install-app` or `--install-self`.

## 1. Create the App under your enterprise

Open `https://github.com/enterprises/YOUR-ENTERPRISE/settings/apps` (**Enterprise Settings > GitHub Apps > New GitHub App**):

|Setting|Value|
|---|---|
|GitHub App name|Any unique name (e.g. `veracode-rollout-app`)|
|Homepage URL|Your internal docs or central platform repo URL|
|Webhook|**Uncheck Active** (not used)|
|Where can this GitHub App be installed?|**Only on this account** (required for enterprise installation permissions)|

## 2. Grant permissions

Set these under **Permissions & events**. Startup validation checks both the App's permissions (`GET /app`) and the live enterprise installation token, and warns about any gap.

|Category|Permission (UI)|Access|API key|Needed for|
|---|---|---|---|---|
|Repository|Administration|Read and write|`administration`|Create the `veracode` repo, set its default branch to `main`; repo rulesets and branch protection for `--add-app-bypass`|
|Repository|Contents|Read and write|`contents`|Mirror import, `veracode.yml`, repo files|
|Repository|Metadata|Read-only *(automatic)*|`metadata`|Repo ID lookups for secret visibility and Actions repo enablement|
|Repository|Workflows|Read and write|`workflows`|Push and edit `.github/workflows/*` (`--import-repo`, `--set-teams-*`, `--fix-repos`)|
|Repository|Pull requests|Read and write|`pull_requests`|Open and merge Bulk's PR when `main` requires pull requests (without it the changes stay on the `veracode-bulk-integration` branch)|
|Organization|Administration|Read-only *(**Read and write** for `--fix-actions-allowlist`, `--add-app-bypass`)*|`organization_administration`|Check `veracode-workflow-app` and the Actions policy; write to fix `selected` allowlists, enable `veracode`, and add the App to org rulesets' bypass lists|
|Organization|Secrets|Read and write *(Read-only for dry runs)*|`organization_secrets`|Read and write `VERACODE_API_ID`, `VERACODE_API_KEY`, `VERACODE_AGENT_TOKEN`|
|Enterprise|Enterprise organization installations|Read and write *(Read-only for `--enterprise` discovery only)*|`enterprise_organization_installations`|`--enterprise` discovery, `--install-self`, `--install-app` (`veracode-workflow-app`)|

## 3. Generate a private key

On the App's **General** page, copy the **App ID**, then under **Private keys** click **Generate a private key** to download the `.pem` file.

## 4. Install the App

An enterprise installation and organization installations are separate scopes:

1. **On your enterprise account (once):** from the App's **Install App** tab. This gives the `Enterprise organization installations` token used by `--enterprise` discovery, `--install-self` and `--install-app`.
2. **On each target organization:** an enterprise installation gives no access inside child orgs. Either:
   - **Automatic (recommended):** pass `--install-self` on your `--apply` run. Orgs without the App get it installed (**All repositories**) and are processed in the same run.
   - **Manual:** install the App on each org with **All repositories**, so it can reach the `veracode` repo it creates.

> **Permissions added later** (for example Organization Administration upgraded to `Read and write` for `--fix-actions-allowlist`) must be approved on the enterprise and organization installations; until then their tokens keep the old permissions.

## 5. Configure and verify

```bash
export GITHUB_APP_ID=123456
export GITHUB_APP_PRIVATE_KEY=/path/to/app.private-key.pem   # or PEM text, or a one-line PEM with \n

# Read-only check of the App sign-in, the enterprise installation token and org discovery
python bulk_integrator.py --dry-run --enterprise YOUR-ENTERPRISE
```

## How tokens are used

- Tokens are minted per org (`GET /orgs/{org}/installation`, then `POST /app/installations/{id}/access_tokens`) and per enterprise (`GET /enterprises/{enterprise}/installation`), cached in memory, renewed 10 minutes before their 1-hour expiry, and minted again on a `401`.
- Without `--orgs-file` or `--enterprise`, a run targets every org the App is installed on (`GET /app/installations`).
- Without `--enterprise`, `--install-app` and `--install-self` use the enterprise the App is installed on.
- A run with `--install-app` and no other org-scoped apply flags doesn't need the rollout App on each org. Otherwise, orgs without it (and without `--install-self`) get a `github_app_auth` failure and are retried by `--continue`.
