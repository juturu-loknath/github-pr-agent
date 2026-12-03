"""Regression checks for remote deployment-state preservation safeguards."""

from __future__ import annotations

import unittest
from pathlib import Path

from ssh_manager import SSHManager


PROJECT = Path(__file__).resolve().parents[1]


class DeploymentSafetyTests(unittest.TestCase):
    def test_source_copy_excludes_pat_and_notification_runtime_state(self) -> None:
        for path in (
            Path("pat-monitoring/registrations/example.json"),
            Path("token-notifications/example.json"),
            Path(".pat-monitor.lock"),
            Path(".pat-monitor.starting/lock"),
            Path(".github-pr-agent-source-manifest.json"),
            Path(".github-pr-agent-deploying.json"),
            Path(".github-pr-agent-deploy.lock"),
            Path("job-env/example.env"),
        ):
            self.assertTrue(SSHManager._is_excluded(path), path)
        self.assertFalse(SSHManager._is_excluded(Path("pat_monitoring.py")))

    def test_cleanup_refuses_to_remove_active_pat_registration_state(self) -> None:
        cleanup = (PROJECT / "cleanup.sh").read_text(encoding="utf-8")
        self.assertIn("Active PAT monitoring registrations exist", cleanup)
        self.assertLess(cleanup.index("Active PAT monitoring registrations exist"), cleanup.index("rm -rf"))

    def test_supervisor_uses_startup_and_process_locks(self) -> None:
        supervisor = (PROJECT / "pat_monitor.sh").read_text(encoding="utf-8")
        self.assertIn("mkdir \"$STARTUP_LOCK_DIR\"", supervisor)
        self.assertIn("flock -n 9", supervisor)
