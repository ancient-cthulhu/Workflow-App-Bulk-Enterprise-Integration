# ADR 0012: Veracode Identity API vs SCA Agent API Team IDs

Date: 2026-12-01
Status: Accepted

## Context
Veracode exposes two different team-identifier spaces that both represent
"a team" but are not interchangeable: the Identity API (`/api/authn/v2/teams`)
returns a `team_id` (a UUID) used for org/role management, while the SCA
Agent API (`/srcclr/v3/teams`) has its own numeric team id, required when
linking a team to an SCA workspace. Passing an Identity API UUID to the SCA
"add team to workspace" endpoint is rejected with a 404.

## Decision
Resolve and cache the Identity-API team id created during this run, but
when linking that team to an SCA workspace, always resolve the *SCA* team
id by name rather than reusing the captured Identity API id directly. A
team created moments earlier may take a short time to become visible to
the SCA API, so that lookup optionally retries with a short delay when the
team was just created in this same run.

## Consequences
Linking a freshly-created team to a workspace costs one extra lookup (and
possibly a short wait/retry) instead of reusing the id already in hand;
this is required because the two APIs' ids are not interchangeable.
