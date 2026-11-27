# GitHub PR Agent

GitHub PR Agent is an MCP server that starts lightweight pull-request watchers
on a Fyre VM. It monitors pull requests through the configured GitHub API and
can request a branch update, squash-merge an eligible pull request, or post one
deduplicated comment when a merge conflict needs human attention.

The current release image is `ghcr.io/juturu-loknath/github-pr-agent:0.1.7`.

## Features

- Watches multiple pull requests concurrently on the same Fyre VM.
- Reuses an active watcher for the same pull request instead of starting a duplicate.
- Supports GitHub.com and GitHub Enterprise through `GITHUB_API_BASE`.
- Keeps each developer's GitHub token and SSH private key outside the image.
- Provides preflight checks and watcher-status tools.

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
        "ghcr.io/juturu-loknath/github-pr-agent:0.1.7"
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
workflow notifications for monitoring start, confirmed merge conflicts, and
agent-performed squash merges. These values are stored only in the watch job's
mode-`0600` remote environment file and are never returned by MCP tools. A
shared dynamic-recipient webhook should be treated as a secret: anyone who has
it could attempt to target another recipient. Leave both settings empty to
disable Slack notifications.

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
