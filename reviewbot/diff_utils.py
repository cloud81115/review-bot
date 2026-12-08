"""Parse a unified diff (git format) and work out which new-file lines are commentable.

GitHub accepts inline review comments on the RIGHT side only on lines that appear in a
diff hunk: added lines and context lines. Everything else must go into the summary.

Hunk bodies are consumed by counting the line totals from the `@@ -a,b +c,d @@` header
rather than by looking at line prefixes, because a removed line whose content starts
with "-- " appears as "--- ..." and would otherwise be mistaken for a file header.
"""

import re
from collections.abc import Iterator
from dataclasses import dataclass, field

_HUNK_HEADER = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")


@dataclass
class FileDiff:
    path: str  # path in the new version (old path for deleted files)
    old_path: str | None = None  # set when the file was renamed
    status: str = "modified"  # added | deleted | modified | renamed
    added_lines: set[int] = field(default_factory=set)
    commentable_lines: set[int] = field(default_factory=set)


def _hunk_lines(diff_text: str) -> Iterator[tuple[str, int | None, bool]]:
    """Yield (line, new_line_number, in_hunk_body) for every line of the diff.

    `new_line_number` is set for added and context lines inside a hunk body; it is None
    for removed lines, "\\ No newline" markers, and everything outside hunk bodies.
    """
    old_remaining = new_remaining = 0
    new_line = 0

    for line in diff_text.splitlines():
        if old_remaining > 0 or new_remaining > 0:
            marker = line[:1]
            if marker == "\\":  # "\ No newline at end of file"
                yield line, None, True
            elif marker == "+":
                yield line, new_line, True
                new_line += 1
                new_remaining -= 1
            elif marker == "-":
                yield line, None, True
                old_remaining -= 1
            else:  # context; some tools strip the leading space of empty lines
                yield line, new_line, True
                new_line += 1
                old_remaining -= 1
                new_remaining -= 1
            continue

        yield line, None, False
        if match := _HUNK_HEADER.match(line):
            old_remaining = int(match.group(2) or "1")
            new_line = int(match.group(3))
            new_remaining = int(match.group(4) or "1")


def parse_diff(diff_text: str) -> dict[str, FileDiff]:
    files: dict[str, FileDiff] = {}
    current: FileDiff | None = None

    for line, number, in_hunk in _hunk_lines(diff_text):
        if in_hunk:
            if number is not None:
                current.commentable_lines.add(number)
                if line.startswith("+"):
                    current.added_lines.add(number)
            continue

        if line.startswith("diff --git "):
            current = _start_file(line)
            files[current.path] = current
        elif current is None or line.startswith("\\"):
            continue
        elif line.startswith("new file mode"):
            current.status = "added"
        elif line.startswith("deleted file mode"):
            current.status = "deleted"
        elif line.startswith("rename from "):
            current.old_path = line.removeprefix("rename from ")
            current.status = "renamed"
        elif line.startswith("rename to "):
            current = _rekey(files, current, line.removeprefix("rename to "))
        elif line.startswith("--- "):
            if current.status == "deleted":
                current = _rekey(files, current, _strip_prefix(line[4:], "a/"))
        elif line.startswith("+++ "):
            if line[4:] != "/dev/null":
                current = _rekey(files, current, _strip_prefix(line[4:], "b/"))

    return files


def annotate_diff(diff_text: str) -> str:
    """Prefix each hunk line with its line number in the new file.

    Models are unreliable at counting lines from `@@` headers, so the prompt carries the
    numbers explicitly. Removed lines get a blank prefix (they have no new-file line);
    file and hunk headers are left as they are.
    """
    out = []
    for line, number, in_hunk in _hunk_lines(diff_text):
        if not in_hunk:
            out.append(line)
        elif number is None:
            out.append(f"{'':>6}{line}")
        else:
            out.append(f"{number:>5} {line}")
    return "\n".join(out)


def commentable(files: dict[str, FileDiff], path: str, line: int) -> bool:
    file_diff = files.get(path)
    return file_diff is not None and line in file_diff.commentable_lines


def _start_file(header: str) -> FileDiff:
    # "diff --git a/<old> b/<new>": a fallback name for diffs with no ---/+++ lines
    # (binary files, pure renames). Later headers refine it.
    rest = header.removeprefix("diff --git ")
    split_at = rest.rfind(" b/")
    new_path = rest[split_at + 3 :] if split_at != -1 else rest
    return FileDiff(path=new_path)


def _rekey(files: dict[str, FileDiff], current: FileDiff, path: str) -> FileDiff:
    if path != current.path:
        files.pop(current.path, None)
        current.path = path
        files[path] = current
    return current


def _strip_prefix(path: str, prefix: str) -> str:
    path = path.split("\t", 1)[0]  # some diff tools append "\t<timestamp>"
    return path.removeprefix(prefix)
