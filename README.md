# review-bot

An agentic code review bot for GitHub pull requests: an LLM agent explores the repo with tools, reviews the change as an adversarial senior reviewer, and posts inline comments with suggested fixes.

## Use it on a repository

1. Add a repository secret `ANTHROPIC_API_KEY` (Settings → Secrets and variables → Actions).
2. Add `.github/workflows/review.yml`:

```yaml
name: review-bot
on:
  pull_request:
    types: [opened, synchronize]
permissions:
  contents: read
  pull-requests: write
jobs:
  review:
    runs-on: ubuntu-latest
    timeout-minutes: 15
    steps:
      - uses: actions/checkout@v5
        with:
          ref: ${{ github.event.pull_request.head.sha }}  # PR head, not the merge commit
          fetch-depth: 0
      - uses: <owner>/review-bot@main
        with:
          anthropic-api-key: ${{ secrets.ANTHROPIC_API_KEY }}
          # model: claude-sonnet-5-5   max-steps: "15"   show-nits: "false"
```

The bot posts one review per run (event `COMMENT`; it never approves or requests changes).
Bugs on lines inside the diff become inline comments with suggestions; questions, and
findings outside the diff, go into the review summary.

PRs from forks do not get secrets or a write token under `pull_request`, so they are not
reviewed.

## Run locally

```bash
cp .env.example .env   # then fill in ANTHROPIC_API_KEY
uv run --env-file .env python -m reviewbot.local --repo ../demo-service --diff changes.diff
uv run pytest
```
