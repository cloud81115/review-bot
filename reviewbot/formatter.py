"""Turn a ReviewResult into output: a GitHub review payload, or plain text for the CLI.

GitHub routing:
- bug  -> inline comment (with a ```suggestion block when there is a fix) if the line is
          in the diff; otherwise the summary's "outside the diff" section.
- question -> always the summary's "Questions for the author" section.
- nit  -> hidden unless show_nits; then routed like a bug.
"""

from dataclasses import dataclass
from typing import Any

from reviewbot.diff_utils import FileDiff, commentable
from reviewbot.schema import Finding, ReviewResult

# GitHub rejects review bodies over 65,536 characters.
MAX_BODY_CHARS = 60_000

_SEVERITY_ORDER = {"high": 0, "medium": 1, "low": 2}
_TYPE_LABELS = {"bug": "Bug", "question": "Question", "nit": "Nit"}


@dataclass
class ReviewPayload:
    body: str
    comments: list[dict[str, Any]]  # GitHub "create a review" comment objects


def build_review(
    result: ReviewResult,
    files: dict[str, FileDiff],
    model: str,
    show_nits: bool = False,
    allow_inline: bool = True,
) -> ReviewPayload:
    inline: list[Finding] = []
    questions: list[Finding] = []
    outside: list[Finding] = []
    hidden_nits = 0

    for finding in _sorted(result.findings):
        if finding.type == "question":
            questions.append(finding)
        elif finding.type == "nit" and not show_nits:
            hidden_nits += 1
        elif allow_inline and commentable(files, finding.file, finding.line):
            inline.append(finding)
        else:
            outside.append(finding)

    comments = [
        {"path": f.file, "line": f.line, "side": "RIGHT", "body": comment_body(f)} for f in inline
    ]
    body = _summary_body(result, model, len(inline), questions, outside, hidden_nits)
    return ReviewPayload(body=_truncate(body), comments=comments)


def comment_body(finding: Finding) -> str:
    parts = [_heading(finding), "", finding.message.strip()]
    if finding.suggestion is not None:
        parts += ["", _fenced(finding.suggestion, "suggestion")]
    if finding.evidence:
        parts += [
            "",
            "<details>",
            "<summary>Evidence</summary>",
            "",
            _fenced(finding.evidence.strip(), "text"),
            "",
            "</details>",
        ]
    return "\n".join(parts)


def _summary_body(
    result: ReviewResult,
    model: str,
    inline_count: int,
    questions: list[Finding],
    outside: list[Finding],
    hidden_nits: int,
) -> str:
    parts = ["## review-bot", "", result.summary.strip() or "No summary."]
    if not result.findings:
        parts += ["", "No issues found."]
    elif inline_count:
        parts += ["", f"{inline_count} inline comment(s) below."]

    if questions:
        parts += ["", "### Questions for the author", ""]
        parts += [_list_item(f, with_heading=False) for f in questions]

    if outside:
        parts += [
            "",
            "### Findings outside the diff",
            "",
            "These lines are not part of the diff, so they cannot be commented on inline.",
            "",
        ]
        parts += [_list_item(f, with_heading=True) for f in outside]

    if hidden_nits:
        parts += ["", f"<sub>{hidden_nits} nit(s) hidden (set REVIEWBOT_SHOW_NITS=true).</sub>"]

    parts += ["", "---", f"<sub>{_stats_line(result, model)}</sub>"]
    return "\n".join(parts)


def _stats_line(result: ReviewResult, model: str) -> str:
    cost = (
        f"est. ${result.estimated_cost_usd:.4f}"
        if result.estimated_cost_usd is not None
        else "est. cost unknown"
    )
    return (
        f"{model} · {result.steps_used} steps · "
        f"{result.input_tokens:,} input / {result.output_tokens:,} output tokens · "
        f"{cost} · {result.duration_seconds:.1f}s"
    )


def _list_item(finding: Finding, with_heading: bool) -> str:
    location = f"`{finding.file}:{finding.line}`"
    prefix = f"{_heading(finding)} {location}" if with_heading else f"**{location}**"
    lines = [f"- {prefix} — {_indent(finding.message.strip())}"]
    if finding.suggestion is not None:
        lines.append("  " + _indent(_fenced(finding.suggestion, "")))
    return "\n".join(lines)


def _heading(finding: Finding) -> str:
    rule = f" · `{finding.rule_id}`" if finding.rule_id else ""
    return f"**{_TYPE_LABELS[finding.type]}** · {finding.severity}{rule}"


def _fenced(text: str, info: str) -> str:
    """Wrap text in a code fence longer than any backtick run inside it."""
    fence = "```"
    while fence in text:
        fence += "`"
    return f"{fence}{info}\n{text}\n{fence}"


def _indent(text: str) -> str:
    """Indent continuation lines so multi-line text stays inside its list item."""
    return text.replace("\n", "\n  ")


def _truncate(body: str) -> str:
    if len(body) <= MAX_BODY_CHARS:
        return body
    return body[:MAX_BODY_CHARS] + "\n\n_(truncated: review body exceeded GitHub's size limit)_"


def _sorted(findings: list[Finding]) -> list[Finding]:
    return sorted(findings, key=lambda f: (_SEVERITY_ORDER[f.severity], f.file, f.line))


# --- plain text for the local CLI --------------------------------------------------

_TEXT_SECTIONS = {"bug": "Bugs", "question": "Questions for the author", "nit": "Nits"}


def format_text(result: ReviewResult) -> str:
    lines = ["=" * 72, "SUMMARY", "=" * 72, result.summary.strip(), ""]
    for finding_type, heading in _TEXT_SECTIONS.items():
        group = [f for f in _sorted(result.findings) if f.type == finding_type]
        if not group:
            continue
        lines += [f"{heading} ({len(group)})", "-" * 72]
        for finding in group:
            lines += _text_finding(finding)
    if not result.findings:
        lines += ["No findings.", ""]
    cost = (
        f"${result.estimated_cost_usd:.4f}" if result.estimated_cost_usd is not None else "unknown"
    )
    lines.append(
        f"steps={result.steps_used} input_tokens={result.input_tokens} "
        f"output_tokens={result.output_tokens} est_cost={cost} "
        f"duration={result.duration_seconds:.1f}s"
    )
    return "\n".join(lines)


def _text_finding(finding: Finding) -> list[str]:
    rule = f" [{finding.rule_id}]" if finding.rule_id else ""
    lines = [f"[{finding.severity.upper()}] {finding.file}:{finding.line}{rule}"]
    lines += [f"    {line}" for line in finding.message.strip().splitlines()]
    if finding.suggestion is not None:
        lines.append("    suggestion:")
        lines += [f"    | {line}" for line in finding.suggestion.splitlines()]
    if finding.evidence:
        lines.append("    evidence:")
        lines += [f"      {line}" for line in finding.evidence.strip().splitlines()]
    lines.append("")
    return lines
