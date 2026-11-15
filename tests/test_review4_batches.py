"""Tests for review4.batches + review_with_batches (P0 batching).

- plan_batches: file grouping, hunk cap, chars cap, oversized hunk alone.
- batch_diff: verbatim slice, re-parses to the same hunk refs.
- batch_report_view: items filtered to batch files, unknown kept.
- review_with_batches: per-batch persistence + resume of completed batches.
No network, no API key.
"""
import hashlib
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from review4 import batches, diffparse, model_adapter, reviewer, schemas
from review4.runner import review_with_batches


def _hunk_block(old_start=1, new_start=1):
    return (f"@@ -{old_start},2 +{new_start},3 @@\n"
            " context\n-old\n+new\n+extra\n")


def _diff(num_files=1, hunks_per_file=1):
    parts = []
    for f in range(num_files):
        path = f"src/f{f}.ts"
        parts.append(f"diff --git a/{path} b/{path}\n--- a/{path}\n+++ b/{path}\n")
        for h in range(hunks_per_file):
            # Distinct line numbers per file so hunk headers are unique.
            base = 1 + f * 100 + h * 10
            parts.append(_hunk_block(old_start=base, new_start=base))
    return "".join(parts)


def _report_dict(files):
    items = []
    for i, f in enumerate(files):
        items.append(schemas.ReportItem(
            id=f"R-00{i + 1}", module="impact_graph", kind="caller",
            file=f, line=42, symbol="fn", summary=f"called in {f}",
            source="codegraph", confidence="confirmed",
            cost_tokens=100))
    r = schemas.ImpactReport(
        header={"snapshot_sha": "a" * 40, "diff_sha": "b" * 64,
                "base_sha": "c" * 40, "head_sha": "d" * 40,
                "engine_version": schemas.ENGINE_VERSION, "module_versions": {},
                "generated_at": "2026-11-13T00:00:00+00:00", "partial": False},
        items=items,
        unknown=[schemas.UnknownItem(
            id="U-001", category="dynamic_dispatch",
            description="dynamic route name",
            affected_files=["src/nav.ts"])],
        stats={})
    return r.to_dict()


def _verdicts_json(hunks):
    vs = []
    for i, (f, h) in enumerate(hunks):
        vs.append({"id": f"V-{i + 1:03d}",
                   "hunk_ref": {"file": f, "hunk": h, "header": "@@ -1,2 +1,3 @@ "},
                   "report_item_refs": [], "verdict": "not_risk",
                   "scope": "introduced", "reason": "safe", "missing": None})
    return json.dumps({"verdicts": vs}, ensure_ascii=False)


class TestPlanBatches(unittest.TestCase):
    def test_single_file_under_cap_is_one_batch(self):
        packet = diffparse.parse_diff(_diff(1, 3))
        plan = batches.plan_batches(packet)
        self.assertEqual(len(plan), 1)
        self.assertEqual(plan[0]["id"], "B-001")
        self.assertEqual(plan[0]["files"], ["src/f0.ts"])
        self.assertEqual(len(plan[0]["hunk_refs"]), 3)

    def test_hunk_cap_splits(self):
        packet = diffparse.parse_diff(_diff(1, 25))
        plan = batches.plan_batches(packet, max_hunks=20)
        self.assertEqual([len(b["hunk_refs"]) for b in plan], [20, 5])
        self.assertEqual([b["id"] for b in plan], ["B-001", "B-002"])

    def test_file_boundary_kept_when_possible(self):
        packet = diffparse.parse_diff(_diff(3, 2))
        plan = batches.plan_batches(packet, max_hunks=20)
        self.assertEqual(len(plan), 1)
        plan = batches.plan_batches(packet, max_hunks=3)
        self.assertEqual([len(b["hunk_refs"]) for b in plan], [3, 3])
        # First batch holds files 0+1 (2 hunks each would be 4 > 3, so
        # file 0 (2) + file 1's first hunk (1)); batch 2 the rest.
        self.assertEqual(plan[0]["files"], ["src/f0.ts", "src/f1.ts"])

    def test_chars_cap_splits(self):
        packet = diffparse.parse_diff(_diff(1, 4))
        plan = batches.plan_batches(packet, max_hunks=20, max_diff_chars=50)
        self.assertGreater(len(plan), 1)
        self.assertEqual(sum(len(b["hunk_refs"]) for b in plan), 4)

    def test_empty_diff_no_batches(self):
        packet = diffparse.parse_diff("")
        self.assertEqual(batches.plan_batches(packet), [])


class TestBatchDiff(unittest.TestCase):
    def test_slice_contains_only_batch_hunks(self):
        # A batch slice is verbatim text: the batch's hunk headers are
        # present, other hunks are not. (Re-parsing the slice would
        # renumber hunks within each file, so hunk_refs equality is
        # not the invariant — the reviewer passes the original refs
        # explicitly and tells the model their numbers in the prompt.)
        text = _diff(2, 3)
        packet = diffparse.parse_diff(text)
        plan = batches.plan_batches(packet, max_hunks=2)
        wanted = plan[1]["hunk_refs"]
        sub = batches.batch_diff(text, packet, plan[1])
        for ref in wanted:
            self.assertIn(ref["header"], sub)
        other = [r for b in plan for r in b["hunk_refs"]
                 if b is not plan[1]]
        for ref in other:
            self.assertNotIn(ref["header"], sub)

    def test_batch_diff_is_subset_of_original(self):
        text = _diff(2, 2)
        packet = diffparse.parse_diff(text)
        plan = batches.plan_batches(packet, max_hunks=2)
        sub = batches.batch_diff(text, packet, plan[0])
        self.assertIn("src/f0.ts", sub)
        self.assertNotIn("src/f1.ts", sub)


class TestBatchReportView(unittest.TestCase):
    def test_filters_items_keeps_unknown(self):
        report = _report_dict(["src/f0.ts", "src/f1.ts"])
        batch = {"id": "B-001", "files": ["src/f0.ts"],
                 "hunk_refs": [{"file": "src/f0.ts", "hunk": 1}]}
        view = batches.batch_report_view(report, batch)
        self.assertEqual([it["id"] for it in view["items"]], ["R-001"])
        self.assertEqual([u["id"] for u in view["unknown"]], ["U-001"])
        self.assertEqual(view["header"]["total_tokens"], 100)
        self.assertFalse(view["header"]["over_budget"])


class TestReviewWithBatches(unittest.TestCase):
    def test_persists_and_resumes(self):
        # 21 hunks in one file -> 2 batches under the default 20 cap.
        text = _diff(1, 21)
        packet = diffparse.parse_diff(text)
        report = _report_dict(["src/f0.ts"])
        first = [("src/f0.ts", h) for h in range(1, 21)]
        mock = model_adapter.MockAdapter([
            {"content": _verdicts_json(first)},
            {"content": _verdicts_json([("src/f0.ts", 21)])},
        ])
        rev = reviewer.Reviewer(mock)
        with tempfile.TemporaryDirectory() as tmp:
            bdir = Path(tmp) / "batches"
            review, summary = review_with_batches(
                rev, diff_text=text, report=report, packet=packet,
                batches_dir=bdir)
            self.assertEqual(len(review["verdicts"]), 21)
            self.assertEqual([v["id"] for v in review["verdicts"]],
                             [f"V-{i + 1:03d}" for i in range(21)])
            self.assertEqual([c["status"] for c in review["coverage"]],
                             ["judged"] * 21)
            self.assertEqual(sorted(p.name for p in bdir.iterdir()),
                             ["B-001.json", "B-002.json"])
            self.assertEqual(len(mock.calls), 2)
            # Second run reuses both completed batches: no model calls.
            mock2 = model_adapter.MockAdapter([])
            rev2 = reviewer.Reviewer(mock2)
            review2, summary2 = review_with_batches(
                rev2, diff_text=text, report=report, packet=packet,
                batches_dir=bdir)
            self.assertEqual(len(mock2.calls), 0)
            self.assertEqual(len(review2["verdicts"]), 21)
            self.assertTrue(all(s["reused"] for s in summary2))


if __name__ == "__main__":
    unittest.main()
