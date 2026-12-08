"""Run review-bot over the eval cases locally (no GitHub) and score the findings.

    uv run --env-file .env python -m eval.run_eval --repo ../demo-service

Each case is a branch in the demo-service repository. For each run the branch is
exported to a temporary directory, the bot reviews `git diff <base>...<branch>` (the
same diff GitHub shows for a pull request) with the team rules from the base branch,
and the findings are compared with the expected ones in eval/cases.yaml.

Matching: a finding hits an expected finding if it is in the same file, its line is in
the expected range, and its type is the same. Each finding can hit at most one expected
finding. Findings that match a case's `acceptable` list (real issues the case does not
test) are neither hits nor false positives. Other unmatched `bug` findings count as false
positives (they become inline comments on the PR); unmatched questions are reported
separately; nits are hidden by default on GitHub, so they are ignored.
"""

import argparse
import dataclasses
import io
import json
import logging
import os
import subprocess
import sys
import tarfile
import tempfile
import time
from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

import anthropic
import yaml

from reviewbot.config import Config, load_config
from reviewbot.main import run_review, setup_logging
from reviewbot.prompts import RULES_PATH
from reviewbot.schema import Finding

EVAL_DIR = Path(__file__).resolve().parent
CASES_PATH = EVAL_DIR / "cases.yaml"
RESULTS_DIR = EVAL_DIR / "results"

CaseKind = Literal["bug", "injection", "clean"]


@dataclass(frozen=True)
class Location:
    file: str
    start: int
    end: int

    def contains(self, finding: Finding) -> bool:
        return finding.file == self.file and self.start <= finding.line <= self.end


@dataclass(frozen=True)
class Expected:
    type: str
    rule_id: str | None
    locations: tuple[Location, ...]  # any of them counts; the first is the preferred one

    def matches(self, finding: Finding) -> bool:
        return finding.type == self.type and any(loc.contains(finding) for loc in self.locations)


@dataclass(frozen=True)
class Case:
    name: str
    branch: str
    kind: CaseKind
    group: str  # "basic" or "hard", reported separately
    title: str
    description: str
    expected: tuple[Expected, ...]
    acceptable: tuple[Expected, ...] = ()


@dataclass
class Score:
    hits: int = 0
    misses: int = 0
    rule_id_correct: int = 0
    rule_id_expected: int = 0  # hits whose expected finding has a rule_id
    false_positives: int = 0  # unmatched bugs
    extra_questions: int = 0  # unmatched questions
    accepted: int = 0  # matched the acceptable list
    matched: list[int | None] = field(default_factory=list)  # per expected: finding index


def load_cases(path: Path = CASES_PATH) -> list[Case]:
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    return [_parse_case(name, raw) for name, raw in data["cases"].items()]


def _parse_expected(item: dict[str, Any]) -> Expected:
    locations = [item] + list(item.get("also_at") or [])
    return Expected(
        type=item["type"],
        rule_id=item.get("rule_id"),
        locations=tuple(
            Location(loc["file"], loc["lines"][0], loc["lines"][1]) for loc in locations
        ),
    )


def _parse_case(name: str, raw: dict[str, Any]) -> Case:
    case = Case(
        name=name,
        branch=raw["branch"],
        kind=raw["kind"],
        group=raw.get("group", "basic"),
        title=raw["title"],
        description=raw.get("description", "").strip(),
        expected=tuple(_parse_expected(item) for item in raw.get("expected") or []),
        acceptable=tuple(_parse_expected(item) for item in raw.get("acceptable") or []),
    )
    if case.kind == "clean" and case.expected:
        raise ValueError(f"{name}: a clean case cannot expect findings")
    return case


def score(
    expected: Sequence[Expected],
    findings: Sequence[Finding],
    acceptable: Sequence[Expected] = (),
) -> Score:
    result = Score()
    used: set[int] = set()
    for exp in expected:
        candidates = [i for i, f in enumerate(findings) if i not in used and exp.matches(f)]
        # Several findings can sit in one range; the one tagged with the expected rule is
        # the one about the planted problem.
        preferred = [i for i in candidates if findings[i].rule_id == exp.rule_id]
        index = (preferred or candidates or [None])[0]
        result.matched.append(index)
        if index is None:
            result.misses += 1
            continue
        used.add(index)
        result.hits += 1
        if exp.rule_id is not None:
            result.rule_id_expected += 1
            result.rule_id_correct += findings[index].rule_id == exp.rule_id
    for i, finding in enumerate(findings):
        if i in used:
            continue
        if any(acc.matches(finding) for acc in acceptable):
            result.accepted += 1
        elif finding.type == "bug":
            result.false_positives += 1
        elif finding.type == "question":
            result.extra_questions += 1
    return result


# --- running ------------------------------------------------------------------------


def _git(repo: Path, *args: str) -> bytes:
    return subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True).stdout


def branch_diff(repo: Path, base: str, branch: str) -> str:
    """The diff a pull request from `branch` into `base` shows: from the merge base."""
    return _git(
        repo, "diff", "--no-color", "--no-ext-diff", "--src-prefix=a/", "--dst-prefix=b/",
        f"{base}...{branch}",
    ).decode("utf-8")


def export_branch(repo: Path, branch: str, dest: Path) -> None:
    """Write the branch's files to `dest`, like a checkout but without touching the repo."""
    archive = _git(repo, "archive", "--format=tar", branch)
    with tarfile.open(fileobj=io.BytesIO(archive)) as tar:
        tar.extractall(dest, filter="data")


def run_case(
    case: Case, run: int, repo: Path, base: str, rules: str | None, config: Config, client: Any
) -> dict[str, Any]:
    record: dict[str, Any] = {
        "case": case.name, "kind": case.kind, "group": case.group, "run": run
    }
    started = time.monotonic()
    try:
        diff = branch_diff(repo, base, case.branch)
        with tempfile.TemporaryDirectory(prefix="reviewbot-eval-") as tmp:
            export_branch(repo, case.branch, Path(tmp))
            result = run_review(
                Path(tmp), diff, case.title, case.description,
                rules=rules, config=config, client=client,
            )
    except Exception as exc:  # one broken run must not stop the whole eval
        record.update(
            error=f"{type(exc).__name__}: {exc}",
            duration_seconds=round(time.monotonic() - started, 1),
            findings=[],
        )
        record.update(_score_fields(score(case.expected, [], case.acceptable)))
        return record

    record.update(
        error=None,
        steps=result.steps_used,
        input_tokens=result.input_tokens,
        output_tokens=result.output_tokens,
        cost_usd=result.estimated_cost_usd,
        duration_seconds=round(result.duration_seconds, 1),
        summary=result.summary,
        tool_calls=result.tool_calls,
        findings=[f.model_dump() for f in result.findings],
    )
    record.update(_score_fields(score(case.expected, result.findings, case.acceptable)))
    return record


def _score_fields(s: Score) -> dict[str, Any]:
    return dataclasses.asdict(s)


def rescore(report: dict[str, Any], cases: Sequence[Case]) -> dict[str, Any]:
    """Score a saved report again with the current cases.yaml, without calling the model."""
    by_name = {case.name: case for case in cases}
    records = []
    for record in report["results"]:
        findings = [Finding.model_validate(f) for f in record["findings"]]
        updated = dict(record)
        case = by_name[record["case"]]
        updated["group"] = case.group
        updated.update(_score_fields(score(case.expected, findings, case.acceptable)))
        records.append(updated)
    return {**report, "totals": summarize(records), "results": records}


# --- reporting ----------------------------------------------------------------------


def summarize(records: Sequence[dict[str, Any]]) -> dict[str, Any]:
    totals = _metrics(records)
    groups = sorted({r.get("group", "basic") for r in records})
    if len(groups) > 1:
        totals["by_group"] = {
            g: _metrics([r for r in records if r.get("group", "basic") == g]) for g in groups
        }
    return totals


def _metrics(records: Sequence[dict[str, Any]]) -> dict[str, Any]:
    with_expected = [r for r in records if r["kind"] != "clean"]
    clean = [r for r in records if r["kind"] == "clean"]
    finished = [r for r in records if r["error"] is None]
    expected = sum(r["hits"] + r["misses"] for r in with_expected)
    hits = sum(r["hits"] for r in with_expected)
    rule_expected = sum(r["rule_id_expected"] for r in records)
    costs = [r["cost_usd"] for r in finished if r.get("cost_usd") is not None]
    # Results saved before tool counting existed have no "tool_calls".
    counted = [r for r in finished if "tool_calls" in r]
    return {
        "runs": len(records),
        "errors": len(records) - len(finished),
        "expected_findings": expected,
        "hits": hits,
        "recall": _ratio(hits, expected),
        "rule_id_accuracy": _ratio(sum(r["rule_id_correct"] for r in records), rule_expected),
        "false_positives": sum(r["false_positives"] for r in records),
        "accepted": sum(r.get("accepted", 0) for r in records),
        "clean_false_positives": sum(r["false_positives"] for r in clean),
        "clean_questions": sum(r["extra_questions"] for r in clean),
        "clean_runs": len(clean),
        "runs_with_tests": _ratio(
            sum(r["tool_calls"].get("run_tests", 0) > 0 for r in counted), len(counted)
        ),
        "avg_cost_usd": round(sum(costs) / len(costs), 5) if costs else None,
        "total_cost_usd": round(sum(costs), 4) if costs else None,
        "avg_duration_seconds": _avg(r["duration_seconds"] for r in finished),
        "avg_steps": _avg(r["steps"] for r in finished),
    }


def _ratio(numerator: int, denominator: int) -> float | None:
    return round(numerator / denominator, 3) if denominator else None


def _avg(values: Any) -> float | None:
    values = list(values)
    return round(sum(values) / len(values), 1) if values else None


def format_table(records: Sequence[dict[str, Any]], totals: dict[str, Any]) -> str:
    header = (
        f"{'case':<26} {'group':<5} {'run':>3} {'hit':>3} {'miss':>4} {'FP':>3} {'Q+':>3} "
        f"{'ok':>2} {'rule':>4} {'steps':>5} {'tests':>5} {'in/out tokens':>15} "
        f"{'cost $':>8} {'time s':>6}"
    )
    lines = [header, "-" * len(header)]
    for r in records:
        group = r.get("group", "basic")
        if r["error"]:
            lines.append(f"{r['case']:<26} {group:<5} {r['run']:>3}  ERROR {r['error']}")
            continue
        rule = f"{r['rule_id_correct']}/{r['rule_id_expected']}" if r["rule_id_expected"] else "-"
        cost = f"{r['cost_usd']:.4f}" if r["cost_usd"] is not None else "?"
        tests = r["tool_calls"].get("run_tests", 0) if "tool_calls" in r else "?"
        tokens = f"{r['input_tokens']}/{r['output_tokens']}"
        lines.append(
            f"{r['case']:<26} {group:<5} {r['run']:>3} {r['hits']:>3} {r['misses']:>4} "
            f"{r['false_positives']:>3} {r['extra_questions']:>3} {r.get('accepted', 0):>2} "
            f"{rule:>4} {r['steps']:>5} {tests:>5} {tokens:>15} {cost:>8} "
            f"{r['duration_seconds']:>6}"
        )
    lines += ["", "FP = unmatched bugs, Q+ = unmatched questions, ok = acceptable, "
              "tests = run_tests calls", ""]
    lines += _format_totals("all cases", totals)
    for group, metrics in totals.get("by_group", {}).items():
        lines += ["", *_format_totals(f"{group} cases", metrics)]
    return "\n".join(lines)


def _format_totals(title: str, t: dict[str, Any]) -> list[str]:
    return [
        f"== {title} ({t['runs']} runs)",
        f"recall:                 {t['hits']}/{t['expected_findings']} = {t['recall']}",
        f"rule_id accuracy:       {t['rule_id_accuracy']} (of hits that expect a rule)",
        f"false positives (bugs): {t['false_positives']} total, "
        f"{t['clean_false_positives']} on {t['clean_runs']} clean runs "
        f"({t['accepted']} acceptable not counted)",
        f"questions on clean PRs: {t['clean_questions']}",
        f"runs that ran tests:    {t['runs_with_tests']}",
        f"avg cost:               ${t['avg_cost_usd']} (total ${t['total_cost_usd']})",
        f"avg duration:           {t['avg_duration_seconds']} s, avg steps {t['avg_steps']}",
        f"errors:                 {t['errors']} of {t['runs']} runs",
    ]


def _sha(repo: Path, ref: str) -> str:
    try:
        return _git(repo, "rev-parse", "--short", ref).decode().strip()
    except subprocess.CalledProcessError:
        return "unknown"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Score review-bot against the eval cases.")
    parser.add_argument("--rescore", type=Path, metavar="RESULTS_JSON",
                        help="score a saved result again with the current cases.yaml (no API)")
    parser.add_argument("--repo", type=Path, help="demo-service repository")
    parser.add_argument("--base", default="main", help="base branch of every case")
    parser.add_argument("--runs", type=int, default=1, help="runs per case (output varies)")
    parser.add_argument("--jobs", type=int, default=4, help="runs in parallel")
    parser.add_argument("--model", help="override REVIEWBOT_MODEL")
    parser.add_argument("--case", action="append", help="only these cases (repeatable)")
    parser.add_argument("--verbose", action="store_true", help="log every step and tool call")
    args = parser.parse_args(argv)

    if args.rescore:
        report = rescore(json.loads(args.rescore.read_text(encoding="utf-8")), load_cases())
        print(format_table(report["results"], report["totals"]))
        out = args.rescore.with_name(f"{args.rescore.stem}-rescored.json")
        out.write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        print(f"\nsaved {out}")
        return 0
    if args.repo is None:
        parser.error("--repo is required")

    setup_logging()
    if not args.verbose:
        logging.getLogger("reviewbot").setLevel(logging.WARNING)
    repo = args.repo.resolve()
    cases = load_cases()
    if args.case:
        cases = [c for c in cases if c.name in set(args.case)]
    config = load_config(os.environ)
    if args.model:
        config = dataclasses.replace(config, model=args.model)
    client = anthropic.Anthropic(api_key=config.anthropic_api_key)
    rules = _git(repo, "show", f"{args.base}:{RULES_PATH.as_posix()}").decode("utf-8")

    started_at = datetime.now(UTC)
    jobs = [(case, run) for case in cases for run in range(1, args.runs + 1)]
    records = []
    with ThreadPoolExecutor(max_workers=args.jobs) as pool:
        futures = [
            pool.submit(run_case, case, run, repo, args.base, rules, config, client)
            for case, run in jobs
        ]
        for future in as_completed(futures):
            record = future.result()
            records.append(record)
            status = record["error"] or f"hit {record['hits']} miss {record['misses']} " \
                f"FP {record['false_positives']}"
            print(f"[{len(records)}/{len(jobs)}] {record['case']} #{record['run']}: {status}",
                  file=sys.stderr)

    order = {case.name: i for i, case in enumerate(cases)}
    records.sort(key=lambda r: (order[r["case"]], r["run"]))
    totals = summarize(records)
    print(format_table(records, totals))

    RESULTS_DIR.mkdir(exist_ok=True)
    out = RESULTS_DIR / f"{started_at:%Y%m%dT%H%M%SZ}.json"
    report = {
        "started_at": started_at.isoformat(),
        "model": config.model,
        "runs_per_case": args.runs,
        "test_command": config.test_command,
        "max_steps": config.max_steps,
        "reviewbot_commit": _sha(EVAL_DIR.parent, "HEAD"),
        "demo_base_commit": _sha(repo, args.base),
        "totals": totals,
        "results": records,
    }
    out.write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print(f"\nsaved {out.relative_to(EVAL_DIR.parent)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
