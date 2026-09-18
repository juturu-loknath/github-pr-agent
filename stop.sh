#!/usr/bin/env bash
set -euo pipefail

if [[ $# -ne 1 ]]; then
  echo "Usage: $0 <job-id>" >&2
  exit 2
fi

JOB_ID=$1
PROJECT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
PID_FILE="$PROJECT_DIR/logs/$JOB_ID.pid"

if [[ ! $JOB_ID =~ ^[A-Za-z0-9][A-Za-z0-9._-]*$ ]]; then
  echo "job-id may contain only letters, numbers, dots, underscores, and hyphens" >&2
  exit 2
fi

if [[ ! -f $PID_FILE ]]; then
  echo "No watcher PID file found for job: $JOB_ID" >&2
  exit 1
fi

PID=$(<"$PID_FILE")
if kill -0 "$PID" 2>/dev/null; then
  kill "$PID"
fi
rm -f "$PID_FILE"
