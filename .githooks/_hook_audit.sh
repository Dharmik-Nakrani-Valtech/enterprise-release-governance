# shellcheck shell=bash
# release-governance-hook-version: 3
# -----------------------------------------------------------------------------
# Hook audit records (DEVELOPER SAFETY CONTROL - never production evidence)
#
# Sourced by every release-governance hook. Each hook execution appends ONE
# JSON line to <git-common-dir>/release-governance/hook-audit.jsonl:
#
#   {"timestamp":"2026-12-07T10:00:00Z","hook":"pre-push","result":"BLOCKED",
#    "user":"Jane Developer","git_branch":"feature/payment",
#    "hook_version":"3","mode":"python","exit_code":1,"details":"feature/payment"}
#
# result: PASSED | BLOCKED | WARNING | SKIPPED | ERROR
#
# Pure shell (no Python needed), so a record is written even when the Python
# detector is unavailable. Writing the record never changes the hook's outcome:
# if the log cannot be written, a warning is printed and the hook continues.
# The log is local and editable by the developer; CI never reads it.
# -----------------------------------------------------------------------------

RG_HOOK_VERSION="3"

_rg_json_escape() {
  local s=$1
  s=${s//\\/\\\\}
  s=${s//\"/\\\"}
  s=${s//$'\n'/\\n}
  s=${s//$'\r'/\\r}
  s=${s//$'\t'/\\t}
  # Drop any remaining control characters (invalid in JSON strings).
  printf '%s' "$s" | LC_ALL=C tr -d '\000-\010\013\014\016-\037\177'
}

_rg_audit_file() {
  local dir
  dir="$(git rev-parse --path-format=absolute --git-common-dir 2>/dev/null)" \
    || dir="$(cd "$(git rev-parse --git-common-dir 2>/dev/null)" 2>/dev/null && pwd)" || return 1
  [ -n "$dir" ] || return 1
  printf '%s/release-governance/hook-audit.jsonl' "$dir"
}

# rg_hook_audit <hook> <result> <exit_code> [mode] [details]
rg_hook_audit() {
  local hook=$1 result=$2 code=${3:-0} mode=${4:-} details=${5:-}
  local file ts user branch line
  file="$(_rg_audit_file)" || { echo "[release-governance] hook audit not written (no git dir)" >&2; return 0; }
  mkdir -p "${file%/*}" 2>/dev/null || { echo "[release-governance] hook audit not written: ${file%/*}" >&2; return 0; }
  ts="$(date -u +%Y-%m-%dT%H:%M:%SZ)"
  user="$(git config user.name 2>/dev/null)"; [ -n "$user" ] || user="${USER:-${USERNAME:-unknown}}"
  branch="$(git symbolic-ref --short -q HEAD 2>/dev/null)" || branch="(detached)"
  case "$code" in ''|*[!0-9]*) code=0 ;; esac
  line="$(printf '{"timestamp":"%s","hook":"%s","result":"%s","user":"%s","git_branch":"%s","hook_version":"%s","mode":"%s","exit_code":%s,"details":"%s"}' \
    "$ts" "$(_rg_json_escape "$hook")" "$(_rg_json_escape "$result")" "$(_rg_json_escape "$user")" \
    "$(_rg_json_escape "$branch")" "$RG_HOOK_VERSION" "$(_rg_json_escape "$mode")" "$code" \
    "$(_rg_json_escape "$details")")"
  printf '%s\n' "$line" >> "$file" 2>/dev/null || echo "[release-governance] hook audit not written: $file" >&2
  return 0
}

# Install an EXIT trap that records exactly one line per execution.
# The hook sets RG_RESULT (optional), RG_MODE and RG_DETAILS while it runs;
# otherwise the result follows the exit code: 0 PASSED, 1 BLOCKED, other ERROR.
rg_hook_begin() {
  RG_HOOK_NAME=$1 RG_RESULT="" RG_MODE="" RG_DETAILS=""
  trap '_rg_rc=$?; rg_hook_audit "$RG_HOOK_NAME" "${RG_RESULT:-$( [ $_rg_rc -eq 0 ] && echo PASSED || { [ $_rg_rc -eq 1 ] && echo BLOCKED || echo ERROR; })}" "$_rg_rc" "$RG_MODE" "$RG_DETAILS"' EXIT
}
