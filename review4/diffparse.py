"""Diff parsing + hunk ledger for review-4.

Reuses planner_input.prepare() (diff pagination + file index) and enriches
each hunk with parsed line info (old/new line numbers, add/del/context).
This module only describes the diff; symbol extraction is the AST module's job.
"""
from __future__ import annotations

import re
import sys
from dataclasses import dataclass, field
from pathlib import Path

# planner_input.py lives at the repo root (reused infrastructure).
_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

import planner_input  # noqa: E402

from . import langspec  # noqa: E402


_HUNK_RE = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")
_PAGE_CHARS = 16000


@dataclass
class DiffLine:
    kind: str                  # add | del | ctx
    old_no: int | None         # 1-based old line number, or None
    new_no: int | None         # 1-based new line number, or None
    text: str                  # line content without the leading +/-/space


@dataclass
class Hunk:
    header: str
    pages: list[int]
    old_start: int
    old_count: int
    new_start: int
    new_count: int
    lines: list[DiffLine] = field(default_factory=list)

    def added_lines(self) -> list[DiffLine]:
        return [x for x in self.lines if x.kind == "add"]

    def removed_lines(self) -> list[DiffLine]:
        return [x for x in self.lines if x.kind == "del"]


@dataclass
class FileChange:
    base_path: str | None
    head_path: str | None
    change_type: str           # added | deleted | renamed | modified
    pages: list[int]
    hunks: list[Hunk] = field(default_factory=list)

    @property
    def path(self) -> str | None:
        return self.head_path or self.base_path


@dataclass
class DiffPacket:
    sha256: str
    characters: int
    bytes: int
    page_count: int
    pages: list[dict]
    files: list[FileChange] = field(default_factory=list)
    # Test files are excluded from review (2026-11-19 user decision):
    # they are dropped from `files` (no hunks, no verdicts, no facts) and
    # their sections are removed from `review_diff_text` (what the
    # reviewer shows the model). `dropped_test_files` keeps the audit
    # trail. sha256/characters/bytes still describe the ORIGINAL diff,
    # so report diff_sha identity is unchanged.
    dropped_test_files: list[str] = field(default_factory=list)
    review_diff_text: str = ""

    def changed_files(self) -> list[str]:
        return [f.path for f in self.files if f.path]

    def hunk_refs(self) -> list[dict]:
        """Every hunk, for the verdict coverage check (one verdict per hunk)."""
        refs = []
        for f in self.files:
            for i, h in enumerate(f.hunks, start=1):
                refs.append({"file": f.path, "hunk": i, "header": h.header,
                             "page": h.pages[0] if h.pages else None})
        return refs


def _parse_hunk_body(header: str, body: str) -> Hunk:
    m = _HUNK_RE.match(header)
    if not m:
        raise ValueError(f"unparsable hunk header: {header!r}")
    old_start = int(m.group(1))
    old_count = int(m.group(2)) if m.group(2) is not None else 1
    new_start = int(m.group(3))
    new_count = int(m.group(4)) if m.group(4) is not None else 1
    # The header match gives the pages from planner_input; line numbers come from the body.
    old_no, new_no = old_start, new_start
    lines: list[DiffLine] = []
    for raw in body.splitlines():
        if not raw:
            continue
        marker, text = raw[0], raw[1:]
        if marker == " ":
            lines.append(DiffLine("ctx", old_no, new_no, text))
            old_no += 1
            new_no += 1
        elif marker == "-":
            lines.append(DiffLine("del", old_no, None, text))
            old_no += 1
        elif marker == "+":
            lines.append(DiffLine("add", None, new_no, text))
            new_no += 1
        elif marker == "\\":
            continue  # "\ No newline at end of file"
        else:
            # Should not happen in a well-formed unified diff; ignore.
            continue
    return Hunk(header=header, pages=[], old_start=old_start, old_count=old_count,
                new_start=new_start, new_count=new_count, lines=lines)


def parse_diff(text: str, page_chars: int = _PAGE_CHARS) -> DiffPacket:
    """Parse a unified diff into a DiffPacket (pages + file index + hunks).

    Test files (langspec.is_test_path) are excluded from review: they are
    dropped from `files` and from `review_diff_text`, and listed in
    `dropped_test_files`. The packet's sha256/characters/bytes still come
    from planner_input over the ORIGINAL text, so diff identity (report
    diff_sha, eval annotation matching) is unchanged.
    """
    if not isinstance(text, str):
        raise ValueError("diff must be a string")
    packet = planner_input.prepare(text, page_chars=page_chars)
    files: list[FileChange] = []
    dropped_test_files: list[str] = []
    kept_sections: list[str] = []
    # Re-split the diff per file to get hunk bodies (planner_input only gives headers).
    boundaries = list(re.finditer(r"^diff --git (.+)$", text, re.M))
    if boundaries and boundaries[0].start() > 0:
        kept_sections.append(text[:boundaries[0].start()])
    for i, match in enumerate(boundaries):
        end = boundaries[i + 1].start() if i + 1 < len(boundaries) else len(text)
        section = text[match.start():end]
        index_entry = packet["file_index"][i] if i < len(packet["file_index"]) else None
        if index_entry is None:
            continue
        hunks: list[Hunk] = []
        hunk_headers = list(re.finditer(r"^@@ .*?@@[^\n]*", section, re.M))
        for n, h in enumerate(hunk_headers):
            body_start = h.end()
            body_end = hunk_headers[n + 1].start() if n + 1 < len(hunk_headers) else len(section)
            body = section[body_start:body_end]
            parsed = _parse_hunk_body(h.group(0), body)
            # Pages come from planner_input's hunk entry (matched by order).
            entry_hunks = index_entry.get("hunks", [])
            if n < len(entry_hunks):
                parsed.pages = list(entry_hunks[n].get("pages", []))
            hunks.append(parsed)
        fc = FileChange(base_path=index_entry.get("base_path"),
                        head_path=index_entry.get("head_path"),
                        change_type=index_entry.get("change_type", "modified"),
                        pages=list(index_entry.get("pages", [])),
                        hunks=hunks)
        if langspec.is_test_path(fc.path):
            dropped_test_files.append(fc.path)
            continue
        files.append(fc)
        kept_sections.append(section)
    return DiffPacket(sha256=packet["sha256"], characters=packet["characters"],
                      bytes=packet["bytes"], page_count=packet["page_count"],
                      pages=packet["pages"], files=files,
                      dropped_test_files=dropped_test_files,
                      review_diff_text="".join(kept_sections))


def packet_to_dict(packet: "DiffPacket") -> dict:
    """Serialize a DiffPacket for the run artifact diff.json.

    Keeps the full per-hunk line detail (kind + old/new line numbers +
    text) so a run's changed content can be audited after the fact
    without the original repo. Test files stay excluded (they are not
    in `files`); `dropped_test_files` records what was left out.
    """
    return {
        "sha256": packet.sha256,
        "dropped_test_files": list(packet.dropped_test_files),
        "files": [
            {
                "file": f.path,
                "base_path": f.base_path,
                "head_path": f.head_path,
                "change_type": f.change_type,
                "hunks": [
                    {
                        "hunk": i,
                        "header": h.header,
                        "old_start": h.old_start,
                        "old_count": h.old_count,
                        "new_start": h.new_start,
                        "new_count": h.new_count,
                        "lines": [
                            {"kind": x.kind, "old_no": x.old_no,
                             "new_no": x.new_no, "text": x.text}
                            for x in h.lines
                        ],
                    }
                    for i, h in enumerate(f.hunks, start=1)
                ],
            }
            for f in packet.files
        ],
    }


def hunk_summaries(packet: "DiffPacket") -> list[dict]:
    """Per-hunk size summary (registry / gate display).

    One entry per hunk: file, 1-based hunk index within the file, header,
    added/removed line counts, and chars (the hunk's diff text size:
    header line + one marker char + one newline per line).
    """
    out: list[dict] = []
    for f in packet.files:
        for i, h in enumerate(f.hunks, start=1):
            chars = len(h.header) + 1 + sum(len(l.text) + 2 for l in h.lines)
            out.append({"file": f.path, "hunk": i, "header": h.header,
                        "added": len(h.added_lines()),
                        "removed": len(h.removed_lines()), "chars": chars})
    return out


def read_diff_file(path: str | Path) -> str:
    return Path(path).read_text(encoding="utf-8")
