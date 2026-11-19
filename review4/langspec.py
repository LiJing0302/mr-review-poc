"""Language specs (LangSpec registry) for the Fact Engine.

One LangSpec per language: extensions, AST/typecheck tooling, test
conventions, rule languages, unknown-scan patterns, build files, lint
tooling. Modules ask the registry instead of hardcoding TypeScript.

A file whose extension matches no spec is *unsupported*: it is reported
as such (FactEngine adds a limitation), never silently skipped. Phase 0
registers TypeScript only; later languages add one LangSpec each plus
the per-language implementation the spec points at. There is deliberately
NO contract_detectors field: the contracts module was removed 2026-11-15
(user decision A) and must not come back through this registry.
"""
from __future__ import annotations

import re
from dataclasses import dataclass


@dataclass(frozen=True)
class LangSpec:
    """Declarative capabilities of one language.

    Fields are data, not behaviour: modules read them and decide what
    they can do for a file of this language.
    """
    id: str                          # e.g. "typescript"
    name: str                        # e.g. "TypeScript"
    extensions: tuple                # e.g. (".ts", ".tsx")
    ast_helper: str | None           # e.g. "ts_ast" (review4/ts_ast.js); None = no AST extraction
    typecheck_config: str | None     # e.g. "tsconfig.json"; None = no typecheck
    graph: bool                      # CodeGraph indexes this language
    test_suffixes: tuple             # e.g. (".test.ts", ".test.tsx", ".spec.ts", ".spec.tsx")
    test_dirs: tuple                 # e.g. ("__tests__",)
    rule_languages: tuple            # ast-grep language ids, e.g. ("TypeScript", "Tsx")
    unknown_patterns: tuple = ()     # (compiled regex, category, impact_estimate)
    build_files: tuple = ()          # e.g. ("tsconfig.json", "metro.config.js", "package.json")
    lint_via: str | None = None      # e.g. "tsc" (lint runs as tsc with unused checks)
    i18n_call_patterns: tuple = ()   # regex sources for i18n key extraction, e.g. r"""\bt\(..."""


# The 8 deterministic unknown-list patterns for TypeScript/JavaScript
# (moved verbatim from fact_engine._UNKNOWN_PATTERNS, Phase 0).
_TS_UNKNOWN_PATTERNS: tuple = (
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
)

TYPESCRIPT = LangSpec(
    id="typescript",
    name="TypeScript",
    extensions=(".ts", ".tsx"),
    ast_helper="ts_ast",
    typecheck_config="tsconfig.json",
    graph=True,
    test_suffixes=(".test.ts", ".test.tsx", ".spec.ts", ".spec.tsx"),
    test_dirs=("__tests__",),
    rule_languages=("TypeScript", "Tsx"),
    unknown_patterns=_TS_UNKNOWN_PATTERNS,
    build_files=("tsconfig.json", "metro.config.js", "babel.config.js",
                 "package.json"),
    lint_via="tsc",
    i18n_call_patterns=(
        r"""\bi18n\.t\(\s*['"]([^'"]+)['"]""",
        r"""(?<![\w$.])t\(\s*['"]([^'"]+)['"]""",
    ),
)

REGISTRY: dict[str, LangSpec] = {"typescript": TYPESCRIPT}

# Extension -> spec id, longest extension first (".d.ts" is TypeScript;
# the .d.ts symbol exclusion lives in ast_changes, not here).
_EXTENSION_MAP: dict[str, str] = {}
for _spec in REGISTRY.values():
    for _ext in _spec.extensions:
        _EXTENSION_MAP[_ext] = _spec.id


def register_spec(spec: LangSpec) -> LangSpec:
    """Add a language spec (Phase 2+). Raises on a duplicate id or
    an extension already claimed by another spec."""
    if spec.id in REGISTRY:
        raise ValueError(f"language already registered: {spec.id}")
    for ext in spec.extensions:
        owner = _EXTENSION_MAP.get(ext)
        if owner is not None and owner != spec.id:
            raise ValueError(f"extension {ext!r} already claimed by {owner!r}")
        _EXTENSION_MAP[ext] = spec.id
    REGISTRY[spec.id] = spec
    return spec


def spec_for_id(spec_id: str) -> LangSpec | None:
    return REGISTRY.get(spec_id)


def spec_for_path(path: str | None) -> LangSpec | None:
    """LangSpec for a repo-relative path, or None when no spec claims it."""
    if not path:
        return None
    lowered = path.lower()
    for ext in sorted(_EXTENSION_MAP, key=len, reverse=True):
        if lowered.endswith(ext):
            return REGISTRY[_EXTENSION_MAP[ext]]
    return None


def specs_for_files(files) -> dict[str, list[str]]:
    """Group repo-relative paths by spec id. Files with no spec are
    omitted here; see :func:`unsupported_files`."""
    grouped: dict[str, list[str]] = {}
    for f in files:
        spec = spec_for_path(f)
        if spec is not None:
            grouped.setdefault(spec.id, []).append(f)
    return grouped


def unsupported_files(files) -> list[str]:
    """Changed files no registered spec claims (diff only, no fact
    modules can run for them)."""
    return [f for f in files if f and spec_for_path(f) is None]


# Test-file name shape for the languages without a registered spec yet
# (plain JS/JSX). Mirrors test_mapping's _TEST_RE; the specs' own
# test_suffixes are a subset of this.
_TEST_FILE_RE = re.compile(r"\.(test|spec)\.(ts|tsx|js|jsx)$")


def is_test_path(path: str | None) -> bool:
    """True when `path` is a test file: a test suffix (``*.test.ts`` etc.)
    or a path segment that is a registered spec's test dir (``__tests__``).

    This is the single definition of "test file" for review exclusion:
    diffparse drops these files from the review packet entirely
    (2026-11-19 user decision: test files are not reviewed)."""
    if not path:
        return False
    parts = path.split("/")
    for spec in REGISTRY.values():
        if any(d in parts for d in spec.test_dirs):
            return True
    return bool(_TEST_FILE_RE.search(path))
