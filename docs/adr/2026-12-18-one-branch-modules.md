# One branch, split into modules

Date: 2026-12-18

## Context

The tool lived in three branches: `main` (PAT), `feat/multi-org-github-app-auth` (GitHub App) and
`feat/separate-admin-api-creds` (App plus separate Veracode admin credentials). 251 of 284 top-level functions were
identical; the App branch already fell back to a PAT, and the admin branch only added optional
`VERACODE_ADMIN_API_ID/KEY` for Identity API calls. Every change was ported three times by hand, and the copies
drifted (a credential check existed only on `main`).

## Decision

- One branch carries every feature. GitHub sign-in is chosen at run time in one place (`auth.GitHubLogin`): GitHub
  App when `GITHUB_APP_ID` and `GITHUB_APP_PRIVATE_KEY` are set, otherwise the PAT in `--token-env`. App-only flags
  (`--install-app`, `--install-self`, `--add-app-bypass`) are refused on a PAT, in a dry run too.
- No shared interface over the App-only features (enterprise installs, self-install, bypass): a PAT can't do them,
  so the code checks for the App where they run instead of pretending both sign-ins have them.
- `--enterprise` stays a discovery option, separate from sign-in: GraphQL with a PAT, the Enterprise Apps API with
  the App.
- Veracode credentials: `VERACODE_API_ID/KEY` for SCA and, unless `VERACODE_ADMIN_API_ID/KEY` is set, for the Identity
  API; `VERACODE_SA_API_ID/KEY` for secrets without service-account provisioning.
- The code moved verbatim into the `bulk_integration` package, one module per responsibility, layered so each module
  imports only from the ones below it (no import cycles). `script.py` stays the entry point, so every command line
  keeps working.
- The PAT and App onboarding guides and scheduled examples stay separate files: they differ in whole steps (manual
  app install, scopes, secrets), and one path per file is easier to follow than both interleaved.

## Consequences

- A copy of `script.py` alone no longer runs; use the repository folder (the examples already check it out).
- The two feature branches are frozen; new work lands on `main` only.
- Module-level run state (dry-run flag, PR tracking, the `--plan` lock) stays as module globals reset at the start of
  `main`; moving it into the run context is a later change, not part of the split.
