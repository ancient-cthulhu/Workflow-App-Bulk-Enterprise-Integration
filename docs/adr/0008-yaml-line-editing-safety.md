# ADR 0008: Line-Based YAML Editing Safety for Teams Injection

Date: 2026-12-01
Status: Accepted

## Context
The script edits existing `uses: veracode/uploadandscan-action@...` steps in
customer workflow YAML in place, injecting/updating a `teams:` key under
`with:`, without a full YAML round-trip (which would reformat/reorder the
customer's file). This means the matching and editing logic works line by
line on the raw text, which is inherently more fragile than a real parser.

## Decision
- Every regex used to find the `uses:`/`with:`/`teams:` lines is anchored to
  match within a single line (`^...$` with no `DOTALL`/multi-line span), so
  a pattern can never backtrack across a line boundary and silently mis-match
  spanning content.
- The CRLF line ending constant is built from `chr(13) + chr(10)` rather
  than written as a literal `\r\n` escape, so no editor or formatting tool
  can normalize/mangle it into a bare `\n` and silently change line-ending
  handling.
- When a `teams:` value changes from a YAML block (sequence) to a scalar,
  that transition is explicitly tracked as a change (not left as a false
  "no change"), and the `_IAC_RBAC_MARKER` comment token is used to detect
  the managed IaC/secrets step so only its `VERACODE_TEAMS` value is
  touched on update, leaving the rest of that step and any customer
  customization of the job untouched. After replacing a workflow step
  block, a blank line is preserved between the new block and whatever
  followed the old one, so re-running the edit twice does not keep eating
  blank lines.

## Consequences
This remains a best-effort text-level edit rather than a semantic YAML
patch: unusual customer formatting (e.g. the `uses:` line split in a way the
regexes do not anticipate) can still fail to match, in which case the script
reports it rather than risk a wrong edit, per the anchoring/marker rules
above.
