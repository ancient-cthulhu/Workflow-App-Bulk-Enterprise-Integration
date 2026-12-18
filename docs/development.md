# Code Layout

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
