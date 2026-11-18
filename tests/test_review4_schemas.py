"""Tests for review4.schemas (stdlib unittest)."""
import sys
import unittest
from dataclasses import asdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from review4 import schemas


def _report_dict():
    r = schemas.ImpactReport(
        header={"snapshot_sha": "a" * 40, "diff_sha": "b" * 64, "base_sha": "c" * 40,
                "head_sha": "d" * 40, "engine_version": schemas.ENGINE_VERSION,
                "module_versions": {}, "generated_at": "2026-11-13T00:00:00+00:00",
                "partial": False},
        items=[schemas.ReportItem(id="R-001", module="impact_graph", kind="caller",
                                  file="src/chat.ts", line=42, symbol="sendMessage",
                                  summary="sendMessage called by ChatScreen",
                                  source="codegraph callers sendMessage --json",
                                  confidence="confirmed", cost_tokens=120)],
        unknown=[schemas.UnknownItem(id="U-001", category="dynamic_dispatch",
                                     description="dynamic route", affected_files=["src/nav.ts"])],
        limitations=[],
        stats={"impact_graph": schemas.ModuleStat(status="done", ms=10, items=1)},
    )
    return r.to_dict()


def _review_dict():
    v = schemas.Review(
        header={"snapshot_sha": "a" * 40, "diff_sha": "b" * 64, "report_sha": "e" * 64,
                "partial": False},
        verdicts=[schemas.Verdict(
            id="V-001",
            hunk_ref=schemas.HunkRef(file="src/chat.ts", hunk=1, header="@@ -1,3 +1,4 @@", page=1),
            report_item_refs=["R-001"], verdict="risk", scope="introduced",
            reason="retry default flips behaviour")],
        stats={"model_requests": 1},
    )
    return v.to_dict()


class TestSchemas(unittest.TestCase):
    def test_report_round_trip_valid(self):
        d = _report_dict()
        self.assertEqual(schemas.validate_report(d), [])
        r2 = schemas.ImpactReport.from_dict(d)
        self.assertEqual(r2.to_dict(), d)
        self.assertEqual(r2.item_ids(), {"R-001"})

    def test_report_rejects_bad_protocol_and_dup_id(self):
        d = _report_dict()
        d["protocol"] = "review-3-multi-agent"
        self.assertTrue(any("protocol" in e for e in schemas.validate_report(d)))
        d = _report_dict()
        d["items"].append(dict(d["items"][0]))
        self.assertTrue(any("duplicate" in e for e in schemas.validate_report(d)))
        d = _report_dict()
        d["items"][0]["confidence"] = "maybe"
        self.assertTrue(any("confidence" in e for e in schemas.validate_report(d)))

    def test_review_round_trip_valid(self):
        d = _review_dict()
        self.assertEqual(schemas.validate_review(d, _report_dict()), [])
        r2 = schemas.Review.from_dict(d)
        self.assertEqual(r2.to_dict(), d)

    def test_review_citation_check(self):
        d = _review_dict()
        d["verdicts"][0]["report_item_refs"] = ["R-999"]
        errs = schemas.validate_review(d, _report_dict())
        self.assertTrue(any("R-999" in e for e in errs))

    def test_review_scope_verdict_consistency(self):
        d = _review_dict()
        d["verdicts"][0]["scope"] = "out_of_scope"
        errs = schemas.validate_review(d)
        self.assertTrue(any("out_of_scope" in e for e in errs))
        d = _review_dict()
        d["verdicts"][0]["verdict"] = "undetermined"
        d["verdicts"][0]["missing"] = None
        errs = schemas.validate_review(d)
        self.assertTrue(any("missing" in e for e in errs))

    def test_canonical_sha256_stable(self):
        a = schemas.canonical_sha256({"b": 1, "a": [1, 2]})
        b = schemas.canonical_sha256({"a": [1, 2], "b": 1})
        self.assertEqual(a, b)
        self.assertEqual(len(a), 64)

    def test_coverage_validation(self):
        d = _review_dict()
        d["coverage"] = [{"hunk_ref": {"file": "src/chat.ts", "hunk": 1,
                                       "header": "@@ -1,3 +1,4 @@"},
                          "status": "judged"}]
        self.assertEqual(schemas.validate_review(d, _report_dict()), [])
        d["coverage"][0]["status"] = "unknown"
        errs = schemas.validate_review(d, _report_dict())
        self.assertTrue(any("status" in e for e in errs))

    def test_additional_hunk_refs_validation(self):
        d = _review_dict()
        d["verdicts"][0]["additional_hunk_refs"] = [
            {"file": "src/chat.ts", "hunk": 2, "header": "@@ -10,2 +11,3 @@"}]
        self.assertEqual(schemas.validate_review(d, _report_dict()), [])
        d["verdicts"][0]["additional_hunk_refs"] = [{"file": "src/chat.ts"}]
        errs = schemas.validate_review(d, _report_dict())
        self.assertTrue(any("additional_hunk_refs" in e for e in errs))

    def test_build_coverage(self):
        hunks = [{"file": "src/chat.ts", "hunk": 1, "header": "@@ -1,3 +1,4 @@", "page": 1},
                 {"file": "src/chat.ts", "hunk": 2, "header": "@@ -10,2 +11,3 @@", "page": 1},
                 {"file": "src/chat.ts", "hunk": 3, "header": "@@ -20,1 +21,1 @@", "page": 1}]
        verdicts = [
            {"hunk_ref": {"file": "src/chat.ts", "hunk": 1}, "verdict": "risk"},
            {"hunk_ref": {"file": "src/chat.ts", "hunk": 2},
             "verdict": "undetermined", "undetermined_kind": "model"},
            {"hunk_ref": {"file": "src/chat.ts", "hunk": 3},
             "verdict": "undetermined", "undetermined_kind": "failed"},
        ]
        cov = schemas.build_coverage(verdicts, hunks)
        self.assertEqual([c["status"] for c in cov],
                         ["judged", "judged", "failed"])
        cov = schemas.build_coverage(verdicts[:1], hunks)
        self.assertEqual([c["status"] for c in cov],
                         ["judged", "not_executed", "not_executed"])


    def test_build_coverage_aggregates_multi_verdict(self):
        hunks = [{"file": "src/chat.ts", "hunk": 1, "header": "@@ -1,3 +1,4 @@", "page": 1},
                 {"file": "src/chat.ts", "hunk": 2, "header": "@@ -10,2 +11,3 @@", "page": 1},
                 {"file": "src/chat.ts", "hunk": 3, "header": "@@ -20,1 +21,1 @@", "page": 1}]
        verdicts = [
            {"hunk_ref": {"file": "src/chat.ts", "hunk": 1}, "verdict": "risk"},
            {"hunk_ref": {"file": "src/chat.ts", "hunk": 1},
             "verdict": "undetermined", "undetermined_kind": "failed"},
            {"hunk_ref": {"file": "src/chat.ts", "hunk": 2},
             "verdict": "undetermined", "undetermined_kind": "failed"},
            {"hunk_ref": {"file": "src/chat.ts", "hunk": 3},
             "verdict": "undetermined", "undetermined_kind": "not_executed"},
        ]
        cov = schemas.build_coverage(verdicts, hunks)
        self.assertEqual([c["status"] for c in cov],
                         ["judged", "failed", "not_executed"])

    def test_validate_review_rejects_risk_plus_not_risk_same_hunk(self):
        d = _review_dict()
        d["verdicts"].append({
            "id": "V-002",
            "hunk_ref": {"file": "src/chat.ts", "hunk": 1,
                         "header": "@@ -1,3 +1,4 @@", "page": 1},
            "report_item_refs": ["R-001"], "verdict": "not_risk",
            "scope": "introduced", "reason": "looks safe", "missing": None})
        errs = schemas.validate_review(d, _report_dict())
        self.assertTrue(any("both risk" in e for e in errs))

    def test_validate_review_accepts_multi_risk_same_hunk(self):
        d = _review_dict()
        d["verdicts"][0]["issue"] = "token 不匹配"
        d["verdicts"].append({
            "id": "V-002",
            "hunk_ref": {"file": "src/chat.ts", "hunk": 1,
                         "header": "@@ -1,3 +1,4 @@", "page": 1},
            "report_item_refs": ["R-001"], "verdict": "risk",
            "scope": "introduced", "reason": "container recreated",
            "issue": "每次调用新建容器", "missing": None})
        self.assertEqual(schemas.validate_review(d, _report_dict()), [])

    def test_verdict_issue_defaults_empty(self):
        v = schemas.Verdict(
            id="V-001",
            hunk_ref=schemas.HunkRef(file="a.ts", hunk=1, header="@@"),
            report_item_refs=[], verdict="risk", scope="introduced",
            reason="r")
        self.assertEqual(v.issue, "")
        d = asdict(v)
        del d["issue"]
        self.assertEqual(schemas.Verdict(**d).issue, "")


if __name__ == "__main__":
    unittest.main()
