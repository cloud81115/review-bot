from reviewbot.diff_utils import FileDiff
from reviewbot.formatter import MAX_BODY_CHARS, build_review, comment_body, format_text
from reviewbot.schema import Finding, ReviewResult

FILES = {"app/orders.py": FileDiff(path="app/orders.py", commentable_lines={10, 11, 12})}


def _finding(**overrides) -> Finding:
    data = {
        "file": "app/orders.py",
        "line": 10,
        "severity": "high",
        "type": "bug",
        "message": "Refund ignores the fee.",
    }
    return Finding(**{**data, **overrides})


def _result(*findings: Finding, summary: str = "Summary text.") -> ReviewResult:
    return ReviewResult(
        summary=summary,
        findings=list(findings),
        steps_used=6,
        input_tokens=43225,
        output_tokens=2323,
        estimated_cost_usd=0.0026,
        duration_seconds=14.2,
    )


def test_bug_in_diff_becomes_inline_comment() -> None:
    payload = build_review(_result(_finding()), FILES, "claude-haiku-5-5")

    assert payload.comments == [
        {
            "path": "app/orders.py",
            "line": 10,
            "side": "RIGHT",
            "body": "**Bug** · high\n\nRefund ignores the fee.",
        }
    ]
    assert "1 inline comment(s) below." in payload.body
    assert "outside the diff" not in payload.body


def test_bug_outside_diff_goes_to_summary() -> None:
    payload = build_review(
        _result(_finding(line=99), _finding(file="other.py", line=1)), FILES, "m"
    )

    assert payload.comments == []
    assert "### Findings outside the diff" in payload.body
    assert "**Bug** · high `app/orders.py:99` — Refund ignores the fee." in payload.body
    assert "`other.py:1`" in payload.body


def test_questions_always_go_to_summary() -> None:
    question = _finding(type="question", severity="low", message="Count cancelled orders?")

    payload = build_review(_result(question), FILES, "m")

    assert payload.comments == []  # even though line 10 is in the diff
    assert "### Questions for the author\n\n- **`app/orders.py:10`** — Count cancelled orders?" in (
        payload.body
    )


def test_nits_hidden_by_default_and_shown_when_enabled() -> None:
    nit = _finding(type="nit", severity="low", message="Rename x.")

    hidden = build_review(_result(nit), FILES, "m")
    shown = build_review(_result(nit), FILES, "m", show_nits=True)

    assert hidden.comments == []
    assert "1 nit(s) hidden" in hidden.body
    assert len(shown.comments) == 1
    assert shown.comments[0]["body"].startswith("**Nit** · low")


def test_allow_inline_false_moves_everything_to_summary() -> None:
    payload = build_review(_result(_finding()), FILES, "m", allow_inline=False)

    assert payload.comments == []
    assert "`app/orders.py:10`" in payload.body


def test_comment_with_suggestion_rule_and_evidence() -> None:
    finding = _finding(rule_id="N_PLUS_ONE", suggestion="    return x", evidence="line 10 loops")

    body = comment_body(finding)

    assert body.startswith("**Bug** · high · `N_PLUS_ONE`")
    assert "```suggestion\n    return x\n```" in body
    assert "<summary>Evidence</summary>" in body
    assert "```text\nline 10 loops\n```" in body


def test_suggestion_containing_backticks_gets_longer_fence() -> None:
    body = comment_body(_finding(suggestion='doc = "```"'))

    assert '````suggestion\ndoc = "```"\n````' in body


def test_stats_footer() -> None:
    payload = build_review(_result(), FILES, "claude-haiku-5-5")

    assert payload.body.endswith(
        "<sub>claude-haiku-5-5 · 6 steps · 43,225 input / 2,323 output tokens · "
        "est. $0.0026 · 14.2s</sub>"
    )
    assert "No issues found." in payload.body


def test_unknown_cost() -> None:
    result = _result()
    result.estimated_cost_usd = None

    assert "est. cost unknown" in build_review(result, FILES, "m").body


def test_body_is_truncated_to_github_limit() -> None:
    payload = build_review(_result(summary="x" * (MAX_BODY_CHARS + 10)), FILES, "m")

    assert len(payload.body) < 65_536
    assert payload.body.endswith("exceeded GitHub's size limit)_")


def test_format_text_for_cli() -> None:
    text = format_text(_result(_finding(), _finding(type="question", message="Why?")))

    assert "Bugs (1)" in text
    assert "Questions for the author (1)" in text
    assert "est_cost=$0.0026 duration=14.2s" in text
