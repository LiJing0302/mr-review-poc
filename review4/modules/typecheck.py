"""Module 2: tsc type break points (typecheck).

Runs ``tsc --noEmit`` in the snapshot and reports only the errors in
changed files (kind="type_break"). The total error count (all files)
goes into ``details["total_errors"]`` so the report can show it.

The lint codes (TS6133/TS6196/TS6138/TS7027: unused locals, imports,
private properties, unreachable code) are excluded here: the lint module
runs the same tsc with the stricter flags and owns them, so reporting
them here too would duplicate the item.

tsc exits non-zero when errors exist — that is normal output, not a
failure. Only a missing tsc binary, a missing tsconfig, or an unparsable
run yields status=skipped (with a reason, never fabricated results).
"""
from __future__ import annotations

import re
import time
from pathlib import Path

from .. import langspec
from ..schemas import ReportItem
from ..snapshot import resolve_tool
from .base import ModuleContext, ModuleResult, failed, log_query, run_cmd, skipped
from .lint import LINT_CODES

_TSC_LINE = re.compile(r"^(.+?)\((\d+),(\d+)\): error (TS\d+): (.*)$")


def run(ctx: ModuleContext) -> ModuleResult:
    started = time.monotonic()
    module = "typecheck"
    cfg = ctx.config
    origin_dir = cfg.get("origin_dir")
    tsc = (cfg.get("tool_paths") or {}).get("tsc") or resolve_tool(
        "tsc", ctx.snapshot_dir, origin_dir)
    if not tsc:
        return skipped(module, "tsc not found (snapshot node_modules/.bin, PATH, "
                       "origin node_modules/.bin)")
    spec = langspec.spec_for_id("typescript")
    tsconfig_name = ((spec.typecheck_config if spec is not None else None)
                     or "tsconfig.json")
    tsconfig = Path(ctx.snapshot_dir) / tsconfig_name
    if not tsconfig.is_file():
        return skipped(module, f"no {tsconfig_name} in snapshot")

    res = run_cmd([tsc, "--noEmit", "-p", tsconfig_name],
                  cwd=ctx.snapshot_dir, timeout=180)
    ms = int((time.monotonic() - started) * 1000)
    if res.timed_out:
        return failed(module, "tsc --noEmit timed out", ms=ms)
    if res.returncode is None:
        return skipped(module, f"tsc could not start: {res.stderr.strip()[:200]}")

    changed = set(ctx.diff.changed_files())
    total = 0
    items: list[ReportItem] = []
    for raw in (res.stdout + "\n" + res.stderr).splitlines():
        m = _TSC_LINE.match(raw.strip())
        if not m:
            continue
        total += 1
        path, line, _col, code, msg = m.group(1), int(m.group(2)), int(m.group(3)), m.group(4), m.group(5)
        # Lint codes are owned by the lint module (same tsc, stricter
        # flags); reporting them here too would duplicate the item.
        if code in LINT_CODES:
            continue
        rel = path.replace("\\", "/")
        if rel.startswith("./"):
            rel = rel[2:]
        if rel not in changed:
            continue
        summary = f"{code}: {msg.strip()}"[:300]
        items.append(ReportItem(id="", module=module, kind="type_break", file=rel,
                                line=line, symbol=None, summary=summary,
                                source="tsc --noEmit", confidence="confirmed"))
    log_query(ctx, module, "tsc --noEmit", total, ms)
    result = ModuleResult(module=module, status="done", items=items, ms=ms,
                          details={"total_errors": total,
                                   "errors_in_changed_files": len(items)})
    if res.returncode != 0 and total == 0 and res.stderr.strip():
        # tsc failed for a reason other than type errors (e.g. bad config).
        return skipped(module, f"tsc failed without parseable errors: {res.stderr.strip()[:300]}")
    return result
