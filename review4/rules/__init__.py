"""Rule engine for review-4 (Phase 3).

See :mod:`review4.rules.engine` for the rule format, scopes, extends and
execution. Builtin rules live in :mod:`review4.rules.builtin`.
"""
from .engine import (
    BUILTIN_RULES_DIR,
    DEFAULT_LANGUAGES,
    LANG_EXTENSIONS,
    SCOPES,
    SEVERITIES,
    LoadResult,
    Rule,
    load_rules,
    run_rules,
    run_rules_module,
)

__all__ = [
    "BUILTIN_RULES_DIR",
    "DEFAULT_LANGUAGES",
    "LANG_EXTENSIONS",
    "SCOPES",
    "SEVERITIES",
    "LoadResult",
    "Rule",
    "load_rules",
    "run_rules",
    "run_rules_module",
]
