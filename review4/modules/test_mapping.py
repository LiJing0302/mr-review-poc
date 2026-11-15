"""Module 9: test mapping (test_mapping).

For each changed source file, finds the test files that cover it via
``codegraph affected <files> --json`` plus a naming-convention fallback
(``*.test.ts`` / ``*.spec.ts`` next to the source file or under
``__tests__/``). For each changed symbol it then checks, by name search
in the test files, whether the symbol has a direct test.

Output kind="test": one item per changed symbol ("has direct test in
..." / "no direct test") plus one item per (source file -> test file)
mapping. When codegraph is unavailable the module still works from the
naming convention + name search; the item ``source`` says which path
produced it, so the provenance stays visible.
"""
from __future__ import annotations

import json
import os
import re
import time
from pathlib import Path

from .. import langspec
from ..schemas import ReportItem
from ..snapshot import resolve_tool
from .base import ModuleContext, ModuleResult, log_query, run_cmd

_TEST_RE = re.compile(r"\.(test|spec)\.(ts|tsx|js|jsx)$")


def _is_test_file(path: str) -> bool:
    return bool(_TEST_RE.search(path))


def _convention_tests(snapshot_dir: Path, rel: str) -> list[str]:
    """Test files implied by naming convention (must exist on disk).
    Suffixes and test dirs come from the file's language spec."""
    spec = langspec.spec_for_path(rel)
    if spec is None or not spec.test_suffixes:
        return []
    p = Path(rel)
    stem = p.name.rsplit(".", 1)[0]
    candidates = [str(p.parent / f"{stem}{suffix}")
                  for suffix in spec.test_suffixes]
    for d in spec.test_dirs:
        candidates.extend(str(p.parent / d / f"{stem}{suffix}")
                          for suffix in spec.test_suffixes)
    return [c for c in candidates if (snapshot_dir / c).is_file()]


def _has_test_conventions(path: str) -> bool:
    spec = langspec.spec_for_path(path)
    return spec is not None and bool(spec.test_suffixes)


def run(ctx: ModuleContext) -> ModuleResult:
    started = time.monotonic()
    module = "test_mapping"
    cfg = ctx.config
    origin_dir = cfg.get("origin_dir")
    snap_dir = Path(ctx.snapshot_dir)

    changed_files = [f for f in ctx.diff.changed_files()
                     if f and _has_test_conventions(f) and not _is_test_file(f)]
    changed_symbols = [s for s in (ctx.shared.get("changed_symbols") or [])
                       if not _is_test_file(s.get("file", ""))]
    if not changed_files and not changed_symbols:
        return ModuleResult(module=module, status="done",
                            ms=int((time.monotonic() - started) * 1000))

    codegraph = (cfg.get("tool_paths") or {}).get("codegraph") or resolve_tool(
        "codegraph", ctx.snapshot_dir, origin_dir)
    affected_tests: set[str] = set()
    cg_used = False
    if codegraph and changed_files:
        env = dict(os.environ)
        env["CODEGRAPH_TELEMETRY"] = "0"
        env["NO_COLOR"] = "1"
        t0 = time.monotonic()
        res = run_cmd([codegraph, "affected", *changed_files, "--json"],
                      cwd=ctx.snapshot_dir, timeout=120, env=env)
        ms = int((time.monotonic() - t0) * 1000)
        parsed = None
        try:
            parsed = json.loads(res.stdout)
        except (json.JSONDecodeError, TypeError):
            parsed = None
        query = f"codegraph affected {' '.join(changed_files)} --json"
        if isinstance(parsed, dict):
            cg_used = True
            affected_tests.update(parsed.get("affectedTests") or [])
            log_query(ctx, module, query, len(affected_tests), ms)
        else:
            log_query(ctx, module, query, 0, ms,
                      error=(res.stdout.strip() or res.stderr.strip())[:200])

    # Convention fallback (also covers the case where codegraph is missing).
    convention_tests: dict[str, list[str]] = {}
    for rel in changed_files:
        found = _convention_tests(snap_dir, rel)
        if found:
            convention_tests[rel] = found
            affected_tests.update(found)

    # Read test files once for the name search.
    test_contents: dict[str, str] = {}
    for t in affected_tests:
        try:
            test_contents[t] = (snap_dir / t).read_text(encoding="utf-8")
        except OSError:
            test_contents[t] = ""

    items: list[ReportItem] = []
    seen: set[tuple] = set()

    def add(kind: str, file: str | None, line: int | None, symbol: str | None,
            summary: str, source: str) -> None:
        key = (kind, file, line, symbol, summary)
        if key in seen:
            return
        seen.add(key)
        items.append(ReportItem(id="", module=module, kind=kind, file=file, line=line,
                                symbol=symbol, summary=summary, source=source,
                                confidence="confirmed"))

    # File-level mapping: source file -> test file. `affectedTests` is a
    # per-run union, so a test is attributed to a source file when the
    # test names the source basename (import) or by naming convention.
    for rel in sorted(changed_files):
        mapped = set(convention_tests.get(rel, []))
        if cg_used:
            base = Path(rel).stem
            for t in affected_tests:
                if t in mapped:
                    continue
                if re.search(rf"\b{re.escape(base)}\b", test_contents.get(t, "")):
                    mapped.add(t)
        for t in sorted(mapped):
            via = ("codegraph affected"
                   if (cg_used and t not in convention_tests.get(rel, []))
                   else "naming convention")
            add("test", rel, None, None, f"{rel}: tested by {t} ({via})",
                "codegraph affected --json" if cg_used else "naming convention")

    # Symbol-level mapping: does the symbol have a direct test?
    for sym in changed_symbols:
        name = sym["name"]
        pattern = re.compile(rf"\b{re.escape(name)}\b")
        hit = sorted(t for t, content in test_contents.items() if pattern.search(content))
        if hit:
            summary = f"{name}: has direct test in {', '.join(hit)}"
        else:
            summary = f"{name}: no direct test"
        source = ("codegraph affected + name search" if cg_used
                  else "naming convention + name search")
        add("test", sym["file"], sym["line"], name, summary, source)

    ms = int((time.monotonic() - started) * 1000)
    result = ModuleResult(module=module, status="done", items=items, ms=ms)
    if not cg_used:
        result.details["codegraph"] = "unavailable, naming-convention fallback only"
    return result
