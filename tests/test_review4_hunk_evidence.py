"""Tests for review4.hunk_evidence (per-hunk evidence attachment)."""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from review4 import diffparse, hunk_evidence

DIFF = """diff --git a/src/chat.ts b/src/chat.ts
index 1111111..2222222 100644
--- a/src/chat.ts
+++ b/src/chat.ts
@@ -1,3 +1,4 @@
 import { store } from './store';
+import { retry } from './retry';
 export function sendMessage(msg: string) {
-  store.send(msg);
+  store.send(msg, { retry: true });
 }
@@ -10,2 +11,3 @@ export function clearHistory() {
 export function clearHistory() {
+  store.clear();
   return;
 }
"""


def _item(i, kind, file=None, line=None, symbol=None):
    return {"id": f"R-{i:03d}", "module": "m", "kind": kind, "file": file,
            "line": line, "symbol": symbol, "summary": f"item {i}",
            "source": "test", "confidence": "confirmed", "cost_tokens": 0}


class TestBuildHunkEvidence(unittest.TestCase):
    def setUp(self):
        self.packet = diffparse.parse_diff(DIFF)

    def test_line_in_new_range_attaches(self):
        ev = hunk_evidence.build_hunk_evidence(
            self.packet, [_item(1, "symbol_modified", "src/chat.ts", 2, "sendMessage")])
        self.assertEqual(len(ev["hunks"]), 1)
        self.assertEqual((ev["hunks"][0]["file"], ev["hunks"][0]["hunk"]),
                         ("src/chat.ts", 1))
        self.assertEqual([i["id"] for i in ev["hunks"][0]["items"]], ["R-001"])
        self.assertEqual(ev["global_items"], [])

    def test_deleted_symbol_uses_old_range(self):
        # Hunk 2: old lines 10-11, new lines 11-13. Line 10 is only in
        # the old range (a deleted symbol's base-file line).
        ev = hunk_evidence.build_hunk_evidence(
            self.packet, [_item(8, "symbol_deleted", "src/chat.ts", 10, "clearHistory")])
        self.assertEqual([(h["file"], h["hunk"]) for h in ev["hunks"]],
                         [("src/chat.ts", 2)])

    def test_caller_attaches_via_symbol_map(self):
        items = [
            _item(1, "symbol_modified", "src/chat.ts", 2, "sendMessage"),
            _item(2, "caller", "src/nav.ts", 42, "sendMessage"),
            _item(3, "callee", "src/store.ts", 7, "sendMessage"),
        ]
        ev = hunk_evidence.build_hunk_evidence(self.packet, items)
        self.assertEqual(len(ev["hunks"]), 1)
        self.assertEqual([i["id"] for i in ev["hunks"][0]["items"]],
                         ["R-001", "R-002", "R-003"])
        self.assertEqual(ev["global_items"], [])

    def test_caller_without_symbol_item_falls_back(self):
        # No symbol_modified for ghostFn: the caller item cannot use
        # the symbol map; its file is not in the diff either -> global.
        ev = hunk_evidence.build_hunk_evidence(
            self.packet, [_item(2, "caller", "src/nav.ts", 42, "ghostFn")])
        self.assertEqual(ev["hunks"], [])
        self.assertEqual(len(ev["global_items"]), 1)
        self.assertIsNone(ev["global_items"][0]["hunk"])

    def test_file_only_item_goes_to_first_hunk(self):
        ev = hunk_evidence.build_hunk_evidence(
            self.packet, [_item(5, "test", "src/chat.ts", None, None)])
        self.assertEqual([(h["file"], h["hunk"]) for h in ev["hunks"]],
                         [("src/chat.ts", 1)])

    def test_no_loss_no_duplication(self):
        items = [
            _item(1, "symbol_modified", "src/chat.ts", 2, "sendMessage"),
            _item(2, "caller", "src/nav.ts", 42, "sendMessage"),
            _item(3, "callee", "src/store.ts", 7, "sendMessage"),
            _item(4, "type_break", "src/chat.ts", 12, None),
            _item(5, "test", "src/chat.ts", None, None),
            _item(6, "rule_hit", None, None, None),
            _item(7, "secret", "src/other.ts", 3, None),
            _item(8, "symbol_deleted", "src/chat.ts", 10, "clearHistory"),
            _item(9, "caller", "src/other.ts", 1, "clearHistory"),
        ]
        ev = hunk_evidence.build_hunk_evidence(self.packet, items)
        seen = [i["id"] for h in ev["hunks"] for i in h["items"]]
        seen += [e["item"]["id"] for e in ev["global_items"]]
        self.assertEqual(sorted(seen), sorted(f"R-{i:03d}" for i in range(1, 10)))
        self.assertEqual(ev["stats"]["total_items"], 9)
        self.assertEqual(ev["stats"]["attached_items"]
                         + ev["stats"]["global_items"], 9)
        by_hunk = {(h["file"], h["hunk"]): [i["id"] for i in h["items"]]
                   for h in ev["hunks"]}
        self.assertEqual(by_hunk[("src/chat.ts", 1)],
                         ["R-001", "R-002", "R-003", "R-005"])
        self.assertEqual(by_hunk[("src/chat.ts", 2)],
                         ["R-004", "R-008", "R-009"])
        self.assertEqual(sorted(e["item"]["id"] for e in ev["global_items"]),
                         ["R-006", "R-007"])

    def test_no_cap_all_items_under_hunk(self):
        # 2026-11-17, user decision: no per-hunk cap. All 26 items sit
        # under the hunk; nothing overflows to the global section.
        items = [_item(1, "symbol_modified", "src/chat.ts", 2, "sendMessage")]
        items += [_item(10 + i, "caller", "src/nav.ts", 40 + i, "sendMessage")
                  for i in range(25)]
        ev = hunk_evidence.build_hunk_evidence(self.packet, items)
        self.assertEqual(len(ev["hunks"]), 1)
        self.assertEqual(len(ev["hunks"][0]["items"]), 26)
        self.assertEqual(ev["global_items"], [])
        self.assertEqual(ev["stats"]["total_items"], 26)
        self.assertEqual(ev["stats"]["attached_items"], 26)
        self.assertEqual(ev["stats"]["global_items"], 0)
        ids = hunk_evidence.evidence_item_ids(ev)
        self.assertEqual(len(ids), 26)

    def test_slice_evidence(self):
        items = [
            _item(1, "symbol_modified", "src/chat.ts", 2, "sendMessage"),
            _item(2, "caller", "src/nav.ts", 42, "sendMessage"),
            _item(4, "type_break", "src/chat.ts", 12, None),
            _item(6, "rule_hit", None, None, None),
        ]
        ev = hunk_evidence.build_hunk_evidence(self.packet, items)
        sub = hunk_evidence.slice_evidence(
            ev, [{"file": "src/chat.ts", "hunk": 2}])
        self.assertEqual([(h["file"], h["hunk"]) for h in sub["hunks"]],
                         [("src/chat.ts", 2)])
        self.assertEqual([i["id"] for i in sub["hunks"][0]["items"]], ["R-004"])
        # Unattributable globals stay; hunk-1 items are gone.
        self.assertEqual([e["item"]["id"] for e in sub["global_items"]],
                         ["R-006"])
        self.assertEqual(hunk_evidence.evidence_item_ids(sub),
                         {"R-004", "R-006"})


if __name__ == "__main__":
    unittest.main()
