# Changelog

## [0.1.8] - 2026-12-03

### Added

- Optional GitHub PAT expiration monitoring from authenticated GitHub API
  response headers.
- One shared remote PAT-monitoring service that persists independent developer
  registrations across PR watcher completion and monitor-process restart.
- Automatic best-effort registration from `watch_pr`, plus `watch_pat`,
  `pat_status`, and `stop_pat_watch` MCP tools for explicit control.
- Optional per-registration `TOKEN_EXPIRY_ALERT_HOURS` (default: 24) and
  bounded monitor retry backoff with safe terminal-token handling.
- One token-level Slack warning at 24 hours or less remaining, plus one
  failure-isolated notification for a confirmed expiration or HTTP 401
  authentication failure.
- Shared-VM-safe, file-locked notification state keyed by a non-reversible
  token, GitHub host, and recipient fingerprint.
- Four PAT-specific Slack fields, expanding the webhook contract to 13 string
  fields while preserving existing PR notification semantics.

### Compatibility

- No new required configuration. Existing v0.1.7 setups continue to work;
  Slack and PAT monitoring remain optional.
- PAT monitoring remains optional, and existing v0.1.7 configurations retain
  their original PR-monitoring behavior.

### Security

- Token state never stores raw PATs or recipient addresses and uses protected
  local files. Authentication failure handling distinguishes HTTP 401 from
  permission, rate-limit, server, network, proxy, and TLS failures.
- Monitor registrations use protected atomic credential files and are excluded
  from source copy and Docker build contexts. VM-reboot recovery still requires
  host-level service management and is not assumed by this release.

## [0.1.7] - 2026-11-27

### Added

- Optional personal Slack workflow notifications for monitoring start, confirmed
  merge conflicts, and agent-performed squash merges.
- Email-based Slack recipients through `SLACK_USER_EMAIL`; no Slack API lookup,
  bot token, or additional dependency is required.
- Independent mode-`0600` per-job remote configuration for shared VMs.
- Persistent notification deduplication and failure isolation so notification
  delivery cannot interrupt watcher polling or actions.

### Security

- Exclude environment files, credentials, certificates, runtime state, and
  private MCP configuration from Docker build contexts.
- Add generic OCI image metadata for the public package.

### Compatibility

- Slack configuration remains optional. Existing v0.1.6 configurations continue
  to work unchanged.

### Validation

- Automated unit tests and a local MCP container stdio smoke test passed.
- Remote runtime validation is intentionally deferred.
