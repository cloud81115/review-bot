import os
import shutil
from pathlib import Path

import pytest

from reviewbot.config import Config
from reviewbot.tools import (
    ToolContext,
    ToolError,
    execute_tool,
    list_dir,
    read_file,
    resolve_in_repo,
    search_code,
)


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    (root / "app").mkdir(parents=True)
    (root / "app" / "orders.py").write_text("def total():\n    return 42\n")
    (root / ".github").mkdir()
    (root / ".github" / "ci.yml").write_text("name: ci\n")
    (root / ".git").mkdir()
    (root / ".git" / "config").write_text("secret = total\n")
    (tmp_path / "outside.txt").write_text("outside secret\n")
    (tmp_path / "repo-evil").mkdir()
    (tmp_path / "repo-evil" / "x.txt").write_text("evil\n")
    return root


@pytest.fixture
def ctx(repo: Path) -> ToolContext:
    return ToolContext.create(repo, Config())


# --- path sandbox ------------------------------------------------------------------


def test_resolve_allows_paths_inside_repo(ctx: ToolContext) -> None:
    assert resolve_in_repo(ctx.repo_root, "app/orders.py") == ctx.repo_root / "app" / "orders.py"
    assert resolve_in_repo(ctx.repo_root, "app/../app/orders.py").name == "orders.py"
    assert resolve_in_repo(ctx.repo_root, ".") == ctx.repo_root


@pytest.mark.parametrize(
    "path",
    [
        "../outside.txt",
        "app/../../outside.txt",
        "../repo-evil/x.txt",  # sibling whose name starts with the repo's name
    ],
)
def test_resolve_rejects_parent_traversal(ctx: ToolContext, path: str) -> None:
    with pytest.raises(ToolError, match="outside the repository"):
        resolve_in_repo(ctx.repo_root, path)


def test_resolve_rejects_absolute_path(ctx: ToolContext, repo: Path) -> None:
    with pytest.raises(ToolError, match="relative"):
        resolve_in_repo(ctx.repo_root, str(repo / "app" / "orders.py"))
    with pytest.raises(ToolError, match="relative"):
        resolve_in_repo(ctx.repo_root, "/etc/passwd")


def test_resolve_rejects_symlink_escaping_repo(ctx: ToolContext, repo: Path) -> None:
    os.symlink(repo.parent / "outside.txt", repo / "link.txt")
    os.symlink(repo.parent, repo / "linkdir")

    with pytest.raises(ToolError, match="outside the repository"):
        resolve_in_repo(ctx.repo_root, "link.txt")
    with pytest.raises(ToolError, match="outside the repository"):
        resolve_in_repo(ctx.repo_root, "linkdir/outside.txt")


@pytest.mark.parametrize(
    ("tool", "args"),
    [
        ("read_file", {"path": "../outside.txt"}),
        ("list_dir", {"path": ".."}),
        ("read_file", {"path": "/etc/passwd"}),
    ],
)
def test_tools_report_sandbox_violation_as_error(ctx: ToolContext, tool: str, args: dict) -> None:
    result = execute_tool(ctx, tool, args)

    assert result.is_error
    assert "outside secret" not in result.content


# --- read_file ---------------------------------------------------------------------


def test_read_file_numbers_lines(ctx: ToolContext) -> None:
    out = read_file(ctx, "app/orders.py")

    assert out.splitlines() == [
        "app/orders.py (lines 1-2 of 2)",
        "    1  def total():",
        "    2      return 42",
    ]


def test_read_file_range(ctx: ToolContext, repo: Path) -> None:
    (repo / "big.py").write_text("".join(f"line {i}\n" for i in range(1, 101)))

    out = read_file(ctx, "big.py", start_line=10, end_line=12)

    assert out.splitlines()[1:4] == ["   10  line 10", "   11  line 11", "   12  line 12"]
    assert "start_line=13" in out


def test_read_file_truncates_by_lines(repo: Path) -> None:
    (repo / "big.py").write_text("".join(f"line {i}\n" for i in range(1, 101)))
    ctx = ToolContext.create(repo, Config(read_file_max_lines=10))

    out = read_file(ctx, "big.py")

    assert "(lines 1-10 of 100)" in out
    assert "   11  " not in out
    assert out.endswith("[truncated: call read_file with start_line=11 to continue]")


def test_read_file_truncates_by_chars(repo: Path) -> None:
    (repo / "wide.py").write_text("".join("x" * 100 + "\n" for _ in range(50)))
    ctx = ToolContext.create(repo, Config(read_file_max_chars=500))

    out = read_file(ctx, "wide.py")

    assert len(out) < 700
    assert "[truncated: call read_file with start_line=" in out


def test_read_file_rejects_binary_and_missing(ctx: ToolContext, repo: Path) -> None:
    (repo / "img.png").write_bytes(b"\x89PNG\x00\x00data")

    with pytest.raises(ToolError, match="binary"):
        read_file(ctx, "img.png")
    with pytest.raises(ToolError, match="not a file"):
        read_file(ctx, "missing.py")


def test_read_file_rejects_start_past_end(ctx: ToolContext) -> None:
    with pytest.raises(ToolError, match="past the end"):
        read_file(ctx, "app/orders.py", start_line=50)


# --- list_dir ----------------------------------------------------------------------


def test_list_dir_lists_dirs_first_and_hides_git(ctx: ToolContext) -> None:
    out = list_dir(ctx, ".")

    assert out.splitlines() == ["./", ".github/", "app/"]


def test_list_dir_truncates(repo: Path) -> None:
    for i in range(5):
        (repo / f"f{i}.txt").write_text("")
    ctx = ToolContext.create(repo, Config(list_dir_max_entries=3))

    out = list_dir(ctx, ".")

    assert "[truncated: 7 entries, showing first 3]" in out


# --- search_code -------------------------------------------------------------------

requires_rg = pytest.mark.skipif(shutil.which("rg") is None, reason="ripgrep not installed")


@requires_rg
def test_search_code_finds_matches_including_hidden_dirs(ctx: ToolContext) -> None:
    assert search_code(ctx, r"def total") == "app/orders.py:1:def total():"
    assert search_code(ctx, r"name: ci") == ".github/ci.yml:1:name: ci"


@requires_rg
def test_search_code_skips_git_dir_and_handles_no_match(ctx: ToolContext) -> None:
    assert ".git/" not in search_code(ctx, "total")
    assert search_code(ctx, "no_such_symbol_anywhere") == "No matches."


@requires_rg
def test_search_code_glob_and_leading_dash_pattern(ctx: ToolContext, repo: Path) -> None:
    (repo / "notes.md").write_text("--verbose flag\n")

    assert search_code(ctx, "--verbose") == "notes.md:1:--verbose flag"
    assert search_code(ctx, "total", path_glob="*.md") == "No matches."


@requires_rg
def test_search_code_truncates(repo: Path) -> None:
    (repo / "many.py").write_text("".join(f"hit {i}\n" for i in range(20)))
    ctx = ToolContext.create(repo, Config(search_max_results=5))

    out = search_code(ctx, "hit")

    assert len(out.splitlines()) == 6
    assert out.endswith("[truncated: 20 matches, showing first 5]")


@requires_rg
def test_search_code_bad_regex_is_error(ctx: ToolContext) -> None:
    result = execute_tool(ctx, "search_code", {"pattern": "("})

    assert result.is_error
    assert "ripgrep failed" in result.content


# --- dispatch ----------------------------------------------------------------------


def test_execute_tool_unknown_tool_and_bad_args(ctx: ToolContext) -> None:
    assert execute_tool(ctx, "delete_repo", {}).is_error
    assert execute_tool(ctx, "read_file", {}).content == "Error: missing required argument: path"
    assert execute_tool(ctx, "read_file", {"path": "app/orders.py", "start_line": "1"}).is_error


def test_execute_tool_success(ctx: ToolContext) -> None:
    result = execute_tool(ctx, "list_dir", {})

    assert not result.is_error
    assert "app/" in result.content
