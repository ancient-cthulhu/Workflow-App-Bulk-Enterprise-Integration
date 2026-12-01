# ADR 0007: Repo Health Checks & Safe Re-import

Date: 2026-12-01
Status: Accepted

## Context
`--fix-repos` inspects each org's integration repo for a handful of known
problems (default branch not `main`, missing workflow files) and attempts
to remediate them. Re-importing from upstream and fixing the default branch
are both operations that can destroy data if applied to the wrong kind of
repo, so the checks that decide *whether* to remediate have to be
conservative.

## Decision
- Default branch is only flagged as needing a fix, and workflow files are
  only treated as "missing" and worth a re-import, on an unambiguous signal
  (a definite 404 for both expected workflow files, or a confirmed branch
  read). A 5xx/403/other-error response leaves the state "unknown", and the
  code never re-imports or force-fixes on a guess, since doing so risks
  clobbering a repo that is actually fine.
- Before any content-modifying operation on a repo, the default branch is
  first confirmed to be `main`, since several subsequent operations assume
  that branch exists and is authoritative.
- `git push --mirror` is only ever used to populate a brand-new or empty
  target repo, because it deletes every ref the target has that upstream
  does not. A non-empty repo that still needs re-import instead gets a
  non-mirror push of `refs/heads/main` only, without `--force`, so a
  genuine divergence is reported as a rejection rather than silently
  overwritten. A generous (900s) timeout bounds both the clone and push
  subprocess so a network stall cannot block a worker thread forever.

## Consequences
Some repos that are actually broken but produce an ambiguous (non-404)
error response will not be auto-remediated and need manual follow-up;
this is accepted in exchange for never risking data loss on an org's
repository based on an uncertain read.
