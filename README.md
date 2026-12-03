# GitHub PR Agent

GitHub PR Agent is an MCP server that starts lightweight pull-request watchers
on a Fyre VM. It monitors pull requests through the configured GitHub API and
can request a branch update, squash-merge an eligible pull request, or post one
deduplicated comment when a merge conflict needs human attention.

The next release image is `ghcr.io/juturu-loknath/github-pr-agent:0.1.9`.

## Features

- Watches multiple pull requests concurrently on the same Fyre VM.
- Reuses an active watcher for the same pull request instead of starting a duplicate.
- Supports GitHub.com and GitHub Enterprise through `GITHUB_API_BASE`.
- Keeps each developer's GitHub token and SSH private key outside the image.
- Provides preflight checks and watcher-status tools.
- Optionally runs one shared remote PAT-monitoring service, with independent
  registrations for developers sharing a VM.

## Prerequisites

- Docker Desktop or a compatible container runtime.
- Access to the GitHub API and the repositories to be watched.
- A GitHub token with the repository permissions required for the actions you enable.
- An SSH private key authorized for a Fyre VM account, plus the VM host.

## Setup

1. Copy [mcp.example.json](mcp.example.json) into your MCP client configuration
   and replace its placeholders. Keep a personal configuration in `mcp.json`;
   it is intentionally ignored by Git.
2. Set `GITHUB_API_BASE` to `https://api.github.com` for GitHub.com, or to your
   GitHub Enterprise REST endpoint, for example
   `https://GITHUB_ENTERPRISE_HOST/api/v3`.
3. Set `FYRE_HOST` to your authorized VM hostname or IP address.
4. Mount your own SSH private key read-only. Both RSA (`id_rsa`) and Ed25519
   (`id_ed25519`) keys are supported; never put key contents in configuration.

## MCP configuration

Add this server under `mcpServers` in your MCP client configuration. Replace
the placeholder username and key filename with your local macOS account and
private-key filename.

```json
{
  "mcpServers": {
    "github-pr-agent": {
      "command": "docker",
      "args": [
        "run", "--rm", "-i",
        "--mount", "type=bind,src=/Users/YOUR_MAC_USERNAME/.ssh/id_ed25519,dst=/run/secrets/fyre_ssh_key,readonly",
        "-e", "GITHUB_TOKEN",
        "-e", "GITHUB_API_BASE",
        "-e", "FYRE_HOST",
        "-e", "REQUIRED_APPROVALS",
        "-e", "FYRE_HTTPS_PROXY",
        "-e", "FYRE_HTTP_PROXY",
        "-e", "FYRE_NO_PROXY",
        "-e", "FYRE_REQUESTS_CA_BUNDLE",
        "-e", "SLACK_WEBHOOK_URL",
        "-e", "SLACK_USER_EMAIL",
        "-e", "SSH_KEY_PATH=/run/secrets/fyre_ssh_key",
        "ghcr.io/juturu-loknath/github-pr-agent:0.1.9"
      ],
      "env": {
        "GITHUB_TOKEN": "REPLACE_WITH_YOUR_GITHUB_TOKEN",
        "GITHUB_API_BASE": "https://GITHUB_ENTERPRISE_HOST/api/v3",
        "FYRE_HOST": "YOUR_FYRE_HOST",
        "REQUIRED_APPROVALS": "2",
        "FYRE_HTTPS_PROXY": "",
        "FYRE_HTTP_PROXY": "",
        "FYRE_NO_PROXY": "",
        "FYRE_REQUESTS_CA_BUNDLE": "",
        "SLACK_WEBHOOK_URL": "",
        "SLACK_USER_EMAIL": ""
      }
    }
  }
}
```

For the complete ready-to-copy configuration, including the supported
`alwaysAllow` tools, see [mcp.example.json](mcp.example.json).

### Optional Fyre proxy and CA settings

If the selected Fyre VM requires an outbound proxy or a custom CA bundle, set
any of these optional MCP settings: `FYRE_HTTPS_PROXY`, `FYRE_HTTP_PROXY`,
`FYRE_NO_PROXY`, and `FYRE_REQUESTS_CA_BUNDLE`. On every watcher start, they
are written only to the remote watcher's `.env` as `HTTPS_PROXY`,
`HTTP_PROXY`, `NO_PROXY`, and `REQUESTS_CA_BUNDLE`. They do not configure this
local MCP container. Leave them unset for direct network access.

### Optional Slack notifications

Set both `SLACK_WEBHOOK_URL` and `SLACK_USER_EMAIL` to enable personal Slack
workflow notifications. The supported events are:

- 👀 PR Monitoring Started
- ⚠️ Merge Conflict Detected
- 🎉 PR Successfully Merged
- ⏳ GitHub PAT Expiring Soon
- 🚨 GitHub PAT Expired or Invalid

GitHub PAT monitoring uses GitHub's optional authenticated-response expiration
header. It is independent of PR monitoring: starting a PR watcher never
initializes, validates, starts, stops, or otherwise controls PAT monitoring.
Ask the MCP client to “monitor my GitHub PAT,” “show my PAT monitoring status,”
or “stop monitoring my PAT.” The `watch_pat`, `pat_status`, and
`stop_pat_watch` tools respectively start or update, inspect, and persistently
stop only the caller's registration.

One detached remote service polls enabled registrations every 15 minutes, so
monitoring continues with zero PR watchers and after the MCP client closes.
It performs an immediate authenticated validation when a registration is made,
uses bounded backoff for transport and rate-limit failures, and resumes saved
registrations after service restart. It cannot guarantee VM-reboot recovery
without VM-level service management; a later `watch_pat` safely starts it
again. Existing watcher credentials are never altered by PAT
rotation—restart affected watchers yourself after updating private MCP
configuration.

### Deployment consistency

Before a remote source refresh is considered complete, v0.1.9 writes an
in-progress marker, copies the managed source, verifies a manifest and every
managed file hash, then atomically finalizes the release marker. A later start
detects and repairs an interrupted or mixed deployment. The deployment lock is
short-lived and does not stop active watcher processes; normal refreshes retain
jobs, per-job credentials, logs, virtual environments, PAT registrations, and
notification state. A lock left by an abruptly terminated deployment is
reclaimed after five minutes; until then, a concurrent refresh asks the caller
to retry. Once verified, a refresh is skipped.

The manifest safeguard is introduced in v0.1.9. When upgrading from an earlier
release, source is copied once to establish it. Do not downgrade a remote
deployment to an older image without a deliberate clean redeploy: older images
do not verify the manifest and cannot detect an interrupted mixed-version copy.
Likewise, do not use v0.1.7 and v0.1.9 MCP clients to manage the same remote
deployment directory concurrently. A v0.1.7 client cannot recognize the v0.1.9
lock or manifest and can replace source for future watcher starts. Coordinate
the upgrade or configure separate remote deployment directories. Existing
running watcher processes are not rewritten in memory.

The default warning threshold is 24 hours. Set optional
`TOKEN_EXPIRY_ALERT_HOURS` (an integer from 1 through 720) for a different
threshold; it is stored per registration and intentionally omitted from the
standard MCP example. Missing or malformed expiration headers do not imply
expiration. Permission errors, rate limits, server failures, proxy failures,
and TLS failures do not generate invalid-token notifications.

Registrations are stable per authenticated GitHub host and recipient while
token-level notification state is keyed by a non-reversible token fingerprint.
Protected, locked, atomic files retain credentials separately from state;
stopping a registration removes its dedicated credentials and suppresses PAT
notifications from the independent PAT-monitoring service. This prevents
accidental clashes, not a complete security boundary between users who share
the same OS account.

The Slack webhook payload now always contains 13 string fields. PR events use
their existing PR fields and leave PAT-only fields empty. PAT events populate
`github_account`, `github_host`, `expires_at`, and `time_remaining`, while
leaving PR-only fields empty. Configure the Workflow Builder PAT branch to
match events containing `GitHub PAT`; the fallback branch continues to format
PR events. A successful webhook response means the workflow accepted the
request, not that end-user delivery can be independently proven. Leave both
Slack settings empty to disable all Slack delivery without affecting PR
monitoring.

## Usage

After restarting or refreshing your MCP client, you can ask it to:

```text
Preflight this PR: https://GITHUB_HOST/OWNER/REPOSITORY/pull/123
Watch this PR: https://GITHUB_HOST/OWNER/REPOSITORY/pull/123
Show the watcher summary for job JOB_ID.
```

Use a separate `watch_pr` or `watch_pr_url` call for each pull request you
want to watch. A pull request is acted on only when the configured policy and
GitHub's merge status permit it; approvals alone do not establish mergeability.

## More detail

See [WIKI.md](WIKI.md) for first-run checks, optional configuration, watcher
behavior, and troubleshooting.
