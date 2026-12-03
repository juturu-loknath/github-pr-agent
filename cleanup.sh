#!/usr/bin/env bash
set -euo pipefail

PROJECT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
LOG_DIR="$PROJECT_DIR/logs"

# A PAT monitor can outlive PR watchers. Refuse an ordinary cleanup while it
# has registrations so source maintenance cannot silently delete credentials,
# deduplication state, or a developer's persisted opt-out. A deliberate full
# removal may pass --remove-pat-monitoring after every registration is stopped.
if [[ ${1:-} != "--remove-pat-monitoring" ]] && compgen -G "$PROJECT_DIR/pat-monitoring/registrations/*.json" > /dev/null; then
  for registration in "$PROJECT_DIR"/pat-monitoring/registrations/*.json; do
    if grep -q '"enabled": true' "$registration"; then
      echo "Active PAT monitoring registrations exist; stop them first or use --remove-pat-monitoring" >&2
      exit 2
    fi
  done
fi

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
