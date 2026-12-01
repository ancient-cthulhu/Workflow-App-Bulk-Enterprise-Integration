# ADR 0004: CSV Formula-Injection Mitigation in Report Output

Date: 2026-12-01
Status: Accepted

## Context
The script writes CSV reports (missing repos, missing app installs, teams
maps) from org/repo names that originate from GitHub, i.e. untrusted
third-party input as far as this tool is concerned. Spreadsheet applications
(Excel, LibreOffice, Google Sheets) treat a cell beginning with `=`, `+`,
`-`, `@`, or a leading tab/CR as an executable formula, which is a known CSV
injection vector.

## Decision
Any string cell value that starts with one of those characters gets a
leading single quote (`'`) prefixed before being written, forcing
spreadsheet apps to render it as literal text instead of evaluating it as a
formula.

## Consequences
Values are visibly altered (an extra leading quote) when opened in a
spreadsheet; this is accepted as the standard, low-risk mitigation for CSV
formula injection in reports built from untrusted names.
