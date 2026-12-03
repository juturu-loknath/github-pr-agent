"""Concurrency-safe, secret-free persistence for PAT notification state."""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import tempfile
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from config import PROJECT_DIR


@dataclass(frozen=True)
class TokenNotificationContext:
    """Non-secret context retained for a token notification lifecycle."""

    github_account: str
    github_host: str
    expires_at: str


class TokenNotificationStore:
    """Coordinate one PAT notification lifecycle across watcher processes.

    Files are keyed by a SHA-256 fingerprint of the token, GitHub host, and
    recipient. The raw token and recipient are never written to disk.
    """

    def __init__(self, state_dir: Path = PROJECT_DIR / "token-notifications") -> None:
        self.state_dir = state_dir

    @staticmethod
    def fingerprint(token: str, github_host: str, recipient: str) -> str:
        """Return a non-reversible, token-scoped state identifier."""
        material = "\0".join((github_host.lower(), recipient.lower(), token))
        return hashlib.sha256(material.encode("utf-8")).hexdigest()

    @staticmethod
    def _timestamp() -> str:
        return datetime.now(timezone.utc).isoformat()

    def _prepare_directory(self) -> None:
        self.state_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        os.chmod(self.state_dir, 0o700)

    def _lock_path(self, fingerprint: str) -> Path:
        return self.state_dir / f"{fingerprint}.lock"

    def _state_path(self, fingerprint: str) -> Path:
        return self.state_dir / f"{fingerprint}.json"

    def _load(self, fingerprint: str) -> dict[str, object]:
        try:
            with self._state_path(fingerprint).open(encoding="utf-8") as state_file:
                payload = json.load(state_file)
        except (FileNotFoundError, json.JSONDecodeError, OSError):
            return {}
        return payload if isinstance(payload, dict) else {}

    def _save(self, fingerprint: str, state: dict[str, object]) -> None:
        descriptor, temporary_name = tempfile.mkstemp(
            prefix=f".{fingerprint}.", suffix=".tmp", dir=self.state_dir
        )
        temporary_path = Path(temporary_name)
        try:
            os.fchmod(descriptor, 0o600)
            with os.fdopen(descriptor, "w", encoding="utf-8") as state_file:
                json.dump(state, state_file, indent=2, sort_keys=True)
                state_file.write("\n")
            temporary_path.replace(self._state_path(fingerprint))
        finally:
            if temporary_path.exists():
                temporary_path.unlink()

    @staticmethod
    def _context_from(state: dict[str, object], github_host: str) -> TokenNotificationContext:
        return TokenNotificationContext(
            github_account=str(state.get("github_account") or "Unknown"),
            github_host=str(state.get("github_host") or github_host),
            expires_at=str(state.get("expires_at") or "Unknown"),
        )

    def update_context(
        self,
        fingerprint: str,
        github_host: str,
        github_account: str | None = None,
        expires_at: str | None = None,
    ) -> TokenNotificationContext:
        """Remember safe context while retaining previously known values."""
        self._prepare_directory()
        lock_descriptor = os.open(self._lock_path(fingerprint), os.O_CREAT | os.O_RDWR, 0o600)
        try:
            os.fchmod(lock_descriptor, 0o600)
            fcntl.flock(lock_descriptor, fcntl.LOCK_EX)
            state = self._load(fingerprint)
            state["github_host"] = github_host
            if github_account:
                state["github_account"] = github_account
            if expires_at:
                state["expires_at"] = expires_at
            state.setdefault("created_at", self._timestamp())
            self._save(fingerprint, state)
            return self._context_from(state, github_host)
        finally:
            fcntl.flock(lock_descriptor, fcntl.LOCK_UN)
            os.close(lock_descriptor)

    def claim_notification(
        self,
        fingerprint: str,
        event_key: str,
        github_host: str,
        github_account: str | None = None,
        expires_at: str | None = None,
    ) -> tuple[bool, TokenNotificationContext]:
        """Atomically reserve one token-level notification attempt."""
        self._prepare_directory()
        lock_descriptor = os.open(self._lock_path(fingerprint), os.O_CREAT | os.O_RDWR, 0o600)
        try:
            os.fchmod(lock_descriptor, 0o600)
            fcntl.flock(lock_descriptor, fcntl.LOCK_EX)
            state = self._load(fingerprint)
            state["github_host"] = github_host
            if github_account:
                state["github_account"] = github_account
            if expires_at:
                state["expires_at"] = expires_at
            notifications = state.setdefault("notification_attempts", {})
            if not isinstance(notifications, dict):
                notifications = {}
                state["notification_attempts"] = notifications
            claimed = event_key not in notifications
            if claimed:
                notifications[event_key] = self._timestamp()
            state.setdefault("created_at", self._timestamp())
            self._save(fingerprint, state)
            return claimed, self._context_from(state, github_host)
        finally:
            fcntl.flock(lock_descriptor, fcntl.LOCK_UN)
            os.close(lock_descriptor)
