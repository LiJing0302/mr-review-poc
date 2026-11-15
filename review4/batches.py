"""Hunk batching for the reviewer (P0: batch submission + persistence).

A batch is one review unit: a group of hunks from the same file(s),
small enough that its first message (system prompt + batch diff +
first report page) fits the model's context window. Batches are
planned from the parsed diff, in diff order, so batch ids (B-001, ...)
are stable across runs and completed batches can be resumed.

Grouping rules (initial experiment parameters, not guarantees):
  - at most DEFAULT_MAX_HUNKS_PER_BATCH hunks per batch;
  - at most DEFAULT_MAX_BATCH_DIFF_CHARS of diff text per batch
    (~20k tokens at chars/3, leaving room for the system prompt and
    a report page inside a 128k window);
  - hunks from one file stay together unless the file alone exceeds
    a cap (then it is split sequentially); a single hunk over the
    chars cap goes alone — a hunk is never split.
  - the per-request input guard (reviewer._check_input_budget) is
    the backstop: a batch that still overflows is refused and marked
    not_executed with a clear reason, never silently truncated.
"""
from __future__ import annotations

import re

from . import diffparse, schemas
from .report import DEFAULT_TOKEN_BUDGET, item_token_cost

DEFAULT_MAX_HUNKS_PER_BATCH = 20
DEFAULT_MAX_BATCH_DIFF_CHARS = 60000

_FILE_BOUNDARY_RE = re.compile(r"^diff --git (.+)$", re.M)
_HUNK_HEADER_RE = re.compile(r"^@@ .*?@@[^\n]*", re.M)


def plan_batches(packet, max_hunks=DEFAULT_MAX_HUNKS_PER_BATCH,
                 max_diff_chars=DEFAULT_MAX_BATCH_DIFF_CHARS) -> list[dict]:
    """Plan batches from a parsed DiffPacket (diff order, stable ids)."""
    refs = packet.hunk_refs()
    sizes = { (s["file"], s["hunk"]): s["chars"]
              for s in diffparse.hunk_summaries(packet) }
    batches: list[dict] = []
    current: dict | None = None

    def _fresh():
        return {"id": "", "files": [], "hunk_refs": [], "hunk_chars": 0}

    for ref in refs:
        chars = sizes.get((ref["file"], ref["hunk"]), 0)
        if current is not None and current["hunk_refs"] and (
                len(current["hunk_refs"]) >= max_hunks
                or current["hunk_chars"] + chars > max_diff_chars):
            batches.append(current)
            current = None
        if current is None:
            current = _fresh()
        if ref["file"] not in current["files"]:
            current["files"].append(ref["file"])
        current["hunk_refs"].append(dict(ref))
        current["hunk_chars"] += chars
    if current is not None and current["hunk_refs"]:
        batches.append(current)
    for i, b in enumerate(batches, start=1):
        b["id"] = f"B-{i:03d}"
    return batches


def batch_diff(diff_text: str, packet, batch: dict) -> str:
    """Verbatim slice of the original diff for one batch's hunks.

    File sections and hunk bodies are copied byte-for-byte from the
    original text, so parse_diff(batch_diff) yields the same hunk
    refs (subset) as the full diff.
    """
    wanted: dict[str, set[int]] = {}
    for ref in batch["hunk_refs"]:
        wanted.setdefault(ref["file"], set()).add(ref["hunk"])
    boundaries = list(_FILE_BOUNDARY_RE.finditer(diff_text))
    out: list[str] = []
    files = packet.files
    for i, match in enumerate(boundaries):
        end = boundaries[i + 1].start() if i + 1 < len(boundaries) else len(diff_text)
        section = diff_text[match.start():end]
        entry = files[i] if i < len(files) else None
        path = entry.path if entry is not None else None
        if path not in wanted:
            continue
        keep = wanted[path]
        headers = list(_HUNK_HEADER_RE.finditer(section))
        if not headers:
            continue
        head = section[:headers[0].start()]
        out.append(head)
        for n, h in enumerate(headers):
            if n + 1 not in keep:
                continue
            body_end = headers[n + 1].start() if n + 1 < len(headers) else len(section)
            out.append(section[h.start():body_end])
    return "".join(out)


def batch_report_view(report: dict, batch: dict) -> dict:
    """Report view for one batch: items for the batch's files only.

    The unknown list stays whole (it is global, and small). Header
    token totals are recomputed over the filtered items so
    over_budget reflects this batch, not the whole MR.
    """
    files = set(batch.get("files") or [])
    items = [it for it in (report.get("items") or [])
             if isinstance(it, dict) and it.get("file") in files]
    total = sum(item_token_cost(it) for it in items)
    header = dict(report.get("header") or {})
    budget = header.get("token_budget", DEFAULT_TOKEN_BUDGET)
    header["total_tokens"] = total
    header["over_budget"] = total > budget
    return {
        "protocol": report.get("protocol", schemas.PROTOCOL),
        "protocol_version": report.get("protocol_version",
                                       schemas.PROTOCOL_VERSION),
        "header": header,
        "items": items,
        "unknown": list(report.get("unknown") or []),
        "limitations": list(report.get("limitations") or []),
        "stats": report.get("stats") or {},
    }
