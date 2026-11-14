"""Unit tests for the run_one_pr.py driver fixes (small items 3 and 4).

Item 3 (2026-11-14, Mac cal-1/cal-2): a successful run left the previous
failure's ``error`` in meta.json (curl rc=35 / gh api EOF), because meta is
re-read on re-runs and nothing cleared it. The success path now pops it.

Item 4 (2026-11-14, cal-2): the PR-meta fetch (``gh api``) failed once
with an EOF and the whole run FAILED; a manual retry seconds later
succeeded. The fetch now retries network-class failures (3 attempts,
5s apart) and raises immediately on permanent failures (404/401/403).
"""
import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

IMPL = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location(
    "run_one_pr", IMPL / "benchmark" / "qodo" / "run_one_pr.py")
run_one_pr = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(run_one_pr)

sys.path.insert(0, str(IMPL))

BASE_SHA = "a" * 40
HEAD_SHA = "b" * 40


class _FakeProc:
    def __init__(self, stdout=""):
        self.stdout = stdout
        self.stderr = ""
        self.returncode = 0


class FetchPrMetaTests(unittest.TestCase):
    def setUp(self):
        self.calls = []
        self.sleeps = []
        self._orig_run = run_one_pr.run
        self._orig_sleep = run_one_pr._sleep
        run_one_pr._sleep = self.sleeps.append

    def tearDown(self):
        run_one_pr.run = self._orig_run
        run_one_pr._sleep = self._orig_sleep

    def _fake_run(self, script):
        """script: list of ('ok', json) | ('fail', message) | ('timeout',)"""
        def fake(cmd, cwd=None, timeout=600, check=True):
            self.calls.append(cmd)
            step = script[len(self.calls) - 1]
            if step[0] == "ok":
                return _FakeProc(step[1])
            if step[0] == "timeout":
                raise subprocess.TimeoutExpired(cmd, timeout)
            raise RuntimeError(step[1])
        return fake

    def test_eof_twice_then_success(self):
        good = json.dumps({"base": {"sha": BASE_SHA}, "head": {"sha": HEAD_SHA},
                           "changed_files": 1, "additions": 2, "deletions": 0})
        run_one_pr.run = self._fake_run([
            ("fail", "gh api repos/.../pulls/4 failed rc=1: "
                     'Get "https://api.github.com/...": EOF'),
            ("fail", "gh api repos/.../pulls/4 failed rc=1: "
                     'Get "https://api.github.com/...": EOF'),
            ("ok", good),
        ])
        d = run_one_pr._fetch_pr_meta(4)
        self.assertEqual(d["base"]["sha"], BASE_SHA)
        self.assertEqual(len(self.calls), 3)
        self.assertEqual(self.sleeps, [5, 5])

    def test_timeout_retried(self):
        good = json.dumps({"base": {"sha": BASE_SHA}, "head": {"sha": HEAD_SHA}})
        run_one_pr.run = self._fake_run([("timeout",), ("ok", good)])
        self.assertEqual(run_one_pr._fetch_pr_meta(4)["head"]["sha"], HEAD_SHA)
        self.assertEqual(len(self.calls), 2)

    def test_404_raises_immediately(self):
        run_one_pr.run = self._fake_run([
            ("fail", "gh api repos/.../pulls/4 failed rc=1: HTTP 404 "
                     "(https://api.github.com/...)"),
        ])
        with self.assertRaises(RuntimeError):
            run_one_pr._fetch_pr_meta(4)
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(self.sleeps, [])

    def test_auth_failure_not_retried(self):
        run_one_pr.run = self._fake_run([
            ("fail", "gh api failed rc=1: HTTP 401 Bad credentials"),
        ])
        with self.assertRaises(RuntimeError):
            run_one_pr._fetch_pr_meta(4)
        self.assertEqual(len(self.calls), 1)

    def test_all_attempts_fail_raises(self):
        run_one_pr.run = self._fake_run([
            ("fail", "connection reset by peer"),
            ("fail", "connection reset by peer"),
            ("fail", "connection reset by peer"),
        ])
        with self.assertRaisesRegex(RuntimeError, "reset by peer"):
            run_one_pr._fetch_pr_meta(4)
        self.assertEqual(len(self.calls), 3)
        self.assertEqual(self.sleeps, [5, 5])


def _git(*args, cwd):
    subprocess.run(["git", *args], cwd=cwd, check=True,
                   capture_output=True, text=True)


class ClearStaleErrorTests(unittest.TestCase):
    """Item 3: a successful main() run clears a stale error from meta.json."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.qodo = Path(self.tmp.name)
        (self.qodo / "ts_subset.json").write_text(json.dumps([{
            "repo": "cal.com",
            "pr_url_to_review": "https://github.com/agentic-review-benchmarks/cal.com/pull/4",
            "issues": [{"title": "x"}]}]), encoding="utf-8")
        work = self.qodo / "runs" / "cal-4"
        work.mkdir(parents=True)
        self.work = work
        (work / "meta.json").write_text(json.dumps(
            {"pr": 4, "error": "RuntimeError: old failure", "stage": "failed"}),
            encoding="utf-8")
        (work / "pr.json").write_text(json.dumps(
            {"base_sha": BASE_SHA, "head_sha": HEAD_SHA, "changed_files": 1,
             "additions": 1, "deletions": 0}), encoding="utf-8")
        (work / "pr.diff").write_text(
            "diff --git a/a.txt b/a.txt\n+hello\n", encoding="utf-8")
        repo = work / "repo"
        repo.mkdir()
        _git("init", "-q", cwd=repo)
        _git("config", "user.email", "t@t", cwd=repo)
        _git("config", "user.name", "t", cwd=repo)
        (repo / "a.txt").write_text("x\n", encoding="utf-8")
        _git("add", "-A", cwd=repo)
        _git("commit", "-qm", f"base {BASE_SHA}", cwd=repo)
        (repo / "a.txt").write_text("x\ny\n", encoding="utf-8")
        _git("add", "-A", cwd=repo)
        _git("commit", "-qm", f"head {HEAD_SHA}", cwd=repo)
        self._orig_qodo = run_one_pr.QODO
        run_one_pr.QODO = self.qodo

    def tearDown(self):
        run_one_pr.QODO = self._orig_qodo
        self.tmp.cleanup()

    def test_success_clears_stale_error(self):
        from review4 import trigger
        from review4.model_adapter import ModelAdapter

        review = {"verdicts": [
            {"verdict": "risk", "id": "V-001"},
            {"verdict": "not_risk", "id": "V-002"}],
            "stats": {"model_requests": 2, "spot_checks_used": 1}}

        def fake_run_review(**kw):
            out = Path(kw["output_dir"])
            (out / "report.json").write_text(json.dumps({
                "items": [{}, {}], "unknown": [],
                "stats": {"ast_changes": {"status": "done"}}}), encoding="utf-8")
            (out / "review.json").write_text(json.dumps(review), encoding="utf-8")
            (out / "run.json").write_text(json.dumps({}), encoding="utf-8")
            return review, {}

        with mock.patch.object(run_one_pr, "ensure_tools",
                               return_value={"typescript": "5.9.3"}), \
             mock.patch.object(ModelAdapter, "from_config",
                               return_value=object()), \
             mock.patch.object(trigger, "run_review", fake_run_review), \
             mock.patch.object(sys, "argv",
                               ["run_one_pr.py", "4", "--no-archive"]):
            self.assertEqual(run_one_pr.main(), 0)
        meta = json.loads((self.work / "meta.json").read_text())
        self.assertNotIn("error", meta)
        self.assertEqual(meta["stage"], "review_done")
        self.assertEqual(meta["risk_verdicts"], 1)
        self.assertEqual(meta["verdicts"], 2)


def _make_pr_work(qodo, runs_subdir="runs"):
    """A minimal PR work dir: ts_subset.json + cal-4 with pr.json,
    pr.diff and a two-commit repo (base + head), ready for main()."""
    (qodo / "ts_subset.json").write_text(json.dumps([{
        "repo": "cal.com",
        "pr_url_to_review": "https://github.com/agentic-review-benchmarks/cal.com/pull/4",
        "issues": [{"title": "x"}]}]), encoding="utf-8")
    work = qodo / runs_subdir / "cal-4"
    work.mkdir(parents=True)
    (work / "pr.json").write_text(json.dumps(
        {"base_sha": BASE_SHA, "head_sha": HEAD_SHA, "changed_files": 1,
         "additions": 1, "deletions": 0}), encoding="utf-8")
    (work / "pr.diff").write_text(
        "diff --git a/a.txt b/a.txt\n+hello\n", encoding="utf-8")
    repo = work / "repo"
    repo.mkdir()
    _git("init", "-q", cwd=repo)
    _git("config", "user.email", "t@t", cwd=repo)
    _git("config", "user.name", "t", cwd=repo)
    (repo / "a.txt").write_text("x\n", encoding="utf-8")
    _git("add", "-A", cwd=repo)
    _git("commit", "-qm", f"base {BASE_SHA}", cwd=repo)
    (repo / "a.txt").write_text("x\ny\n", encoding="utf-8")
    _git("add", "-A", cwd=repo)
    _git("commit", "-qm", f"head {HEAD_SHA}", cwd=repo)
    return work


class RunsDirTests(unittest.TestCase):
    """--runs-dir (2026-11-14): the dashboard passes one runs dir per
    model; the driver must put the PR's work there, not in runs/."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.qodo = Path(self.tmp.name)
        self.work = _make_pr_work(self.qodo, "runs2")
        self._orig_qodo = run_one_pr.QODO
        run_one_pr.QODO = self.qodo

    def tearDown(self):
        run_one_pr.QODO = self._orig_qodo
        self.tmp.cleanup()

    def test_runs_dir_honored(self):
        from review4 import trigger
        from review4.model_adapter import ModelAdapter

        review = {"verdicts": [
            {"verdict": "risk", "id": "V-001"},
            {"verdict": "not_risk", "id": "V-002"}],
            "stats": {"model_requests": 2, "spot_checks_used": 1}}

        def fake_run_review(**kw):
            out = Path(kw["output_dir"])
            (out / "report.json").write_text(json.dumps({
                "items": [{}, {}], "unknown": [],
                "stats": {"ast_changes": {"status": "done"}}}), encoding="utf-8")
            (out / "review.json").write_text(json.dumps(review), encoding="utf-8")
            (out / "run.json").write_text(json.dumps({}), encoding="utf-8")
            return review, {}

        with mock.patch.object(run_one_pr, "ensure_tools",
                               return_value={"typescript": "5.9.3"}), \
             mock.patch.object(ModelAdapter, "from_config",
                               return_value=object()), \
             mock.patch.object(trigger, "run_review", fake_run_review), \
             mock.patch.object(sys, "argv",
                               ["run_one_pr.py", "4", "--no-archive",
                                "--runs-dir", str(self.qodo / "runs2")]):
            self.assertEqual(run_one_pr.main(), 0)
        meta = json.loads((self.work / "meta.json").read_text())
        self.assertEqual(meta["stage"], "review_done")
        # Nothing was written to the historical runs/ layout.
        self.assertFalse((self.qodo / "runs").exists())

    def test_find_seed_tarball_prefers_model_dir(self):
        legacy = self.qodo / "runs" / "cal-1" / "base.tar.gz"
        legacy.parent.mkdir(parents=True)
        legacy.write_bytes(b"fake")
        (legacy.parent / "pr.json").write_text(
            json.dumps({"base_sha": "a" * 40}), encoding="utf-8")
        key = "dashscope__qwen3-8-flash"
        model = self.qodo / "runs" / key / "cal-2" / "base.tar.gz"
        model.parent.mkdir(parents=True)
        model.write_bytes(b"fake")
        (model.parent / "pr.json").write_text(
            json.dumps({"base_sha": "b" * 40}), encoding="utf-8")
        os.utime(legacy, (1000000000, 1000000000))
        os.utime(model, (2000000000, 2000000000))
        with mock.patch.object(run_one_pr, "_tarball_ok",
                               return_value=True):
            tarball, base = run_one_pr._find_seed_tarball(
                self.qodo / "runs" / key)
        self.assertEqual(tarball, model)
        self.assertEqual(base, "b" * 40)


if __name__ == "__main__":
    unittest.main()
