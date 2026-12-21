from __future__ import annotations

import copy
import hashlib
import re
from base64 import b64decode, b64encode
from collections.abc import Callable, Iterator
from typing import Any

import yaml

from .core import (
    _CRLF,
    _EOL_CHARS,
    _INLINE_COMMENT_RE,
    _TEAMS_KEY_RE,
    _UAS_USES_RE,
    _UAS_USES_VALUE_RE,
    _WITH_KEY_RE,
    INTEGRATION_REPO_NAME,
    normalize_teams_for_cli,
    tprint,
)
from .delivery import _pr_required, put_contents
from .http import request

# ---------------------------------------------------------------------------
# Workflow file injection
# ---------------------------------------------------------------------------

def _is_blank_or_comment(line: str) -> bool:
    s = line.strip()
    return not s or s.startswith("#")


def _enclosing_item(lines: list[str], idx: int) -> tuple[int, int] | None:
    """(start, indent) of the YAML sequence item (`- ...`) that holds lines[idx]."""
    m = _YAML_ITEM_RE.match(lines[idx])
    if m:
        return idx, len(m.group("indent"))
    key_indent = _indent_of(lines[idx])
    for i in range(idx - 1, -1, -1):
        ln = lines[i]
        if _is_blank_or_comment(ln):
            continue
        m = _YAML_ITEM_RE.match(ln)
        if m and len(m.group("indent")) < key_indent:
            return i, len(m.group("indent"))
        if _indent_of(ln) < key_indent:
            return None
    return None


def _block_end(lines: list[str], start: int, indent: int) -> int:
    """Index just past the last content line after `start` indented deeper than `indent`.

    Blank and comment lines never end the block and are not counted as its end.
    """
    last = start
    for i in range(start + 1, len(lines)):
        ln = lines[i]
        if _is_blank_or_comment(ln):
            continue
        if _indent_of(ln) <= indent:
            break
        last = i
    return last + 1


def _parse_inline_scalar(rest: str) -> tuple[str | None, str]:
    """Parse the text after `key:` on one line.

    Returns (value, comment). value is the scalar as a string ("" for an empty
    value) or None when it is not a scalar (flow mapping/sequence, invalid).
    comment is the trailing `  # ...` including its leading whitespace, or "".
    """
    text = rest.rstrip(" \t" + _EOL_CHARS)
    try:
        loaded = yaml.safe_load("k:" + text)
    except yaml.YAMLError:
        return None, ""
    if not isinstance(loaded, dict) or set(loaded) != {"k"} or isinstance(loaded["k"], (dict, list)):
        return None, ""
    comment_at = len(text)
    for m in _INLINE_COMMENT_RE.finditer(text):
        try:
            if yaml.safe_load("k:" + text[:m.start()]) == loaded:
                comment_at = m.start()
                break
        except yaml.YAMLError:
            continue
    v = loaded["k"]
    if v is None:
        value = ""
    elif isinstance(v, str):
        value = v
    else:  # number, bool, date: keep the literal text
        value = text[:comment_at].strip()
    return value, text[comment_at:]


def _edit_uploadandscan_teams(content: str, teams_value: str, update_existing: bool) -> tuple[str, bool, str]:
    """Set `teams` in the `with:` block of every uploadandscan-action step.

    Walks lines instead of matching one regex over the whole step, so it is
    linear, handles CRLF and `with:  # comment`, and never looks outside the
    step's own `with:` block (a `teams:` elsewhere is neither changed nor
    mistaken for this one). Returns (content, changed, action); action is
    teams_updated, already_current, kept_existing (a different non-empty value
    is left alone because update_existing is False), unrecognized_teams_value or
    uploadandscan_step_not_found.
    """
    eol = _CRLF if _CRLF in content else "\n"
    lines = content.splitlines(keepends=True)
    found = changed = unrecognized = kept = False
    i = 0
    while i < len(lines):
        if not _UAS_USES_RE.match(lines[i]):
            i += 1
            continue
        uses_idx = i
        i += 1
        item = _enclosing_item(lines, uses_idx)
        if item is None:
            continue
        start, item_indent = item
        step_end = _block_end(lines, start, item_indent)
        key_col = re.match(r"[ \t]*(?:-[ \t]+)?", lines[uses_idx]).end()  # type: ignore[union-attr]
        with_idx = None
        for j in range(start, step_end):
            wm = _WITH_KEY_RE.match(lines[j].rstrip(_EOL_CHARS))
            if wm and wm.start("key") == key_col:
                with_idx = j
                break
        if with_idx is None:
            i = step_end
            continue
        found = True
        body_end = _block_end(lines, with_idx, key_col)
        params = [j for j in range(with_idx + 1, body_end) if not _is_blank_or_comment(lines[j])]
        p_indent = min(_indent_of(lines[j]) for j in params) if params else key_col + 2
        teams_idx = next(
            (j for j in params if _indent_of(lines[j]) == p_indent and _TEAMS_KEY_RE.match(lines[j].rstrip(_EOL_CHARS))),
            None,
        )
        if teams_idx is None:
            lines.insert(with_idx + 1, " " * p_indent + "teams: " + _yaml_dq(teams_value) + eol)
            changed = True
            i = step_end + 1
            continue
        i = step_end
        tm = _TEAMS_KEY_RE.match(lines[teams_idx].rstrip(_EOL_CHARS))
        assert tm is not None
        val_end = _block_end(lines, teams_idx, p_indent)
        comment = ""
        current: str | None
        if val_end > teams_idx + 1:
            # Block value (sequence or block scalar) on the following lines.
            snippet = "teams:" + tm.group("rest") + "\n" + "".join(
                ln.rstrip(_EOL_CHARS) + "\n" for ln in lines[teams_idx + 1:val_end])
            try:
                v = yaml.safe_load(snippet)["teams"]
            except (yaml.YAMLError, TypeError, KeyError):
                v = {}
            if isinstance(v, list) and all(isinstance(x, str) for x in v):
                current = ", ".join(v) if v else ""
                current = None if current == teams_value else current  # list -> scalar is a change
            elif isinstance(v, str):
                current = v
            else:
                unrecognized = True
                continue
        else:
            current, comment = _parse_inline_scalar(tm.group("rest"))
            if current is None:
                unrecognized = True
                continue
        if current == teams_value:
            continue
        if current and not update_existing:
            kept = True
            continue
        line_eol = _CRLF if lines[teams_idx].endswith(_CRLF) else eol
        lines[teams_idx:val_end] = [tm.group("prefix") + " " + _yaml_dq(teams_value) + comment + line_eol]
        changed = True
        i = step_end + 1 - (val_end - teams_idx)
    if changed:
        return "".join(lines), True, "teams_updated"
    if unrecognized:
        return content, False, "unrecognized_teams_value"
    if kept:
        return content, False, "kept_existing"
    return content, False, ("already_current" if found else "uploadandscan_step_not_found")


def existing_workflow_teams(workflow_path: str, content: str) -> str:
    """Teams already set in a workflow ("" if none): `teams` of the first
    uploadandscan-action step, or VERACODE_TEAMS of the IaC RBAC step."""
    ok, doc = _load_yaml(content)
    if not ok:
        return ""
    for _, st in _iter_steps(doc):
        if workflow_path == IAC_WORKFLOW_PATH:
            env_ = st.get("env") if st.get("id") == "veracode_iac_scan" else None
            value = env_.get("VERACODE_TEAMS") if isinstance(env_, dict) else None
        else:
            with_ = st.get("with") if _is_uas_step(st) else None
            value = with_.get("teams") if isinstance(with_, dict) else None
        if isinstance(value, list) and all(isinstance(x, str) for x in value):
            value = ", ".join(value)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ""


def read_existing_org_teams(api_base: str, org: str, token: str) -> str:
    """Teams set in the org's policy (else sandbox) scan workflow on main; "" when none,
    unreadable, or a ${{ }} expression (can't be resolved to platform teams)."""
    for path in (".github/workflows/veracode-policy-scan.yml", ".github/workflows/veracode-sandbox-scan.yml"):
        try:
            r = request("GET", f"{api_base}/repos/{org}/{INTEGRATION_REPO_NAME}/contents/{path}", token,
                        params={"ref": "main"})
            if r.status_code != 200:
                continue
            teams = existing_workflow_teams(path, b64decode(r.json().get("content", "")).decode("utf-8"))
        except Exception:
            continue
        if teams and "${{" not in teams:
            return teams
    return ""


def _load_yaml(text: str) -> tuple[bool, Any]:
    try:
        return True, yaml.safe_load(text)
    except yaml.YAMLError:
        return False, None


def _iter_steps(doc: Any) -> Iterator[tuple[str, dict[str, Any]]]:
    jobs = doc.get("jobs") if isinstance(doc, dict) else None
    if not isinstance(jobs, dict):
        return
    for job_name, job in jobs.items():
        steps = job.get("steps") if isinstance(job, dict) else None
        if isinstance(steps, list):
            for st in steps:
                if isinstance(st, dict):
                    yield job_name, st


def _is_uas_step(step: dict[str, Any]) -> bool:
    return bool(_UAS_USES_VALUE_RE.match(str(step.get("uses", ""))))


def _workflow_edit_is_valid(workflow_path: str, old: str, new: str, teams_value: str, action: str = "") -> bool:
    """The edited workflow must parse and differ from the original only in the managed key
    (IaC conversion / block_upgraded: only the job holding the scanner step)."""
    ok_old, d_old = _load_yaml(old)
    ok_new, d_new = _load_yaml(new)
    if not (ok_old and ok_new and isinstance(d_old, dict) and isinstance(d_new, dict)):
        return False
    if workflow_path == IAC_WORKFLOW_PATH:
        hits = [(j, s) for j, s in _iter_steps(d_new) if s.get("id") == "veracode_iac_scan"]
        if len(hits) != 1:
            return False
        job, step = hits[0]
        step_env = step.get("env")
        if not isinstance(step_env, dict):
            return False
        allowed_teams = {normalize_teams_for_cli(teams_value)}
        if action == "block_upgraded":  # the step must be the current block, teams kept or updated
            allowed_teams |= {s.get("env", {}).get("VERACODE_TEAMS") for _, s in _iter_steps(d_old)
                              if s.get("id") == "veracode_iac_scan" and isinstance(s.get("env"), dict)}
            canonical = yaml.safe_load(_render_iac_block("", 0))[0]
            mine = copy.deepcopy(step)
            mine.get("env", {}).pop("VERACODE_TEAMS", None)
            canonical["env"].pop("VERACODE_TEAMS", None)
            if mine != canonical:
                return False
        if step_env.get("VERACODE_TEAMS") not in allowed_teams:
            return False
        if _IAC_RBAC_MARKER in old and action != "block_upgraded":  # teams update: nothing but VERACODE_TEAMS may change
            a, b = copy.deepcopy(d_old), copy.deepcopy(d_new)
            for d in (a, b):
                for _, s in _iter_steps(d):
                    if s.get("id") == "veracode_iac_scan" and isinstance(s.get("env"), dict):
                        s["env"].pop("VERACODE_TEAMS", None)
            return a == b
        # conversion: only the job holding the scanner step may change
        if not isinstance(d_old.get("jobs"), dict):
            return False
        return ({k: v for k, v in d_old.items() if k != "jobs"} == {k: v for k, v in d_new.items() if k != "jobs"}
                and {j: v for j, v in d_old["jobs"].items() if j != job}
                == {j: v for j, v in d_new["jobs"].items() if j != job})
    a, b = copy.deepcopy(d_old), copy.deepcopy(d_new)
    for d in (a, b):
        for _, s in _iter_steps(d):
            if _is_uas_step(s) and isinstance(s.get("with"), dict):
                s["with"].pop("teams", None)
    if a != b:
        return False
    return any(_is_uas_step(s) and isinstance(s.get("with"), dict) and s["with"].get("teams") == teams_value
               for _, s in _iter_steps(d_new))


# ---------------------------------------------------------------------------
# IaC/Secrets workflow: Veracode CLI with RBAC (--app-name/--create-app/--teams)
# ---------------------------------------------------------------------------
# The upstream workflow runs veracode/container_iac_secrets_scanning, which has
# no way to link results to an application profile. RBAC for container and IaC
# scans needs `veracode scan --app-name ... --create-app --teams ...` (CLI
# 2.55.0+), so the action step is replaced with the CLI step block below. The
# block is identical to the one in the reference
# .github/workflows/veracode-iac-secrets-scan.yml shipped with this script.

IAC_WORKFLOW_PATH = ".github/workflows/veracode-iac-secrets-scan.yml"


_IAC_RBAC_MARKER = "# veracode-iac-rbac"


_IAC_BLOCK_INDENT = 6


_IAC_TEAMS_PLACEHOLDER = '          VERACODE_TEAMS: ""\n'


_IAC_ACTION_USES_RE = re.compile(
    r"^(?P<lead>[ \t]*(?:-[ \t]+)?)uses:[ \t]*[\"']?veracode/container_iac_secrets_scanning@",
    re.IGNORECASE,
)


_YAML_ITEM_RE = re.compile(r"^(?P<indent>[ \t]*)-(?:[ \t]|$)")


_IAC_TEAMS_LINE_RE = re.compile(r"^(?P<prefix>[ \t]+VERACODE_TEAMS:[ \t]*)(?P<value>[^\n\x0d]*?)[ \t]*(?=\x0d?$)", re.MULTILINE)


_IAC_RBAC_STEP_BLOCK = r"""      # veracode-iac-rbac (managed by Workflow-App-Bulk-Enterprise-Integration script.py)
      # Runs the Veracode CLI directly instead of veracode/container_iac_secrets_scanning so
      # IaC/secrets results are linked to the application profile and its teams (RBAC).
      # Requires Veracode CLI 2.55.0 or later; the latest CLI is installed on every run.
      # Step exit code: 0 = passed (or nothing gating); the CLI's own error code (1 generic, 2 parser)
      # with break_build_on_error; 3 = scan completed but did not pass policy, with
      # break_build_policy_findings. Outputs: cli_exit_code, policy_passed, scan_error.
      - name: Run Veracode IaC/Secrets Scanning (team RBAC)
        id: veracode_iac_scan
        shell: bash
        env:
          VERACODE_API_KEY_ID: ${{ secrets.VERACODE_API_ID }}
          VERACODE_API_KEY_SECRET: ${{ secrets.VERACODE_API_KEY }}
          # Application profile used by the static and SCA scans (default: <org>/<repo>); a `profile` under
          # veracode_iac_secrets_scan or veracode_static_scan in the scanned repo's veracode.yml overrides it.
          VERACODE_APP_NAME: ${{ github.event.client_payload.user_config.profile_name || github.event.client_payload.repository.full_name }}
          # Comma-separated Veracode team names, assigned only when the profile is created.
          # Empty: no --teams; the CLI needs it when the API user is in more than one team.
          VERACODE_TEAMS: ""
          VERACODE_POLICY: ${{ github.event.client_payload.policy_name }}
          FAIL_BUILD: ${{ github.event.client_payload.user_config.break_build_policy_findings }}
          FAIL_BUILD_ON_ERROR: ${{ github.event.client_payload.user_config.break_build_on_error }}
          DEBUG: ${{ github.event.client_payload.user_config.debug }}
          MIN_CLI_VERSION: "2.55.0"
        run: |
          # GitHub runs bash with -e; exit codes are handled explicitly below.
          set +e
          set -uo pipefail

          lower() { printf '%s' "$1" | tr '[:upper:]' '[:lower:]'; }
          is_true() { [ "$(lower "${1:-}")" = "true" ]; }
          trim() { local s="$1"; s="${s#"${s%%[![:space:]]*}"}"; s="${s%"${s##*[![:space:]]}"}"; printf '%s' "$s"; }
          esc() { local s="$1"; s="${s//%/%25}"; s="${s//$'\r'/%0D}"; s="${s//$'\n'/%0A}"; printf '%s' "$s"; }
          debug() { if is_true "${DEBUG:-false}"; then echo "[debug] $*"; fi; }

          SCAN_ERROR=false
          CLI_ERROR_RC=0
          LAST_SCAN_RC=""
          POLICY_EXIT_FAILED=false
          POLICY_FAILED=false
          # Veracode CLI exit codes: https://docs.veracode.com/r/CLI_exit_codes
          cli_meaning() {
            case "$1" in
              1) printf 'generic error' ;;
              2) printf 'parser error, check command input and user permissions' ;;
              *) printf 'unknown error' ;;
            esac
          }
          # An error is annotated as an error only when it fails the build (break_build_on_error).
          scan_error() {
            if is_true "${FAIL_BUILD_ON_ERROR:-false}"; then echo "::error::$(esc "$1")"; else echo "::warning::$(esc "$1")"; fi
            SCAN_ERROR=true
          }
          # cli_error RC WHAT ARGS...: keeps the first CLI error code (3 is reserved for "did not pass policy").
          cli_error() {
            local rc="$1" what="$2"; shift 2
            if [ "$CLI_ERROR_RC" -eq 0 ]; then
              if [ "$rc" -eq 3 ]; then CLI_ERROR_RC=1; else CLI_ERROR_RC="$rc"; fi
            fi
            scan_error "$what (exit $rc: $(cli_meaning "$rc")). Command: veracode $*"
          }
          set_output() { if [ -n "${GITHUB_OUTPUT:-}" ]; then printf '%s=%s\n' "$1" "$2" >> "$GITHUB_OUTPUT"; fi; }
          # finish POLICY_PASSED EXIT_CODE: writes the step outputs and exits.
          finish() {
            set_output cli_exit_code "$LAST_SCAN_RC"
            set_output policy_passed "$1"
            set_output scan_error "$SCAN_ERROR"
            exit "$2"
          }

          # Same encoding as the action (JavaScript encodeURIComponent).
          urlencode() {
            local LC_ALL=C
            local s="$1" out="" c hex i
            for (( i = 0; i < ${#s}; i++ )); do
              c="${s:i:1}"
              case "$c" in
                [A-Za-z0-9_.~*\'\(\)!-]) out="$out$c" ;;
                *) printf -v hex '%02X' "'$c"; out="$out%${hex: -2}" ;;
              esac
            done
            printf '%s' "$out"
          }

          # Returns 0 when version $1 >= version $2 (major.minor.patch).
          version_ge() {
            local a b i x y
            IFS=. read -r -a a <<< "$1"
            IFS=. read -r -a b <<< "$2"
            for i in 0 1 2; do
              x="${a[i]:-0}"; y="${b[i]:-0}"
              x="${x%%[!0-9]*}"; y="${y%%[!0-9]*}"
              x="${x:-0}"; y="${y:-0}"
              if (( 10#$x > 10#$y )); then return 0; fi
              if (( 10#$x < 10#$y )); then return 1; fi
            done
            return 0
          }

          native_path() {
            if command -v cygpath >/dev/null 2>&1; then cygpath -m "$1"; else printf '%s' "$1"; fi
          }

          BASE_DIR="$(native_path "${RUNNER_TEMP:-${TMPDIR:-/tmp}}")"
          RESULTS_DIR="$BASE_DIR/veracode-iac-results"
          POLICY_DIR="$BASE_DIR/veracode-iac-policy"
          CACHE_DIR="$BASE_DIR/veracode-iac-cache"
          rm -rf "$RESULTS_DIR" "$POLICY_DIR" "$CACHE_DIR"
          mkdir -p "$RESULTS_DIR" "$POLICY_DIR" "$CACHE_DIR"

          # --- Install the Veracode CLI (same source as the action) -------------------
          # Up to 3 attempts: tools.veracode.com can answer 5xx, and the installer doesn't check its downloads.
          if [ "${RUNNER_OS:-}" = "Windows" ]; then
            CLI="$(native_path "${APPDATA:-}")/veracode/veracode.exe"
          else
            CLI_DIR="$BASE_DIR/veracode-cli"
            # The installer unpacks into $TMPDIR and never deletes it; keep it out of /tmp on self-hosted runners
            # and remove what earlier runs left there more than an hour ago.
            CLI_TMP="$BASE_DIR/veracode-cli-tmp"
            CLI="$CLI_DIR/veracode"
            find "${TMPDIR:-/tmp}" -maxdepth 1 -type d -name 'veracode-cli.??????' -user "$(id -u)" -mmin +60 \
              -exec rm -rf {} \; -exec echo "Removed leftover Veracode CLI installer files:" {} \; 2>/dev/null
          fi
          install_cli() {
            if [ "${RUNNER_OS:-}" = "Windows" ]; then
              rm -f "$CLI"
              powershell.exe -NoProfile -Command "Set-ExecutionPolicy AllSigned -Scope Process -Force; iex ((New-Object System.Net.WebClient).DownloadString('https://tools.veracode.com/veracode-cli/install.ps1'))"
              return
            fi
            rm -rf "$CLI_DIR" "$CLI_TMP"
            mkdir -p "$CLI_DIR" "$CLI_TMP"
            curl -fsS --connect-timeout 10 --max-time 60 -o "$CLI_TMP/install.sh" https://tools.veracode.com/veracode-cli/install &&
              (cd "$CLI_DIR" && TMPDIR="$CLI_TMP" sh "$CLI_TMP/install.sh")
            rm -rf "$CLI_TMP"
          }
          for attempt in 1 2 3; do
            install_cli
            CLI_OUT="$("$CLI" version 2>/dev/null)" || CLI_OUT=""
            if [[ "$CLI_OUT" =~ v[0-9]+\.[0-9]+\.[0-9]+ ]]; then
              break
            fi
            if [ "$attempt" -eq 3 ]; then
              echo "::error::Veracode CLI installation failed after 3 attempts: $(esc "$CLI") is missing or doesn't run. See the download (HTTP 5xx) or disk errors above."
              df -h "$BASE_DIR" 2>/dev/null || true
              SCAN_ERROR=true
              finish unknown 1
            fi
            echo "::warning::Veracode CLI installation attempt $attempt failed; retrying in $((attempt * 20))s."
            sleep $((attempt * 20))
          done

          CLI_VERSION="$("$CLI" version 2>/dev/null | grep -oE 'v[0-9]+\.[0-9]+\.[0-9]+' | head -n 1)"
          CLI_VERSION="${CLI_VERSION#v}"
          echo "Veracode CLI version: ${CLI_VERSION:-unknown}"
          if [ -z "$CLI_VERSION" ] || ! version_ge "$CLI_VERSION" "$MIN_CLI_VERSION"; then
            echo "::error::Veracode CLI ${CLI_VERSION:-unknown} does not support --app-name/--create-app/--teams. Version $MIN_CLI_VERSION or later is required."
            SCAN_ERROR=true
            finish unknown 1
          fi

          # --- RBAC: link the scan to the application profile and its teams ----------
          # yml_value FILE SECTION KEY: a one-line scalar directly under a top-level section.
          yml_value() {
            awk -v sec="$2" -v key="$3" -v sq="'" '
              { sub(/\r$/, "") }
              /^[ \t]*(#|$)/ { next }
              /^[^ \t]/ { insec = ($0 ~ ("^" sec ":[ \t]*(#.*)?$")); child = -1; next }
              insec {
                match($0, /^[ \t]*/); ind = RLENGTH
                if (child < 0) child = ind
                if (ind != child || index(substr($0, ind + 1), key ":") != 1) next
                v = substr($0, ind + length(key) + 2); sub(/^[ \t]+/, "", v)
                q = substr(v, 1, 1)
                if (q == "\"") { v = substr(v, 2); sub(/".*$/, "", v) }
                else if (q == sq) { v = substr(v, 2); gsub(sq sq, "\001", v); sub(sq ".*$", "", v); gsub("\001", sq, v) }
                else { sub(/[ \t]+#.*$/, "", v); sub(/[ \t]+$/, "", v) }
                print v; exit
              }' "$1"
          }
          APP_NAME="$(trim "${VERACODE_APP_NAME:-}")"
          # The workflow app doesn't pass a repository's own veracode.yml profile to this workflow.
          if [ -f veracode.yml ]; then
            for section in veracode_iac_secrets_scan veracode_static_scan; do
              REPO_PROFILE="$(trim "$(yml_value veracode.yml "$section" profile)")"
              if [ -n "$REPO_PROFILE" ]; then
                echo "Application profile from the repository's veracode.yml ($section.profile)"
                APP_NAME="$REPO_PROFILE"
                break
              fi
            done
          fi
          TEAMS="$(printf '%s' "${VERACODE_TEAMS:-}" | tr -d '\r\n' | sed -e 's/[[:space:]]*,[[:space:]]*/,/g' -e 's/,,*/,/g' -e 's/^[[:space:]]*,*//' -e 's/,*[[:space:]]*$//')"
          rbac_args=()
          if [ -n "$APP_NAME" ]; then
            rbac_args=(--app-name "$APP_NAME" --create-app)
            if [ -n "$TEAMS" ]; then
              rbac_args+=(--teams "$TEAMS")
            fi
            echo "Application profile: $APP_NAME"
            echo "Teams: ${TEAMS:-<none>} (applied only when the profile is created)"
          else
            echo "::warning::No application profile name available; results will only be visible to Security Leads."
          fi

          # --- Policy (same handling as the action) -----------------------------------
          POLICY="$(trim "${VERACODE_POLICY:-}")"
          policy_args=()
          POLICY_FILE=""
          if [ -n "$POLICY" ]; then
            ENCODED_POLICY="$(urlencode "$POLICY")"
            debug "Policy command: veracode policy get $ENCODED_POLICY"
            (cd "$POLICY_DIR" && "$CLI" policy get "$ENCODED_POLICY")
            rc=$?
            if [ "$rc" -ne 0 ]; then
              echo "::error::Failed to download policy $(esc "$POLICY") (exit $rc: $(cli_meaning "$rc"))"
              SCAN_ERROR=true
              finish unknown "$rc"
            fi
            if [ -f "$POLICY_DIR/$POLICY.rego" ]; then
              POLICY_FILE="$POLICY_DIR/$POLICY.rego"
            elif [ -f "$POLICY_DIR/$ENCODED_POLICY.rego" ]; then
              POLICY_FILE="$POLICY_DIR/$ENCODED_POLICY.rego"
            else
              echo "::warning::No matching IaC rules available in policy $(esc "$POLICY"). Proceeding without policy evaluation."
            fi
            if [ -n "$POLICY_FILE" ]; then
              policy_args=(--policy "$POLICY_FILE")
            fi
          fi

          # Exit code 3 = scan completed but did not pass policy. Any other non-zero code is a CLI error.
          # --create-app creates the profile on the first scan and links to it when it already exists.
          run_scan() {
            local label="$1"; shift
            echo "Running: veracode $* ${rbac_args[*]-}"
            "$CLI" "$@" ${rbac_args[@]+"${rbac_args[@]}"}
            local rc=$?
            LAST_SCAN_RC="$rc"
            debug "$label exit code: $rc"
            if [ "$rc" -eq 3 ]; then
              POLICY_EXIT_FAILED=true
            elif [ "$rc" -ne 0 ]; then
              cli_error "$rc" "Veracode CLI scan failed" "$@"
            fi
          }
          run_cli() {
            echo "Running: veracode $*"
            "$CLI" "$@"
            local rc=$?
            if [ "$rc" -ne 0 ]; then
              cli_error "$rc" "Veracode CLI command failed" "$@"
            fi
          }

          # --- Scans --------------------------------------------------------------------
          # Two scans, like the action: the CLI writes one --format per run (json, table).
          run_scan "json" scan --source ./ --type directory --format json --output "$RESULTS_DIR/results.json" --temp "$CACHE_DIR" ${policy_args[@]+"${policy_args[@]}"}
          run_scan "table" scan --source ./ --type directory --format table --output "$RESULTS_DIR/results.txt" --temp "$CACHE_DIR" ${policy_args[@]+"${policy_args[@]}"}

          for sbom in "cyclonedx-xml:sbom_cyclonedx_xml.xml" "cyclonedx-json:sbom_cyclonedx_json.json" "spdx-tag-value:sbom_spdx_tag_value.json" "spdx-json:sbom_spdx_json.json" "github:sbom_github.json"; do
            run_cli sbom --source ./ --type directory --format "${sbom%%:*}" --output "$RESULTS_DIR/${sbom#*:}"
          done

          # --- Results ------------------------------------------------------------------
          if [ -f "$RESULTS_DIR/results.txt" ]; then
            echo "Veracode Container/IaC/Secrets Scan Summary"
            cat "$RESULTS_DIR/results.txt"
          else
            scan_error "Unable to locate scan results file: results.txt"
          fi

          # Policy result: CLI exit 3, else the results table ("Failed" row with a .rego policy,
          # else "Policy Passed = false"). unknown when a CLI error may have left results incomplete.
          if [ "$POLICY_EXIT_FAILED" = true ]; then
            POLICY_FAILED=true
          elif [ -f "$RESULTS_DIR/results.txt" ]; then
            if [ -n "$POLICY_FILE" ]; then
              if grep -Eq '^[[:space:]]+Failed[[:space:]]+│|│[[:space:]]+Failed[[:space:]]+│' "$RESULTS_DIR/results.txt"; then POLICY_FAILED=true; fi
            else
              if grep -Fq 'Policy Passed = false' "$RESULTS_DIR/results.txt"; then POLICY_FAILED=true; fi
            fi
          fi
          if [ "$POLICY_FAILED" = true ]; then
            POLICY_PASSED=false
          elif [ "$SCAN_ERROR" = true ]; then
            POLICY_PASSED=unknown
          else
            POLICY_PASSED=true
          fi

          POLICY_LABEL="${POLICY:-default}"
          if [ "$POLICY_FAILED" = true ]; then
            if is_true "${FAIL_BUILD:-false}"; then
              echo "::error::Veracode scan completed, but the application did not pass policy $(esc "$POLICY_LABEL")."
            else
              echo "::warning::Veracode scan completed, but the application did not pass policy $(esc "$POLICY_LABEL")."
            fi
          elif [ "$POLICY_PASSED" = true ] && is_true "${FAIL_BUILD:-false}"; then
            echo "Veracode scan completed and the application passed policy."
          fi

          # A CLI error with break_build_on_error exits with the CLI's own code; it wins over a policy
          # failure because the results may be incomplete. Else 3 when policy was not passed and
          # break_build_policy_findings is on. Else 0.
          EXIT_CODE=0
          if [ "$SCAN_ERROR" = true ] && is_true "${FAIL_BUILD_ON_ERROR:-false}"; then
            EXIT_CODE="$CLI_ERROR_RC"
            if [ "$EXIT_CODE" -eq 0 ]; then EXIT_CODE=1; fi
            echo "Note: Build failed due to break_build_on_error flag being set to true."
          elif [ "$POLICY_FAILED" = true ] && is_true "${FAIL_BUILD:-false}"; then
            EXIT_CODE=3
          fi
          finish "$POLICY_PASSED" "$EXIT_CODE"

      # Upload problems never fail the job (same as the action, which ignored upload errors).
      - name: Store Veracode IaC/Secrets Scanning results
        if: ${{ !cancelled() }}
        continue-on-error: true
        uses: actions/upload-artifact@v7
        with:
          name: Veracode Container IaC Secrets Scanning Results
          path: ${{ runner.temp }}/veracode-iac-results/
          if-no-files-found: ignore
"""


# Every earlier _IAC_RBAC_STEP_BLOCK this script shipped: sha256 of the block as written at indent 6,
# LF line endings, VERACODE_TEAMS emptied -> its line count. A converted workflow whose block is
# exactly one of these is upgraded to the current block, keeping its VERACODE_TEAMS line; a block
# edited by hand matches none and is left alone (block_customized).
_IAC_RBAC_PREVIOUS_BLOCKS = {
    "2e592a6d9ef8148cd89b6a881d771fbaf17776af712116333b2d23501f2d2f58": 207,
    "2e7a6aed1854d1790c0f0be81a2f5d8c323872cce39b019c131e333690df7587": 214,
    "3d4bcb59ac4906cbecd908213c36097f3ff4506777cfe9982f058369c40a9b85": 278,
    "594d8b1162d3aef8f067d81b104cf1c6463ae86f624727fe66b96847ec532c80": 216,
    "91acbc0fac313895f08c1992a623163f768f469d864dd71cc1021212d5f0e528": 210,
    "9d5712083150f425f5f235690a34bcdb2b1d957beffff6c9c756472d995265a7": 210,
    "ab4054625c868db025407cfadb1a2af0da12b19aae2f9f3b06a90b1ad963d2fd": 194,
    "ab78c301697499b14573851a5c1eb7b0ff22b1e0c85d64e0af9feb893e52047c": 212,
    "b208be2e5aa403cb5d9590ec6af3a812a655243ba8f683602d0650a3ed84096a": 320,
    "ed23a27cb04ae103bfca7fc3ebe18943799dc9410d4138795bddc571175cdbad": 274,
}


_IAC_TEAMS_ANY_LINE_RE = re.compile(r"^(?P<ind>[ \t]+)VERACODE_TEAMS:[^\n]*$", re.MULTILINE)


def _iac_block_fingerprint(lines: list[str], item_indent: int) -> str:
    """sha256 of block lines as they'd be at indent 6 with LF and an empty VERACODE_TEAMS."""
    delta = item_indent - _IAC_BLOCK_INDENT
    out: list[str] = []
    for line in lines:
        line = line.replace(_CRLF, "\n")
        if not line.endswith("\n"):
            line += "\n"
        if line.strip() and delta > 0:
            line = line[min(delta, _indent_of(line)):]
        elif line.strip() and delta < 0:
            line = " " * -delta + line
        out.append(line)
    text = _IAC_TEAMS_ANY_LINE_RE.sub(lambda m: m["ind"] + 'VERACODE_TEAMS: ""', "".join(out))
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _upgrade_iac_block(content: str) -> tuple[str, str]:
    """(content, action): the managed block upgraded to the current one when it is an earlier Bulk
    version (block_upgraded), already_current, or block_customized (edited by hand: left alone)."""
    lines = content.splitlines(keepends=True)
    start = next((i for i, ln in enumerate(lines) if ln.strip().startswith(_IAC_RBAC_MARKER)), None)
    if start is None:
        return content, "block_customized"
    item_indent = _indent_of(lines[start])
    current = _IAC_RBAC_STEP_BLOCK.count("\n")
    if _iac_block_fingerprint(lines[start:start + current], item_indent) == _iac_block_fingerprint(
            _IAC_RBAC_STEP_BLOCK.splitlines(keepends=True), _IAC_BLOCK_INDENT):
        return content, "already_current"
    for digest, count in _IAC_RBAC_PREVIOUS_BLOCKS.items():
        old = lines[start:start + count]
        if len(old) == count and _iac_block_fingerprint(old, item_indent) == digest:
            eol = _CRLF if _CRLF in content else "\n"
            teams_line = next((ln.rstrip("\r\n") for ln in old if _IAC_TEAMS_ANY_LINE_RE.match(ln.rstrip("\r\n"))), None)
            block = _render_iac_block("", item_indent, eol)
            if teams_line is not None:  # keep the existing VERACODE_TEAMS line exactly (value and comment)
                block = _IAC_TEAMS_ANY_LINE_RE.sub(lambda m: teams_line, block.replace(_CRLF, "\n"), count=1)
                block = block if eol == "\n" else block.replace("\n", eol)
            return "".join(lines[:start]) + block + "".join(lines[start + count:]), "block_upgraded"
    return content, "block_customized"


def _yaml_dq(value: str) -> str:
    """YAML double-quoted scalar (backslash, quote and line breaks escaped)."""
    out = value.replace("\\", "\\\\").replace('"', '\\"')
    for ch, esc in ((chr(10), "n"), (chr(13), "r"), (chr(9), "t")):
        out = out.replace(ch, "\\" + esc)
    return '"' + out + '"'


def _yaml_scalar_value(raw: str) -> str:
    """Value of a one-line YAML scalar; a trailing ` # comment` is not part of it."""
    value, _ = _parse_inline_scalar(" " + raw)
    if value is not None:
        return value
    raw = raw.strip()
    if len(raw) >= 2 and raw[0] == raw[-1] == '"':
        return raw[1:-1].replace('\\"', '"').replace("\\\\", "\\")
    if len(raw) >= 2 and raw[0] == raw[-1] == "'":
        return raw[1:-1].replace("''", "'")
    return raw


def _indent_of(line: str) -> int:
    return len(line) - len(line.lstrip(" \t"))


def _render_iac_block(teams_value: str, item_indent: int, eol: str = "\n") -> str:
    block = _IAC_RBAC_STEP_BLOCK.replace(
        _IAC_TEAMS_PLACEHOLDER,
        f"          VERACODE_TEAMS: {_yaml_dq(normalize_teams_for_cli(teams_value))}\n",
        1,
    )
    delta = item_indent - _IAC_BLOCK_INDENT
    if delta != 0:
        out: list[str] = []
        for line in block.splitlines(keepends=True):
            if not line.strip():
                out.append(line)
            elif delta > 0:
                out.append(" " * delta + line)
            else:
                out.append(line[min(-delta, _indent_of(line)):])
        block = "".join(out)
    return block if eol == "\n" else block.replace("\n", eol)


def _replace_iac_action_step(content: str, teams_value: str) -> tuple[str, bool]:
    """Replace the veracode/container_iac_secrets_scanning step with the CLI block.

    Returns (content, changed). Leaves the content untouched when the action
    step is not found or the surrounding YAML is not shaped as expected.
    """
    lines = content.splitlines(keepends=True)
    uses_idx = next((i for i, ln in enumerate(lines) if _IAC_ACTION_USES_RE.match(ln)), None)
    if uses_idx is None:
        return content, False

    uses_line = lines[uses_idx]
    item_m = _YAML_ITEM_RE.match(uses_line)
    if item_m:
        start, item_indent = uses_idx, len(item_m.group("indent"))
    else:
        key_indent = _indent_of(uses_line)
        start = -1
        item_indent = -1
        for i in range(uses_idx - 1, -1, -1):
            ln = lines[i]
            if not ln.strip() or ln.lstrip().startswith("#"):
                continue
            m = _YAML_ITEM_RE.match(ln)
            if m and len(m.group("indent")) < key_indent:
                start, item_indent = i, len(m.group("indent"))
                break
            if _indent_of(ln) < key_indent:
                return content, False
        if start < 0:
            return content, False

    end = start + 1
    last_content = start
    while end < len(lines):
        ln = lines[end]
        if ln.strip():
            if _indent_of(ln) <= item_indent:
                break
            last_content = end
        end += 1
    end = last_content + 1

    rest = "".join(lines[end:])
    before = "".join(lines[:start])
    eol = _CRLF if _CRLF in content else "\n"
    block = _render_iac_block(teams_value, item_indent, eol)
    # Keep a blank line between the block and whatever followed the old step.
    sep = eol if rest and rest.split("\n", 1)[0].strip() else ""
    return before + block + sep + rest, True


def _update_iac_teams_value(content: str, teams_value: str, update_existing: bool) -> tuple[str, bool, bool]:
    """(content, changed, kept): kept when a different non-empty value is left alone."""
    desired = normalize_teams_for_cli(teams_value)
    changed = kept = False

    def replacer(m: re.Match) -> str:
        nonlocal changed, kept
        current, comment = _parse_inline_scalar(" " + m.group("value"))
        if current is None:
            current, comment = _yaml_scalar_value(m.group("value")), ""
        if current == desired:
            return m.group(0)
        if current and not update_existing:
            kept = True
            return m.group(0)
        changed = True
        prefix = m.group("prefix")
        if not prefix.endswith((" ", "\t")):
            prefix += " "
        return prefix + _yaml_dq(desired) + comment

    new_content = _IAC_TEAMS_LINE_RE.sub(replacer, content, count=1)
    return new_content, changed, kept


def apply_iac_rbac(content: str, teams_value: str, update_existing: bool = True) -> tuple[str, bool, str]:
    """Convert the IaC workflow to the CLI-with-RBAC step and/or set its teams.

    Returns (content, changed, action) where action is one of: converted, block_upgraded (an earlier
    Bulk block replaced by the current one, VERACODE_TEAMS kept), teams_updated, already_current,
    kept_existing, block_customized / teams_updated_block_customized (block edited by hand: not
    upgraded), action_step_not_found.
    """
    if _IAC_RBAC_MARKER in content:
        upgraded, block_action = _upgrade_iac_block(content)
        new_content, changed, kept = _update_iac_teams_value(upgraded, teams_value, update_existing)
        if block_action == "block_upgraded":
            return new_content, True, "block_upgraded"
        if block_action == "block_customized":
            return new_content, changed, "teams_updated_block_customized" if changed else "block_customized"
        return new_content, changed, "teams_updated" if changed else "kept_existing" if kept else "already_current"
    new_content, converted = _replace_iac_action_step(content, teams_value)
    if converted:
        return new_content, True, "converted"
    return content, False, "action_step_not_found"


def _apply_teams_to_workflow(
    workflow_path: str, content: str, teams_value: str, update_existing: bool,
) -> tuple[str, bool, str]:
    """Return (new_content, changed, action) for one workflow file.

    A change is only returned when the result parses as YAML and differs from
    the original in nothing but the managed teams key (or, for an IaC
    conversion, the scanner job); otherwise action is invalid_yaml.
    """
    if workflow_path == IAC_WORKFLOW_PATH:
        new_content, changed, action = apply_iac_rbac(content, teams_value, update_existing)
    else:
        new_content, changed, action = _edit_uploadandscan_teams(content, teams_value, update_existing)
    if changed and not _workflow_edit_is_valid(workflow_path, content, new_content, teams_value, action):
        return content, False, "invalid_yaml"
    return new_content, changed, action


def inject_teams_into_workflows(
    api_base: str, org: str, repo: str, token: str, teams_value: str,
    update_existing: bool = False,
    log: Callable[[str], None] = tprint,
    include_iac_rbac: bool = False,
    file_actions: dict[str, str] | None = None,
    existing_teams: dict[str, str] | None = None,
) -> tuple[bool, str]:
    """Inject/update teams in the policy and sandbox scan workflows and, with
    include_iac_rbac, convert the IaC/Secrets workflow to the Veracode CLI with
    RBAC (--app-name/--create-app/--teams) and keep its teams in sync.

    Without update_existing, a non-empty teams value already in a file is kept,
    and a new IaC step takes the teams already in the policy (else sandbox) scan
    workflow, so all scan types of a repo keep the same teams.

    file_actions / existing_teams, when given, receive per-file actions and the
    teams each file had before this run, for the report.
    """
    workflow_files = [
        ".github/workflows/veracode-policy-scan.yml",
        ".github/workflows/veracode-sandbox-scan.yml",
    ]
    if include_iac_rbac:
        workflow_files.append(IAC_WORKFLOW_PATH)
    modified_count = 0
    kept_count = 0
    failed_count = 0
    files_checked = 0
    found_teams: dict[str, str] = {}

    def record(path: str, action: str) -> None:
        if file_actions is not None:
            file_actions[path.split("/")[-1]] = action

    for workflow_path in workflow_files:
        file_name = workflow_path.split("/")[-1]
        url = f"{api_base}/repos/{org}/{repo}/contents/{workflow_path}"
        r = request("GET", url, token, params={"ref": "main"})
        if r.status_code == 404:
            record(workflow_path, "not_found")
            continue
        if r.status_code != 200:
            failed_count += 1
            record(workflow_path, f"get_failed:{r.status_code}")
            log(f"  [{org}] Failed to fetch {workflow_path} on main: HTTP {r.status_code}")
            continue

        files_checked += 1
        file_data = r.json()
        sha = file_data.get("sha")
        raw_content = b64decode(file_data.get("content", "")).decode("utf-8")
        found_teams[workflow_path] = existing_workflow_teams(workflow_path, raw_content)
        if existing_teams is not None and found_teams[workflow_path]:
            existing_teams[file_name] = found_teams[workflow_path]
        file_teams = teams_value
        if workflow_path == IAC_WORKFLOW_PATH and not update_existing:
            file_teams = (found_teams.get(".github/workflows/veracode-policy-scan.yml")
                          or found_teams.get(".github/workflows/veracode-sandbox-scan.yml")
                          or teams_value)

        try:
            new_content, changed, action = _apply_teams_to_workflow(
                workflow_path, raw_content, file_teams, update_existing,
            )
            if not changed:
                if action == "action_step_not_found":
                    log(f"  [{org}] {file_name}: veracode/container_iac_secrets_scanning step not found - "
                        f"IaC RBAC not applied, manual review needed.")
                elif action == "invalid_yaml":
                    failed_count += 1
                    log(f"  [{org}] {file_name}: edit would not produce valid YAML (or would change "
                        f"other keys) - not written, manual review needed.")
                elif action == "unrecognized_teams_value":
                    log(f"  [{org}] {file_name}: existing 'teams' value is not a plain string or list - "
                        f"not changed, manual review needed.")
                elif action == "block_customized":
                    log(f"  [{org}] {file_name}: IaC step was edited by hand - not upgraded to the current "
                        f"Bulk version; manual review needed.")
                elif action == "kept_existing":
                    kept_count += 1
                    log(f"  [{org}] {file_name}: kept existing teams "
                        f"'{found_teams[workflow_path]}' (--overwrite-teams replaces them)")
                record(workflow_path, action)
                continue

        except Exception as exc:
            failed_count += 1
            log(f"  [{org}] Regex injection error for {workflow_path}: {exc}")
            record(workflow_path, f"error:{exc}")
            continue

        if action == "converted":
            message = f"Convert {file_name} to Veracode CLI with RBAC (app profile and teams)"
        elif action == "block_upgraded":
            message = f"Upgrade the Veracode CLI step in {file_name}"
        else:
            message = f"Update teams parameter in {file_name}"
        payload = {
            "message": message,
            "content": b64encode(new_content.encode("utf-8")).decode("utf-8"),
            "sha": sha,
            "branch": "main",
        }
        r = put_contents(url, token, payload, log)

        if r.status_code == 409 and not _pr_required(r):
            # Stale sha race: re-fetch and retry once with fresh sha.
            log(f"  [{org}] PUT {workflow_path} returned 409 (stale sha) - refetching and retrying")
            r_refetch = request("GET", url, token, params={"ref": "main"})
            if r_refetch.status_code == 200:
                fresh_sha = r_refetch.json().get("sha")
                fresh_content = b64decode(r_refetch.json().get("content", "")).decode("utf-8")
                fresh_new, fresh_changed, fresh_action = _apply_teams_to_workflow(
                    workflow_path, fresh_content, file_teams, update_existing,
                )
                if not fresh_changed:
                    if fresh_action == "invalid_yaml":
                        failed_count += 1
                    elif fresh_action == "kept_existing":
                        kept_count += 1
                    record(workflow_path, fresh_action)
                    continue
                action = fresh_action
                payload["sha"] = fresh_sha
                payload["content"] = b64encode(fresh_new.encode("utf-8")).decode("utf-8")
                r = put_contents(url, token, payload, log)

        if r.status_code in (200, 201):
            modified_count += 1
            record(workflow_path, action)
            if action == "converted":
                source = "" if file_teams == teams_value else ", from the policy/sandbox workflow"
                log(f"  [{org}] {file_name}: converted to Veracode CLI with RBAC "
                    f"(teams: {normalize_teams_for_cli(file_teams) or 'none'}{source})")
            elif action == "block_upgraded":
                log(f"  [{org}] {file_name}: upgraded the Veracode CLI step to the current version (teams kept)")
            elif action == "teams_updated_block_customized":
                log(f"  [{org}] {file_name}: teams updated; the IaC step was edited by hand and was not "
                    f"upgraded to the current Bulk version")
        elif r.status_code == 409:
            failed_count += 1
            record(workflow_path, "failed:409")
            log(f"  [{org}] {workflow_path} on main: 409 conflict after retry. "
                f"Likely a branch protection rule requires PRs - manual fix needed.")
        elif r.status_code == 422 and "protected branch" in r.text.lower():
            failed_count += 1
            record(workflow_path, "failed:protected_branch")
            log(f"  [{org}] {workflow_path} on main: protected branch - direct push rejected. "
                f"Manual fix or PR required.")
        else:
            failed_count += 1
            record(workflow_path, f"failed:{r.status_code}")
            log(f"  [{org}] Failed to update {workflow_path} on main: {r.status_code} {r.text[:200]}")

    if failed_count > 0:
        if modified_count > 0:
            return False, f"failed_{failed_count}_files_updated_{modified_count}"
        return False, f"failed_{failed_count}_files"
    if modified_count > 0:
        return True, f"teams_updated_{modified_count}_files"
    if kept_count > 0:
        return True, f"teams_kept_existing_{kept_count}_files"
    if files_checked == 0:
        return False, "no_workflow_files_found"
    return True, "teams_already_current"
