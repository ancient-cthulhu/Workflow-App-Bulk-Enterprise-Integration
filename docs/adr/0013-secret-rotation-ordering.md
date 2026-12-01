# ADR 0013: Secret Rotation Ordering for the Veracode Agent Token

Date: 2026-12-01
Status: Accepted

## Context
Setting an org's `VERACODE_AGENT_TOKEN` secret requires encrypting the new
token value with the org's public key before the PUT. Regenerating a
Veracode agent token (`token:regenerate`) immediately invalidates the
currently-live token, with no way to undo that once called.

## Decision
Always fetch the org's public key *before* calling `token:regenerate`. If
fetching the public key fails, the token is never rotated, since rotating
first and failing to fetch the key afterward would leave the org with a
dead `VERACODE_AGENT_TOKEN` secret and no way to recover the just-revoked
value.

## Consequences
A transient failure fetching the public key means the token rotation for
that org is skipped entirely this run (safe, retryable next run) rather
than risking an org being left with a token that no longer works anywhere.
