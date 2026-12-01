# ADR 0002: GitHub Actions Allowlist for the Veracode Integration

Date: 2026-12-01
Status: Accepted

## Context
Organizations that restrict GitHub Actions to a "selected actions" policy
must explicitly allowlist every third-party action the Veracode integration
workflows use, or the workflows silently fail to run. The script checks and
can set this allowlist for an org.

## Decision
Maintain an explicit list of the non-GitHub-owned action patterns the
integration requires (`veracode/*`, `android-actions/setup-android@*`,
`flutter-actions/setup-flutter@*`, `octokit/request-action@*`, etc.).
`actions/*` (GitHub-owned) patterns are deliberately left out of this list:
they are already covered whenever an org's `github_owned_allowed` flag is
true, so listing them in `patterns_allowed` would be redundant and the
allowlist-check logic treats them as satisfied without an explicit pattern
entry.

## Consequences
If GitHub changes how `github_owned_allowed` interacts with explicit
patterns, or the integration starts depending on a new non-GitHub-owned
action, this list must be updated; nothing in the code enforces that the
list stays in sync with the workflows actually shipped.
