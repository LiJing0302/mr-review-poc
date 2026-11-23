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

    def test_packet_to_dict(self):
        pkt = diffparse.parse_diff(SAMPLE)
        d = diffparse.packet_to_dict(pkt)
        self.assertEqual(d["sha256"], pkt.sha256)
        self.assertEqual(d["dropped_test_files"], [])
        self.assertEqual(len(d["files"]), 3)
        f0 = d["files"][0]
        self.assertEqual(f0["file"], "src/chat.ts")
        self.assertEqual(f0["base_path"], "src/chat.ts")
        self.assertEqual(f0["head_path"], "src/chat.ts")
        self.assertEqual(f0["change_type"], "modified")
        self.assertEqual(len(f0["hunks"]), 2)
        h1 = f0["hunks"][0]
        self.assertEqual(h1["hunk"], 1)
        self.assertTrue(h1["header"].startswith("@@ -1,3 +1,4 @@"))
        self.assertEqual((h1["old_start"], h1["old_count"],
                          h1["new_start"], h1["new_count"]), (1, 3, 1, 4))
        kinds = [(x["kind"], x["old_no"], x["new_no"]) for x in h1["lines"]]
        self.assertIn(("add", None, 2), kinds)   # +import retry
        self.assertIn(("del", 3, None), kinds)   # -store.send(msg);
        self.assertIn(("ctx", 1, 1), kinds)      # context import store
        texts = [x["text"] for x in h1["lines"] if x["kind"] == "add"]
        self.assertIn("import { retry } from './retry';", texts)
        # Deleted file: head_path is None, file falls back to base_path.
        f2 = d["files"][2]
        self.assertEqual(f2["file"], "src/old.ts")
        self.assertEqual(f2["change_type"], "deleted")
        self.assertEqual([x["kind"] for x in f2["hunks"][0]["lines"]],
                         ["del", "del"])

    def test_empty_diff(self):
        pkt = diffparse.parse_diff("")
        self.assertEqual(pkt.files, [])
        self.assertEqual(pkt.page_count, 1)

    def test_invalid_input(self):
        with self.assertRaises(ValueError):
            diffparse.parse_diff(123)  # type: ignore[arg-type]


WITH_TEST_FILES = """diff --git a/src/chat.ts b/src/chat.ts
index 1111111..2222222 100644
--- a/src/chat.ts
+++ b/src/chat.ts
@@ -1,3 +1,3 @@
 export function sendMessage(msg: string) {
-  store.send(msg);
+  store.send(msg, { retry: true });
 }
diff --git a/src/chat.test.ts b/src/chat.test.ts
index 3333333..4444444 100644
--- a/src/chat.test.ts
+++ b/src/chat.test.ts
@@ -1,2 +1,2 @@
-import { sendMessage } from './chat';
+import { sendMessage } from './chat';
diff --git a/src/__tests__/util.ts b/src/__tests__/util.ts
new file mode 100644
index 0000000..5555555
--- /dev/null
+++ b/src/__tests__/util.ts
@@ -0,0 +1,1 @@
+export const u = 1;
diff --git a/src/legacy.spec.js b/src/legacy.spec.js
index 6666666..7777777 100644
--- a/src/legacy.spec.js
+++ b/src/legacy.spec.js
@@ -1,1 +1,1 @@
-const a = 1;
+const a = 2;
"""


class TestDiffparseTestFileExclusion(unittest.TestCase):
    """Test files are excluded from review (2026-11-19 user decision)."""

    def test_test_files_dropped(self):
        pkt = diffparse.parse_diff(WITH_TEST_FILES)
        self.assertEqual(pkt.changed_files(), ["src/chat.ts"])
        self.assertEqual(pkt.dropped_test_files,
                         ["src/chat.test.ts", "src/__tests__/util.ts",
                          "src/legacy.spec.js"])

    def test_review_diff_text_excludes_test_files(self):
        pkt = diffparse.parse_diff(WITH_TEST_FILES)
        self.assertIn("src/chat.ts", pkt.review_diff_text)
        self.assertNotIn("chat.test.ts", pkt.review_diff_text)
        self.assertNotIn("__tests__", pkt.review_diff_text)
        self.assertNotIn("legacy.spec.js", pkt.review_diff_text)

    def test_sha256_still_covers_original_diff(self):
        pkt = diffparse.parse_diff(WITH_TEST_FILES)
        self.assertEqual(pkt.sha256,
                         hashlib.sha256(WITH_TEST_FILES.encode()).hexdigest())

    def test_hunk_refs_skip_test_files(self):
        pkt = diffparse.parse_diff(WITH_TEST_FILES)
        refs = pkt.hunk_refs()
        self.assertEqual([r["file"] for r in refs], ["src/chat.ts"])

    def test_no_test_files_no_drop(self):
        pkt = diffparse.parse_diff(SAMPLE)
        self.assertEqual(pkt.dropped_test_files, [])
        self.assertEqual(pkt.review_diff_text, SAMPLE)


if __name__ == "__main__":
    unittest.main()
