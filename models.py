"""Data models used by the local job store."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any


@dataclass
class Job:
    """Persisted state for one watcher job."""

    job_id: str
    status: str
    created_at: str
    started_at: str | None = None
    stopped_at: str | None = None
    last_checked_at: str | None = None
    last_state: dict[str, Any] | None = None
    last_action: dict[str, Any] | None = None
    last_error: str | None = None
    timeline: list[dict[str, Any]] = field(default_factory=list)
    data: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-serializable representation of this job."""
        return asdict(self)

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> "Job":
        """Build a job from its JSON representation."""
        return cls(
            job_id=payload["job_id"],
            status=payload["status"],
            created_at=payload["created_at"],
            started_at=payload.get("started_at"),
            stopped_at=payload.get("stopped_at"),
            last_checked_at=payload.get("last_checked_at"),
            last_state=payload.get("last_state"),
            last_action=payload.get("last_action"),
            last_error=payload.get("last_error"),
            timeline=payload.get("timeline", []),
            data=payload.get("data", {}),
        )
