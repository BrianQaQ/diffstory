"""Unified diff parser supporting renames, binaries, spaces/unicode paths, and hunk line maps."""

from __future__ import annotations

import re

from diffstory.git.noise import classify_file_noise, detect_language, is_test_file
from diffstory.models import ChangeType, DiffHunk, DiffLine, FileDiff

_DIFF_HEADER_RE = re.compile(r"^diff --git (?P<a>.+?) (?P<b>.+)$")
_HUNK_HEADER_RE = re.compile(
    r"^@@ -(?P<old_start>\d+)(?:,(?P<old_count>\d+))? \+(?P<new_start>\d+)(?:,(?P<new_count>\d+))? @@(?P<header>.*)$"
)


def _unquote_git_path(raw: str) -> str:
    """Decode Git C-style quoted paths (spaces, quotes, octal UTF-8 escapes)."""
    s = raw.strip()
    if len(s) >= 2 and s[0] == '"' and s[-1] == '"':
        inner = s[1:-1]
        out = bytearray()
        i = 0
        n = len(inner)
        while i < n:
            ch = inner[i]
            if ch == "\\" and i + 1 < n:
                nxt = inner[i + 1]
                if nxt in "01234567" and i + 3 < n and all(c in "01234567" for c in inner[i + 1 : i + 4]):
                    out.append(int(inner[i + 1 : i + 4], 8))
                    i += 4
                    continue
                esc_map = {
                    "n": b"\n",
                    "t": b"\t",
                    "r": b"\r",
                    "\\": b"\\",
                    '"': b'"',
                }
                if nxt in esc_map:
                    out.extend(esc_map[nxt])
                    i += 2
                    continue
            out.extend(ch.encode("utf-8"))
            i += 1
        s = out.decode("utf-8", errors="replace")
    return s


def _strip_ab_prefix(path: str) -> str:
    decoded = _unquote_git_path(path)
    if decoded.startswith(("a/", "b/")):
        return decoded[2:]
    return decoded


def _parse_diff_git_line(line: str) -> tuple[str, str] | None:
    """Parse `diff --git <a_path> <b_path>` even when paths contain spaces or quotes."""
    if not line.startswith("diff --git "):
        return None
    rest = line[len("diff --git ") :]
    # Handle quoted paths cleanly
    if rest.startswith('"'):
        end = 1
        while end < len(rest):
            if rest[end] == "\\" and end + 1 < len(rest):
                end += 2
                continue
            if rest[end] == '"':
                break
            end += 1
        a_part = rest[: end + 1]
        b_part = rest[end + 1 :].strip()
        return _strip_ab_prefix(a_part), _strip_ab_prefix(b_part)

    # For unquoted paths with spaces (even containing ` b/` inside directory names),
    # check all ` b/` split points for a symmetric `a/<rel> b/<rel>` match before falling back to rfind.
    marker = " b/"
    search_from = 0
    last_idx = -1
    while True:
        idx = rest.find(marker, search_from)
        if idx == -1:
            break
        last_idx = idx
        a_cand = _strip_ab_prefix(rest[:idx])
        b_cand = _strip_ab_prefix(rest[idx + 1 :])
        if a_cand == b_cand:
            return a_cand, b_cand
        search_from = idx + 1
    if last_idx != -1:
        return _strip_ab_prefix(rest[:last_idx]), _strip_ab_prefix(rest[last_idx + 1 :])

    m = _DIFF_HEADER_RE.match(line)
    if m:
        return _strip_ab_prefix(m.group("a")), _strip_ab_prefix(m.group("b"))
    return None


def parse_unified_diff(
    diff_text: str,
    ignore_patterns: list[str] | None = None,
) -> list[FileDiff]:
    """Parse raw `git diff` output into structured `FileDiff` entries."""
    if not diff_text or not diff_text.strip():
        return []

    raw_lines = diff_text.splitlines()
    blocks: list[list[str]] = []
    current: list[str] = []

    for line in raw_lines:
        if line.startswith("diff --git "):
            if current:
                blocks.append(current)
            current = [line]
        elif current:
            current.append(line)
    if current:
        blocks.append(current)

    results: list[FileDiff] = []
    for block in blocks:
        file_diff = _parse_file_block(block, ignore_patterns=ignore_patterns)
        if file_diff is not None:
            results.append(file_diff)
    return results


def _parse_file_block(
    lines: list[str],
    ignore_patterns: list[str] | None = None,
) -> FileDiff | None:
    parsed_header = _parse_diff_git_line(lines[0])
    if parsed_header is None:
        return None
    a_path, b_path = parsed_header

    change_type = ChangeType.MODIFIED
    old_path: str | None = None
    path = b_path
    is_binary = False
    hunks: list[DiffHunk] = []
    current_hunk: DiffHunk | None = None
    old_line = 0
    new_line = 0
    additions = 0
    deletions = 0

    for line in lines[1:]:
        if current_hunk is None:
            if line.startswith("new file mode"):
                change_type = ChangeType.ADDED
                continue
            if line.startswith("deleted file mode"):
                change_type = ChangeType.DELETED
                path = a_path
                continue
            if line.startswith("rename from "):
                change_type = ChangeType.RENAMED
                old_path = _unquote_git_path(line[len("rename from ") :])
                continue
            if line.startswith("rename to "):
                change_type = ChangeType.RENAMED
                path = _unquote_git_path(line[len("rename to ") :])
                continue
            if line.startswith("Binary files ") or line.startswith("GIT binary patch"):
                is_binary = True
                continue
            if line.startswith("--- "):
                raw_old = line[4:].strip()
                if raw_old == "/dev/null":
                    change_type = ChangeType.ADDED
                continue
            if line.startswith("+++ "):
                raw_new = line[4:].strip()
                if raw_new == "/dev/null":
                    change_type = ChangeType.DELETED
                    path = a_path
                else:
                    path = _strip_ab_prefix(raw_new)
                continue

        hunk_match = _HUNK_HEADER_RE.match(line)
        if hunk_match:
            old_start = int(hunk_match.group("old_start"))
            old_count = int(hunk_match.group("old_count") or "1")
            new_start = int(hunk_match.group("new_start"))
            new_count = int(hunk_match.group("new_count") or "1")
            header = hunk_match.group("header").strip()
            current_hunk = DiffHunk(
                old_start=old_start,
                old_count=old_count,
                new_start=new_start,
                new_count=new_count,
                header=header,
            )
            hunks.append(current_hunk)
            old_line = old_start
            new_line = new_start
            continue

        if current_hunk is not None:
            if line.startswith("\\ No newline at end of file"):
                continue
            if line.startswith("+"):
                current_hunk.lines.append(
                    DiffLine(kind="add", old_lineno=None, new_lineno=new_line, content=line[1:])
                )
                new_line += 1
                additions += 1
            elif line.startswith("-"):
                current_hunk.lines.append(
                    DiffLine(kind="del", old_lineno=old_line, new_lineno=None, content=line[1:])
                )
                old_line += 1
                deletions += 1
            elif line.startswith(" "):
                current_hunk.lines.append(
                    DiffLine(kind="context", old_lineno=old_line, new_lineno=new_line, content=line[1:])
                )
                old_line += 1
                new_line += 1
            elif line == "":
                # Blank context line where trailing space was stripped
                current_hunk.lines.append(
                    DiffLine(kind="context", old_lineno=old_line, new_lineno=new_line, content="")
                )
                old_line += 1
                new_line += 1

    if change_type == ChangeType.RENAMED and old_path is None:
        old_path = a_path

    file_diff = FileDiff(
        path=path,
        old_path=old_path,
        change_type=change_type,
        language=detect_language(path),
        is_binary=is_binary,
        is_test=is_test_file(path),
        additions=additions,
        deletions=deletions,
        hunks=hunks,
        patch_text="\n".join(lines),
    )
    is_noise, reason = classify_file_noise(file_diff, ignore_patterns=ignore_patterns)
    file_diff.is_noise = is_noise
    file_diff.noise_reason = reason
    return file_diff
