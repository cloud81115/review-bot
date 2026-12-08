"""Entry points.

- `run_review`: review a diff against a checked-out repository (shared core).
- `python -m reviewbot.main`: GitHub Actions mode. Reads the PR from the Actions
  environment, runs the review, and posts it as a single PR review.
- `python -m reviewbot.local`: local CLI (see local.py).
"""

import json
import logging
import os
import subprocess
import sys
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import anthropic

from reviewbot.agent import AgentError, run_agent
from reviewbot.config import Config, load_config
from reviewbot.diff_utils import parse_diff
from reviewbot.formatter import build_review
from reviewbot.github_client import GitHubClient, GitHubError
from reviewbot.prompts import RULES_PATH, build_system_prompt, build_user_message, rule_ids
from reviewbot.schema import ReviewResult
from reviewbot.tools import ToolContext

# Named explicitly: run with `python -m`, __name__ would be "__main__".
log = logging.getLogger("reviewbot.main")


def run_review(
    repo_root: Path,
    diff: str,
    title: str = "",
    description: str = "",
    rules: str | None = None,
    config: Config | None = None,
    client: Any = None,
) -> ReviewResult:
    """Review `diff` against the checkout at `repo_root`.

    `rules` is the team rules text. The caller decides where it comes from: in GitHub
    mode it is read from the base branch, so a PR cannot rewrite its own rules.
    """
    config = config or load_config()
    client = client or anthropic.Anthropic(api_key=config.anthropic_api_key)
    ctx = ToolContext.create(repo_root, config)
    system_prompt = build_system_prompt(
        rules,
        can_run_tests=config.test_command is not None,
        max_test_runs=config.max_test_runs,
    )
    user_message = build_user_message(title, description, diff)
    result = run_agent(client, config, ctx, system_prompt, user_message)
    _drop_unknown_rule_ids(result, set(rule_ids(rules)))
    return result


def _drop_unknown_rule_ids(result: ReviewResult, valid_ids: set[str]) -> None:
    for finding in result.findings:
        if finding.rule_id is not None and finding.rule_id not in valid_ids:
            log.warning("dropping unknown rule_id %r on %s:%d", finding.rule_id, finding.file,
                        finding.line)
            finding.rule_id = None


def run_github(
    env: Mapping[str, str] = os.environ,
    github: GitHubClient | None = None,
    client: Any = None,
) -> str:
    """Review the PR described by the GitHub Actions environment. Returns the review URL."""
    repository = _require(env, "GITHUB_REPOSITORY")
    event_path = Path(_require(env, "GITHUB_EVENT_PATH"))
    token = _require(env, "GITHUB_TOKEN")
    config = load_config(env)
    if client is None and config.anthropic_api_key is None:
        raise ValueError("ANTHROPIC_API_KEY is not set")
    repo_root = Path(env.get("REVIEWBOT_REPO_PATH") or env.get("GITHUB_WORKSPACE") or ".")

    number = _pull_request_number(event_path)
    github = github or GitHubClient(token, repository)
    pr = github.get_pull_request(number)
    diff = github.get_pull_request_diff(number)
    log.info("reviewing %s#%d at %s (%d diff chars)", repository, number, pr.head_sha, len(diff))
    _warn_if_checkout_differs(repo_root, pr.head_sha)
    # The current tip of the base branch: maintainer-controlled, never the PR's own copy,
    # and rule updates apply to PRs that are already open.
    rules = github.get_file(RULES_PATH.as_posix(), ref=pr.base_ref)
    log.info("team rules from %s: %s", pr.base_ref, "found" if rules else "none")

    result = run_review(
        repo_root, diff, pr.title, pr.body, rules=rules, config=config, client=client
    )

    files = parse_diff(diff)
    payload = build_review(result, files, config.model, show_nits=config.show_nits)
    try:
        url = github.create_review(number, pr.head_sha, payload.body, payload.comments)
    except GitHubError as exc:
        if exc.status_code != 422 or not payload.comments:
            raise
        # A line GitHub would not accept; keep the review by moving everything to the summary.
        log.warning("inline comments rejected (%s); posting findings in the summary", exc)
        payload = build_review(
            result, files, config.model, show_nits=config.show_nits, allow_inline=False
        )
        url = github.create_review(number, pr.head_sha, payload.body, [])

    log.info("posted review with %d inline comment(s): %s", len(payload.comments), url)
    return url


def _require(env: Mapping[str, str], name: str) -> str:
    value = env.get(name)
    if not value:
        raise ValueError(f"environment variable {name} is not set")
    return value


def _pull_request_number(event_path: Path) -> int:
    event = json.loads(event_path.read_text(encoding="utf-8"))
    pull_request = event.get("pull_request")
    if not pull_request:
        raise ValueError("the triggering event is not a pull_request event")
    return int(pull_request["number"])


def _warn_if_checkout_differs(repo_root: Path, head_sha: str) -> None:
    """Line numbers are only right if the checkout is the PR head, not the merge commit."""
    try:
        proc = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=repo_root,
            capture_output=True,
            text=True,
            timeout=10,
        )
    except (OSError, subprocess.TimeoutExpired):
        return
    checked_out = proc.stdout.strip()
    if proc.returncode == 0 and checked_out != head_sha:
        log.warning(
            "checked-out commit %s is not the PR head %s; line numbers may be off "
            "(use actions/checkout with ref: github.event.pull_request.head.sha)",
            checked_out,
            head_sha,
        )


def setup_logging() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        stream=sys.stderr,
    )
    # The HTTP clients log every request at INFO; keep the output to our own logs.
    for noisy in ("httpx", "httpx2"):
        logging.getLogger(noisy).setLevel(logging.WARNING)


def main() -> int:
    setup_logging()
    try:
        run_github()
    except (AgentError, GitHubError, ValueError, OSError) as exc:
        log.error("review failed: %s", exc)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
