#!/usr/bin/env bash
set -euo pipefail

PROJECT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
VENV_DIR="$PROJECT_DIR/.venv"
LOG_DIR="$PROJECT_DIR/logs"
PID_FILE="$LOG_DIR/pat-monitor-supervisor.pid"
LOCK_FILE="$PROJECT_DIR/.pat-monitor.lock"
STARTUP_LOCK_DIR="$PROJECT_DIR/.pat-monitor.starting"

mkdir -p "$LOG_DIR"
if [[ ! -x $VENV_DIR/bin/python ]]; then
  python3 -m venv "$VENV_DIR"
fi
if [[ ! -f $VENV_DIR/.requirements.txt ]] || ! cmp -s "$PROJECT_DIR/requirements.txt" "$VENV_DIR/.requirements.txt"; then
  "$VENV_DIR/bin/python" -m pip install --disable-pip-version-check --timeout 10 --retries 1 -r "$PROJECT_DIR/requirements.txt" >/dev/null
  cp "$PROJECT_DIR/requirements.txt" "$VENV_DIR/.requirements.txt"
fi
if [[ ${1:-} == "--prepare" ]]; then
  exit 0
fi
# mkdir is atomic across concurrent SSH sessions. It ensures only one caller
# creates or replaces the PID file; the supervisor's flock remains the longer
# lived protection against duplicate monitor processes.
if ! mkdir "$STARTUP_LOCK_DIR" 2>/dev/null; then
  for _ in {1..20}; do
    if [[ -f $PID_FILE ]] && kill -0 "$(<"$PID_FILE")" 2>/dev/null; then
      printf '%s\n' "$(<"$PID_FILE")"
      exit 0
    fi
    sleep 0.1
  done
  echo "PAT monitor startup is already in progress" >&2
  exit 1
fi
trap 'rmdir "$STARTUP_LOCK_DIR" 2>/dev/null || true' EXIT
if [[ -f $PID_FILE ]] && kill -0 "$(<"$PID_FILE")" 2>/dev/null; then
  printf '%s\n' "$(<"$PID_FILE")"
  exit 0
fi
rm -f "$PID_FILE"

# A detached supervisor keeps one service alive after an unexpected monitor
# exit. It cannot survive a VM reboot without host-level service management.
nohup bash -c '
  exec 9>"$1"
  flock -n 9 || exit 0
  while true; do
    "$2/bin/python" "$3/run_pat_monitor.py"
    sleep 60
  done
' _ "$LOCK_FILE" "$VENV_DIR" "$PROJECT_DIR" >> "$LOG_DIR/pat-monitor-supervisor.log" 2>&1 < /dev/null &
PID=$!
printf '%s\n' "$PID" > "$PID_FILE"
printf '%s\n' "$PID"
