# ADR 0005: Checkpoint & Resume Semantics

Date: 2026-12-01
Status: Accepted

## Context
A full enterprise rollout across many orgs can run for a long time and may
be interrupted. `checkpoint.json` records progress so a `--continue` run can
skip orgs that already completed and retry only the ones that failed.
A checkpoint written by a dry run must never be reused to mark orgs "done"
for a real `--apply` run, and vice versa, since the two modes do materially
different things.

## Decision
Each checkpoint stores the mode (`apply`/`dry-run`) and the exact action
flags used to produce it. A resumed run only trusts a checkpoint whose mode
and actions match its own; otherwise it starts from scratch rather than
risk treating orgs as already handled by a different kind of run. Within a
single resumed run, the in-memory completed/failed-org lists are seeded from
that checkpoint so progress from earlier runs carries forward. An org whose
processing raises an unhandled exception is still recorded as failed (not
left unrecorded) so one broken org can never abort the whole run or get
silently dropped from retry tracking. The JSONL report file is always
finalized into a single JSON array at the end, even on interrupt or crash,
so a partially-written run still produces a readable report.

## Consequences
Changing the mode or the set of actions between runs forces a fresh start
even if most orgs would otherwise be unaffected; this is accepted as safer
than risking a checkpoint from an incompatible run silently skipping work
that a different run actually needs to perform.
