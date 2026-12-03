"""Tests for remote candidate-PAT validation before a registration update."""

from __future__ import annotations

import io
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

import validate_pat_request
from github_client import GitHubTokenStatus


class RemoteValidationTests(unittest.TestCase):
    def test_validation_returns_only_safe_context_and_removes_request_file(self) -> None:
        class Client:
            received_kwargs: dict[str, object] = {}
            github_host = "github.example.com"
            token_status = GitHubTokenStatus(
                "github.example.com", datetime(2026, 12, 4, tzinfo=timezone.utc), "example-user"
            )

            def __init__(self, **kwargs: object) -> None:
                self.kwargs = kwargs
                type(self).received_kwargs = kwargs

            def get_authenticated_account(self) -> str:
                return "example-user"

        with tempfile.TemporaryDirectory() as temporary:
            request_path = Path(temporary) / "request.json"
            request_path.write_text(json.dumps({
                "api_base": "https://github.example.com/api/v3",
                "token": "test-token", "network": {"https_proxy": "https://proxy.example.test"},
            }), encoding="utf-8")
            output = io.StringIO()
            with patch.object(validate_pat_request, "GitHubClient", Client), patch.object(
                sys, "argv", ["validate_pat_request.py", "--request", str(request_path)]
            ), redirect_stdout(output):
                self.assertEqual(validate_pat_request.main(), 0)
            response = json.loads(output.getvalue())
            self.assertEqual(response["account"], "example-user")
            self.assertEqual(response["github_host"], "github.example.com")
            self.assertNotIn("test-token", output.getvalue())
            self.assertFalse(request_path.exists())
            self.assertEqual(Client.received_kwargs["timeout"], 10)
