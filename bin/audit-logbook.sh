#!/usr/bin/env bash
# bin/audit-logbook.sh
# Stop hook.
# Warns to stderr if the session leaves changed files uncommitted. Since D-90 (v0.1-475) git and the
# tracker are the record: no LOGBOOK entry is asked for.
# Always exits 0 (Stop hooks can't block; only warn).

set -e

REPO_ROOT="${REPO_ROOT:-$(cd "$(dirname "$0")/.." && pwd)}"
LOG_DIR="$REPO_ROOT/.claude/logs/hooks"
TODAY=$(date +%Y-%m-%d)
LOG_FILE="$LOG_DIR/$TODAY.log"

log_hook() {
    local status="$1"
    local msg="$2"
    if [ -d "$LOG_DIR" ]; then
        echo "$(date -Iseconds) audit-logbook Stop $status $msg" >> "$LOG_FILE" 2>/dev/null || true
    fi
}

cd "$REPO_ROOT"

STATUS_OUTPUT=$(git status --porcelain 2>/dev/null || true)
if [ -z "$STATUS_OUTPUT" ]; then
    log_hook noop "clean working tree"
    exit 0
fi

# Extract paths (skip the XY status chars + space)
CHANGED_PATHS=$(echo "$STATUS_OUTPUT" | awk '{$1=""; sub(/^ /, ""); print}')

if [ -z "$CHANGED_PATHS" ]; then
    log_hook noop "no changed paths"
    exit 0
fi

OTHER_TOUCHED=$(echo "$CHANGED_PATHS" | grep -vE '^\.claude/logs/|\.lock$' || true)

if [ -n "$OTHER_TOUCHED" ]; then
    COUNT=$(echo "$OTHER_TOUCHED" | wc -l | tr -d ' ')
    SAMPLE=$(echo "$OTHER_TOUCHED" | head -n 3 | tr '\n' ', ' | sed 's/, $//')
    echo "[hook] $COUNT file(s) changed and not committed; git and the tracker are the record: commit them or say why they stay. Sample: $SAMPLE" >&2
    log_hook warn "uncommitted count=$COUNT"
else
    log_hook noop "only hook logs or locks changed"
fi

exit 0
