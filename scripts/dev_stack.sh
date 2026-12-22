#!/usr/bin/env bash

set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
RUNTIME_DIR="$REPO_ROOT/.run"
WEB_PID_FILE="$RUNTIME_DIR/web.pid"
WEB_LISTEN_PID_FILE="$RUNTIME_DIR/web.listen.pid"
WORKER_PID_FILE="$RUNTIME_DIR/worker.pid"
WEB_LOG_FILE="$RUNTIME_DIR/web.log"
WORKER_LOG_FILE="$RUNTIME_DIR/worker.log"
DEFAULT_CONDA_ENV="dxtonia"
EXPLICIT_CONDA_ENV="${DXTONIA_CONDA_ENV:-}"
CONDA_ENV_NAME="${EXPLICIT_CONDA_ENV:-$DEFAULT_CONDA_ENV}"
# Bind the managed development server to loopback by default so LAN scanners
# cannot reach it. Set DXTONIA_HOST=0.0.0.0 only behind a reverse proxy.
DXTONIA_WEB_HOST="${DXTONIA_HOST:-127.0.0.1}"
DXTONIA_WEB_PORT="${DXTONIA_PORT:-5000}"
DXTONIA_STACK_DETACH="${DXTONIA_STACK_DETACH:-0}"
CONDA_BIN=""
PYTHON_CMD=()
STACK_STARTED_BY_SCRIPT=0

mkdir -p "$RUNTIME_DIR"

process_is_running() {
    local pid="$1"
    [[ -n "$pid" ]] && kill -0 "$pid" 2>/dev/null
}

read_listening_pid() {
    local port="$1"
    mapfile -t listening_pids < <(lsof -nP -iTCP:"$port" -sTCP:LISTEN -t 2>/dev/null || true)
    printf '%s' "${listening_pids[0]:-}"
}

read_pid() {
    local pid_file="$1"
    if [[ -f "$pid_file" ]]; then
        tr -d '[:space:]' < "$pid_file"
    fi
}

clear_stale_pid() {
    local pid_file="$1"
    local pid
    pid="$(read_pid "$pid_file")"
    if [[ -n "$pid" ]] && ! process_is_running "$pid"; then
        rm -f "$pid_file"
    fi
}

wait_for_http() {
    local url="$1"
    local label="$2"
    local attempts=30
    local i
    for ((i=1; i<=attempts; i++)); do
        if curl -fsS "$url" >/dev/null 2>&1; then
            printf '%s is ready\n' "$label"
            return 0
        fi
        sleep 1
    done
    printf 'Timed out waiting for %s\n' "$label" >&2
    return 1
}

resolve_conda_env_python() {
    local env_name="$1"
    local conda_base env_python
    conda_base="$("$CONDA_BIN" info --base 2>/dev/null || true)"
    env_python="${conda_base}/envs/${env_name}/bin/python"
    if [[ -n "$conda_base" && -x "$env_python" ]]; then
        PYTHON_CMD=("$env_python")
    else
        PYTHON_CMD=("$CONDA_BIN" run --no-capture-output -n "$env_name" python)
    fi
}

resolve_python_cmd() {
    if [[ -n "${DXTONIA_PYTHON_BIN:-}" ]]; then
        if [[ ! -x "$DXTONIA_PYTHON_BIN" ]]; then
            printf 'DXTONIA_PYTHON_BIN is not executable: %s\n' "$DXTONIA_PYTHON_BIN" >&2
            exit 1
        fi
        PYTHON_CMD=("$DXTONIA_PYTHON_BIN")
        return 0
    fi

    if [[ -n "$EXPLICIT_CONDA_ENV" ]]; then
        if ! command -v conda >/dev/null 2>&1; then
            printf 'conda command not found for DXTONIA_CONDA_ENV=%s. Install Conda or set DXTONIA_PYTHON_BIN.\n' "$EXPLICIT_CONDA_ENV" >&2
            exit 1
        fi
        CONDA_BIN="$(command -v conda)"
        resolve_conda_env_python "$EXPLICIT_CONDA_ENV"
        return 0
    fi

    if [[ -x "$REPO_ROOT/.venv/bin/python" ]]; then
        PYTHON_CMD=("$REPO_ROOT/.venv/bin/python")
        return 0
    fi

    if [[ -x "$REPO_ROOT/venv/bin/python" ]]; then
        PYTHON_CMD=("$REPO_ROOT/venv/bin/python")
        return 0
    fi

    if [[ -n "${VIRTUAL_ENV:-}" && -x "$VIRTUAL_ENV/bin/python" ]]; then
        PYTHON_CMD=("$VIRTUAL_ENV/bin/python")
        return 0
    fi

    if command -v conda >/dev/null 2>&1; then
        CONDA_BIN="$(command -v conda)"
        if "$CONDA_BIN" env list 2>/dev/null | awk '{print $1}' | grep -Fxq "$DEFAULT_CONDA_ENV"; then
            resolve_conda_env_python "$DEFAULT_CONDA_ENV"
            return 0
        fi
    fi

    if command -v python3 >/dev/null 2>&1; then
        PYTHON_CMD=("$(command -v python3)")
        return 0
    fi

    printf 'No Python environment found. Create a venv (python3 -m venv venv), set DXTONIA_PYTHON_BIN, or set DXTONIA_CONDA_ENV.\n' >&2
    exit 1
}

start_web_process() {
    local redirect_mode="$1"
    clear_stale_pid "$WEB_PID_FILE"
    clear_stale_pid "$WEB_LISTEN_PID_FILE"
    local pid
    pid="$(read_pid "$WEB_PID_FILE")"
    if [[ -n "$pid" ]] && process_is_running "$pid"; then
        printf 'Web app already running with PID %s\n' "$pid"
        return 0
    fi

    resolve_python_cmd

    local listening_pids
    listening_pids="$(lsof -nP -iTCP:"$DXTONIA_WEB_PORT" -sTCP:LISTEN -t 2>/dev/null || true)"
    if [[ -n "$listening_pids" ]]; then
        printf 'Port %s is already in use by PID(s): %s\n' "$DXTONIA_WEB_PORT" "$listening_pids" >&2
        printf 'Stop the existing process or set DXTONIA_PORT before starting the managed web app.\n' >&2
        return 1
    fi

    if [[ "$redirect_mode" == "background" ]]; then
        printf '\n[%s] Starting web app\n' "$(date '+%Y-%m-%d %H:%M:%S %z')" >> "$WEB_LOG_FILE"
        (
            cd "$REPO_ROOT"
            exec env DXTONIA_DEBUG=false DXTONIA_USE_RELOADER=false DXTONIA_HOST="$DXTONIA_WEB_HOST" DXTONIA_PORT="$DXTONIA_WEB_PORT" "${PYTHON_CMD[@]}" run.py
        ) >> "$WEB_LOG_FILE" 2>&1 &
    else
        (
            cd "$REPO_ROOT"
            exec env DXTONIA_DEBUG=false DXTONIA_USE_RELOADER=false DXTONIA_HOST="$DXTONIA_WEB_HOST" DXTONIA_PORT="$DXTONIA_WEB_PORT" "${PYTHON_CMD[@]}" run.py
        ) &
    fi

    # Keep the directly launched PID for `wait`: under `conda run` the
    # listening server is typically a descendant, and `wait` only works on
    # direct children. Track the listener PID separately for status/stop.
    launched_pid="$!"
    echo "$launched_pid" > "$WEB_PID_FILE"
    printf 'Started web app with PID %s\n' "$launched_pid"
    local probe_host="$DXTONIA_WEB_HOST"
    if [[ "$probe_host" == "0.0.0.0" ]]; then
        probe_host="127.0.0.1"
    fi
    if ! wait_for_http "http://${probe_host}:${DXTONIA_WEB_PORT}/health" "Web app"; then
        stop_process "$WEB_PID_FILE" 'web app' "$WEB_LISTEN_PID_FILE"
        return 1
    fi

    rm -f "$WEB_LISTEN_PID_FILE"
    actual_pid="$(read_listening_pid "$DXTONIA_WEB_PORT")"
    if [[ -n "$actual_pid" && "$actual_pid" != "$launched_pid" ]]; then
        echo "$actual_pid" > "$WEB_LISTEN_PID_FILE"
    fi

    if ! process_is_running "$launched_pid"; then
        printf 'Web app process exited before startup completed. Check %s for details.\n' "$WEB_LOG_FILE" >&2
        rm -f "$WEB_PID_FILE" "$WEB_LISTEN_PID_FILE"
        return 1
    fi

    if [[ "$redirect_mode" == "foreground" ]]; then
        wait "$launched_pid"
    fi
}

start_web_foreground() {
    start_web_process foreground
}

start_web_background() {
    start_web_process background
}

start_worker() {
    clear_stale_pid "$WORKER_PID_FILE"
    local pid
    pid="$(read_pid "$WORKER_PID_FILE")"
    if [[ -n "$pid" ]] && process_is_running "$pid"; then
        printf 'Worker already running with PID %s\n' "$pid"
        return 0
    fi

    resolve_python_cmd
    printf '\n[%s] Starting worker\n' "$(date '+%Y-%m-%d %H:%M:%S %z')" >> "$WORKER_LOG_FILE"
    (
        cd "$REPO_ROOT"
        exec "${PYTHON_CMD[@]}" scripts/run_worker.py
    ) >> "$WORKER_LOG_FILE" 2>&1 &
    echo $! > "$WORKER_PID_FILE"
    local worker_pid
    worker_pid="$(read_pid "$WORKER_PID_FILE")"
    printf 'Started worker with PID %s\n' "$worker_pid"
    sleep 2
    if ! process_is_running "$worker_pid"; then
        printf 'Worker exited immediately after startup. Check %s for details.\n' "$WORKER_LOG_FILE" >&2
        rm -f "$WORKER_PID_FILE"
        return 1
    fi
}

collect_descendant_pids() {
    local parent_pid="$1"
    local child_pid
    for child_pid in $(ps -eo pid=,ppid= | awk -v pp="$parent_pid" '$2 == pp {print $1}'); do
        collect_descendant_pids "$child_pid"
        printf '%s\n' "$child_pid"
    done
}

stop_process() {
    local pid_file="$1"
    local label="$2"
    local extra_pid_file="${3:-}"
    clear_stale_pid "$pid_file"
    if [[ -n "$extra_pid_file" ]]; then
        clear_stale_pid "$extra_pid_file"
    fi
    local seed_pids=()
    local pid extra_pid
    pid="$(read_pid "$pid_file")"
    extra_pid=""
    if [[ -n "$extra_pid_file" ]]; then
        extra_pid="$(read_pid "$extra_pid_file")"
    fi
    [[ -n "$pid" ]] && seed_pids+=("$pid")
    if [[ -n "$extra_pid" && "$extra_pid" != "$pid" ]]; then
        seed_pids+=("$extra_pid")
    fi
    if [[ ${#seed_pids[@]} -eq 0 ]]; then
        printf '%s is not running\n' "$label"
        return 0
    fi

    local pids=()
    local seen=" "
    local seed desc target
    for seed in "${seed_pids[@]}"; do
        while read -r desc; do
            if [[ -n "$desc" && "$seen" != *" $desc "* ]]; then
                pids+=("$desc")
                seen+="$desc "
            fi
        done < <(collect_descendant_pids "$seed")
        if [[ "$seen" != *" $seed "* ]]; then
            pids+=("$seed")
            seen+="$seed "
        fi
    done

    for target in "${pids[@]}"; do
        kill "$target" 2>/dev/null || true
    done
    local i still_running=1
    for ((i=1; i<=10; i++)); do
        still_running=0
        for target in "${pids[@]}"; do
            if process_is_running "$target"; then
                still_running=1
                break
            fi
        done
        if [[ "$still_running" -eq 0 ]]; then
            rm -f "$pid_file"
            [[ -n "$extra_pid_file" ]] && rm -f "$extra_pid_file"
            printf 'Stopped %s\n' "$label"
            return 0
        fi
        sleep 1
    done

    for target in "${pids[@]}"; do
        kill -9 "$target" 2>/dev/null || true
    done
    rm -f "$pid_file"
    [[ -n "$extra_pid_file" ]] && rm -f "$extra_pid_file"
    printf 'Force-stopped %s\n' "$label"
}

show_status() {
    clear_stale_pid "$WEB_PID_FILE"
    clear_stale_pid "$WEB_LISTEN_PID_FILE"
    clear_stale_pid "$WORKER_PID_FILE"

    local web_pid worker_pid
    web_pid="$(read_pid "$WEB_PID_FILE")"
    worker_pid="$(read_pid "$WORKER_PID_FILE")"

    if [[ -n "$web_pid" ]] && process_is_running "$web_pid"; then
        printf 'Web: running (PID %s)\n' "$web_pid"
    else
        printf 'Web: stopped\n'
    fi

    if [[ -n "$worker_pid" ]] && process_is_running "$worker_pid"; then
        printf 'Worker: running (PID %s)\n' "$worker_pid"
    else
        printf 'Worker: stopped\n'
    fi

    if docker compose ps redis >/dev/null 2>&1; then
        docker compose ps redis
    else
        printf 'Redis: unavailable via docker compose\n'
    fi
}

cleanup_managed_stack() {
    if [[ "$STACK_STARTED_BY_SCRIPT" != "1" ]]; then
        return 0
    fi
    STACK_STARTED_BY_SCRIPT=0
    stop_all
}

start_all() {
    printf 'Starting Redis...\n'
    docker compose up -d --wait redis
    start_worker
    if [[ "$DXTONIA_STACK_DETACH" == "1" ]]; then
        start_web_background
        return 0
    fi

    STACK_STARTED_BY_SCRIPT=1
    trap cleanup_managed_stack EXIT INT TERM
    if ! start_web_foreground; then
        return 1
    fi
}

stop_all() {
    stop_process "$WORKER_PID_FILE" 'worker'
    stop_process "$WEB_PID_FILE" 'web app' "$WEB_LISTEN_PID_FILE"
    printf 'Stopping Redis...\n'
    docker compose stop redis >/dev/null 2>&1 || true
    show_status
}

usage() {
    cat <<EOF
Usage: scripts/dev_stack.sh <up|down|status|restart>

Commands:
  up       Start Redis, the Flask app, and the RQ worker
  down     Stop the RQ worker, Flask app, and Redis
  status   Show current process and Redis status
  restart  Restart everything

Environment:
  DXTONIA_PYTHON_BIN  Explicit Python interpreter path (overrides auto-detection)
  DXTONIA_CONDA_ENV   Conda environment name to use (fallback default: $DEFAULT_CONDA_ENV)
  DXTONIA_HOST        Interface for the managed web app (default: 127.0.0.1).
                      Set to 0.0.0.0 only when a reverse proxy fronts it.
  DXTONIA_PORT        TCP port for the managed web app (default: 5000).
EOF
}

cd "$REPO_ROOT"

case "${1:-}" in
    up)
        start_all
        ;;
    down)
        stop_all
        ;;
    status)
        show_status
        ;;
    restart)
        stop_all
        start_all
        ;;
    *)
        usage
        exit 1
        ;;
esac
