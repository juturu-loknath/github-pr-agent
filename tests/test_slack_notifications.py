"""Mocked tests for PR Slack lifecycle notifications and payload compatibility."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from job_manager import JobManager
from notification_manager import NotificationManager
from slack_notifier import SlackNotifier
from watcher import Watcher


def snapshot(merge_state: str, *, approvals: int = 0, pr_state: str = "OPEN") -> dict:
    reviews = [
        {"user": {"login": f"reviewer-{index}"}, "state": "APPROVED"}
        for index in range(approvals)
    ]
    return {
        "pr": {
            "number": 17,
            "title": "Example change",
            "state": pr_state,
            "html_url": "https://github.example.test/example/project/pull/17",
            "mergeable": merge_state != "DIRTY",
            "head": {"ref": "feature/example", "sha": "head-sha"},
            "base": {
                "ref": "main",
                "repo": {"full_name": "example/project"},
            },
        },
        "merge_gate": {"mergeStateStatus": merge_state, "headRefOid": "head-sha"},
        "reviews": {"reviews": reviews},
        "check_runs": {"total_count": 0, "check_runs": []},
        "combined_status": {"state": "success"},
        "branch_status": {},
    }


class FakeGitHubClient:
    def __init__(self, snapshots: list[dict], merge_result: dict | None = None) -> None:
        self.snapshots = iter(snapshots)
        self.merge_result = merge_result or {"merged": False}

    def build_snapshot(self, owner: str, repo: str, pr_number: int) -> dict:
        return next(self.snapshots)

    def update_pull_request_branch(self, *args: object) -> dict:
        return {"accepted": True}

    def squash_merge_pull_request(self, *args: object) -> dict:
        return self.merge_result


class RecordingSlackNotifier(SlackNotifier):
    def __init__(self) -> None:
        super().__init__("https://hooks.example.test/workflow", "developer@example.test")
        self.events: list[str] = []

    def send(self, event: str, description: str, snapshot: dict) -> object:
        self.events.append(event)
        return type("Delivery", (), {"reason": "http_200"})()


class SlackLifecycleTests(unittest.TestCase):
    def _watcher(self, snapshots: list[dict], merge_result: dict | None = None) -> tuple[Watcher, RecordingSlackNotifier]:
        temporary_dir = tempfile.TemporaryDirectory()
        self.addCleanup(temporary_dir.cleanup)
        notifier = RecordingSlackNotifier()
        manager = JobManager(Path(temporary_dir.name) / "jobs")
        notification_manager = NotificationManager(
            Path(temporary_dir.name) / "notifications.log", slack_notifier=notifier
        )
        watcher = Watcher(
            "example",
            "project",
            17,
            "job-17",
            notification_manager=notification_manager,
            github_client=FakeGitHubClient(snapshots, merge_result),
            job_manager=manager,
        )
        return watcher, notifier

    def test_started_once_after_first_successful_poll(self) -> None:
        watcher, notifier = self._watcher([snapshot("BLOCKED"), snapshot("BLOCKED")])
        watcher.poll()
        watcher.poll()
        self.assertEqual(notifier.events, ["👀 PR Monitoring Started"])

    def test_failed_poll_does_not_send_monitoring_started(self) -> None:
        watcher, notifier = self._watcher([snapshot("BLOCKED")])
        watcher.github_client.build_snapshot = lambda *args: (_ for _ in ()).throw(RuntimeError("unavailable"))
        with self.assertRaisesRegex(RuntimeError, "unavailable"):
            watcher.poll()
        self.assertEqual(notifier.events, [])

    def test_recovered_job_does_not_resend_monitoring_started(self) -> None:
        watcher, notifier = self._watcher([snapshot("BLOCKED"), snapshot("BLOCKED")])
        watcher.poll()
        recovered = Watcher(
            "example",
            "project",
            17,
            "job-17",
            notification_manager=watcher.notification_manager,
            github_client=FakeGitHubClient([snapshot("BLOCKED")]),
            job_manager=watcher.job_manager,
        )
        recovered.poll()
        self.assertEqual(notifier.events, ["👀 PR Monitoring Started"])

    def test_conflict_is_deduplicated_and_resets_after_resolution(self) -> None:
        watcher, notifier = self._watcher(
            [snapshot("DIRTY"), snapshot("DIRTY"), snapshot("CLEAN"), snapshot("DIRTY")]
        )
        for _ in range(4):
            watcher.poll()
        self.assertEqual(notifier.events.count("⚠️ Merge Conflict Detected"), 2)

    def test_unknown_mergeability_neither_creates_nor_resolves_conflict(self) -> None:
        watcher, notifier = self._watcher([snapshot("DIRTY"), snapshot("UNKNOWN"), snapshot("DIRTY")])
        for _ in range(3):
            watcher.poll()
        self.assertEqual(notifier.events.count("⚠️ Merge Conflict Detected"), 1)

    def test_agent_merge_notifies_once_and_completes_even_after_delivery_failure(self) -> None:
        watcher, notifier = self._watcher([snapshot("BLOCKED"), snapshot("CLEAN", approvals=2)], {"merged": True})
        watcher.poll()
        notifier.send = lambda *args: type("Delivery", (), {"reason": "Timeout"})()  # type: ignore[method-assign]
        watcher.poll()
        job = watcher.job_manager.load_job("job-17")
        self.assertEqual(job.status, "completed")
        self.assertEqual(job.data["completion_reason"], "squash_merged")

    def test_failed_or_manual_merge_does_not_notify_as_agent_merge(self) -> None:
        failed, failed_notifier = self._watcher([snapshot("CLEAN", approvals=2)], {"merged": False})
        failed.poll()
        manual, manual_notifier = self._watcher([snapshot("MERGED", pr_state="MERGED")])
        manual.poll()
        self.assertNotIn("🎉 PR Successfully Merged", failed_notifier.events)
        self.assertNotIn("🎉 PR Successfully Merged", manual_notifier.events)

    def test_branch_and_ci_changes_do_not_create_slack_events(self) -> None:
        watcher, notifier = self._watcher([snapshot("BEHIND", approvals=2)])
        watcher.poll()
        self.assertEqual(notifier.events, ["👀 PR Monitoring Started"])


class SlackNotifierTests(unittest.TestCase):
    def test_pr_payload_has_exactly_thirteen_string_fields(self) -> None:
        notifier = SlackNotifier("https://hooks.example.test/workflow", "developer@example.test")
        sent: dict[str, object] = {}

        class Response:
            ok = True
            status_code = 200

        with patch("slack_notifier.requests.post", side_effect=lambda *args, **kwargs: sent.update(kwargs) or Response()):
            result = notifier.send("event", "description", snapshot("BLOCKED"))
        self.assertTrue(result.accepted)
        self.assertEqual(sent["json"]["recipient"], "developer@example.test")
        self.assertEqual(
            set(sent["json"]),
            {
                "recipient", "event", "repository", "pr_number", "pr_title",
                "source_branch", "target_branch", "description", "pr_url",
                "github_account", "github_host", "expires_at", "time_remaining",
            },
        )
        self.assertTrue(all(isinstance(value, str) for value in sent["json"].values()))
        self.assertEqual(sent["json"]["github_account"], "")
        self.assertEqual(sent["json"]["pr_url"], "https://github.example.test/example/project/pull/17")

    def test_incomplete_or_invalid_configuration_is_disabled(self) -> None:
        self.assertEqual(SlackNotifier(None, None).configuration_status, "disabled")
        self.assertEqual(SlackNotifier(None, "developer@example.test").configuration_status, "disabled_incomplete_configuration")
        self.assertEqual(SlackNotifier("https://hooks.example.test", "not-an-email").configuration_status, "disabled_invalid_recipient_email")
        self.assertEqual(SlackNotifier("http://invalid.example.test", "developer@example.test").configuration_status, "disabled_invalid_webhook_url")


if __name__ == "__main__":
    unittest.main()
