"""Tests for review4.modules.build_facts (item 43).

The comparison helpers are unit-tested directly (fast, no git). One
module-level test runs build_facts.run over a synthetic snapshot + diff
(new files, so base content is None). No model API is called.
"""
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from review4.diffparse import parse_diff
from review4.modules import build_facts as bf
from review4.modules.base import ModuleContext

BASE_TSCONFIG = json.dumps({
    "compilerOptions": {
        "strict": True, "target": "ES2020", "jsx": "react-jsx",
        "skipLibCheck": True,
    }
})
HEAD_TSCONFIG = json.dumps({
    "compilerOptions": {
        "strict": False, "target": "ES2020", "jsx": "react",
        "noImplicitAny": True,
    }
})
BASE_PKG = json.dumps({
    "dependencies": {"react": "18.2.0", "moment": "2.29.0"},
    "devDependencies": {"typescript": "5.9.0"},
    "scripts": {"build": "tsc", "test": "jest"},
})
HEAD_PKG = json.dumps({
    "dependencies": {"react": "18.3.0", "lodash": "4.17.21"},
    "devDependencies": {"typescript": "5.9.0"},
    "scripts": {"build": "tsc && vite build", "lint": "eslint src"},
})


class TestTsconfigItems(unittest.TestCase):
    def test_changed_settings_only(self):
        items = bf._tsconfig_items("tsconfig.json", BASE_TSCONFIG,
                                   HEAD_TSCONFIG, "build_facts")
        by_key = {i.summary.split(".")[-1].split(" ")[0]: i for i in items}
        self.assertEqual(set(by_key),
                         {"strict", "jsx", "noImplicitAny", "skipLibCheck"})
        self.assertIn("true → false", by_key["strict"].summary)
        self.assertIn('"react-jsx" → "react"', by_key["jsx"].summary)
        self.assertIn("set to true", by_key["noImplicitAny"].summary)
        self.assertIn("removed", by_key["skipLibCheck"].summary)
        # target unchanged: no item.
        self.assertFalse(any("target" in i.summary for i in items))

    def test_new_file_reports_present_settings(self):
        items = bf._tsconfig_items("tsconfig.json", None, HEAD_TSCONFIG,
                                   "build_facts")
        keys = {i.summary.split(".")[-1].split(" ")[0] for i in items}
        self.assertEqual(keys, {"strict", "jsx", "target", "noImplicitAny"})

    def test_unparseable_head(self):
        items = bf._tsconfig_items("tsconfig.json", BASE_TSCONFIG,
                                   "{not json", "build_facts")
        self.assertEqual(len(items), 1)
        self.assertIn("not parseable", items[0].summary)


class TestPackageItems(unittest.TestCase):
    def test_dep_and_script_changes(self):
        items = bf._package_items("package.json", BASE_PKG, HEAD_PKG,
                                  "build_facts")
        summaries = [i.summary for i in items]
        self.assertTrue(any("react 18.2.0 → 18.3.0" in s for s in summaries))
        self.assertTrue(any("added lodash@4.17.21" in s for s in summaries))
        self.assertTrue(any("removed moment" in s for s in summaries))
        self.assertTrue(any("script build:" in s and "vite build" in s
                            for s in summaries))
        self.assertTrue(any("added script lint" in s for s in summaries))
        self.assertTrue(any("removed script test" in s for s in summaries))
        # Unchanged devDependency typescript: no item.
        self.assertFalse(any("typescript" in s for s in summaries))

    def test_unparseable(self):
        items = bf._package_items("package.json", BASE_PKG, "{oops",
                                  "build_facts")
        self.assertEqual(len(items), 1)
        self.assertIn("not parseable", items[0].summary)


class TestBuildFactsModule(unittest.TestCase):
    def test_new_build_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            snap = Path(tmp) / "snap"
            snap.mkdir()
            (snap / "tsconfig.json").write_text(HEAD_TSCONFIG, encoding="utf-8")
            (snap / "package.json").write_text(HEAD_PKG, encoding="utf-8")
            (snap / "metro.config.js").write_text(
                "module.exports = { transformer: {} };\n", encoding="utf-8")
            diff = (
                "diff --git a/tsconfig.json b/tsconfig.json\n"
                "--- a/tsconfig.json\n"
                "+++ b/tsconfig.json\n"
                "@@ -0,0 +1 @@\n"
                "+{}\n"
                "diff --git a/package.json b/package.json\n"
                "--- a/package.json\n"
                "+++ b/package.json\n"
                "@@ -0,0 +1 @@\n"
                "+{}\n"
                "diff --git a/metro.config.js b/metro.config.js\n"
                "--- a/metro.config.js\n"
                "+++ b/metro.config.js\n"
                "@@ -0,0 +1 @@\n"
                "+module.exports = {};\n")
            packet = parse_diff(diff)
            ctx = ModuleContext(snapshot_dir=str(snap), diff=packet,
                                shared={}, rules=[], config={}, log=[])
            res = bf.run(ctx)
            self.assertEqual(res.status, "done")
            kinds = {it.kind for it in res.items}
            self.assertIn("build_setting", kinds)
            self.assertIn("dependency", kinds)
            self.assertIn("build_config_changed", kinds)
            metro = [it for it in res.items
                     if it.kind == "build_config_changed"]
            self.assertEqual(len(metro), 1)
            self.assertIn("not executed", metro[0].summary)

    def test_no_build_files_changed(self):
        with tempfile.TemporaryDirectory() as tmp:
            diff = (
                "diff --git a/src/a.ts b/src/a.ts\n"
                "--- a/src/a.ts\n"
                "+++ b/src/a.ts\n"
                "@@ -1,1 +1,2 @@\n"
                " export const a = 1;\n"
                "+export const b = 2;\n")
            packet = parse_diff(diff)
            ctx = ModuleContext(snapshot_dir=tmp, diff=packet,
                                shared={}, rules=[], config={}, log=[])
            res = bf.run(ctx)
            self.assertEqual(res.status, "done")
            self.assertEqual(res.items, [])


if __name__ == "__main__":
    unittest.main()
