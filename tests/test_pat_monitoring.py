"""Tests for PAT monitoring independent from PR watcher processes."""

from __future__ import annotations

import os
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

import requests

import github_client
from github_client import GitHubAuthenticationError, GitHubClient, GitHubTokenStatus
from job_manager import JobManager
from notification_manager import NotificationManager
from slack_notifier import SlackNotifier
from token_notification_store import TokenNotificationStore
from watcher import Watcher


NOW = datetime(2026, 1, 2, 12, 0, tzinfo=timezone.utc)


def snapshot() -> dict:
    return {
        "pr": {"number": 17, "title": "Example", "state": "OPEN", "html_url": "https://github.example.com/example-org/example-repo/pull/17", "head": {"ref": "feature", "sha": "head-sha"}, "base": {"ref": "main", "repo": {"full_name": "example-org/example-repo"}}},
        "merge_gate": {"mergeStateStatus": "BLOCKED", "headRefOid": "head-sha"},
        "reviews": {"reviews": []}, "check_runs": {"total_count": 0, "check_runs": []},
        "combined_status": {"state": "success"}, "branch_status": {},
    }


class RecordingSlackNotifier(SlackNotifier):
    def __init__(self) -> None:
        super().__init__("https://hooks.example.test/workflow", "developer@example.com")
        self.pat_events: list[str] = []

    def send(self, event: str, description: str, payload: dict) -> object:
        del event, description, payload
        return object()

    def send_pat(self, event: str, *args: object) -> object:
        del args
        self.pat_events.append(event)
        return object()


class FakePRClient:
    def __init__(self, failure: Exception | None = None) -> None:
        self.failure = failure
        self.token = "test-token"
        self.token_status = GitHubTokenStatus("github.example.com", NOW + timedelta(hours=1), "example-user")

    def build_snapshot(self, owner: str, repo: str, pr_number: int) -> dict:
        del owner, repo, pr_number
        if self.failure:
            raise self.failure
        return snapshot()

    def update_pull_request_branch(self, *args: object) -> dict:
        raise AssertionError("PR action must not occur after authentication failure")

    def squash_merge_pull_request(self, *args: object) -> dict:
        raise AssertionError("PR action must not occur after authentication failure")


class PATExpirationParsingTests(unittest.TestCase):
    def test_parses_case_insensitive_utc_header(self) -> None:
        parsed = GitHubClient.parse_token_expiration({"gItHuB-aUtHeNtIcAtIoN-tOkEn-ExPiRaTiOn": "2026-01-03 11:59:00 UTC"})
        self.assertEqual(parsed, datetime(2026, 1, 3, 11, 59, tzinfo=timezone.utc))

    def test_missing_and_malformed_headers_are_ignored(self) -> None:
        self.assertIsNone(GitHubClient.parse_token_expiration({}))
        self.assertIsNone(GitHubClient.parse_token_expiration({"GitHub-Authentication-Token-Expiration": "not-a-date"}))

    def test_http_401_is_authentication_error_but_403_is_not(self) -> None:
        client = GitHubClient()
        response = requests.Response()
        response.status_code = 401
        with self.assertRaises(GitHubAuthenticationError):
            client._raise_for_status(response)
        response.status_code = 403
        with self.assertRaises(requests.HTTPError):
            client._raise_for_status(response)

    def test_token_host_supports_configurable_api_endpoint(self) -> None:
        with patch.object(github_client, "GITHUB_API_BASE", "https://github.example.com/api/v3"):
            client = GitHubClient()
        self.assertEqual(client.token_status.github_host, "github.example.com")


class TokenStoreTests(unittest.TestCase):
    def test_fingerprint_scopes_token_host_and_recipient(self) -> None:
        self.assertNotEqual(TokenNotificationStore.fingerprint("token", "github.example.com", "one@example.com"), TokenNotificationStore.fingerprint("token", "github.example.com", "two@example.com"))

    def test_claim_is_persistent_and_concurrency_safe(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            store = TokenNotificationStore(Path(temporary) / "state")
            fingerprint = store.fingerprint("token", "github.example.com", "developer@example.com")
            barrier = threading.Barrier(6)
            def claim() -> bool:
                barrier.wait()
                return store.claim_notification(fingerprint, "pat_expiring_soon", "github.example.com")[0]
            with ThreadPoolExecutor(max_workers=6) as executor:
                results = list(executor.map(lambda _: claim(), range(6)))
            self.assertEqual(results.count(True), 1)
            state_file = next((Path(temporary) / "state").glob("*.json"))
            self.assertEqual(os.stat(state_file).st_mode & 0o777, 0o600)
            self.assertNotIn("token", state_file.read_text(encoding="utf-8"))


class PRWatcherSeparationTests(unittest.TestCase):
    def _watcher(self, client: FakePRClient) -> tuple[Watcher, RecordingSlackNotifier]:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        notifier = RecordingSlackNotifier()
        manager = NotificationManager(root / "notifications.log", slack_notifier=notifier)
        return Watcher("example-org", "example-repo", 17, "job-pr-only", notification_manager=manager, github_client=client, job_manager=JobManager(root / "jobs")), notifier

    def test_expiring_pat_does_not_produce_a_pat_alert_from_pr_watcher(self) -> None:
        watcher, notifier = self._watcher(FakePRClient())
        watcher.poll()
        self.assertEqual(notifier.pat_events, [])

    def test_http_401_still_stops_pr_automation_without_pat_slack_alert(self) -> None:
        response = requests.Response()
        response.status_code = 401
        client = FakePRClient(GitHubAuthenticationError(response, GitHubTokenStatus("github.example.com", None, None)))
        watcher, notifier = self._watcher(client)
        with self.assertRaises(GitHubAuthenticationError):
            watcher.poll()
        self.assertEqual(notifier.pat_events, [])


class PATPayloadTests(unittest.TestCase):
    def test_pat_payload_has_thirteen_string_fields_and_no_pr_context(self) -> None:
        notifier = SlackNotifier("https://hooks.example.test/workflow", "developer@example.com")
        sent: dict[str, object] = {}
        class Response:
            ok = True
            status_code = 200
        with patch("slack_notifier.requests.post", side_effect=lambda *args, **kwargs: sent.update(kwargs) or Response()):
            result = notifier.send_pat("⏳ GitHub PAT Expiring Soon", "Please rotate your token.", "example-user", "github.example.com", "2026-01-03 12:00 UTC", "24h 0m")
        self.assertTrue(result.accepted)
        payload = sent["json"]
        self.assertEqual(len(payload), 13)
        self.assertTrue(all(isinstance(value, str) for value in payload.values()))
        self.assertEqual(payload["pr_url"], "")
