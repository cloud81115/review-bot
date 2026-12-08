"""Read-only tools the review agent can call, plus their Anthropic tool definitions.

Every path is resolved and must stay inside the repo root. Outputs are capped so a
single tool call cannot flood the model's context. Tool failures are returned to the
model as error results (not raised), so it can correct itself and continue.
"""

import shutil
import subprocess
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
}


def execute_tool(ctx: ToolContext, name: str, args: dict[str, Any]) -> ToolResult:
    handler = _HANDLERS.get(name)
    if handler is None:
        return ToolResult(f"Error: unknown tool {name!r}", is_error=True)
    if not isinstance(args, dict):
        return ToolResult("Error: tool input must be an object", is_error=True)
    try:
        return ToolResult(handler(ctx, args))
    except ToolError as exc:
        return ToolResult(f"Error: {exc}", is_error=True)
    except OSError as exc:  # permission denied, file vanished, ...
        return ToolResult(f"Error: {exc.strerror or exc}", is_error=True)


TOOL_DEFINITIONS: list[dict[str, Any]] = [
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
