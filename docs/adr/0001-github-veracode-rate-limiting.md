# ADR 0001: GitHub & Veracode API Rate Limiting Strategy

Date: 2026-12-01
Status: Accepted

## Context
The bulk rollout script drives many parallel worker threads against both the
GitHub REST/GraphQL APIs and the Veracode REST API. GitHub publishes several
independent budgets that must all be respected at once: a primary limit of
5,000 requests/hour, a content-creation budget of roughly 80/minute and
500/hour, and secondary "points" budgets of 900/min (REST) and 2,000/min
(GraphQL). Veracode's documented REST limit is 500 requests/minute per IP.
Multiple worker threads can each check a budget and then increment it before
any lock is reacquired, so overshoot by up to (workers - 1) requests is
possible between the check and the increment.

## Decision
Pace proactively against safety-margin fractions of each published limit
rather than the raw limits themselves:
- Hourly GitHub budget: 80% of 5,000/hour (4,000/hour).
- Content-creation: 75% of 80/minute and 80% of 500/hour.
- Points: 80% of 900/min (REST) and 80% of 2,000/min (GraphQL).
- Veracode: pace off 250/min (half of the documented 500/min), further
  reduced to 80% (200/min) in practice.

These fractions absorb the worst-case overshoot from unlocked check-then-add
races across worker threads. A reactive backstop (`check_rate_limit`) also
reads GitHub's actual response headers (`X-RateLimit-Remaining/Reset`) and
sleeps until the window resets if GitHub reports fewer remaining requests
than the local estimate — covering cases such as another tool sharing the
same token or undisclosed secondary limits. The hourly cap is additionally
re-derived at runtime from `X-RateLimit-Limit` so a GitHub Enterprise Server
instance with a different admin-configured limit is still paced correctly.
Separate counters exist for "a step failed" (`orgs_failed`, retried by
`--continue`) versus "an unhandled exception was raised while processing an
org" (`orgs_raised`), since both increment the same final failure count but
mean different things operationally.

## Consequences
Throughput is intentionally capped below GitHub's/Veracode's advertised
limits, trading some speed for resilience against secondary/undocumented
limits and concurrent token usage. If GitHub or Veracode change these
published limits, the safety-fraction constants here need revisiting.
