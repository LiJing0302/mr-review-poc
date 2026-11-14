"""Unit tests for runtime.archive_previous_run.

2026-11-14 user report: re-running a benchmark PR overwrote the previous
run's results (bench.log truncated on spawn, meta.json rewritten on every
run, report/review/judge.json replaced as the new run reached those
stages). The fix archives the previous run's result files into
history/<timestamp>/ before a re-run starts.
"""
import importlib.util
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import runtime


class ArchivePreviousRunTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.work = Path(self._tmp.name) / "cal-1"
        self.work.mkdir(parents=True)

    def test_archives_existing_result_files(self):
        for name, text in [("meta.json", "{}"), ("review.json", "{}"),
                           ("report.json", "{}"), ("run.json", "{}"),
                           ("judge.json", "{}"), ("bench.log", "log")]:
            (self.work / name).write_text(text, encoding="utf-8")
        # Files that must never be archived.
        (self.work / "base.tar.gz").write_bytes(b"fake")
        (self.work / "repo").mkdir()
        (self.work / "pr.diff").write_text("diff", encoding="utf-8")

        dest = runtime.archive_previous_run(self.work)
        self.assertIsNotNone(dest)
        self.assertEqual(dest.parent, self.work / "history")
        for name in ("meta.json", "review.json", "report.json", "run.json",
                     "judge.json", "bench.log"):
            self.assertTrue((dest / name).is_file(), name)
        # Originals stay in place; cache + inputs untouched.
        for name in ("meta.json", "review.json", "base.tar.gz", "pr.diff"):
            self.assertTrue((self.work / name).exists(), name)
        self.assertTrue((self.work / "repo").is_dir())
        self.assertEqual(sorted(p.name for p in dest.iterdir()),
                         sorted(["meta.json", "review.json", "report.json",
                                 "run.json", "judge.json", "bench.log"]))

    def test_nothing_to_archive_returns_none(self):
        self.assertIsNone(runtime.archive_previous_run(self.work))
        self.assertFalse((self.work / "history").exists())

    def test_partial_archive_only_existing_files(self):
        (self.work / "meta.json").write_text("{}", encoding="utf-8")
        dest = runtime.archive_previous_run(self.work)
        self.assertEqual([p.name for p in dest.iterdir()], ["meta.json"])

    def test_second_archive_same_second_gets_suffix(self):
        (self.work / "meta.json").write_text("{}", encoding="utf-8")
        first = runtime.archive_previous_run(self.work)
        second = runtime.archive_previous_run(self.work)
        self.assertIsNotNone(second)
        self.assertNotEqual(first, second)
        self.assertTrue(second.name.startswith(first.name + "-"))


class NoArchiveFlagTests(unittest.TestCase):
    """The dashboard archives in bench.py before spawning run_one_pr.py,
    so the child must skip its own archive (--no-archive); otherwise one
    dashboard run creates two history dirs, the second catching bench.log
    after the spawn truncated it to empty (2026-11-14, Mac cal-1)."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.work = self.root / "runs" / "cal-1"
        self.work.mkdir(parents=True)
        (self.work / "meta.json").write_text("{}", encoding="utf-8")
        (self.work / "bench.log").write_text("old log", encoding="utf-8")

    def _run_main(self, extra_args):
        spec = importlib.util.spec_from_file_location(
            "run_one_pr", Path(__file__).resolve().parents[1]
            / "benchmark" / "qodo" / "run_one_pr.py")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        argv = ["run_one_pr.py", "1"] + extra_args
        with (mock.patch.object(mod, "QODO", self.root),
              mock.patch.object(sys, "argv", argv)):
            # No ts_subset.json here: main() fails after the archive
            # step and returns 1; that is enough to observe archiving.
            return mod.main()

    def test_cli_archives_by_default(self):
        self.assertEqual(self._run_main([]), 1)
        histories = list((self.work / "history").iterdir())
        self.assertEqual(len(histories), 1)
        self.assertEqual(
            (histories[0] / "bench.log").read_text(encoding="utf-8"),
            "old log")

    def test_no_archive_flag_skips(self):
        self.assertEqual(self._run_main(["--no-archive"]), 1)
        self.assertFalse((self.work / "history").exists())


if __name__ == "__main__":
    unittest.main()
