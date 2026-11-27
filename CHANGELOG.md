# Changelog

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
