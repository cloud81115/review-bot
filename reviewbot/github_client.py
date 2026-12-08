"""Minimal GitHub REST client: read a PR and its diff, post one review."""

from dataclasses import dataclass
from typing import Any

import httpx

API_URL = "https://api.github.com"


class GitHubError(Exception):
    def __init__(self, status_code: int, message: str) -> None:
        super().__init__(f"GitHub API error {status_code}: {message}")
        self.status_code = status_code


@dataclass(frozen=True)
class PullRequest:
    number: int
    title: str
    body: str
    head_sha: str
    base_sha: str
    base_ref: str  # branch name, e.g. "main"


class GitHubClient:
    def __init__(self, token: str, repository: str, http: httpx.Client | None = None) -> None:
        self.repository = repository  # "owner/name"
        self._http = http or httpx.Client(base_url=API_URL, timeout=30.0)
        self._headers = {
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
        }

    def get_pull_request(self, number: int) -> PullRequest:
        data = self._request("GET", f"/repos/{self.repository}/pulls/{number}").json()
        return PullRequest(
            number=data["number"],
            title=data["title"],
            body=data.get("body") or "",
            head_sha=data["head"]["sha"],
            base_sha=data["base"]["sha"],
            base_ref=data["base"]["ref"],
        )

    def get_file(self, path: str, ref: str) -> str | None:
        """Raw content of a file at a commit, or None if it does not exist there."""
        try:
            response = self._request(
                "GET",
                f"/repos/{self.repository}/contents/{path}",
                accept="application/vnd.github.raw+json",
                params={"ref": ref},
            )
        except GitHubError as exc:
            if exc.status_code == 404:
                return None
            raise
        return response.text

    def get_pull_request_diff(self, number: int) -> str:
        response = self._request(
            "GET",
            f"/repos/{self.repository}/pulls/{number}",
            accept="application/vnd.github.diff",
        )
        return response.text

    def create_review(
        self, number: int, commit_id: str, body: str, comments: list[dict[str, Any]]
    ) -> str:
        """Post one review with all inline comments. Returns the review's URL.

        The event is always COMMENT: the bot never approves or requests changes, so
        nothing in the PR can talk it into approving.
        """
        payload = {"commit_id": commit_id, "body": body, "event": "COMMENT", "comments": comments}
        response = self._request(
            "POST", f"/repos/{self.repository}/pulls/{number}/reviews", json=payload
        )
        return response.json().get("html_url", "")

    def _request(
        self,
        method: str,
        path: str,
        accept: str | None = None,
        json: Any = None,
        params: dict[str, str] | None = None,
    ) -> httpx.Response:
        headers = dict(self._headers)
        if accept:
            headers["Accept"] = accept
        response = self._http.request(method, path, headers=headers, json=json, params=params)
        if response.is_error:
            raise GitHubError(response.status_code, _error_message(response))
        return response


def _error_message(response: httpx.Response) -> str:
    try:
        data = response.json()
    except ValueError:
        return response.text[:500]
    message = data.get("message", "")
    errors = data.get("errors")
    return f"{message} {errors}" if errors else message
