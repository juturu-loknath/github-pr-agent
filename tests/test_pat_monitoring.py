"""Mocked tests for PAT expiration and invalid-token Slack monitoring."""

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
        "pr": {
            "number": 17,
            "title": "Example change",
            "state": "OPEN",
            "html_url": "https://github.example.com/example-org/example-repo/pull/17",
            "head": {"ref": "feature/example", "sha": "head-sha"},
            "base": {"ref": "main", "repo": {"full_name": "example-org/example-repo"}},
        },
        "merge_gate": {"mergeStateStatus": "BLOCKED", "headRefOid": "head-sha"},
        "reviews": {"reviews": []},
        "check_runs": {"total_count": 0, "check_runs": []},
        "combined_status": {"state": "success"},
        "branch_status": {},
    }


class RecordingSlackNotifier(SlackNotifier):
    def __init__(self, recipient: str = "developer@example.com") -> None:
        super().__init__("https://hooks.example.test/workflow", recipient)
        self.pr_events: list[str] = []
        self.pat_events: list[dict[str, str]] = []

    def send(self, event: str, description: str, payload: dict) -> object:
        self.pr_events.append(event)
        return type("Delivery", (), {"reason": "http_200"})()

    def send_pat(
        self,
        event: str,
        description: str,
        github_account: str,
        github_host: str,
        expires_at: str,
        time_remaining: str,
    ) -> object:
        self.pat_events.append(
            {
                "event": event,
                "description": description,
                "github_account": github_account,
                "github_host": github_host,
                "expires_at": expires_at,
                "time_remaining": time_remaining,
            }
        )
        return type("Delivery", (), {"reason": "http_200"})()


class FakeTokenClient:
    def __init__(
        self,
        statuses: list[GitHubTokenStatus],
        *,
        token: str = "test-token",
        account: str = "example-user",
        failures: list[Exception] | None = None,
    ) -> None:
        self._statuses = iter(statuses)
        self._status = statuses[0]
        self.token = token
        self.account = account
        self.failures = iter(failures or [])

    @property
    def token_status(self) -> GitHubTokenStatus:
        return self._status

    def build_snapshot(self, owner: str, repo: str, pr_number: int) -> dict:
        failure = next(self.failures, None)
        if failure is not None:
            raise failure
        self._status = next(self._statuses, self._status)
        return snapshot()

    def get_authenticated_account(self) -> str:
        return self.account

    def update_pull_request_branch(self, *args: object) -> dict:
        return {"accepted": True}

    def squash_merge_pull_request(self, *args: object) -> dict:
        return {"merged": False}


class PATExpirationParsingTests(unittest.TestCase):
    def test_parses_case_insensitive_utc_header(self) -> None:
        parsed = GitHubClient.parse_token_expiration(
            {"gItHuB-aUtHeNtIcAtIoN-tOkEn-ExPiRaTiOn": "2026-01-03 11:59:00 UTC"}
        )
        self.assertEqual(parsed, datetime(2026, 1, 3, 11, 59, tzinfo=timezone.utc))

    def test_missing_and_malformed_headers_are_ignored(self) -> None:
        self.assertIsNone(GitHubClient.parse_token_expiration({}))
        self.assertIsNone(
            GitHubClient.parse_token_expiration(
                {"GitHub-Authentication-Token-Expiration": "not-a-date"}
            )
        )

    def test_http_401_is_authentication_error_but_403_is_not(self) -> None:
        client = GitHubClient()
        response = requests.Response()
        response.status_code = 401
        response.headers["GitHub-Authentication-Token-Expiration"] = "2026-01-01 12:00:00 UTC"
        with self.assertRaises(GitHubAuthenticationError):
            client._raise_for_status(response)
        response.status_code = 403
        with self.assertRaises(requests.HTTPError):
            client._raise_for_status(response)

    def test_successful_response_records_expiration_metadata(self) -> None:
        client = GitHubClient()
        response = requests.Response()
        response.status_code = 200
        response.headers["GitHub-Authentication-Token-Expiration"] = "2026-01-03 12:00:00 UTC"
        client._raise_for_status(response)
        self.assertEqual(client.token_status.expires_at, datetime(2026, 1, 3, 12, tzinfo=timezone.utc))

    def test_token_host_supports_configurable_api_endpoint(self) -> None:
        with patch.object(github_client, "GITHUB_API_BASE", "https://github.example.com/api/v3"):
            client = GitHubClient()
        self.assertEqual(client.token_status.github_host, "github.example.com")


class TokenStoreTests(unittest.TestCase):
    def test_fingerprint_scopes_token_host_and_recipient(self) -> None:
        token = "mock-token"
        self.assertNotEqual(
            TokenNotificationStore.fingerprint(token, "github.example.com", "one@example.com"),
            TokenNotificationStore.fingerprint(token, "github.example.com", "two@example.com"),
        )
        self.assertNotEqual(
            TokenNotificationStore.fingerprint(token, "github.example.com", "one@example.com"),
            TokenNotificationStore.fingerprint("rotated-token", "github.example.com", "one@example.com"),
        )
        self.assertNotEqual(
            TokenNotificationStore.fingerprint(token, "github.example.com", "one@example.com"),
            TokenNotificationStore.fingerprint(token, "other.example.com", "one@example.com"),
        )

    def test_claim_is_persistent_and_concurrency_safe(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            store = TokenNotificationStore(Path(temporary) / "token-state")
            fingerprint = store.fingerprint("mock-token", "github.example.com", "developer@example.com")
            barrier = threading.Barrier(6)

            def claim() -> bool:
                barrier.wait()
                return store.claim_notification(fingerprint, "pat_expiring_soon", "github.example.com")[0]

            with ThreadPoolExecutor(max_workers=6) as executor:
                results = list(executor.map(lambda _: claim(), range(6)))
            self.assertEqual(results.count(True), 1)
            state_files = list((Path(temporary) / "token-state").glob("*.json"))
            self.assertEqual(len(state_files), 1)
            self.assertEqual(os.stat(state_files[0]).st_mode & 0o777, 0o600)
            self.assertNotIn("mock-token", state_files[0].read_text(encoding="utf-8"))


class PATWatcherTests(unittest.TestCase):
    def _watcher(
        self,
        statuses: list[GitHubTokenStatus],
        *,
        token: str = "mock-token",
        recipient: str = "developer@example.com",
        failures: list[Exception] | None = None,
        state_dir: Path | None = None,
    ) -> tuple[Watcher, RecordingSlackNotifier]:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        notifier = RecordingSlackNotifier(recipient)
        manager = NotificationManager(root / "notifications.log", slack_notifier=notifier)
        client = FakeTokenClient(statuses, token=token, failures=failures)
        watcher = Watcher(
            "example-org",
            "example-repo",
            17,
            f"job-{token}-{recipient}".replace("@", "-"),
            notification_manager=manager,
            github_client=client,
            job_manager=JobManager(root / "jobs"),
            token_notification_store=TokenNotificationStore(state_dir or root / "token-state"),
            now=lambda: NOW,
        )
        return watcher, notifier

    @staticmethod
    def _status(hours: float | None, account: str | None = None) -> GitHubTokenStatus:
        expires_at = NOW + timedelta(hours=hours) if hours is not None else None
        return GitHubTokenStatus("github.example.com", expires_at, account)

    def test_expiration_warning_boundaries_and_readable_remaining_time(self) -> None:
        watcher, notifier = self._watcher([self._status(24), self._status(23.75)])
        watcher.poll()
        watcher.poll()
        warnings = [event for event in notifier.pat_events if event["event"] == "⏳ GitHub PAT Expiring Soon"]
        self.assertEqual(len(warnings), 1)
        self.assertEqual(warnings[0]["time_remaining"], "24h 0m")
        self.assertEqual(warnings[0]["github_account"], "example-user")
        self.assertEqual(warnings[0]["github_host"], "github.example.com")
        self.assertNotIn("github.example.com", warnings[0]["description"])
        self.assertEqual(Watcher._remaining_text(timedelta(hours=23, minutes=45)), "23h 45m")

    def test_more_than_24_hours_missing_and_expired_header_behavior(self) -> None:
        far, far_notifier = self._watcher([self._status(25)])
        far.poll()
        self.assertEqual(far_notifier.pat_events, [])
        missing, missing_notifier = self._watcher([self._status(None)])
        missing.poll()
        self.assertEqual(missing_notifier.pat_events, [])
        expired, expired_notifier = self._watcher([self._status(-1)])
        expired.poll()
        self.assertEqual(expired_notifier.pat_events[0]["event"], "🚨 GitHub PAT Expired or Invalid")
        self.assertEqual(expired_notifier.pat_events[0]["time_remaining"], "Expired")

    def test_same_token_across_multiple_watchers_warns_once_and_restart_persists(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            state = Path(temporary) / "shared-state"
            first, first_notifier = self._watcher([self._status(1)], state_dir=state)
            second, second_notifier = self._watcher([self._status(1)], state_dir=state)
            first.poll()
            second.poll()
            restarted, restarted_notifier = self._watcher([self._status(1)], state_dir=state)
            restarted.poll()
        self.assertEqual(len(first_notifier.pat_events), 1)
        self.assertEqual(second_notifier.pat_events, [])
        self.assertEqual(restarted_notifier.pat_events, [])

    def test_different_recipient_host_and_rotated_token_each_have_lifecycle(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            state = Path(temporary) / "shared-state"
            first, first_notifier = self._watcher([self._status(1)], state_dir=state)
            recipient, recipient_notifier = self._watcher(
                [self._status(1)], recipient="other@example.com", state_dir=state
            )
            rotated, rotated_notifier = self._watcher(
                [self._status(1)], token="rotated-token", state_dir=state
            )
            first.poll()
            recipient.poll()
            rotated.poll()
        self.assertEqual(len(first_notifier.pat_events), 1)
        self.assertEqual(len(recipient_notifier.pat_events), 1)
        self.assertEqual(len(rotated_notifier.pat_events), 1)

    def test_authentication_failure_is_notified_once_after_warning(self) -> None:
        status = self._status(1, "example-user")
        response = requests.Response()
        response.status_code = 401
        error = GitHubAuthenticationError(
            response, GitHubTokenStatus("github.example.com", None, None)
        )
        watcher, notifier = self._watcher([status, status], failures=[None, error])
        watcher.poll()
        with self.assertRaises(GitHubAuthenticationError):
            watcher.poll()
        self.assertEqual(
            [event["event"] for event in notifier.pat_events],
            ["⏳ GitHub PAT Expiring Soon", "🚨 GitHub PAT Expired or Invalid"],
        )
        self.assertEqual(notifier.pat_events[-1]["time_remaining"], "Unknown")
        self.assertEqual(notifier.pat_events[-1]["github_account"], "example-user")

    def test_transient_failures_do_not_notify_as_invalid(self) -> None:
        for failure in (
            requests.HTTPError("HTTP 403"),
            requests.HTTPError("HTTP 404"),
            requests.HTTPError("HTTP 429"),
            requests.HTTPError("HTTP 500"),
            requests.ConnectionError("network"),
            requests.exceptions.ProxyError("proxy"),
            requests.exceptions.SSLError("tls"),
        ):
            watcher, notifier = self._watcher([self._status(None)], failures=[failure])
            with self.assertRaises(requests.RequestException):
                watcher.poll()
            self.assertFalse(notifier.pat_events)

    def test_slack_disabled_skips_pat_state_and_401_prevents_actions(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            status = self._status(1)
            response = requests.Response()
            response.status_code = 401
            client = FakeTokenClient(
                [status], failures=[GitHubAuthenticationError(response, status)]
            )
            watcher = Watcher(
                "example-org",
                "example-repo",
                17,
                "job-disabled",
                github_client=client,
                job_manager=JobManager(root / "jobs"),
                token_notification_store=TokenNotificationStore(root / "token-state"),
                now=lambda: NOW,
            )
            with self.assertRaises(GitHubAuthenticationError):
                watcher.poll()
            self.assertFalse((root / "token-state").exists())

    def test_persisted_opt_out_suppresses_alerts_but_not_401_safety(self) -> None:
        class StoppedRegistrationStore:
            def load(self, registration_id: str) -> tuple[dict[str, bool], None]:
                del registration_id
                return {"enabled": False}, None

        watcher, notifier = self._watcher([self._status(1)])
        with patch("watcher.PATRegistrationStore", return_value=StoppedRegistrationStore()):
            watcher.poll()
        self.assertEqual(notifier.pat_events, [])

        status = self._status(1)
        response = requests.Response()
        response.status_code = 401
        watcher, notifier = self._watcher(
            [status], failures=[GitHubAuthenticationError(response, status)]
        )
        with patch("watcher.PATRegistrationStore", return_value=StoppedRegistrationStore()):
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
            result = notifier.send_pat(
                "⏳ GitHub PAT Expiring Soon",
                "Please rotate your token.",
                "example-user",
                "github.example.com",
                "2026-01-03 12:00 UTC",
                "24h 0m",
            )
        self.assertTrue(result.accepted)
        payload = sent["json"]
        self.assertEqual(len(payload), 13)
        self.assertTrue(all(isinstance(value, str) for value in payload.values()))
        self.assertEqual(payload["pr_url"], "")
        self.assertEqual(payload["github_account"], "example-user")
        self.assertNotIn("github.example.com", payload["description"])


if __name__ == "__main__":
    unittest.main()
