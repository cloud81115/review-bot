import json

import httpx
import pytest

from reviewbot.github_client import API_URL, GitHubClient, GitHubError


def _client(handler) -> GitHubClient:
    http = httpx.Client(base_url=API_URL, transport=httpx.MockTransport(handler))
    return GitHubClient("ghs_token", "bo/demo-service", http=http)


def test_get_pull_request() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/repos/bo/demo-service/pulls/7"
        assert request.headers["Authorization"] == "Bearer ghs_token"
        assert request.headers["Accept"] == "application/vnd.github+json"
        return httpx.Response(
            200,
            json={
                "number": 7,
                "title": "Add summary",
                "body": None,
                "head": {"sha": "abc"},
                "base": {"sha": "def", "ref": "main"},
            },
        )

    pr = _client(handler).get_pull_request(7)

    assert (pr.number, pr.title, pr.body, pr.head_sha, pr.base_sha, pr.base_ref) == (
        7, "Add summary", "", "abc", "def", "main"
    )


def test_get_pull_request_diff_uses_diff_media_type() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers["Accept"] == "application/vnd.github.diff"
        return httpx.Response(200, text="diff --git a/x b/x\n")

    assert _client(handler).get_pull_request_diff(7) == "diff --git a/x b/x\n"


def test_create_review_posts_single_comment_review() -> None:
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["method"] = request.method
        seen["path"] = request.url.path
        seen["payload"] = json.loads(request.content)
        return httpx.Response(200, json={"html_url": "https://github.com/r/1"})

    comments = [{"path": "a.py", "line": 3, "side": "RIGHT", "body": "bug"}]
    url = _client(handler).create_review(7, "abc", "summary", comments)

    assert url == "https://github.com/r/1"
    assert seen["method"] == "POST"
    assert seen["path"] == "/repos/bo/demo-service/pulls/7/reviews"
    assert seen["payload"] == {
        "commit_id": "abc",
        "body": "summary",
        "event": "COMMENT",
        "comments": comments,
    }


def test_error_includes_status_and_message() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            422,
            json={"message": "Unprocessable Entity", "errors": ["Line could not be resolved"]},
        )

    with pytest.raises(GitHubError) as exc_info:
        _client(handler).create_review(7, "abc", "s", [])

    assert exc_info.value.status_code == 422
    assert "Line could not be resolved" in str(exc_info.value)


def test_get_file_at_ref() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/repos/bo/demo-service/contents/.reviewbot/rules.md"
        assert request.url.params["ref"] == "basesha"
        assert request.headers["Accept"] == "application/vnd.github.raw+json"
        return httpx.Response(200, text="## N_PLUS_ONE\n")

    assert _client(handler).get_file(".reviewbot/rules.md", ref="basesha") == "## N_PLUS_ONE\n"


def test_get_file_missing_returns_none() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(404, json={"message": "Not Found"})

    assert _client(handler).get_file(".reviewbot/rules.md", ref="x") is None
