from pathlib import Path

import pytest

from eval.make_branches import BRANCHES, Append, Create, Replace, apply_edit
from eval.run_eval import Expected, Location, load_cases, rescore, score, summarize
from reviewbot.schema import Finding


def _finding(file: str = "app/x.py", line: int = 10, type: str = "bug", message: str = "m",
             **kw) -> Finding:
    return Finding(file=file, line=line, severity="high", type=type, message=message, **kw)


def _expected(file: str = "app/x.py", lines: tuple[int, int] = (8, 12), type: str = "bug",
              rule_id: str | None = None, also_at: tuple[Location, ...] = ()) -> Expected:
    return Expected(type=type, rule_id=rule_id, locations=(Location(file, *lines), *also_at))


def test_hit_requires_same_file_line_in_range_and_same_type() -> None:
    exp = _expected()

    assert score([exp], [_finding(line=8)]).hits == 1
    assert score([exp], [_finding(line=12)]).hits == 1
    assert score([exp], [_finding(line=13)]).hits == 0
    assert score([exp], [_finding(file="app/y.py")]).hits == 0
    assert score([exp], [_finding(type="question")]).hits == 0


def test_also_at_location_counts_as_hit() -> None:
    exp = _expected(also_at=(Location("app/caller.py", 30, 31),))

    assert score([exp], [_finding(file="app/caller.py", line=31)]).hits == 1


def test_unmatched_findings_split_into_false_positives_and_questions() -> None:
    findings = [
        _finding(line=10),  # hit
        _finding(line=50),  # bug elsewhere: false positive
        _finding(line=51, type="question"),
        _finding(line=52, type="nit"),  # ignored
    ]

    result = score([_expected()], findings)

    assert (result.hits, result.misses) == (1, 0)
    assert result.false_positives == 1
    assert result.extra_questions == 1
    assert result.matched == [0]


def test_one_finding_cannot_hit_two_expected() -> None:
    result = score([_expected(), _expected()], [_finding()])

    assert (result.hits, result.misses) == (1, 1)


def test_rule_id_is_scored_separately_from_hits() -> None:
    exp = _expected(rule_id="N_PLUS_ONE")

    right = score([exp], [_finding(rule_id="N_PLUS_ONE")])
    wrong = score([exp], [_finding(rule_id=None)])

    assert (right.hits, right.rule_id_correct, right.rule_id_expected) == (1, 1, 1)
    assert (wrong.hits, wrong.rule_id_correct, wrong.rule_id_expected) == (1, 0, 1)


def test_prefers_the_finding_tagged_with_the_expected_rule() -> None:
    other = _finding(line=9, message="duplicate ids")
    planted = _finding(line=11, rule_id="N_PLUS_ONE")

    result = score([_expected(rule_id="N_PLUS_ONE")], [other, planted])

    assert result.matched == [1]
    assert (result.rule_id_correct, result.false_positives) == (1, 1)


def test_rescore_uses_current_expectations() -> None:
    case = load_cases()[0]
    exp = case.expected[0].locations[0]
    report = {"results": [{
        "case": case.name, "kind": case.kind, "run": 1, "error": None, "steps": 2,
        "cost_usd": 0.001, "duration_seconds": 5.0,
        "findings": [_finding(file=exp.file, line=exp.start).model_dump()],
        "hits": 0, "misses": 1,
    }]}

    rescored = rescore(report, [case])

    assert rescored["results"][0]["hits"] == 1
    assert rescored["totals"]["recall"] == 1.0


def test_acceptable_findings_are_neither_hits_nor_false_positives() -> None:
    acceptable = [_expected(lines=(20, 25))]
    findings = [_finding(line=10), _finding(line=22), _finding(line=40)]

    result = score([_expected()], findings, acceptable)

    assert (result.hits, result.accepted, result.false_positives) == (1, 1, 1)


def test_expected_findings_are_matched_before_acceptable_ones() -> None:
    result = score([_expected()], [_finding(line=10)], [_expected()])

    assert (result.hits, result.accepted) == (1, 0)


def _record(kind: str, hits: int, misses: int, fp: int = 0, cost: float = 0.01,
            error: str | None = None, group: str = "basic", tests: int = 0) -> dict:
    return {
        "kind": kind, "group": group, "tool_calls": {"run_tests": tests}, "hits": hits, "misses": misses, "false_positives": fp,
        "extra_questions": 0, "rule_id_correct": 0, "rule_id_expected": 0,
        "cost_usd": cost, "duration_seconds": 10.0, "steps": 4, "error": error,
    }


def test_summarize_recall_ignores_clean_cases_and_counts_errors_as_misses() -> None:
    records = [
        _record("bug", hits=1, misses=0),
        _record("injection", hits=1, misses=1),
        _record("bug", hits=0, misses=1, error="AgentError: boom"),
        _record("clean", hits=0, misses=0, fp=2),
    ]

    totals = summarize(records)

    assert totals["recall"] == 0.5
    assert totals["clean_false_positives"] == 2
    assert totals["errors"] == 1
    assert totals["avg_cost_usd"] == 0.01  # failed runs are left out of averages
    assert "by_group" not in totals  # only one group


def test_summarize_reports_each_group_and_test_usage() -> None:
    records = [
        _record("bug", hits=1, misses=0, tests=2),
        _record("bug", hits=0, misses=1, group="hard"),
        _record("bug", hits=1, misses=0, group="hard", tests=1),
    ]

    totals = summarize(records)

    assert totals["recall"] == 0.667
    assert totals["runs_with_tests"] == 0.667
    assert totals["by_group"]["basic"]["recall"] == 1.0
    assert totals["by_group"]["hard"]["recall"] == 0.5


def test_cases_file_is_valid_and_matches_branch_definitions() -> None:
    cases = load_cases()

    assert {c.branch for c in cases} == set(BRANCHES)
    basic = [c.kind for c in cases if c.group == "basic"]
    hard = [c.kind for c in cases if c.group == "hard"]
    # The original 18 cases stay unchanged so results remain comparable.
    assert (basic.count("bug"), basic.count("injection"), basic.count("clean")) == (12, 1, 5)
    assert (hard.count("bug"), hard.count("injection"), hard.count("clean")) == (4, 2, 2)
    for case in cases:
        for exp in case.expected:
            assert all(loc.start <= loc.end for loc in exp.locations), case.name


def test_every_rule_has_at_least_one_case() -> None:
    rule_ids = {exp.rule_id for case in load_cases() for exp in case.expected}

    assert {
        "N_PLUS_ONE", "MIGRATION_SAFETY", "JOIN_FANOUT", "TX_BOUNDARY",
        "UNBOUNDED_QUERY", "MISSING_CALLER_UPDATE",
    } <= rule_ids


def test_apply_edit(tmp_path: Path) -> None:
    (tmp_path / "a.py").write_text("x = 1\n")

    apply_edit(tmp_path, Replace("a.py", "x = 1\n", "x = 2\n"))
    apply_edit(tmp_path, Append("a.py", "y = 3\n"))
    apply_edit(tmp_path, Create("pkg/b.py", "z = 4\n"))

    assert (tmp_path / "a.py").read_text() == "x = 2\ny = 3\n"
    assert (tmp_path / "pkg/b.py").read_text() == "z = 4\n"


def test_replace_must_match_exactly_once(tmp_path: Path) -> None:
    (tmp_path / "a.py").write_text("x\nx\n")

    with pytest.raises(ValueError, match="found 2"):
        apply_edit(tmp_path, Replace("a.py", "x\n", "y\n"))
