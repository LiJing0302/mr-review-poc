"""Module 6: contracts (contracts).

First real Phase 3 module: deterministic contract-evidence collection.
The module only COLLECTS evidence for a contract; it never judges
whether a change breaks one — the reviewer does that. Two detectors,
both driven by the diff + snapshot text (no model calls):

A. Removed sort (kind=contract_order): a ``.sort()`` call disappears
   from a changed symbol (net loss per file) while sibling symbols in
   the same file still sort and/or tests assert order. The removed sort
   is a fact; the sibling / test evidence is what lets the reviewer
   decide whether callers depend on the old order. (cal-4: the
   chronological sort was removed from getOutputRecurringSeatedBookings
   and the reviewer abstained for lack of exactly this evidence.)

B. Conflicting boolean defaults (kind=contract_default): the same
   field gets ``true`` in one place and ``false`` in another — inside
   the diff, or (via rg) against the rest of the repo. The conflict is
   a fact; which default the contract requires is the reviewer's call.
   (cal-11: requestReschedule defaults true in one builder, false in
   another.)

Both detectors are bounded (per-file/per-field caps, rg hit caps) and
degrade gracefully: missing ast_changes data -> skipped; missing rg ->
the repo-wide search is skipped, the diff-internal checks still run.
Items use confidence="heuristic": the underlying change is confirmed,
but the existence of a contract is inferred from the evidence.

Known limits (v1):
  * A nets sorts per file, so a sort moved to another file still fires
    on the losing file (the sibling/test evidence usually makes the
    move visible to the reviewer).
  * B only looks at boolean literals (true/false); a default expressed
    as an enum or a named constant is not seen.
  * B's repo-wide search only covers fields with a boolean default in
    the diff and a name of at least 8 characters (distinctive enough
    to keep the noise down).
"""
from __future__ import annotations

import re
import time
from pathlib import Path

from ..schemas import ReportItem
from ..snapshot import resolve_tool
from .base import ModuleContext, ModuleResult, log_query, run_cmd, skipped

_TS_EXTS = (".ts", ".tsx")
_SORT_RE = re.compile(r"\.sort\s*\(")
# Boolean default via ?? / || :  `dto.requestReschedule ?? true`
_BOOL_FALLBACK_RE = re.compile(
    r"\b([a-z][A-Za-z0-9_]{3,})\s*(?:\?\?|\|\|)\s*(true|false)\b")
# Boolean default in an object literal, anchored at line start so a
# ternary `cond ? a : true` does not match.
_BOOL_LITERAL_RE = re.compile(
    r"^\s*\{?\s*([a-z][A-Za-z0-9_]{3,})\s*:\s*(true|false)\b")
_ORDER_WORDS_RE = re.compile(r"sort|chronolog|ascending|descending|ordered",
                             re.IGNORECASE)
_MAX_ITEMS = 20
_MAX_FIELDS_PER_FILE = 10
_MAX_RG_FIELDS = 5
_MAX_RG_HITS = 10
_MIN_RG_FIELD_LEN = 8


def _is_ts(path: str | None) -> bool:
    return bool(path) and path.endswith(_TS_EXTS) and not path.endswith(".d.ts")


def _enclosing(symbols: list[dict], line: int) -> dict | None:
    """Innermost symbol whose span contains `line` (a class encloses its
    methods, so the first match in list order would be the class)."""
    best: dict | None = None
    best_span: int | None = None
    for s in symbols or []:
        if s["line"] <= line <= s["end_line"]:
            span = s["end_line"] - s["line"]
            if best_span is None or span < best_span:
                best, best_span = s, span
    return best


def _symbol_key(sym: dict) -> tuple:
    return (sym.get("parent") or "", sym.get("kind", ""), sym["name"])


def _read_lines(path: Path) -> list[str]:
    try:
        return path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return []


def _convention_tests(snapshot_dir: Path, rel: str) -> list[str]:
    """Test files implied by naming convention (must exist on disk)."""
    p = Path(rel)
    stem = p.name.rsplit(".", 1)[0]
    candidates = [
        str(p.parent / f"{stem}.test.ts"),
        str(p.parent / f"{stem}.test.tsx"),
        str(p.parent / f"{stem}.spec.ts"),
        str(p.parent / f"{stem}.spec.tsx"),
        str(p.parent / "__tests__" / f"{stem}.test.ts"),
        str(p.parent / "__tests__" / f"{stem}.test.tsx"),
    ]
    return [c for c in candidates if (snapshot_dir / c).is_file()]


def _test_order_evidence(snapshot_dir: Path, rel: str, symbol: str) -> list[str]:
    """Cite test lines that mention the symbol AND an order word.

    Returns at most 2 `file:line` cites; [] when nothing matches.
    """
    cites: list[str] = []
    for t in _convention_tests(snapshot_dir, rel):
        for i, line in enumerate(_read_lines(snapshot_dir / t), start=1):
            if symbol in line and _ORDER_WORDS_RE.search(line):
                cites.append(f"{t}:{i}")
                break
        if len(cites) >= 2:
            break
    return cites[:2]


def _sibling_sorts(head_lines: list[str], head_symbols: list[dict],
                   skip_key: tuple) -> list[str]:
    """Symbols in the same file (other than the changed one) whose span
    still contains a `.sort(` call. At most 3 names."""
    names: list[str] = []
    for s in head_symbols:
        if _symbol_key(s) == skip_key:
            continue
        span = head_lines[s["line"] - 1: s["end_line"]]
        if any(_SORT_RE.search(ln) for ln in span):
            names.append(s["name"])
        if len(names) >= 3:
            break
    return names


def _detect_removed_sorts(ctx: ModuleContext, changed: list,
                          symbols: dict, base_symbols: dict) -> list[ReportItem]:
    """Detector A: net `.sort()` loss per changed file."""
    snap_dir = Path(ctx.snapshot_dir)
    items: list[ReportItem] = []
    seen: set[tuple] = set()
    for f in changed:
        rel = f.path
        removed = [(ln.old_no, ln.text) for h in f.hunks
                   for ln in h.removed_lines() if _SORT_RE.search(ln.text)]
        added = sum(1 for h in f.hunks for ln in h.added_lines()
                    if _SORT_RE.search(ln.text))
        if not removed or len(removed) <= added:
            continue
        net = len(removed) - added
        head_lines = _read_lines(snap_dir / rel)
        head_syms = symbols.get(rel, [])
        base_syms = base_symbols.get(rel, [])
        for old_no, _text in removed:
            base_sym = _enclosing(base_syms, old_no or 0)
            if base_sym is None:
                continue
            key = _symbol_key(base_sym)
            # A deleted symbol takes its sort with it; that is a
            # deletion (already reported by ast_changes), not an order
            # contract change.
            head_sym = next((s for s in head_syms if _symbol_key(s) == key), None)
            if head_sym is None:
                continue
            if (rel, base_sym["name"]) in seen:
                continue
            seen.add((rel, base_sym["name"]))
            summary = (f"{base_sym['name']}: .sort() removed — return order "
                       f"no longer sorted (net -{net} .sort() in {rel})")
            sibs = _sibling_sorts(head_lines, head_syms, key)
            if sibs:
                summary += f"; still sorts in {', '.join(sibs)}"
            tests = _test_order_evidence(snap_dir, rel, base_sym["name"])
            if tests:
                summary += f"; order asserted in {', '.join(tests)}"
            items.append(ReportItem(
                id="", module="contracts", kind="contract_order", file=rel,
                line=head_sym["line"], symbol=base_sym["name"],
                summary=summary,
                source="diff .sort() count + symbol spans + naming-convention tests",
                confidence="heuristic"))
    return items


def _bool_defaults(text: str) -> list[tuple[str, str]]:
    """(field, 'true'|'false') pairs for boolean defaults on one line."""
    out = [(m.group(1), m.group(2)) for m in _BOOL_FALLBACK_RE.finditer(text)]
    m = _BOOL_LITERAL_RE.match(text)
    if m:
        out.append((m.group(1), m.group(2)))
    return out


def _detect_conflicting_defaults(ctx: ModuleContext,
                                 changed: list) -> tuple[list[ReportItem], dict]:
    """Detector B: same field, boolean true in one place, false in
    another. Returns (items, details)."""
    # field -> {"true": [(file, line, where)], "false": [...]}
    found: dict[str, dict[str, list[tuple[str, int, str]]]] = {}
    for f in changed:
        rel = f.path
        for h in f.hunks:
            for ln in h.added_lines():
                for field, value in _bool_defaults(ln.text):
                    found.setdefault(field, {"true": [], "false": []})[value].append(
                        (rel, ln.new_no or 0, "added"))
            for ln in h.removed_lines():
                for field, value in _bool_defaults(ln.text):
                    found.setdefault(field, {"true": [], "false": []})[value].append(
                        (rel, ln.old_no or 0, "removed"))
    items: list[ReportItem] = []
    details: dict = {}
    rg_needed: list[str] = []
    for field in sorted(found):
        sites = found[field]
        if sites["true"] and sites["false"]:
            t_site = sites["true"][0]
            f_site = sites["false"][0]
            items.append(ReportItem(
                id="", module="contracts", kind="contract_default",
                file=t_site[0], line=t_site[1], symbol=field,
                summary=(f"{field}: conflicting boolean defaults — "
                         f"{t_site[0]}:{t_site[1]} uses true, "
                         f"{f_site[0]}:{f_site[1]} uses false; "
                         f"check which default the contract requires"),
                source="diff added/removed lines",
                confidence="heuristic"))
        elif len(field) >= _MIN_RG_FIELD_LEN:
            rg_needed.append(field)
    # Repo-wide search for the other side of a diff-only default.
    rg = resolve_tool("rg", ctx.snapshot_dir, ctx.config.get("origin_dir"))
    if not rg_needed:
        return items, details
    if not rg:
        details["rg"] = "unavailable, repo-wide default search skipped"
        return items, details
    changed_files = {f.path for f in changed}
    searched = 0
    for field in rg_needed:
        if searched >= _MAX_RG_FIELDS or len(items) >= _MAX_FIELDS_PER_FILE:
            break
        searched += 1
        t0 = time.monotonic()
        res = run_cmd([rg, "-n", "--no-heading", "-g", "*.ts", "-g", "*.tsx",
                       "-g", "*.md", "-g", "*.mdx", "--max-count", str(_MAX_RG_HITS),
                       rf"{re.escape(field)}\s*(?:\?\?|:)\s*(true|false)",
                       ctx.snapshot_dir], timeout=60)
        ms = int((time.monotonic() - t0) * 1000)
        log_query(ctx, "contracts", f"rg {field} defaults", 0, ms,
                  error=None if res.returncode in (0, 1) else (res.stderr or "")[:200])
        if res.returncode not in (0, 1):
            continue
        for line in res.stdout.splitlines():
            m = re.match(r"^(.*?):(\d+):.*?(true|false)\b", line)
            if not m:
                continue
            hit_file = m.group(1)
            if hit_file.startswith(ctx.snapshot_dir):
                hit_file = hit_file[len(ctx.snapshot_dir):].lstrip("/")
            if hit_file in changed_files:
                continue
            hit_value = m.group(3)
            diff_value = "true" if found[field]["true"] else "false"
            if hit_value == diff_value:
                continue
            diff_site = (found[field][diff_value][0][0],
                         found[field][diff_value][0][1])
            items.append(ReportItem(
                id="", module="contracts", kind="contract_default",
                file=diff_site[0], line=diff_site[1], symbol=field,
                summary=(f"{field}: conflicting boolean defaults — "
                         f"{diff_site[0]}:{diff_site[1]} uses {diff_value}, "
                         f"{hit_file}:{m.group(2)} uses {hit_value}; "
                         f"check which default the contract requires"),
                source="diff added lines + rg repo-wide search",
                confidence="heuristic"))
            break
    return items, details


def run(ctx: ModuleContext) -> ModuleResult:
    started = time.monotonic()
    module = "contracts"
    changed = [f for f in ctx.diff.files
               if f.path and _is_ts(f.path) and f.change_type != "deleted"]
    if not changed:
        return ModuleResult(module=module, status="done",
                            ms=int((time.monotonic() - started) * 1000))
    symbols = ctx.shared.get("symbols") or {}
    base_symbols = ctx.shared.get("base_symbols") or {}
    if not symbols and not base_symbols:
        return skipped(module, "ast_changes data missing (no symbol tables)")
    items = _detect_removed_sorts(ctx, changed, symbols, base_symbols)
    default_items, details = _detect_conflicting_defaults(ctx, changed)
    items.extend(default_items)
    items = items[:_MAX_ITEMS]
    ms = int((time.monotonic() - started) * 1000)
    result = ModuleResult(module=module, status="done", items=items, ms=ms)
    if details:
        result.details.update(details)
    if len(items) == _MAX_ITEMS:
        result.details["capped"] = f"items capped at {_MAX_ITEMS}"
    return result
