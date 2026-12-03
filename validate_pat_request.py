"""Validate a short-lived remote PAT-monitor request before registration changes."""

from __future__ import annotations

import argparse
import json
from datetime import timezone
from pathlib import Path

from github_client import GitHubClient


def main() -> int:
    parser = argparse.ArgumentParser(description="Validate one protected PAT-monitor request")
    parser.add_argument("--request", required=True, help="mode-600 request file; deleted after use")
    arguments = parser.parse_args()
    path = Path(arguments.request)
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(payload, dict):
            raise ValueError("validation request must be an object")
        client = GitHubClient(
            timeout=10, base_url=str(payload["api_base"]), token=str(payload["token"]),
            network=payload.get("network") if isinstance(payload.get("network"), dict) else {},
        )
        account = client.get_authenticated_account()
        if not account:
            raise RuntimeError("GitHub did not return an authenticated account")
        expires_at = client.token_status.expires_at
        print(json.dumps({
            "account": account,
            "github_host": client.github_host,
            "expires_at": expires_at.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M UTC") if expires_at else "Unknown",
        }))
        return 0
    finally:
        path.unlink(missing_ok=True)


if __name__ == "__main__":
    raise SystemExit(main())
