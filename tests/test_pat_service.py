"""Isolated tests for the deployment-level PAT monitoring service."""

from __future__ import annotations

import os
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

import requests

import pat_monitoring
from github_client import GitHubAuthenticationError, GitHubTokenStatus
from job_manager import JobManager
from pat_monitoring import PATRegistrationStore, PATMonitorService
from token_notification_store import TokenNotificationStore
from watcher import Watcher


NOW = datetime.now(timezone.utc)


class _Client:
    def __init__(self, status: GitHubTokenStatus, account: str = "example-user") -> None:
        self.token = "test-token"
        self.token_status = status
        self._account = account

    def get_authenticated_account(self) -> str:
        return self._account


class _Notifier:
    sent: list[str] = []

    def __init__(self, webhook_url: str, recipient: str) -> None:
        del webhook_url, recipient

    def send_pat(self, event: str, *args: object) -> object:
        del args
        self.sent.append(event)
        return object()


class PATRegistrationStoreTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.store = PATRegistrationStore(self.root / "registrations")

    def _upsert(
        self,
        recipient: str = "developer@example.com",
        token: str = "test-token",
        network: dict[str, str | None] | None = None,
    ) -> tuple[str, str]:
        return self.store.upsert(
            github_host="github.example.com",
            account="example-user",
            api_base="https://github.example.com/api/v3",
            token=token,
            recipient=recipient,
            webhook_url="https://hooks.example.test/workflow",
            threshold_hours=6,
            network=network or {"https_proxy": "", "http_proxy": "", "no_proxy": "", "ca_bundle": ""},
        )

    def test_registration_is_rotation_stable_and_secrets_are_isolated(self) -> None:
        registration_id, operation = self._upsert()
        self.assertEqual(operation, "started")
        same_id, operation = self._upsert(token="replacement-token")
        self.assertEqual(same_id, registration_id)
        self.assertEqual(operation, "updated")
        metadata, credentials = self.store.load(registration_id)
        self.assertIsNotNone(metadata)
        self.assertIsNotNone(credentials)
        self.assertNotIn("replacement-token", str(metadata))
        self.assertEqual(credentials["token"], "replacement-token")
        self.assertEqual(os.stat(self.store.registrations / f"{registration_id}.json").st_mode & 0o777, 0o600)
        self.assertEqual(os.stat(self.store.credentials / f"{registration_id}.json").st_mode & 0o777, 0o600)

    def test_concurrent_independent_developers_remain_isolated(self) -> None:
        recipients = [f"developer-{index}@example.com" for index in range(15)]
        def create(index: int) -> tuple[str, str]:
            return self._upsert(
                recipients[index], f"token-{index}",
                {
                    "https_proxy": f"https://proxy-{index}.example.test",
                    "http_proxy": f"http://proxy-{index}.example.test",
                    "no_proxy": f"service-{index}.example.test",
                    "ca_bundle": f"/path/to/ca-{index}.pem",
                },
            )
        with ThreadPoolExecutor(max_workers=15) as executor:
            results = list(executor.map(create, range(15)))
        self.assertEqual(len({registration_id for registration_id, _ in results}), 15)
        self.assertEqual(len(self.store.enabled()), 15)
        for index, (registration_id, _) in enumerate(results):
            _, credentials = self.store.load(registration_id)
            self.assertEqual(credentials["token"], f"token-{index}")
            self.assertEqual(credentials["recipient"], recipients[index])
            self.assertEqual(credentials["https_proxy"], f"https://proxy-{index}.example.test")
            self.assertEqual(credentials["ca_bundle"], f"/path/to/ca-{index}.pem")
        stopped_id = results[0][0]
        self.assertTrue(self.store.stop(stopped_id, "token-0", "github.example.com"))
        self.assertEqual(len(self.store.enabled()), 14)
        self.assertIsNone(self.store.load(stopped_id)[1])

    def test_conflicting_account_cannot_replace_registration(self) -> None:
        self._upsert()
        with self.assertRaises(ValueError):
            self.store.upsert(
                github_host="github.example.com", account="different-user",
                api_base="https://github.example.com/api/v3", token="test-token",
                recipient="developer@example.com", webhook_url="https://hooks.example.test/workflow",
                threshold_hours=24, network={},
            )

    def test_validated_account_can_stop_rotated_registration_without_affecting_others(self) -> None:
        registration_id, _ = self._upsert()
        other_id, _ = self._upsert("other@example.com")
        self.assertTrue(
            self.store.stop_authorized(
                registration_id, "replacement-token", "github.example.com", account="example-user"
            )
        )
        self.assertFalse(self.store.load(registration_id)[0]["enabled"])
        self.assertTrue(self.store.load(other_id)[0]["enabled"])

    def test_opt_out_persists_across_restart_and_explicit_upsert_resumes(self) -> None:
        registration_id, _ = self._upsert()
        self.assertTrue(self.store.stop(registration_id, "test-token", "github.example.com"))
        restarted_store = PATRegistrationStore(self.root / "registrations")
        metadata, credentials = restarted_store.load(registration_id)
        self.assertFalse(metadata["enabled"])
        self.assertIsNone(credentials)
        self.assertEqual(restarted_store.enabled(), [])
        same_id, operation = restarted_store.upsert(
            github_host="github.example.com", account="example-user",
            api_base="https://github.example.com/api/v3", token="replacement-token",
            recipient="developer@example.com", webhook_url="https://hooks.example.test/workflow",
            threshold_hours=24, network={},
        )
        self.assertEqual(same_id, registration_id)
        self.assertEqual(operation, "resumed")
        self.assertEqual(len(restarted_store.enabled()), 1)


class PATMonitorServiceTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        root = Path(self.temporary.name)
        self.root = root
        self.store = PATRegistrationStore(root / "registrations")
        self.registration_id, _ = self.store.upsert(
            github_host="github.example.com", account="example-user",
            api_base="https://github.example.com/api/v3", token="test-token",
            recipient="developer@example.com", webhook_url="https://hooks.example.test/workflow",
            threshold_hours=6, network={},
        )
        self.service = PATMonitorService(self.store)
        self.service.notification_store = TokenNotificationStore(root / "notifications")
        _Notifier.sent = []

    def _status(self, hours: float | None) -> GitHubTokenStatus:
        return GitHubTokenStatus(
            github_host="github.example.com",
            expires_at=NOW + timedelta(hours=hours) if hours is not None else None,
            account="example-user",
        )

    def test_initial_check_is_independent_of_pr_watchers_and_deduplicated(self) -> None:
        client = _Client(self._status(5))
        with patch.object(pat_monitoring, "GitHubClient", return_value=client), patch.object(pat_monitoring, "SlackNotifier", _Notifier):
            first = self.service.check_registration(self.registration_id)
            metadata, _ = self.store.load(self.registration_id)
            metadata["next_check_at"] = (NOW - timedelta(seconds=1)).isoformat()
            self.store._write(self.store._metadata_path(self.registration_id), metadata)
            second = self.service.check_registration(self.registration_id)
        self.assertEqual(first["last_status"], "valid")
        self.assertEqual(second["last_status"], "valid")
        self.assertEqual(_Notifier.sent, ["⏳ GitHub PAT Expiring Soon"])

    def test_terminal_401_notifies_once_and_removes_dedicated_secret(self) -> None:
        status = self._status(None)
        error = GitHubAuthenticationError("invalid", status)
        client = _Client(status)
        client.get_authenticated_account = lambda: (_ for _ in ()).throw(error)
        with patch.object(pat_monitoring, "GitHubClient", return_value=client), patch.object(pat_monitoring, "SlackNotifier", _Notifier):
            result = self.service.check_registration(self.registration_id)
        self.assertEqual(result["last_status"], "invalid")
        self.assertIsNone(self.store.load(self.registration_id)[1])
        self.assertEqual(_Notifier.sent, ["🚨 GitHub PAT Expired or Invalid"])
        self.assertEqual(self.store.enabled(), [])

    def test_transport_failure_is_backed_off_without_invalid_notification(self) -> None:
        client = _Client(self._status(None))
        client.get_authenticated_account = lambda: (_ for _ in ()).throw(requests.ConnectionError("offline"))
        with patch.object(pat_monitoring, "GitHubClient", return_value=client), patch.object(pat_monitoring, "SlackNotifier", _Notifier):
            result = self.service.check_registration(self.registration_id)
        self.assertEqual(result["last_status"], "temporary_failure")
        self.assertEqual(result["failure_count"], 1)
        self.assertEqual(_Notifier.sent, [])

    def test_monitor_restart_loads_saved_registration_without_any_pr_watcher(self) -> None:
        client = _Client(self._status(48))
        metadata, _ = self.store.load(self.registration_id)
        metadata["next_check_at"] = (NOW - timedelta(seconds=1)).isoformat()
        self.store._write(self.store._metadata_path(self.registration_id), metadata)
        restarted_service = PATMonitorService(PATRegistrationStore(self.store.root))
        restarted_service.notification_store = self.service.notification_store
        with patch.object(pat_monitoring, "GitHubClient", return_value=client), patch.object(pat_monitoring, "SlackNotifier", _Notifier):
            restarted_service.check_enabled()
        metadata, _ = self.store.load(self.registration_id)
        self.assertEqual(metadata["last_status"], "valid")
        self.assertIsNotNone(metadata["last_successful_validation_at"])

    def test_service_and_pr_watcher_share_one_warning_attempt(self) -> None:
        client = _Client(self._status(5))
        with patch.object(pat_monitoring, "GitHubClient", return_value=client), patch.object(pat_monitoring, "SlackNotifier", _Notifier):
            self.service.check_registration(self.registration_id)

        class NotificationManager:
            slack_enabled = True
            slack_recipient = "developer@example.com"

            def __init__(self) -> None:
                self.pat_events: list[str] = []

            def notify_slack_pat(self, event: str, *args: object) -> None:
                del args
                self.pat_events.append(event)

            def notify(self, *args: object) -> None:
                del args

        class WatchClient(_Client):
            def build_snapshot(self, owner: str, repo: str, pr_number: int) -> dict[str, object]:
                del owner, repo, pr_number
                return {
                    "pr": {"number": 1, "state": "OPEN", "head": {"sha": "head"}, "base": {"repo": {"full_name": "example-org/example-repo"}}},
                    "merge_gate": {"mergeStateStatus": "BLOCKED", "headRefOid": "head"},
                    "reviews": {"reviews": []}, "check_runs": {"total_count": 0, "check_runs": []},
                    "combined_status": {"state": "success"}, "branch_status": {},
                }

            def update_pull_request_branch(self, *args: object) -> dict[str, object]:
                raise AssertionError("authentication/merge actions must not run in this test")

            def squash_merge_pull_request(self, *args: object) -> dict[str, object]:
                raise AssertionError("authentication/merge actions must not run in this test")

        manager = NotificationManager()
        watcher = Watcher(
            "example-org", "example-repo", 1, "job-dedup", notification_manager=manager,
            github_client=WatchClient(self._status(5)), job_manager=JobManager(self.root / "jobs"),
            token_notification_store=self.service.notification_store, now=lambda: datetime.now(timezone.utc),
        )
        watcher.poll()
        self.assertEqual(_Notifier.sent, ["⏳ GitHub PAT Expiring Soon"])
        self.assertEqual(manager.pat_events, [])
