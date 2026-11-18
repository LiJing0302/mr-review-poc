"""Tests for review4.eval (stdlib unittest).

Recall/accuracy are computed from fake report/review dicts plus the
extended MR 5174 fixture (draft annotations) and small temp annotation
files for the judgment paths.
"""
import json
import sys
import tempfile
import unittest
from dataclasses import asdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from review4 import ENGINE_VERSION, eval as ev
from review4 import schemas

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "tests" / "fixtures" / "mr_5174_review_cases.json"


def _headers(fixture=None):
    if fixture is None:
        fixture = {"base": "b" * 40, "head": "h" * 40,
                   "diff_sha256": "d" * 64}
    report_header = {"snapshot_sha": fixture["head"],
                     "diff_sha": fixture["diff_sha256"],
                     "base_sha": fixture["base"], "head_sha": fixture["head"],
                     "engine_version": ENGINE_VERSION, "module_versions": {},
                     "generated_at": "2026-11-13T00:00:00+00:00", "partial": False}
    review_header = {"snapshot_sha": fixture["head"],
                     "diff_sha": fixture["diff_sha256"],
                     "report_sha": "e" * 64, "partial": False}
    return report_header, review_header


def _report(fixture=None, items=()):
    header, _ = _headers(fixture)
    objs = [schemas.ReportItem(**i) for i in items]
    return schemas.ImpactReport(header=header, items=objs).to_dict()


def _item(id, module, kind, file=None, symbol=None):
    return asdict(schemas.ReportItem(
        id=id, module=module, kind=kind, file=file, line=1, symbol=symbol,
        summary=f"{module}/{kind}", source="test", confidence="confirmed"))


def _review(fixture=None, verdicts=()):
    _, header = _headers(fixture)
    objs = []
    for v in verdicts:
        v = dict(v)
        v["hunk_ref"] = schemas.HunkRef(**v["hunk_ref"])
        objs.append(schemas.Verdict(**v))
    return schemas.Review(header=header, verdicts=objs).to_dict()


def _verdict(id, file, hunk, verdict, scope, missing=None):
    return asdict(schemas.Verdict(
        id=id, hunk_ref=schemas.HunkRef(file=file, hunk=hunk, header="@@ -1,1 +1,1 @@"),
        report_item_refs=[], verdict=verdict, scope=scope,
        reason="test", missing=missing))


class TestFactMatching(unittest.TestCase):
    def test_exact_match(self):
        fact = {"id": "F-1", "module": "impact_graph", "kind": "caller",
                "file": "src/chat.ts", "symbol": "sendMessage"}
        item = _item("R-1", "impact_graph", "caller", "src/chat.ts", "sendMessage")
        self.assertTrue(ev.fact_matches(fact, item))

    def test_no_substring_match(self):
        fact = {"id": "F-1", "module": "impact_graph", "kind": "caller",
                "file": "src/chat.ts", "symbol": "sendMessage"}
        # Different file that merely contains the wanted path.
        item = _item("R-1", "impact_graph", "caller", "src/chat.test.ts",
                     "sendMessage")
        self.assertFalse(ev.fact_matches(fact, item))
        # Different symbol that merely contains the wanted symbol.
        item = _item("R-1", "impact_graph", "caller", "src/chat.ts",
                     "sendMessageExtra")
        self.assertFalse(ev.fact_matches(fact, item))
        # Shorter symbol must not match a longer wanted symbol either.
        item = _item("R-1", "impact_graph", "caller", "src/chat.ts", "send")
        self.assertFalse(ev.fact_matches(fact, item))

    def test_null_field_is_wildcard(self):
        fact = {"id": "F-1", "module": "state_flow", "kind": "lifecycle",
                "file": None, "symbol": None}
        item = _item("R-1", "state_flow", "lifecycle", "src/any.ts", "whatever")
        self.assertTrue(ev.fact_matches(fact, item))
        # Wrong module/kind still fails even with wildcards elsewhere.
        item = _item("R-1", "state_flow", "consumer", "src/any.ts", "whatever")
        self.assertFalse(ev.fact_matches(fact, item))

    def test_item_id_match_wins(self):
        fact = {"id": "F-1", "module": "other_module", "kind": "other",
                "file": "nope.ts", "symbol": "nope", "item_id": "R-7"}
        item = _item("R-7", "impact_graph", "caller", "src/chat.ts", "sendMessage")
        self.assertTrue(ev.fact_matches(fact, item))
        item = _item("R-8", "impact_graph", "caller", "src/chat.ts", "sendMessage")
        self.assertFalse(ev.fact_matches(fact, item))

    def test_fact_recall_counts(self):
        cases = [{"id": "c1", "facts": [
            {"id": "F-1", "module": "impact_graph", "kind": "caller",
             "file": "src/chat.ts", "symbol": None},
            {"id": "F-2", "module": "state_flow", "kind": "lifecycle",
             "file": None, "symbol": None},
            {"id": "F-3", "module": "contracts", "kind": "default",
             "file": "src/missing.ts", "symbol": None}]}]
        report = _report(items=[
            _item("R-1", "impact_graph", "caller", "src/chat.ts", "sendMessage"),
            _item("R-2", "state_flow", "lifecycle", "src/nav.ts", None)])
        result = ev.fact_recall(report, cases)
        self.assertEqual((result["total"], result["matched"]), (3, 2))
        self.assertAlmostEqual(result["recall"], 2 / 3)
        self.assertEqual(result["per_case"][0]["missing_facts"], ["F-3"])


class TestVerdictMapping(unittest.TestCase):
    def test_hunks_match_exact_file_and_hunk(self):
        case = {"id": "c1", "hunks": [{"file": "src/a.ts", "hunk": 2}], "facts": []}
        verdicts = [
            _verdict("V-1", "src/a.ts", 1, "risk", "introduced"),
            _verdict("V-2", "src/a.ts", 2, "risk", "introduced"),
            _verdict("V-3", "src/b.ts", 2, "risk", "introduced")]
        matched = ev.verdicts_for_case(case, verdicts)
        self.assertEqual([v["id"] for v in matched], ["V-2"])

    def test_fallback_to_fact_files(self):
        case = {"id": "c1", "hunks": [], "facts": [
            {"id": "F-1", "module": "m", "kind": "k", "file": "src/x.ts"},
            {"id": "F-2", "module": "m", "kind": "k", "file": None}]}
        verdicts = [
            _verdict("V-1", "src/x.ts", 1, "risk", "introduced"),
            _verdict("V-2", "src/y.ts", 1, "risk", "introduced")]
        matched = ev.verdicts_for_case(case, verdicts)
        self.assertEqual([v["id"] for v in matched], ["V-1"])

    def test_no_hunks_no_files_is_unjudged(self):
        case = {"id": "c1", "hunks": [], "facts": [
            {"id": "F-1", "module": "m", "kind": "k", "file": None}]}
        verdicts = [_verdict("V-1", "src/x.ts", 1, "risk", "introduced")]
        self.assertEqual(ev.verdicts_for_case(case, verdicts), [])


class TestJudgmentAccuracy(unittest.TestCase):
    def _annotations(self):
        return {"base": "b" * 40, "head": "h" * 40, "diff_sha256": "d" * 64,
                "cases": [
                    {"id": "c1", "hunks": [{"file": "src/a.ts", "hunk": 1}],
                     "facts": [], "expected_verdict": {"verdict": "risk", "scope": "introduced"}},
                    {"id": "c2", "hunks": [{"file": "src/b.ts", "hunk": 1}],
                     "facts": [], "expected_verdict": {"verdict": "risk", "scope": "introduced"}},
                    {"id": "c3", "hunks": [{"file": "src/c.ts", "hunk": 1}],
                     "facts": [], "expected_verdict": {"verdict": "not_risk", "scope": "introduced"}},
                    {"id": "c4", "hunks": [{"file": "src/d.ts", "hunk": 1}],
                     "facts": [], "expected_verdict": {"verdict": "risk", "scope": "introduced"}}]}

    def test_accuracy_counts_undetermined_separately(self):
        review = _review(verdicts=[
            _verdict("V-1", "src/a.ts", 1, "risk", "introduced"),       # correct
            _verdict("V-2", "src/b.ts", 1, "not_risk", "introduced"),   # incorrect
            _verdict("V-3", "src/c.ts", 1, "undetermined", "introduced",
                     missing="need the contract"),                      # undetermined
            # c4: no verdict -> unjudged
        ])
        result = ev.judgment_accuracy(review, self._annotations()["cases"])
        self.assertEqual(result["judged"], 2)
        self.assertEqual(result["correct"], 1)
        self.assertEqual(result["incorrect"], 1)
        self.assertEqual(result["undetermined"], 1)
        self.assertEqual(result["unjudged"], 1)
        self.assertAlmostEqual(result["accuracy"], 0.5)
        by_id = {c["id"]: c["status"] for c in result["per_case"]}
        self.assertEqual(by_id, {"c1": "correct", "c2": "incorrect",
                                 "c3": "undetermined", "c4": "unjudged"})

    def test_scope_must_match_too(self):
        review = _review(verdicts=[
            _verdict("V-1", "src/a.ts", 1, "risk", "triggered")])
        result = ev.judgment_accuracy(review, self._annotations()["cases"])
        self.assertEqual(result["correct"], 0)
        self.assertEqual(result["incorrect"], 1)


class TestNormalizeIssue(unittest.TestCase):
    def test_lowercase_strips_punctuation_truncates(self):
        self.assertEqual(ev.normalize_issue("Token 不匹配！"), "token 不匹配")
        self.assertEqual(ev.normalize_issue("  每次调用新建容器  "),
                         "每次调用新建容器")
        self.assertEqual(ev.normalize_issue(""), "")
        self.assertEqual(ev.normalize_issue(None), "")
        self.assertTrue(len(ev.normalize_issue("x" * 200)) <= 80)


class TestVerdictDuplicates(unittest.TestCase):
    def _v(self, vid, reason, issue, refs, hunk=1, file="f.ts"):
        return {"id": vid, "verdict": "risk", "reason": reason,
                "issue": issue, "report_item_refs": list(refs),
                "hunk_ref": {"file": file, "hunk": hunk,
                             "header": "@@ -1 +1 @@"}}

    def test_same_hunk_different_issues_not_duplicates(self):
        risks = [self._v("V-001", "token 不匹配导致鉴权失败", "token 不匹配",
                         ["R-001"]),
                 self._v("V-002", "每次调用都新建容器造成泄漏", "每次调用新建容器",
                         ["R-001"])]
        self.assertEqual(ev.group_duplicate_verdicts(risks), [])

    def test_cross_hunk_different_issues_not_duplicates(self):
        risks = [self._v("V-001", "token 不匹配导致鉴权失败", "token 不匹配",
                         ["R-001"], hunk=1),
                 self._v("V-002", "每次调用都新建容器造成泄漏", "每次调用新建容器",
                         ["R-001"], hunk=2)]
        self.assertEqual(ev.group_duplicate_verdicts(risks), [])

    def test_same_issue_is_duplicate(self):
        risks = [self._v("V-001", "token 与注册表不一致", "Token 不匹配！",
                         ["R-001"]),
                 self._v("V-002", "鉴权 token 对不上注册值", "token 不匹配",
                         ["R-002"])]
        groups = ev.group_duplicate_verdicts(risks)
        self.assertEqual(len(groups), 1)
        self.assertEqual(groups[0]["member_ids"], ["V-001", "V-002"])

    def test_unlabelled_shared_ref_still_groups(self):
        # Legacy verdicts without labels fall back to the old
        # citation signal.
        risks = [self._v("V-001", "alpha bug in foo", "", ["R-001"]),
                 self._v("V-002", "beta bug in bar", "", ["R-001"])]
        groups = ev.group_duplicate_verdicts(risks)
        self.assertEqual(len(groups), 1)
        self.assertEqual(groups[0]["member_ids"], ["V-001", "V-002"])


class TestEvaluate(unittest.TestCase):
    def test_evaluate_with_extended_fixture(self):
        fixture = json.loads(FIXTURE.read_text())
        report = _report(fixture, items=[
            _item("R-1", "state_flow", "state_creation", "src/chat.ts", "conversation"),
            _item("R-2", "impact_graph", "caller", "src/nav.ts", None),
            _item("R-3", "build_facts", "hash", None, None),
            _item("R-4", "test_mapping", "test", None, None)])
        review = _review(fixture, verdicts=[
            _verdict("V-1", "src/chat.ts", 1, "risk", "introduced")])
        result = ev.evaluate(report, review, FIXTURE)
        self.assertTrue(result["snapshot_match"])
        self.assertEqual(result["annotations"]["status"], "draft")
        self.assertEqual(result["annotations"]["cases"], 5)
        # 13 draft facts (contracts facts removed 2026-11-15 with the
        # module); 5 match by module+kind (facts pin no file/symbol).
        self.assertEqual((result["fact_recall"]["total"],
                          result["fact_recall"]["matched"]), (13, 5))
        self.assertAlmostEqual(result["fact_recall"]["recall"], 5 / 13)
        # Draft facts pin no file, so no verdict can be attributed: all unjudged.
        acc = result["judgment_accuracy"]
        self.assertEqual(acc["judged"], 0)
        self.assertIsNone(acc["accuracy"])
        self.assertEqual(acc["unjudged"], 5)
        unresolved_types = [u["type"] for u in result["unresolved"]]
        self.assertEqual(unresolved_types.count("missing_fact"), 8)
        self.assertEqual(unresolved_types.count("unjudged_case"), 5)

    def test_evaluate_rejects_snapshot_mismatch(self):
        fixture = json.loads(FIXTURE.read_text())
        wrong = dict(fixture, head="0" * 40)
        report = _report(wrong, items=[])
        review = _review(wrong, verdicts=[])
        with self.assertRaises(ValueError):
            ev.evaluate(report, review, FIXTURE)

    def test_evaluate_end_to_end_with_temp_annotations(self):
        ann = {"base": "b" * 40, "head": "h" * 40, "diff_sha256": "d" * 64,
               "annotations_status": "final",
               "cases": [{"id": "c1",
                          "hunks": [{"file": "src/a.ts", "hunk": 1}],
                          "facts": [{"id": "F-1", "module": "impact_graph",
                                     "kind": "caller", "file": "src/a.ts",
                                     "symbol": "f"}],
                          "expected_verdict": {"verdict": "risk", "scope": "introduced"}}]}
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "ann.json"
            path.write_text(json.dumps(ann))
            report = _report(items=[
                _item("R-1", "impact_graph", "caller", "src/a.ts", "f")])
            review = _review(verdicts=[
                _verdict("V-1", "src/a.ts", 1, "risk", "introduced")])
            result = ev.evaluate(report, review, path)
        self.assertAlmostEqual(result["fact_recall"]["recall"], 1.0)
        self.assertAlmostEqual(result["judgment_accuracy"]["accuracy"], 1.0)
        self.assertEqual(result["unresolved"], [])


class TestLoadAnnotations(unittest.TestCase):
    def test_extended_fixture_loads(self):
        data = ev.load_annotations(FIXTURE)
        self.assertEqual(data["annotations_status"], "draft")
        self.assertEqual(len(data["cases"]), 5)
        for case in data["cases"]:
            self.assertIn("facts", case)
            self.assertIn("expected_verdict", case)
            self.assertIn("hunks", case)

    def test_rejects_malformed(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "bad.json"
            path.write_text(json.dumps({"base": "b" * 40}))
            with self.assertRaises(ValueError):
                ev.load_annotations(path)
            path.write_text(json.dumps({"base": "b" * 40, "head": "h" * 40,
                                        "diff_sha256": "d" * 64,
                                        "cases": [{"id": "c1"}, {"id": "c1"}]}))
            with self.assertRaises(ValueError):
                ev.load_annotations(path)


class TestCompareAndBootstrap(unittest.TestCase):
    def test_compare_runs(self):
        a = {"fact_recall": {"recall": 0.5,
                             "per_case": [{"id": "c1", "recall": 0.5}]},
             "judgment_accuracy": {"accuracy": 0.5}}
        b = {"fact_recall": {"recall": 0.75,
                             "per_case": [{"id": "c1", "recall": 0.75}]},
             "judgment_accuracy": {"accuracy": 0.5}}
        out = ev.compare_runs(a, b)
        self.assertAlmostEqual(out["delta"]["fact_recall"], 0.25)
        self.assertAlmostEqual(out["delta"]["judgment_accuracy"], 0.0)
        self.assertEqual(out["direction"]["fact_recall"], "improved")
        self.assertEqual(out["direction"]["judgment_accuracy"], "unchanged")
        self.assertEqual(out["per_case_recall"][0]["delta"], 0.25)

    def test_bootstrap_ci(self):
        values = [1, 0, 1, 1, 0]
        out = ev.bootstrap_ci(values, n=1000)
        self.assertAlmostEqual(out["mean"], 0.6)
        self.assertLessEqual(out["lo"], out["mean"])
        self.assertGreaterEqual(out["hi"], out["mean"])
        self.assertTrue(0.0 <= out["lo"] <= out["hi"] <= 1.0)
        # Deterministic: same seed gives the same interval.
        self.assertEqual(out, ev.bootstrap_ci(values, n=1000))
        with self.assertRaises(ValueError):
            ev.bootstrap_ci([])
        with self.assertRaises(ValueError):
            ev.bootstrap_ci(values, n=0)

    def test_graph_accuracy_is_a_stub(self):
        with self.assertRaises(NotImplementedError):
            ev.graph_accuracy({})


if __name__ == "__main__":
    unittest.main()
