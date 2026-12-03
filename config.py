"""Central configuration for the GitHub PR agent.

Configuration priority is environment variables, then an optional .env file,
then the documented defaults below. Other modules must import settings here
instead of reading os.environ directly.
"""

import os
from pathlib import Path

from dotenv import load_dotenv


# Project paths. JOB_DIR and LOG_DIR are created when this module is imported.
PROJECT_DIR = Path(__file__).resolve().parent
JOB_DIR = PROJECT_DIR / "jobs"
LOG_DIR = PROJECT_DIR / "logs"
COMMENT_LOG = LOG_DIR / "comments.log"

# A remote watcher can receive an isolated per-job configuration file. Local
# MCP execution keeps the original project-local .env behavior.
ENV_FILE = Path(os.environ.get("GITHUB_PR_AGENT_ENV_FILE", PROJECT_DIR / ".env"))
load_dotenv(ENV_FILE, override=False)


def _value(name: str, default: str | None = None) -> str | None:
    """Return a trimmed environment value, or the supplied default."""
    value = os.environ.get(name)
    return value.strip() if value and value.strip() else default


def _integer(name: str, default: int) -> int:
    """Read a positive integer setting, falling back to its default when invalid."""
    value = _value(name)
    try:
        return int(value) if value and int(value) > 0 else default
    except ValueError:
        return default


def _bounded_integer(name: str, default: int, minimum: int, maximum: int) -> int:
    """Read a bounded integer, falling back to the documented default."""
    value = _value(name)
    try:
        parsed = int(value) if value is not None else default
    except ValueError:
        return default
    return parsed if minimum <= parsed <= maximum else default


def _nonnegative_integer(name: str, default: int) -> int:
    """Read a non-negative integer, preserving an explicit zero value."""
    value = _value(name)
    try:
        return int(value) if value is not None and int(value) >= 0 else default
    except ValueError:
        return default


def _choice(name: str, choices: set[str], default: str) -> str:
    """Read a normalized named mode, falling back when it is unsupported."""
    value = _value(name)
    return value.lower() if value and value.lower() in choices else default


def _boolean(name: str, default: bool) -> bool:
    """Read a boolean setting, falling back to its default when invalid."""
    value = _value(name)
    if value is None:
        return default
    if value.lower() in {"1", "true", "yes", "on"}:
        return True
    if value.lower() in {"0", "false", "no", "off"}:
        return False
    return default


# GitHub token used to authenticate API requests. Required.
GITHUB_TOKEN = _value("GITHUB_TOKEN")
# GitHub REST API URL; set this for GitHub Enterprise. Defaults to github.com.
GITHUB_API_BASE = _value("GITHUB_API_BASE", "https://api.github.com")
# Optional network settings forwarded only to the remote Fyre watcher. They do
# not configure HTTP clients used by this local MCP process.
FYRE_HTTPS_PROXY = _value("FYRE_HTTPS_PROXY")
FYRE_HTTP_PROXY = _value("FYRE_HTTP_PROXY")
FYRE_NO_PROXY = _value("FYRE_NO_PROXY")
FYRE_REQUESTS_CA_BUNDLE = _value("FYRE_REQUESTS_CA_BUNDLE")
# Optional Slack workflow delivery. These values are intentionally used only by
# the remote watcher and are never returned from MCP tools or written to job JSON.
SLACK_WEBHOOK_URL = _value("SLACK_WEBHOOK_URL")
SLACK_USER_EMAIL = _value("SLACK_USER_EMAIL")
# Number of approving reviews required before automation may update or merge a
# PR. Teams with a different policy can override this in their MCP config.
REQUIRED_APPROVALS = _nonnegative_integer("REQUIRED_APPROVALS", 2)

# Seconds between watcher polling cycles. One minute keeps automatic branch
# updates and merges responsive while remaining practical for normal team use.
POLL_INTERVAL = _integer("POLL_INTERVAL", 60)
# Automatically bring a watched branch up to date and squash-merge it once
# GitHub reports the PR as clean. These are intentionally explicit settings.
AUTO_UPDATE_BRANCH = _boolean("AUTO_UPDATE_BRANCH", True)
AUTO_MERGE = _boolean("AUTO_MERGE", True)
POST_CONFLICT_COMMENTS = _boolean("POST_CONFLICT_COMMENTS", True)
# Enable detailed per-poll PR diagnostics and local notification previews.
# Automation continues to poll and act when this is false.
MONITOR_MODE = _boolean("MONITOR_MODE", False)
# dry_run records actions without changing GitHub; update_only may update a
# behind branch but never merges; auto performs both allowed actions.
ACTION_MODE = _choice("ACTION_MODE", {"dry_run", "update_only", "auto"}, "auto")
# Cap exponential retry delay after temporary polling failures.
MAX_RETRY_INTERVAL = _integer("MAX_RETRY_INTERVAL", 900)
# Optional PAT warning threshold. Keep the standard MCP configuration simple;
# registrations persist the effective value when PAT monitoring is enabled.
TOKEN_EXPIRY_ALERT_HOURS = _bounded_integer("TOKEN_EXPIRY_ALERT_HOURS", 24, 1, 720)

# Username for SSH access to the remote Fyre VM. Fyre deployments use root
# unless a caller explicitly supplies a different account.
FYRE_USER = _value("FYRE_USER", "root")
# Default Fyre VM host. Optional because a tool call may explicitly select a
# different VM; set this to avoid supplying the host in every request.
FYRE_HOST = _value("FYRE_HOST")
# Local private-key path for SSH authentication; preferred when the file exists.
SSH_KEY_PATH = _value("SSH_KEY_PATH")
# SSH password fallback when an SSH private key is unavailable. Optional.
SSH_PASSWORD = _value("SSH_PASSWORD")
# Absolute directory where the remote watcher runs on the Fyre VM.
REMOTE_AGENT_DIR = _value("REMOTE_AGENT_DIR", "/root/github-pr-agent")


def initialize_directories() -> None:
    """Create local runtime directories used for jobs and logs."""
    JOB_DIR.mkdir(parents=True, exist_ok=True)
    LOG_DIR.mkdir(parents=True, exist_ok=True)


def ssh_key_exists() -> bool:
    """Return whether the configured SSH key path currently exists."""
    return bool(SSH_KEY_PATH and Path(SSH_KEY_PATH).expanduser().is_file())


def validate() -> list[str]:
    """Return missing required configuration names without exiting the app."""
    missing: list[str] = []
    if not GITHUB_TOKEN:
        missing.append("GITHUB_TOKEN")
    if not ssh_key_exists() and not SSH_PASSWORD:
        missing.append("SSH_KEY_PATH or SSH_PASSWORD")
    return missing


initialize_directories()
