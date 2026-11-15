"""Module: local variables (item 11).

Reads the per-function locals that ts_ast.js attaches to function/method
symbols and to variable symbols whose initializer is an arrow/function
expression (shared "symbols" from ast_changes). It reports locals that
are used inside a nested function — the capture pattern behind stale
closures, missed cleanups and timer callbacks (the search-box V-003
shape: a ref/timer id declared in the component, read or written inside
an effect callback).

Only the capture is reported, as evidence: whether the capture is a bug
is the reviewer's call. Unused locals are NOT reported here — that is
the lint module's job (item 4). Dynamic calls / reflection are out of
scope (undecidable; already covered by unknown_scan).

Output kind: local_capture (confidence "confirmed" — the declaration and
the nested use are AST-derived). One item per captured local, capped at
MAX_ITEMS with the overflow counted in details.

Depends on ast_changes (shared "symbols"); skipped when ast_changes
skipped. Never fails the run.
"""
from __future__ import annotations

import time

from ..schemas import ReportItem
from .base import ModuleContext, ModuleResult, skipped

MAX_ITEMS = 30


def run(ctx: ModuleContext) -> ModuleResult:
    started = time.monotonic()
    module = "locals"
    symbols: dict[str, list[dict]] | None = ctx.shared.get("symbols")
    if not symbols:
        return skipped(module, "ast_changes data missing (no head symbols)")

    items: list[ReportItem] = []
    captured = 0
    for rel in sorted(symbols):
        for sym in symbols[rel]:
            locs = sym.get("locals")
            if not locs:
                continue
            for local in locs:
                nested_uses = [u for u in local.get("uses", []) if u.get("nested")]
                if not nested_uses:
                    continue
                captured += 1
                if len(items) >= MAX_ITEMS:
                    continue
                lines = sorted({u["line"] for u in nested_uses})
                own_uses = [u for u in local.get("uses", []) if not u.get("nested")]
                only_nested = "only used inside nested callbacks" if not own_uses \
                    else "also used in the function body"
                func = sym["name"]
                if sym.get("parent"):
                    func = f"{sym['parent']}.{func}"
                items.append(ReportItem(
                    id="", module=module, kind="local_capture", file=rel,
                    line=local["line"], symbol=sym["name"],
                    summary=(f"local `{local['name']}` ({local['kind']}) in "
                             f"{func} ({rel}:{local['line']}) is used inside "
                             f"a nested callback (lines {', '.join(map(str, lines))}); "
                             f"{only_nested}"),
                    source="ts_ast.js locals", confidence="confirmed"))
    ms = int((time.monotonic() - started) * 1000)
    result = ModuleResult(module=module, status="done", items=items, ms=ms)
    result.details["locals_captured"] = captured
    if captured > MAX_ITEMS:
        result.details["items_truncated"] = captured - MAX_ITEMS
    return result
