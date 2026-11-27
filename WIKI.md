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
ghcr.io/juturu-loknath/github-pr-agent:0.1.7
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

Store personal values in an uncommitted `mcp.json`, not in
`mcp.example.json`.

All four `FYRE_*` settings are optional and have no defaults. When present,
they are written to the remote watcher `.env` on every watcher start as
`HTTPS_PROXY`, `HTTP_PROXY`, `NO_PROXY`, and `REQUESTS_CA_BUNDLE`. They
configure the remote watcher only, not the MCP container. Omit any setting
that is not needed.

Configure both Slack values to enable the three lifecycle notifications. A
watcher receives a mode-`0600` per-job environment file, so a later job started
by another developer does not overwrite its GitHub, proxy, or Slack settings.
The job file remains until the deployment is explicitly cleaned up so recovery
can continue; it is not stored in job JSON or returned by MCP tools. This avoids
configuration collisions, but shared operating-system accounts are not a
complete security boundary. Treat dynamic-recipient webhook URLs as secrets.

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

The remote deployment retains its `jobs/`, `logs/`, `.env`, and `.venv`
directories during normal watcher starts. `cleanup_agent` intentionally stops
all jobs and removes the remote deployment.

## Troubleshooting

If the image does not start, confirm Docker is running and pull the exact tag:

```bash
docker pull ghcr.io/juturu-loknath/github-pr-agent:0.1.7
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
