"""Mocked tests for isolated per-job remote watcher configuration."""

from __future__ import annotations

import unittest
from unittest.mock import patch

import server


class FakeSSHManager:
    def __init__(self) -> None:
        self.directories: list[str] = []
        self.files: dict[str, tuple[str, int]] = {}
        self.background_commands: list[tuple[str, str | None]] = []

    def connect(self) -> None:
        pass

    def mkdir(self, path: str) -> None:
        self.directories.append(path)

    def write_file(self, path: str, content: str, mode: int = 0o600) -> None:
        self.files[path] = (content, mode)

    def run(self, command: str) -> tuple[int, str, str]:
        return 0, "", ""

    def run_background(self, command: str, log_path: str | None = None) -> int:
        self.background_commands.append((command, log_path))
        return 123


class PerJobConfigurationTests(unittest.TestCase):
    def test_three_jobs_receive_isolated_mode_600_configuration(self) -> None:
        manager = FakeSSHManager()
        base = {
            "GITHUB_API_BASE": "https://api.example.test",
            "POLL_INTERVAL": 60,
            "REQUIRED_APPROVALS": 2,
            "AUTO_UPDATE_BRANCH": True,
            "AUTO_MERGE": True,
            "POST_CONFLICT_COMMENTS": True,
            "MONITOR_MODE": False,
            "ACTION_MODE": "auto",
            "MAX_RETRY_INTERVAL": 900,
            "FYRE_HTTPS_PROXY": None,
            "FYRE_HTTP_PROXY": None,
            "FYRE_NO_PROXY": None,
            "FYRE_REQUESTS_CA_BUNDLE": None,
            "REMOTE_AGENT_DIR": "/remote/github-pr-agent",
        }
        patches = {
            "_preflight": lambda *args: {"ready": True, "errors": []},
            "_manager": lambda: manager,
            "_find_running_watch": lambda *args: None,
            "_ensure_remote_source": lambda *args: False,
        }
        with patch.multiple(server, **base, **patches):
            for job_id, token, recipient in (
                ("job-a", "token-a", "U_A"),
                ("job-b", "token-b", "U_B"),
                ("job-c", "token-c", "U_C"),
            ):
                with patch.multiple(
                    server,
                    GITHUB_TOKEN=token,
                    SLACK_WEBHOOK_URL="https://hooks.example.test/workflow",
                    SLACK_USER_EMAIL=f"{recipient.lower()}@example.test",
                ):
                    server._start_watch("example", "project", 17, job_id=job_id)

        self.assertEqual(len(manager.files), 3)
        self.assertNotIn("/remote/github-pr-agent/.env", manager.files)
        for job_id, token, recipient in (("job-a", "token-a", "U_A"), ("job-b", "token-b", "U_B"), ("job-c", "token-c", "U_C")):
            content, mode = manager.files[f"/remote/github-pr-agent/job-env/{job_id}.env"]
            self.assertEqual(mode, 0o600)
            self.assertIn(f'GITHUB_TOKEN="{token}"', content)
            self.assertIn(f'SLACK_USER_EMAIL="{recipient.lower()}@example.test"', content)
            self.assertNotIn("token-a" if token != "token-a" else "token-b", content)

    def test_remote_job_environment_paths_are_unique(self) -> None:
        self.assertNotEqual(server._remote_job_env_path("job-a"), server._remote_job_env_path("job-b"))


if __name__ == "__main__":
    unittest.main()
