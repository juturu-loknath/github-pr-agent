#!/usr/bin/env bash
set -euo pipefail

if [[ $# -ne 4 && $# -ne 5 ]]; then
  echo "Usage: $0 <owner> <repo> <pr-number> <job-id> [watcher-env-file]" >&2
  exit 2
fi

OWNER=$1
REPOSITORY=$2
PR_NUMBER=$3
JOB_ID=$4
WATCHER_ENV_FILE=${5:-""}
PROJECT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
VENV_DIR="$PROJECT_DIR/.venv"
REQUIREMENTS_FILE="$PROJECT_DIR/requirements.txt"
HASH_FILE="$VENV_DIR/.requirements.sha256"
LOG_DIR="$PROJECT_DIR/logs"
JOB_DIR="$PROJECT_DIR/jobs"
PID_FILE="$LOG_DIR/$JOB_ID.pid"
WATCHER_LOG="$LOG_DIR/$JOB_ID.watcher.log"
BOOTSTRAP_LOCK_FILE="$PROJECT_DIR/.bootstrap.lock"

if [[ ! $JOB_ID =~ ^[A-Za-z0-9][A-Za-z0-9._-]*$ ]]; then
  echo "job-id may contain only letters, numbers, dots, underscores, and hyphens" >&2
  exit 2
fi

if [[ -z $WATCHER_ENV_FILE ]]; then
  WATCHER_ENV_FILE="$PROJECT_DIR/.env"
fi
if [[ ! -r $WATCHER_ENV_FILE ]]; then
  echo "Watcher environment file is not readable" >&2
  exit 2
fi

# A per-job file is the single source of configuration for a remote watcher.
# Clear inherited values first so another developer's account environment cannot
# override this job's GitHub, proxy, or Slack settings.
unset GITHUB_TOKEN GITHUB_API_BASE REQUIRED_APPROVALS POLL_INTERVAL
unset AUTO_UPDATE_BRANCH AUTO_MERGE POST_CONFLICT_COMMENTS MONITOR_MODE ACTION_MODE MAX_RETRY_INTERVAL
unset HTTPS_PROXY HTTP_PROXY NO_PROXY REQUESTS_CA_BUNDLE SLACK_WEBHOOK_URL SLACK_USER_EMAIL

mkdir -p "$JOB_DIR" "$LOG_DIR"

install_python_venv_support() {
  if command -v dnf >/dev/null 2>&1; then
    dnf install -y python3-pip python3-setuptools
  elif command -v yum >/dev/null 2>&1; then
    yum install -y python3-pip python3-setuptools
  elif command -v apt-get >/dev/null 2>&1; then
    apt-get update
    apt-get install -y python3-pip python3-venv
  else
    echo "Cannot install Python venv support: no supported package manager found." >&2
    return 1
  fi
}

create_venv() {
  rm -rf "$VENV_DIR"
  if python3 -m venv "$VENV_DIR" && "$VENV_DIR/bin/python" -m pip --version >/dev/null 2>&1; then
    return 0
  fi

  rm -rf "$VENV_DIR"
  install_python_venv_support
  python3 -m venv "$VENV_DIR"
  "$VENV_DIR/bin/python" -m pip --version >/dev/null 2>&1
}

if [[ -f $PID_FILE ]]; then
  EXISTING_PID=$(<"$PID_FILE")
  if kill -0 "$EXISTING_PID" 2>/dev/null; then
    printf '%s\n' "$EXISTING_PID"
    exit 0
  fi
  rm -f "$PID_FILE"
fi

# Multiple PR jobs share one virtual environment. Serialize only its setup;
# the long-running watchers themselves remain independent.
BOOTSTRAP_LOCKED=false
if command -v flock >/dev/null 2>&1; then
  exec 9>"$BOOTSTRAP_LOCK_FILE"
  flock 9
  BOOTSTRAP_LOCKED=true
fi

if [[ ! -x $VENV_DIR/bin/python ]]; then
  create_venv
fi

REPAIR_VENV=false
if ! "$VENV_DIR/bin/python" -m pip --version >/dev/null 2>&1; then
  # A venv can be left without both pip and ensurepip. Rebuild it from the
  # system interpreter, installing system venv support if this is a clean VM.
  create_venv
  REPAIR_VENV=true
fi

REQUIREMENTS_HASH=$(shasum -a 256 "$REQUIREMENTS_FILE" | awk '{print $1}')
if [[ $REPAIR_VENV == true ]] || [[ ! -f $HASH_FILE ]] || [[ $(<"$HASH_FILE") != "$REQUIREMENTS_HASH" ]]; then
  "$VENV_DIR/bin/python" -m pip install --disable-pip-version-check -r "$REQUIREMENTS_FILE"
  printf '%s\n' "$REQUIREMENTS_HASH" > "$HASH_FILE"
fi

"$VENV_DIR/bin/python" -c 'import dotenv, fastmcp, paramiko, requests'

if [[ $BOOTSTRAP_LOCKED == true ]]; then
  flock -u 9
  exec 9>&-
fi

GITHUB_PR_AGENT_ENV_FILE="$WATCHER_ENV_FILE" nohup "$VENV_DIR/bin/python" "$PROJECT_DIR/run_watcher.py" \
  --owner "$OWNER" \
  --repo "$REPOSITORY" \
  --pr-number "$PR_NUMBER" \
  --job-id "$JOB_ID" \
  >> "$WATCHER_LOG" 2>&1 < /dev/null &

PID=$!
printf '%s\n' "$PID" > "$PID_FILE"
printf '%s\n' "$PID"
