import pytest
from pydantic import ValidationError

from reviewbot.schema import Finding, ReviewResult

BASE = {
    "file": "app/orders.py",
    "line": 10,
    "severity": "high",
    "type": "bug",
    "message": "Refund ignores the fee.",
}


def test_minimal_finding_defaults_optional_fields() -> None:
    finding = Finding(**BASE)

    assert finding.rule_id is None
    assert finding.suggestion is None
    assert finding.evidence is None


def test_bug_may_have_suggestion() -> None:
    assert Finding(**BASE, suggestion="    return total").suggestion == "    return total"


@pytest.mark.parametrize("finding_type", ["question", "nit"])
def test_suggestion_rejected_for_non_bugs(finding_type: str) -> None:
    with pytest.raises(ValidationError, match="only allowed when type is 'bug'"):
        Finding(**{**BASE, "type": finding_type, "suggestion": "x = 1"})


@pytest.mark.parametrize(
    "override",
    [
        {"line": 0},
        {"severity": "critical"},
        {"type": "praise"},
        {"message": ""},
        {"file": ""},
    ],
)
def test_invalid_fields_rejected(override: dict) -> None:
    with pytest.raises(ValidationError):
        Finding(**{**BASE, **override})


def test_review_result_carries_metrics() -> None:
    result = ReviewResult(
        summary="ok", findings=[Finding(**BASE)], steps_used=3, input_tokens=10, output_tokens=5
    )

    assert result.findings[0].severity == "high"
    assert result.steps_used == 3
