"""Unit tests for review4/modules/impact_graph.py.

One hop only (2026-11-16, user decision): the module reports direct
callers/callees and nothing transitive -- the ``impact`` query was
removed. The per-symbol impact cap (item 2, 2026-11-13 layout MR) went
away with it.

Definition pinning (2026-11-16): ``codegraph callers <name>`` returns
the union of every same-named definition (``ambiguous: true``). The module
pins the query to the one definition the change refers to (file + line
from ast_changes) and only reports that definition's edges; when it
cannot be pinned down it falls back to the union instead of dropping
evidence.
"""
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from review4.diffparse import DiffPacket
from review4.modules import impact_graph
from review4.modules.base import ModuleContext


def _def_node(def_id, name, file, line):
    return {"id": def_id, "name": name, "kind": "function",
            "filePath": file, "startLine": line, "qualifiedName": name,
            "language": "typescript"}


def _call_entry(name, file, line):
    return {"id": f"id-{name}", "name": name, "kind": "function",
            "filePath": file, "startLine": line, "relationships": ["calls"]}


class DefinitionPinningTests(unittest.TestCase):
    """Same name defined in several files: only the changed file's
    definition contributes callers/callees/impact items."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.snap = Path(self.tmp.name)
        (self.snap / ".codegraph").mkdir()
        (self.snap / ".codegraph" / "codegraph.db").write_bytes(b"")
        self._orig_cg = impact_graph._cg

    def tearDown(self):
        impact_graph._cg = self._orig_cg

    def _ctx(self, symbols):
        return ModuleContext(
            snapshot_dir=str(self.snap),
            diff=DiffPacket(sha256="x", characters=0, bytes=0,
                            page_count=0, pages=[], files=[]),
            shared={"changed_symbols": symbols},
            config={"tool_paths": {"codegraph": "codegraph"},
                    "origin_dir": str(self.snap)})

    def _stub_graph(self, spec):
        """spec: {name: {"definitions": [node, ...],
                         "callers": {def_id: [entries]},
                         "callees": {def_id: [entries]}}}"""
        self._cg_calls = []
        def fake_cg(ctx, codegraph, *args, timeout=120):
            self._cg_calls.append(args)
            name = args[1]
            entry = spec[name]
            if args[0] == "query":
                return [{"node": d} for d in entry["definitions"]], 1, None
            if args[0] in ("callers", "callees"):
                return {"definitions": [
                    {"definition": d, args[0]: entry[args[0]].get(d["id"], []),
                     "edges": []}
                    for d in entry["definitions"]]}, 1, None
            raise AssertionError(f"unexpected codegraph call: {args}")
        impact_graph._cg = fake_cg

    def _handler_spec(self):
        return {"handler": {
            "definitions": [
                _def_node("id-A", "handler", "src/handlersA.ts", 1),
                _def_node("id-B", "handler", "src/handlersB.ts", 1)],
            "callers": {
                "id-A": [_call_entry("callA", "src/handlersA.ts", 2),
                         _call_entry("useA", "src/useA.ts", 2)],
                "id-B": [_call_entry("callB", "src/handlersB.ts", 2),
                         _call_entry("useB", "src/useB.ts", 2)]},
            "callees": {
                "id-A": [_call_entry("downA", "src/downA.ts", 3)],
                "id-B": [_call_entry("downB", "src/downB.ts", 3)]}}}

    def test_same_name_two_files_only_changed_definition_reported(self):
        self._stub_graph(self._handler_spec())
        ctx = self._ctx([{"name": "handler", "file": "src/handlersA.ts",
                          "line": 1, "change": "modified"}])
        res = impact_graph.run(ctx)
        self.assertEqual(res.status, "done")
        callers = [it.summary for it in res.items if it.kind == "caller"]
        self.assertTrue(any("callA" in s for s in callers))
        self.assertTrue(any("useA" in s for s in callers))
        self.assertFalse(any("callB" in s or "useB" in s for s in callers))
        callees = [it.summary for it in res.items if it.kind == "callee"]
        self.assertTrue(any("downA" in s for s in callees))
        self.assertFalse(any("downB" in s for s in callees))
        self.assertFalse(any(it.kind == "impact" for it in res.items))

    def test_query_passes_high_limit(self):
        # codegraph query defaults to 10 results; a ubiquitous name has
        # ~1000 definitions (cal-3: handler 997, update >1000), so the
        # true definition would never reach the list and pinning would
        # silently fall back to the union.
        self._stub_graph(self._handler_spec())
        ctx = self._ctx([{"name": "handler", "file": "src/handlersA.ts",
                          "line": 1, "change": "modified"}])
        res = impact_graph.run(ctx)
        self.assertEqual(res.status, "done")
        queries = [a for a in self._cg_calls if a[0] == "query"]
        self.assertEqual(len(queries), 1)
        self.assertIn("--limit", queries[0])
        self.assertEqual(queries[0][queries[0].index("--limit") + 1], "1000")
        sel = res.details["definition_selection"]
        self.assertEqual(sel, [{"symbol": "handler",
                                "file": "src/handlersA.ts",
                                "candidates": 2, "target_id": "id-A",
                                "fallback_union": False}])

    def test_fallback_union_when_file_not_in_index(self):
        self._stub_graph(self._handler_spec())
        ctx = self._ctx([{"name": "handler", "file": "src/handlersC.ts",
                          "line": 1, "change": "modified"}])
        res = impact_graph.run(ctx)
        callers = [it.summary for it in res.items if it.kind == "caller"]
        self.assertTrue(any("callA" in s for s in callers))
        self.assertTrue(any("callB" in s for s in callers))
        sel = res.details["definition_selection"]
        self.assertTrue(sel[0]["fallback_union"])
        self.assertIsNone(sel[0]["target_id"])

    def test_same_file_two_definitions_disambiguated_by_line(self):
        spec = {"worker": {
            "definitions": [
                _def_node("id-W1", "worker", "src/w.ts", 1),
                _def_node("id-W2", "worker", "src/w.ts", 10)],
            "callers": {
                "id-W1": [_call_entry("firstW", "src/w.ts", 2)],
                "id-W2": [_call_entry("secondW", "src/w.ts", 11)]},
            "callees": {"id-W1": [], "id-W2": []}}}
        self._stub_graph(spec)
        ctx = self._ctx([{"name": "worker", "file": "src/w.ts",
                          "line": 10, "change": "modified"}])
        res = impact_graph.run(ctx)
        callers = [it.summary for it in res.items if it.kind == "caller"]
        self.assertEqual(len(callers), 1)
        self.assertIn("secondW", callers[0])
        sel = res.details["definition_selection"]
        self.assertEqual(sel[0]["target_id"], "id-W2")
        self.assertFalse(sel[0]["fallback_union"])

    def test_single_definition_selected_not_union(self):
        spec = {"solo": {
            "definitions": [_def_node("id-S", "solo", "src/solo.ts", 4)],
            "callers": {"id-S": [_call_entry("usesSolo", "src/x.ts", 7)]},
            "callees": {"id-S": []}}}
        self._stub_graph(spec)
        ctx = self._ctx([{"name": "solo", "file": "src/solo.ts",
                          "line": 4, "change": "added"}])
        res = impact_graph.run(ctx)
        callers = [it.summary for it in res.items if it.kind == "caller"]
        self.assertEqual(len(callers), 1)
        self.assertIn("usesSolo", callers[0])
        sel = res.details["definition_selection"]
        self.assertEqual(sel[0]["target_id"], "id-S")
        self.assertFalse(sel[0]["fallback_union"])


if __name__ == "__main__":
    unittest.main()
