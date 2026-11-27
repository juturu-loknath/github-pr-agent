"""JSON-backed storage and lifecycle updates for watcher jobs."""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from config import JOB_DIR
from models import Job


class JobManager:
    """Store each job as one JSON file in the configured jobs directory."""

    def __init__(self, job_dir: Path = JOB_DIR) -> None:
        self.job_dir = job_dir
        self.job_dir.mkdir(parents=True, exist_ok=True)

    @staticmethod
    def _timestamp() -> str:
        return datetime.now(timezone.utc).isoformat()

    def _path(self, job_id: str) -> Path:
        if not job_id or Path(job_id).name != job_id or job_id in {".", ".."}:
            raise ValueError("job_id must be a non-empty filename")
        return self.job_dir / f"{job_id}.json"

    @classmethod
    def _append_timeline(cls, job: Job, event: str, **details: Any) -> None:
        """Append a compact, bounded activity record to a job."""
        entry = {"timestamp": cls._timestamp(), "event": event, **details}
        job.timeline = [*job.timeline, entry][-25:]

    def create_job(self, job_id: str, data: dict[str, Any] | None = None) -> Job:
        """Create and save a new job, failing if the job already exists."""
        path = self._path(job_id)
        if path.exists():
            raise FileExistsError(f"Job already exists: {job_id}")
        job = Job(
            job_id=job_id,
            status="created",
            created_at=self._timestamp(),
            data=data or {},
        )
        return self.save_job(job)

    def load_job(self, job_id: str) -> Job:
        """Load one job from its JSON file."""
        with self._path(job_id).open(encoding="utf-8") as job_file:
            payload = json.load(job_file)
        if not isinstance(payload, dict):
            raise ValueError(f"Job file is not a JSON object: {job_id}")
        return Job.from_dict(payload)

    def save_job(self, job: Job) -> Job:
        """Persist one job as formatted JSON and return it."""
        path = self._path(job.job_id)
        temporary_path = path.with_suffix(".tmp")
        with temporary_path.open("w", encoding="utf-8") as job_file:
            json.dump(job.to_dict(), job_file, indent=2, sort_keys=True)
            job_file.write("\n")
        temporary_path.replace(path)
        return job

    def list_jobs(self) -> list[Job]:
        """Load every saved job, ordered by filename."""
        return [
            self.load_job(path.stem)
            for path in sorted(self.job_dir.glob("*.json"))
        ]

    def delete_job(self, job_id: str) -> None:
        """Delete one saved job file."""
        self._path(job_id).unlink()

    def mark_started(self, job_id: str) -> Job:
        """Record that a job has started."""
        job = self.load_job(job_id)
        job.status = "started"
        job.started_at = self._timestamp()
        job.stopped_at = None
        job.last_error = None
        self._append_timeline(job, "watcher_started")
        return self.save_job(job)

    def record_notification_attempt(self, job_id: str, event_key: str) -> bool:
        """Persist one notification attempt before delivery, returning whether it is new."""
        job = self.load_job(job_id)
        notifications = job.data.setdefault("notification_attempts", {})
        if not isinstance(notifications, dict):
            notifications = {}
            job.data["notification_attempts"] = notifications
        if event_key in notifications:
            return False
        notifications[event_key] = self._timestamp()
        self._append_timeline(job, "notification_attempted", notification=event_key)
        self.save_job(job)
        return True

    def set_notification_state(self, job_id: str, name: str, value: Any) -> None:
        """Persist non-secret notification episode state for watcher recovery."""
        job = self.load_job(job_id)
        state = job.data.setdefault("notification_state", {})
        if not isinstance(state, dict):
            state = {}
            job.data["notification_state"] = state
        state[name] = value
        self.save_job(job)

    def get_notification_state(self, job_id: str, name: str, default: Any = None) -> Any:
        """Read persisted non-secret notification episode state."""
        job = self.load_job(job_id)
        state = job.data.get("notification_state")
        return state.get(name, default) if isinstance(state, dict) else default

    def mark_stopped(self, job_id: str) -> Job:
        """Record that a job has stopped."""
        job = self.load_job(job_id)
        job.status = "stopped"
        job.stopped_at = self._timestamp()
        self._append_timeline(job, "watcher_stopped")
        return self.save_job(job)

    def mark_completed(self, job_id: str, reason: str) -> Job:
        """Record normal watcher completion after a PR is merged or closed."""
        job = self.load_job(job_id)
        job.status = "completed"
        job.stopped_at = self._timestamp()
        job.data["completion_reason"] = reason
        self._append_timeline(job, "watcher_completed", reason=reason)
        return self.save_job(job)

    def update_last_state(self, job_id: str, state: dict[str, Any]) -> Job:
        """Replace the latest persisted watcher state for a job."""
        job = self.load_job(job_id)
        job.last_state = state
        job.last_checked_at = self._timestamp()
        return self.save_job(job)

    def record_action(self, job_id: str, action: dict[str, Any]) -> Job:
        """Save the last automatic action attempted by the watcher."""
        job = self.load_job(job_id)
        job.last_action = action
        details = {
            key: action[key]
            for key in ("type", "head_sha", "merge_state", "reason", "error")
            if key in action
        }
        self._append_timeline(job, "action", **details)
        return self.save_job(job)

    def record_error(self, job_id: str, error: str, retry_in_seconds: int) -> Job:
        """Record a polling failure and the scheduled exponential retry delay."""
        job = self.load_job(job_id)
        job.last_error = error
        self._append_timeline(
            job, "poll_failed", error=error, retry_in_seconds=retry_in_seconds
        )
        return self.save_job(job)
