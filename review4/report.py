"""Report generation: sorting, token-budget packing, pagination.

Sorting follows IMPLEMENTATION.md §4.5 (starting values, to be calibrated
on !5174 replays):
  1. tsc type breaks
  2. signature change with many callers
  3. default-value semantic change (default_modified)
  4. unknown list
  5. the rest, weighted by caller count + no-test coverage

The unknown list is a separate list in the report, not items, so its
4th-place priority is realised structurally: it is always included in
full (never paged out, never truncated) and is returned in full by
``get_report_page``. The item sort below implements ranks 1-3 and 5.

Token budget: estimate is chars/3 (conservative), default 30000,
configurable. When the report exceeds the budget it is flagged
``over_budget`` and delivered page by page; paging is selection, not
collection — the facts are already computed.
"""
from __future__ import annotations

import math
from dataclasses import asdict, is_dataclass

from . import ENGINE_VERSION, PROTOCOL, PROTOCOL_VERSION

DEFAULT_TOKEN_BUDGET = 30000
_MANY_CALLERS = 2  # starting value: "many callers" means >= 2 callers


def estimate_tokens(text: str) -> int:
    """Conservative token estimate: chars/3."""
    return max(1, len(text) // 3)


def item_token_cost(item) -> int:
    """Token cost of one report item (uses cost_tokens when set,
    otherwise estimates from summary + source + file + symbol)."""
    if isinstance(item, dict):
        cost = item.get("cost_tokens") or 0
    else:
        cost = getattr(item, "cost_tokens", 0) or 0
    if cost:
        return cost
    if isinstance(item, dict):
        text = (item.get("summary", "") + item.get("source", "")
                + (item.get("file") or "") + (item.get("symbol") or ""))
    else:
        text = (item.summary + item.source + (item.file or "")
                + (item.symbol or ""))
    return estimate_tokens(text)


def _caller_counts(items) -> dict[str, int]:
    counts: dict[str, int] = {}
    for it in items:
        kind = it.kind if not isinstance(it, dict) else it.get("kind")
        sym = it.symbol if not isinstance(it, dict) else it.get("symbol")
        if kind == "caller" and sym:
            counts[sym] = counts.get(sym, 0) + 1
    return counts


def _rank(item, caller_counts: dict[str, int]) -> tuple:
    kind = item.kind if not isinstance(item, dict) else item.get("kind")
    sym = item.symbol if not isinstance(item, dict) else item.get("symbol")
    summary = item.summary if not isinstance(item, dict) else item.get("summary", "")
    file = (item.file if not isinstance(item, dict) else item.get("file")) or ""
    line = (item.line if not isinstance(item, dict) else item.get("line")) or 0
    if kind in ("type_break", "secret"):
        # A type break and a leaked credential are the most urgent items.
        return (0, 0, file, line, sym or "")
    if kind == "symbol_modified" and caller_counts.get(sym or "", 0) >= _MANY_CALLERS:
        return (1, -caller_counts[sym], file, line, sym or "")
    if kind == "default_modified":
        return (2, 0, file, line, sym or "")
    if kind in ("symbol_modified", "symbol_added", "symbol_deleted",
                "import_cycle"):
        return (3, 0, file, line, sym or "")
    if kind in ("caller", "callee", "impact", "local_capture"):
        return (4, 0, file, line, sym or "")
    if kind == "test":
        # No-test coverage first within the test group.
        no_test = 0 if "no direct test" in (summary or "") else 1
        return (5, no_test, file, line, sym or "")
    # Everything else (Phase 1 kinds + rule hits), sub-ordered so the
    # reviewer sees deterministic rule hits first, then lint, then build
    # config, then i18n.
    _sub = {"rule_hit": 0, "unused": 1, "unreachable": 1,
            "build_setting": 2, "dependency": 2, "script": 2,
            "build_config_changed": 2, "i18n_missing_key": 3,
            "hardcoded_string": 3}
    return (6, _sub.get(kind, 4), file, line, sym or "")


def sort_items(items) -> list:
    """Sort report items by the §4.5 priority (stable, deterministic)."""
    counts = _caller_counts(items)
    return sorted(items, key=lambda it: _rank(it, counts))


def _to_dict(value):
    if isinstance(value, dict):
        return value
    if is_dataclass(value):
        return asdict(value)
    return value


def build_report(items, unknown, stats, header, token_budget: int = DEFAULT_TOKEN_BUDGET,
                 limitations=None) -> dict:
    """Build the presentable report dict: items sorted by §4.5, token
    budget accounted for, unknown list included in full.

    Returns a plain dict in ImpactReport shape (protocol, protocol_version,
    header, items, unknown, limitations, stats) that passes
    schemas.validate_report.
    """
    ordered = sort_items(list(items))
    total_tokens = sum(item_token_cost(it) for it in ordered)
    header_out = dict(header)
    header_out["token_budget"] = token_budget
    header_out["total_tokens"] = total_tokens
    header_out["over_budget"] = total_tokens > token_budget
    return {
        "protocol": PROTOCOL,
        "protocol_version": PROTOCOL_VERSION,
        "header": header_out,
        "items": [_to_dict(it) for it in ordered],
        "unknown": [_to_dict(u) for u in unknown],
        "limitations": list(limitations or []),
        "stats": {k: _to_dict(v) for k, v in (stats or {}).items()},
    }


def get_report_page(report_dict: dict, page: int, page_size: int) -> dict:
    """Return one page of report items plus the full unknown list.

    ``page`` is 1-based and clamped to the valid range. The unknown list
    is a first-class citizen: it is always returned in full, never paged.
    """
    if page_size < 1:
        raise ValueError("page_size must be >= 1")
    items = list(report_dict.get("items") or [])
    total = len(items)
    unknown = list(report_dict.get("unknown") or [])
    if total == 0:
        return {"page": 1, "page_count": 0, "items": [],
                "total_items": 0, "unknown": unknown}
    page_count = math.ceil(total / page_size)
    page = max(1, min(int(page), page_count))
    start = (page - 1) * page_size
    return {"page": page, "page_count": page_count,
            "items": items[start:start + page_size],
            "total_items": total, "unknown": unknown}
