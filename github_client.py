"""Small REST client for GitHub and GitHub Enterprise."""

from __future__ import annotations

from typing import Any
from urllib.parse import quote, urlparse, urlunparse

import requests

from config import GITHUB_API_BASE, GITHUB_TOKEN


class GitHubClient:
    """Fetch pull-request data without applying watcher business rules."""

    def __init__(self, timeout: float = 30) -> None:
        self.base_url = GITHUB_API_BASE.rstrip("/")
        self.timeout = timeout
        self.session = requests.Session()
        self.session.headers.update(
            {
                "Accept": "application/vnd.github+json",
                "Authorization": f"Bearer {GITHUB_TOKEN or ''}",
                "User-Agent": "github-pr-agent",
            }
        )

    def _url(self, path: str) -> str:
        return f"{self.base_url}/{path.lstrip('/')}"

    def _graphql_url(self) -> str:
        """Return the GraphQL endpoint for GitHub.com or GitHub Enterprise."""
        parsed = urlparse(self.base_url)
        if parsed.netloc == "api.github.com":
            return "https://api.github.com/graphql"
        path = parsed.path.rstrip("/")
        if path.endswith("/api/v3"):
            path = f"{path.rsplit('/', 1)[0]}/graphql"
        else:
            path = f"{path}/graphql"
        return urlunparse(parsed._replace(path=path))

    def _get(self, path: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        response = self.session.get(self._url(path), params=params, timeout=self.timeout)
        response.raise_for_status()
        payload = response.json()
        if not isinstance(payload, dict):
            raise TypeError(f"Expected a JSON object from {path}")
        return payload

    @staticmethod
    def _repository_path(owner: str, repo: str) -> str:
        return f"repos/{quote(owner, safe='')}/{quote(repo, safe='')}"

    def get_pr(self, owner: str, repo: str, pr_number: int) -> dict[str, Any]:
        """Return the REST payload for one pull request."""
        return self._get(f"{self._repository_path(owner, repo)}/pulls/{pr_number}")

    def get_reviews(self, owner: str, repo: str, pr_number: int) -> dict[str, Any]:
        """Return every review payload for one pull request."""
        path = f"{self._repository_path(owner, repo)}/pulls/{pr_number}/reviews"
        reviews: list[dict[str, Any]] = []
        page = 1
        while True:
            response = self.session.get(
                self._url(path),
                params={"per_page": 100, "page": page},
                timeout=self.timeout,
            )
            response.raise_for_status()
            payload = response.json()
            if not isinstance(payload, list):
                raise TypeError(f"Expected a JSON list from {path}")
            reviews.extend(item for item in payload if isinstance(item, dict))
            if len(payload) < 100:
                return {"reviews": reviews}
            page += 1

    def get_check_runs(self, owner: str, repo: str, ref: str) -> dict[str, Any]:
        """Return check runs for a commit SHA or Git reference."""
        encoded_ref = quote(ref, safe="")
        path = f"{self._repository_path(owner, repo)}/commits/{encoded_ref}/check-runs"
        return self._get(path, params={"per_page": 100})

    def get_combined_status(self, owner: str, repo: str, ref: str) -> dict[str, Any]:
        """Return the combined commit status for a SHA or Git reference."""
        encoded_ref = quote(ref, safe="")
        return self._get(f"{self._repository_path(owner, repo)}/commits/{encoded_ref}/status")

    def get_branch_status(self, owner: str, repo: str, branch: str) -> dict[str, Any]:
        """Return the REST metadata and protection status for one branch."""
        encoded_branch = quote(branch, safe="")
        repository_path = self._repository_path(owner, repo)
        branch_status = self._get(f"{repository_path}/branches/{encoded_branch}")
        if not branch_status.get("protected"):
            return branch_status
        try:
            # The branch endpoint only provides a partial protection summary.
            # Fetch the full policy to obtain required approval counts.
            branch_status["protection"] = self._get(
                f"{repository_path}/branches/{encoded_branch}/protection"
            )
        except requests.HTTPError as error:
            response = error.response
            status_code = response.status_code if response is not None else "unknown"
            branch_status["protection_fetch_error"] = f"HTTP {status_code}"
        except requests.RequestException as error:
            # A token without branch-protection access can still monitor the PR.
            branch_status["protection_fetch_error"] = type(error).__name__
        return branch_status

    def get_merge_gate(self, owner: str, repo: str, pr_number: int) -> dict[str, Any]:
        """Fetch GitHub's aggregate merge decision through GraphQL."""
        query = """
        query PullRequestMergeGate($owner: String!, $repo: String!, $number: Int!) {
          repository(owner: $owner, name: $repo) {
            pullRequest(number: $number) {
              state
              isDraft
              mergeable
              mergeStateStatus
              headRefOid
            }
          }
        }
        """
        response = self.session.post(
            self._graphql_url(),
            json={"query": query, "variables": {"owner": owner, "repo": repo, "number": pr_number}},
            timeout=self.timeout,
        )
        response.raise_for_status()
        payload = response.json()
        if not isinstance(payload, dict):
            raise TypeError("Expected a JSON object from the GraphQL API")
        if payload.get("errors"):
            raise RuntimeError(f"GitHub GraphQL error: {payload['errors']}")
        data = payload.get("data")
        repository = data.get("repository") if isinstance(data, dict) else None
        pull_request = repository.get("pullRequest") if isinstance(repository, dict) else None
        if not isinstance(pull_request, dict):
            raise ValueError("GitHub GraphQL response did not include the pull request")
        return pull_request

    def update_pull_request_branch(
        self, owner: str, repo: str, pr_number: int, expected_head_sha: str
    ) -> dict[str, Any]:
        """Ask GitHub to update a PR branch with its current base branch."""
        path = f"{self._repository_path(owner, repo)}/pulls/{pr_number}/update-branch"
        response = self.session.put(
            self._url(path), json={"expected_head_sha": expected_head_sha}, timeout=self.timeout
        )
        response.raise_for_status()
        payload = response.json()
        return payload if isinstance(payload, dict) else {"status_code": response.status_code}

    def squash_merge_pull_request(
        self, owner: str, repo: str, pr_number: int, expected_head_sha: str
    ) -> dict[str, Any]:
        """Squash-merge a PR only if its head SHA has not changed."""
        path = f"{self._repository_path(owner, repo)}/pulls/{pr_number}/merge"
        response = self.session.put(
            self._url(path),
            json={"sha": expected_head_sha, "merge_method": "squash"},
            timeout=self.timeout,
        )
        response.raise_for_status()
        payload = response.json()
        if not isinstance(payload, dict):
            raise TypeError("Expected a JSON object from the merge endpoint")
        return payload

    def post_pull_request_comment(
        self, owner: str, repo: str, pr_number: int, body: str
    ) -> dict[str, Any]:
        """Post an issue comment on a pull request."""
        path = f"{self._repository_path(owner, repo)}/issues/{pr_number}/comments"
        response = self.session.post(self._url(path), json={"body": body}, timeout=self.timeout)
        response.raise_for_status()
        payload = response.json()
        if not isinstance(payload, dict):
            raise TypeError("Expected a JSON object from the PR comment endpoint")
        return payload

    def has_pull_request_comment_marker(
        self, owner: str, repo: str, pr_number: int, marker: str
    ) -> bool:
        """Return whether a recent PR comment was posted with an automation marker."""
        path = f"{self._repository_path(owner, repo)}/issues/{pr_number}/comments"
        response = self.session.get(
            self._url(path), params={"per_page": 100}, timeout=self.timeout
        )
        response.raise_for_status()
        comments = response.json()
        if not isinstance(comments, list):
            raise TypeError("Expected a JSON list from the PR comments endpoint")
        return any(
            isinstance(comment, dict)
            and isinstance(comment.get("body"), str)
            and marker in comment["body"]
            for comment in comments
        )

    def build_snapshot(self, owner: str, repo: str, pr_number: int) -> dict[str, Any]:
        """Fetch and group the raw data associated with a pull request."""
        pr = self.get_pr(owner, repo, pr_number)
        head = pr.get("head")
        base = pr.get("base")
        if not isinstance(head, dict) or not isinstance(base, dict):
            raise ValueError("Pull request payload does not include head and base branches")

        head_sha = head.get("sha")
        base_ref = base.get("ref")
        if not isinstance(head_sha, str) or not isinstance(base_ref, str):
            raise ValueError("Pull request payload does not include a head SHA and base branch")

        try:
            merge_gate = self.get_merge_gate(owner, repo, pr_number)
        except (requests.RequestException, RuntimeError, TypeError, ValueError) as error:
            # Monitoring must remain available if GraphQL is disabled or the
            # current token cannot access it. Automation will not act on UNKNOWN.
            merge_gate = {"mergeStateStatus": "UNKNOWN", "error": str(error)}

        return {
            "pr": pr,
            "merge_gate": merge_gate,
            "reviews": self.get_reviews(owner, repo, pr_number),
            "check_runs": self.get_check_runs(owner, repo, head_sha),
            "combined_status": self.get_combined_status(owner, repo, head_sha),
            "branch_status": self.get_branch_status(owner, repo, base_ref),
        }
