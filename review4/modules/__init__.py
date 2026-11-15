"""Module registry for the Fact Engine.

Phase 1 modules (implemented): ast_changes, typecheck, impact_graph,
test_mapping, import_cycles, locals, lint, secrets, build_facts, i18n.
Phase 3 modules (state_flow, routes_keys) are registered as placeholders that
return status=skipped with a "Phase 3" reason, so the report lists them
honestly instead of pretending they ran.
"""
from __future__ import annotations

from . import (ast_changes, build_facts, i18n, impact_graph, import_cycles,
                lint, locals, secrets, test_mapping, typecheck)
from .base import REGISTRY, Module, ModuleContext, ModuleResult, register, resolve_order, skipped

__all__ = ["REGISTRY", "resolve_order", "MODULE_ORDER"]


def _phase3_placeholder(name: str):
    def _run(ctx: ModuleContext) -> ModuleResult:
        return skipped(name, "Phase 3 module (not implemented in Phase 1)")
    return _run


register(Module(name="ast_changes", depends_on=[], run=ast_changes.run))
register(Module(name="typecheck", depends_on=[], run=typecheck.run))
register(Module(name="impact_graph", depends_on=["ast_changes"], run=impact_graph.run))
register(Module(name="test_mapping", depends_on=["ast_changes"], run=test_mapping.run))
register(Module(name="import_cycles", depends_on=["ast_changes"], run=import_cycles.run))
register(Module(name="locals", depends_on=["ast_changes"], run=locals.run))
register(Module(name="lint", depends_on=[], run=lint.run))
register(Module(name="secrets", depends_on=[], run=secrets.run))
register(Module(name="build_facts", depends_on=[], run=build_facts.run))
register(Module(name="i18n", depends_on=["ast_changes"], run=i18n.run))

for _name, _deps in (
    ("state_flow", ["ast_changes"]),
    ("routes_keys", ["ast_changes"]),
):
    register(Module(name=_name, depends_on=list(_deps),
                    run=_phase3_placeholder(_name)))

MODULE_ORDER: list[str] = resolve_order()
