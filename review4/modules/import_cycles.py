"""Module: import cycles (item 10).

Extracts import edges from the TS AST (ts_ast.js, via ast_changes' shared
"imports" for changed files plus its own parses for unchanged frontier
files) and runs a generic cycle detection (iterative DFS colouring) over
the module graph.

Only cycles that involve at least one import edge ADDED by this MR are
reported: a pre-existing cycle is not this MR's risk, and a cycle the MR
closes by deleting an import is gone from the head graph anyway. Type-only
imports (`import type` / `export type`) are ignored: they are erased at
compile time and cannot create a runtime circular-import cycle.

Output kind: import_cycle (confidence "confirmed" — the edges and the
cycle are AST-derived). Each item names the cycle and the new edge(s).
The graph walk is bounded (MAX_FILES files, MAX_ROUNDS BFS rounds);
hitting a bound is recorded in details, not a failure.

Depends on ast_changes (shared "imports"); skipped when ast_changes
skipped or node/typescript is unavailable. Never fails the run.
"""
from __future__ import annotations

import os
import time
from pathlib import Path

from ..snapshot import resolve_tool
from .ast_changes import run_ts_ast
from .base import ModuleContext, ModuleResult, failed, log_query, skipped

MAX_FILES = 300
MAX_ROUNDS = 10
MAX_CYCLES = 10


def _rel_to_snapshot(snap_dir: Path, abs_path: str) -> str | None:
    """Absolute resolved import target -> snapshot-relative path, or None
    when the target is outside the snapshot."""
    try:
        rel = Path(abs_path).resolve().relative_to(snap_dir.resolve()).as_posix()
    except ValueError:
        return None
    return rel


def find_cycles(edges: dict[str, list[str]]) -> list[list[str]]:
    """All simple cycles in a directed graph (iterative DFS colouring).

    Each cycle is normalised to start at its lexicographically smallest
    node and deduplicated. The graph is expected to be small (bounded by
    the module walk); worst case the search is exponential in theory but
    import graphs are sparse and the caller caps the node count.
    """
    cycles: list[list[str]] = []
    seen: set[tuple[str, ...]] = set()
    colour: dict[str, int] = {}  # 0=white (unvisited), 1=gray, 2=black
    stack: list[str] = []

    def dfs(start: str) -> None:
        # iterative DFS with an explicit work stack of (node, iterator)
        colour[start] = 1
        stack.append(start)
        iters: dict[str, object] = {start: iter(sorted(edges.get(start, [])))}
        while stack:
            node = stack[-1]
            advanced = False
            for nxt in iters[node]:  # type: ignore[union-attr]
                if colour.get(nxt, 0) == 0:
                    colour[nxt] = 1
                    stack.append(nxt)
                    iters[nxt] = iter(sorted(edges.get(nxt, [])))
                    advanced = True
                    break
                if colour.get(nxt) == 1 and nxt in stack:
                    idx = stack.index(nxt)
                    cyc = stack[idx:]
                    # normalise rotation: start at the smallest node
                    m = min(range(len(cyc)), key=lambda i: cyc[i])
                    norm = tuple(cyc[m:] + cyc[:m])
                    if norm not in seen:
                        seen.add(norm)
                        cycles.append(list(norm))
            if not advanced:
                colour[node] = 2
                stack.pop()

    for node in sorted(edges):
        if colour.get(node, 0) == 0:
            dfs(node)
    return cycles


def run(ctx: ModuleContext) -> ModuleResult:
    started = time.monotonic()
    module = "import_cycles"
    cfg = ctx.config
    origin_dir = cfg.get("origin_dir")
    snap_dir = Path(ctx.snapshot_dir)

    shared_imports: dict[str, list[dict]] | None = ctx.shared.get("imports")
    if not shared_imports:
        return skipped(module, "ast_changes data missing (no head imports)")
    symbols = ctx.shared.get("symbols")
    if not symbols:
        return skipped(module, "ast_changes data missing (no head symbols)")

    node_bin = (cfg.get("tool_paths") or {}).get("node") or resolve_tool(
        "node", ctx.snapshot_dir, origin_dir)
    node_modules_dirs = list(cfg.get("node_modules_dirs") or [])
    if not node_bin or not node_modules_dirs:
        return skipped(module, "node or typescript not available "
                       "(node binary or node_modules with typescript not found)")
    node_path = os.pathsep.join(node_modules_dirs)

    # Added import lines per file, from the diff (head line numbers).
    added_lines: dict[str, set[int]] = {
        f.head_path: {line.new_no for h in f.hunks for line in h.added_lines()
                      if line.new_no is not None}
        for f in ctx.diff.files if f.head_path
    }

    # Seed the graph with the changed files' head imports.
    edges: dict[str, list[str]] = {}
    new_edge: dict[tuple[str, str], int] = {}  # (src, dst) -> import line
    for rel, imps in shared_imports.items():
        targets: list[str] = []
        for imp in imps:
            if imp.get("type_only"):
                continue
            resolved = imp.get("resolved")
            if not resolved:
                continue
            dst = _rel_to_snapshot(snap_dir, resolved)
            if dst is None:
                continue
            targets.append(dst)
            if imp.get("line") in added_lines.get(rel, set()):
                new_edge[(rel, dst)] = imp["line"]
        edges[rel] = sorted(set(targets))

    # BFS outward: parse unchanged frontier files until the graph closes
    # or the bounds hit. Files are parsed in rounds so one ts_ast.js call
    # covers a whole frontier.
    parsed: set[str] = set(shared_imports)
    frontier: list[str] = sorted(
        {t for ts in edges.values() for t in ts} - parsed)
    truncated = False
    for _round in range(MAX_ROUNDS):
        if not frontier:
            break
        if len(parsed) + len(frontier) > MAX_FILES:
            truncated = True
            frontier = frontier[: max(0, MAX_FILES - len(parsed))]
            if not frontier:
                break
        batch = [str(snap_dir / rel) for rel in frontier
                 if (snap_dir / rel).is_file()]
        missing = [rel for rel in frontier if not (snap_dir / rel).is_file()]
        for rel in missing:
            edges.setdefault(rel, [])
        t0 = time.monotonic()
        try:
            out = run_ts_ast(node_bin, node_path, batch)
        except RuntimeError as e:
            return failed(module, str(e), ms=int((time.monotonic() - started) * 1000))
        log_query(ctx, module, f"ts_ast.js {len(batch)} frontier files",
                  len(batch), int((time.monotonic() - t0) * 1000))
        next_frontier: list[str] = []
        for entry, rel in zip(out.get("files", []), [r for r in frontier
                                                     if (snap_dir / r).is_file()]):
            parsed.add(rel)
            targets = []
            if "error" not in entry:
                for imp in entry.get("imports", []):
                    if imp.get("type_only"):
                        continue
                    resolved = imp.get("resolved")
                    if not resolved:
                        continue
                    dst = _rel_to_snapshot(snap_dir, resolved)
                    if dst is not None:
                        targets.append(dst)
            edges[rel] = sorted(set(targets))
            for dst in targets:
                if dst not in parsed and dst not in next_frontier:
                    next_frontier.append(dst)
        frontier = sorted(set(next_frontier) - parsed)
    else:
        truncated = True

    cycles = find_cycles(edges)
    # Only cycles the MR touches: at least one edge added by this MR.
    touched = []
    for cyc in cycles:
        ring = cyc + [cyc[0]]
        new_edges = [(ring[i], ring[i + 1]) for i in range(len(cyc))
                     if (ring[i], ring[i + 1]) in new_edge]
        if new_edges:
            touched.append((cyc, new_edges))
    touched.sort(key=lambda c: c[0])

    from ..schemas import ReportItem
    items: list[ReportItem] = []
    for cyc, new_edges in touched[:MAX_CYCLES]:
        ring = " -> ".join(cyc + [cyc[0]])
        new_desc = ", ".join(
            f"{src}:{line} imports {dst}" for (src, dst), line in
            sorted(((e, new_edge[e]) for e in new_edges), key=lambda x: x[0]))
        # Anchor on the first new edge's file/line.
        (src0, _dst0), line0 = sorted(
            ((e, new_edge[e]) for e in new_edges), key=lambda x: x[0])[0]
        items.append(ReportItem(
            id="", module=module, kind="import_cycle", file=src0, line=line0,
            symbol=None,
            summary=f"import cycle: {ring} (new edge: {new_desc})",
            source="ts_ast.js import graph", confidence="confirmed"))
    ms = int((time.monotonic() - started) * 1000)
    result = ModuleResult(module=module, status="done", items=items, ms=ms)
    result.details["cycles_found"] = len(cycles)
    result.details["cycles_reported"] = len(items)
    result.details["files_walked"] = len(parsed)
    if len(touched) > MAX_CYCLES:
        result.details["cycles_truncated"] = len(touched) - MAX_CYCLES
    if truncated:
        result.details["truncated"] = True
    return result
