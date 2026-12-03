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
        self.run_calls: list[tuple[str, float | None]] = []

    def connect(self) -> None:
        pass

    def mkdir(self, path: str) -> None:
        self.directories.append(path)

    def write_file(self, path: str, content: str, mode: int = 0o600) -> None:
        self.files[path] = (content, mode)

    def write_file_atomic(self, path: str, content: str, mode: int = 0o600) -> None:
        self.write_file(path, content, mode)

    def exists(self, path: str) -> bool:
        return path in self.files

    def read_file(self, path: str) -> str:
        return self.files[path][0]

    def run(self, command: str, timeout: float | None = None) -> tuple[int, str, str]:
        self.run_calls.append((command, timeout))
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

    def test_pr_start_never_initializes_pat_monitoring(self) -> None:
        """PAT validation or supervisor startup must never delay PR watchers."""
        manager = FakeSSHManager()
        with patch.multiple(
            server,
            GITHUB_TOKEN="test-token",
            _preflight=lambda *args: {"ready": True, "errors": []},
            _manager=lambda: manager,
            _find_running_watch=lambda *args: None,
            _ensure_remote_source=lambda *args: False,
        ), patch.object(
            server, "_register_pat", side_effect=AssertionError("PR startup must not register a PAT")
        ):
            result = server._start_watch("example", "project", 17, job_id="job-pr-only")

        self.assertEqual(result["status"], "starting")
        self.assertEqual(len(manager.background_commands), 1)

    def test_url_entrypoint_never_calls_pat_registration(self) -> None:
        with patch.object(server, "_start_watch", return_value={"status": "starting"}) as start, patch.object(
            server, "_register_pat", side_effect=AssertionError("URL entrypoint must not register a PAT")
        ):
            result = server.watch_pr_url("https://github.example.com/example/project/pull/17")

        self.assertEqual(result["status"], "starting")
        start.assert_called_once_with("example", "project", 17, None, None)

    def test_retry_detects_existing_watcher_without_source_or_pat_work(self) -> None:
        manager = FakeSSHManager()
        with patch.multiple(
            server,
            _preflight=lambda *args: {"ready": True, "errors": []},
            _manager=lambda: manager,
            _find_running_watch=lambda *args: {"job_id": "existing", "pid": 123},
            _ensure_remote_source=lambda *args: (_ for _ in ()).throw(AssertionError("no source copy")),
        ), patch.object(server, "_register_pat", side_effect=AssertionError("no PAT registration")):
            result = server._start_watch("example", "project", 17)

        self.assertEqual(result["status"], "already_running")
        self.assertFalse(manager.background_commands)

    def test_unchanged_pat_registration_skips_validation_and_registration(self) -> None:
        manager = FakeSSHManager()
        with patch.multiple(
            server,
            GITHUB_API_BASE="https://github.example.com/api/v3",
            GITHUB_TOKEN="test-token",
            SLACK_WEBHOOK_URL="https://hooks.example.test/workflow",
            SLACK_USER_EMAIL="developer@example.com",
            TOKEN_EXPIRY_ALERT_HOURS=24,
            FYRE_HTTPS_PROXY=None,
            FYRE_HTTP_PROXY=None,
            FYRE_NO_PROXY=None,
            FYRE_REQUESTS_CA_BUNDLE=None,
        ):
            registration_id = server._pat_registration_id()
            fingerprint = server.PATRegistrationStore.configuration_fingerprint(
                github_host=server._pat_host(), api_base=server.GITHUB_API_BASE,
                token=server.GITHUB_TOKEN, recipient=server.SLACK_USER_EMAIL,
                webhook_url=server.SLACK_WEBHOOK_URL, threshold_hours=server.TOKEN_EXPIRY_ALERT_HOURS,
                network=server._pat_network_settings(),
            )
            manager.files[server._remote_pat_metadata_path(registration_id)] = ((
                '{"enabled": true, "account": "example-user", "github_host": "github.example.com", '
                '"expires_at": "Unknown", "configuration_fingerprint": "' + fingerprint + '"}'
            ), 0o600)
            result = server._register_pat(manager, explicit=True)

        self.assertEqual(result["status"], "already_active")
        self.assertEqual(len(manager.run_calls), 1)
        self.assertEqual(manager.run_calls[0][1], 20)


if __name__ == "__main__":
    unittest.main()
