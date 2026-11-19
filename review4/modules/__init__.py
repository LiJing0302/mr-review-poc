"""Module registry for the Fact Engine.

Phase 1 modules (implemented): ast_changes, typecheck, impact_graph,
import_cycles, lint, secrets, i18n.
Phase 3 modules (state_flow, routes_keys) are registered as placeholders that
return status=skipped with a "Phase 3" reason, so the report lists them
honestly instead of pretending they ran.

test_mapping is NOT registered: test-coverage evidence was turned off by
user decision (2026-11-19, "一起关掉" — test files are not reviewed and
the "tested by" evidence goes with them). The module file stays in the
tree for a possible future re-enable; re-registering it here (plus
PHASE1_MODULES in fact_engine) is all that takes.

build_facts is NOT registered either (turned off 2026-11-19, "暂时关掉"):
build-config changes are fully visible in the diff itself, so the
reviewer judges them from the diff; the module only rephrased them.
It was also the last source of line-less report items. Same re-enable
path as test_mapping.

locals is NOT registered either (turned off 2026-11-19, "没啥用"): it
reported every local captured by a nested callback without checking
whether the variable is ever reassigned, so its items were almost all
normal code (cal-3: 24 items, all safe params). Closure risk visible
in the diff is judged by the reviewer from the diff. Same re-enable
path (the module file and ts_ast.js locals data stay).
"""
from __future__ import annotations

from . import (ast_changes, i18n, impact_graph, import_cycles,
                lint, secrets, typecheck)
from .base import REGISTRY, Module, ModuleContext, ModuleResult, register, resolve_order, skipped

__all__ = ["REGISTRY", "resolve_order", "MODULE_ORDER"]


def _phase3_placeholder(name: str):
    def _run(ctx: ModuleContext) -> ModuleResult:
        return skipped(name, "Phase 3 module (not implemented in Phase 1)")
    return _run


register(Module(name="ast_changes", depends_on=[], run=ast_changes.run))
register(Module(name="typecheck", depends_on=[], run=typecheck.run))
register(Module(name="impact_graph", depends_on=["ast_changes"], run=impact_graph.run))
register(Module(name="import_cycles", depends_on=["ast_changes"], run=import_cycles.run))
register(Module(name="lint", depends_on=[], run=lint.run))
register(Module(name="secrets", depends_on=[], run=secrets.run))
register(Module(name="i18n", depends_on=["ast_changes"], run=i18n.run))

for _name, _deps in (
    ("state_flow", ["ast_changes"]),
    ("routes_keys", ["ast_changes"]),
):
    register(Module(name=_name, depends_on=list(_deps),
                    run=_phase3_placeholder(_name)))

MODULE_ORDER: list[str] = resolve_order()
