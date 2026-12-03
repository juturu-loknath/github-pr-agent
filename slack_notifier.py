"""Optional, failure-isolated Slack workflow webhook delivery."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any
from urllib.parse import urlparse

import requests


@dataclass(frozen=True)
class SlackDelivery:
    """Safe, secret-free outcome of one webhook attempt."""

    accepted: bool
    reason: str


class SlackNotifier:
    """Post the fixed Slack Workflow Builder payload when configured."""

    def __init__(self, webhook_url: str | None, user_email: str | None) -> None:
        self._webhook_url = webhook_url
        self._user_email = user_email

    @property
    def recipient(self) -> str | None:
        """Return the configured recipient only for in-process state scoping."""
        return self._user_email

    @property
    def configuration_status(self) -> str:
        if not self._webhook_url and not self._user_email:
            return "disabled"
        if not self._webhook_url or not self._user_email:
            return "disabled_incomplete_configuration"
        if "@" not in self._user_email or any(character.isspace() for character in self._user_email):
            return "disabled_invalid_recipient_email"
        parsed = urlparse(self._webhook_url)
        if parsed.scheme != "https" or not parsed.netloc:
            return "disabled_invalid_webhook_url"
        return "enabled"

    def send(self, event: str, description: str, snapshot: dict[str, Any]) -> SlackDelivery:
        """Attempt one bounded webhook delivery without exposing secret values."""
        if self.configuration_status != "enabled":
            return SlackDelivery(False, self.configuration_status)

        payload = self._payload(event, description, snapshot)
        return self._post(payload)

    def send_pat(
        self,
        event: str,
        description: str,
        github_account: str,
        github_host: str,
        expires_at: str,
        time_remaining: str,
    ) -> SlackDelivery:
        """Send a token notification without attaching unrelated PR details."""
        if self.configuration_status != "enabled":
            return SlackDelivery(False, self.configuration_status)
        payload = self._payload(
            event,
            description,
            {},
            github_account=github_account,
            github_host=github_host,
            expires_at=expires_at,
            time_remaining=time_remaining,
        )
        return self._post(payload)

    def _post(self, payload: dict[str, str]) -> SlackDelivery:
        """Make one bounded webhook request without logging its payload."""
        try:
            response = requests.post(
                self._webhook_url,
                json=payload,
                headers={"Content-Type": "application/json"},
                timeout=(3.05, 8),
            )
        except requests.RequestException as error:
            return SlackDelivery(False, type(error).__name__)
        return SlackDelivery(response.ok, f"http_{response.status_code}")

    def _payload(
        self,
        event: str,
        description: str,
        snapshot: dict[str, Any],
        *,
        github_account: str = "",
        github_host: str = "",
        expires_at: str = "",
        time_remaining: str = "",
    ) -> dict[str, str]:
        pr = snapshot.get("pr") if isinstance(snapshot.get("pr"), dict) else {}
        head = pr.get("head") if isinstance(pr.get("head"), dict) else {}
        base = pr.get("base") if isinstance(pr.get("base"), dict) else {}
        repository = base.get("repo") if isinstance(base.get("repo"), dict) else {}
        return {
            "recipient": self._user_email or "",
            "event": event,
            "repository": str(repository.get("full_name") or ""),
            "pr_number": str(pr.get("number") or ""),
            "pr_title": str(pr.get("title") or ""),
            "source_branch": str(head.get("ref") or ""),
            "target_branch": str(base.get("ref") or ""),
            "description": description,
            "pr_url": str(pr.get("html_url") or ""),
            "github_account": str(github_account),
            "github_host": str(github_host),
            "expires_at": str(expires_at),
            "time_remaining": str(time_remaining),
        }
