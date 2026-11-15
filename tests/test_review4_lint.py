"""Tests for review4.modules.lint (item 4: unused vars / dead code).

End-to-end: a temp git repo is built from the tiny_repo fixture with
noUnusedLocals enabled in tsconfig (so the raw tsc run also emits the
lint codes — the point is they must appear exactly once, as lint items,
never as type_break). The head commit adds an unused local, an unused
import and unreachable code; a pre-existing unused local in base must
NOT be reported (not an added line). No model API is called.
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from review4.diffparse import parse_diff
from review4.fact_engine import FactEngine
from review4.snapshot import create_snapshot, remove_snapshot

FIXTURE = Path(__file__).resolve().parent / "fixtures" / "tiny_repo"


def _copy_fixture(dest: Path) -> None:
    for item in FIXTURE.iterdir():
        if item.name in ("node_modules", ".codegraph"):
            continue
        if item.is_dir():
            shutil.copytree(item, dest / item.name)
        else:
            shutil.copy2(item, dest / item.name)
    os.symlink(FIXTURE / "node_modules", dest / "node_modules")


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", str(repo), *args], capture_output=True,
                          text=True, check=True)


def _make_repo(root: Path):
    """Temp repo with base + head commits; returns (repo, base, head, diff)."""
    repo = root / "repo"
    repo.mkdir()
    _copy_fixture(repo)
    # Enable the unused checks in tsconfig too: the raw tsc run (typecheck)
    # then also emits TS6133, and the test proves it is not duplicated.
    tsconfig = json.loads((repo / "tsconfig.json").read_text(encoding="utf-8"))
    tsconfig["compilerOptions"]["noUnusedLocals"] = True
    tsconfig["compilerOptions"]["noUnusedParameters"] = True
    (repo / "tsconfig.json").write_text(json.dumps(tsconfig, indent=2),
                                        encoding="utf-8")
    chat = repo / "src" / "chat.ts"
    text = chat.read_text(encoding="utf-8")
    # Pre-existing unused local: stays untouched in head, must not report.
    text = text.replace("  const retry = opts.retry ?? DEFAULT_RETRY;",
                        "  const retry = opts.retry ?? DEFAULT_RETRY;\n"
                        "  const baseUnused = 1;")
    chat.write_text(text, encoding="utf-8")
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test")
    with open(repo / ".git" / "info" / "exclude", "a", encoding="utf-8") as f:
        f.write("node_modules\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "base")
    base = _git(repo, "rev-parse", "HEAD").stdout.strip()

    text = chat.read_text(encoding="utf-8")
    text = text.replace("  const baseUnused = 1;",
                        "  const baseUnused = 1;\n"
                        "  const unusedVar = 2;")
    text += ("\n"
             "export function dead(): number {\n"
             "  return 1;\n"
             "  const deadVar = 2;\n"
             "  return deadVar;\n"
             "}\n")
    chat.write_text(text, encoding="utf-8")
    (repo / "src" / "unused_import.ts").write_text(
        'import { withRetry } from "./retry";\n'
        "export const x = 1;\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "head")
    head = _git(repo, "rev-parse", "HEAD").stdout.strip()
    diff = _git(repo, "diff", base, head).stdout
    return repo, base, head, diff


class TestLintEndToEnd(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.repo, self.base, self.head, self.diff_text = _make_repo(self.root)
        self.packet = parse_diff(self.diff_text)
        self.snap = create_snapshot(str(self.repo), self.head, self.base)
        self.addCleanup(remove_snapshot, self.snap)

    def _run_engine(self):
        return FactEngine().retrieve(self.packet, self.snap)

    def test_unused_and_unreachable_reported(self):
        rep = self._run_engine()
        self.assertEqual(rep.stats["lint"].status, "done")
        by_kind = {}
        for it in rep.items:
            if it.module == "lint":
                by_kind.setdefault(it.kind, []).append(it)
        unused = by_kind.get("unused", [])
        summaries = [u.summary for u in unused]
        self.assertTrue(any("unusedVar" in s for s in summaries), summaries)
        self.assertTrue(any("withRetry" in s for s in summaries), summaries)
        # Pre-existing unused local: not this MR's, must not be reported.
        self.assertFalse(any("baseUnused" in s for s in summaries), summaries)
        unreachable = by_kind.get("unreachable", [])
        self.assertTrue(any("TS7027" in u.summary for u in unreachable),
                        [u.summary for u in unreachable])
        self.assertFalse(rep.header["partial"])

    def test_lint_codes_not_duplicated_as_type_break(self):
        rep = self._run_engine()
        for it in rep.items:
            if it.module == "typecheck":
                self.assertNotIn("TS6133", it.summary)
                self.assertNotIn("TS6196", it.summary)
                self.assertNotIn("TS7027", it.summary)
        # ... and the lint items exist exactly once each.
        lint_summaries = [it.summary for it in rep.items if it.module == "lint"]
        self.assertEqual(len(lint_summaries), len(set(lint_summaries)))

    def test_lint_skipped_without_tsc(self):
        from review4.modules import lint as lint_mod
        from review4.modules.base import ModuleContext
        ctx = ModuleContext(snapshot_dir="/nonexistent", diff=self.packet,
                            shared={}, rules=[], config={}, log=[])
        self.assertEqual(lint_mod.run(ctx).status, "skipped")


if __name__ == "__main__":
    unittest.main()
