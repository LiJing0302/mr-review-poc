"""FactEngine: the single retrieval entry point (review-4, Phase 1).

``FactEngine.retrieve(diff_packet, snapshot)`` runs the registered
modules in dependency order, then the rules engine (Phase 3, ast-grep)
and the deterministic unknown-list scan,
and returns an :class:`ImpactReport` with items in collection order
(unsorted — sorting and token-budget packing live in report.py).

Invariants:
  * No other component calls a retrieval tool (tsc, codegraph, rg, ...).
  * A module that fails never aborts the run: it is recorded as failed
    and the engine continues with the rest.
  * Modules create items with id="" / cost_tokens=0; the engine assigns
    stable ids (R-001...) and computes cost_tokens centrally.
  * The retrieval log (one entry per external query) is kept on
    ``engine.last_fact_queries`` for run.json; the report itself only
    carries per-module stats.
  * ``partial`` is True when any Phase 1 module (ast_changes, typecheck,
    impact_graph, test_mapping, unknown_scan) did not finish with
    status=done. Phase 3 placeholders do not affect it; they are listed
    in stats + limitations instead.
"""
from __future__ import annotations

import os
import re
import time
from datetime import datetime, timezone

from . import ENGINE_VERSION
from .diffparse import DiffPacket
from .modules import MODULE_ORDER, REGISTRY
from .modules.base import ModuleContext, ModuleResult
from .rules.engine import run_rules_module
from .schemas import ImpactReport, ModuleStat, ReportItem, UnknownItem
from .snapshot import Snapshot

PHASE1_MODULES = ("ast_changes", "typecheck", "impact_graph", "test_mapping",
                  "contracts", "unknown_scan")
PHASE3_MODULES = ("lint", "state_flow", "routes_keys", "build_facts")

# SHA of git's empty tree: used as base_sha when a snapshot has no base
# (e.g. reviewing the initial commit). `git show <empty-tree>:<path>`
# fails, so every file is treated as added — which is correct.
EMPTY_TREE_SHA = "4b825dc642cb6eb9a060e54bf8d69288fbee4904"

# Deterministic patterns for the unknown-list scan (added lines only).
# Each entry: (compiled regex, category, impact_estimate).
_UNKNOWN_PATTERNS: list[tuple[re.Pattern, str, str]] = [
    (re.compile(r"\bimport\s*\("), "dynamic_dispatch", "medium"),
    (re.compile(r"\brequire\s*\(\s*[^'\"]"), "dynamic_dispatch", "medium"),
    (re.compile(r"\beval\s*\("), "dynamic_dispatch", "medium"),
    (re.compile(r"\b(?:navigate|navigateTo|push|replace|goTo)\s*\([^)]*\+"),
     "string_route", "medium"),
    (re.compile(r"\b(?:navigate|navigateTo|push|replace|goTo)\s*\([^)]*`[^`]*\$\{"),
     "string_route", "medium"),
    (re.compile(r"\b(?:emit|on|off|once)\s*\(\s*['\"][^'\"]*['\"]\s*\+"),
     "dynamic_dispatch", "medium"),
    (re.compile(r"\b(?:emit|on|off|once)\s*\(\s*`[^`]*\$\{"),
     "dynamic_dispatch", "medium"),
    (re.compile(r"\b(?:callNative|NativeModules|NativeEventEmitter)\b"),
     "native_bridge", "high"),
]

_CATEGORY_LABEL = {
    "dynamic_dispatch": "dynamic dispatch",
    "string_route": "route name built at runtime",
    "native_bridge": "native bridge call",
}


def _enclosing_symbol(symbols: list[dict], line: int) -> str | None:
    for s in symbols or []:
        if s["line"] <= line <= s["end_line"]:
            parent = s.get("parent")
            return f"{parent}.{s['name']}" if parent else s["name"]
    return None


def _scan_unknown(ctx: ModuleContext) -> tuple[list[UnknownItem], int]:
    """Deterministic scan of added lines for patterns the static
    computation cannot resolve (dynamic dispatch, string routes,
    native bridge). Returns (unknown items, ms)."""
    started = time.monotonic()
    items: list[UnknownItem] = []
    seen: set[tuple] = set()
    symbols_by_file = ctx.shared.get("symbols") or {}
    for f in ctx.diff.files:
        if not f.path:
            continue
        for hunk in f.hunks:
            for line in hunk.added_lines():
                if line.new_no is None:
                    continue
                text = line.text
                for pattern, category, estimate in _UNKNOWN_PATTERNS:
                    if not pattern.search(text):
                        continue
                    key = (category, f.path, line.new_no)
                    if key in seen:
                        continue
                    seen.add(key)
                    enclosing = _enclosing_symbol(
                        symbols_by_file.get(f.path, []), line.new_no)
                    label = _CATEGORY_LABEL.get(category, category)
                    items.append(UnknownItem(
                        id="", category=category,
                        description=(f"{label} at {f.path}:{line.new_no}: "
                                     f"{text.strip()[:120]}"),
                        affected_files=[f.path],
                        affected_symbols=[enclosing] if enclosing else [],
                        impact_estimate=estimate))
    return items, int((time.monotonic() - started) * 1000)


def _cost_tokens(item: ReportItem) -> int:
    text = item.summary + item.source + (item.file or "") + (item.symbol or "")
    return max(1, len(text) // 3)


class FactEngine:
    """Runs the registered modules + the unknown scan for one diff."""

    def __init__(self, config: dict | None = None):
        self.config = dict(config or {})
        self.last_fact_queries: list[dict] = []

    def retrieve(self, diff_packet: DiffPacket, snapshot: Snapshot) -> ImpactReport:
        started = time.monotonic()
        base_sha = snapshot.base_sha or EMPTY_TREE_SHA
        config = {
            "origin_dir": snapshot.repo_path,
            "base_sha": base_sha,
            "head_sha": snapshot.head_sha,
            "tool_paths": dict(snapshot.tool_paths),
            "node_modules_dirs": list(
                (snapshot.preflight or {}).get("node_modules_dirs") or []),
            "token_budget": self.config.get("token_budget", 30000),
        }
        config.update({k: v for k, v in self.config.items()
                       if k not in config})
        ctx = ModuleContext(snapshot_dir=snapshot.worktree_path, diff=diff_packet,
                            shared={}, rules=[], config=config, log=[])

        results: dict[str, ModuleResult] = {}
        for name in MODULE_ORDER:
            mod = REGISTRY[name]
            t0 = time.monotonic()
            try:
                res = mod.run(ctx) if mod.run is not None else ModuleResult(
                    module=name, status="skipped", error="no run function")
            except Exception as e:  # a module must never abort the run
                res = ModuleResult(module=name, status="failed",
                                   error=f"{type(e).__name__}: {e}")
            if res.ms == 0:
                res.ms = int((time.monotonic() - t0) * 1000)
            results[name] = res

        # Rules engine (Phase 3): one more module, run after the registry
        # modules. It only scans changed files with ast-grep; a failure
        # never aborts the run, and a skip (no ast-grep / no PyYAML) is
        # recorded honestly. "rules" is not a Phase 1 module, so it never
        # affects `partial`.
        try:
            rules_dir = self.config.get("rules_dir")
            if rules_dir is None:
                candidate = os.path.join(snapshot.worktree_path, ".review", "rules")
                if os.path.isdir(candidate):
                    rules_dir = candidate
            changed_files = [f.path for f in diff_packet.files if f.path]
            # Rules only judge what the MR newly introduces: a hit on a
            # pre-existing line is old debt, not this MR's violation
            # (2026-11-13 layout MR: 10 no-new-any hits, all pre-existing).
            added_lines = {
                f.path: {line.new_no for h in f.hunks for line in h.added_lines()
                         if line.new_no is not None}
                for f in diff_packet.files if f.path
            }
            rules_result = ModuleResult(**run_rules_module(
                snapshot.worktree_path, changed_files, rules_dir=rules_dir,
                ast_grep_cmd=self.config.get("ast_grep_cmd"),
                added_lines=added_lines))
        except Exception as e:  # noqa: BLE001 - a module must never abort the run
            rules_result = ModuleResult(module="rules", status="failed",
                                        error=f"{type(e).__name__}: {e}")
        results["rules"] = rules_result
        ctx.log.append({"module": "rules", "query": "ast-grep rules",
                        "rows": len(rules_result.items), "ms": rules_result.ms})

        # Unknown-list scan (needs the shared symbol table from ast_changes).
        unknown_items, unknown_ms = _scan_unknown(ctx)
        results["unknown_scan"] = ModuleResult(
            module="unknown_scan", status="done", ms=unknown_ms)
        ctx.log.append({"module": "unknown_scan",
                        "query": "deterministic scan of added lines",
                        "rows": len(unknown_items), "ms": unknown_ms})
        self.last_fact_queries = list(ctx.log)

        # Collect items (stable ids in collection order) and unknown.
        items: list[ReportItem] = []
        for name in MODULE_ORDER:
            for it in results[name].items:
                it.id = f"R-{len(items) + 1:03d}"
                it.cost_tokens = _cost_tokens(it)
                items.append(it)
        for it in results["rules"].items:
            it.id = f"R-{len(items) + 1:03d}"
            it.cost_tokens = _cost_tokens(it)
            items.append(it)
        unknown: list[UnknownItem] = []
        for u in unknown_items:
            u.id = f"U-{len(unknown) + 1:03d}"
            unknown.append(u)

        stats: dict[str, ModuleStat] = {}
        for name, res in results.items():
            stats[name] = ModuleStat(status=res.status, ms=res.ms,
                                     items=len(res.items), error=res.error)

        partial = any(results[n].status != "done" for n in PHASE1_MODULES
                      if n in results)
        limitations: list[str] = list(snapshot.limitations)
        pending = [n for n in PHASE3_MODULES
                   if results.get(n) is not None and results[n].status == "skipped"]
        if pending:
            limitations.append(
                "Phase 3 modules not implemented in Phase 1 (skipped): "
                + ", ".join(pending))
        for name in PHASE1_MODULES:
            res = results.get(name)
            if res is not None and res.status in ("failed", "unknown"):
                limitations.append(f"{name} {res.status}: {res.error or ''}".strip())
        rules_res = results.get("rules")
        if rules_res is not None and rules_res.status == "failed":
            limitations.append(f"rules failed: {rules_res.error or ''}".strip())
        elif rules_res is not None and rules_res.status == "skipped":
            limitations.append(f"rules skipped: {rules_res.error or ''}".strip())
        details = {name: res.details for name, res in results.items() if res.details}

        header = {
            "snapshot_sha": snapshot.head_sha,
            "diff_sha": diff_packet.sha256,
            "base_sha": base_sha,
            "head_sha": snapshot.head_sha,
            "engine_version": ENGINE_VERSION,
            "module_versions": {
                name: (ENGINE_VERSION if name in PHASE1_MODULES else "phase3-pending")
                for name in MODULE_ORDER
            } | {"rules": ENGINE_VERSION},
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "partial": partial,
        }
        if details:
            header["module_details"] = details
        header["token_budget"] = config["token_budget"]

        return ImpactReport(header=header, items=items, unknown=unknown,
                            limitations=limitations, stats=stats)
