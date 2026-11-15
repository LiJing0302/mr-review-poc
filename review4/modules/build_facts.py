"""Module: build facts (item 43).

Deterministic facts about the MR's build-configuration changes. It never
executes config code (a .js config is untrusted repo code): JSON configs
are parsed, JS configs are only noted as changed.

- tsconfig.json: compilerOptions settings that change what the compiler
  checks (strict family, jsx, target/module, paths, ...) — one item per
  changed setting, base value -> head value.
- package.json: dependencies added / removed / version-changed, and
  scripts whose command changed — one item per dependency / script.
- metro.config.js / babel.config.js (or any other .js build file from
  the language spec): one item noting the file changed; the content is
  not interpreted.

Only CHANGED settings are reported: an unchanged config is pre-existing
context, not this MR's risk (product goal). Base content comes from
``git show base:path``; a file added by the MR reports its settings as
new. An unparseable JSON side is reported as one item (a broken config
is itself a fact), not a failure.

Depends on nothing. Never fails the run.
"""
from __future__ import annotations

import json
import time
from pathlib import Path

from .. import langspec
from ..schemas import ReportItem
from .base import ModuleContext, ModuleResult, log_query, run_cmd

# tsconfig compilerOptions keys whose change alters what the compiler
# checks or how code is emitted/loaded.
_WATCHED_TSCONFIG = (
    "strict", "strictNullChecks", "strictFunctionTypes",
    "strictBindCallApply", "strictPropertyInitialization",
    "noImplicitAny", "noImplicitThis", "alwaysStrict",
    "jsx", "target", "module", "moduleResolution",
    "allowJs", "checkJs", "skipLibCheck", "esModuleInterop",
    "allowSyntheticDefaultImports", "resolveJsonModule",
    "isolatedModules", "noUnusedLocals", "noUnusedParameters",
    "noFallthroughCasesInSwitch", "forceConsistentCasingInFileNames",
    "baseUrl", "paths",
)
MAX_ITEMS = 30


def _base_content(origin_dir: str | None, base_sha: str | None, rel: str) -> str | None:
    """Content of `rel` at base_sha (None when absent/unreadable)."""
    if not origin_dir or not base_sha:
        return None
    res = run_cmd(["git", "-C", origin_dir, "show", f"{base_sha}:{rel}"],
                  timeout=60)
    if res.returncode != 0:
        return None
    return res.stdout


def _short(value) -> str:
    text = json.dumps(value, ensure_ascii=False, sort_keys=True)
    return text if len(text) <= 120 else text[:119] + "…"


def _tsconfig_items(rel: str, base_text: str | None, head_text: str | None,
                    module: str) -> list[ReportItem]:
    """One item per changed watched setting (or every present setting
    when the file is new)."""
    items: list[ReportItem] = []
    try:
        base_opts = (json.loads(base_text).get("compilerOptions") or {}
                     if base_text is not None else {})
    except (ValueError, AttributeError):
        return [ReportItem(id="", module=module, kind="build_setting",
                           file=rel, line=None, symbol=None,
                           summary=f"{rel}: base version is not parseable JSON",
                           source="build_facts", confidence="confirmed")]
    try:
        head_opts = (json.loads(head_text).get("compilerOptions") or {}
                     if head_text is not None else {})
    except (ValueError, AttributeError):
        return [ReportItem(id="", module=module, kind="build_setting",
                           file=rel, line=None, symbol=None,
                           summary=f"{rel}: head version is not parseable JSON",
                           source="build_facts", confidence="confirmed")]
    is_new = base_text is None
    for key in _WATCHED_TSCONFIG:
        in_base = key in base_opts
        in_head = key in head_opts
        if not in_base and not in_head:
            continue
        if in_base and in_head and base_opts[key] == head_opts[key]:
            continue
        if is_new or not in_base:
            change = f"set to {_short(head_opts[key])}"
        elif not in_head:
            change = f"removed (was {_short(base_opts[key])})"
        else:
            change = f"{_short(base_opts[key])} → {_short(head_opts[key])}"
        items.append(ReportItem(
            id="", module=module, kind="build_setting", file=rel, line=None,
            symbol=None,
            summary=f"{rel}: compilerOptions.{key} {change}",
            source="build_facts", confidence="confirmed"))
    return items


def _package_items(rel: str, base_text: str | None, head_text: str | None,
                   module: str) -> list[ReportItem]:
    """Dependency and script changes between base and head package.json."""
    items: list[ReportItem] = []
    try:
        base = json.loads(base_text) if base_text is not None else {}
        head = json.loads(head_text) if head_text is not None else {}
        if not isinstance(base, dict) or not isinstance(head, dict):
            raise ValueError("package.json root is not an object")
    except ValueError:
        return [ReportItem(id="", module=module, kind="dependency",
                           file=rel, line=None, symbol=None,
                           summary=f"{rel}: not parseable JSON",
                           source="build_facts", confidence="confirmed")]
    for section in ("dependencies", "devDependencies"):
        base_deps = base.get(section) or {}
        head_deps = head.get(section) or {}
        for name in sorted(set(base_deps) | set(head_deps)):
            old, new = base_deps.get(name), head_deps.get(name)
            if old == new:
                continue
            if old is None:
                change = f"added {name}@{new}"
            elif new is None:
                change = f"removed {name} (was @{old})"
            else:
                change = f"{name} {old} → {new}"
            items.append(ReportItem(
                id="", module=module, kind="dependency", file=rel, line=None,
                symbol=name, summary=f"{rel}: {section} {change}",
                source="build_facts", confidence="confirmed"))
    base_scripts = base.get("scripts") or {}
    head_scripts = head.get("scripts") or {}
    for name in sorted(set(base_scripts) | set(head_scripts)):
        old, new = base_scripts.get(name), head_scripts.get(name)
        if old == new:
            continue
        if old is None:
            change = f"added script {name}: {new!r}"
        elif new is None:
            change = f"removed script {name} (was {old!r})"
        else:
            change = f"script {name}: {old!r} → {new!r}"
        items.append(ReportItem(
            id="", module=module, kind="script", file=rel, line=None,
            symbol=name, summary=f"{rel}: {change}"[:300],
            source="build_facts", confidence="confirmed"))
    return items


def run(ctx: ModuleContext) -> ModuleResult:
    started = time.monotonic()
    module = "build_facts"
    cfg = ctx.config
    origin_dir = cfg.get("origin_dir")
    base_sha = cfg.get("base_sha")
    snap_dir = Path(ctx.snapshot_dir)

    spec = langspec.spec_for_id("typescript")
    build_files = set((spec.build_files if spec is not None else ())
                      or ("tsconfig.json", "metro.config.js",
                          "babel.config.js", "package.json"))
    items: list[ReportItem] = []
    examined: list[str] = []
    for f in ctx.diff.files:
        rel = f.head_path or f.base_path
        if not rel or Path(rel).name not in build_files:
            continue
        examined.append(rel)
        head_text = None
        if f.head_path and (snap_dir / f.head_path).is_file():
            try:
                head_text = (snap_dir / f.head_path).read_text(encoding="utf-8")
            except OSError:
                head_text = None
        base_text = _base_content(origin_dir, base_sha, f.base_path or rel)
        name = Path(rel).name
        if name == "tsconfig.json":
            new_items = _tsconfig_items(rel, base_text, head_text, module)
        elif name == "package.json":
            new_items = _package_items(rel, base_text, head_text, module)
        else:
            # JS config: never executed; only the fact that it changed.
            added = sum(len(h.added_lines()) for h in f.hunks)
            new_items = [ReportItem(
                id="", module=module, kind="build_config_changed", file=rel,
                line=None, symbol=None,
                summary=f"{rel}: build config changed ({added} added lines; "
                        f"content not interpreted, config code is not executed)",
                source="build_facts", confidence="confirmed")]
        items.extend(new_items)
        if len(items) >= MAX_ITEMS:
            break
    ms = int((time.monotonic() - started) * 1000)
    log_query(ctx, module, f"build files examined: {len(examined)}",
              len(examined), ms)
    result = ModuleResult(module=module, status="done",
                          items=items[:MAX_ITEMS], ms=ms,
                          details={"files_examined": sorted(examined)})
    if len(items) > MAX_ITEMS:
        result.details["items_truncated"] = len(items) - MAX_ITEMS
    return result
