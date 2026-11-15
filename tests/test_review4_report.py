"""Tests for review4.report (stdlib unittest, no repo needed)."""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from review4 import ENGINE_VERSION, report, schemas


def _item(i, module, kind, file, line, symbol, summary, cost=10):
    return schemas.ReportItem(id=f"R-{i:03d}", module=module, kind=kind, file=file,
                              line=line, symbol=symbol, summary=summary,
                              source=f"{module} test", confidence="confirmed",
                              cost_tokens=cost)


def _header():
    return {"snapshot_sha": "a" * 40, "diff_sha": "b" * 64, "base_sha": "c" * 40,
            "head_sha": "d" * 40, "engine_version": ENGINE_VERSION,
            "module_versions": {}, "generated_at": "2026-11-13T00:00:00+00:00",
            "partial": False}


class TestSort(unittest.TestCase):
    def test_sort_order_type_break_first(self):
        items = [
            _item(1, "test_mapping", "test", "src/chat.ts", 11, "sendMessage",
                  "sendMessage: has direct test in src/chat.test.ts"),
            _item(2, "ast_changes", "symbol_added", "src/chat.ts", 14, "n",
                  "n: variable added in src/chat.ts:14"),
            _item(3, "ast_changes", "default_modified", "src/chat.ts", 5, "DEFAULT_RETRY",
                  "DEFAULT_RETRY: variable modified in src/chat.ts:5"),
            _item(4, "typecheck", "type_break", "src/chat.ts", 12, None,
                  "TS2322: Type 'string' is not assignable to type 'number'"),
            _item(5, "ast_changes", "symbol_modified", "src/chat.ts", 11, "sendMessage",
                  "sendMessage: function modified in src/chat.ts:11"),
            _item(6, "impact_graph", "caller", "src/screens/ChatScreen.ts", 24,
                  "sendMessage", "send (src/screens/ChatScreen.ts:24) calls sendMessage"),
            _item(7, "impact_graph", "caller", "src/chat.test.ts", 6,
                  "sendMessage", "testSendMessage (src/chat.test.ts:6) calls sendMessage"),
        ]
        ordered = report.sort_items(items)
        kinds = [x.kind for x in ordered]
        # type_break > symbol_modified-with-2-callers > default_modified > rest
        self.assertEqual(kinds[0], "type_break")
        self.assertEqual(kinds[1], "symbol_modified")
        self.assertEqual(ordered[1].symbol, "sendMessage")
        self.assertEqual(kinds[2], "default_modified")
        self.assertEqual(ordered[2].symbol, "DEFAULT_RETRY")
        # callers come after the ast_changes group
        self.assertIn("caller", kinds[3:])
        # test items last
        self.assertEqual(kinds[-1], "test")

    def test_symbol_modified_without_many_callers_after_defaults(self):
        items = [
            _item(1, "ast_changes", "default_modified", "src/chat.ts", 5, "DEFAULT_RETRY",
                  "DEFAULT_RETRY: variable modified in src/chat.ts:5"),
            _item(2, "ast_changes", "symbol_modified", "src/nav.ts", 20, "navigateToChat",
                  "navigateToChat: function modified in src/nav.ts:20"),
            _item(3, "impact_graph", "caller", "src/chat.ts", 12, "sendMessage",
                  "sendMessage (src/chat.ts:12) references DEFAULT_RETRY"),
        ]
        ordered = report.sort_items(items)
        # navigateToChat has 0 callers -> rank 3, after default_modified (rank 2)
        self.assertEqual([x.symbol for x in ordered],
                         ["DEFAULT_RETRY", "navigateToChat", "sendMessage"])

    def test_phase1_kinds_ranked(self):
        # secret with type_break; import_cycle with symbol changes;
        # local_capture with impact; rule_hit before lint before build
        # before i18n inside the last tier.
        items = [
            _item(1, "i18n", "hardcoded_string", "src/a.ts", 3, None, "hardcoded"),
            _item(2, "build_facts", "dependency", "package.json", 1, None, "dep"),
            _item(3, "lint", "unused", "src/a.ts", 2, None, "unused"),
            _item(4, "rules", "rule_hit", "src/a.ts", 1, None, "rule"),
            _item(5, "locals", "local_capture", "src/a.ts", 9, "raf1", "capture"),
            _item(6, "import_cycles", "import_cycle", "src/a.ts", 1, None, "cycle"),
            _item(7, "secrets", "secret", "src/a.ts", 1, None, "secret"),
            _item(8, "typecheck", "type_break", "src/a.ts", 1, None, "type"),
        ]
        ordered = report.sort_items(items)
        kinds = [x.kind for x in ordered]
        self.assertEqual(kinds[:2], ["secret", "type_break"])
        self.assertEqual(kinds[2], "import_cycle")
        self.assertEqual(kinds[3], "local_capture")
        self.assertEqual(kinds[4:], ["rule_hit", "unused", "dependency",
                                     "hardcoded_string"])

    def test_no_direct_test_sorts_before_has_test(self):
        items = [
            _item(1, "test_mapping", "test", "src/chat.ts", 11, "sendMessage",
                  "sendMessage: has direct test in src/chat.test.ts"),
            _item(2, "test_mapping", "test", "src/chat.ts", 5, "DEFAULT_RETRY",
                  "DEFAULT_RETRY: no direct test"),
        ]
        ordered = report.sort_items(items)
        self.assertEqual(ordered[0].symbol, "DEFAULT_RETRY")
        self.assertEqual(ordered[1].symbol, "sendMessage")

    def test_estimate_tokens(self):
        self.assertEqual(report.estimate_tokens(""), 1)
        self.assertEqual(report.estimate_tokens("x" * 300), 100)
        self.assertEqual(report.estimate_tokens("x" * 301), 100)


class TestBuildReport(unittest.TestCase):
    def _built(self, token_budget=30000):
        items = [_item(1, "typecheck", "type_break", "src/chat.ts", 12, None,
                       "TS2322: bad type", cost=50)]
        unknown = [schemas.UnknownItem(id="U-001", category="native_bridge",
                                       description="native bridge call",
                                       affected_files=["src/nav.ts"])]
        stats = {"typecheck": schemas.ModuleStat(status="done", ms=5, items=1)}
        return report.build_report(items, unknown, stats, _header(),
                                   token_budget=token_budget)

    def test_build_validates(self):
        d = self._built()
        self.assertEqual(schemas.validate_report(d), [])
        self.assertEqual(d["items"][0]["kind"], "type_break")
        self.assertEqual(d["header"]["total_tokens"], 50)
        self.assertFalse(d["header"]["over_budget"])
        self.assertEqual(d["header"]["token_budget"], 30000)
        self.assertEqual(len(d["unknown"]), 1)

    def test_over_budget_flag(self):
        d = self._built(token_budget=10)
        self.assertTrue(d["header"]["over_budget"])
        self.assertEqual(d["header"]["total_tokens"], 50)


class TestGetReportPage(unittest.TestCase):
    def _report(self, n=5):
        items = [_item(i + 1, "ast_changes", "symbol_added", "src/x.ts", i + 1,
                       f"s{i}", f"s{i}: added", cost=10) for i in range(n)]
        unknown = [schemas.UnknownItem(id="U-001", category="dynamic_dispatch",
                                       description="dynamic import",
                                       affected_files=["src/x.ts"])]
        return report.build_report(items, unknown, {}, _header())

    def test_pages(self):
        d = self._report(5)
        p1 = report.get_report_page(d, 1, 2)
        self.assertEqual(p1["page"], 1)
        self.assertEqual(p1["page_count"], 3)
        self.assertEqual(len(p1["items"]), 2)
        self.assertEqual(p1["total_items"], 5)
        self.assertEqual(len(p1["unknown"]), 1)  # unknown is never paged out
        p3 = report.get_report_page(d, 3, 2)
        self.assertEqual(p3["page"], 3)
        self.assertEqual(len(p3["items"]), 1)

    def test_page_clamping(self):
        d = self._report(5)
        self.assertEqual(report.get_report_page(d, 0, 2)["page"], 1)
        self.assertEqual(report.get_report_page(d, 99, 2)["page"], 3)

    def test_empty_report(self):
        d = report.build_report([], [], {}, _header())
        p = report.get_report_page(d, 1, 10)
        self.assertEqual(p["page_count"], 0)
        self.assertEqual(p["items"], [])

    def test_bad_page_size(self):
        d = self._report(2)
        with self.assertRaises(ValueError):
            report.get_report_page(d, 1, 0)

    def test_item_token_cost_honors_dict_cost_tokens(self):
        # A report dict (after to_dict) still carries cost_tokens;
        # it must be honored, not re-estimated from text.
        item = {"summary": "s", "source": "x", "file": "a.ts",
                "symbol": "f", "cost_tokens": 100}
        self.assertEqual(report.item_token_cost(item), 100)
        item["cost_tokens"] = 0
        self.assertGreater(report.item_token_cost(item), 0)


if __name__ == "__main__":
    unittest.main()
