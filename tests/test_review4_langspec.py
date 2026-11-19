"""Tests for review4.langspec (LangSpec registry, Phase 0).

Phase 0 registers TypeScript only. The registry is the single place
where TS-specific data lives (extensions, test conventions, rule
languages, unknown-scan patterns, build files); modules read it instead
of hardcoding TypeScript. A file no spec claims is unsupported, never
silently skipped.
"""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from review4 import langspec
from review4.diffparse import parse_diff
from review4.langspec import (
    TYPESCRIPT, is_test_path, spec_for_id, spec_for_path, specs_for_files,
    unsupported_files,
)


class TestTypeScriptSpec(unittest.TestCase):
    def test_extensions(self):
        self.assertEqual(TYPESCRIPT.extensions, (".ts", ".tsx"))
        self.assertEqual(TYPESCRIPT.id, "typescript")

    def test_tooling_fields(self):
        self.assertEqual(TYPESCRIPT.ast_helper, "ts_ast")
        self.assertEqual(TYPESCRIPT.typecheck_config, "tsconfig.json")
        self.assertTrue(TYPESCRIPT.graph)
        self.assertEqual(TYPESCRIPT.lint_via, "tsc")

    def test_test_conventions(self):
        self.assertEqual(TYPESCRIPT.test_suffixes,
                         (".test.ts", ".test.tsx", ".spec.ts", ".spec.tsx"))
        self.assertEqual(TYPESCRIPT.test_dirs, ("__tests__",))

    def test_rule_languages(self):
        self.assertEqual(TYPESCRIPT.rule_languages, ("TypeScript", "Tsx"))

    def test_build_files(self):
        self.assertIn("tsconfig.json", TYPESCRIPT.build_files)
        self.assertIn("metro.config.js", TYPESCRIPT.build_files)
        self.assertIn("package.json", TYPESCRIPT.build_files)

    def test_unknown_patterns_preserved(self):
        # The 8 JS patterns moved verbatim from fact_engine (Phase 0):
        # same count, same categories, same order, same estimates.
        patterns = TYPESCRIPT.unknown_patterns
        self.assertEqual(len(patterns), 8)
        self.assertEqual([c for _, c, _ in patterns], [
            "dynamic_dispatch", "dynamic_dispatch", "dynamic_dispatch",
            "string_route", "string_route",
            "dynamic_dispatch", "dynamic_dispatch",
            "native_bridge",
        ])
        self.assertEqual([e for _, _, e in patterns], [
            "medium", "medium", "medium", "medium", "medium",
            "medium", "medium", "high",
        ])
        self.assertTrue(patterns[0][0].search("import("))
        self.assertTrue(patterns[7][0].search("NativeModules.Foo.bar()"))

    def test_no_contract_detectors_field(self):
        # The contracts module was removed 2026-11-15 (user decision A);
        # the registry must not grow it back.
        self.assertFalse(hasattr(TYPESCRIPT, "contract_detectors"))


class TestRegistryLookup(unittest.TestCase):
    def test_spec_for_path(self):
        self.assertIs(spec_for_path("src/chat.ts"), TYPESCRIPT)
        self.assertIs(spec_for_path("src/App.tsx"), TYPESCRIPT)
        self.assertIs(spec_for_path("src/chat.d.ts"), TYPESCRIPT)
        self.assertIsNone(spec_for_path("ios/App.m"))
        self.assertIsNone(spec_for_path("android/Main.java"))
        self.assertIsNone(spec_for_path("README.md"))
        self.assertIsNone(spec_for_path(None))
        self.assertIsNone(spec_for_path(""))

    def test_spec_for_id(self):
        self.assertIs(spec_for_id("typescript"), TYPESCRIPT)
        self.assertIsNone(spec_for_id("swift"))

    def test_specs_for_files_groups_by_spec(self):
        grouped = specs_for_files(["src/a.ts", "src/b.tsx", "ios/App.m"])
        self.assertEqual(grouped, {"typescript": ["src/a.ts", "src/b.tsx"]})

    def test_unsupported_files(self):
        self.assertEqual(
            unsupported_files(["src/a.ts", "ios/App.m", "android/Main.java"]),
            ["ios/App.m", "android/Main.java"])
        self.assertEqual(unsupported_files(["src/a.ts"]), [])

    def test_register_spec_rejects_duplicates(self):
        from review4.langspec import LangSpec
        with self.assertRaises(ValueError):
            langspec.register_spec(LangSpec(
                id="typescript", name="dup", extensions=(".ts2",),
                ast_helper=None, typecheck_config=None, graph=False,
                test_suffixes=(), test_dirs=(), rule_languages=()))
        with self.assertRaises(ValueError):
            langspec.register_spec(LangSpec(
                id="other", name="other", extensions=(".ts",),
                ast_helper=None, typecheck_config=None, graph=False,
                test_suffixes=(), test_dirs=(), rule_languages=()))


class TestUnsupportedLimitation(unittest.TestCase):
    def test_parse_diff_with_native_files(self):
        # A mixed diff routes TS files to the spec and flags the rest.
        diff = (
            "diff --git a/src/a.ts b/src/a.ts\n"
            "index 1111111..2222222 100644\n"
            "--- a/src/a.ts\n"
            "+++ b/src/a.ts\n"
            "@@ -1,2 +1,2 @@\n"
            " const a = 1;\n"
            "+const b = 2;\n"
            "diff --git a/ios/App.m b/ios/App.m\n"
            "index 1111111..2222222 100644\n"
            "--- a/ios/App.m\n"
            "+++ b/ios/App.m\n"
            "@@ -1,2 +1,2 @@\n"
            " int x = 1;\n"
            "+int y = 2;\n"
        )
        packet = parse_diff(diff)
        files = [f.path for f in packet.files if f.path]
        self.assertEqual(files, ["src/a.ts", "ios/App.m"])
        self.assertEqual(unsupported_files(files), ["ios/App.m"])
        self.assertEqual(specs_for_files(files),
                         {"typescript": ["src/a.ts"]})


class TestIsTestPath(unittest.TestCase):
    """is_test_path is the single test-file definition for review
    exclusion (2026-11-19 user decision)."""

    def test_test_suffixes(self):
        for p in ("src/chat.test.ts", "src/chat.spec.tsx",
                  "src/chat.test.js", "src/chat.spec.jsx",
                  "a/b/c.test.ts"):
            self.assertTrue(is_test_path(p), p)

    def test_test_dirs(self):
        self.assertTrue(is_test_path("src/__tests__/util.ts"))
        self.assertTrue(is_test_path("__tests__/util.ts"))

    def test_production_files(self):
        for p in ("src/chat.ts", "src/contest.ts", "src/latest.ts",
                  "src/test.ts", "src/spec.ts", "src/testutils.ts"):
            self.assertFalse(is_test_path(p), p)

    def test_empty_and_none(self):
        self.assertFalse(is_test_path(None))
        self.assertFalse(is_test_path(""))


if __name__ == "__main__":
    unittest.main()
