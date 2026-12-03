"""Regression tests for verified, interruption-safe remote source deployment."""

from __future__ import annotations

import json
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import server


MANIFEST = {"digest": "expected-digest", "files": [{"path": "module.py", "sha256": "expected-hash"}]}


class FakeDeploymentManager:
    def __init__(self) -> None:
        self.files: dict[str, str] = {}
        self.source_digests: dict[str, str] = {}
        self.copy_calls = 0
        self.fail_copy = False

    def exists(self, path: str) -> bool:
        return path in self.files or path in self.source_digests

    def read_file(self, path: str) -> str:
        if path not in self.files:
            raise OSError(path)
        return self.files[path]

    def write_file_atomic(self, path: str, content: str, mode: int = 0o600) -> None:
        del mode
        self.files[path] = content

    def write_file_exclusive(self, path: str, content: str, mode: int = 0o600) -> bool:
        del mode
        if self.exists(path):
            return False
        self.files[path] = content
        return True

    def remove_file(self, path: str) -> None:
        self.files.pop(path, None)
        self.source_digests.pop(path, None)

    def copy_project(self, remote_dir: str) -> None:
        self.copy_calls += 1
        if self.fail_copy:
            raise OSError("simulated interrupted copy")
        self.source_digests[f"{remote_dir}/module.py"] = "expected-hash"

    def file_sha256(self, path: str) -> str:
        if path not in self.source_digests:
            raise OSError(path)
        return self.source_digests[path]


class DeploymentConsistencyTests(unittest.TestCase):
    def setUp(self) -> None:
        self.manager = FakeDeploymentManager()
        self.base = patch.multiple(
            server,
            REMOTE_AGENT_DIR="/remote/agent",
            _VERSION="0.1.9",
            _deployment_manifest=lambda: MANIFEST,
        )
        self.base.start()
        self.addCleanup(self.base.stop)

    @staticmethod
    def _path(filename: str) -> str:
        return f"/remote/agent/{filename}"

    def _seed_valid_deployment(self) -> None:
        self.manager.files[self._path(server._DEPLOYMENT_VERSION_FILE)] = "0.1.9\n"
        self.manager.files[self._path(server._DEPLOYMENT_MANIFEST_FILE)] = json.dumps(MANIFEST)
        self.manager.source_digests[self._path("module.py")] = "expected-hash"

    def test_verified_deployment_skips_source_copy(self) -> None:
        self._seed_valid_deployment()
        self.assertFalse(server._ensure_remote_source(self.manager))
        self.assertEqual(self.manager.copy_calls, 0)

    def test_legacy_marker_or_mixed_source_is_repaired(self) -> None:
        self.manager.files[self._path(server._DEPLOYMENT_VERSION_FILE)] = "0.1.9\n"
        self.manager.source_digests[self._path("module.py")] = "wrong-hash"

        self.assertTrue(server._ensure_remote_source(self.manager))
        self.assertEqual(self.manager.copy_calls, 1)
        self.assertEqual(self.manager.source_digests[self._path("module.py")], "expected-hash")
        self.assertEqual(
            json.loads(self.manager.files[self._path(server._DEPLOYMENT_MANIFEST_FILE)]), MANIFEST
        )

    def test_interrupted_copy_retains_in_progress_marker_and_recovers(self) -> None:
        self.manager.fail_copy = True
        with self.assertRaises(OSError):
            server._ensure_remote_source(self.manager)
        self.assertIn(self._path(server._DEPLOYMENT_IN_PROGRESS_FILE), self.manager.files)
        self.assertNotIn(self._path(server._DEPLOYMENT_LOCK_FILE), self.manager.files)

        self.manager.fail_copy = False
        self.assertTrue(server._ensure_remote_source(self.manager))
        self.assertNotIn(self._path(server._DEPLOYMENT_IN_PROGRESS_FILE), self.manager.files)

    def test_corrupt_managed_file_is_detected_and_repaired(self) -> None:
        self._seed_valid_deployment()
        self.manager.source_digests[self._path("module.py")] = "wrong-hash"

        self.assertTrue(server._ensure_remote_source(self.manager))
        self.assertEqual(self.manager.copy_calls, 1)

    def test_obsolete_previously_managed_source_is_removed_without_runtime_cleanup(self) -> None:
        previous = {"digest": "old", "files": [{"path": "obsolete.py", "sha256": "old-hash"}]}
        self.manager.files[self._path(server._DEPLOYMENT_VERSION_FILE)] = "0.1.8\n"
        self.manager.files[self._path(server._DEPLOYMENT_MANIFEST_FILE)] = json.dumps(previous)
        self.manager.source_digests[self._path("obsolete.py")] = "old-hash"
        self.manager.files[self._path("jobs/active.json")] = "runtime-state"

        self.assertTrue(server._ensure_remote_source(self.manager))
        self.assertNotIn(self._path("obsolete.py"), self.manager.source_digests)
        self.assertEqual(self.manager.files[self._path("jobs/active.json")], "runtime-state")

    def test_concurrent_completed_deployment_skips_redundant_copy(self) -> None:
        self._seed_valid_deployment()
        self.manager.files[self._path(server._DEPLOYMENT_LOCK_FILE)] = "another caller"
        self.assertFalse(server._ensure_remote_source(self.manager))
        self.assertEqual(self.manager.copy_calls, 0)

    def test_stale_lock_is_reclaimed_for_recovery(self) -> None:
        self.manager.files[self._path(server._DEPLOYMENT_LOCK_FILE)] = json.dumps({
            "created_at": (datetime.now(timezone.utc) - timedelta(minutes=10)).isoformat()
        })
        self.assertTrue(server._ensure_remote_source(self.manager))
        self.assertEqual(self.manager.copy_calls, 1)
