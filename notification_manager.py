"""File-only notification handling for watcher events."""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from config import LOG_DIR, POST_CONFLICT_COMMENTS, SLACK_USER_EMAIL, SLACK_WEBHOOK_URL
from github_client import GitHubClient
from slack_notifier import SlackNotifier


COMMENT_NOTIFICATION_LOG = LOG_DIR / "comment_notifications.log"


class NotificationManager:
    """Record notification events and post only conflict comments when enabled."""

    def __init__(
        self,
        log_path: Path = COMMENT_NOTIFICATION_LOG,
        github_client: GitHubClient | None = None,
        slack_notifier: SlackNotifier | None = None,
    ) -> None:
        self.log_path = log_path
        self.github_client = github_client
        self.slack_notifier = slack_notifier or SlackNotifier(SLACK_WEBHOOK_URL, SLACK_USER_EMAIL)
        self.log_path.parent.mkdir(parents=True, exist_ok=True)

    @property
    def slack_enabled(self) -> bool:
        """Whether optional Slack delivery is safely configured."""
        return self.slack_notifier.configuration_status == "enabled"

    @property
    def slack_recipient(self) -> str | None:
        """Return the recipient only for token-state scoping, never for logging."""
        return self.slack_notifier.recipient

    def notify(self, events: list[dict[str, Any]]) -> None:
        """Generate and log notification entries, posting merge-conflict guidance once."""
        for event in events:
            self._write_entry(event)

    def _write_entry(self, event: dict[str, Any]) -> None:
        repository, pr_number = self._pull_request_identity(event)
        evaluation = str(event.get("evaluation", event.get("type", "unknown")))
        comment = self._generate_comment(repository, pr_number, evaluation, event)
        entry = {
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "repository": repository,
            "pr": pr_number,
            "evaluation": evaluation,
            "generated_comment": comment,
        }
        if evaluation == "merge_conflict" and POST_CONFLICT_COMMENTS and self.github_client:
            owner, repo = self._repository_parts(repository)
            if owner and repo and isinstance(pr_number, int):
                try:
                    marker = self._conflict_marker(event)
                    if self.github_client.has_pull_request_comment_marker(
                        owner, repo, pr_number, marker
                    ):
                        entry["github_comment_posted"] = False
                        entry["github_comment_reason"] = "duplicate_conflict_comment"
                    else:
                        response = self.github_client.post_pull_request_comment(
                            owner, repo, pr_number, f"{comment}\n\n{marker}"
                        )
                        entry["github_comment_posted"] = True
                        entry["github_comment_url"] = response.get("html_url")
                except Exception as error:
                    entry["github_comment_posted"] = False
                    entry["github_comment_error"] = str(error)
        with self.log_path.open("a", encoding="utf-8") as log_file:
            json.dump(entry, log_file, sort_keys=True)
            log_file.write("\n")

    def notify_slack(self, event: str, description: str, snapshot: dict[str, Any]) -> None:
        """Attempt optional Slack delivery without allowing it to affect watching."""
        delivery = self.slack_notifier.send(event, description, snapshot)
        entry = {
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "slack_event": event,
            "slack_delivery": delivery.reason,
        }
        try:
            with self.log_path.open("a", encoding="utf-8") as log_file:
                json.dump(entry, log_file, sort_keys=True)
                log_file.write("\n")
        except OSError:
            pass

    def notify_slack_pat(
        self,
        event: str,
        description: str,
        github_account: str,
        github_host: str,
        expires_at: str,
        time_remaining: str,
    ) -> None:
        """Attempt a PAT notification without writing sensitive context to logs."""
        delivery = self.slack_notifier.send_pat(
            event,
            description,
            github_account,
            github_host,
            expires_at,
            time_remaining,
        )
        entry = {
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "slack_event": event,
            "slack_delivery": delivery.reason,
        }
        try:
            with self.log_path.open("a", encoding="utf-8") as log_file:
                json.dump(entry, log_file, sort_keys=True)
                log_file.write("\n")
        except OSError:
            pass

    @staticmethod
    def _repository_parts(repository: str) -> tuple[str | None, str | None]:
        """Split the repository identity used in the GitHub REST path."""
        owner, separator, repo = repository.partition("/")
        return (owner, repo) if separator and owner and repo else (None, None)

    @staticmethod
    def _conflict_marker(event: dict[str, Any]) -> str:
        """Build an invisible marker that makes conflict comments idempotent."""
        snapshot = event.get("current_snapshot")
        pr = snapshot.get("pr") if isinstance(snapshot, dict) else None
        head = pr.get("head") if isinstance(pr, dict) else None
        head_sha = head.get("sha") if isinstance(head, dict) else "unknown"
        return f"<!-- github-pr-agent:merge-conflict:{head_sha} -->"

    @staticmethod
    def _pull_request_identity(event: dict[str, Any]) -> tuple[str, int | str]:
        snapshot = event.get("current_snapshot", {})
        pr = snapshot.get("pr", {}) if isinstance(snapshot, dict) else {}
        base = pr.get("base", {}) if isinstance(pr, dict) else {}
        repo_data = base.get("repo", {}) if isinstance(base, dict) else {}

        repository = event.get("repository") or repo_data.get("full_name") or "unknown"
        pr_number = event.get("pr") or pr.get("number") or "unknown"
        return str(repository), pr_number

    @staticmethod
    def _generate_comment(
        repository: str,
        pr_number: int | str,
        evaluation: str,
        event: dict[str, Any],
    ) -> str:
        """Build the comment text that would be posted by a future integration."""
        if evaluation in {"merge_blocked", "merge_conflict"}:
            blockers = event.get("merge_blockers", [])
            if isinstance(blockers, list) and blockers:
                guidance = " ".join(str(blocker).capitalize() + "." for blocker in blockers)
                return (
                    f"Pull request {repository}#{pr_number} is not ready to merge. "
                    f"{guidance} Please update the branch or address the listed blockers."
                )
        if evaluation == "ready_to_merge":
            return (
                f"Pull request {repository}#{pr_number} is ready to merge: the branch is up to date, "
                "required approvals are complete, and CI is passing."
            )
        return f"Pull request update for {repository}#{pr_number}: {evaluation}."
