"""FastMCP orchestration server for remote Fyre PR watchers."""

from __future__ import annotations

import json
import re
import shlex
import threading
import time
from datetime import datetime, timezone
from pathlib import PurePosixPath
from typing import Any
from urllib.parse import urlparse
from uuid import uuid4

from fastmcp import FastMCP

from config import (
    ACTION_MODE,
    AUTO_MERGE,
    AUTO_UPDATE_BRANCH,
    FYRE_HOST,
    FYRE_HTTP_PROXY,
    FYRE_HTTPS_PROXY,
    FYRE_NO_PROXY,
    FYRE_REQUESTS_CA_BUNDLE,
    GITHUB_API_BASE,
    GITHUB_TOKEN,
    MONITOR_MODE,
    MAX_RETRY_INTERVAL,
    POLL_INTERVAL,
    POST_CONFLICT_COMMENTS,
    REMOTE_AGENT_DIR,
    REQUIRED_APPROVALS,
    SLACK_USER_EMAIL,
    SLACK_WEBHOOK_URL,
    TOKEN_EXPIRY_ALERT_HOURS,
    validate,
)
from github_client import GitHubClient
from pat_monitoring import PAT_MONITOR_INTERVAL_SECONDS, PATRegistrationStore
from ssh_manager import SSHManager


_VERSION = "0.1.9"
mcp = FastMCP("GitHub PR Agent", version=_VERSION)
_connection_lock = threading.RLock()
_ssh_manager: SSHManager | None = None
_DEPLOYMENT_VERSION_FILE = ".github-pr-agent-release"
_DEPLOYMENT_MANIFEST_FILE = ".github-pr-agent-source-manifest.json"
_DEPLOYMENT_IN_PROGRESS_FILE = ".github-pr-agent-deploying.json"
_DEPLOYMENT_LOCK_FILE = ".github-pr-agent-deploy.lock"
_DEPLOYMENT_LOCK_STALE_SECONDS = 300
_REMOTE_JOB_ENV_DIRECTORY = "job-env"
_REMOTE_PAT_MONITOR_DIRECTORY = "pat-monitoring"


def _manager() -> SSHManager:
    if _ssh_manager is None or not _ssh_manager.is_connected():
        raise ConnectionError("No active Fyre connection. Call connect_fyre first.")
    return _ssh_manager


def _safe_job_id(job_id: str) -> str:
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", job_id):
        raise ValueError("job_id may contain only letters, numbers, dots, underscores, and hyphens")
    return job_id


def _remote_path(*parts: str) -> str:
    return str(PurePosixPath(REMOTE_AGENT_DIR).joinpath(*parts))


def _remote_job_env_path(job_id: str) -> str:
    return _remote_path(_REMOTE_JOB_ENV_DIRECTORY, f"{_safe_job_id(job_id)}.env")


def _pat_host() -> str:
    return urlparse(GITHUB_API_BASE).hostname or GITHUB_API_BASE


def _pat_registration_id() -> str:
    if not SLACK_USER_EMAIL:
        raise ValueError("SLACK_USER_EMAIL must be configured for PAT monitoring")
    return PATRegistrationStore.registration_id(_pat_host(), SLACK_USER_EMAIL)


def _remote_pat_metadata_path(registration_id: str) -> str:
    return _remote_path(_REMOTE_PAT_MONITOR_DIRECTORY, "registrations", f"{registration_id}.json")


def _remote_pat_credentials_path(registration_id: str) -> str:
    return _remote_path(_REMOTE_PAT_MONITOR_DIRECTORY, "credentials", f"{registration_id}.json")


def _remote_pat_request_path() -> str:
    return _remote_path(_REMOTE_PAT_MONITOR_DIRECTORY, "requests", f"{uuid4().hex}.json")


def _pat_network_settings() -> dict[str, str | None]:
    return {
        "https_proxy": FYRE_HTTPS_PROXY,
        "http_proxy": FYRE_HTTP_PROXY,
        "no_proxy": FYRE_NO_PROXY,
        "ca_bundle": FYRE_REQUESTS_CA_BUNDLE,
    }


def _slack_configuration_status() -> str:
    """Return a safe status string without exposing optional Slack values."""
    if not SLACK_WEBHOOK_URL and not SLACK_USER_EMAIL:
        return "disabled"
    if not SLACK_WEBHOOK_URL or not SLACK_USER_EMAIL:
        return "disabled_incomplete_configuration"
    if not re.fullmatch(r"[^@\s]+@[^@\s]+", SLACK_USER_EMAIL):
        return "disabled_invalid_recipient_email"
    parsed = urlparse(SLACK_WEBHOOK_URL)
    if parsed.scheme != "https" or not parsed.netloc:
        return "disabled_invalid_webhook_url"
    return "enabled"


def _validate_pat(timeout: int = 10) -> tuple[str, str, str]:
    """Validate the configured PAT without returning its value."""
    if not GITHUB_TOKEN:
        raise ValueError("GITHUB_TOKEN must be configured for PAT monitoring")
    client = GitHubClient(timeout=timeout)
    account = client.get_authenticated_account()
    if not account:
        raise RuntimeError("GitHub did not return an authenticated account")
    expires_at = client.token_status.expires_at
    expires_text = expires_at.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M UTC") if expires_at else "Unknown"
    return account, client.github_host, expires_text


def _read_remote_json(manager: SSHManager, path: str) -> dict[str, Any] | None:
    if not manager.exists(path):
        return None
    try:
        value = json.loads(manager.read_file(path))
    except (OSError, json.JSONDecodeError):
        return None
    return value if isinstance(value, dict) else None


def _remaining_pat_lifetime(expires_at: object) -> str:
    """Render stored UTC expiry metadata without exposing credentials."""
    if not isinstance(expires_at, str) or expires_at == "Unknown":
        return "Unknown"
    try:
        parsed = datetime.strptime(expires_at, "%Y-%m-%d %H:%M UTC").replace(tzinfo=timezone.utc)
    except ValueError:
        return "Unknown"
    seconds = int((parsed - datetime.now(timezone.utc)).total_seconds())
    if seconds <= 0:
        return "Expired"
    hours, remainder = divmod(seconds, 3600)
    return f"{hours}h {remainder // 60}m"


def _ensure_pat_service(manager: SSHManager) -> dict[str, Any]:
    """Start one remote supervisor, returning only safe service state."""
    script = _remote_path("pat_monitor.sh")
    status, stdout, stderr = manager.run(
        " && ".join((_remote_command("chmod", "+x", script), _remote_command(script))), timeout=20
    )
    if status != 0:
        raise RuntimeError(stderr.strip() or "PAT monitoring service could not be started")
    try:
        pid = int(stdout.strip().splitlines()[-1])
    except (ValueError, IndexError):
        pid = None
    return {"status": "running" if pid else "started", "pid": pid}


def _prepare_pat_runtime(manager: SSHManager) -> None:
    """Create the remote virtual environment before an immediate check."""
    script = _remote_path("pat_monitor.sh")
    status, _, stderr = manager.run(
        " && ".join((_remote_command("chmod", "+x", script), _remote_command(script, "--prepare"))), timeout=30
    )
    if status != 0:
        raise RuntimeError(stderr.strip() or "PAT monitoring runtime could not be prepared")


def _register_pat(manager: SSHManager, explicit: bool) -> dict[str, Any]:
    """Validate and persist one caller-scoped remote registration."""
    if _slack_configuration_status() != "enabled":
        return {"status": "skipped", "reason": "Slack notifications are not configured"}
    registration_id = _pat_registration_id()
    metadata_path = _remote_pat_metadata_path(registration_id)
    existing = _read_remote_json(manager, metadata_path)
    if existing and existing.get("enabled") is False and not explicit:
        return {"status": "stopped", "reason": "PAT monitoring was explicitly stopped"}
    configuration_fingerprint = PATRegistrationStore.configuration_fingerprint(
        github_host=_pat_host(), api_base=GITHUB_API_BASE, token=GITHUB_TOKEN,
        recipient=SLACK_USER_EMAIL or "", webhook_url=SLACK_WEBHOOK_URL or "",
        threshold_hours=TOKEN_EXPIRY_ALERT_HOURS, network=_pat_network_settings(),
    )
    if existing and existing.get("enabled") and existing.get("configuration_fingerprint") == configuration_fingerprint:
        service = _ensure_pat_service(manager)
        return {
            "status": "already_active",
            "github_account": existing.get("account"),
            "github_host": existing.get("github_host"),
            "expires_at": existing.get("expires_at", "Unknown"),
            "warning_threshold_hours": existing.get("threshold_hours", TOKEN_EXPIRY_ALERT_HOURS),
            "poll_interval_seconds": PAT_MONITOR_INTERVAL_SECONDS,
            "service": service,
        }
    _prepare_pat_runtime(manager)
    validation_path = _remote_pat_request_path()
    validation_request = {
        "api_base": GITHUB_API_BASE, "token": GITHUB_TOKEN, "network": _pat_network_settings(),
    }
    manager.write_file_atomic(validation_path, json.dumps(validation_request) + "\n")
    try:
        status, stdout, stderr = manager.run(
            _remote_command(_remote_path(".venv", "bin", "python"), _remote_path("validate_pat_request.py"), "--request", validation_path), timeout=15
        )
    finally:
        manager.run(_remote_command("rm", "-f", validation_path))
    if status != 0:
        raise RuntimeError(stderr.strip() or "PAT monitoring remote validation failed")
    try:
        remote_validation = json.loads(stdout)
        account = str(remote_validation["account"])
        github_host = str(remote_validation["github_host"])
        expires_at = str(remote_validation["expires_at"])
    except (KeyError, TypeError, ValueError, json.JSONDecodeError) as error:
        raise RuntimeError("PAT monitoring remote validation response was invalid") from error
    if existing and existing.get("account") not in {None, account}:
        raise RuntimeError("PAT monitoring registration account conflict")
    request_path = _remote_pat_request_path()
    request = {
        "operation": "upsert", "github_host": github_host, "account": account,
        "api_base": GITHUB_API_BASE, "token": GITHUB_TOKEN, "recipient": SLACK_USER_EMAIL,
        "webhook_url": SLACK_WEBHOOK_URL, "threshold_hours": TOKEN_EXPIRY_ALERT_HOURS,
        "network": _pat_network_settings(),
    }
    manager.write_file_atomic(request_path, json.dumps(request) + "\n")
    try:
        status, stdout, stderr = manager.run(
            _remote_command(_remote_path(".venv", "bin", "python"), _remote_path("manage_pat_registration.py"), "--request", request_path), timeout=15
        )
    finally:
        manager.run(_remote_command("rm", "-f", request_path))
    if status != 0:
        raise RuntimeError(stderr.strip() or "PAT monitoring registration could not be stored")
    try:
        result = json.loads(stdout)
        operation = str(result["operation"])
        registration_id = str(result["registration_id"])
    except (KeyError, TypeError, ValueError, json.JSONDecodeError) as error:
        raise RuntimeError("PAT monitoring registration response was invalid") from error
    service = _ensure_pat_service(manager)
    return {
        "status": operation,
        "github_account": account,
        "github_host": github_host,
        "expires_at": expires_at,
        "warning_threshold_hours": TOKEN_EXPIRY_ALERT_HOURS,
        "poll_interval_seconds": PAT_MONITOR_INTERVAL_SECONDS,
        "service": service,
    }


def _remote_agent_directory() -> str:
    """Return the configured deployment directory after destructive-op checks."""
    remote_dir = PurePosixPath(REMOTE_AGENT_DIR)
    if (
        not remote_dir.is_absolute()
        or len(remote_dir.parts) < 3
        or ".." in remote_dir.parts
    ):
        raise ValueError("REMOTE_AGENT_DIR must be a specific absolute deployment directory")
    return str(remote_dir)


def _remote_command(*arguments: str) -> str:
    return " ".join(shlex.quote(argument) for argument in arguments)


def _parse_pull_request_url(pr_url: str) -> tuple[str, str, int]:
    """Parse a standard GitHub or GitHub Enterprise pull-request URL."""
    parsed = urlparse(pr_url)
    match = re.fullmatch(r"/([^/]+)/([^/]+)/pull/(\d+)/?", parsed.path)
    if parsed.scheme != "https" or not parsed.netloc or match is None:
        raise ValueError(
            "pr_url must be an HTTPS GitHub pull-request URL: "
            "https://HOST/OWNER/REPOSITORY/pull/NUMBER"
        )
    owner, repo, number = match.groups()
    return owner, repo, int(number)


def _watcher_dotenv() -> str:
    """Return remote watcher configuration without exposing it through logs."""
    if not GITHUB_TOKEN:
        raise ValueError("GITHUB_TOKEN must be configured before starting a watcher")
    # JSON string literals are valid quoted values in a dotenv file, including
    # tokens with spaces, quotes, or shell-significant characters.
    settings = (
        ("GITHUB_TOKEN", GITHUB_TOKEN),
        ("GITHUB_API_BASE", GITHUB_API_BASE),
        ("POLL_INTERVAL", str(POLL_INTERVAL)),
        ("REQUIRED_APPROVALS", str(REQUIRED_APPROVALS)),
        ("AUTO_UPDATE_BRANCH", str(AUTO_UPDATE_BRANCH).lower()),
        ("AUTO_MERGE", str(AUTO_MERGE).lower()),
        ("POST_CONFLICT_COMMENTS", str(POST_CONFLICT_COMMENTS).lower()),
        ("MONITOR_MODE", str(MONITOR_MODE).lower()),
        ("ACTION_MODE", ACTION_MODE),
        ("MAX_RETRY_INTERVAL", str(MAX_RETRY_INTERVAL)),
        ("HTTPS_PROXY", FYRE_HTTPS_PROXY),
        ("HTTP_PROXY", FYRE_HTTP_PROXY),
        ("NO_PROXY", FYRE_NO_PROXY),
        ("REQUESTS_CA_BUNDLE", FYRE_REQUESTS_CA_BUNDLE),
        ("SLACK_WEBHOOK_URL", SLACK_WEBHOOK_URL if _slack_configuration_status() == "enabled" else None),
        ("SLACK_USER_EMAIL", SLACK_USER_EMAIL if _slack_configuration_status() == "enabled" else None),
    )
    return "\n".join(
        f"{name}={json.dumps(value)}" for name, value in settings if value
    ) + "\n"


def _deployment_manifest() -> dict[str, object]:
    """Return the public source fingerprint expected on the remote deployment."""
    return SSHManager.project_manifest()


def _remote_source_matches(manager: SSHManager, manifest: dict[str, object]) -> bool:
    """Verify both deployment metadata and each managed remote source file."""
    marker_path = _remote_path(_DEPLOYMENT_VERSION_FILE)
    manifest_path = _remote_path(_DEPLOYMENT_MANIFEST_FILE)
    if manager.exists(_remote_path(_DEPLOYMENT_IN_PROGRESS_FILE)) or not manager.exists(marker_path):
        return False
    try:
        if manager.read_file(marker_path).strip() != _VERSION:
            return False
    except OSError:
        return False
    if _read_remote_json(manager, manifest_path) != manifest:
        return False
    files = manifest.get("files")
    if not isinstance(files, list):
        return False
    try:
        for entry in files:
            if not isinstance(entry, dict):
                return False
            path, digest = entry.get("path"), entry.get("sha256")
            if not isinstance(path, str) or not isinstance(digest, str):
                return False
            if manager.file_sha256(_remote_path(path)) != digest:
                return False
    except OSError:
        return False
    return True


def _deployment_lock_is_stale(manager: SSHManager, lock_path: str) -> bool:
    """Allow recovery after a crashed MCP process leaves a deployment lock."""
    lock = _read_remote_json(manager, lock_path)
    if lock is None:
        return False
    created_at = lock.get("created_at")
    if not isinstance(created_at, str):
        return True
    try:
        created = datetime.fromisoformat(created_at.replace("Z", "+00:00"))
    except ValueError:
        return True
    return (datetime.now(timezone.utc) - created).total_seconds() > _DEPLOYMENT_LOCK_STALE_SECONDS


def _acquire_deployment_lock(manager: SSHManager, manifest: dict[str, object]) -> bool:
    """Acquire a short remote lock, or report that another caller finished first."""
    lock_path = _remote_path(_DEPLOYMENT_LOCK_FILE)
    content = json.dumps({"version": _VERSION, "digest": manifest["digest"], "created_at": datetime.now(timezone.utc).isoformat()}) + "\n"
    for _ in range(20):
        if manager.write_file_exclusive(lock_path, content):
            return True
        if _remote_source_matches(manager, manifest):
            return False
        if _deployment_lock_is_stale(manager, lock_path):
            manager.remove_file(lock_path)
            continue
        time.sleep(0.1)
    raise RuntimeError("Another deployment is still in progress; retry the request shortly")


def _ensure_remote_source(manager: SSHManager) -> bool:
    """Install verified source without letting a marker certify an incomplete copy."""
    manifest = _deployment_manifest()
    if _remote_source_matches(manager, manifest):
        return False
    if not _acquire_deployment_lock(manager, manifest):
        return False
    in_progress_path = _remote_path(_DEPLOYMENT_IN_PROGRESS_FILE)
    try:
        if _remote_source_matches(manager, manifest):
            return False
        previous_manifest = _read_remote_json(manager, _remote_path(_DEPLOYMENT_MANIFEST_FILE))
        manager.write_file_atomic(
            in_progress_path,
            json.dumps({"version": _VERSION, "digest": manifest["digest"]}) + "\n",
        )
        manager.copy_project(_remote_agent_directory())
        previous_files = previous_manifest.get("files", []) if previous_manifest else []
        current_paths = {
            entry["path"] for entry in manifest["files"]
            if isinstance(entry, dict) and isinstance(entry.get("path"), str)
        }
        for entry in previous_files:
            if isinstance(entry, dict) and isinstance(entry.get("path"), str) and entry["path"] not in current_paths:
                manager.remove_file(_remote_path(entry["path"]))
        manager.write_file_atomic(_remote_path(_DEPLOYMENT_MANIFEST_FILE), json.dumps(manifest, sort_keys=True) + "\n")
        if not _remote_source_matches_after_copy(manager, manifest):
            raise RuntimeError("Remote source verification failed after copy")
        manager.write_file_atomic(_remote_path(_DEPLOYMENT_VERSION_FILE), f"{_VERSION}\n")
        manager.remove_file(in_progress_path)
        return True
    finally:
        manager.remove_file(_remote_path(_DEPLOYMENT_LOCK_FILE))


def _remote_source_matches_after_copy(manager: SSHManager, manifest: dict[str, object]) -> bool:
    """Verify source while the in-progress marker intentionally remains present."""
    files = manifest.get("files")
    if not isinstance(files, list):
        return False
    try:
        for entry in files:
            if not isinstance(entry, dict):
                return False
            path, digest = entry.get("path"), entry.get("sha256")
            if not isinstance(path, str) or not isinstance(digest, str):
                return False
            if manager.file_sha256(_remote_path(path)) != digest:
                return False
    except OSError:
        return False
    return True


def _remove_remote_deployment(manager: SSHManager) -> None:
    """Stop existing watchers and remove the complete remote deployment."""
    remote_dir = _remote_agent_directory()
    cleanup_script = _remote_path("cleanup.sh")
    if manager.exists(cleanup_script):
        status, _, stderr = manager.run(_remote_command(cleanup_script))
        if status != 0:
            raise RuntimeError(stderr.strip() or "Unable to stop remote watchers")
    status, _, stderr = manager.run(_remote_command("rm", "-rf", remote_dir))
    if status != 0:
        raise RuntimeError(stderr.strip() or "Unable to remove remote watcher deployment")


def _resolve_host(host: str | None) -> str:
    """Prefer an explicit host, then the configured Fyre VM host."""
    resolved_host = host.strip() if isinstance(host, str) and host.strip() else FYRE_HOST
    if not resolved_host:
        raise ValueError("Set FYRE_HOST in MCP configuration or provide a host to this tool")
    return resolved_host


def _connect(host: str | None, port: int) -> dict[str, Any]:
    """Connect to Fyre while holding the shared-session lock."""
    global _ssh_manager
    resolved_host = _resolve_host(host)
    with _connection_lock:
        if _ssh_manager is not None and (
            _ssh_manager.host != resolved_host or _ssh_manager.port != port
        ):
            _ssh_manager.disconnect()
            _ssh_manager = None
        if _ssh_manager is None:
            _ssh_manager = SSHManager(resolved_host, port)
        _ssh_manager.connect()
        return {"connected": True, "host": resolved_host, "port": port}


@mcp.tool
def connect_fyre(host: str | None = None, port: int = 22) -> dict[str, Any]:
    """Connect to the configured Fyre VM, or an explicitly supplied host."""
    return _connect(host, port)


@mcp.tool
def disconnect_fyre() -> dict[str, bool]:
    """Close the retained Fyre SSH session."""
    global _ssh_manager
    with _connection_lock:
        if _ssh_manager is not None:
            _ssh_manager.disconnect()
            _ssh_manager = None
    return {"disconnected": True}


@mcp.tool
def current_fyre() -> dict[str, Any]:
    """Return the currently connected Fyre VM, if any."""
    with _connection_lock:
        if _ssh_manager is None:
            return {"connected": False, "host": None, "port": None}
        return {
            "connected": _ssh_manager.is_connected(),
            "host": _ssh_manager.host,
            "port": _ssh_manager.port,
        }


def _start_watch(
    owner: str,
    repo: str,
    pr_number: int,
    job_id: str | None = None,
    host: str | None = None,
) -> dict[str, Any]:
    """Copy current source to Fyre and start an additional remote watcher."""
    preflight = _preflight(owner, repo, pr_number, host, 22)
    if not preflight["ready"]:
        raise RuntimeError("Preflight failed: " + "; ".join(preflight["errors"]))
    with _connection_lock:
        manager = _manager()
        existing = _find_running_watch(manager, owner, repo, pr_number)
        if existing is not None:
            return {
                "job_id": existing["job_id"],
                "status": "already_running",
                "source_copied": False,
                "preflight": preflight,
            }
        manager.connect()
        resolved_job_id = _safe_job_id(
            job_id or f"{owner}-{repo}-{pr_number}-{uuid4().hex[:8]}".replace("/", "-")
        )
        # Preserve other jobs, logs, and the shared virtual environment. Source
        # refreshes only when the published release version changes.
        source_copied = _ensure_remote_source(manager)
        # Keep credentials out of remote command lines and process listings.
        # Each watcher receives an isolated file so shared VMs cannot overwrite
        # another job's GitHub, proxy, or Slack configuration.
        manager.mkdir(_remote_path(_REMOTE_JOB_ENV_DIRECTORY))
        job_env_path = _remote_job_env_path(resolved_job_id)
        manager.write_file(job_env_path, _watcher_dotenv())
        manager.mkdir(_remote_path("logs"))
        setup_command = " && ".join(
            (
                _remote_command("chmod", "+x", _remote_path("watch.sh")),
                _remote_command("chmod", "+x", _remote_path("stop.sh"), _remote_path("cleanup.sh")),
            )
        )
        status, _, stderr = manager.run(setup_command)
        if status != 0:
            raise RuntimeError(stderr.strip() or "Unable to prepare remote watcher")
        bootstrap_pid = manager.run_background(
            _remote_command(
                _remote_path("watch.sh"), owner, repo, str(pr_number), resolved_job_id, job_env_path
            ),
            _remote_path("logs", f"{resolved_job_id}.bootstrap.log"),
        )
        return {
            "job_id": resolved_job_id,
            "bootstrap_pid": bootstrap_pid,
            "status": "starting",
            "source_copied": source_copied,
            "deployment_version": _VERSION,
            "slack_notifications": _slack_configuration_status(),
            "preflight": preflight,
        }


def _find_running_watch(
    manager: SSHManager, owner: str, repo: str, pr_number: int
) -> dict[str, Any] | None:
    """Find an active job for the same PR to prevent duplicate watchers."""
    jobs_dir = _remote_path("jobs")
    status, stdout, _ = manager.run(
        _remote_command("find", jobs_dir, "-maxdepth", "1", "-type", "f", "-name", "*.json")
    )
    if status != 0:
        return None
    for job_path in stdout.splitlines():
        try:
            job = json.loads(manager.read_file(job_path))
            data = job.get("data") if isinstance(job, dict) else None
            if not isinstance(data, dict) or (
                data.get("owner"), data.get("repo"), data.get("pr_number")
            ) != (owner, repo, pr_number):
                continue
            job_id = job.get("job_id")
            if not isinstance(job_id, str):
                continue
            pid_path = _remote_path("logs", f"{_safe_job_id(job_id)}.pid")
            if not manager.exists(pid_path):
                continue
            pid = manager.read_file(pid_path).strip()
            running, _, _ = manager.run(_remote_command("kill", "-0", pid))
            if running == 0:
                return {"job_id": job_id, "pid": int(pid)}
        except (OSError, ValueError, json.JSONDecodeError):
            continue
    return None


@mcp.tool
def watch_pr(
    owner: str,
    repo: str,
    pr_number: int,
    job_id: str | None = None,
    host: str | None = None,
) -> dict[str, Any]:
    """Watch one PR; uses FYRE_HOST unless an explicit host is supplied."""
    return _start_watch(owner, repo, pr_number, job_id, host)


@mcp.tool
def watch_pr_url(
    pr_url: str, job_id: str | None = None, host: str | None = None
) -> dict[str, Any]:
    """Parse a GitHub PR URL and start its watcher on the configured Fyre VM."""
    owner, repo, pr_number = _parse_pull_request_url(pr_url)
    return _start_watch(owner, repo, pr_number, job_id, host)


@mcp.tool
def watch_pat() -> dict[str, Any]:
    """Start, resume, or update independent monitoring for the configured PAT."""
    with _connection_lock:
        manager = _manager()
        manager.connect()
        _ensure_remote_source(manager)
        try:
            return _register_pat(manager, explicit=True)
        except Exception as error:
            return {"status": "unavailable", "reason": type(error).__name__}


@mcp.tool
def pat_status() -> dict[str, Any]:
    """Return sanitized status for the caller's independent PAT registration."""
    with _connection_lock:
        manager = _manager()
        manager.connect()
        if _slack_configuration_status() != "enabled":
            return {"status": "not_configured", "reason": "Slack notifications are not configured"}
        registration_id = _pat_registration_id()
        metadata = _read_remote_json(manager, _remote_pat_metadata_path(registration_id))
        if metadata is None:
            return {"status": "not_registered"}
        service_pid_path = _remote_path("logs", "pat-monitor-supervisor.pid")
        service_healthy = False
        if manager.exists(service_pid_path):
            try:
                pid = manager.read_file(service_pid_path).strip()
                service_healthy = bool(pid) and manager.run(_remote_command("kill", "-0", pid))[0] == 0
            except OSError:
                pass
        safe_keys = (
            "account", "github_host", "enabled", "threshold_hours", "last_status",
            "expires_at", "last_check_at", "last_successful_validation_at", "updated_at",
            "next_check_at", "expiration_warning_attempted", "expired_or_invalid_notification_attempted",
        )
        return {
            "status": "active" if metadata.get("enabled") else "stopped",
            **{key: metadata.get(key) for key in safe_keys},
            "time_remaining": _remaining_pat_lifetime(metadata.get("expires_at")),
            "poll_interval_seconds": PAT_MONITOR_INTERVAL_SECONDS,
            "service_healthy": service_healthy,
        }


@mcp.tool
def stop_pat_watch() -> dict[str, Any]:
    """Persistently stop only the caller's PAT monitoring registration."""
    with _connection_lock:
        manager = _manager()
        manager.connect()
        registration_id = _pat_registration_id()
        metadata_path = _remote_pat_metadata_path(registration_id)
        metadata = _read_remote_json(manager, metadata_path)
        if metadata is None:
            return {"status": "not_registered"}
        current_fingerprint = PATRegistrationStore.token_fingerprint(GITHUB_TOKEN or "", _pat_host())
        account: str | None = None
        if metadata.get("token_fingerprint") != current_fingerprint:
            try:
                account, _, _ = _validate_pat()
            except Exception:
                return {"status": "conflict", "reason": "configured PAT does not match registration"}
            if metadata.get("account") != account:
                return {"status": "conflict", "reason": "configured account does not match registration"}
        request_path = _remote_pat_request_path()
        _prepare_pat_runtime(manager)
        manager.write_file_atomic(request_path, json.dumps({
            "operation": "stop", "registration_id": registration_id, "token": GITHUB_TOKEN,
            "github_host": _pat_host(), "account": account,
        }) + "\n")
        try:
            status, stdout, stderr = manager.run(
                _remote_command(_remote_path(".venv", "bin", "python"), _remote_path("manage_pat_registration.py"), "--request", request_path)
            )
        finally:
            manager.run(_remote_command("rm", "-f", request_path))
        if status != 0:
            raise RuntimeError(stderr.strip() or "PAT monitoring registration could not be stopped")
        try:
            stopped = bool(json.loads(stdout).get("stopped"))
        except (ValueError, json.JSONDecodeError):
            raise RuntimeError("PAT monitoring stop response was invalid") from None
        return {"status": "stopped" if stopped else "already_stopped"}


def _preflight(
    owner: str, repo: str, pr_number: int, host: str | None, port: int
) -> dict[str, Any]:
    """Check PR readability, SSH access, and deployment access without starting a watcher."""
    errors = validate()
    checks: dict[str, Any] = {}
    try:
        snapshot = GitHubClient().build_snapshot(owner, repo, pr_number)
        pr = snapshot.get("pr") if isinstance(snapshot, dict) else {}
        merge_gate = snapshot.get("merge_gate") if isinstance(snapshot, dict) else {}
        checks["github"] = {
            "ok": True,
            "pr_title": pr.get("title") if isinstance(pr, dict) else None,
            "pr_state": pr.get("state") if isinstance(pr, dict) else None,
            "merge_state": merge_gate.get("mergeStateStatus")
            if isinstance(merge_gate, dict)
            else None,
        }
    except Exception as error:
        checks["github"] = {"ok": False, "error": str(error)}
        errors.append(f"GitHub PR access: {error}")
    try:
        connection = _connect(host, port)
        manager = _manager()
        parent_dir = str(PurePosixPath(_remote_agent_directory()).parent)
        status, _, stderr = manager.run(_remote_command("test", "-w", parent_dir))
        if status != 0:
            raise RuntimeError(stderr.strip() or f"Remote parent directory is not writable: {parent_dir}")
        checks["fyre"] = {"ok": True, **connection, "deployment_parent": parent_dir}
    except Exception as error:
        checks["fyre"] = {"ok": False, "error": str(error)}
        errors.append(f"Fyre access: {error}")
    return {
        "ready": not errors,
        "repository": f"{owner}/{repo}",
        "pr_number": pr_number,
        "checks": checks,
        "errors": errors,
        "note": "GitHub branch protection remains authoritative for branch updates and merges.",
    }


@mcp.tool
def preflight_pr(
    pr_url: str, host: str | None = None, port: int = 22
) -> dict[str, Any]:
    """Check PR readability, SSH access, and remote deployment access without starting a watcher."""
    owner, repo, pr_number = _parse_pull_request_url(pr_url)
    return _preflight(owner, repo, pr_number, host, port)


def _watch_status_details(job_id: str) -> dict[str, Any]:
    """Return process and saved-job details for one remote watcher."""
    with _connection_lock:
        manager = _manager()
        safe_job_id = _safe_job_id(job_id)
        pid_path = _remote_path("logs", f"{safe_job_id}.pid")
        job_path = _remote_path("jobs", f"{safe_job_id}.json")
        pid: int | None = None
        if manager.exists(pid_path):
            pid = int(manager.read_file(pid_path).strip())
        running = False
        if pid is not None:
            running, _, _ = manager.run(_remote_command("kill", "-0", str(pid)))
            running = running == 0
        job: dict[str, Any] | None = None
        if manager.exists(job_path):
            job = json.loads(manager.read_file(job_path))
        return {"job_id": safe_job_id, "pid": pid, "running": running, "job": job}


@mcp.tool
def watch_status(job_id: str) -> dict[str, Any]:
    """Return raw process and saved-job status for one remote watcher."""
    return _watch_status_details(job_id)


@mcp.tool
def watch_summary(job_id: str) -> dict[str, Any]:
    """Return a concise, developer-friendly status summary for one watcher."""
    details = _watch_status_details(job_id)
    job = details.get("job")
    job = job if isinstance(job, dict) else {}
    data = job.get("data")
    data = data if isinstance(data, dict) else {}
    snapshot = job.get("last_state")
    snapshot = snapshot if isinstance(snapshot, dict) else {}
    pr = snapshot.get("pr")
    pr = pr if isinstance(pr, dict) else {}
    head = pr.get("head")
    head = head if isinstance(head, dict) else {}
    base = pr.get("base")
    base = base if isinstance(base, dict) else {}
    merge_gate = snapshot.get("merge_gate")
    merge_gate = merge_gate if isinstance(merge_gate, dict) else {}
    combined_status = snapshot.get("combined_status")
    combined_status = combined_status if isinstance(combined_status, dict) else {}
    merge_state = merge_gate.get("mergeStateStatus")
    merge_state_description = (
        "Mergeable; repository pre-receive hooks will run during merge."
        if merge_state == "HAS_HOOKS"
        else None
    )
    status = str(job.get("status", "unknown"))
    if status == "completed":
        next_step = "Watcher completed; no further polling is needed."
        watchdog_state = "completed"
    elif details["running"]:
        next_step = "Watcher is monitoring the PR and will take the next allowed action."
        watchdog_state = "healthy"
    elif status == "started":
        next_step = "Watcher stopped unexpectedly; inspect logs before starting it again."
        watchdog_state = "unexpectedly_stopped"
    else:
        next_step = "Watcher is not running; inspect bootstrap or poll logs."
        watchdog_state = "stopped"
    return {
        "job_id": details["job_id"],
        "status": status,
        "running": details["running"],
        "repository": f"{data.get('owner')}/{data.get('repo')}"
        if data.get("owner") and data.get("repo")
        else None,
        "pr_number": data.get("pr_number"),
        "title": pr.get("title"),
        "pr_state": pr.get("state"),
        "branch": {
            "head": head.get("ref"),
            "base": base.get("ref"),
        },
        "github_merge_state": merge_gate.get("mergeStateStatus"),
        "merge_state_description": merge_state_description,
        "ci_state": combined_status.get("state"),
        "last_checked_at": job.get("last_checked_at"),
        "last_action": job.get("last_action"),
        "last_error": job.get("last_error"),
        "timeline": job.get("timeline", [])[-10:],
        "completion_reason": data.get("completion_reason"),
        "watchdog_state": watchdog_state,
        "next_step": next_step,
    }


@mcp.tool
def list_watch_jobs() -> dict[str, list[dict[str, Any]]]:
    """List all JSON jobs created by remote watchers."""
    with _connection_lock:
        manager = _manager()
        jobs_dir = _remote_path("jobs")
        status, stdout, stderr = manager.run(
            _remote_command("find", jobs_dir, "-maxdepth", "1", "-type", "f", "-name", "*.json")
        )
        if status != 0:
            raise RuntimeError(stderr.strip() or "Unable to list remote watch jobs")
        jobs = [json.loads(manager.read_file(path)) for path in stdout.splitlines() if path]
        return {"jobs": jobs}


@mcp.tool
def stop_watch(job_id: str) -> dict[str, Any]:
    """Stop one watcher process on the connected Fyre VM."""
    with _connection_lock:
        manager = _manager()
        safe_job_id = _safe_job_id(job_id)
        status, stdout, stderr = manager.run(
            _remote_command(_remote_path("stop.sh"), safe_job_id)
        )
        if status != 0:
            raise RuntimeError(stderr.strip() or f"Unable to stop watcher {safe_job_id}")
        return {"job_id": safe_job_id, "stopped": True, "output": stdout.strip()}


@mcp.tool
def cleanup_agent() -> dict[str, bool | str]:
    """Stop all remote watchers and remove the remote deployment on Fyre."""
    with _connection_lock:
        manager = _manager()
        try:
            _remove_remote_deployment(manager)
        except RuntimeError as error:
            if "Active PAT monitoring registrations exist" in str(error):
                return {"cleaned": False, "reason": "stop PAT monitoring registrations before cleanup"}
            raise
        return {"cleaned": True}


@mcp.tool
def tail_logs(job_id: str | None = None, lines: int = 100) -> dict[str, str | int]:
    """Read the latest watcher log for a job or the comment notification log."""
    if lines < 1:
        raise ValueError("lines must be at least 1")
    with _connection_lock:
        manager = _manager()
        if job_id is None:
            log_path = _remote_path("logs", "comment_notifications.log")
        else:
            safe_job_id = _safe_job_id(job_id)
            poll_log_path = _remote_path("logs", f"{safe_job_id}.poll.log")
            watcher_log_path = _remote_path("logs", f"{safe_job_id}.watcher.log")
            bootstrap_log_path = _remote_path("logs", f"{safe_job_id}.bootstrap.log")
            if manager.exists(poll_log_path):
                log_path = poll_log_path
            elif manager.exists(watcher_log_path):
                log_path = watcher_log_path
            else:
                log_path = bootstrap_log_path
        status, stdout, stderr = manager.run(_remote_command("tail", "-n", str(lines), log_path))
        if status != 0:
            raise RuntimeError(stderr.strip() or "Unable to read remote logs")
        return {"log_path": log_path, "lines": lines, "content": stdout}


@mcp.tool
def health() -> dict[str, Any]:
    """Report local configuration gaps and the current SSH connection state."""
    with _connection_lock:
        connected = _ssh_manager is not None and _ssh_manager.is_connected()
    missing = validate()
    return {"healthy": connected and not missing, "connected": connected, "missing_configuration": missing}


@mcp.tool
def version() -> dict[str, str]:
    """Return the MCP server name and version."""
    return {"name": "github-pr-agent", "version": _VERSION}


if __name__ == "__main__":
    # Docker MCP clients communicate over standard input/output. Be explicit so
    # future FastMCP releases cannot change the container's transport default.
    mcp.run(transport="stdio")
