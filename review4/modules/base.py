"""Shared types and helpers for Fact Engine modules.

A module is a function ``run(ctx: ModuleContext) -> ModuleResult``.
Modules never fabricate results: when a tool they need is unavailable,
they return status="skipped" with the reason in ``error``.

Conventions (enforced by FactEngine, not by modules):
  * Modules create ReportItem/UnknownItem with ``id=""`` and
    ``cost_tokens=0``; FactEngine assigns stable ids (R-001...) and
    computes cost_tokens centrally, so ids are unique across modules.
  * Modules append one log entry per external query to ``ctx.log``
    via :func:`log_query` (module/query/rows/ms) — the audit trail that
    lands in run.json's fact_queries.
  * ``details`` carries extra numbers a module wants to report
    (e.g. typecheck's total error count); FactEngine copies it into
    the report header under ``module_details``.
"""
from __future__ import annotations

import subprocess
import time
from dataclasses import dataclass, field
from typing import Any, Callable

from ..diffparse import DiffPacket
from ..schemas import ReportItem, UnknownItem

MODULE_STATUSES = ("done", "skipped", "failed", "unknown")


@dataclass
class ModuleResult:
    module: str
    status: str                    # done | skipped | failed | unknown
    items: list[ReportItem] = field(default_factory=list)
    unknown: list[UnknownItem] = field(default_factory=list)
    ms: int = 0
    error: str | None = None       # reason when skipped/failed
    details: dict[str, Any] = field(default_factory=dict)


@dataclass
class ModuleContext:
    snapshot_dir: str              # worktree dir (read-only input)
    diff: DiffPacket
    shared: dict                   # AST/symbol table, built once, shared
    rules: list = field(default_factory=list)   # Phase 3 rules; [] in Phase 1
    config: dict = field(default_factory=dict)  # origin_dir, base_sha, head_sha,
                                                # tool_paths, token_budget, ...
    log: list = field(default_factory=list)     # retrieval log entries


def skipped(module: str, reason: str) -> ModuleResult:
    return ModuleResult(module=module, status="skipped", error=reason)


def failed(module: str, reason: str, ms: int = 0) -> ModuleResult:
    return ModuleResult(module=module, status="failed", ms=ms, error=reason)


# ---------------------------------------------------------------- registry

@dataclass
class Module:
    name: str
    depends_on: list[str] = field(default_factory=list)
    run: Callable[[ModuleContext], ModuleResult] | None = None


REGISTRY: dict[str, Module] = {}


def register(module: Module) -> Module:
    if module.name in REGISTRY:
        raise ValueError(f"module already registered: {module.name}")
    REGISTRY[module.name] = module
    return module


def resolve_order(registry: dict[str, Module] | None = None) -> list[str]:
    """Topological order of module names (dependencies first).

    Deterministic: ties broken alphabetically. Raises ValueError on an
    unknown dependency or a dependency cycle.
    """
    reg = registry if registry is not None else REGISTRY
    for name, mod in reg.items():
        for dep in mod.depends_on:
            if dep not in reg:
                raise ValueError(f"module {name} depends on unknown module {dep}")
    indegree = {name: len(set(mod.depends_on)) for name, mod in reg.items()}
    ready = sorted(n for n, d in indegree.items() if d == 0)
    order: list[str] = []
    while ready:
        name = ready.pop(0)
        order.append(name)
        for other, mod in reg.items():
            if name in mod.depends_on:
                indegree[other] -= 1
                if indegree[other] == 0:
                    ready.append(other)
        ready.sort()
    if len(order) != len(reg):
        rest = sorted(set(reg) - set(order))
        raise ValueError(f"dependency cycle involving: {', '.join(rest)}")
    return order


# ---------------------------------------------------------------- subprocess

@dataclass
class CmdResult:
    returncode: int | None
    stdout: str = ""
    stderr: str = ""
    timed_out: bool = False


def run_cmd(argv: list[str], cwd: str | None = None, timeout: int = 120,
            env: dict | None = None) -> CmdResult:
    """Run an external tool. Never raises for a non-zero exit code;
    a timeout or spawn failure is reported in the result."""
    started = time.monotonic()
    try:
        proc = subprocess.run(argv, cwd=cwd, capture_output=True, text=True,
                              timeout=timeout, env=env)
        return CmdResult(returncode=proc.returncode, stdout=proc.stdout,
                         stderr=proc.stderr, timed_out=False)
    except subprocess.TimeoutExpired as e:
        return CmdResult(returncode=None,
                         stdout=e.stdout.decode() if isinstance(e.stdout, bytes) else (e.stdout or ""),
                         stderr=e.stderr.decode() if isinstance(e.stderr, bytes) else (e.stderr or ""),
                         timed_out=True)
    except OSError as e:
        return CmdResult(returncode=None, stdout="", stderr=str(e), timed_out=False)
    finally:
        _ = started


def log_query(ctx: ModuleContext, module: str, query: str, rows: int,
              ms: int, error: str | None = None) -> None:
    """Append one retrieval-log entry (lands in run.json fact_queries)."""
    entry = {"module": module, "query": query, "rows": rows, "ms": ms}
    if error:
        entry["error"] = error
    ctx.log.append(entry)


# ---------------------------------------------------------------- tokens

def token_cost(text: str) -> int:
    """Conservative token estimate: chars/3 (IMPLEMENTATION.md §3.3)."""
    return max(1, len(text) // 3)


def estimate_item_tokens(summary: str, source: str = "",
                         file: str | None = None,
                         symbol: str | None = None) -> int:
    """Token cost of one report item (summary + source + file + symbol)."""
    text = summary + source + (file or "") + (symbol or "")
    return token_cost(text)
