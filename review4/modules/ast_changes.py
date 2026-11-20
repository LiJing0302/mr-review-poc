"""Module 1: AST change list (ast_changes).

Compares the symbols (function / class / method / interface / type /
enum / variable) of each changed .ts/.tsx file between base and head,
using the Node helper review4/ts_ast.js (typescript compiler API).
No Python tree-sitter is used.

Output kinds:
  symbol_added / symbol_deleted / symbol_modified / default_modified
  ("default_modified" = a modified top-level variable whose name looks
  like a default, e.g. DEFAULT_RETRY.)

The head/base symbol tables are stored in ctx.shared ("symbols" and
"base_symbols") so later modules reuse one parse; ctx.shared also gets
"changed_symbols" (added + modified, with file/line) for impact_graph
and test_mapping, "imports" (head import lists per changed file) for
import_cycles, and "strings" (head UI strings per changed file) for i18n.

When node/typescript is unavailable the module returns status=skipped
with a reason; it never fabricates symbols.
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import tempfile
import time
from pathlib import Path

from .. import langspec
from ..schemas import ReportItem
from ..scratch import scratch_root
from ..snapshot import resolve_tool
from .base import CmdResult, ModuleResult, ModuleContext, failed, log_query, run_cmd, skipped

_HELPER = Path(__file__).resolve().parent.parent / "ts_ast.js"
_DEFAULT_NAME = ("DEFAULT", "_DEFAULT")


def _is_ts(path: str | None) -> bool:
    """True for files the TS AST helper can parse: claimed by a spec
    whose ast_helper is ts_ast, excluding declaration files."""
    if not path or path.endswith(".d.ts"):
        return False
    spec = langspec.spec_for_path(path)
    return spec is not None and spec.ast_helper == "ts_ast"


def _is_default_name(name: str) -> bool:
    return name.startswith("DEFAULT") or name.endswith("_DEFAULT")


def _text_hash(lines: list[str], start_line: int, end_line: int) -> str:
    # Strip leading/trailing whitespace per line so a pure re-indentation
    # does not mark a symbol modified (2026-11-19: `evt` in cal-3 was
    # flagged modified by a 6-line re-indent, fanning out dozens of
    # impact items). Internal whitespace and blank-line changes still
    # count as modifications.
    text = "\n".join(
        line.strip()
        for line in lines[max(0, start_line - 1): max(0, end_line)]
    )
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]


def _key(sym: dict) -> tuple:
    return (sym.get("parent") or "", sym["kind"], sym["name"])


def run_ts_ast(node_bin: str, node_path: str, files: list[str]) -> dict:
    """Run ts_ast.js on `files`; returns the parsed JSON output.

    Public helper: other modules (import_cycles) reuse it to parse files
    that ast_changes did not see (unchanged files on the import graph).
    """
    env = dict(os.environ)
    env["NODE_PATH"] = node_path
    res = run_cmd([node_bin, str(_HELPER), *files], timeout=120, env=env)
    if res.timed_out:
        raise RuntimeError("ts_ast.js timed out")
    if res.returncode != 0:
        raise RuntimeError(f"ts_ast.js failed (rc={res.returncode}): {res.stderr.strip()[:300]}")
    try:
        return json.loads(res.stdout)
    except json.JSONDecodeError as e:
        raise RuntimeError(f"ts_ast.js output is not JSON: {e}")


_run_helper = run_ts_ast


def _read_lines(path: str) -> list[str]:
    return Path(path).read_text(encoding="utf-8").splitlines()


def _base_content(origin_dir: str, base_sha: str | None, rel: str) -> str | None:
    """Content of `rel` at base_sha (None when the file did not exist)."""
    if base_sha is None:
        return None
    res = run_cmd(["git", "-C", origin_dir, "show", f"{base_sha}:{rel}"],
                  timeout=60)
    if res.returncode != 0:
        return None
    return res.stdout


def run(ctx: ModuleContext) -> ModuleResult:
    started = time.monotonic()
    module = "ast_changes"
    cfg = ctx.config
    origin_dir = cfg.get("origin_dir")
    base_sha = cfg.get("base_sha")
    snap_dir = Path(ctx.snapshot_dir)

    # (head_rel, base_rel) for every changed TS file.
    pairs: list[tuple[str | None, str | None]] = []
    for f in ctx.diff.files:
        head, base = f.head_path, f.base_path
        if f.change_type == "deleted":
            if _is_ts(base):
                pairs.append((None, base))
        elif f.change_type == "added":
            if _is_ts(head):
                pairs.append((head, None))
        else:  # modified / renamed
            if _is_ts(head) or _is_ts(base):
                pairs.append((head, base))
    if not pairs:
        return ModuleResult(module=module, status="done",
                            ms=int((time.monotonic() - started) * 1000))

    node_bin = (cfg.get("tool_paths") or {}).get("node") or resolve_tool(
        "node", ctx.snapshot_dir, origin_dir)
    node_modules_dirs = list(cfg.get("node_modules_dirs") or [])
    if not node_bin or not node_modules_dirs:
        return skipped(module, "node or typescript not available "
                       "(node binary or node_modules with typescript not found)")
    node_path = os.pathsep.join(node_modules_dirs)

    tmpdir = tempfile.mkdtemp(prefix="review4-ast-base-", dir=str(scratch_root()))
    try:
        head_files: list[str] = []
        head_rel: list[str] = []
        base_files: list[str] = []
        base_rel: list[str] = []
        for head, base in pairs:
            if head:
                p = snap_dir / head
                if p.is_file():
                    head_files.append(str(p))
                    head_rel.append(head)
            if base:
                content = _base_content(origin_dir, base_sha, base) if origin_dir else None
                if content is not None:
                    p = Path(tmpdir) / base
                    p.parent.mkdir(parents=True, exist_ok=True)
                    p.write_text(content, encoding="utf-8")
                    base_files.append(str(p))
                    base_rel.append(base)

        t0 = time.monotonic()
        try:
            head_out = _run_helper(node_bin, node_path, head_files) if head_files else {"files": []}
        except RuntimeError as e:
            return failed(module, str(e), ms=int((time.monotonic() - started) * 1000))
        head_ms = int((time.monotonic() - t0) * 1000)
        log_query(ctx, module, f"ts_ast.js {len(head_files)} head files", len(head_files), head_ms)
        t0 = time.monotonic()
        try:
            base_out = _run_helper(node_bin, node_path, base_files) if base_files else {"files": []}
        except RuntimeError as e:
            return failed(module, str(e), ms=int((time.monotonic() - started) * 1000))
        base_ms = int((time.monotonic() - t0) * 1000)
        if base_files:
            log_query(ctx, module, f"ts_ast.js {len(base_files)} base files", len(base_files), base_ms)

        parse_errors: list[str] = []

        def build(out: dict, rels: list[str], roots: dict[str, str]) -> dict[str, list[dict]]:
            """Map rel path -> symbol list (with text_hash)."""
            table: dict[str, list[dict]] = {}
            for entry, rel in zip(out.get("files", []), rels):
                if "error" in entry:
                    parse_errors.append(f"{rel}: {entry['error']}")
                    table[rel] = []
                    continue
                try:
                    lines = _read_lines(roots[rel])
                except OSError:
                    lines = []
                syms = []
                for s in entry.get("symbols", []):
                    s = dict(s)
                    s["text_hash"] = _text_hash(lines, s["line"], s["end_line"])
                    syms.append(s)
                table[rel] = syms
            return table

        def imports_of(out: dict, rels: list[str]) -> dict[str, list[dict]]:
            """Map rel path -> import list (head only; used by import_cycles)."""
            table: dict[str, list[dict]] = {}
            for entry, rel in zip(out.get("files", []), rels):
                table[rel] = [dict(i) for i in entry.get("imports", [])]
            return table

        def strings_of(out: dict, rels: list[str]) -> dict[str, list[dict]]:
            """Map rel path -> UI strings (head only; used by i18n)."""
            table: dict[str, list[dict]] = {}
            for entry, rel in zip(out.get("files", []), rels):
                table[rel] = [dict(s) for s in entry.get("strings", [])]
            return table

        head_roots = {rel: str(snap_dir / rel) for rel in head_rel}
        base_roots = {rel: str(Path(tmpdir) / rel) for rel in base_rel}
        head_table = build(head_out, head_rel, head_roots)
        base_table = build(base_out, base_rel, base_roots)

        ctx.shared["symbols"] = head_table
        ctx.shared["base_symbols"] = base_table
        ctx.shared["imports"] = imports_of(head_out, head_rel)
        ctx.shared["strings"] = strings_of(head_out, head_rel)

        items: list[ReportItem] = []
        changed_symbols: list[dict] = []
        for head, base in pairs:
            rel = head or base
            head_syms = { _key(s): s for s in head_table.get(head, []) } if head else {}
            base_syms = { _key(s): s for s in base_table.get(base, []) } if base else {}
            for key, sym in sorted(head_syms.items()):
                if key not in base_syms:
                    kind = "symbol_added"
                    items.append(ReportItem(id="", module=module, kind=kind, file=rel,
                                            line=sym["line"], symbol=sym["name"],
                                            summary=f"{sym['name']}: {sym['kind']} added in {rel}:{sym['line']}",
                                            source=f"ts_ast.js {rel}", confidence="confirmed",
                                            end_line=sym["end_line"]))
                    changed_symbols.append({"name": sym["name"], "kind": sym["kind"],
                                            "file": rel, "line": sym["line"], "change": "added"})
                elif sym["text_hash"] != base_syms[key]["text_hash"]:
                    is_default = sym["kind"] == "variable" and _is_default_name(sym["name"])
                    kind = "default_modified" if is_default else "symbol_modified"
                    items.append(ReportItem(id="", module=module, kind=kind, file=rel,
                                            line=sym["line"], symbol=sym["name"],
                                            summary=f"{sym['name']}: {sym['kind']} modified in {rel}:{sym['line']}",
                                            source=f"ts_ast.js {rel}", confidence="confirmed",
                                            end_line=sym["end_line"]))
                    changed_symbols.append({"name": sym["name"], "kind": sym["kind"],
                                            "file": rel, "line": sym["line"], "change": "modified"})
            for key, sym in sorted(base_syms.items()):
                if key not in head_syms:
                    items.append(ReportItem(id="", module=module, kind="symbol_deleted", file=rel,
                                            line=sym["line"], symbol=sym["name"],
                                            summary=f"{sym['name']}: {sym['kind']} deleted (was {rel}:{sym['line']})",
                                            source=f"ts_ast.js {rel}", confidence="confirmed",
                                            end_line=sym["end_line"]))
        ctx.shared["changed_symbols"] = sorted(
            changed_symbols, key=lambda s: (s["file"], s["line"], s["name"]))
        ms = int((time.monotonic() - started) * 1000)
        result = ModuleResult(module=module, status="done", items=items, ms=ms)
        if parse_errors:
            result.details["parse_errors"] = parse_errors
        return result
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)
