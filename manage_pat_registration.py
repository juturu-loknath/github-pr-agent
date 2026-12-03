"""Apply one short-lived, local-only PAT-monitor registration request safely."""

from __future__ import annotations

import argparse
import json
from pathlib import Path

from pat_monitoring import PATRegistrationStore


def _request(path: Path) -> dict[str, object]:
    payload = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(payload, dict):
        raise ValueError("registration request must be an object")
    return payload


def main() -> int:
    parser = argparse.ArgumentParser(description="Apply one protected PAT registration change")
    parser.add_argument("--request", required=True, help="mode-600 request file; deleted after use")
    arguments = parser.parse_args()
    path = Path(arguments.request)
    try:
        payload = _request(path)
        store = PATRegistrationStore()
        operation = payload.get("operation")
        if operation == "upsert":
            registration_id, result = store.upsert(
                github_host=str(payload["github_host"]), account=str(payload["account"]),
                api_base=str(payload["api_base"]), token=str(payload["token"]),
                recipient=str(payload["recipient"]), webhook_url=str(payload["webhook_url"]),
                threshold_hours=int(payload["threshold_hours"]),
                network=payload.get("network") if isinstance(payload.get("network"), dict) else {},
            )
            print(json.dumps({"registration_id": registration_id, "operation": result}))
            return 0
        if operation == "stop":
            stopped = store.stop_authorized(
                str(payload["registration_id"]), str(payload["token"]), str(payload["github_host"]),
                str(payload["account"]) if payload.get("account") else None,
            )
            print(json.dumps({"stopped": stopped}))
            return 0
        raise ValueError("unsupported registration operation")
    finally:
        path.unlink(missing_ok=True)


if __name__ == "__main__":
    raise SystemExit(main())
