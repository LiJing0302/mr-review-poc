"""Module 4: impact graph (impact_graph).

Runs the CodeGraph CLI (program, not MCP) once per changed symbol:
``query`` (existence / definition check) then ``callers`` + ``callees``
+ ``impact`` --json. Output kinds: caller / callee / impact.

CodeGraph binary resolution: <snapshot>/node_modules/.bin/codegraph
first, then PATH, then <origin>/node_modules/.bin/codegraph.
When the index is missing it is built (``codegraph init --index --yes``).

confidence: a resolved edge is "confirmed"; an edge whose metadata
marks it synthesized/dynamic (low confidence, or resolvedBy in
heuristic/dynamic/synthetic/inferred) is "heuristic".

When codegraph is unavailable, or the index cannot be built, the module
returns status=skipped with a reason; it never fabricates edges.

Per-symbol cap: a ubiquitous symbol (e.g. RN ``styles``, referenced by
nearly every component) can produce hundreds of impact items and drown
the report (2026-11-13 layout MR: 713 of 753 items were ``styles``).
At most ``MAX_IMPACT_PER_SYMBOL`` impact items are kept per symbol;
the rest are dropped but counted, and one summary item per capped
symbol records the omitted total, so the reviewer still sees the scale.
Direct caller/callee edges are not capped (they are few and each is a
concrete call site).
"""
from __future__ import annotations

import json
import os
import time
from pathlib import Path

from ..schemas import ReportItem
from ..snapshot import resolve_tool
from .base import ModuleContext, ModuleResult, failed, log_query, run_cmd, skipped

_HEURISTIC_RESOLVED_BY = {"heuristic", "dynamic", "synthetic", "inferred"}
_CONFIDENCE_FLOOR = 0.8
# Max impact items kept per changed symbol; the rest are counted, not shown.
MAX_IMPACT_PER_SYMBOL = 5


def _parse_json(text: str):
    """Parse CLI --json output; None when the output is not JSON
    (e.g. the human 'Symbol ... not found' message)."""
    try:
        return json.loads(text)
    except (json.JSONDecodeError, TypeError):
        return None


def _edge_confidence(edge: dict) -> str:
    meta = edge.get("metadata") or {}
    conf = meta.get("confidence")
    resolved_by = str(meta.get("resolvedBy") or "").lower()
    if isinstance(conf, (int, float)) and conf < _CONFIDENCE_FLOOR:
        return "heuristic"
    if resolved_by in _HEURISTIC_RESOLVED_BY:
        return "heuristic"
    return "confirmed"


def _cg(ctx: ModuleContext, codegraph: str, *args: str, timeout: int = 120):
    """Run one codegraph command in the snapshot; returns (parsed, ms, err)."""
    started = time.monotonic()
    env = dict(os.environ)
    env["CODEGRAPH_TELEMETRY"] = "0"
    env["NO_COLOR"] = "1"
    res = run_cmd([codegraph, *args], cwd=ctx.snapshot_dir, timeout=timeout, env=env)
    ms = int((time.monotonic() - started) * 1000)
    if res.timed_out:
        return None, ms, "timed out"
    parsed = _parse_json(res.stdout)
    if parsed is None:
        return None, ms, (res.stdout.strip() or res.stderr.strip())[:200]
    return parsed, ms, None


def _definitions(parsed) -> list[dict]:
    if isinstance(parsed, dict):
        return parsed.get("definitions") or []
    return []


def _entries(parsed, key: str) -> list[dict]:
    out: list[dict] = []
    for d in _definitions(parsed):
        for e in d.get(key) or []:
            if isinstance(e, dict):
                out.append(e)
    return out


def _is_call(entry: dict) -> bool:
    rels = entry.get("relationships") or []
    return "calls" in rels or "references" in rels


def run(ctx: ModuleContext) -> ModuleResult:
    started = time.monotonic()
    module = "impact_graph"
    cfg = ctx.config
    origin_dir = cfg.get("origin_dir")
    codegraph = (cfg.get("tool_paths") or {}).get("codegraph") or resolve_tool(
        "codegraph", ctx.snapshot_dir, origin_dir)
    if not codegraph:
        return skipped(module, "codegraph not found (snapshot node_modules/.bin, "
                       "PATH, origin node_modules/.bin)")

    changed = ctx.shared.get("changed_symbols") or []
    if "changed_symbols" not in ctx.shared:
        return skipped(module, "no changed symbols (ast_changes did not run)")
    changed = [s for s in changed if s.get("change") in ("added", "modified")]
    if not changed:
        return ModuleResult(module=module, status="done",
                            ms=int((time.monotonic() - started) * 1000))

    # Build the index when missing (init also builds it with --index).
    # NOTE: `init` prints human text, not JSON, so it is run directly
    # and judged by its exit code + the index file, not via _cg.
    index_db = Path(ctx.snapshot_dir) / ".codegraph" / "codegraph.db"
    if not index_db.is_file():
        env = dict(os.environ)
        env["CODEGRAPH_TELEMETRY"] = "0"
        env["NO_COLOR"] = "1"
        t0 = time.monotonic()
        res = run_cmd([codegraph, "init", "--index", "--yes", ctx.snapshot_dir],
                      cwd=ctx.snapshot_dir, timeout=300, env=env)
        ms = int((time.monotonic() - t0) * 1000)
        err = None if res.returncode == 0 else (res.stderr.strip() or res.stdout.strip())[:300]
        log_query(ctx, module, "codegraph init --index", 0, ms, err)
        if res.returncode != 0 or res.timed_out or not index_db.is_file():
            return skipped(module, "codegraph index could not be built: "
                           f"{err or 'no .codegraph/codegraph.db'}")

    items: list[ReportItem] = []
    seen: set[tuple] = set()
    failures: list[str] = []
    impact_kept: dict[str, int] = {}
    impact_dropped: dict[str, int] = {}
    symbol_file: dict[str, str | None] = {}

    def add(kind: str, symbol: str, file: str | None, line: int | None,
            summary: str, source: str, confidence: str = "confirmed") -> None:
        if not file:
            return
        key = (kind, file, line, summary)
        if key in seen:
            return
        seen.add(key)
        items.append(ReportItem(id="", module=module, kind=kind, file=file, line=line,
                                symbol=symbol, summary=summary, source=source,
                                confidence=confidence))

    for sym in changed:
        name = sym["name"]
        symbol_file[name] = sym.get("file")
        # 1. query: does the symbol exist in the index?
        parsed, ms, err = _cg(ctx, codegraph, "query", name, "--json")
        log_query(ctx, module, f"codegraph query {name} --json",
                  len(parsed) if isinstance(parsed, list) else 0, ms, err)
        if not isinstance(parsed, list) or not any(
                isinstance(n, dict) and (n.get("node") or {}).get("name") == name
                for n in parsed):
            failures.append(f"{name}: not in codegraph index")
            continue
        # 2. callers + callees.
        for key, kind, verb in (("callers", "caller", "calls"),
                                ("callees", "callee", "calls")):
            parsed, ms, err = _cg(ctx, codegraph, key, name, "--json")
            entries = _entries(parsed, key) if parsed is not None else []
            log_query(ctx, module, f"codegraph {key} {name} --json", len(entries), ms, err)
            if parsed is None:
                failures.append(f"{name} {key}: {err or 'no output'}")
                continue
            for e in entries:
                if not _is_call(e) or e.get("kind") == "file":
                    continue
                other = e.get("name")
                f, line = e.get("filePath"), e.get("startLine")
                if kind == "caller":
                    summary = f"{other} ({f}:{line}) calls {name}"
                else:
                    summary = f"{name} calls {other} ({f}:{line})"
                add(kind, name, f, line, summary,
                    f"codegraph {key} {name} --json")
        # 3. impact (transitive reach).
        parsed, ms, err = _cg(ctx, codegraph, "impact", name, "--json")
        defs = _definitions(parsed) if parsed is not None else []
        affected = [e for d in defs for e in d.get("affected") or []]
        edges = [e for d in defs for e in d.get("edges") or []]
        log_query(ctx, module, f"codegraph impact {name} --json", len(affected), ms, err)
        if parsed is None:
            failures.append(f"{name} impact: {err or 'no output'}")
            continue
        edge_by_source: dict[str, list[dict]] = {}
        for e in edges:
            edge_by_source.setdefault(e.get("source"), []).append(e)
        for node in affected:
            if node.get("kind") == "file":
                continue
            if node.get("name") == name and node.get("filePath") == sym.get("file"):
                continue  # the changed symbol itself
            f, line = node.get("filePath"), node.get("startLine")
            summary = f"changing {name} may affect {node.get('name')} ({f}:{line})"
            # confidence from the edge(s) leaving this node, if any.
            conf = "confirmed"
            for e in edge_by_source.get(node.get("id"), []):
                if _edge_confidence(e) == "heuristic":
                    conf = "heuristic"
                    break
            # Skip nodes already covered by a direct caller item.
            if any(i.file == f and i.line == line and i.kind == "caller" for i in items):
                continue
            # Per-symbol cap: keep the first MAX_IMPACT_PER_SYMBOL sites,
            # count the rest (reported once per symbol below).
            if impact_kept.get(name, 0) >= MAX_IMPACT_PER_SYMBOL:
                impact_dropped[name] = impact_dropped.get(name, 0) + 1
                continue
            before = len(items)
            add("impact", name, f, line, summary,
                f"codegraph impact {name} --json", confidence=conf)
            if len(items) > before:
                impact_kept[name] = impact_kept.get(name, 0) + 1

    # One summary item per capped symbol, so the omitted total stays visible.
    for name in sorted(impact_dropped):
        dropped = impact_dropped[name]
        if not dropped:
            continue
        items.append(ReportItem(id="", module=module, kind="impact",
                                file=symbol_file.get(name), line=None,
                                symbol=name,
                                summary=(f"{name}: {dropped} further impact "
                                         f"sites omitted (showing "
                                         f"{MAX_IMPACT_PER_SYMBOL} per symbol)"),
                                source="impact_graph cap",
                                confidence="heuristic"))

    ms = int((time.monotonic() - started) * 1000)
    result = ModuleResult(module=module, status="done", items=items, ms=ms)
    if failures:
        result.details["failures"] = failures
    return result
