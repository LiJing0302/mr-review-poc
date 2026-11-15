"""Module: i18n (item 44).

Two checks, both scoped to ADDED lines (this MR's risk only):

1. Missing locale keys: i18n keys used in added code (``i18n.t('key')``
   and bare ``t('key')`` per the language spec) are compared against the
   locale JSON files found in the snapshot (``*.json`` under a directory
   named locales/locale/lang/i18n/translations/l10n). A used key absent
   from every locale file is reported (kind "i18n_missing_key").
2. Hardcoded UI strings: JSX child text, JSX attribute literals and
   string literals in JSX expression containers on added lines (from
   ts_ast.js via ast_changes' shared "strings") are reported
   (kind "hardcoded_string") so the reviewer can ask for the locale key.

Both are heuristic: the key regexes can match a non-i18n ``t()`` call,
locale discovery can miss files in odd locations, and some hardcoded
strings are fine (brand names, single words that are the same in every
language). The reviewer judges; the module only collects.

When no locale files are found the missing-key check is skipped (noted
in details); when ast_changes is unavailable the hardcoded-string check
is skipped. Never fails the run.
"""
from __future__ import annotations

import json
import re
import time
from pathlib import Path

from .. import langspec
from ..schemas import ReportItem
from .base import ModuleContext, ModuleResult

_LOCALE_DIRS = {"locales", "locale", "lang", "langs", "i18n",
                "translations", "translation", "l10n"}
MAX_ITEMS = 30
MAX_LOCALE_FILES = 50


def _flatten_keys(obj, prefix: str = "") -> set[str]:
    """Nested locale dict -> flat dotted keys (arrays are not descended)."""
    keys: set[str] = set()
    if not isinstance(obj, dict):
        return keys
    for k, v in obj.items():
        full = f"{prefix}.{k}" if prefix else str(k)
        if isinstance(v, dict):
            keys |= _flatten_keys(v, full)
        else:
            keys.add(full)
    return keys


def find_locale_files(snap_dir: Path) -> list[Path]:
    """Locale JSON files in the snapshot, in stable order."""
    found: list[Path] = []
    for path in sorted(snap_dir.rglob("*.json")):
        if path.name in ("package.json", "tsconfig.json", "package-lock.json"):
            continue
        if _LOCALE_DIRS & set(path.parts):
            found.append(path)
        if len(found) >= MAX_LOCALE_FILES:
            break
    return found


def load_locale_keys(files: list[Path]) -> tuple[set[str], list[str]]:
    """Union of flattened keys over the locale files; second value is
    the files that failed to parse (relative names)."""
    keys: set[str] = set()
    unparseable: list[str] = []
    for path in files:
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            unparseable.append(path.name)
            continue
        keys |= _flatten_keys(data)
    return keys, unparseable


def run(ctx: ModuleContext) -> ModuleResult:
    started = time.monotonic()
    module = "i18n"
    snap_dir = Path(ctx.snapshot_dir)

    added_lines = {
        f.head_path: {line.new_no for h in f.hunks for line in h.added_lines()
                      if line.new_no is not None}
        for f in ctx.diff.files if f.head_path
    }
    added_text: dict[str, dict[int, str]] = {}
    for f in ctx.diff.files:
        if not f.head_path:
            continue
        for hunk in f.hunks:
            for line in hunk.added_lines():
                if line.new_no is not None:
                    added_text.setdefault(f.head_path, {})[line.new_no] = line.text

    items: list[ReportItem] = []
    details: dict = {}

    # 1. Missing locale keys.
    spec = langspec.spec_for_id("typescript")
    patterns = [re.compile(p) for p in
                (spec.i18n_call_patterns if spec is not None else ())]
    locale_files = find_locale_files(snap_dir)
    details["locale_files"] = [str(p.relative_to(snap_dir)) for p in locale_files]
    if patterns and locale_files:
        locale_keys, unparseable = load_locale_keys(locale_files)
        details["locale_keys"] = len(locale_keys)
        details["unparseable_locale_files"] = unparseable
        seen: set[tuple[str, str, int]] = set()
        for rel in sorted(added_text):
            if langspec.spec_for_path(rel) is None:
                continue
            for line_no in sorted(added_text[rel]):
                for pattern in patterns:
                    for m in pattern.finditer(added_text[rel][line_no]):
                        key = m.group(1)
                        if key in locale_keys:
                            continue
                        ident = (key, rel, line_no)
                        if ident in seen:
                            continue
                        seen.add(ident)
                        if len(items) >= MAX_ITEMS:
                            break
                        items.append(ReportItem(
                            id="", module=module, kind="i18n_missing_key",
                            file=rel, line=line_no, symbol=None,
                            summary=(f"i18n key '{key}' used at {rel}:{line_no} "
                                     f"is missing from all locale files "
                                     f"({len(locale_files)} checked)"),
                            source="i18n key vs locale files",
                            confidence="heuristic"))
    elif not locale_files:
        details["missing_key_check"] = "skipped: no locale files found"

    # 2. Hardcoded UI strings (needs ast_changes' shared strings).
    strings: dict[str, list[dict]] | None = ctx.shared.get("strings")
    if strings is None:
        details["hardcoded_check"] = "skipped: ast_changes data missing"
    else:
        for rel in sorted(strings):
            for s in strings[rel]:
                if s["line"] not in added_lines.get(rel, set()):
                    continue
                if len(items) >= MAX_ITEMS:
                    break
                where = s["kind"]
                if s.get("attr"):
                    where += f"[{s['attr']}]"
                text = " ".join(str(s["text"]).split())
                items.append(ReportItem(
                    id="", module=module, kind="hardcoded_string", file=rel,
                    line=s["line"], symbol=None,
                    summary=(f"hardcoded UI string ({where}) at {rel}:{s['line']}: "
                             f"`{text[:80]}` — use an i18n key instead"),
                    source="ts_ast.js strings", confidence="heuristic"))

    ms = int((time.monotonic() - started) * 1000)
    result = ModuleResult(module=module, status="done", items=items, ms=ms,
                          details=details)
    if len(items) >= MAX_ITEMS:
        result.details["items_truncated"] = True
    return result
