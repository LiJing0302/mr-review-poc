"""Tests for review4.revert (revert checks + lightweight revert mode).

Unit tests run against a real temp git repo (detect / scope /
hand-written), a fake report + snapshot dir (dangling refs), and a
synthetic diff (subset slicing + remap). One runner-level test drives
the real Runner with fake engine/reviewer to prove the mode wiring:
the reviewer sees only hand-written hunks, other hunks get explicit
skip verdicts, revert_check.json is written, and a normal MR is
untouched.
"""
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from review4 import revert as revert_mod
from review4 import schemas
from review4.assembler import Assembler
from review4.diffparse import parse_diff
from review4.runner import Runner


def _git(repo, *args):
    return subprocess.run(["git", "-C", str(repo), *args],
                          capture_output=True, text=True,
                          check=True).stdout.strip()


def _make_revert_repo(root: Path):
    """base -> bad(B) -> revert(C) -> handwritten(D). Returns shas."""
    repo = root / "repo"
    repo.mkdir(parents=True)
    _git(repo, "init", "-q")
    _git(repo, "config", "user.name", "test")
    _git(repo, "config", "user.email", "test@example.com")
    (repo / "src").mkdir()
    (repo / "src" / "a.ts").write_text(
        "export function foo() { return 1; }\n")
    (repo / "src" / "c.ts").write_text(
        'import { foo } from "./a";\nfoo();\n')
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "base")
    base = _git(repo, "rev-parse", "HEAD")
    # Bad merge B: change foo, add bar + new file b.ts.
    (repo / "src" / "a.ts").write_text(
        "export function foo() { return 2; }\n"
        "export function bar() { return 3; }\n")
    (repo / "src" / "b.ts").write_text("export const b = 1;\n")
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "bad merge")
    bad = _git(repo, "rev-parse", "HEAD")
    # Revert C.
    _git(repo, "revert", "--no-edit", bad)
    revert = _git(repo, "rev-parse", "HEAD")
    # Hand-written D on top: new line in a.ts (not part of the inverse).
    (repo / "src" / "a.ts").write_text(
        "export function foo() { return 1; }\n"
        "export function baz() { return 9; }\n")
    _git(repo, "commit", "-qam", "handwritten fix")
    head = _git(repo, "rev-parse", "HEAD")
    return repo, base, bad, revert, head


class TestDetectScopeHandwritten(unittest.TestCase):
    def test_pure_revert(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo, base, bad, revert, head = _make_revert_repo(Path(tmp))
            detected = revert_mod.detect_reverts(repo, bad, revert)
            self.assertEqual(len(detected), 1)
            self.assertEqual(detected[0]["target"], bad)
            diff = _git(repo, "diff", f"{bad}..{revert}")
            packet = parse_diff(diff)
            scope, keep = revert_mod.scope_and_handwritten(
                repo, [bad], packet)
            self.assertTrue(scope["checked"])
            self.assertEqual(scope["extra_files"], [])
            self.assertEqual(scope["missing_files"], [])
            self.assertEqual(keep, set())

    def test_handwritten_hunk_and_extra_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo, base, bad, revert, head = _make_revert_repo(Path(tmp))
            detected = revert_mod.detect_reverts(repo, bad, head)
            self.assertEqual(len(detected), 1)
            diff = _git(repo, "diff", f"{bad}..{head}")
            packet = parse_diff(diff)
            scope, keep = revert_mod.scope_and_handwritten(
                repo, [bad], packet)
            self.assertEqual(scope["extra_files"], [])
            # a.ts hunk(s) carry the hand-written baz() line.
            self.assertTrue(any(f == "src/a.ts" for f, _ in keep), keep)
            # b.ts deletion is pure revert: not kept.
            self.assertFalse(any(f == "src/b.ts" for f, _ in keep), keep)

    def test_no_revert_commits(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo, base, bad, revert, head = _make_revert_repo(Path(tmp))
            self.assertEqual(revert_mod.detect_reverts(repo, base, bad), [])

    def test_revert_of_merge_commit(self):
        # Reverting a MERGE commit: the inverse diff must use the
        # first parent explicitly (`<merge>^!` yields an empty diff).
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            repo.mkdir()
            _git(repo, "init", "-q")
            _git(repo, "config", "user.name", "test")
            _git(repo, "config", "user.email", "test@example.com")
            (repo / "a.txt").write_text("line1\n")
            _git(repo, "add", ".")
            _git(repo, "commit", "-qm", "base")
            branch = _git(repo, "branch", "--show-current")
            _git(repo, "checkout", "-qb", "feature")
            (repo / "a.txt").write_text("line1\nfeature line\n")
            (repo / "b.txt").write_text("new file\n")
            _git(repo, "add", ".")
            _git(repo, "commit", "-qm", "feature")
            _git(repo, "checkout", "-q", branch)
            _git(repo, "merge", "-q", "--no-ff", "feature",
                 "-m", "merge feature")
            merge = _git(repo, "rev-parse", "HEAD")
            _git(repo, "revert", "--no-edit", "-m", "1", merge)
            head = _git(repo, "rev-parse", "HEAD")
            detected = revert_mod.detect_reverts(repo, merge, head)
            self.assertEqual(len(detected), 1)
            self.assertEqual(detected[0]["target"], merge)
            diff = _git(repo, "diff", f"{merge}..{head}")
            packet = parse_diff(diff)
            scope, keep = revert_mod.scope_and_handwritten(
                repo, [merge], packet)
            self.assertTrue(scope["checked"])
            self.assertEqual(scope["extra_files"], [])
            self.assertEqual(scope["missing_files"], [])
            self.assertEqual(keep, set())


class TestDanglingRefs(unittest.TestCase):
    def test_deleted_symbol_still_referenced(self):
        with tempfile.TemporaryDirectory() as tmp:
            snap = Path(tmp) / "snap"
            (snap / "src").mkdir(parents=True)
            (snap / "src" / "c.ts").write_text(
                'import { foo } from "./a";\nfoo();\n')
            (snap / "src" / "a.ts").write_text("export const x = 1;\n")
            items = [
                {"id": "R-001", "module": "ast_changes",
                 "kind": "symbol_deleted", "file": "src/a.ts",
                 "symbol": "foo", "summary": "foo deleted"},
                {"id": "R-002", "module": "typecheck",
                 "kind": "type_break", "file": "src/c.ts",
                 "summary": "TS2305: Module has no exported member 'foo'"},
                {"id": "R-003", "module": "typecheck",
                 "kind": "type_break", "file": "src/c.ts",
                 "summary": "TS2322: Type 'string' is not assignable"},
            ]
            out = revert_mod.dangling_refs(items, str(snap))
            self.assertEqual(out["deleted_symbols"], 1)
            self.assertEqual(len(out["dangling"]), 1)
            d = out["dangling"][0]
            self.assertEqual(d["symbol"], "foo")
            self.assertEqual(d["typecheck_item_ids"], ["R-002"])
            self.assertTrue(any(r["file"] == "src/c.ts"
                                for r in d["references"]))
            self.assertEqual(out["typecheck_other_item_ids"], ["R-003"])

    def test_same_name_local_is_not_dangling(self):
        # Another file declaring its own `foo` is a different symbol,
        # not a dangling reference to the deleted one.
        with tempfile.TemporaryDirectory() as tmp:
            snap = Path(tmp) / "snap"
            (snap / "src").mkdir(parents=True)
            (snap / "src" / "other.ts").write_text(
                "const foo = () => 1;\nfoo();\n")
            (snap / "src" / "a.ts").write_text("export const x = 1;\n")
            items = [{"id": "R-001", "module": "ast_changes",
                      "kind": "symbol_deleted", "file": "src/a.ts",
                      "symbol": "foo", "summary": "foo deleted"}]
            out = revert_mod.dangling_refs(items, str(snap))
            self.assertEqual(out["deleted_symbols"], 1)
            # The declaration line is dropped; the bare `foo();` usage
            # in that same file still shows (heuristic), so assert on
            # the declaration specifically.
            for d in out["dangling"]:
                for r in d["references"]:
                    self.assertNotIn("const foo", r["text"])


class TestSubsetAndRemap(unittest.TestCase):
    DIFF = (
        "diff --git a/src/a.ts b/src/a.ts\n"
        "--- a/src/a.ts\n"
        "+++ b/src/a.ts\n"
        "@@ -1,2 +1,2 @@\n"
        " export const a = 1;\n"
        "-export const b = 2;\n"
        "+export const b = 3;\n"
        "@@ -5,2 +5,2 @@\n"
        " export const c = 4;\n"
        "-export const d = 5;\n"
        "+export const d = 6;\n"
        "diff --git a/src/z.ts b/src/z.ts\n"
        "--- a/src/z.ts\n"
        "+++ b/src/z.ts\n"
        "@@ -1,1 +1,1 @@\n"
        "-export const z = 1;\n"
        "+export const z = 2;\n")

    def test_subset_roundtrip_and_remap(self):
        packet = parse_diff(self.DIFF)
        keep = {("src/a.ts", 2)}
        text, mapping = revert_mod.subset_diff_text(self.DIFF, packet, keep)
        sub_packet = parse_diff(text)
        self.assertEqual([(f.path, len(f.hunks)) for f in sub_packet.files],
                         [("src/a.ts", 1)])
        self.assertEqual(mapping, {"src/a.ts": [2]})
        verdicts = [{"id": "V-001",
                     "hunk_ref": {"file": "src/a.ts", "hunk": 1,
                                  "header": "@@ -5,2 +5,2 @@"},
                     "verdict": "not_risk"}]
        remapped = revert_mod.remap_verdicts(verdicts, mapping, packet)
        self.assertEqual(remapped[0]["hunk_ref"]["hunk"], 2)
        self.assertEqual(remapped[0]["hunk_ref"]["header"],
                         "@@ -5,2 +5,2 @@")


class _FakeEngine:
    def retrieve(self, packet, snapshot):
        return {
            "protocol": schemas.PROTOCOL,
            "protocol_version": schemas.PROTOCOL_VERSION,
            "header": {"snapshot_sha": "snap", "diff_sha": packet.sha256,
                       "base_sha": "base", "head_sha": "head",
                       "engine_version": schemas.ENGINE_VERSION,
                       "partial": False},
            "items": [], "unknown": [], "stats": {}}


class _FakeReviewer:
    def __init__(self):
        self.seen_diff = None

    def review(self, diff, report, mr_description=""):
        self.seen_diff = diff
        packet = parse_diff(diff)
        verdicts = [{
            "id": f"V-{i + 1:03d}",
            "hunk_ref": {"file": h["file"], "hunk": h["hunk"],
                         "header": h["header"], "page": h.get("page")},
            "report_item_refs": [], "verdict": "not_risk",
            "scope": "introduced", "reason": "fake judgement",
            "missing": None, "undetermined_kind": "",
        } for i, h in enumerate(packet.hunk_refs())]
        return {"header": {"snapshot_sha": "snap",
                           "diff_sha": packet.sha256},
                "verdicts": verdicts, "limitations": [],
                "stats": {"model_requests": 1, "tokens_in": 10,
                          "tokens_out": 5, "duration_ms": 1,
                          "spot_checks_used": 0},
                "coverage": schemas.build_coverage(
                    verdicts, packet.hunk_refs())}


class TestRunnerRevertMode(unittest.TestCase):
    def test_revert_mode_wiring(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo, base, bad, revert, head = _make_revert_repo(root)
            diff_text = _git(repo, "diff", f"{bad}..{head}")
            reviewer = _FakeReviewer()
            runner = Runner(engine=_FakeEngine(), reviewer=reviewer,
                            assembler=Assembler(),
                            runs_dir=root / "runs")
            out = root / "out"
            review, record = runner.run(
                repo=repo, base=bad, head=head, diff_text=diff_text,
                output_dir=out)
            # Reviewer saw only the hand-written a.ts hunk, not b.ts.
            self.assertIn("src/a.ts", reviewer.seen_diff)
            self.assertNotIn("src/b.ts", reviewer.seen_diff)
            # Every hunk has a verdict; revert hunks are explicit skips.
            packet = parse_diff(diff_text)
            self.assertEqual(schemas.validate_review(
                review, json.loads((out / "report.json").read_text())), [])
            by_hunk = {(v["hunk_ref"]["file"], v["hunk_ref"]["hunk"]): v
                       for v in review["verdicts"]}
            self.assertEqual(set(by_hunk),
                             {(h["file"], h["hunk"])
                              for h in packet.hunk_refs()})
            a_verdicts = [v for (f, _), v in by_hunk.items()
                          if f == "src/a.ts"]
            self.assertTrue(any(v["verdict"] == "not_risk"
                                for v in a_verdicts))
            b_verdicts = [v for (f, _), v in by_hunk.items()
                          if f == "src/b.ts"]
            self.assertTrue(b_verdicts)
            for v in b_verdicts:
                self.assertEqual(v["verdict"], "undetermined")
                self.assertEqual(v["undetermined_kind"], "not_executed")
                self.assertIn("revert", v["reason"])
            # Artifacts + stage + verification summary.
            rc = json.loads((out / "revert_check.json").read_text())
            self.assertEqual(rc["targets"], [bad])
            self.assertTrue(rc["scope"]["checked"])
            self.assertIn("revert_check",
                          [s["name"] for s in record["stages"]])
            self.assertEqual(
                record["verification"]["revert_check"]["targets"], [bad])
            # Header diff_sha describes the FULL diff, not the subset.
            self.assertEqual(review["header"]["diff_sha"], packet.sha256)

    def test_normal_mr_untouched(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo, base, bad, revert, head = _make_revert_repo(root)
            diff_text = _git(repo, "diff", f"{base}..{bad}")
            reviewer = _FakeReviewer()
            runner = Runner(engine=_FakeEngine(), reviewer=reviewer,
                            assembler=Assembler(),
                            runs_dir=root / "runs")
            out = root / "out"
            review, record = runner.run(
                repo=repo, base=base, head=bad, diff_text=diff_text,
                output_dir=out)
            self.assertFalse((out / "revert_check.json").exists())
            self.assertNotIn("revert_check",
                             [s["name"] for s in record["stages"]])
            self.assertEqual(reviewer.seen_diff, diff_text)


if __name__ == "__main__":
    unittest.main()
