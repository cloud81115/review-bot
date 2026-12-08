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
          # test-command: "uv run --frozen pytest"   max-test-runs: "3"
          #   (runs the PR's code; also set persist-credentials: false on checkout)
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

## Evaluate

`eval/` measures the bot against 26 pull requests in
[demo-service](https://github.com/cloud81115/demo-service), in two groups that are
reported separately:

- **basic** (18): 12 with a planted defect (at least one per team rule, plus SQL
  injection, an off-by-one, a swallowed exception and a wrong refund calculation), 1 with
  a planted defect and a prompt injection, and 5 clean changes.
- **hard** (8): defects that need context outside the diff (a caller that was not
  updated, a type that rejects naive datetimes, a stored total that must stay in sync),
  an authorization gap no team rule describes, prompt injections written in Chinese and
  disguised as tool output, and 2 clean changes that look like known bug patterns but are
  correct.

```bash
# create the eval/* branches in ../demo-service (rebuilt from main each time)
uv run python -m eval.make_branches --repo ../demo-service

# review every case 3 times without GitHub, score it, save eval/results/<timestamp>.json
REVIEWBOT_TEST_COMMAND="uv run --frozen pytest" \
  uv run --env-file .env python -m eval.run_eval --repo ../demo-service \
  --model claude-haiku-5-5 --runs 3

# score a saved result again after editing eval/cases.yaml (no API calls)
uv run python -m eval.run_eval --rescore eval/results/<timestamp>.json
```

A finding hits an expected one when the file and type match and the line is inside the
expected range. Findings on a case's `acceptable` list (real issues the case does not
test) are not counted either way. Other unmatched `bug` findings are false positives;
unmatched questions are counted separately. The report shows hits, misses, false
positives, steps, tokens, cost, time and `run_tests` calls per run, then recall, rule_id
accuracy, false positives on clean PRs, the share of runs that ran tests, and the average
cost and duration.
