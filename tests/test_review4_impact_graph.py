"""Unit tests for the per-symbol impact cap in review4/modules/impact_graph.py.

Item 2 (2026-11-13 layout MR): 713 of 753 report items were ``styles``
impact entries -- one ubiquitous RN symbol drowning the report. At most
5 impact items are kept per symbol; the rest are counted and reported
once per symbol in a summary item.
"""
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from review4.diffparse import DiffPacket
from review4.modules import impact_graph
from review4.modules.base import ModuleContext


def _nodes(n, prefix="u"):
    return [{"kind": "variable", "name": f"{prefix}{i}",
             "filePath": f"src/{prefix}{i}.ts", "startLine": 10 + i,
             "id": f"id-{prefix}{i}"} for i in range(n)]


class ImpactCapTests(unittest.TestCase):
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

    def _stub_cg(self, affected_by_symbol):
        def fake_cg(ctx, codegraph, *args, timeout=120):
            name = args[1]
            if args[0] == "query":
                return [{"node": {"name": name}}], 1, None
            if args[0] in ("callers", "callees"):
                return {"definitions": [{args[0]: []}]}, 1, None
            if args[0] == "impact":
                return {"definitions": [{
                    "affected": affected_by_symbol.get(name, []),
                    "edges": []}]}, 1, None
            raise AssertionError(f"unexpected codegraph call: {args}")
        impact_graph._cg = fake_cg

    def test_eight_affected_capped_to_five_plus_summary(self):
        self._stub_cg({"styles": _nodes(8)})
        ctx = self._ctx([{"name": "styles", "file": "src/a.ts",
                          "change": "modified"}])
        res = impact_graph.run(ctx)
        self.assertEqual(res.status, "done")
        impact = [it for it in res.items if it.kind == "impact"]
        self.assertEqual(len(impact), 6)
        real = [it for it in impact if "omitted" not in it.summary]
        summary = [it for it in impact if "omitted" in it.summary]
        self.assertEqual(len(real), 5)
        self.assertEqual(len(summary), 1)
        self.assertIn("3 further impact sites omitted", summary[0].summary)
        self.assertIn("showing 5 per symbol", summary[0].summary)
        self.assertEqual(summary[0].symbol, "styles")

    def test_three_affected_kept_whole_no_summary(self):
        self._stub_cg({"helper": _nodes(3, prefix="h")})
        ctx = self._ctx([{"name": "helper", "file": "src/b.ts",
                          "change": "modified"}])
        res = impact_graph.run(ctx)
        impact = [it for it in res.items if it.kind == "impact"]
        self.assertEqual(len(impact), 3)
        self.assertFalse(any("omitted" in it.summary for it in impact))

    def test_exactly_five_has_no_summary(self):
        self._stub_cg({"exact": _nodes(5, prefix="e")})
        ctx = self._ctx([{"name": "exact", "file": "src/c.ts",
                          "change": "added"}])
        res = impact_graph.run(ctx)
        impact = [it for it in res.items if it.kind == "impact"]
        self.assertEqual(len(impact), 5)
        self.assertFalse(any("omitted" in it.summary for it in impact))

    def test_cap_is_per_symbol(self):
        self._stub_cg({"big": _nodes(7, prefix="big"),
                       "small": _nodes(2, prefix="sml")})
        ctx = self._ctx([{"name": "big", "file": "src/a.ts", "change": "modified"},
                         {"name": "small", "file": "src/b.ts", "change": "modified"}])
        res = impact_graph.run(ctx)
        big = [it for it in res.items
               if it.kind == "impact" and it.symbol == "big"]
        small = [it for it in res.items
                 if it.kind == "impact" and it.symbol == "small"]
        self.assertEqual(len(big), 6)   # 5 kept + 1 summary
        self.assertEqual(len(small), 2)  # untouched, no summary


if __name__ == "__main__":
    unittest.main()
