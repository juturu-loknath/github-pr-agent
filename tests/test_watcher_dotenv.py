"""Tests for remote watcher environment rendering and Requests integration."""

from __future__ import annotations

import os
import unittest
from io import StringIO
from unittest.mock import patch

import requests
from dotenv import dotenv_values

import server


class WatcherDotenvTests(unittest.TestCase):
    """Verify optional Fyre network settings reach, and are used by, the watcher."""

    _BASE_SETTINGS = {
        "GITHUB_TOKEN": "test-token",
        "GITHUB_API_BASE": "https://api.example.test",
        "POLL_INTERVAL": 60,
        "REQUIRED_APPROVALS": 2,
        "AUTO_UPDATE_BRANCH": True,
        "AUTO_MERGE": True,
        "POST_CONFLICT_COMMENTS": True,
        "MONITOR_MODE": False,
        "ACTION_MODE": "auto",
        "MAX_RETRY_INTERVAL": 900,
        "SLACK_WEBHOOK_URL": None,
        "SLACK_USER_EMAIL": None,
    }

    def _render(self, **network_settings: str | None) -> dict[str, str | None]:
        settings = {**self._BASE_SETTINGS, **network_settings}
        with patch.multiple(server, **settings):
            return dict(dotenv_values(stream=StringIO(server._watcher_dotenv())))

    def test_configured_values_are_mapped_and_respected_by_requests(self) -> None:
        rendered = self._render(
            FYRE_HTTPS_PROXY="https://proxy.example.test:8443",
            FYRE_HTTP_PROXY="http://proxy.example.test:8080",
            FYRE_NO_PROXY="localhost,127.0.0.1",
            FYRE_REQUESTS_CA_BUNDLE="/path/to/ca-bundle.pem",
        )

        self.assertEqual(rendered["HTTPS_PROXY"], "https://proxy.example.test:8443")
        self.assertEqual(rendered["HTTP_PROXY"], "http://proxy.example.test:8080")
        self.assertEqual(rendered["NO_PROXY"], "localhost,127.0.0.1")
        self.assertEqual(rendered["REQUESTS_CA_BUNDLE"], "/path/to/ca-bundle.pem")

        with patch.dict(os.environ, rendered, clear=True):
            session = requests.Session()
            settings = session.merge_environment_settings(
                "https://service.example.test", {}, None, None, None
            )
            bypass_settings = session.merge_environment_settings(
                "https://localhost", {}, None, None, None
            )
        self.assertEqual(settings["proxies"]["https"], rendered["HTTPS_PROXY"])
        self.assertEqual(settings["verify"], rendered["REQUESTS_CA_BUNDLE"])
        self.assertFalse(bypass_settings["proxies"])

    def test_partially_configured_values_are_mapped(self) -> None:
        rendered = self._render(
            FYRE_HTTPS_PROXY="https://proxy.example.test:8443",
            FYRE_HTTP_PROXY=None,
            FYRE_NO_PROXY=None,
            FYRE_REQUESTS_CA_BUNDLE="/path/to/ca-bundle.pem",
        )

        self.assertEqual(rendered["HTTPS_PROXY"], "https://proxy.example.test:8443")
        self.assertEqual(rendered["REQUESTS_CA_BUNDLE"], "/path/to/ca-bundle.pem")
        self.assertNotIn("HTTP_PROXY", rendered)
        self.assertNotIn("NO_PROXY", rendered)

    def test_empty_values_are_omitted(self) -> None:
        rendered = self._render(
            FYRE_HTTPS_PROXY="",
            FYRE_HTTP_PROXY="",
            FYRE_NO_PROXY="",
            FYRE_REQUESTS_CA_BUNDLE="",
        )

        for name in ("HTTPS_PROXY", "HTTP_PROXY", "NO_PROXY", "REQUESTS_CA_BUNDLE"):
            self.assertNotIn(name, rendered)

    def test_unconfigured_values_are_omitted(self) -> None:
        rendered = self._render(
            FYRE_HTTPS_PROXY=None,
            FYRE_HTTP_PROXY=None,
            FYRE_NO_PROXY=None,
            FYRE_REQUESTS_CA_BUNDLE=None,
        )

        for name in ("HTTPS_PROXY", "HTTP_PROXY", "NO_PROXY", "REQUESTS_CA_BUNDLE"):
            self.assertNotIn(name, rendered)

    def test_configured_slack_values_are_forwarded_only_to_the_watcher(self) -> None:
        rendered = self._render(
            FYRE_HTTPS_PROXY=None,
            FYRE_HTTP_PROXY=None,
            FYRE_NO_PROXY=None,
            FYRE_REQUESTS_CA_BUNDLE=None,
            SLACK_WEBHOOK_URL="https://hooks.example.test/workflow",
            SLACK_USER_EMAIL="developer@example.test",
        )
        self.assertEqual(rendered["SLACK_WEBHOOK_URL"], "https://hooks.example.test/workflow")
        self.assertEqual(rendered["SLACK_USER_EMAIL"], "developer@example.test")

    def test_incomplete_slack_configuration_is_not_forwarded(self) -> None:
        rendered = self._render(
            FYRE_HTTPS_PROXY=None,
            FYRE_HTTP_PROXY=None,
            FYRE_NO_PROXY=None,
            FYRE_REQUESTS_CA_BUNDLE=None,
            SLACK_WEBHOOK_URL="https://hooks.example.test/workflow",
            SLACK_USER_EMAIL=None,
        )
        self.assertNotIn("SLACK_WEBHOOK_URL", rendered)
        self.assertNotIn("SLACK_USER_EMAIL", rendered)


if __name__ == "__main__":
    unittest.main()
