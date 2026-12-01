# ADR 0009: IaC/Secrets Scanning via the Veracode CLI (RBAC)

Date: 2026-12-01
Status: Accepted

## Context
The upstream Veracode integration's IaC/secrets scanning step runs the
`veracode/container_iac_secrets_scanning` action, which has no way to link
scan results to a named Veracode application profile or to specific teams —
only the Veracode CLI (2.55.0+) supports
`veracode scan --app-name ... --create-app --teams ...` for that use case.
Veracode's static and SCA scans in this same workflow already support
per-application-profile and per-team visibility, so IaC/secrets results
were the odd one out.

## Decision
Replace that one action step with an equivalent inline CLI step that
installs the latest Veracode CLI and runs `veracode scan` directly,
preserving the same inputs/behavior as the action (same policy handling,
same SBOM formats, same "upload problems never fail the job" treatment of
artifact upload) while adding `--app-name`/`--create-app`/`--teams` so RBAC
visibility matches the other two scan types. The injected step block is
kept byte-for-byte identical to the one shipped as a reference workflow
(`.github/workflows/veracode-iac-secrets-scan.yml`) in this repository, so
the two are a single source of truth to keep in sync.

## Consequences
Orgs on a Veracode CLI version older than 2.55.0 will have their IaC/secrets
scan step fail fast with a clear version error rather than silently run
without RBAC. The generated step and the reference workflow file must be
updated together if the CLI invocation ever changes; nothing enforces that
synchronization automatically.
