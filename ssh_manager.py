"""Reusable Paramiko connection for managing the remote Fyre watcher."""

from __future__ import annotations

import hashlib
import posixpath
import shlex
import socket
from uuid import uuid4
from pathlib import Path

import paramiko

from config import FYRE_USER, REMOTE_AGENT_DIR, SSH_KEY_PATH, SSH_PASSWORD


class SSHManager:
    """Manage one SSH and SFTP connection to a Fyre VM."""

    def __init__(self, host: str, port: int = 22) -> None:
        self.host = host
        self.port = port
        self._client: paramiko.SSHClient | None = None
        self._sftp: paramiko.SFTPClient | None = None

    def connect(self) -> None:
        """Connect to the VM, preferring an existing configured SSH key."""
        if self.is_connected():
            return

        self.disconnect()
        client = paramiko.SSHClient()
        client.set_missing_host_key_policy(paramiko.AutoAddPolicy())
        options: dict[str, object] = {
            "hostname": self.host,
            "port": self.port,
            "username": FYRE_USER,
        }
        if SSH_KEY_PATH and Path(SSH_KEY_PATH).expanduser().is_file():
            options["key_filename"] = str(Path(SSH_KEY_PATH).expanduser())
        elif SSH_PASSWORD:
            options["password"] = SSH_PASSWORD
        else:
            raise ValueError("SSH_KEY_PATH or SSH_PASSWORD must be configured")

        try:
            client.connect(**options)
        except Exception:
            client.close()
            raise
        self._client = client

    def disconnect(self) -> None:
        """Close the cached SFTP and SSH connections."""
        if self._sftp is not None:
            self._sftp.close()
            self._sftp = None
        if self._client is not None:
            self._client.close()
            self._client = None

    def is_connected(self) -> bool:
        """Return whether the cached SSH transport is active."""
        if self._client is None:
            return False
        transport = self._client.get_transport()
        return transport is not None and transport.is_active()

    def _client_or_connect(self) -> paramiko.SSHClient:
        self.connect()
        if self._client is None:  # Defensive guard for static type checking.
            raise ConnectionError("SSH connection was not established")
        return self._client

    def _sftp_or_connect(self) -> paramiko.SFTPClient:
        self._client_or_connect()
        if self._sftp is None or self._sftp.get_channel().closed:
            self._sftp = self._client_or_connect().open_sftp()
        return self._sftp

    @classmethod
    def project_manifest(cls, project_dir: Path | None = None) -> dict[str, object]:
        """Return a deterministic digest for files managed by a deployment."""
        root = project_dir or Path(__file__).resolve().parent
        files: list[dict[str, str]] = []
        for local_path in sorted(root.rglob("*")):
            relative_path = local_path.relative_to(root)
            if cls._is_excluded(relative_path) or not local_path.is_file():
                continue
            files.append({
                "path": relative_path.as_posix(),
                "sha256": hashlib.sha256(local_path.read_bytes()).hexdigest(),
            })
        encoded = "\n".join(f"{item['sha256']}  {item['path']}" for item in files).encode("utf-8")
        return {"digest": hashlib.sha256(encoded).hexdigest(), "files": files}

    def copy_project(self, remote_dir: str = REMOTE_AGENT_DIR) -> None:
        """Copy project source to the VM while excluding local runtime artifacts."""
        project_dir = Path(__file__).resolve().parent
        for local_path in project_dir.rglob("*"):
            relative_path = local_path.relative_to(project_dir)
            if self._is_excluded(relative_path):
                continue
            remote_path = posixpath.join(remote_dir, *relative_path.parts)
            if local_path.is_dir():
                self.mkdir(remote_path)
            elif local_path.is_file():
                self.mkdir(posixpath.dirname(remote_path))
                self._sftp_or_connect().put(str(local_path), remote_path)

    @staticmethod
    def _is_excluded(relative_path: Path) -> bool:
        excluded = {
            ".env",
            ".git",
            ".venv",
            ".logs",
            "logs",
            "jobs",
            "job-env",
            "token-notifications",
            "pat-monitoring",
            ".pat-monitor.lock",
            ".pat-monitor.starting",
            ".github-pr-agent-release",
            ".github-pr-agent-source-manifest.json",
            ".github-pr-agent-deploying.json",
            ".github-pr-agent-deploy.lock",
            "__pycache__",
        }
        return any(part in excluded for part in relative_path.parts)

    def run(self, command: str, timeout: float | None = None) -> tuple[int, str, str]:
        """Run a command and return its exit status, stdout, and stderr."""
        _, stdout, stderr = self._client_or_connect().exec_command(command, timeout=timeout)
        if timeout is not None:
            stdout.channel.settimeout(timeout)
        try:
            exit_status = stdout.channel.recv_exit_status()
        except socket.timeout as error:
            stdout.channel.close()
            raise TimeoutError("Remote command timed out") from error
        return exit_status, stdout.read().decode(), stderr.read().decode()

    def run_background(self, command: str, log_path: str | None = None) -> int:
        """Start a command detached from SSH and return its bootstrap process ID."""
        output = f">> {shlex.quote(log_path)} 2>&1" if log_path else ">/dev/null 2>&1"
        status, stdout, stderr = self.run(f"nohup {command} {output} < /dev/null & echo $!")
        if status != 0:
            raise RuntimeError(stderr.strip() or "Unable to start remote command")
        try:
            return int(stdout.strip())
        except ValueError as error:
            raise RuntimeError("Remote command did not return a process ID") from error

    def download(self, remote_path: str, local_path: str | Path) -> None:
        """Download one remote file to a local path."""
        self._sftp_or_connect().get(remote_path, str(local_path))

    def upload(self, local_path: str | Path, remote_path: str) -> None:
        """Upload one local file, creating its remote parent directory."""
        self.mkdir(posixpath.dirname(remote_path))
        self._sftp_or_connect().put(str(local_path), remote_path)

    def write_file(self, remote_path: str, content: str, mode: int = 0o600) -> None:
        """Write a UTF-8 file on the VM with restrictive permissions."""
        self.mkdir(posixpath.dirname(remote_path))
        sftp = self._sftp_or_connect()
        with sftp.open(remote_path, "w") as remote_file:
            remote_file.write(content)
        sftp.chmod(remote_path, mode)

    def write_file_atomic(self, remote_path: str, content: str, mode: int = 0o600) -> None:
        """Atomically replace a small protected remote configuration file."""
        self.mkdir(posixpath.dirname(remote_path))
        temporary_path = f"{remote_path}.{uuid4().hex}.tmp"
        sftp = self._sftp_or_connect()
        try:
            with sftp.open(temporary_path, "w") as remote_file:
                remote_file.write(content)
            sftp.chmod(temporary_path, mode)
            sftp.rename(temporary_path, remote_path)
            sftp.chmod(remote_path, mode)
        except Exception:
            try:
                sftp.remove(temporary_path)
            except OSError:
                pass
            raise

    def write_file_exclusive(self, remote_path: str, content: str, mode: int = 0o600) -> bool:
        """Create a small remote file only if it does not already exist."""
        self.mkdir(posixpath.dirname(remote_path))
        try:
            with self._sftp_or_connect().open(remote_path, "x") as remote_file:
                remote_file.write(content)
            self._sftp_or_connect().chmod(remote_path, mode)
        except OSError:
            return False
        return True

    def remove_file(self, remote_path: str) -> None:
        """Remove one remote control file when present."""
        try:
            self._sftp_or_connect().remove(remote_path)
        except OSError:
            pass

    def file_sha256(self, remote_path: str) -> str:
        """Return a SHA-256 digest for a deployed source file."""
        digest = hashlib.sha256()
        with self._sftp_or_connect().open(remote_path, "rb") as remote_file:
            while chunk := remote_file.read(64 * 1024):
                digest.update(chunk)
        return digest.hexdigest()

    def exists(self, remote_path: str) -> bool:
        """Return whether a remote path exists."""
        try:
            self._sftp_or_connect().stat(remote_path)
        except OSError:
            return False
        return True

    def mkdir(self, remote_path: str) -> None:
        """Create a remote directory and all missing parent directories."""
        if not remote_path or remote_path == ".":
            return
        sftp = self._sftp_or_connect()
        current = "/" if remote_path.startswith("/") else ""
        for part in (item for item in remote_path.split("/") if item):
            current = posixpath.join(current, part)
            try:
                sftp.stat(current)
            except OSError:
                sftp.mkdir(current)

    def read_file(self, remote_path: str) -> str:
        """Read and decode a UTF-8 text file from the VM."""
        with self._sftp_or_connect().open(remote_path, "r") as remote_file:
            return remote_file.read().decode("utf-8")
