# ADR 0011: Credential Validation: 401 vs 403 Semantics

Date: 2026-12-01
Status: Accepted

## Context
The script probes Veracode credentials before a rollout to fail fast on a
bad API ID/key pair. The probe endpoint can return either 401 or 403, and
those two statuses mean different things: 401 means the ID/key pair itself
is wrong (fatal, nothing will work), while 403 only means this particular
account's role doesn't cover the probe endpoint used — it says nothing
about whether the account can actually perform scans.

## Decision
Treat a 401 from the credential probe as a fatal, stop-the-run error, but
treat a 403 as inconclusive about actual scan permissions and continue
rather than rejecting valid scan-capable credentials that simply lack the
one role the probe endpoint happens to require.

## Consequences
A credential pair that is valid for scanning but can't be fully validated
up front via the probe endpoint will only surface a permissions problem
later, during the actual scan/API call that needs that role, rather than at
the earlier validation step.
