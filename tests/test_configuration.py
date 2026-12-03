"""Tests for optional bounded PAT-monitoring configuration."""

from __future__ import annotations

import os
import unittest
from unittest.mock import patch

from config import _bounded_integer


class TokenExpiryThresholdTests(unittest.TestCase):
    def test_default_and_valid_custom_thresholds(self) -> None:
        with patch.dict(os.environ, {}, clear=True):
            self.assertEqual(_bounded_integer("TOKEN_EXPIRY_ALERT_HOURS", 24, 1, 720), 24)
        with patch.dict(os.environ, {"TOKEN_EXPIRY_ALERT_HOURS": "6"}, clear=True):
            self.assertEqual(_bounded_integer("TOKEN_EXPIRY_ALERT_HOURS", 24, 1, 720), 6)

    def test_invalid_zero_negative_and_unreasonable_thresholds_fall_back(self) -> None:
        for value in ("invalid", "0", "-1", "721"):
            with self.subTest(value=value), patch.dict(os.environ, {"TOKEN_EXPIRY_ALERT_HOURS": value}, clear=True):
                self.assertEqual(_bounded_integer("TOKEN_EXPIRY_ALERT_HOURS", 24, 1, 720), 24)
