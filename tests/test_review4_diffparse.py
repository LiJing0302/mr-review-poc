"""Tests for review4.diffparse (stdlib unittest)."""
import hashlib
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from review4 import diffparse

SAMPLE = """diff --git a/src/chat.ts b/src/chat.ts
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
@@ -10,2 +11,3 @@ export function sendMessage(msg: string) {
 export function clearHistory() {
+  store.clear();
   return;
 }
diff --git a/src/new.ts b/src/new.ts
new file mode 100644
index 0000000..3333333
--- /dev/null
+++ b/src/new.ts
@@ -0,0 +1,2 @@
+export const x = 1;
+export const y = 2;
diff --git a/src/old.ts b/src/old.ts
deleted file mode 100644
index 4444444..0000000
--- a/src/old.ts
+++ /dev/null
@@ -1,2 +0,0 @@
-export const gone = true;
-export const gone2 = true;
"""


class TestDiffparse(unittest.TestCase):
    def test_parse_files_and_hunks(self):
        pkt = diffparse.parse_diff(SAMPLE)
        self.assertEqual(pkt.sha256, hashlib.sha256(SAMPLE.encode()).hexdigest())
        self.assertEqual(len(pkt.files), 3)
        self.assertEqual(pkt.files[0].head_path, "src/chat.ts")
        self.assertEqual(pkt.files[0].change_type, "modified")
        self.assertEqual(len(pkt.files[0].hunks), 2)
        self.assertEqual(pkt.files[1].change_type, "added")
        self.assertEqual(pkt.files[2].change_type, "deleted")
        self.assertEqual(pkt.changed_files(),
                         ["src/chat.ts", "src/new.ts", "src/old.ts"])

    def test_hunk_line_numbers(self):
        pkt = diffparse.parse_diff(SAMPLE)
        h1 = pkt.files[0].hunks[0]
        self.assertEqual((h1.old_start, h1.old_count, h1.new_start, h1.new_count),
                         (1, 3, 1, 4))
        kinds = [(x.kind, x.old_no, x.new_no) for x in h1.lines]
        self.assertIn(("add", None, 2), kinds)   # +import retry
        self.assertIn(("del", 3, None), kinds)   # -store.send(msg);
        self.assertIn(("add", None, 4), kinds)   # +store.send(msg, { retry: true });
        self.assertEqual(len(h1.added_lines()), 2)
        self.assertEqual(len(h1.removed_lines()), 1)
        h2 = pkt.files[0].hunks[1]
        self.assertEqual((h2.old_start, h2.new_start), (10, 11))
        self.assertEqual(len(h2.added_lines()), 1)

    def test_new_file_hunk(self):
        pkt = diffparse.parse_diff(SAMPLE)
        h = pkt.files[1].hunks[0]
        self.assertEqual((h.old_start, h.old_count, h.new_start, h.new_count),
                         (0, 0, 1, 2))
        self.assertEqual([x.new_no for x in h.added_lines()], [1, 2])

    def test_hunk_refs_cover_every_hunk(self):
        pkt = diffparse.parse_diff(SAMPLE)
        refs = pkt.hunk_refs()
        self.assertEqual(len(refs), 4)  # 2 + 1 + 1
        self.assertEqual(refs[0]["file"], "src/chat.ts")
        self.assertEqual(refs[0]["hunk"], 1)
        self.assertTrue(refs[0]["header"].startswith("@@ -1,3 +1,4 @@"))

    def test_empty_diff(self):
        pkt = diffparse.parse_diff("")
        self.assertEqual(pkt.files, [])
        self.assertEqual(pkt.page_count, 1)

    def test_invalid_input(self):
        with self.assertRaises(ValueError):
            diffparse.parse_diff(123)  # type: ignore[arg-type]


if __name__ == "__main__":
    unittest.main()
