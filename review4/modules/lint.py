"""Module: lint (item 4).

Runs ``tsc --noEmit`` with the unused-code flags forced on
(``--noUnusedLocals --noUnusedParameters --allowUnreachableCode false``)
and reports only the lint codes in changed files:

  TS6133  declared but never read (local / parameter)
  TS6196  import declared but never read
  TS6138  private property declared but never read
  TS7027  unreachable code

Only diagnostics on ADDED lines are reported: an unused variable the MR
introduces is declared on an added line; a pre-existing unused variable
in a touched file is old debt, not this MR's risk (product goal). The
one case this misses is a use deleted by the MR leaving a pre-existing
declaration unused; that stays with the reviewer.

tsc exits non-zero when errors exist — that is normal output, not a
failure. Only a missing tsc binary, a missing tsconfig, or an unparsable
run yields status=skipped (with a reason, never fabricated results).

The typecheck module excludes these four codes so one unused variable
does not appear twice (once as type_break, once as lint); lint owns
them. Items are capped at MAX_ITEMS with the overflow counted.
"""
from __future__ import annotations

import re
import time
from pathlib import Path

from .. import langspec
from ..schemas import ReportItem
from ..snapshot import resolve_tool
from .base import ModuleContext, ModuleResult, failed, log_query, run_cmd, skipped

# Codes owned by lint (excluded from typecheck's output).
LINT_CODES = frozenset({"TS6133", "TS6196", "TS6138", "TS7027"})
_TSC_LINE = re.compile(r"^(.+?)\((\d+),(\d+)\): error (TS\d+): (.*)$")
MAX_ITEMS = 20


def run(ctx: ModuleContext) -> ModuleResult:
    started = time.monotonic()
    module = "lint"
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

    res = run_cmd([tsc, "--noEmit", "-p", tsconfig_name,
                   "--noUnusedLocals", "--noUnusedParameters",
                   "--allowUnreachableCode", "false"],
                  cwd=ctx.snapshot_dir, timeout=180)
    ms = int((time.monotonic() - started) * 1000)
    if res.timed_out:
        return failed(module, "tsc --noEmit (lint flags) timed out", ms=ms)
    if res.returncode is None:
        return skipped(module, f"tsc could not start: {res.stderr.strip()[:200]}")

    changed = set(ctx.diff.changed_files())
    added_lines = {
        f.head_path: {line.new_no for h in f.hunks for line in h.added_lines()
                      if line.new_no is not None}
        for f in ctx.diff.files if f.head_path
    }
    total = 0
    in_scope = 0
    items: list[ReportItem] = []
    for raw in (res.stdout + "\n" + res.stderr).splitlines():
        m = _TSC_LINE.match(raw.strip())
        if not m:
            continue
        path, line, _col, code, msg = (m.group(1), int(m.group(2)),
                                       int(m.group(3)), m.group(4), m.group(5))
        if code not in LINT_CODES:
            continue
        total += 1
        rel = path.replace("\\", "/")
        if rel.startswith("./"):
            rel = rel[2:]
        if rel not in changed:
            continue
        if line not in added_lines.get(rel, set()):
            continue
        in_scope += 1
        if len(items) >= MAX_ITEMS:
            continue
        kind = "unreachable" if code == "TS7027" else "unused"
        summary = f"{code}: {msg.strip()}"[:300]
        items.append(ReportItem(id="", module=module, kind=kind, file=rel,
                                line=line, symbol=None, summary=summary,
                                source="tsc --noEmit --noUnusedLocals "
                                       "--noUnusedParameters "
                                       "--allowUnreachableCode false",
                                confidence="confirmed"))
    log_query(ctx, module, "tsc --noEmit (lint flags)", total, ms)
    result = ModuleResult(module=module, status="done", items=items, ms=ms,
                          details={"total_lint_errors": total,
                                   "in_scope": in_scope,
                                   "reported": len(items)})
    if in_scope > len(items):
        result.details["items_truncated"] = in_scope - len(items)
    if res.returncode != 0 and total == 0 and res.stderr.strip():
        # tsc failed for a reason other than diagnostics (e.g. bad config).
        return skipped(module, f"tsc failed without parseable errors: {res.stderr.strip()[:300]}")
    return result
