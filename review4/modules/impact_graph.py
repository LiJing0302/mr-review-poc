"""Module 4: impact graph (impact_graph).

Runs the CodeGraph CLI (program, not MCP) once per changed symbol:
``query`` (existence / definition check) then ``callers`` + ``callees``
--json. Output kinds: caller / callee -- one hop only, by user decision
(2026-11-16). The transitive ``impact`` query was removed: beyond one
hop the signal is speculative noise, and the reviewer must not chase the
call chain further (see the one-hop rule in the reviewer prompt).

CodeGraph binary resolution: <snapshot>/node_modules/.bin/codegraph
first, then PATH, then <origin>/node_modules/.bin/codegraph.
When the index is missing it is built (``codegraph init --index --yes``).

When codegraph is unavailable, or the index cannot be built, the module
returns status=skipped with a reason; it never fabricates edges.

Queries are pinned to one definition: ``query`` returns every node with
the changed symbol's name, and the change's file + line (from
ast_changes) pick the one this change refers to. ``query`` defaults to
10 results, but a ubiquitous name can have ~1000 definitions in a big
repo (cal-3: ``handler`` 997, ``update`` over 1000), so the query runs
with ``--limit 1000`` -- otherwise the true definition never reaches
the list and pinning silently falls back to the union. callers/callees
then only report that definition's edges; when the definition cannot be
pinned down the module falls back to the union of all same-named
definitions (the old behaviour) instead of dropping evidence.

Direct caller/callee edges are not capped (each is a concrete call
site). Edges located in test files are dropped (2026-11-19 user
decision: test files are not reviewed, and test-coverage evidence is
off — a test file calling a changed symbol is the same signal
test_mapping used to provide). The dropped count is kept in details.
"""
from __future__ import annotations

import json
import os
import time
from pathlib import Path

from .. import langspec
from ..schemas import ReportItem
from ..snapshot import resolve_tool
from .base import ModuleContext, ModuleResult, failed, log_query, run_cmd, skipped

# ``codegraph query`` caps results at 10 by default; pinning needs the
# true definition in the list, so ask for far more (cal-3: handler 997,
# update >1000 definitions).
QUERY_LIMIT = 1000

def _parse_json(text: str):
    """Parse CLI --json output; None when the output is not JSON
    (e.g. the human 'Symbol ... not found' message)."""
    try:
        return json.loads(text)
    except (json.JSONDecodeError, TypeError):
        return None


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


def _entries(parsed, key: str, target_id=None) -> list[dict]:
    out: list[dict] = []
    for d in _definitions_for_target(parsed, target_id):
        for e in d.get(key) or []:
            if isinstance(e, dict):
                out.append(e)
    return out


def _is_call(entry: dict) -> bool:
    rels = entry.get("relationships") or []
    return "calls" in rels or "references" in rels


def _norm_path(p) -> str:
    return os.path.normpath(str(p or "")).replace("\\", "/")


def _pick_target_id(query_nodes, name, symbol_file, symbol_line):
    """Pin the query to the one definition this change refers to.

    ``codegraph query`` returns every node with this name (``handler`` can
    be defined in many files). The changed symbol carries its file + line
    (from ast_changes), so pick the node in that file -- by line when the
    file holds more than one same-named definition. Returns (node id,
    candidate count); the id is None when it cannot be pinned down, and
    callers then fall back to the union of all definitions.
    """
    cands = [n.get("node") or {} for n in query_nodes
             if isinstance(n, dict) and (n.get("node") or {}).get("name") == name]
    total = len(cands)
    if not cands:
        return None, total
    if symbol_file:
        want = _norm_path(symbol_file)
        by_file = [c for c in cands if _norm_path(c.get("filePath")) == want]
        if not by_file:
            by_file = [c for c in cands
                       if _norm_path(c.get("filePath")).endswith("/" + want)
                       or want.endswith("/" + _norm_path(c.get("filePath")))]
        if by_file:
            cands = by_file
        else:
            return None, total
    if len(cands) == 1:
        return cands[0].get("id"), total
    if symbol_line is not None:
        by_line = [c for c in cands if c.get("startLine") == symbol_line]
        if len(by_line) == 1:
            return by_line[0].get("id"), total
    return None, total


def _definitions_for_target(parsed, target_id):
    """Definitions of one command's reply, restricted to the pinned
    definition. Wrappers without an identity (old stubs / unknown shape)
    stay included: failing open beats dropping evidence."""
    defs = _definitions(parsed)
    if target_id is None:
        return defs
    picked = [d for d in defs if (d.get("definition") or {}).get("id") == target_id]
    if not picked:
        return defs
    unknown = [d for d in defs if not (d.get("definition") or {}).get("id")]
    return picked + unknown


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
    selection: list[dict] = []
    dropped_test_edges = 0

    def add(kind: str, symbol: str, file: str | None, line: int | None,
            summary: str, source: str, confidence: str = "confirmed",
            symbol_file: str | None = None) -> None:
        nonlocal dropped_test_edges
        if not file:
            return
        if langspec.is_test_path(file):
            dropped_test_edges += 1
            return
        key = (kind, file, line, summary)
        if key in seen:
            return
        seen.add(key)
        items.append(ReportItem(id="", module=module, kind=kind, file=file, line=line,
                                symbol=symbol, summary=summary, source=source,
                                confidence=confidence, symbol_file=symbol_file))

    for sym in changed:
        name = sym["name"]
        # 1. query: does the symbol exist in the index?
        parsed, ms, err = _cg(ctx, codegraph, "query", name,
                              "--limit", str(QUERY_LIMIT), "--json")
        log_query(ctx, module, f"codegraph query {name} --limit {QUERY_LIMIT} --json",
                  len(parsed) if isinstance(parsed, list) else 0, ms, err)
        if not isinstance(parsed, list) or not any(
                isinstance(n, dict) and (n.get("node") or {}).get("name") == name
                for n in parsed):
            failures.append(f"{name}: not in codegraph index")
            continue
        # Pin the one definition this change refers to (file + line from
        # ast_changes); the commands below then only report its edges.
        target_id, n_candidates = _pick_target_id(
            parsed, name, sym.get("file"), sym.get("line"))
        selection.append({"symbol": name, "file": sym.get("file"),
                          "candidates": n_candidates, "target_id": target_id,
                          "fallback_union": target_id is None})
        # 2. callers + callees.
        for key, kind, verb in (("callers", "caller", "calls"),
                                ("callees", "callee", "calls")):
            parsed, ms, err = _cg(ctx, codegraph, key, name, "--json")
            entries = _entries(parsed, key, target_id) if parsed is not None else []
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
                    f"codegraph {key} {name} --json",
                    symbol_file=sym.get("file"))
    ms = int((time.monotonic() - started) * 1000)
    result = ModuleResult(module=module, status="done", items=items, ms=ms)
    if selection:
        result.details["definition_selection"] = selection
    if failures:
        result.details["failures"] = failures
    if dropped_test_edges:
        result.details["test_file_edges_dropped"] = dropped_test_edges
    return result
