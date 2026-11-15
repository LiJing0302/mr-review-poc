"""Tests for review4.modules.import_cycles (item 10) and
review4.modules.locals (item 11).

find_cycles is unit-tested directly (fast). The module runs are tested
end-to-end: a temp git repo is built from the tiny_repo fixture, a head
commit adds a mutual-import cycle plus a captured local, and
FactEngine.retrieve() runs on the real diff. No model API is called.
"""
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from review4 import report as report_mod
from review4 import schemas
from review4.diffparse import parse_diff
from review4.fact_engine import FactEngine
from review4.modules import import_cycles
from review4.modules.base import ModuleContext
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


def _make_repo(root: Path, *, type_only_back_edge: bool = False):
    """Temp repo with base + head commits.

    Base: fixture + a pre-existing cycle old_a <-> old_b, reachable from
    chat.ts via an (unchanged) import — it must NOT be reported, because
    no edge in it is added by the MR.
    Head: adds cycle_a <-> cycle_b (both edges new) and edits sendMessage
    so the local `raf1` (and the param `msg`) are used inside the `task`
    arrow function.
    With type_only_back_edge=True the cycle_b -> cycle_a edge is
    `import type`: no runtime cycle, nothing is reported.
    Returns (repo, base, head, diff).
    """
    repo = root / "repo"
    repo.mkdir()
    _copy_fixture(repo)
    (repo / "src" / "old_a.ts").write_text(
        'import { oldB } from "./old_b";\n'
        "export const oldA = 1;\n"
        "export function useOldA() { return oldB; }\n", encoding="utf-8")
    (repo / "src" / "old_b.ts").write_text(
        'import { oldA } from "./old_a";\n'
        "export const oldB = 2;\n"
        "export function useOldB() { return oldA; }\n", encoding="utf-8")
    chat = repo / "src" / "chat.ts"
    text = chat.read_text(encoding="utf-8")
    text = text.replace('import { store, Message } from "./store";',
                        'import { store, Message } from "./store";\n'
                        'import { oldA } from "./old_a";')
    text = text.replace("  const retry = opts.retry ?? DEFAULT_RETRY;",
                        "  const retry = opts.retry ?? DEFAULT_RETRY;\n"
                        "  void oldA;")
    chat.write_text(text, encoding="utf-8")
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test")
    with open(repo / ".git" / "info" / "exclude", "a", encoding="utf-8") as f:
        f.write("node_modules\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "base")
    base = _git(repo, "rev-parse", "HEAD").stdout.strip()

    back_import = ('import type { a } from "./cycle_a";'
                   if type_only_back_edge else
                   'import { a } from "./cycle_a";')
    (repo / "src" / "cycle_a.ts").write_text(
        'import { b } from "./cycle_b";\n'
        "export const a = 1;\n"
        "export function useA() { return b; }\n", encoding="utf-8")
    (repo / "src" / "cycle_b.ts").write_text(
        back_import + "\n"
        "export const b = 2;\n"
        "export function useB() { return a; }\n", encoding="utf-8")
    text = chat.read_text(encoding="utf-8")
    text = text.replace("  const retry = opts.retry ?? DEFAULT_RETRY;",
                        "  const retry = opts.retry ?? DEFAULT_RETRY;\n"
                        "  const raf1 = 0;")
    text = text.replace("  const task = async () => store.send(msg);",
                        "  const task = async () => {\n"
                        "    if (raf1 > 0) { return store.send(msg); }\n"
                        "    return store.send(msg);\n"
                        "  };")
    chat.write_text(text, encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "head")
    head = _git(repo, "rev-parse", "HEAD").stdout.strip()
    diff = _git(repo, "diff", base, head).stdout
    return repo, base, head, diff


class TestFindCycles(unittest.TestCase):
    def test_empty_and_dag(self):
        self.assertEqual(import_cycles.find_cycles({}), [])
        self.assertEqual(import_cycles.find_cycles(
            {"a": ["b"], "b": ["c"], "c": []}), [])

    def test_two_cycle(self):
        self.assertEqual(import_cycles.find_cycles(
            {"a": ["b"], "b": ["a"]}), [["a", "b"]])

    def test_self_loop(self):
        self.assertEqual(import_cycles.find_cycles({"a": ["a"]}), [["a"]])

    def test_two_cycles_sharing_a_node(self):
        got = import_cycles.find_cycles(
            {"a": ["b", "c"], "b": ["a"], "c": ["a"]})
        self.assertEqual(sorted(got), [["a", "b"], ["a", "c"]])

    def test_diamond_is_not_a_cycle(self):
        self.assertEqual(import_cycles.find_cycles(
            {"a": ["b", "c"], "b": ["d"], "c": ["d"], "d": []}), [])

    def test_long_cycle_normalised(self):
        got = import_cycles.find_cycles(
            {"c": ["a"], "a": ["b"], "b": ["c"]})
        self.assertEqual(got, [["a", "b", "c"]])


class EngineTestBase(unittest.TestCase):
    type_only_back_edge = False

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.repo, self.base, self.head, self.diff_text = _make_repo(
            self.root, type_only_back_edge=self.type_only_back_edge)
        self.packet = parse_diff(self.diff_text)
        self.snap = create_snapshot(str(self.repo), self.head, self.base)
        self.addCleanup(remove_snapshot, self.snap)

    def _run_engine(self):
        report = FactEngine().retrieve(self.packet, self.snap)
        return report

    def _items(self, report, module=None, kind=None):
        out = []
        for it in report.items:
            if module is not None and it.module != module:
                continue
            if kind is not None and it.kind != kind:
                continue
            out.append(it)
        return out


class TestImportCyclesEndToEnd(EngineTestBase):
    def test_new_cycle_reported_preexisting_cycle_not(self):
        rep = self._run_engine()
        self.assertEqual(rep.stats["import_cycles"].status, "done")
        cycles = self._items(rep, "import_cycles", "import_cycle")
        self.assertEqual(len(cycles), 1, [c.summary for c in cycles])
        self.assertIn("cycle_a", cycles[0].summary)
        self.assertIn("cycle_b", cycles[0].summary)
        self.assertIn("new edge", cycles[0].summary)
        self.assertNotIn("old_a", cycles[0].summary)
        self.assertNotIn("old_b", cycles[0].summary)
        self.assertEqual(schemas.validate_report(rep.to_dict()), [])
        self.assertFalse(rep.header["partial"])

    def test_locals_capture_reported(self):
        rep = self._run_engine()
        self.assertEqual(rep.stats["locals"].status, "done")
        caps = self._items(rep, "locals", "local_capture")
        by_name = {c.summary.split("`")[1]: c for c in caps}
        # raf1 is declared in sendMessage, used inside the task callback.
        self.assertIn("raf1", by_name)
        self.assertIn("nested callback", by_name["raf1"].summary)
        self.assertEqual(by_name["raf1"].file, "src/chat.ts")
        # msg is a param captured by the same callback.
        self.assertIn("msg", by_name)
        # retry and task are only used in the function body: no item.
        self.assertNotIn("retry", by_name)
        self.assertNotIn("task", by_name)


class TestTypeOnlyBackEdge(EngineTestBase):
    type_only_back_edge = True

    def test_type_only_edge_breaks_the_cycle(self):
        rep = self._run_engine()
        self.assertEqual(rep.stats["import_cycles"].status, "done")
        self.assertEqual(self._items(rep, "import_cycles", "import_cycle"), [])


class TestSkippedWithoutAstChanges(unittest.TestCase):
    def test_import_cycles_skipped(self):
        from review4.modules import import_cycles as ic
        ctx = ModuleContext(snapshot_dir="/nonexistent", diff=parse_diff(""),
                            shared={}, rules=[], config={}, log=[])
        self.assertEqual(ic.run(ctx).status, "skipped")

    def test_locals_skipped(self):
        from review4.modules import locals as loc
        ctx = ModuleContext(snapshot_dir="/nonexistent", diff=parse_diff(""),
                            shared={}, rules=[], config={}, log=[])
        self.assertEqual(loc.run(ctx).status, "skipped")


if __name__ == "__main__":
    unittest.main()
