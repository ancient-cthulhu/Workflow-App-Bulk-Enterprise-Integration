# ADR 0006: Safe Retry Rules for Non-Idempotent Writes

Date: 2026-12-01
Status: Accepted

## Context
Several operations the script performs are POSTs that create an object
(a Veracode workspace, a Veracode team, a GitHub resource) exactly once. If
such a POST times out or the connection drops, the request may or may not
have actually been applied on the server. Blindly retrying risks creating a
duplicate; blindly giving up risks leaving the run stuck on a transient
network blip.

## Decision
POST calls that create something are never retried as "send the same
request again." Instead, on a timeout/connection error the code logs that
the create "did not answer" and falls back to resolving the object by name
(list/lookup) to find out whether it was actually created, retrying that
lookup a few times with a short delay for eventual consistency. A `409`
(or, for some Veracode endpoints, `422`) response on create is treated the
same way — "already exists" — and resolved by the same name lookup rather
than treated as a hard failure. When a lookup itself fails (5xx/401/403),
the outcome is "unknown", and the code deliberately never creates the
object in that state, since doing so could produce a duplicate. The same
pattern applies to default-branch repo creation idempotency checks: if a
repo-creation POST's outcome is ambiguous, the code checks for the repo by
name rather than assuming success or retrying the POST. A similar
"optimistic concurrency" case appears in file-update retries: a conflicting
SHA (someone else updated the file between read and write) is treated as a
one-time race to refetch-and-retry, not a hard error.

## Consequences
A transient network failure during a create costs extra round trips (the
resolve-by-name retries) rather than being resolved instantly, and in the
rare case where the lookup itself is unreliable the run reports an error
instead of guessing. This trades a small amount of latency for guaranteed
non-duplication of created objects.
