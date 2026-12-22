#!/usr/bin/env bash

set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
DEV_STACK_SCRIPT="$REPO_ROOT/scripts/dev_stack.sh"
RUNTIME_DIR="$REPO_ROOT/.run"
CONTROL_LOG_FILE="$RUNTIME_DIR/app_control.log"

mkdir -p "$RUNTIME_DIR"

usage() {
    cat <<EOF
Usage: scripts/app_control.sh <start|stop|status|restart>

Commands:
  start    Start the app stack
  stop     Stop the app stack
  status   Show current app status
  restart  Restart the app stack
EOF
}

if [[ ! -x "$DEV_STACK_SCRIPT" ]]; then
    printf 'Required script not found or not executable: %s\n' "$DEV_STACK_SCRIPT" >&2
    exit 1
fi

run_with_log() {
    local action="$1"
    shift

    {
        printf '\n[%s] app_control %s\n' "$(date '+%Y-%m-%d %H:%M:%S %z')" "$action"
        printf 'Log files: %s, %s, %s\n' "$CONTROL_LOG_FILE" "$RUNTIME_DIR/web.log" "$RUNTIME_DIR/worker.log"
    } | tee -a "$CONTROL_LOG_FILE"

    set +e
    "$@" 2>&1 | tee -a "$CONTROL_LOG_FILE"
    local command_status=${PIPESTATUS[0]}
    set -e
    return "$command_status"
}

case "${1:-}" in
    start)
        run_with_log start env DXTONIA_STACK_DETACH=1 "$DEV_STACK_SCRIPT" up
        ;;
    stop)
        run_with_log stop "$DEV_STACK_SCRIPT" down
        ;;
    status)
        run_with_log status "$DEV_STACK_SCRIPT" status
        ;;
    restart)
        run_with_log restart env DXTONIA_STACK_DETACH=1 "$DEV_STACK_SCRIPT" restart
        ;;
    *)
        usage
        exit 1
        ;;
esac
