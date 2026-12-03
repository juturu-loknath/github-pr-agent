# GitHub PR Agent — Developer Setup Guide

`github-pr-agent` is an MCP server that watches pull requests from a Fyre VM.
It can request an update for a behind branch, squash-merge an eligible pull
request, and post one comment when a merge conflict needs human attention.

## What the developer does

1. Configure the MCP with a personal GitHub token, SSH key, and Fyre host.
2. Preflight a pull request.
3. Start a watcher and check its summary when needed.

Use the current release image:

```text
ghcr.io/juturu-loknath/github-pr-agent:0.1.9
```

## Prerequisites

- Docker Desktop or another Docker-compatible runtime.
- A GitHub token with access to the repositories you will watch and permissions
  for the enabled actions.
- A Fyre VM hostname or IP address and an authorized SSH account.
- Your own RSA (`id_rsa`) or Ed25519 (`id_ed25519`) SSH private key.

## SSH key setup

Keep the private key on your computer. Give the matching public key to the VM
administrator so it can be authorized for your VM account. For example:

```bash
ssh YOUR_FYRE_USER@YOUR_FYRE_HOST
```

The Docker configuration mounts the private key read-only into the container:

```text
Developer computer: /Users/YOUR_MAC_USERNAME/.ssh/id_ed25519
Container:          /run/secrets/fyre_ssh_key
```

To use RSA instead, replace `id_ed25519` with `id_rsa`. Never put private-key
contents in a configuration file or environment variable.

## MCP configuration

Copy [mcp.example.json](mcp.example.json) into your MCP client configuration
and replace every placeholder. The required connection settings are:

| Setting | Value |
| --- | --- |
| `GITHUB_TOKEN` | Your GitHub token; keep it private. |
| `GITHUB_API_BASE` | `https://api.github.com`, or an Enterprise API URL such as `https://GITHUB_ENTERPRISE_HOST/api/v3`. |
| `FYRE_HOST` | Your authorized Fyre VM hostname or IP address. |
| `SSH_KEY_PATH` | `/run/secrets/fyre_ssh_key`, the read-only mounted path in the container. |
| `FYRE_HTTPS_PROXY` | Optional HTTPS proxy URL used only by the remote watcher. |
| `FYRE_HTTP_PROXY` | Optional HTTP proxy URL used only by the remote watcher. |
| `FYRE_NO_PROXY` | Optional comma-separated hosts that bypass the remote proxy. |
| `FYRE_REQUESTS_CA_BUNDLE` | Optional CA bundle path on Fyre for Python Requests. |
| `SLACK_WEBHOOK_URL` | Optional HTTPS Slack workflow webhook URL. Keep it secret. |
| `SLACK_USER_EMAIL` | Optional Slack email address to receive this watch job's notifications. |
| `TOKEN_EXPIRY_ALERT_HOURS` | Optional PAT warning threshold from 1 through 720 hours; defaults to 24. |

Store personal values in an uncommitted `mcp.json`, not in
`mcp.example.json`.

All four `FYRE_*` settings are optional and have no defaults. When present,
they are written to the remote watcher `.env` on every watcher start as
`HTTPS_PROXY`, `HTTP_PROXY`, `NO_PROXY`, and `REQUESTS_CA_BUNDLE`. They
configure the remote watcher only, not the MCP container. Omit any setting
that is not needed.

Configure both Slack values to enable five lifecycle notifications: PR
Monitoring Started, Merge Conflict Detected, PR Successfully Merged, GitHub PAT
Expiring Soon, and GitHub PAT Expired or Invalid. A
watcher receives a mode-`0600` per-job environment file, so a later job started
by another developer does not overwrite its GitHub, proxy, or Slack settings.
The job file remains until the deployment is explicitly cleaned up so recovery
can continue; it is not stored in job JSON or returned by MCP tools. This avoids
configuration collisions, but shared operating-system accounts are not a
complete security boundary. Treat dynamic-recipient webhook URLs as secrets.

### Independent PAT expiration monitoring

The remote deployment runs at most one detached PAT-monitoring service. It
manages separate registrations for developers sharing a VM, validates each PAT
through the authenticated `/user` endpoint, and polls active registrations
every 15 minutes—even when no PR watcher remains. It is separate from PR
monitoring: `watch_pr` neither initializes nor controls PAT monitoring, and
PAT monitoring cannot delay PR watcher startup.

You may also ask the MCP client to start PAT monitoring, check PAT status, or
stop PAT monitoring. The tools are `watch_pat`, `pat_status`, and
`stop_pat_watch`. Stopping is persistent and suppresses PAT alerts from the
service. Use `watch_pat` to explicitly resume it. Stopping PAT monitoring does not stop
PR watchers or change their authentication safety behavior.

The default warning window is 24 hours. Optional
`TOKEN_EXPIRY_ALERT_HOURS` accepts a safe integer from 1 through 720 and is
saved per registration. A warning uses the actual configured threshold and is
attempted only once per token lifecycle. The current token is immediately
validated when registered. A replacement token is validated before it replaces
the previous registration; restart any old PR watchers manually because their
per-job private environments are deliberately unchanged.

The service distinguishes HTTP 401 authentication failures from 403/404/429,
server failures, and network, proxy, or TLS failures. It uses bounded retry
backoff and does not falsely report those temporary failures as invalid tokens.
Missing or malformed expiration headers are unknown, not expired. A confirmed
invalid or expired token is retained for status inspection, has its monitor
credential removed, and is not polled repeatedly until an eligible replacement
is registered.

Registration identity is stable across token rotation using GitHub host and
recipient, while the deduplication identity is a non-reversible fingerprint of
host, recipient, and token. Registration metadata, credentials, locks, and
deduplication state are separate protected files with atomic updates. This
separation prevents accidental cross-developer overwrites, but users sharing
one OS account are not strongly isolated from one another.

The detached supervisor restarts the monitor after unexpected termination and
persists registrations across service restart. It cannot automatically survive
a VM reboot without a VM-level scheduler or service manager, which this agent
does not assume. A later `watch_pat` starts it again. Ordinary
cleanup refuses to remove a deployment with enabled PAT registrations so it cannot
silently discard them; stop registrations first before deliberately removing a
deployment.

### Slack workflow payload

Every v0.1.9 webhook payload contains these 13 string fields:

```text
recipient, event, repository, pr_number, pr_title, source_branch,
target_branch, description, pr_url, github_account, github_host,
expires_at, time_remaining
```

For PAT events, PR fields are empty and the four GitHub token fields are
populated. For PR events, existing PR data is preserved and the PAT fields are
empty. Configure the existing workflow's PAT branch to match events containing
`GitHub PAT`; its fallback branch continues to handle PR events. Webhook
delivery is best-effort: acceptance by the workflow endpoint does not prove
final direct-message delivery.

## First-run verification

Restart or refresh your MCP client after saving the configuration. Then ask:

```text
Run health for github-pr-agent.
Preflight this PR: https://GITHUB_HOST/OWNER/REPOSITORY/pull/123
```

Preflight checks GitHub access, SSH connectivity, and whether the remote agent
directory is writable.

## Normal workflow

Start a watcher:

```text
Watch this PR: https://GITHUB_HOST/OWNER/REPOSITORY/pull/123
```

The agent preflights the request, starts a detached watcher on the configured
Fyre VM, and reuses an existing watcher for the same pull request. Multiple
different pull requests can run on the same VM. Ask for the current state with:

```text
Show the watcher summary for job JOB_ID.
```

## Behavior and safety

The default configuration polls every 60 seconds. It can request a branch
update when GitHub reports the branch is behind, and can squash-merge only when
GitHub reports a merge-ready state and the configured policy permits it.
Approvals do not by themselves make a pull request mergeable. `ACTION_MODE`
supports `auto`, `update_only`, and `dry_run`; use `dry_run` when validating a
configuration without changing GitHub.

The remote deployment retains its `jobs/`, `logs/`, `.env`, `.venv`, PAT
registration, and token notification directories during normal watcher starts.
`cleanup_agent` intentionally refuses to remove a deployment while enabled PAT
registrations exist, avoiding accidental loss of active monitoring state.

### Deployment consistency and version changes

v0.1.9 treats the release marker as incomplete evidence. It records a temporary
in-progress marker, copies managed source files, verifies a source manifest and
file hashes, and only then atomically finalizes the release marker. The next
start repairs an interrupted or mixed-version copy. A short remote deployment
lock coordinates concurrent refreshes without stopping running watchers, and
normal upgrades preserve jobs, mode-`0600` per-job configuration, logs, virtual
environments, PAT registrations, and notification state.

If an MCP process is terminated while holding the deployment lock, the lock is
reclaimed after five minutes. A concurrent request before then reports that a
deployment is still in progress and should be retried; it never treats the
release marker alone as proof that source is valid.

The first v0.1.9 start copies source from older releases to establish the
manifest. Do not downgrade a deployment to an older image without a deliberate
clean redeploy: older releases do not understand the manifest safeguard and
cannot detect an interrupted source copy.

Do not allow v0.1.7 and v0.1.9 MCP clients to manage one remote deployment
directory concurrently. v0.1.7 cannot recognize the v0.1.9 lock or manifest,
so it can replace source for subsequent watcher starts. Coordinate a shared
upgrade or use separate deployment directories. Existing watcher processes do
not reload their Python source while running.

## Troubleshooting

If the image does not start, confirm Docker is running and pull the exact tag:

```bash
docker pull ghcr.io/juturu-loknath/github-pr-agent:0.1.9
```

For SSH failures, confirm the mounted path points to the private key, not the
`.pub` file, and that its matching public key is authorized on the target VM.
For GitHub failures, verify the token, repository access, API endpoint, and PR
URL. Use `watch_summary` for watcher state and `tail_logs` for the latest remote
output.

## Security

- Never commit tokens, private keys, passwords, `.env` files, job data, or logs.
- The image is a distribution mechanism, not source-code protection.
- Anyone with access to the target VM may be able to inspect deployed source or
  runtime configuration; choose VM access accordingly.
