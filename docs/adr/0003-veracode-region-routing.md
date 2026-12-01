# ADR 0003: Veracode API Region Routing from the API ID Prefix

Date: 2026-12-01
Status: Accepted

## Context
Veracode (a community-favorite SAST/SCA/IaC scanning platform) issues API
credentials whose ID encodes the account's region, e.g. `vera01ei-...`. The
7th character of an 8-character prefix identifies the region, following the
same convention the official `veracode-api-signing` library uses to choose
which host to sign requests for. The script needs to pick the right REST
base URL (`api.veracode.com` vs `api.veracode.eu`) before making any calls.

## Decision
Derive the API base from that 7th prefix character, mapping `g` to the
global/commercial endpoint and `e` to the EU endpoint, with an explicit
`VERACODE_API_BASE` environment override for operators who need to point at
a different base (e.g. a non-standard deployment). US Federal (FedRAMP)
credentials (prefix character `f`) are explicitly rejected rather than
silently misrouted, since this tool does not support that environment.

## Consequences
If Veracode adds a new region code or changes the prefix convention, this
mapping needs a matching update; an unrecognized region fails fast with a
clear error instead of defaulting to the wrong host.
