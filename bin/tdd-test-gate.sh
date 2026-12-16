#!/usr/bin/env bash

# One-release legacy environment fallback.
export ORKEST_GRADUATED="${ORKEST_GRADUATED:-${GHOSTDEV_GRADUATED:-}}"
export ORKEST_HOOK_BLOCK="${ORKEST_HOOK_BLOCK:-${GHOSTDEV_HOOK_BLOCK:-}}"
export ORKEST_SESSION_ID="${ORKEST_SESSION_ID:-${GHOSTDEV_SESSION_ID:-}}"
export ORKEST_TDD_BASE_REF="${ORKEST_TDD_BASE_REF:-${GHOSTDEV_TDD_BASE_REF:-}}"
export ORKEST_TDD_DIFF_FILE="${ORKEST_TDD_DIFF_FILE:-${GHOSTDEV_TDD_DIFF_FILE:-}}"
export ORKEST_TDD_PENDING_DIFF="${ORKEST_TDD_PENDING_DIFF:-${GHOSTDEV_TDD_PENDING_DIFF:-}}"
export ORKEST_TDD_TARGET="${ORKEST_TDD_TARGET:-${GHOSTDEV_TDD_TARGET:-}}"
# bin/tdd-test-gate.sh — POSIX parity port of tdd-test-gate.ps1.
# Same exit contract: 0 allow, 1 warn (stderr, tool proceeds), 2 block (tool refused).
# Contract: bin/fixtures/tdd-gate/README.md. Policy: docs/research/hooks-policy.md.
set -u

REPO_ROOT="${1:-$(cd "$(dirname "$0")/.." && pwd)}"
LOG_DIR="$REPO_ROOT/logs/hooks"
LOG_FILE="$LOG_DIR/$(date +%Y-%m-%d).log"
log() { [ -d "$LOG_DIR" ] && printf '%s tdd-test-gate PreToolUse %s %s\n' "$(date -Iseconds 2>/dev/null || date)" "$1" "$2" >>"$LOG_FILE" 2>/dev/null; return 0; }

# 1. Target path: ORKEST_TDD_TARGET or stdin JSON (.tool_input.file_path).
#    Also capture session_id for graduated enforcement (step 6).
TARGET="${ORKEST_TDD_TARGET:-}"
SESSION_ID="${ORKEST_SESSION_ID:-}"
if [ -z "$TARGET" ]; then
  RAW="$(cat 2>/dev/null || true)"
  TARGET="$(printf '%s' "$RAW" | grep -o '"file_path"[[:space:]]*:[[:space:]]*"[^"]*"' | head -1 | sed 's/.*"file_path"[[:space:]]*:[[:space:]]*"//; s/"$//')"
  [ -z "$SESSION_ID" ] && SESSION_ID="$(printf '%s' "$RAW" | grep -o '"session_id"[[:space:]]*:[[:space:]]*"[^"]*"' | head -1 | sed 's/.*"session_id"[[:space:]]*:[[:space:]]*"//; s/"$//')"
fi
[ -z "$SESSION_ID" ] && SESSION_ID='nosession'
[ -z "$TARGET" ] && { log noop 'no target path'; exit 0; }

# 1b. Retired logbook: after the layout migration docs/LOGBOOK.md is no longer read; warn, never block.
# tr -s: a JSON-escaped Windows path arrives as C:\\x\\y and would otherwise become C://x//y.
NORM="$(printf '%s' "$TARGET" | tr '\\' '/' | tr -s '/')"
case "$NORM" in
  docs/LOGBOOK.md|*/docs/LOGBOOK.md)
    if [ -f "$REPO_ROOT/docs/orkest/.layout" ]; then
      printf '[tdd-gate] %s - docs/LOGBOOK.md was retired by the Orkest layout; the tracker notes and git are the record (D-90). [warn]\n' "$TARGET" >&2
      log warn "legacy logbook write: $TARGET"; exit 1
    fi ;;
esac

# 2. Impl-path classification: code ext AND not a test path.
case "$NORM" in
  *.cs|*.ts|*.tsx|*.js|*.jsx|*.py) IS_CODE=1 ;;
  *) IS_CODE=0 ;;
esac
IS_TEST=0
printf '%s' "$NORM" | grep -Eiq '(^|/)(tests?|__tests__)/|\.(test|spec)\.|(^|/)test_|_test\.' && IS_TEST=1
if [ "$IS_CODE" -ne 1 ] || [ "$IS_TEST" -eq 1 ]; then log noop "non-impl: $TARGET"; exit 0; fi

# 3. Active-IMPL gate (OQ1 proxy). Skipped in test mode (explicit diff file).
BLOCK_IMPL=0
if [ -z "${ORKEST_TDD_DIFF_FILE:-}" ]; then
  ACTIVE=""
  for d in docs docs/orkest; do
    [ -d "$REPO_ROOT/$d" ] || continue
    for f in "$REPO_ROOT/$d"/*.md; do
      [ -f "$f" ] || continue
      case "$d:$f" in docs:*-IMPL.md|docs/orkest:*-ORK.md|docs/orkest:*.imp.md) ;; *) continue ;; esac
      if grep -Eq '^- \[ \]' "$f"; then
        ACTIVE="$f"
        grep -Eq '^>[[:space:]]*block-mode:[[:space:]]*true[[:space:]]*$' "$f" && BLOCK_IMPL=1
        break
      fi
    done
    [ -n "$ACTIVE" ] && break
  done
  [ -z "$ACTIVE" ] && { log noop 'no active IMPL phase'; exit 0; }
fi

# 4. Session diff: explicit file (tests) or git diff since base (HEAD, or ORKEST_TDD_BASE_REF).
if [ -n "${ORKEST_TDD_DIFF_FILE:-}" ] && [ -f "${ORKEST_TDD_DIFF_FILE}" ]; then
  DIFF="$(cat "$ORKEST_TDD_DIFF_FILE")"
else
  BASE="${ORKEST_TDD_BASE_REF:-HEAD}"
  case "$NORM" in
    /*|[A-Za-z]:/*) DIFF_DIR="$(dirname "$NORM")" ;;
    *) DIFF_DIR="$(dirname "$REPO_ROOT/$NORM")" ;;
  esac
  while [ ! -d "$DIFF_DIR" ]; do DIFF_DIR="$(dirname "$DIFF_DIR")"; done
  git -C "$DIFF_DIR" rev-parse --verify --quiet "$BASE^{commit}" >/dev/null 2>&1 || BASE=HEAD
  DIFF="$(git -C "$DIFF_DIR" diff --no-color --no-ext-diff --no-textconv "$BASE" -- 2>/dev/null)"
fi
# A multi-file engine patch (Codex apply_patch) that adds the test alongside the code
# satisfies test-first: bin/ghostdev-hooks.py hands its added lines over here.
if [ -n "${ORKEST_TDD_PENDING_DIFF:-}" ] && [ -f "${ORKEST_TDD_PENDING_DIFF}" ]; then
  DIFF="$DIFF
$(cat "$ORKEST_TDD_PENDING_DIFF")"
fi

# 5. Check additions to test source files, including existing test bodies.
HAS_TEST=0
printf '%s\n' "$DIFF" | awk '
  /^diff --git / || /^--- (a\/|\/dev\/null)/ { known = 1; hunk = 0; test_file = 0; next }
  !hunk && /^\+\+\+ / {
    known = 1
    path = tolower(substr($0, 5))
    sub(/\t.*/, "", path)
    gsub(/^"|"$/, "", path)
    test_file = path ~ /(^|\/)(tests?|__tests__)\// || path ~ /\.(test|spec)\./ || path ~ /(^|\/)test_|_test\./
    test_file = test_file && path ~ /\.(cs|ts|tsx|js|jsx|py)$/
    next
  }
  /^@@/ { hunk = 1; next }
  /^\+/ {
    line = substr($0, 2)
    sub(/^[[:space:]]*/, "", line)
    if ((hunk && test_file && line !~ /^(\/\/|#|\/\*|\*)/ && line ~ /[[:alnum:]_]/) ||
        (!known && line ~ /^((it|describe|test)[[:space:]]*\(|\[(Test|Fact)\]|def test_)/)) {
      found = 1
      exit
    }
  }
  END { exit !found }
' && HAS_TEST=1
if [ "$HAS_TEST" -eq 1 ]; then log allow "$TARGET (test edit present)"; exit 0; fi

# 6. Violation — warn (1) or block (2). Explicit env/block-mode blocks immediately;
#    graduated enforcement (opt-in: ORKEST_GRADUATED=1) warns the first violation this
#    SESSION and blocks repeats (§6.4 warn-fatigue fix).
MSG="[tdd-gate] $TARGET - no test edit found in the session diff. Add or update a failing test (Red), then run it after the implementation (Green)."
EXPLICIT=0
if [ "${ORKEST_HOOK_BLOCK:-}" = "1" ] || [ "${GHOST_HARNESS_HOOK_BLOCK:-}" = "1" ] || [ "${MAREMOTO_METHOD_HOOK_BLOCK:-}" = "1" ] || [ "$BLOCK_IMPL" -eq 1 ]; then
  EXPLICIT=1
fi
REPEAT=0
if [ "${ORKEST_GRADUATED:-}" = "1" ] && [ "$EXPLICIT" -eq 0 ]; then
  mkdir -p "$LOG_DIR" 2>/dev/null || true
  SAFE_SID="$(printf '%s' "$SESSION_ID" | tr -c 'A-Za-z0-9_.-' '_')"
  COUNT_FILE="$LOG_DIR/tdd-violations-$SAFE_SID.count"
  N=0; [ -f "$COUNT_FILE" ] && N="$(tr -dc '0-9' < "$COUNT_FILE" 2>/dev/null || echo 0)"; [ -z "$N" ] && N=0
  N=$((N + 1)); printf '%s' "$N" > "$COUNT_FILE" 2>/dev/null || true
  [ "$N" -ge 2 ] && REPEAT=1
fi
if [ "$EXPLICIT" -eq 1 ]; then
  printf '%s [BLOCK]\n' "$MSG" >&2; log block "$TARGET"; exit 2
elif [ "$REPEAT" -eq 1 ]; then
  printf '%s [BLOCK: repeat violation this session]\n' "$MSG" >&2; log block "$TARGET"; exit 2
else
  printf '%s [warn]\n' "$MSG" >&2; log warn "$TARGET"; exit 1
fi
