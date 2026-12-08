"""Local CLI: review a diff file against a repository on disk, without GitHub.

    uv run --env-file .env python -m reviewbot.local --repo ../demo-service --diff changes.diff
"""

import argparse
import sys
from pathlib import Path

from reviewbot.agent import AgentError
from reviewbot.formatter import format_text
from reviewbot.main import run_review, setup_logging
from reviewbot.prompts import load_rules


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run review-bot on a local diff.")
    parser.add_argument("--repo", required=True, type=Path, help="repository root (new version)")
    parser.add_argument("--diff", required=True, type=Path, help="unified diff file")
    parser.add_argument("--title", default="", help="PR title")
    parser.add_argument("--description", default="", help="PR description")
    args = parser.parse_args(argv)

    setup_logging()
    diff = args.diff.read_text(encoding="utf-8")
    try:
        result = run_review(
            args.repo,
            diff,
            title=args.title,
            description=args.description,
            rules=load_rules(args.repo),  # locally: whatever is checked out
        )
    except AgentError as exc:
        print(f"review failed: {exc}", file=sys.stderr)
        return 1
    print(format_text(result))
    return 0


if __name__ == "__main__":
    sys.exit(main())
