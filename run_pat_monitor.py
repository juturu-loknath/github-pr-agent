"""CLI entry point for the shared remote PAT monitoring service."""

from __future__ import annotations

import argparse
import time

from pat_monitoring import PAT_MONITOR_INTERVAL_SECONDS, PATMonitorService


def main() -> int:
    parser = argparse.ArgumentParser(description="Monitor registered GitHub PATs")
    parser.add_argument("--once", action="store_true", help="Check registrations once and exit")
    parser.add_argument("--registration-id", help="Check one registration once and exit")
    arguments = parser.parse_args()
    service = PATMonitorService()
    if arguments.registration_id:
        result = service.check_registration(arguments.registration_id)
        return 0 if result and result.get("last_status") != "temporary_failure" else 1
    while True:
        service.check_enabled()
        if arguments.once:
            return 0
        time.sleep(PAT_MONITOR_INTERVAL_SECONDS)


if __name__ == "__main__":
    raise SystemExit(main())
