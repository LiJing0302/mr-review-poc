"""Module registry for the Fact Engine.

Phase 1 modules (implemented): ast_changes, typecheck, impact_graph,
test_mapping, contracts. Phase 3 modules (lint, state_flow, routes_keys,
build_facts) are registered as placeholders that return status=skipped
with a "Phase 3" reason, so the report lists them honestly instead of
pretending they ran.

Run order is topological over declared dependencies (see base.resolve_order);
a dependent still runs when its dependency is skipped/failed, but must
degrade gracefully (skip with a reason) when the shared data it needs
is absent.
"""
from __future__ import annotations

from . import ast_changes, contracts, impact_graph, test_mapping, typecheck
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
register(Module(name="contracts", depends_on=["ast_changes"], run=contracts.run))

for _name, _deps in (
    ("lint", []),
    ("state_flow", ["ast_changes"]),
    ("routes_keys", ["ast_changes"]),
    ("build_facts", []),
):
    register(Module(name=_name, depends_on=list(_deps),
                    run=_phase3_placeholder(_name)))

MODULE_ORDER: list[str] = resolve_order()
