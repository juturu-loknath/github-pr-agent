"""Persistent registrations and checks for the shared remote PAT monitor."""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import requests

from config import PROJECT_DIR, TOKEN_EXPIRY_ALERT_HOURS
from github_client import GitHubAuthenticationError, GitHubClient
from slack_notifier import SlackNotifier
from token_notification_store import TokenNotificationStore


PAT_MONITOR_DIR = PROJECT_DIR / "pat-monitoring"
PAT_MONITOR_INTERVAL_SECONDS = 15 * 60


def _timestamp() -> str:
    return datetime.now(timezone.utc).isoformat()


def _expires_at_text(value: datetime | None) -> str:
    return value.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M UTC") if value else "Unknown"


def _remaining_text(value: timedelta) -> str:
    seconds = max(0, int(value.total_seconds()))
    hours, remainder = divmod(seconds, 3600)
    return f"{hours}h {remainder // 60}m"


class PATRegistrationStore:
    """Protected, file-locked registrations for one deployment-level service."""

    def __init__(self, root: Path = PAT_MONITOR_DIR) -> None:
        self.root = root
        self.registrations = root / "registrations"
        self.credentials = root / "credentials"
        self.locks = root / "locks"

    def prepare(self) -> None:
        for directory in (self.root, self.registrations, self.credentials, self.locks):
            directory.mkdir(parents=True, exist_ok=True, mode=0o700)
            os.chmod(directory, 0o700)

    @staticmethod
    def registration_id(github_host: str, recipient: str) -> str:
        """Stable developer scope; token rotation deliberately does not change it."""
        material = f"{github_host.lower()}\0{recipient.lower()}"
        return hashlib.sha256(material.encode("utf-8")).hexdigest()

    @staticmethod
    def token_fingerprint(token: str, github_host: str) -> str:
        return hashlib.sha256(f"{github_host.lower()}\0{token}".encode("utf-8")).hexdigest()

    @staticmethod
    def configuration_fingerprint(
        *,
        github_host: str,
        api_base: str,
        token: str,
        recipient: str,
        webhook_url: str,
        threshold_hours: int,
        network: dict[str, str | None],
    ) -> str:
        """Return a non-reversible identity for a complete monitor configuration."""
        material = json.dumps(
            {
                "github_host": github_host.lower(), "api_base": api_base,
                "token": token, "recipient": recipient.lower(), "webhook_url": webhook_url,
                "threshold_hours": threshold_hours, "network": network,
            },
            sort_keys=True, separators=(",", ":"),
        )
        return hashlib.sha256(material.encode("utf-8")).hexdigest()

    def _metadata_path(self, registration_id: str) -> Path:
        return self.registrations / f"{registration_id}.json"

    def _credential_path(self, registration_id: str) -> Path:
        return self.credentials / f"{registration_id}.json"

    def _lock_path(self, registration_id: str) -> Path:
        return self.locks / f"{registration_id}.lock"

    @staticmethod
    def _read(path: Path) -> dict[str, Any] | None:
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (FileNotFoundError, OSError, json.JSONDecodeError):
            return None
        return payload if isinstance(payload, dict) else None

    @staticmethod
    def _write(path: Path, payload: dict[str, Any]) -> None:
        descriptor, temporary_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
        temporary = Path(temporary_name)
        try:
            os.fchmod(descriptor, 0o600)
            with os.fdopen(descriptor, "w", encoding="utf-8") as output:
                json.dump(payload, output, indent=2, sort_keys=True)
                output.write("\n")
            temporary.replace(path)
        finally:
            if temporary.exists():
                temporary.unlink()

    def _locked(self, registration_id: str):
        self.prepare()
        descriptor = os.open(self._lock_path(registration_id), os.O_CREAT | os.O_RDWR, 0o600)
        os.fchmod(descriptor, 0o600)
        fcntl.flock(descriptor, fcntl.LOCK_EX)
        return descriptor

    def load(self, registration_id: str) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
        return self._read(self._metadata_path(registration_id)), self._read(self._credential_path(registration_id))

    def upsert(
        self,
        *,
        github_host: str,
        account: str,
        api_base: str,
        token: str,
        recipient: str,
        webhook_url: str,
        threshold_hours: int,
        network: dict[str, str | None],
    ) -> tuple[str, str]:
        """Create, resume, or safely update one validated developer registration."""
        registration_id = self.registration_id(github_host, recipient)
        token_fingerprint = self.token_fingerprint(token, github_host)
        configuration_fingerprint = self.configuration_fingerprint(
            github_host=github_host, api_base=api_base, token=token, recipient=recipient,
            webhook_url=webhook_url, threshold_hours=threshold_hours, network=network,
        )
        descriptor = self._locked(registration_id)
        try:
            previous, _ = self.load(registration_id)
            if previous and previous.get("account") not in {None, account}:
                raise ValueError("configured account does not match the existing PAT registration")
            if previous is None:
                operation = "started"
            elif not previous.get("enabled", True):
                operation = "resumed"
            elif previous.get("token_fingerprint") != token_fingerprint:
                operation = "updated"
            else:
                operation = "already_active"
            metadata = {
                "registration_id": registration_id,
                "github_host": github_host,
                "account": account,
                "api_base": api_base,
                "enabled": True,
                "token_fingerprint": token_fingerprint,
                "configuration_fingerprint": configuration_fingerprint,
                "threshold_hours": threshold_hours,
                "created_at": previous.get("created_at", _timestamp()) if previous else _timestamp(),
                "updated_at": _timestamp(),
                "last_check_at": previous.get("last_check_at") if previous else None,
                "last_successful_validation_at": previous.get("last_successful_validation_at") if previous else None,
                "last_status": previous.get("last_status", "registered") if previous else "registered",
                "expires_at": previous.get("expires_at") if previous else "Unknown",
                "failure_count": 0,
                "next_check_at": _timestamp(),
                "expiration_warning_attempted": previous.get("expiration_warning_attempted", False) if previous else False,
                "expired_or_invalid_notification_attempted": previous.get("expired_or_invalid_notification_attempted", False) if previous else False,
            }
            credentials = {"token": token, "recipient": recipient, "webhook_url": webhook_url, **network}
            self._write(self._metadata_path(registration_id), metadata)
            self._write(self._credential_path(registration_id), credentials)
            return registration_id, operation
        finally:
            fcntl.flock(descriptor, fcntl.LOCK_UN)
            os.close(descriptor)

    def stop(self, registration_id: str, current_token: str, github_host: str) -> bool:
        """Disable only a matching registration; retain metadata for explicit resume."""
        descriptor = self._locked(registration_id)
        try:
            metadata, credentials = self.load(registration_id)
            if metadata is None or credentials is None:
                return False
            if metadata.get("token_fingerprint") != self.token_fingerprint(current_token, github_host):
                raise ValueError("configured PAT does not match this registration")
            metadata["enabled"] = False
            metadata["last_status"] = "stopped"
            metadata["updated_at"] = _timestamp()
            self._write(self._metadata_path(registration_id), metadata)
            self._credential_path(registration_id).unlink(missing_ok=True)
            return True
        finally:
            fcntl.flock(descriptor, fcntl.LOCK_UN)
            os.close(descriptor)

    def stop_authorized(
        self, registration_id: str, current_token: str, github_host: str, account: str | None = None
    ) -> bool:
        """Stop one registration after a fingerprint or validated-account check."""
        descriptor = self._locked(registration_id)
        try:
            metadata, _ = self.load(registration_id)
            if metadata is None:
                return False
            fingerprint_matches = metadata.get("token_fingerprint") == self.token_fingerprint(current_token, github_host)
            account_matches = bool(account) and metadata.get("account") == account
            if not fingerprint_matches and not account_matches:
                raise ValueError("configured identity does not match the PAT registration")
            if metadata.get("enabled") is False:
                return False
            metadata["enabled"] = False
            metadata["last_status"] = "stopped"
            metadata["updated_at"] = _timestamp()
            self._write(self._metadata_path(registration_id), metadata)
            self._credential_path(registration_id).unlink(missing_ok=True)
            return True
        finally:
            fcntl.flock(descriptor, fcntl.LOCK_UN)
            os.close(descriptor)

    def enabled(self) -> list[tuple[str, dict[str, Any], dict[str, Any]]]:
        self.prepare()
        registrations: list[tuple[str, dict[str, Any], dict[str, Any]]] = []
        for path in sorted(self.registrations.glob("*.json")):
            registration_id = path.stem
            metadata, credentials = self.load(registration_id)
            if (
                metadata and credentials and metadata.get("enabled") is True
                and metadata.get("last_status") not in {"expired", "invalid"}
            ):
                registrations.append((registration_id, metadata, credentials))
        return registrations

    def update_check(self, registration_id: str, **changes: Any) -> dict[str, Any] | None:
        descriptor = self._locked(registration_id)
        try:
            metadata, _ = self.load(registration_id)
            if metadata is None:
                return None
            metadata.update(changes)
            metadata["last_check_at"] = _timestamp()
            self._write(self._metadata_path(registration_id), metadata)
            return metadata
        finally:
            fcntl.flock(descriptor, fcntl.LOCK_UN)
            os.close(descriptor)

    def temporary_failure(self, registration_id: str, retry_seconds: int | None = None) -> dict[str, Any] | None:
        """Persist bounded backoff without treating transport errors as invalid PATs."""
        metadata, _ = self.load(registration_id)
        failures = int(metadata.get("failure_count", 0)) if metadata else 0
        delay = retry_seconds if retry_seconds is not None else min(PAT_MONITOR_INTERVAL_SECONDS * (2 ** failures), 6 * 60 * 60)
        delay = max(PAT_MONITOR_INTERVAL_SECONDS, min(delay, 6 * 60 * 60))
        return self.update_check(
            registration_id,
            last_status="temporary_failure",
            failure_count=failures + 1,
            next_check_at=(datetime.now(timezone.utc) + timedelta(seconds=delay)).isoformat(),
        )

    def remove_credentials(self, registration_id: str) -> None:
        descriptor = self._locked(registration_id)
        try:
            self._credential_path(registration_id).unlink(missing_ok=True)
        finally:
            fcntl.flock(descriptor, fcntl.LOCK_UN)
            os.close(descriptor)


class PATMonitorService:
    """Check enabled registrations serially from one shared remote process."""

    def __init__(self, store: PATRegistrationStore | None = None) -> None:
        self.store = store or PATRegistrationStore()
        self.notification_store = TokenNotificationStore()

    def check_registration(self, registration_id: str) -> dict[str, Any] | None:
        metadata, credentials = self.store.load(registration_id)
        if not metadata or not credentials or not metadata.get("enabled"):
            return None
        next_check = metadata.get("next_check_at")
        if isinstance(next_check, str):
            try:
                if datetime.fromisoformat(next_check).astimezone(timezone.utc) > datetime.now(timezone.utc):
                    return metadata
            except ValueError:
                pass
        client = GitHubClient(
            base_url=str(metadata["api_base"]), token=str(credentials["token"]),
            network={key: credentials.get(key) for key in ("https_proxy", "http_proxy", "no_proxy", "ca_bundle")},
        )
        notifier = SlackNotifier(str(credentials["webhook_url"]), str(credentials["recipient"]))
        try:
            account = client.get_authenticated_account()
            status = client.token_status
            expires_at = _expires_at_text(status.expires_at)
            updated = self.store.update_check(
                registration_id, account=account or metadata.get("account"), expires_at=expires_at,
                last_status="valid", last_successful_validation_at=_timestamp(), failure_count=0,
                next_check_at=(datetime.now(timezone.utc) + timedelta(seconds=PAT_MONITOR_INTERVAL_SECONDS)).isoformat(),
            )
            if updated is None:
                return None
            fingerprint = self.notification_store.fingerprint(client.token, status.github_host, str(credentials["recipient"]))
            threshold = int(updated["threshold_hours"])
            if status.expires_at is not None:
                remaining = status.expires_at - datetime.now(timezone.utc)
                if remaining.total_seconds() <= 0:
                    self._notify_invalid(notifier, fingerprint, status, expires_at, True)
                    self.store.update_check(
                        registration_id, last_status="expired", next_check_at=None,
                        expired_or_invalid_notification_attempted=True,
                    )
                    self.store.remove_credentials(registration_id)
                elif remaining <= timedelta(hours=threshold):
                    claimed, context = self.notification_store.claim_notification(
                        fingerprint, "pat_expiring_soon", status.github_host, account or None, expires_at
                    )
                    if claimed:
                        notifier.send_pat(
                            "⏳ GitHub PAT Expiring Soon",
                            f"Your personal access token will expire within {threshold} hours. Please generate a new PAT and update your MCP configuration. Restart any affected PR watchers to use the new token.",
                            context.github_account, context.github_host, context.expires_at, _remaining_text(remaining),
                        )
                        self.store.update_check(registration_id, expiration_warning_attempted=True)
            return updated
        except GitHubAuthenticationError as error:
            status = error.token_status
            self._notify_invalid(notifier, self.notification_store.fingerprint(client.token, status.github_host, str(credentials["recipient"])), status, _expires_at_text(status.expires_at), False)
            self.store.update_check(
                registration_id, last_status="invalid", next_check_at=None,
                expired_or_invalid_notification_attempted=True,
            )
            self.store.remove_credentials(registration_id)
            return self.store.load(registration_id)[0]
        except requests.RequestException as error:
            retry_seconds = None
            response = getattr(error, "response", None)
            if response is not None and response.status_code == 429:
                try:
                    retry_seconds = int(response.headers.get("Retry-After", ""))
                except (TypeError, ValueError):
                    pass
            return self.store.temporary_failure(registration_id, retry_seconds)

    def _notify_invalid(self, notifier: SlackNotifier, fingerprint: str, status: Any, expires_at: str, expired: bool) -> None:
        claimed, context = self.notification_store.claim_notification(
            fingerprint, "pat_expired_or_invalid", status.github_host, status.account, expires_at
        )
        if claimed:
            notifier.send_pat(
                "🚨 GitHub PAT Expired or Invalid",
                "Your configured personal access token has expired. Please generate a new PAT, update your MCP configuration and restart affected PR watchers." if expired else "Your configured personal access token is no longer valid. Please generate a new PAT, update your MCP configuration and restart affected PR watchers.",
                context.github_account, context.github_host, context.expires_at, "Expired" if expired else "Unknown",
            )

    def check_enabled(self) -> None:
        for registration_id, _, _ in self.store.enabled():
            try:
                self.check_registration(registration_id)
            except Exception:
                # Registration failures are persisted where possible and never stop other users.
                continue
