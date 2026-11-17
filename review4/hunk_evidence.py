"""Attach report items to the diff hunks they belong to (per-hunk evidence).

The reviewer no longer flips report pages: the program attaches each
report item to exactly one hunk (or to the global section), and the
first message carries the evidence grouped by hunk.

Attachment rules (deterministic, in report order — the report is
already priority-sorted, so within a hunk the order is priority order):

1. Caller / callee / impact items attach to the hunk that changed the
   item's symbol. The symbol -> hunk map comes from the symbol_modified
   / symbol_added / symbol_deleted items (their file + line pin the
   hunk). A symbol changed in several hunks maps to the first one;
   a symbol with no symbol_* item falls through to rule 2.
2. Any other item with file + line attaches to the hunk in that file
   whose new or old line range contains the line (old range covers
   deleted symbols, whose line is a base-file line).
3. An item with a file but no line (or no line in any hunk) attaches
   to the first hunk of that file.
4. Anything else (no file, or a file not in the diff) goes to the
   global section.

Each item appears exactly once: attached + global == total. There is
no per-hunk cap (2026-11-17, user decision): every item sits under
its hunk, however long the list gets. A cap was tried first (20 per
hunk, overflow to the global section) and dropped after the cal-3
check: it pushed 209 of 541 items out of their hunks without saving
any tokens, and the global section ballooned. The first message is
bounded instead by the reviewer's input guard (context window) and,
for very large MRs, by module splitting.
"""
from __future__ import annotations

_SYMBOL_KINDS = ("symbol_modified", "symbol_added", "symbol_deleted")
_EDGE_KINDS = ("caller", "callee", "impact")


def _get(item, key, default=None):
    if isinstance(item, dict):
        return item.get(key, default)
    return getattr(item, key, default)


def _hunk_index(packet):
    """(ordered_keys, by_file) for a packet's hunks.

    ordered_keys: [(file, hunk_no)] in diff order.
    by_file: {file: [(hunk_no, header, [(lo, hi), ...])]}.
    A hunk matches a line when the line falls in its new range or its
    old range (half-open). Pure-deletion hunks have an empty new range;
    pure-addition hunks have an empty old range.
    """
    ordered = []
    by_file = {}
    for f in packet.files:
        path = f.path
        if not path:
            continue
        entries = by_file.setdefault(path, [])
        for i, h in enumerate(f.hunks, start=1):
            spans = []
            if h.new_count > 0:
                spans.append((h.new_start, h.new_start + h.new_count))
            if h.old_count > 0:
                spans.append((h.old_start, h.old_start + h.old_count))
            ordered.append((path, i))
            entries.append((i, h.header, spans))
    return ordered, by_file


def _find_hunk(by_file, path, line):
    """(file, hunk_no) of the hunk containing line, or None."""
    if path is None or line is None:
        return None
    for n, _header, spans in by_file.get(path, ()):  # file order
        if any(lo <= line < hi for lo, hi in spans):
            return (path, n)
    return None


def _first_hunk(by_file, path):
    """(file, hunk_no) of the first hunk of a file, or None."""
    entries = by_file.get(path)
    if not entries:
        return None
    return (path, entries[0][0])


def build_hunk_evidence(packet, items, unknown=None):
    """Group report items by hunk.

    Returns {"hunks": [{"file", "hunk", "header", "items"}],
    "global_items": [{"item", "hunk"}], "unknown": [...],
    "stats": {"total_items", "attached_items", "global_items",
    "hunks_with_evidence", "total_hunks"}}.

    "hunks" lists only hunks that have at least one item, in diff
    order. "global_items" holds only unattributable items (each with
    "hunk": None). "unknown" is passed through unchanged (the
    reviewer always sees the whole unknown list).
    """
    items = list(items or [])
    ordered, by_file = _hunk_index(packet)
    headers = {}
    for path, entries in by_file.items():
        for n, header, _spans in entries:
            headers[(path, n)] = header

    # Symbol -> hunk, from the symbol_* items (first hunk wins).
    symbol_hunk = {}
    for it in items:
        if _get(it, "kind") not in _SYMBOL_KINDS:
            continue
        symbol = _get(it, "symbol")
        if not symbol or symbol in symbol_hunk:
            continue
        key = _find_hunk(by_file, _get(it, "file"), _get(it, "line"))
        if key is not None:
            symbol_hunk[symbol] = key

    per_hunk: dict[tuple, list] = {}
    global_items: list[dict] = []

    for it in items:
        kind = _get(it, "kind")
        symbol = _get(it, "symbol")
        path = _get(it, "file")
        line = _get(it, "line")
        key = None
        if kind in _EDGE_KINDS and symbol:
            key = symbol_hunk.get(symbol)
        if key is None:
            key = _find_hunk(by_file, path, line)
        if key is None and path is not None:
            key = _first_hunk(by_file, path)
        if key is None:
            global_items.append({"item": it, "hunk": None})
        else:
            per_hunk.setdefault(key, []).append(it)

    hunks = []
    attached = 0
    for key in ordered:
        owned = per_hunk.get(key)
        if not owned:
            continue
        hunks.append({"file": key[0], "hunk": key[1],
                      "header": headers[key], "items": list(owned)})
        attached += len(owned)

    stats = {"total_items": len(items),
             "attached_items": attached,
             "global_items": len(global_items),
             "hunks_with_evidence": len(hunks),
             "total_hunks": len(ordered)}
    return {"hunks": hunks, "global_items": global_items,
            "unknown": list(unknown or []), "stats": stats}


def slice_evidence(evidence, hunk_refs):
    """Evidence for a subset of hunks (one batch): keep only those
    hunks' sections, plus global entries that belong to them or to no
    hunk at all. The unknown list stays whole."""
    wanted = {(h.get("file"), h.get("hunk")) for h in hunk_refs or []}
    hunks = [dict(h, items=list(h["items"]))
             for h in (evidence.get("hunks") or [])
             if (h.get("file"), h.get("hunk")) in wanted]
    global_items = []
    for entry in (evidence.get("global_items") or []):
        h = entry.get("hunk") or {}
        if not h or (h.get("file"), h.get("hunk")) in wanted:
            global_items.append(entry)
    stats = dict(evidence.get("stats") or {})
    stats["attached_items"] = sum(len(h["items"]) for h in hunks)
    stats["global_items"] = len(global_items)
    stats["hunks_with_evidence"] = len(hunks)
    return {"hunks": hunks, "global_items": global_items,
            "unknown": list(evidence.get("unknown") or []), "stats": stats}


def evidence_item_ids(evidence):
    """IDs of every report item the model can see in this evidence."""
    ids = set()
    for h in (evidence.get("hunks") or []):
        for it in h.get("items") or []:
            if _get(it, "id"):
                ids.add(_get(it, "id"))
    for entry in (evidence.get("global_items") or []):
        if _get(entry.get("item"), "id"):
            ids.add(_get(entry.get("item"), "id"))
    return ids
