"""Tests for review4.assembler (stdlib unittest)."""
import copy
import hashlib
import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from review4 import assembler, schemas


def _report_dict(partial=False):
    r = schemas.ImpactReport(
        header={"snapshot_sha": "a" * 40, "diff_sha": "b" * 64, "base_sha": "c" * 40,
                "head_sha": "d" * 40, "engine_version": schemas.ENGINE_VERSION,
                "module_versions": {}, "generated_at": "2026-11-13T00:00:00+00:00",
                "partial": partial},
        items=[
            schemas.ReportItem(id="R-001", module="impact_graph", kind="caller",
                               file="src/chat.ts", line=42, symbol="sendMessage",
                               summary="sendMessage called by ChatScreen",
                               source="codegraph callers sendMessage --json",
                               confidence="confirmed", cost_tokens=120),
            schemas.ReportItem(id="R-002", module="typecheck", kind="type_break",
                               file="src/chat.ts", line=10, symbol="sendMessage",
                               summary="sendMessage signature changed",
                               source="tsc --noEmit",
                               confidence="confirmed", cost_tokens=80),
        ],
        unknown=[schemas.UnknownItem(id="U-001", category="dynamic_dispatch",
                                     description="dynamic route name",
                                     affected_files=["src/nav.ts"])],
        stats={"impact_graph": schemas.ModuleStat(status="done", ms=10, items=1)},
    )
    return r.to_dict()


def _verdict(vid, hunk, refs, verdict="risk", scope="introduced",
             reason="reason", missing=None, header="@@ -1,3 +1,4 @@ ", issue=""):
    return {"id": vid,
            "hunk_ref": {"file": "src/chat.ts", "hunk": hunk, "header": header},
            "report_item_refs": list(refs), "verdict": verdict, "scope": scope,
            "reason": reason, "missing": missing, "issue": issue}


def _review_dict(verdicts=None):
    if verdicts is None:
        verdicts = [_verdict("V-001", 1, ["R-001"], reason="retry default flips behaviour"),
                    _verdict("V-002", 2, ["R-002"], verdict="not_risk",
                             reason="clearHistory addition is safe",
                             header="@@ -10,2 +11,3 @@ export function sendMessage(msg: string) {")]
    r = schemas.Review(
        header={"snapshot_sha": "a" * 40, "diff_sha": "b" * 64,
                "report_sha": schemas.canonical_sha256(_report_dict()),
                "partial": False},
        verdicts=[schemas.Verdict(**v) for v in verdicts],
        stats={"model_requests": 1},
    )
    return r.to_dict()


def _hunk_refs():
    return [{"file": "src/chat.ts", "hunk": 1, "header": "@@ -1,3 +1,4 @@ "},
            {"file": "src/chat.ts", "hunk": 2,
             "header": "@@ -10,2 +11,3 @@ export function sendMessage(msg: string) {"}]


class TestAssembler(unittest.TestCase):
    def test_valid_review_unchanged(self):
        report = _report_dict()
        review = _review_dict()
        out, actions = assembler.assemble(report, review, _hunk_refs())
        self.assertEqual(actions, [])
        self.assertFalse(out["header"]["partial"])
        self.assertEqual(schemas.validate_review(out, report), [])
        self.assertEqual(out["verdicts"], review["verdicts"])

    def test_dedupe_same_item_and_hunk(self):
        verdicts = [_verdict("V-001", 1, ["R-001"]),
                    _verdict("V-002", 2, ["R-002"], verdict="not_risk"),
                    _verdict("V-003", 1, ["R-001"], reason="same finding again")]
        out, actions = assembler.assemble(_report_dict(), _review_dict(verdicts),
                                          _hunk_refs())
        self.assertEqual(len(out["verdicts"]), 2)
        self.assertEqual([a["action"] for a in actions], ["dedupe"])
        self.assertTrue(any("duplicate" in lim for lim in out["limitations"]))
        self.assertTrue(out["header"]["partial"])
        self.assertEqual(schemas.validate_review(out, _report_dict()), [])

    def test_drop_unknown_citation(self):
        verdicts = [_verdict("V-001", 1, ["R-999"]),
                    _verdict("V-002", 2, ["R-002"], verdict="not_risk")]
        out, actions = assembler.assemble(_report_dict(), _review_dict(verdicts),
                                          _hunk_refs())
        kinds = [a["action"] for a in actions]
        self.assertIn("drop_unknown_citation", kinds)
        self.assertIn("uncovered_hunk", kinds)  # hunk 1 lost its only verdict
        self.assertEqual(len(out["verdicts"]), 1)
        self.assertTrue(any("R-999" in lim for lim in out["limitations"]))
        self.assertTrue(out["header"]["partial"])
        self.assertEqual(schemas.validate_review(out, _report_dict()), [])

    def test_drop_scope_conflict(self):
        verdicts = [_verdict("V-001", 1, ["R-001"], scope="out_of_scope"),
                    _verdict("V-002", 2, ["R-002"], verdict="not_risk")]
        out, actions = assembler.assemble(_report_dict(), _review_dict(verdicts),
                                          _hunk_refs())
        self.assertIn("drop_scope_conflict", [a["action"] for a in actions])
        self.assertEqual(len(out["verdicts"]), 1)
        self.assertEqual(schemas.validate_review(out, _report_dict()), [])

    def test_uncovered_hunk_in_limitations(self):
        verdicts = [_verdict("V-001", 1, ["R-001"])]
        out, actions = assembler.assemble(_report_dict(), _review_dict(verdicts),
                                          _hunk_refs())
        self.assertIn("uncovered_hunk", [a["action"] for a in actions])
        self.assertTrue(any("src/chat.ts:2 has no verdict" in lim
                            for lim in out["limitations"]))
        self.assertTrue(out["header"]["partial"])

    def test_coverage_follows_dropped_verdict(self):
        report = _report_dict()
        review = _review_dict()
        review["coverage"] = schemas.build_coverage(review["verdicts"],
                                                    _hunk_refs())
        self.assertEqual([c["status"] for c in review["coverage"]],
                         ["judged", "judged"])
        review["verdicts"][0]["report_item_refs"] = ["R-999"]
        out, actions = assembler.assemble(report, review, _hunk_refs())
        self.assertEqual([c["status"] for c in out["coverage"]],
                         ["not_executed", "judged"])
        self.assertEqual(schemas.validate_review(out, report), [])

    def test_no_hunk_refs_skips_completeness(self):
        verdicts = [_verdict("V-001", 1, ["R-001"])]
        out, actions = assembler.assemble(_report_dict(), _review_dict(verdicts))
        self.assertNotIn("uncovered_hunk", [a["action"] for a in actions])

    def test_partial_propagated_from_report(self):
        out, actions = assembler.assemble(_report_dict(partial=True),
                                          _review_dict(), _hunk_refs())
        self.assertIn("report_partial", [a["action"] for a in actions])
        self.assertTrue(out["header"]["partial"])
        self.assertTrue(any("report is partial" in lim for lim in out["limitations"]))

    def test_missing_filled_for_undetermined(self):
        verdicts = [_verdict("V-001", 1, ["R-001"], verdict="undetermined",
                             scope="introduced", reason="cannot tell", missing=None),
                    _verdict("V-002", 2, ["R-002"], verdict="not_risk")]
        out, actions = assembler.assemble(_report_dict(), _review_dict(verdicts),
                                          _hunk_refs())
        self.assertEqual(len(out["verdicts"]), 2)
        self.assertTrue(out["verdicts"][0]["missing"])
        self.assertIn("fill_missing", [a["action"] for a in actions])
        self.assertEqual(schemas.validate_review(out, _report_dict()), [])

    def test_same_hunk_different_issue_kept(self):
        # Two different issues on one hunk, even citing the same ref,
        # are two verdicts — not a duplicate.
        verdicts = [_verdict("V-001", 1, ["R-001"], issue="token 不匹配"),
                    _verdict("V-002", 1, ["R-001"], issue="每次调用新建容器",
                             reason="container recreated per call"),
                    _verdict("V-003", 2, ["R-002"], verdict="not_risk",
                             issue="无问题",
                             header="@@ -10,2 +11,3 @@ export function sendMessage(msg: string) {")]
        out, actions = assembler.assemble(_report_dict(), _review_dict(verdicts),
                                          _hunk_refs())
        self.assertEqual(len(out["verdicts"]), 3)
        self.assertEqual([a["action"] for a in actions], [])
        self.assertEqual(schemas.validate_review(out, _report_dict()), [])

    def test_same_hunk_same_issue_same_refs_deduped(self):
        verdicts = [_verdict("V-001", 1, ["R-001"], issue="token 不匹配"),
                    _verdict("V-002", 1, ["R-001"], issue="token 不匹配",
                             reason="token mismatch again"),
                    _verdict("V-003", 2, ["R-002"], verdict="not_risk",
                             issue="无问题",
                             header="@@ -10,2 +11,3 @@ export function sendMessage(msg: string) {")]
        out, actions = assembler.assemble(_report_dict(), _review_dict(verdicts),
                                          _hunk_refs())
        self.assertEqual(len(out["verdicts"]), 2)
        self.assertIn("dedupe", [a["action"] for a in actions])
        self.assertEqual([v["id"] for v in out["verdicts"]], ["V-001", "V-002"])
        self.assertEqual(schemas.validate_review(out, _report_dict()), [])

    def test_empty_reason_dropped(self):
        verdicts = [_verdict("V-001", 1, ["R-001"], reason=""),
                    _verdict("V-002", 2, ["R-002"], verdict="not_risk")]
        out, actions = assembler.assemble(_report_dict(), _review_dict(verdicts),
                                          _hunk_refs())
        self.assertEqual(len(out["verdicts"]), 1)
        self.assertIn("drop_invalid_verdict", [a["action"] for a in actions])

    def test_header_fields_filled(self):
        report = _report_dict()
        review = _review_dict()
        del review["header"]["report_sha"]
        out, actions = assembler.assemble(report, review, _hunk_refs())
        self.assertEqual(out["header"]["report_sha"],
                         schemas.canonical_sha256(report))
        self.assertIn("header_fixed", [a["action"] for a in actions])
        self.assertEqual(schemas.validate_review(out, report), [])

    def test_renumber_after_drop(self):
        verdicts = [_verdict("V-001", 1, ["R-001"]),
                    _verdict("V-002", 2, ["R-999"], verdict="not_risk"),
                    _verdict("V-003", 2, ["R-002"], verdict="not_risk")]
        out, actions = assembler.assemble(_report_dict(), _review_dict(verdicts),
                                          _hunk_refs())
        self.assertEqual([v["id"] for v in out["verdicts"]], ["V-001", "V-002"])
        self.assertEqual(out["verdicts"][1]["report_item_refs"], ["R-002"])
        self.assertIn("renumber", [a["action"] for a in actions])
        self.assertEqual(schemas.validate_review(out, _report_dict()), [])

    def test_assemble_does_not_mutate_input(self):
        report = _report_dict()
        review = _review_dict()
        snapshot = copy.deepcopy(review)
        assembler.assemble(report, review, _hunk_refs())
        self.assertEqual(review, snapshot)

    def test_verdict_for_hunk_not_in_diff_dropped(self):
        verdicts = [_verdict("V-001", 1, ["R-001"]),
                    _verdict("V-002", 99, ["R-002"], verdict="not_risk")]
        out, actions = assembler.assemble(_report_dict(), _review_dict(verdicts),
                                          _hunk_refs())
        self.assertEqual(len(out["verdicts"]), 1)
        self.assertIn("drop_invalid_verdict", [a["action"] for a in actions])
        self.assertEqual(schemas.validate_review(out, _report_dict()), [])


if __name__ == "__main__":
    unittest.main()
