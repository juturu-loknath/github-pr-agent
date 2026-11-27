"""FastMCP orchestration server for remote Fyre PR watchers."""

from __future__ import annotations

import json
import re
import shlex
import threading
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
    validate,
)
from github_client import GitHubClient
from ssh_manager import SSHManager


mcp = FastMCP("GitHub PR Agent")
_connection_lock = threading.RLock()
_ssh_manager: SSHManager | None = None
_VERSION = "0.1.7"
_DEPLOYMENT_VERSION_FILE = ".github-pr-agent-release"
_REMOTE_JOB_ENV_DIRECTORY = "job-env"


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


def _ensure_remote_source(manager: SSHManager) -> bool:
    """Copy source only when the Fyre deployment is not this release version."""
    marker_path = _remote_path(_DEPLOYMENT_VERSION_FILE)
    deployed_version: str | None = None
    if manager.exists(marker_path):
        try:
            deployed_version = manager.read_file(marker_path).strip()
        except OSError:
            deployed_version = None
    if deployed_version == _VERSION:
        return False
    manager.copy_project(_remote_agent_directory())
    manager.write_file(marker_path, f"{_VERSION}\n")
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
def cleanup_agent() -> dict[str, bool]:
    """Stop all remote watchers and remove the remote deployment on Fyre."""
    with _connection_lock:
        manager = _manager()
        _remove_remote_deployment(manager)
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
    mcp.run()
