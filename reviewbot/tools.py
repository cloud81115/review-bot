"""Tools the review agent can call, plus their Anthropic tool definitions.

read_file, search_code and list_dir are read-only. run_tests executes the repository's
tests (and therefore the PR's code); it is offered only when a test command is
configured. Every path is resolved and must stay inside the repo root. Outputs are
capped so a single tool call cannot flood the model's context. Tool failures are
returned to the model as error results (not raised), so it can correct itself.
"""

import os
import shlex
import shutil
import signal
import subprocess
import sys
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from reviewbot.config import Config


class ToolError(Exception):
    """An expected failure that is reported back to the model."""


@dataclass(frozen=True)
class ToolContext:
    repo_root: Path
    config: Config

    @classmethod
    def create(cls, repo_root: Path, config: Config) -> "ToolContext":
        root = repo_root.resolve()
        if not root.is_dir():
            raise ValueError(f"repo root is not a directory: {repo_root}")
        return cls(repo_root=root, config=config)


@dataclass(frozen=True)
class ToolResult:
    content: str
    is_error: bool = False


def resolve_in_repo(repo_root: Path, path: str) -> Path:
    """Resolve `path` relative to the repo root; reject anything that escapes it.

    `resolve()` follows symlinks and collapses `..`, so a symlink pointing outside the
    repo is rejected too. `is_relative_to` compares path components, so a sibling such
    as `/repo-evil` does not pass as being inside `/repo`.
    """
    if Path(path).is_absolute():
        raise ToolError(f"path must be relative to the repo root: {path}")
    resolved = (repo_root / path).resolve()
    if not resolved.is_relative_to(repo_root):
        raise ToolError(f"path is outside the repository: {path}")
    return resolved


def _display_path(repo_root: Path, resolved: Path) -> str:
    return resolved.relative_to(repo_root).as_posix() or "."


# --- read_file ---------------------------------------------------------------------


def read_file(
    ctx: ToolContext, path: str, start_line: int | None = None, end_line: int | None = None
) -> str:
    cfg = ctx.config
    file_path = resolve_in_repo(ctx.repo_root, path)
    if not file_path.is_file():
        raise ToolError(f"not a file: {path}")
    if file_path.stat().st_size > cfg.read_file_max_bytes:
        raise ToolError(f"file is larger than {cfg.read_file_max_bytes} bytes; use search_code")

    data = file_path.read_bytes()
    if b"\0" in data[:8192]:
        raise ToolError(f"binary file: {path}")
    lines = data.decode("utf-8", errors="replace").splitlines()
    total = len(lines)

    start = start_line or 1
    if start < 1:
        raise ToolError("start_line must be >= 1")
    if total and start > total:
        raise ToolError(f"start_line {start} is past the end of the file ({total} lines)")
    end = min(end_line or total, total, start + cfg.read_file_max_lines - 1)
    if end < start and total:
        raise ToolError("end_line must be >= start_line")

    header = f"{_display_path(ctx.repo_root, file_path)} (lines {start}-{end} of {total})"
    out = [header]
    used = len(header)
    for number in range(start, end + 1):
        numbered = f"{number:>5}  {lines[number - 1]}"
        if used + len(numbered) > cfg.read_file_max_chars:
            end = number - 1
            break
        out.append(numbered)
        used += len(numbered) + 1

    if end < total:
        out.append(f"[truncated: call read_file with start_line={end + 1} to continue]")
    return "\n".join(out)


# --- search_code -------------------------------------------------------------------


def search_code(ctx: ToolContext, pattern: str, path_glob: str | None = None) -> str:
    rg = shutil.which("rg")
    if rg is None:
        raise ToolError("ripgrep (rg) is not installed")

    cmd = [
        rg,
        "--line-number",
        "--no-heading",
        "--color=never",
        "--hidden",  # include .github/, .reviewbot/ ...
        "--glob=!.git",
        "--max-columns=300",
        "--max-columns-preview",
        "--regexp",
        pattern,  # passed via --regexp so a leading "-" is not read as a flag
    ]
    if path_glob:
        cmd += ["--glob", path_glob]
    cmd += ["--", "."]

    try:
        proc = subprocess.run(
            cmd,
            cwd=ctx.repo_root,
            capture_output=True,
            text=True,
            stdin=subprocess.DEVNULL,
            timeout=ctx.config.tool_timeout_seconds,
        )
    except subprocess.TimeoutExpired:
        raise ToolError(f"search timed out after {ctx.config.tool_timeout_seconds}s") from None

    if proc.returncode == 1:
        return "No matches."
    if proc.returncode != 0:
        raise ToolError(f"ripgrep failed: {proc.stderr.strip()[:500]}")

    matches = [line.removeprefix("./") for line in proc.stdout.splitlines()]
    limit = ctx.config.search_max_results
    shown = matches[:limit]
    if len(matches) > limit:
        shown.append(f"[truncated: {len(matches)} matches, showing first {limit}]")
    return "\n".join(shown)


# --- list_dir ----------------------------------------------------------------------


def list_dir(ctx: ToolContext, path: str = ".") -> str:
    dir_path = resolve_in_repo(ctx.repo_root, path)
    if not dir_path.is_dir():
        raise ToolError(f"not a directory: {path}")

    entries = sorted(
        (p for p in dir_path.iterdir() if p.name != ".git"),
        key=lambda p: (not p.is_dir(), p.name),
    )
    limit = ctx.config.list_dir_max_entries
    names = [f"{p.name}/" if p.is_dir() else p.name for p in entries[:limit]]
    if len(entries) > limit:
        names.append(f"[truncated: {len(entries)} entries, showing first {limit}]")
    header = f"{_display_path(ctx.repo_root, dir_path)}/"
    return "\n".join([header, *names]) if names else f"{header}\n(empty)"


# --- run_tests ---------------------------------------------------------------------

PROBE_PREFIX = "test_reviewbot_probe_"

# Only these variables reach the test process. An allowlist, not a denylist, so secrets
# we do not know about (ANTHROPIC_API_KEY, GITHUB_TOKEN, ACTIONS_* tokens) stay out.
_TEST_ENV_ALLOWLIST = ("PATH", "HOME", "USER", "LANG", "LC_ALL", "LC_CTYPE", "TMPDIR", "CI")

_PYTEST_EXIT_CODES = {
    0: "all tests passed",
    1: "some tests failed",
    2: "interrupted",
    3: "internal error",
    4: "usage error",
    5: "no tests collected",
}


def run_tests(ctx: ToolContext, target: str, test_code: str | None = None) -> str:
    cfg = ctx.config
    if not cfg.test_command:
        raise ToolError("run_tests is not enabled for this repository")
    if target.startswith("-"):
        raise ToolError("target must be a test path or node id, not a pytest option")
    path = resolve_in_repo(ctx.repo_root, target.split("::", 1)[0])
    if not path.exists():
        raise ToolError(f"no such test path: {target}")

    probe: Path | None = None
    if test_code is not None:
        if len(test_code) > cfg.test_code_max_chars:
            raise ToolError(f"test_code is longer than {cfg.test_code_max_chars} characters")
        if "::" in target:
            raise ToolError("with test_code, target must be a test directory or file")
        # Next to the target, so the directory's conftest.py fixtures apply.
        directory = path if path.is_dir() else path.parent
        probe = directory / f"{PROBE_PREFIX}{uuid.uuid4().hex[:8]}.py"
        probe.write_text(test_code, encoding="utf-8")
        target = probe.relative_to(ctx.repo_root).as_posix()

    try:
        return _run_pytest(ctx, target)
    finally:
        if probe is not None:
            probe.unlink(missing_ok=True)


def _run_pytest(ctx: ToolContext, target: str) -> str:
    cfg = ctx.config
    cmd = [
        *shlex.split(cfg.test_command),
        target,
        "-q",
        "--no-header",
        "--color=no",
        "-p",
        "no:cacheprovider",  # do not write .pytest_cache into the checkout
    ]
    # A new session makes the test run its own process group, so a timeout can kill
    # everything it started (`uv run` -> python -> pytest), not just the first process.
    proc = subprocess.Popen(
        cmd,
        cwd=ctx.repo_root,
        env=_test_env(),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        start_new_session=True,
    )
    try:
        output, _ = proc.communicate(timeout=cfg.test_timeout_seconds)
    except subprocess.TimeoutExpired:
        os.killpg(proc.pid, signal.SIGKILL)
        output, _ = proc.communicate()
        raise ToolError(
            f"tests timed out after {cfg.test_timeout_seconds:.0f}s; partial output:\n"
            + _truncate_middle(output, cfg.test_output_max_chars)
        ) from None

    meaning = _PYTEST_EXIT_CODES.get(proc.returncode, "unknown")
    return (
        f"$ {shlex.join(cmd)}\n"
        f"exit code: {proc.returncode} ({meaning})\n\n"
        + _truncate_middle(output, cfg.test_output_max_chars)
    )


def _test_env() -> dict[str, str]:
    env = {name: os.environ[name] for name in _TEST_ENV_ALLOWLIST if name in os.environ}
    # Drop the bot's own virtualenv from PATH so "python" means the target's Python.
    if "PATH" in env and sys.prefix != sys.base_prefix:
        own_bin = str(Path(sys.prefix) / "bin")
        env["PATH"] = os.pathsep.join(p for p in env["PATH"].split(os.pathsep) if p != own_bin)
    return env


def _truncate_middle(text: str, limit: int) -> str:
    """Keep the start and, mostly, the end: pytest prints failures and the summary last."""
    if len(text) <= limit:
        return text
    head = limit // 5
    tail = limit - head
    omitted = len(text) - head - tail
    return f"{text[:head]}\n[... {omitted} characters omitted ...]\n{text[-tail:]}"


# --- dispatch ----------------------------------------------------------------------


def _str_arg(args: dict[str, Any], name: str, required: bool = True) -> str | None:
    value = args.get(name)
    if value is None:
        if required:
            raise ToolError(f"missing required argument: {name}")
        return None
    if not isinstance(value, str) or (required and not value):
        raise ToolError(f"argument {name} must be a non-empty string")
    return value


def _int_arg(args: dict[str, Any], name: str) -> int | None:
    value = args.get(name)
    if value is None:
        return None
    if not isinstance(value, int) or isinstance(value, bool):
        raise ToolError(f"argument {name} must be an integer")
    return value


_HANDLERS: dict[str, Callable[[ToolContext, dict[str, Any]], str]] = {
    "read_file": lambda ctx, a: read_file(
        ctx, _str_arg(a, "path"), _int_arg(a, "start_line"), _int_arg(a, "end_line")
    ),
    "search_code": lambda ctx, a: search_code(
        ctx, _str_arg(a, "pattern"), _str_arg(a, "path_glob", required=False)
    ),
    "list_dir": lambda ctx, a: list_dir(ctx, _str_arg(a, "path", required=False) or "."),
    "run_tests": lambda ctx, a: run_tests(
        ctx, _str_arg(a, "target"), _str_arg(a, "test_code", required=False)
    ),
}


def execute_tool(ctx: ToolContext, name: str, args: dict[str, Any]) -> ToolResult:
    handler = _HANDLERS.get(name)
    if handler is None or (name == "run_tests" and not ctx.config.test_command):
        return ToolResult(f"Error: unknown tool {name!r}", is_error=True)
    if not isinstance(args, dict):
        return ToolResult("Error: tool input must be an object", is_error=True)
    try:
        return ToolResult(handler(ctx, args))
    except ToolError as exc:
        return ToolResult(f"Error: {exc}", is_error=True)
    except OSError as exc:  # permission denied, file vanished, ...
        return ToolResult(f"Error: {exc.strerror or exc}", is_error=True)


_READ_ONLY_TOOLS: list[dict[str, Any]] = [
    {
        "name": "read_file",
        "description": (
            "Read a text file from the repository (the PR's new version). Lines are "
            "prefixed with their line numbers; use these numbers in findings. Output is "
            "capped at a few hundred lines per call; use start_line/end_line to page."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "Path relative to the repo root."},
                "start_line": {"type": "integer", "minimum": 1},
                "end_line": {"type": "integer", "minimum": 1},
            },
            "required": ["path"],
            "additionalProperties": False,
        },
    },
    {
        "name": "search_code",
        "description": (
            "Search the repository with ripgrep (Rust regex syntax). Returns matching "
            "lines as path:line:text, capped in number. Use it to find callers, "
            "definitions, and similar code."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "pattern": {"type": "string", "description": "Regular expression."},
                "path_glob": {
                    "type": "string",
                    "description": "Optional glob to restrict files, e.g. 'app/**/*.py'.",
                },
            },
            "required": ["pattern"],
            "additionalProperties": False,
        },
    },
    {
        "name": "list_dir",
        "description": "List a directory in the repository. Directories end with '/'.",
        "input_schema": {
            "type": "object",
            "properties": {
                "path": {
                    "type": "string",
                    "description": "Directory relative to the repo root; defaults to '.'.",
                },
            },
            "additionalProperties": False,
        },
    },
]

_RUN_TESTS_TOOL: dict[str, Any] = {
    "name": "run_tests",
    "description": (
        "Run the repository's tests with pytest and return the exit code and output. "
        "Use it to prove a suspected bug. `target` is a test file, directory, or node "
        "id (e.g. 'tests/test_orders.py::test_cancel'). To reproduce a bug no existing "
        "test covers, pass `test_code`: a complete pytest module that is written next to "
        "`target` (so that directory's conftest.py fixtures apply), run, then deleted. "
        "Only pytest can be run; tests have a timeout and the output is truncated."
    ),
    "input_schema": {
        "type": "object",
        "properties": {
            "target": {
                "type": "string",
                "description": "Test file, directory, or node id, relative to the repo root.",
            },
            "test_code": {
                "type": "string",
                "description": "Optional source of a new pytest module to run instead.",
            },
        },
        "required": ["target"],
        "additionalProperties": False,
    },
}


def tool_definitions(config: Config) -> list[dict[str, Any]]:
    """The tools offered to the model; run_tests only when a test command is configured."""
    if config.test_command:
        return [*_READ_ONLY_TOOLS, _RUN_TESTS_TOOL]
    return list(_READ_ONLY_TOOLS)
