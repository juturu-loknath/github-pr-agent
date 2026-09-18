#!/usr/bin/env bash
set -euo pipefail

PROJECT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
LOG_DIR="$PROJECT_DIR/logs"

shopt -s nullglob
for pid_file in "$LOG_DIR"/*.pid; do
  PID=$(<"$pid_file")
  if kill -0 "$PID" 2>/dev/null; then
    kill "$PID" 2>/dev/null || true
  fi
done

# This script is executed by Bash, so it can remove its own deployment after
# stopping its watchers. Leave the directory before deleting it so the remote
# agent is entirely reset for the next copy.
cd /
rm -rf "$PROJECT_DIR"
