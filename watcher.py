"""Polling loop that turns pull-request snapshots into notification events."""

from __future__ import annotations

import json
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Protocol

from config import (
    ACTION_MODE,
    AUTO_MERGE,
    AUTO_UPDATE_BRANCH,
    MAX_RETRY_INTERVAL,
    MONITOR_MODE,
    POLL_INTERVAL,
    REQUIRED_APPROVALS,
)
from github_client import GitHubAuthenticationError, GitHubClient, GitHubTokenStatus
from job_manager import JobManager
from pat_monitoring import PATRegistrationStore
from token_notification_store import TokenNotificationStore


MERGE_READY_STATES = frozenset({"CLEAN", "HAS_HOOKS"})


class NotificationManager(Protocol):
    """Minimal notification interface used by the watcher."""

    def notify(self, events: list[dict[str, Any]]) -> None:
        """Deliver a batch of watcher events."""

    @property
    def slack_enabled(self) -> bool:
        """Whether optional Slack delivery is configured."""

    def notify_slack(self, event: str, description: str, snapshot: dict[str, Any]) -> None:
        """Attempt a failure-isolated Slack notification."""

    @property
    def slack_recipient(self) -> str | None:
        """Return the recipient only for in-process token state scoping."""

    def notify_slack_pat(
        self,
        event: str,
        description: str,
        github_account: str,
        github_host: str,
        expires_at: str,
        time_remaining: str,
    ) -> None:
        """Attempt a failure-isolated PAT notification."""


class Watcher:
    """Poll one pull request and persist its most recent raw snapshot."""

    def __init__(
        self,
        owner: str,
        repo: str,
        pr_number: int,
        job_id: str,
        notification_manager: NotificationManager | None = None,
        github_client: GitHubClient | None = None,
        job_manager: JobManager | None = None,
        token_notification_store: TokenNotificationStore | None = None,
        sleep: Callable[[float], None] = time.sleep,
        now: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
        poll_log_path: Path | None = None,
    ) -> None:
        self.owner = owner
        self.repo = repo
        self.pr_number = pr_number
        self.job_id = job_id
        self.notification_manager = notification_manager
        self.github_client = github_client or GitHubClient()
        self.job_manager = job_manager or JobManager()
        self.token_notification_store = token_notification_store or TokenNotificationStore()
        self.sleep = sleep
        self.now = now
        self.poll_log_path = poll_log_path or (
            self.job_manager.job_dir.parent / "logs" / f"{self.job_id}.poll.log"
        )
        self.last_error: Exception | None = None
        self.consecutive_failures = 0
        self.should_stop = False
        self.previous_snapshot = self._load_previous_snapshot()
        self.job_manager.mark_started(self.job_id)

    def _load_previous_snapshot(self) -> dict[str, Any] | None:
        try:
            job = self.job_manager.load_job(self.job_id)
        except FileNotFoundError:
            self.job_manager.create_job(
                self.job_id,
                {"owner": self.owner, "repo": self.repo, "pr_number": self.pr_number},
            )
            return None
        return job.last_state

    def generate_events(
        self,
        previous_snapshot: dict[str, Any] | None,
        current_snapshot: dict[str, Any],
    ) -> list[dict[str, Any]]:
        """Create one actionable notification event when merge readiness changes."""
        current_status = self._status_summary(current_snapshot)
        current_blockers = self._notification_blockers(current_status)
        previous_status: dict[str, Any] | None = None
        previous_blockers: list[str] = []
        if previous_snapshot is not None:
            previous_status = self._status_summary(previous_snapshot)
            previous_blockers = self._notification_blockers(previous_status)
        current_merge_state = current_status.get("github_merge_state")
        previous_merge_state = previous_status.get("github_merge_state") if previous_status else None
        if current_merge_state == "DIRTY" and previous_merge_state != "DIRTY":
            return [
                {
                    "type": "merge_conflict",
                    "job_id": self.job_id,
                    "current_snapshot": current_snapshot,
                    "status": current_status,
                    "merge_blockers": ["merge conflict must be resolved"],
                }
            ]
        if current_blockers and current_blockers != previous_blockers:
            return [
                {
                    "type": "merge_blocked",
                    "job_id": self.job_id,
                    "current_snapshot": current_snapshot,
                    "status": current_status,
                    "merge_blockers": current_blockers,
                }
            ]

        was_ready = previous_status is not None and previous_status["merge_readiness"] == "ready"
        if current_status["merge_readiness"] == "ready" and not was_ready:
            return [
                {
                    "type": "ready_to_merge",
                    "job_id": self.job_id,
                    "current_snapshot": current_snapshot,
                    "status": current_status,
                }
            ]
        return []

    @staticmethod
    def _notification_blockers(status: dict[str, Any]) -> list[str]:
        """Return human-actionable blockers, excluding CI's own status updates."""
        blockers: list[str] = []
        if status.get("github_merge_state") == "BEHIND":
            blockers.append(f"branch is behind {status.get('base_branch', 'the base branch')}")
        elif status.get("github_merge_state") == "DIRTY":
            blockers.append("merge conflict must be resolved")
        elif status.get("github_merge_state") == "DRAFT":
            blockers.append("pull request is still a draft")

        approvals = status.get("approvals")
        required_approvals = status.get("required_approvals")
        if (
            isinstance(approvals, int)
            and isinstance(required_approvals, int)
            and approvals < required_approvals
        ):
            blockers.append(f"{required_approvals - approvals} additional approval(s) required")
        return blockers

    def poll(self) -> list[dict[str, Any]]:
        """Fetch one snapshot, notify about changes, and save it as last state."""
        previous_job = self.job_manager.load_job(self.job_id)
        first_successful_poll = previous_job.last_checked_at is None
        try:
            snapshot = self.github_client.build_snapshot(self.owner, self.repo, self.pr_number)
            self._notify_pat_expiration()
        except GitHubAuthenticationError as error:
            self._notify_pat_invalid(error.token_status)
            raise
        action = self._take_automatic_action(snapshot)
        events = (
            []
            if action and action.get("type") == "squash_merged"
            else self.generate_events(self.previous_snapshot, snapshot)
        )
        notifications = [] if ACTION_MODE == "dry_run" else events if MONITOR_MODE else [
            event for event in events if event.get("type") == "merge_conflict"
        ]
        if notifications and self.notification_manager is not None:
            self.notification_manager.notify(notifications)
        self.job_manager.update_last_state(self.job_id, snapshot)
        if action is not None:
            self.job_manager.record_action(self.job_id, action)
        self.previous_snapshot = snapshot
        completion_reason = self._completion_reason(snapshot, action)
        if completion_reason is not None:
            self.should_stop = True
            self.job_manager.mark_completed(self.job_id, completion_reason)
            self._write_poll_log(
                {
                    "event": "watcher_completed",
                    "reason": completion_reason,
                    "action": action,
                }
            )
        self._notify_slack_lifecycle_events(snapshot, action, first_successful_poll)
        if MONITOR_MODE or action is not None:
            entry: dict[str, Any] = {"event": "poll_succeeded", "action": action}
            if MONITOR_MODE:
                entry.update(
                    {"events_detected": len(events), "status": self._status_summary(snapshot)}
                )
            self._write_poll_log(entry)
        return events

    def _notify_slack_lifecycle_events(
        self, snapshot: dict[str, Any], action: dict[str, Any] | None, first_successful_poll: bool
    ) -> None:
        """Emit only approved, deduplicated lifecycle notifications."""
        if self.notification_manager is None or not self.notification_manager.slack_enabled:
            return

        if first_successful_poll and self.job_manager.record_notification_attempt(
            self.job_id, "monitoring_started"
        ):
            self._deliver_slack(
                "👀 PR Monitoring Started",
                "Your PR is now being monitored. The agent will automatically update the "
                "branch and merge when all required conditions are satisfied.",
                snapshot,
            )

        merge_gate = snapshot.get("merge_gate")
        merge_gate = merge_gate if isinstance(merge_gate, dict) else {}
        merge_state = merge_gate.get("mergeStateStatus")
        conflict_active = bool(self.job_manager.get_notification_state(
            self.job_id, "merge_conflict_active", False
        ))
        if merge_state == "DIRTY" and not conflict_active:
            self.job_manager.set_notification_state(self.job_id, "merge_conflict_active", True)
            if self.job_manager.record_notification_attempt(
                self.job_id, f"merge_conflict:{self._conflict_episode()}"
            ):
                self._deliver_slack(
                    "⚠️ Merge Conflict Detected",
                    "A merge conflict requires your manual intervention. Please resolve the "
                    "conflict. The agent will continue monitoring and resume automation once "
                    "the conflict is resolved.",
                    snapshot,
                )
        elif conflict_active and isinstance(merge_state, str) and merge_state not in {"DIRTY", "UNKNOWN"}:
            self.job_manager.set_notification_state(self.job_id, "merge_conflict_active", False)

        if action and action.get("type") == "squash_merged":
            head_sha = str(action.get("head_sha") or "unknown")
            if self.job_manager.record_notification_attempt(self.job_id, f"agent_merged:{head_sha}"):
                self._deliver_slack(
                    "🎉 PR Successfully Merged",
                    "Your PR has been successfully squash-merged by the agent. Monitoring has "
                    "automatically stopped.",
                    snapshot,
                )

    def _pat_state_scope(self, status: GitHubTokenStatus) -> tuple[str, str, int] | None:
        """Return a secret-free fingerprint scope only when Slack is configured."""
        if self.notification_manager is None or not self.notification_manager.slack_enabled:
            return None
        token = getattr(self.github_client, "token", "")
        recipient = self.notification_manager.slack_recipient
        if not isinstance(token, str) or not token or not recipient:
            return None
        registration_id = PATRegistrationStore.registration_id(status.github_host, recipient)
        registration, _ = PATRegistrationStore().load(registration_id)
        if registration is not None and registration.get("enabled") is False:
            return None
        threshold = 24
        if registration is not None:
            try:
                configured_threshold = int(registration.get("threshold_hours", threshold))
                if 1 <= configured_threshold <= 720:
                    threshold = configured_threshold
            except (TypeError, ValueError):
                pass
        return (
            self.token_notification_store.fingerprint(token, status.github_host, recipient),
            status.github_host,
            threshold,
        )

    @staticmethod
    def _expires_at_text(expires_at: datetime | None) -> str:
        if expires_at is None:
            return "Unknown"
        return expires_at.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")

    @staticmethod
    def _remaining_text(remaining: timedelta) -> str:
        seconds = max(0, int(remaining.total_seconds()))
        hours, remainder = divmod(seconds, 3600)
        minutes = remainder // 60
        return f"{hours}h {minutes}m"

    def _notify_pat_expiration(self) -> None:
        """Warn once when an observed token expiration is within 24 hours."""
        status = getattr(self.github_client, "token_status", None)
        if not isinstance(status, GitHubTokenStatus) or status.expires_at is None:
            return
        scope = self._pat_state_scope(status)
        if scope is None:
            return
        fingerprint, github_host, threshold = scope
        now = self.now().astimezone(timezone.utc)
        remaining = status.expires_at - now
        expires_at = self._expires_at_text(status.expires_at)
        if remaining.total_seconds() <= 0:
            self._notify_pat_invalid(status, confirmed_expired=True)
            return
        if remaining > timedelta(hours=threshold):
            try:
                self.token_notification_store.update_context(fingerprint, github_host, expires_at=expires_at)
            except OSError:
                pass
            return
        account = status.account
        if not account:
            try:
                account = self.github_client.get_authenticated_account()
            except GitHubAuthenticationError:
                raise
            except Exception:
                account = None
        try:
            claimed, context = self.token_notification_store.claim_notification(
                fingerprint,
                "pat_expiring_soon",
                github_host,
                github_account=account,
                expires_at=expires_at,
            )
        except OSError:
            return
        if claimed:
            self._deliver_pat_slack(
                "⏳ GitHub PAT Expiring Soon",
                f"Your personal access token will expire within {threshold} hours. Please generate a new "
                "PAT and update your MCP configuration. Restart any affected PR watchers to use "
                "the new token.",
                context.github_account,
                context.github_host,
                context.expires_at,
                self._remaining_text(remaining),
            )

    def _notify_pat_invalid(
        self, status: GitHubTokenStatus, confirmed_expired: bool = False
    ) -> None:
        """Notify once for an expired header or a confirmed HTTP 401 failure."""
        scope = self._pat_state_scope(status)
        if scope is None:
            return
        fingerprint, github_host, _ = scope
        expires_at = self._expires_at_text(status.expires_at)
        is_expired = confirmed_expired or (
            status.expires_at is not None
            and status.expires_at <= self.now().astimezone(timezone.utc)
        )
        try:
            claimed, context = self.token_notification_store.claim_notification(
                fingerprint,
                "pat_expired_or_invalid",
                github_host,
                github_account=status.account,
                expires_at=expires_at,
            )
        except OSError:
            return
        if claimed:
            description = (
                "Your configured personal access token has expired. Please generate a new PAT, "
                "update your MCP configuration and restart affected PR watchers."
                if is_expired
                else "Your configured personal access token is no longer valid. Please generate a "
                "new PAT, update your MCP configuration and restart affected PR watchers."
            )
            self._deliver_pat_slack(
                "🚨 GitHub PAT Expired or Invalid",
                description,
                context.github_account,
                context.github_host,
                context.expires_at,
                "Expired" if is_expired else "Unknown",
            )

    def _deliver_pat_slack(
        self,
        event: str,
        description: str,
        github_account: str,
        github_host: str,
        expires_at: str,
        time_remaining: str,
    ) -> None:
        """Keep PAT Slack failures outside both polling and authentication handling."""
        if self.notification_manager is None:
            return
        try:
            self.notification_manager.notify_slack_pat(
                event,
                description,
                github_account,
                github_host,
                expires_at,
                time_remaining,
            )
        except Exception:
            pass

    def _conflict_episode(self) -> int:
        """Return the current persisted conflict episode number."""
        episode = self.job_manager.get_notification_state(self.job_id, "merge_conflict_episode", 0)
        episode = episode if isinstance(episode, int) else 0
        episode += 1
        self.job_manager.set_notification_state(self.job_id, "merge_conflict_episode", episode)
        return episode

    def _deliver_slack(self, event: str, description: str, snapshot: dict[str, Any]) -> None:
        """Keep optional notification failures outside the GitHub automation path."""
        if self.notification_manager is None:
            return
        try:
            self.notification_manager.notify_slack(event, description, snapshot)
        except Exception:
            # The attempt is already persisted for conservative deduplication.
            pass

    @staticmethod
    def _completion_reason(
        snapshot: dict[str, Any], action: dict[str, Any] | None
    ) -> str | None:
        """Return a terminal reason when no further polling can help."""
        if action and action.get("type") == "squash_merged":
            return "squash_merged"
        pr = snapshot.get("pr")
        pr = pr if isinstance(pr, dict) else {}
        state = str(pr.get("state", "")).upper()
        if state == "MERGED" or pr.get("merged_at"):
            return "pull_request_merged"
        if state == "CLOSED":
            return "pull_request_closed"
        merge_gate = snapshot.get("merge_gate")
        merge_gate = merge_gate if isinstance(merge_gate, dict) else {}
        if merge_gate.get("state") == "MERGED":
            return "pull_request_merged"
        return None

    def _take_automatic_action(self, snapshot: dict[str, Any]) -> dict[str, Any] | None:
        """Update or merge only after the configured approval gate is satisfied."""
        merge_gate = snapshot.get("merge_gate")
        merge_gate = merge_gate if isinstance(merge_gate, dict) else {}
        merge_state = merge_gate.get("mergeStateStatus")
        head_sha = merge_gate.get("headRefOid")
        if not isinstance(merge_state, str) or not isinstance(head_sha, str):
            return None
        if merge_state in {"BEHIND", *MERGE_READY_STATES} and not self._has_required_approvals(snapshot):
            return None

        try:
            if merge_state == "BEHIND" and AUTO_UPDATE_BRANCH:
                if self._branch_update_already_requested(head_sha):
                    return None
                if ACTION_MODE == "dry_run":
                    return {"type": "would_update_branch", "head_sha": head_sha}
                result = self.github_client.update_pull_request_branch(
                    self.owner, self.repo, self.pr_number, head_sha
                )
                return {"type": "branch_updated", "head_sha": head_sha, "result": result}
            if merge_state in MERGE_READY_STATES and AUTO_MERGE:
                if ACTION_MODE == "dry_run":
                    if self._dry_run_merge_already_recorded(head_sha):
                        return None
                    return {"type": "would_squash_merge", "head_sha": head_sha}
                if ACTION_MODE == "update_only":
                    return None
                result = self.github_client.squash_merge_pull_request(
                    self.owner, self.repo, self.pr_number, head_sha
                )
                return {
                    "type": "squash_merged" if result.get("merged") else "merge_not_completed",
                    "head_sha": head_sha,
                    "result": result,
                }
        except Exception as error:
            return {"type": "action_failed", "merge_state": merge_state, "error": str(error)}
        return None

    @staticmethod
    def _has_required_approvals(snapshot: dict[str, Any]) -> bool:
        """Return whether current reviews satisfy the configured action policy."""
        reviews = snapshot.get("reviews")
        review_items = reviews.get("reviews", []) if isinstance(reviews, dict) else []
        return Watcher._current_approvals(review_items) >= REQUIRED_APPROVALS

    def _branch_update_already_requested(self, head_sha: str) -> bool:
        """Avoid repeatedly triggering CI for the same behind branch commit."""
        try:
            action = self.job_manager.load_job(self.job_id).last_action
        except FileNotFoundError:
            return False
        return (
            isinstance(action, dict)
            and action.get("type") in {"branch_updated", "would_update_branch"}
            and action.get("head_sha") == head_sha
        )

    def _dry_run_merge_already_recorded(self, head_sha: str) -> bool:
        """Keep dry-run timelines useful instead of logging the same merge repeatedly."""
        try:
            action = self.job_manager.load_job(self.job_id).last_action
        except FileNotFoundError:
            return False
        return (
            isinstance(action, dict)
            and action.get("type") == "would_squash_merge"
            and action.get("head_sha") == head_sha
        )

    def run(self) -> None:
        """Poll until the pull request is merged, closed, or manually stopped."""
        self._write_poll_log(
            {
                "event": "watcher_started",
                "monitor_mode": MONITOR_MODE,
                "poll_interval_seconds": POLL_INTERVAL,
            }
        )
        while not self.should_stop:
            delay = POLL_INTERVAL
            try:
                self.poll()
                self.last_error = None
                self.consecutive_failures = 0
            except Exception as error:
                self.last_error = error
                self.consecutive_failures += 1
                delay = min(
                    POLL_INTERVAL * (2 ** (self.consecutive_failures - 1)),
                    MAX_RETRY_INTERVAL,
                )
                self._write_poll_log(
                    {"event": "poll_failed", "error": str(error), "retry_in_seconds": delay}
                )
                self.job_manager.record_error(self.job_id, str(error), delay)
                self._notify_poll_error(error)
            if not self.should_stop:
                self.sleep(delay)

    def _write_poll_log(self, entry: dict[str, Any]) -> None:
        """Append one timestamped, structured status entry without stopping the watcher."""
        payload = {"timestamp": datetime.now(timezone.utc).isoformat(), **entry}
        try:
            self.poll_log_path.parent.mkdir(parents=True, exist_ok=True)
            with self.poll_log_path.open("a", encoding="utf-8") as poll_log:
                json.dump(payload, poll_log, sort_keys=True)
                poll_log.write("\n")
        except OSError:
            # Polling must continue even if the diagnostic log becomes unavailable.
            pass

    @staticmethod
    def _status_summary(snapshot: dict[str, Any]) -> dict[str, Any]:
        """Extract the small set of PR details useful in a polling log."""
        pr = snapshot.get("pr")
        pr = pr if isinstance(pr, dict) else {}
        head = pr.get("head")
        head = head if isinstance(head, dict) else {}
        base = pr.get("base")
        base = base if isinstance(base, dict) else {}
        combined_status = snapshot.get("combined_status")
        combined_status = combined_status if isinstance(combined_status, dict) else {}
        check_runs = snapshot.get("check_runs")
        check_runs = check_runs if isinstance(check_runs, dict) else {}
        reviews = snapshot.get("reviews")
        review_items = reviews.get("reviews", []) if isinstance(reviews, dict) else []
        merge_gate = snapshot.get("merge_gate")
        merge_gate = merge_gate if isinstance(merge_gate, dict) else {}
        branch_status = snapshot.get("branch_status")
        branch_status = branch_status if isinstance(branch_status, dict) else {}
        protection = branch_status.get("protection")
        protection = protection if isinstance(protection, dict) else {}
        required_reviews = protection.get("required_pull_request_reviews")
        required_reviews = required_reviews if isinstance(required_reviews, dict) else {}
        policy_required_approvals = required_reviews.get("required_approving_review_count")
        required_approvals = (
            policy_required_approvals
            if isinstance(policy_required_approvals, int)
            else REQUIRED_APPROVALS
        )
        approval_requirement_source = (
            "branch_protection"
            if isinstance(policy_required_approvals, int)
            else "configured_fallback"
        )
        current_approvals = Watcher._current_approvals(review_items)

        mergeable_state = pr.get("mergeable_state")
        github_merge_state = merge_gate.get("mergeStateStatus")
        github_merge_state = github_merge_state if isinstance(github_merge_state, str) else "UNKNOWN"
        branch_is_up_to_date = github_merge_state != "BEHIND"
        blockers: list[str] = []
        if github_merge_state == "BEHIND":
            blockers.append(f"branch is behind {base.get('ref', 'the base branch')}")
        elif github_merge_state not in MERGE_READY_STATES:
            blockers.append(f"GitHub merge state is {github_merge_state.lower()}")
        if isinstance(required_approvals, int) and current_approvals < required_approvals:
            blockers.append(
                f"{required_approvals - current_approvals} additional approval(s) required"
            )
        if combined_status.get("state") not in {None, "success"}:
            blockers.append(f"CI status is {combined_status.get('state')}")

        return {
            "base_branch": base.get("ref"),
            "branch_is_up_to_date": branch_is_up_to_date,
            "check_runs": check_runs.get("total_count", 0),
            "ci_state": combined_status.get("state"),
            "head_branch": head.get("ref"),
            "head_sha": head.get("sha"),
            "github_merge_state": github_merge_state,
            "graphql_error": merge_gate.get("error"),
            "merge_conflict_free": pr.get("mergeable"),
            "merge_readiness": "ready" if github_merge_state in MERGE_READY_STATES else "blocked",
            "merge_blockers": blockers,
            "mergeable_state": mergeable_state,
            "pr_state": pr.get("state"),
            "approvals": current_approvals,
            "approval_requirement_source": approval_requirement_source,
            "branch_protection_error": branch_status.get("protection_fetch_error"),
            "required_approvals": required_approvals,
            "review_count": len(review_items) if isinstance(review_items, list) else 0,
            "title": pr.get("title"),
        }

    @staticmethod
    def _current_approvals(review_items: Any) -> int:
        """Count the latest approval state for each reviewer."""
        if not isinstance(review_items, list):
            return 0
        latest_reviews: dict[str, str] = {}
        for review in review_items:
            if not isinstance(review, dict):
                continue
            user = review.get("user")
            login = user.get("login") if isinstance(user, dict) else None
            state = review.get("state")
            if isinstance(login, str) and isinstance(state, str):
                latest_reviews[login] = state.upper()
        return sum(state == "APPROVED" for state in latest_reviews.values())

    def _notify_poll_error(self, error: Exception) -> None:
        """Report a failed polling cycle without stopping future polling."""
        if self.notification_manager is None:
            return
        try:
            self.notification_manager.notify(
                [{"type": "poll_error", "job_id": self.job_id, "error": str(error)}]
            )
        except Exception:
            pass
