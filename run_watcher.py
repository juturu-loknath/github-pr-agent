"""Command-line entry point for a continuously running PR watcher."""

from __future__ import annotations

import argparse

from github_client import GitHubClient
from notification_manager import NotificationManager
from watcher import Watcher


def parse_arguments() -> argparse.Namespace:
    """Parse the pull request and job identity to watch."""
    parser = argparse.ArgumentParser(description="Watch a GitHub pull request")
    parser.add_argument("--owner", required=True, help="GitHub repository owner")
    parser.add_argument("--repo", required=True, help="GitHub repository name")
    parser.add_argument("--pr-number", required=True, type=int, help="Pull request number")
    parser.add_argument("--job-id", required=True, help="Local job identifier")
    return parser.parse_args()


def main() -> None:
    """Create a watcher from CLI arguments and run it forever."""
    arguments = parse_arguments()
    github_client = GitHubClient()
    watcher = Watcher(
        owner=arguments.owner,
        repo=arguments.repo,
        pr_number=arguments.pr_number,
        job_id=arguments.job_id,
        notification_manager=NotificationManager(github_client=github_client),
        github_client=github_client,
    )
    watcher.run()


if __name__ == "__main__":
    main()
