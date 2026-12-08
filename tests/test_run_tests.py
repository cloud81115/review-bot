"""run_tests runs real pytest subprocesses against a throwaway repository."""

import sys
from pathlib import Path

import pytest

from reviewbot.config import Config
from reviewbot.tools import (
    PROBE_PREFIX,
    ToolContext,
    ToolError,
    execute_tool,
    run_tests,
    tool_definitions,
)

PYTEST = f"{sys.executable} -m pytest"


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    tests = root / "tests"
    tests.mkdir(parents=True)
    (tests / "conftest.py").write_text(
        "import pytest\n\n@pytest.fixture\ndef price():\n    return 100\n"
    )
    (tests / "test_ok.py").write_text("def test_ok(price):\n    assert price == 100\n")
    (tests / "test_fail.py").write_text("def test_fail():\n    assert 1 + 1 == 3\n")
    (tmp_path / "outside_test.py").write_text("def test_outside():\n    pass\n")
    return root


def _ctx(repo: Path, **overrides) -> ToolContext:
    return ToolContext.create(repo, Config(test_command=PYTEST, **overrides))


def test_passing_tests(repo: Path) -> None:
    out = run_tests(_ctx(repo), "tests/test_ok.py")

    assert "exit code: 0 (all tests passed)" in out
    assert "1 passed" in out


def test_failing_test_is_a_result_not_an_error(repo: Path) -> None:
    result = execute_tool(_ctx(repo), "run_tests", {"target": "tests/test_fail.py"})

    assert not result.is_error
    assert "exit code: 1 (some tests failed)" in result.content
    assert "assert 1 + 1 == 3" in result.content


def test_node_id(repo: Path) -> None:
    out = run_tests(_ctx(repo), "tests/test_ok.py::test_ok")

    assert "1 passed" in out


def test_probe_code_uses_conftest_and_is_deleted(repo: Path) -> None:
    code = "def test_probe(price):\n    assert price * 2 == 201\n"

    out = run_tests(_ctx(repo), "tests", test_code=code)

    assert "exit code: 1" in out
    assert "assert (100 * 2) == 201" in out  # the conftest fixture was available
    assert not list((repo / "tests").glob(f"{PROBE_PREFIX}*"))


def test_probe_is_deleted_even_on_timeout(repo: Path) -> None:
    code = "import time\n\ndef test_slow():\n    time.sleep(30)\n"

    with pytest.raises(ToolError, match="timed out after 1s"):
        run_tests(_ctx(repo, test_timeout_seconds=1), "tests/test_ok.py", test_code=code)

    assert not list((repo / "tests").glob(f"{PROBE_PREFIX}*"))


def test_secrets_are_not_passed_to_tests(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-secret")
    monkeypatch.setenv("GITHUB_TOKEN", "ghs_secret")
    monkeypatch.setenv("ACTIONS_RUNTIME_TOKEN", "runtime_secret")
    code = (
        "import os\n\n"
        "def test_env():\n"
        "    leaked = [k for k in ('ANTHROPIC_API_KEY', 'GITHUB_TOKEN', 'ACTIONS_RUNTIME_TOKEN')"
        " if k in os.environ]\n"
        "    assert leaked == []\n"
    )

    out = run_tests(_ctx(repo), "tests", test_code=code)

    assert "exit code: 0" in out


@pytest.mark.parametrize(
    ("target", "match"),
    [
        ("-p evil_plugin", "not a pytest option"),
        ("--rootdir=/", "not a pytest option"),
        ("../outside_test.py", "outside the repository"),
        ("/etc/passwd", "relative"),
        ("tests/missing.py", "no such test path"),
    ],
)
def test_rejects_bad_targets(repo: Path, target: str, match: str) -> None:
    with pytest.raises(ToolError, match=match):
        run_tests(_ctx(repo), target)


def test_probe_rejects_node_id_and_oversized_code(repo: Path) -> None:
    with pytest.raises(ToolError, match="directory or file"):
        run_tests(_ctx(repo), "tests/test_ok.py::test_ok", test_code="def test_x(): pass")
    with pytest.raises(ToolError, match="longer than"):
        run_tests(_ctx(repo, test_code_max_chars=10), "tests", test_code="x" * 11)


def test_output_is_truncated_keeping_the_end(repo: Path) -> None:
    code = "def test_noisy():\n    print('x' * 50000)\n    assert False, 'THE END'\n"

    out = run_tests(_ctx(repo, test_output_max_chars=2000), "tests", test_code=code)

    assert "characters omitted" in out
    assert "THE END" in out  # the failure summary at the end survives
    assert len(out) < 2500


def test_disabled_without_test_command(repo: Path) -> None:
    ctx = ToolContext.create(repo, Config())

    assert [t["name"] for t in tool_definitions(ctx.config)] == [
        "read_file",
        "search_code",
        "list_dir",
    ]
    result = execute_tool(ctx, "run_tests", {"target": "tests"})
    assert result.is_error
    assert "unknown tool" in result.content


def test_offered_when_test_command_set(repo: Path) -> None:
    names = [t["name"] for t in tool_definitions(_ctx(repo).config)]

    assert names[-1] == "run_tests"
