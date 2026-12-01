# ADR 0010: GraphQL Org Discovery Resilience

Date: 2026-12-01
Status: Accepted

## Context
Discovering every org in a large enterprise uses GitHub's GraphQL API with
cursor-based pagination. GraphQL introduces failure modes the REST
pagination helper doesn't see: GitHub kills any GraphQL request that takes
more than ~10s server-side, returning a 502/504 ("We couldn't respond to
your request in time") and still billing points for it; an exhausted
GraphQL budget comes back as HTTP 200 with a `RATE_LIMITED` error in the
response body rather than a 429/403; and a large enterprise can have
individual org nodes nulled out (e.g. because SAML SSO isn't authorized for
that org on this token) while the rest of the page is valid.

## Decision
- A page that times out (502/504) is retried from the *same* cursor with a
  halved page size, so a large enterprise degrades to smaller pages instead
  of failing discovery outright, and no progress already made is lost.
  These page-level retries use `max_retries=1` deliberately: the generic
  5xx retry logic is bypassed here so a timed-out page is never re-sent at
  the original size (each timeout already cost extra points); ordinary
  403/429 primary/secondary rate limits are still retried inside the shared
  `request()` helper.
- An HTTP 200 response whose body contains `errors` with code
  `RATE_LIMITED` is treated as a rate-limit event: wait for the GraphQL
  window to reset, then re-request the same cursor rather than treating it
  as a hard failure.
- A `NOT_FOUND`/`FORBIDDEN` GraphQL error on the enterprise node itself (as
  opposed to an individual org) means the enterprise slug or token scope is
  wrong, and is surfaced as such.
- Individual org nodes nulled out by GitHub (partial data) are skipped,
  keeping whatever orgs *are* visible rather than discarding the whole
  discovery run because of one inaccessible org.

## Consequences
A single flaky/slow page can cost extra GraphQL points (from the
timeout-then-retry) and take longer than a clean run; this is accepted as
preferable to failing enterprise-wide discovery over one bad page.
