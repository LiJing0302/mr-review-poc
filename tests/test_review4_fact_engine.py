"""Tests for review4.fact_engine (stdlib unittest).

End-to-end: a temp git repo is built from the tiny_repo fixture, a real
head commit is made (DEFAULT_RETRY flip + a type error + a dynamic route
+ a native bridge call), and FactEngine.retrieve() runs on the real diff.
No model API is called anywhere.
"""
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from review4 import fact_engine as fe_mod
from review4 import report as report_mod
from review4 import schemas
from review4.diffparse import parse_diff
from review4.fact_engine import FactEngine
from review4.modules import MODULE_ORDER, REGISTRY
from review4.modules.base import Module, ModuleContext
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


def _make_repo_with_head(root: Path):
    """Temp repo with base + head commits; returns (repo, base, head, diff)."""
    repo = root / "repo"
    repo.mkdir()
    _copy_fixture(repo)
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test")
    with open(repo / ".git" / "info" / "exclude", "a", encoding="utf-8") as f:
        f.write("node_modules\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "base")
    base = _git(repo, "rev-parse", "HEAD").stdout.strip()

    chat = repo / "src" / "chat.ts"
    text = chat.read_text(encoding="utf-8")
    text = text.replace("export const DEFAULT_RETRY = true;",
                        "export const DEFAULT_RETRY = false;")
    text = text.replace("  const retry = opts.retry ?? DEFAULT_RETRY;",
                        "  const retry = opts.retry ?? DEFAULT_RETRY;\n"
                        "  const n: number = msg;")
    chat.write_text(text, encoding="utf-8")
    nav = repo / "src" / "nav.ts"
    ntext = nav.read_text(encoding="utf-8")
    ntext = ntext.replace('  navigate("Chat" + tab);',
                          '  navigate("Chat" + tab + "!");\n'
                          '  callNative("OpenChat", { tab });')
    nav.write_text(ntext, encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "head")
    head = _git(repo, "rev-parse", "HEAD").stdout.strip()
    diff = _git(repo, "diff", base, head).stdout
    return repo, base, head, diff


class FactEngineTestBase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.repo, self.base, self.head, self.diff_text = _make_repo_with_head(self.root)
        self.packet = parse_diff(self.diff_text)
        self.snap = create_snapshot(str(self.repo), self.head, self.base)
        self.addCleanup(remove_snapshot, self.snap)

    def _run_engine(self):
        return self._run_engine_for(self.packet, self.snap)

    def _run_engine_for(self, packet, snap):
        engine = FactEngine()
        report = engine.retrieve(packet, snap)
        return engine, report

    def _items(self, report, module=None, kind=None):
        out = []
        for it in report.items:
            if module is not None and it.module != module:
                continue
            if kind is not None and it.kind != kind:
                continue
            out.append(it)
        return out


class TestFactEngineEndToEnd(FactEngineTestBase):
    def test_report_validates_and_is_complete(self):
        engine, rep = self._run_engine()
        self.assertEqual(schemas.validate_report(rep.to_dict()), [])
        built = report_mod.build_report(rep.items, rep.unknown, rep.stats,
                                        rep.header, limitations=rep.limitations)
        self.assertEqual(schemas.validate_report(built), [])
        self.assertFalse(rep.header["partial"])
        self.assertEqual(rep.header["head_sha"], self.head)
        self.assertEqual(rep.header["base_sha"], self.base)
        self.assertEqual(rep.header["diff_sha"], self.packet.sha256)
        # every registered module + unknown_scan has a stat entry
        for name in list(MODULE_ORDER) + ["unknown_scan"]:
            self.assertIn(name, rep.stats)
        # Phase 3 placeholders are honestly skipped.
        for name in ("state_flow", "routes_keys"):
            self.assertEqual(rep.stats[name].status, "skipped")
            self.assertIn("Phase 3", rep.stats[name].error)
        # The contracts module was removed 2026-11-15 (user decision A):
        # no stat entry for it anymore.
        self.assertNotIn("contracts", rep.stats)
        # test_mapping was turned off 2026-11-19 (user decision: test
        # files are not reviewed and the "tested by" evidence goes too):
        # no stat entry, no test items.
        self.assertNotIn("test_mapping", rep.stats)
        self.assertFalse([i for i in rep.items if i.kind == "test"])
        # build_facts was turned off 2026-11-19 (user decision: build
        # config changes are judged from the diff itself): no stat entry.
        self.assertNotIn("build_facts", rep.stats)
        # locals was turned off 2026-11-19 (user decision: capture
        # reports without a reassignment check are noise): no stat entry.
        self.assertNotIn("locals", rep.stats)
        self.assertTrue(any("Phase 3" in x for x in rep.limitations))
        # Phase 1 modules all done (lint/secrets/i18n became
        # real in Phase 1, 2026-11-15).
        for name in ("ast_changes", "typecheck", "impact_graph",
                     "import_cycles", "lint", "secrets",
                     "i18n", "unknown_scan"):
            self.assertEqual(rep.stats[name].status, "done", name)

    def test_ast_changes(self):
        _, rep = self._run_engine()
        by_symbol = {(i.symbol, i.kind) for i in self._items(rep, "ast_changes")}
        self.assertIn(("DEFAULT_RETRY", "default_modified"), by_symbol)
        self.assertIn(("sendMessage", "symbol_modified"), by_symbol)
        self.assertIn(("n", "symbol_added"), by_symbol)
        self.assertIn(("navigateToChat", "symbol_modified"), by_symbol)

    def test_text_hash_ignores_reindentation(self):
        # Pure re-indentation must not mark a symbol modified (2026-11-19:
        # `evt` in cal-3 was flagged modified by a 6-line re-indent).
        from review4.modules.ast_changes import _text_hash
        base = ["const evt = {", "  team: {", "    name: x,", "  },", "};"]
        head = ["const evt = {", "    team: {", "      name: x,", "    },", "};"]
        self.assertEqual(_text_hash(base, 1, 5), _text_hash(head, 1, 5))
        # A real content change still flips the hash.
        changed = ["const evt = {", "  team: {", "    name: y,", "  },", "};"]
        self.assertNotEqual(_text_hash(base, 1, 5), _text_hash(changed, 1, 5))

    def test_reindent_only_change_marks_no_symbol_modified(self):
        # End-to-end: a head commit that only re-indents the body of
        # sendMessage must not report sendMessage (or any chat.ts symbol)
        # as modified.
        repo = self.root / "repo-reindent"
        repo.mkdir()
        _copy_fixture(repo)
        _git(repo, "init", "-q")
        _git(repo, "config", "user.email", "test@example.com")
        _git(repo, "config", "user.name", "Test")
        with open(repo / ".git" / "info" / "exclude", "a", encoding="utf-8") as f:
            f.write("node_modules\n")
        _git(repo, "add", "-A")
        _git(repo, "commit", "-q", "-m", "base")
        base = _git(repo, "rev-parse", "HEAD").stdout.strip()
        chat = repo / "src" / "chat.ts"
        lines = chat.read_text(encoding="utf-8").splitlines()
        # Re-indent only the body of sendMessage (lines 12-16, 1-based).
        for i in range(11, 16):
            lines[i] = "  " + lines[i]
        chat.write_text("\n".join(lines) + "\n", encoding="utf-8")
        _git(repo, "add", "-A")
        _git(repo, "commit", "-q", "-m", "head")
        head = _git(repo, "rev-parse", "HEAD").stdout.strip()
        diff = _git(repo, "diff", base, head).stdout
        packet = parse_diff(diff)
        snap = create_snapshot(str(repo), head, base)
        self.addCleanup(remove_snapshot, snap)
        _, rep = self._run_engine_for(packet, snap)
        by_symbol = {(i.symbol, i.kind) for i in self._items(rep, "ast_changes")}
        self.assertNotIn(("sendMessage", "symbol_modified"), by_symbol)
        self.assertEqual(
            [s for s in by_symbol if s[1] in ("symbol_modified", "symbol_added",
                                              "symbol_deleted", "default_modified")],
            [])

    def test_typecheck_reports_changed_file_error(self):
        _, rep = self._run_engine()
        breaks = self._items(rep, "typecheck", "type_break")
        self.assertEqual(len(breaks), 1)
        self.assertEqual(breaks[0].file, "src/chat.ts")
        self.assertIn("TS2322", breaks[0].summary)
        self.assertEqual(rep.header["module_details"]["typecheck"]["total_errors"], 1)

    def test_impact_graph_callers_and_callees(self):
        _, rep = self._run_engine()
        if rep.stats["impact_graph"].status != "done":
            self.assertIn("codegraph", rep.stats["impact_graph"].error or "")
            return
        callers = self._items(rep, "impact_graph", "caller")
        self.assertTrue(any(c.file == "src/screens/ChatScreen.ts" and
                            c.symbol == "sendMessage" for c in callers),
                        [f"{c.file}:{c.line} {c.summary}" for c in callers])
        callees = self._items(rep, "impact_graph", "callee")
        self.assertTrue(any("withRetry" in c.summary for c in callees),
                        [c.summary for c in callees])
        # DEFAULT_RETRY's caller is sendMessage (a "references" edge)
        self.assertTrue(any(c.symbol == "DEFAULT_RETRY" for c in callers))

    def test_test_mapping_disabled(self):
        # test_mapping was turned off 2026-11-19 (user decision: test
        # files are not reviewed and the "tested by" evidence goes too).
        # The engine must not emit test items, and test-file hunks must
        # not reach the engine at all (parse_diff drops them).
        _, rep = self._run_engine()
        self.assertNotIn("test_mapping", rep.stats)
        self.assertFalse([i for i in rep.items if i.kind == "test"])
        self.assertFalse([i for i in rep.items
                          if i.file and i.file.endswith("chat.test.ts")])

    def test_unknown_scan(self):
        _, rep = self._run_engine()
        cats = {(u.category, tuple(u.affected_files)) for u in rep.unknown}
        self.assertIn(("string_route", ("src/nav.ts",)), cats)
        self.assertIn(("native_bridge", ("src/nav.ts",)), cats)
        for u in rep.unknown:
            if u.category == "string_route":
                self.assertIn("navigateToChat", u.affected_symbols)
            self.assertIn(u.impact_estimate, ("low", "medium", "high"))

    def test_fact_queries_logged(self):
        engine, rep = self._run_engine()
        self.assertTrue(engine.last_fact_queries)
        for entry in engine.last_fact_queries:
            self.assertIn("module", entry)
            self.assertIn("query", entry)
            self.assertIn("rows", entry)
            self.assertIn("ms", entry)
        modules = {e["module"] for e in engine.last_fact_queries}
        self.assertIn("ast_changes", modules)
        self.assertIn("typecheck", modules)
        self.assertIn("impact_graph", modules)
        self.assertIn("unknown_scan", modules)

    def test_sorted_report_order(self):
        _, rep = self._run_engine()
        built = report_mod.build_report(rep.items, rep.unknown, rep.stats, rep.header)
        kinds = [i["kind"] for i in built["items"]]
        self.assertEqual(kinds[0], "type_break")
        # sendMessage is modified but only 1 production caller remains
        # (the chat.test.ts caller edge is dropped with the test-file
        # exclusion, 2026-11-19), so it no longer meets the >=2-callers
        # rank and sorts after DEFAULT_RETRY (default_modified, rank 2).
        syms = [(i["kind"], i.get("symbol")) for i in built["items"]]
        pos_sm = next(i for i, (k, s) in enumerate(syms)
                      if k == "symbol_modified" and s == "sendMessage")
        pos_dm = next(i for i, (k, s) in enumerate(syms)
                      if k == "default_modified" and s == "DEFAULT_RETRY")
        self.assertLess(pos_dm, pos_sm)

    def test_ids_unique_and_costs_positive(self):
        _, rep = self._run_engine()
        ids = [i.id for i in rep.items]
        self.assertEqual(len(ids), len(set(ids)))
        self.assertTrue(all(i.startswith("R-") for i in ids))
        self.assertTrue(all(i.cost_tokens > 0 for i in rep.items))
        uids = [u.id for u in rep.unknown]
        self.assertEqual(len(uids), len(set(uids)))
        self.assertTrue(all(u.startswith("U-") for u in uids))


class TestModuleDegradation(unittest.TestCase):
    """Modules degrade to skipped (never fabricated) when tools are missing."""

    def test_typecheck_skipped_without_tsconfig(self):
        # tsc resolves via origin_dir (the fixture), so the skip must come
        # from the missing tsconfig, not from a missing binary.
        with tempfile.TemporaryDirectory() as d:
            ctx = ModuleContext(snapshot_dir=d, diff=parse_diff(""),
                                shared={}, rules=[],
                                config={"origin_dir": str(FIXTURE)}, log=[])
            from review4.modules import typecheck
            res = typecheck.run(ctx)
            self.assertEqual(res.status, "skipped")
            self.assertIn("tsconfig", res.error)

    def test_impact_graph_skipped_without_shared_symbols(self):
        # codegraph resolves via origin_dir (the fixture), so the skip must
        # come from the missing shared symbol table, not a missing binary.
        with tempfile.TemporaryDirectory() as d:
            ctx = ModuleContext(snapshot_dir=d, diff=parse_diff(""),
                                shared={}, rules=[],
                                config={"origin_dir": str(FIXTURE)}, log=[])
            from review4.modules import impact_graph
            res = impact_graph.run(ctx)
            self.assertEqual(res.status, "skipped")
            self.assertIn("ast_changes", res.error)

    def test_registry_order_is_topological(self):
        order = list(MODULE_ORDER)
        self.assertLess(order.index("ast_changes"), order.index("impact_graph"))
        # test_mapping is not registered (turned off 2026-11-19).
        self.assertNotIn("test_mapping", order)
        self.assertEqual(len(order), len(REGISTRY))
        self.assertEqual(len(set(order)), len(order))

    def test_failing_module_does_not_abort_run(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            repo, base, head, diff_text = _make_repo_with_head(root)
            packet = parse_diff(diff_text)
            snap = create_snapshot(str(repo), head, base)
            try:
                def _boom(ctx):
                    raise RuntimeError("boom")

                REGISTRY["boom"] = Module(name="boom", depends_on=[], run=_boom)
                fe_mod.MODULE_ORDER = [*MODULE_ORDER, "boom"]
                try:
                    engine = FactEngine()
                    rep = engine.retrieve(packet, snap)
                finally:
                    del REGISTRY["boom"]
                    fe_mod.MODULE_ORDER = list(MODULE_ORDER)
                self.assertEqual(rep.stats["boom"].status, "failed")
                self.assertIn("boom", rep.stats["boom"].error)
                self.assertEqual(schemas.validate_report(rep.to_dict()), [])
            finally:
                remove_snapshot(snap)


if __name__ == "__main__":
    unittest.main()
