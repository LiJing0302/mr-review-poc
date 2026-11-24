"""Tests for the benchmark (Qodo cal.com) dashboard: review4.bench +
serve /api/bench.

No real model calls, no network. Driver children are replaced by
fakes that record argv/env instead of running run_one_pr.py or
judge_pilot.py. The real benchmark/qodo data is read (never written)
for the list/status tests; synthetic temp qodo dirs cover the rest.
"""
import http.client
import io
import json
import os
import shutil
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from review4 import bench as bench_mod
from review4.custom_models import CustomModelStore
from review4.serve import create_server

REAL_QODO = Path(__file__).resolve().parents[1] / "benchmark" / "qodo"
TEST_KEY = "test-key-bench-abc123"


class _FakeProc:
    """A spawned child that blocks in wait() until released (or not)."""

    def __init__(self, rc=0, block=False):
        self._rc = rc
        self._event = threading.Event() if block else None
        self.waited = False

    def wait(self, timeout=None):
        self.waited = True
        if self._event is not None:
            self._event.wait(timeout=15)
        return self._rc

    def release(self):
        if self._event is not None:
            self._event.set()


def _fake_spawn_factory(calls, rc=0, block=False, block_review_only=False):
    """spawn_child(argv, cwd, log_path, env_extra=None, mode='wb').

    block=True blocks every child in wait(); block_review_only=True
    blocks only the run_one_pr.py child (the judge child returns at
    once) — the usual shape for "a job is running" tests.
    """
    def fake(argv, cwd, log_path, env_extra=None, mode="wb"):
        is_review = any("run_one_pr.py" in str(a) for a in argv)
        proc = _FakeProc(rc=rc, block=block and
                         (not block_review_only or is_review))
        calls.append({"argv": [str(a) for a in argv], "cwd": str(cwd),
                      "log_path": str(log_path), "env_extra": env_extra,
                      "mode": mode, "proc": proc})
        Path(log_path).parent.mkdir(parents=True, exist_ok=True)
        return proc, open(log_path, mode)
    return fake


def _wait_job_none(runner, timeout=5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if runner.current_job() is None:
            return True
        time.sleep(0.02)
    return False


def _make_qodo(root: Path, prs=None):
    """A synthetic qodo dir: ts_subset.json + pilot_results.json.

    prs: {n: {"gt": int, "judge": dict|None, "review": bool,
              "meta": dict|None}} — files are written accordingly.
    """
    root.mkdir(parents=True, exist_ok=True)
    subs = []
    pilot_prs = {}
    for n, spec in (prs or {}).items():
        subs.append({"repo": "cal.com",
                     "pr_url_to_review": f"https://github.com/calcom/cal.com/pull/{n}",
                     "num_of_issues": spec.get("gt", 5)})
        work = root / "runs" / f"cal-{n}"
        work.mkdir(parents=True, exist_ok=True)
        if spec.get("meta") is not None:
            (work / "meta.json").write_text(
                json.dumps(spec["meta"]), encoding="utf-8")
        if spec.get("review"):
            (work / "review.json").write_text("{}", encoding="utf-8")
        if spec.get("judge") is not None:
            (work / "judge.json").write_text(
                json.dumps(spec["judge"]), encoding="utf-8")
            # "pilot": False covers judge.json without a pilot_results
            # entry (a judge that was never folded into the totals).
            if spec.get("pilot", True):
                pilot_prs[f"cal-{n}"] = spec["judge"]
    # A Ghost entry must be ignored by the list.
    subs.append({"repo": "Ghost",
                 "pr_url_to_review": "https://github.com/TryGhost/Ghost/pull/1",
                 "num_of_issues": 4})
    (root / "ts_subset.json").write_text(json.dumps(subs), encoding="utf-8")
    (root / "pilot_results.json").write_text(
        json.dumps({"prs": pilot_prs,
                    "total": {"tp": 1, "fp": 2, "fn": 3,
                              "precision": 0.33, "recall": 0.25,
                              "f1": 0.28, "prs_scored": len(pilot_prs)}}),
        encoding="utf-8")
    return root


class TestBenchList(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.store = CustomModelStore(Path(self._tmp.name) / "runs")

    def test_real_data_sixteen_rows_and_summary(self):
        runner = bench_mod.BenchRunner(REAL_QODO, self.store)
        payload = runner.list_prs()
        self.assertEqual(len(payload["prs"]), 16)
        self.assertEqual([r["pr"] for r in payload["prs"]],
                         list(range(1, 17)))
        # 2026-11-17 晚沙箱 benchmark（用户下令）新增 cal-13、cal-15 的判分，
        # 已判从 5 单变 7 单、TOTAL 从 (3, 10, 34) 变 (5, 11, 46)。
        # 本测试读的是实时 benchmark 数据，期望值须随数据走。
        self.assertEqual(payload["summary"]["judged_count"], 7)
        self.assertEqual(payload["summary"]["total_prs"], 16)
        self.assertEqual((payload["summary"]["tp"],
                          payload["summary"]["fp"],
                          payload["summary"]["fn"]), (5, 11, 46))
        self.assertIsNone(payload["job"])

    def test_real_data_statuses(self):
        runner = bench_mod.BenchRunner(REAL_QODO, self.store)
        rows = {r["pr"]: r for r in runner.list_prs()["prs"]}
        for n in (1, 2, 3, 4, 5):
            self.assertEqual(rows[n]["status"], "judged", f"cal-{n}")
        self.assertEqual(rows[6]["status"], "not_started")
        # cal-2 is judged but its meta still carries a stale error
        # from the first failed attempt: it must not show as failed,
        # and the stale error must not leak into the row.
        self.assertIsNone(rows[2]["error"])
        self.assertEqual(rows[2]["review_s"], 85.6)
        self.assertEqual(rows[2]["risk"], 4)
        self.assertEqual(rows[2]["verdicts"], 9)
        self.assertEqual(rows[2]["provider"], "suoxie")
        self.assertEqual(rows[2]["model"], "gpt-6.1-terra")
        self.assertEqual(rows[2]["judged"]["tp"], 1)
        self.assertEqual(rows[2]["judged"]["fp"], 3)
        self.assertEqual(rows[2]["judged"]["fn"], 4)
        self.assertEqual(rows[1]["gt_count"], 8)

    def test_status_precedence_synthetic(self):
        with tempfile.TemporaryDirectory() as tmp:
            qodo = _make_qodo(Path(tmp), {
                1: {"review": True},
                2: {"review": True,
                    "judge": {"tp": 1, "fp": 0, "fn": 2,
                              "precision": 1.0, "recall": 0.33, "f1": 0.5}},
                3: {"meta": {"stage": "failed", "error": "boom"}},
                4: {"meta": {"stage": "review_done"}, "review": True,
                    "judge": {"tp": 0, "fp": 1, "fn": 1,
                              "precision": 0.0, "recall": 0.0, "f1": 0.0},
                    "pilot": False},
                5: {},
            })
            runner = bench_mod.BenchRunner(
                qodo, CustomModelStore(Path(tmp) / "runs"))
            rows = {r["pr"]: r for r in runner.list_prs()["prs"]}
            self.assertEqual(rows[1]["status"], "reviewed")
            self.assertEqual(rows[2]["status"], "judged")
            self.assertEqual(rows[3]["status"], "failed")
            self.assertEqual(rows[3]["error"], "boom")
            # judge.json without a pilot_results entry: not judged.
            self.assertEqual(rows[4]["status"], "reviewed")
            self.assertEqual(rows[5]["status"], "not_started")
            self.assertEqual(runner.list_prs()["summary"]["judged_count"], 1)

    def test_missing_subset_raises(self):
        with tempfile.TemporaryDirectory() as tmp:
            runner = bench_mod.BenchRunner(
                Path(tmp), CustomModelStore(Path(tmp) / "runs"))
            with self.assertRaises(ValueError):
                runner.list_prs()

    def test_infer_phase(self):
        self.assertEqual(bench_mod.infer_phase("judge", ""), "判分")
        self.assertEqual(bench_mod.infer_phase("review", ""), "仓库准备")
        self.assertEqual(bench_mod.infer_phase(
            "review", "[10:00:00] repo built in 12.3s\n"), "事实引擎 / AI 评审")
        self.assertEqual(bench_mod.infer_phase(
            "review", "cloning...\n[10:00:00] repo already built\n"),
            "事实引擎 / AI 评审")

    def test_log_lines(self):
        with tempfile.TemporaryDirectory() as tmp:
            qodo = _make_qodo(Path(tmp), {3: {}})
            (qodo / "runs" / "cal-3" / "bench.log").write_text(
                "\n".join(f"line {i}" for i in range(10)), encoding="utf-8")
            runner = bench_mod.BenchRunner(
                qodo, CustomModelStore(Path(tmp) / "runs"))
            out = runner.log_lines(3, lines=3)
            self.assertEqual(out["lines"], ["line 7", "line 8", "line 9"])
            self.assertTrue(out["truncated"])
            self.assertEqual(out["total_lines"], 10)
            with self.assertRaises(FileNotFoundError):
                runner.log_lines(4)
            with self.assertRaises(ValueError):
                runner.log_lines(99)


class TestBenchRunner(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        root = Path(self._tmp.name)
        self.qodo = _make_qodo(root / "qodo", {3: {"gt": 5}, 4: {"gt": 6}})
        self.store = CustomModelStore(root / "runs")
        self.calls = []
        self.runner = bench_mod.BenchRunner(
            self.qodo, self.store,
            spawn_child=_fake_spawn_factory(self.calls))
        self._key_env = mock.patch.dict(
            os.environ, {"SUOXIE_API_KEY": "test-key-env"})
        self._key_env.start()
        self.addCleanup(self._key_env.stop)

    def _review_call(self, idx=0):
        return self.calls[idx]

    def test_start_single_builtin_env_key(self):
        job = self.runner.start_single(3, "suoxie", "gpt-6.1-terra")
        self.assertEqual(job["kind"], "single")
        self.assertEqual(job["prs"], [3])
        self.assertTrue(_wait_job_none(self.runner))
        # review child, then judge child
        self.assertEqual(len(self.calls), 2)
        review, judge = self.calls
        self.assertIn("benchmark/qodo/run_one_pr.py", review["argv"])
        self.assertEqual(review["argv"][review["argv"].index("--provider") + 1],
                         "suoxie")
        self.assertEqual(review["argv"][review["argv"].index("--model") + 1],
                         "gpt-6.1-terra")
        # Env-var key: no merged config, no env_extra, no key in argv.
        self.assertNotIn("--models-config", review["argv"])
        self.assertIsNone(review["env_extra"])
        self.assertNotIn("test-key-env", " ".join(review["argv"]))
        self.assertEqual(review["mode"], "wb")
        self.assertIn("benchmark/qodo/judge_pilot.py", judge["argv"])
        self.assertEqual(judge["argv"][judge["argv"].index("--pr") + 1], "3")
        self.assertEqual(judge["mode"], "ab")  # appends to the same bench.log
        self.assertEqual(judge["log_path"], review["log_path"])
        self.assertNotIn("test-key-env", " ".join(judge["argv"]))

    def test_start_single_builtin_inline_key_gets_merged_config(self):
        # The fixed bug: a built-in with a memory key must get a
        # merged config redirecting apiKey to the memory-key var,
        # otherwise the child would read the unset built-in $VAR.
        with mock.patch.dict(os.environ, {"SUOXIE_API_KEY": ""}):
            self.runner.start_single(3, "suoxie", "gpt-6.1-terra",
                                     key=TEST_KEY)
            self.assertTrue(_wait_job_none(self.runner))
        review = self.calls[0]
        self.assertIn("--models-config", review["argv"])
        models_path = Path(review["argv"][
            review["argv"].index("--models-config") + 1])
        self.assertEqual(models_path.parent,
                         self.qodo / "runs" / "cal-3")
        text = models_path.read_text(encoding="utf-8")
        self.assertNotIn(TEST_KEY, text)
        merged = json.loads(text)
        self.assertEqual(merged["providers"]["suoxie"]["apiKey"],
                         "$REVIEW4_CUSTOM_KEY_SUOXIE")
        self.assertEqual(review["env_extra"],
                         {"REVIEW4_CUSTOM_KEY_SUOXIE": TEST_KEY})
        self.assertNotIn(TEST_KEY, " ".join(review["argv"]))
        # The judge child gets the same merged config + env key.
        judge = self.calls[1]
        self.assertIn("--models-config", judge["argv"])
        self.assertEqual(judge["env_extra"],
                         {"REVIEW4_CUSTOM_KEY_SUOXIE": TEST_KEY})

    def test_start_single_retry_with_report(self):
        work = self.qodo / "runs" / "cal-3"
        (work / "report.json").write_text("{}", encoding="utf-8")
        self.runner.start_single(3, "suoxie", "gpt-6.1-terra", retry=True)
        self.assertTrue(_wait_job_none(self.runner))
        self.assertIn("--retry-reviewer", self.calls[0]["argv"])

    def test_start_single_archives_previous_run(self):
        work = self.qodo / "runs" / "cal-3"
        (work / "meta.json").write_text('{"pr": 3}', encoding="utf-8")
        (work / "bench.log").write_text("old log", encoding="utf-8")
        (work / "review.json").write_text("{}", encoding="utf-8")
        self.runner.start_single(3, "suoxie", "gpt-6.1-terra")
        self.assertTrue(_wait_job_none(self.runner))
        histories = sorted((work / "history").iterdir())
        self.assertEqual(len(histories), 1)
        archived = histories[0]
        self.assertEqual((archived / "meta.json").read_text(encoding="utf-8"),
                         '{"pr": 3}')
        self.assertEqual((archived / "bench.log").read_text(encoding="utf-8"),
                         "old log")
        self.assertTrue((archived / "review.json").is_file())
        # Originals stay in place until the new run overwrites them.
        self.assertTrue((work / "meta.json").is_file())
        self.assertTrue((work / "bench.log").is_file())
        # The dashboard already archived; the spawned driver must not
        # archive again (one run = one history dir).
        self.assertIn("--no-archive", self.calls[0]["argv"])

    def test_start_single_retry_without_report_is_full_run(self):
        self.runner.start_single(3, "suoxie", "gpt-6.1-terra", retry=True)
        self.assertTrue(_wait_job_none(self.runner))
        self.assertNotIn("--retry-reviewer", self.calls[0]["argv"])

    def test_start_single_no_key_is_400(self):
        with mock.patch.dict(os.environ, {"SUOXIE_API_KEY": ""}):
            with self.assertRaises(ValueError) as cm:
                self.runner.start_single(3, "suoxie", "gpt-6.1-terra")
        self.assertIn("key", str(cm.exception))
        self.assertEqual(self.calls, [])
        self.assertIsNone(self.runner.current_job())

    def test_start_single_bad_pr(self):
        with self.assertRaises(ValueError):
            self.runner.start_single(99, "suoxie", "gpt-6.1-terra")
        self.assertEqual(self.calls, [])

    def test_busy_rejected(self):
        calls = []
        runner = bench_mod.BenchRunner(
            self.qodo, self.store,
            spawn_child=_fake_spawn_factory(calls, block=True, block_review_only=True))
        runner.start_single(3, "suoxie", "gpt-6.1-terra")
        with self.assertRaises(bench_mod.BenchBusyError):
            runner.start_single(4, "suoxie", "gpt-6.1-terra")
        with self.assertRaises(bench_mod.BenchBusyError):
            runner.start_all("suoxie", "gpt-6.1-terra")
        calls[0]["proc"].release()
        self.assertTrue(_wait_job_none(runner))
        # After the job ends the slot is free again.
        runner.start_single(4, "suoxie", "gpt-6.1-terra")
        # The second job's review child blocks too; release it.
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and len(calls) < 3:
            time.sleep(0.02)
        self.assertGreaterEqual(len(calls), 3)
        calls[2]["proc"].release()
        self.assertTrue(_wait_job_none(runner))

    def test_running_row_shows_stage_and_elapsed(self):
        calls = []
        runner = bench_mod.BenchRunner(
            self.qodo, self.store,
            spawn_child=_fake_spawn_factory(calls, block=True, block_review_only=True))
        runner.start_single(3, "suoxie", "gpt-6.1-terra")
        try:
            # The review child is blocked; the row must show running.
            deadline = time.monotonic() + 5
            row = None
            while time.monotonic() < deadline:
                rows = {r["pr"]: r for r in runner.list_prs()["prs"]}
                if rows[3]["status"] == "running":
                    row = rows[3]
                    break
                time.sleep(0.02)
            self.assertIsNotNone(row, "row never became running")
            self.assertEqual(row["stage"], "仓库准备")
            self.assertIsNotNone(row["elapsed_s"])
            self.assertGreaterEqual(row["elapsed_s"], 0.0)
            # Once the log shows the repo is built, the phase flips.
            log_path = self.qodo / "runs" / "cal-3" / "bench.log"
            log_path.write_text("[10:00:00] repo built in 12.3s\n",
                                encoding="utf-8")
            rows = {r["pr"]: r for r in runner.list_prs()["prs"]}
            self.assertEqual(rows[3]["stage"], "事实引擎 / AI 评审")
        finally:
            calls[0]["proc"].release()
            self.assertTrue(_wait_job_none(runner))

    def test_start_all_skips_judged(self):
        with tempfile.TemporaryDirectory() as tmp:
            qodo = _make_qodo(Path(tmp), {
                1: {"review": True,
                    "judge": {"tp": 1, "fp": 0, "fn": 0,
                              "precision": 1.0, "recall": 1.0, "f1": 1.0}},
                2: {"gt": 5},
            })
            calls = []
            runner = bench_mod.BenchRunner(
                qodo, CustomModelStore(Path(tmp) / "runs"),
                spawn_child=_fake_spawn_factory(calls))
            job = runner.start_all("suoxie", "gpt-6.1-terra",
                                   skip_judged=True)
            self.assertEqual(job["kind"], "batch")
            self.assertTrue(_wait_job_none(runner))
            prs_run = [c["argv"][c["argv"].index(
                           "benchmark/qodo/run_one_pr.py") + 1]
                       for c in calls
                       if any("run_one_pr.py" in a for a in c["argv"])]
            self.assertNotIn("1", prs_run)  # judged -> skipped
            # Every other PR runs (no files yet means "not judged").
            self.assertEqual(prs_run, [str(n) for n in range(2, 17)])

    def test_review_failure_recorded_and_judge_skipped(self):
        calls = []
        runner = bench_mod.BenchRunner(
            self.qodo, self.store,
            spawn_child=_fake_spawn_factory(calls, rc=3))
        runner.start_single(3, "suoxie", "gpt-6.1-terra")
        self.assertTrue(_wait_job_none(runner))
        self.assertEqual(len(calls), 1)  # no judge child
        rows = {r["pr"]: r for r in runner.list_prs()["prs"]}
        self.assertEqual(rows[3]["status"], "failed")
        self.assertIn("3", rows[3]["error"])


class TestBenchEndpoint(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        root = Path(self._tmp.name)
        self.qodo = _make_qodo(root / "qodo", {
            3: {"gt": 5, "review": True,
                "judge": {"tp": 1, "fp": 2, "fn": 3,
                          "precision": 0.33, "recall": 0.25, "f1": 0.28}},
            4: {"gt": 6},
        })
        (self.qodo / "runs" / "cal-3" / "bench.log").write_text(
            "line a\nline b\n", encoding="utf-8")
        self.runs_root = root / "runs"
        self.calls = []
        self._key_env = mock.patch.dict(
            os.environ, {"SUOXIE_API_KEY": "test-key-env"})
        self._key_env.start()
        self.addCleanup(self._key_env.stop)
        self.server = create_server(0, self.runs_root,
                                    repo=root / "repo",
                                    qodo_dir=self.qodo)
        self.server.bench.spawn_child = _fake_spawn_factory(self.calls)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever,
                                       daemon=True)
        self.thread.start()

    def tearDown(self):
        for call in self.calls:
            call["proc"].release()
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)

    def _request(self, method, path, body=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        headers, payload = {}, None
        if body is not None:
            payload = json.dumps(body)
            headers["Content-Type"] = "application/json"
        conn.request(method, path, body=payload, headers=headers)
        resp = conn.getresponse()
        raw = resp.read()
        conn.close()
        return resp.status, json.loads(raw.decode("utf-8"))

    def test_case_detail_returns_artifacts_and_handles_missing(self):
        work = self.qodo / "runs" / "cal-3"
        (work / "gt.json").write_text(json.dumps([{"title": "issue"}]))
        (work / "review.json").write_text(json.dumps({"verdicts": [{"id": "V-1", "verdict": "risk"}]}))
        (work / "judge.json").write_text(json.dumps({"pairs": [{"verdict_id": "V-1", "issue_idx": 0, "judgement": "YES"}]}))
        status, data = self._request("GET", "/api/bench/3")
        self.assertEqual(status, 200)
        self.assertEqual(data["issues"][0]["title"], "issue")
        self.assertEqual(data["judge"]["pairs"][0]["issue_idx"], 0)
        self.assertEqual(data["review"]["verdicts"][0]["id"], "V-1")
        status, data = self._request("GET", "/api/bench/4")
        self.assertEqual(status, 200)
        self.assertIsNone(data["judge"])
        self.assertEqual(data["review"], {})
        self.assertEqual(self._request("GET", "/api/bench/99")[0], 404)
        self.assertEqual(self._request("GET", "/api/bench/abc")[0], 404)

    def test_list_endpoint(self):
        status, data = self._request("GET", "/api/bench")
        self.assertEqual(status, 200, data)
        self.assertEqual(len(data["prs"]), 2)
        rows = {r["pr"]: r for r in data["prs"]}
        self.assertEqual(rows[3]["status"], "judged")
        self.assertEqual(rows[4]["status"], "not_started")
        self.assertEqual(data["summary"]["judged_count"], 1)
        self.assertEqual((data["summary"]["tp"], data["summary"]["fp"],
                          data["summary"]["fn"]), (1, 2, 3))
        self.assertIsNone(data["job"])

    def test_run_single_then_busy_409(self):
        calls = []
        self.server.bench.spawn_child = _fake_spawn_factory(calls, block=True, block_review_only=True)
        status, data = self._request("POST", "/api/bench/3/run", {
            "provider": "suoxie", "model": "gpt-6.1-terra"})
        self.assertEqual(status, 202, data)
        self.assertEqual(data["job"]["kind"], "single")
        status, data = self._request("POST", "/api/bench/4/run", {
            "provider": "suoxie", "model": "gpt-6.1-terra"})
        self.assertEqual(status, 409, data)
        self.assertIn("运行", data["error"])
        # The worker spawns in a background thread; wait for it instead
        # of assuming it has already spawned (the pre-spawn archive
        # step made this race fail most of the time).
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and not calls:
            time.sleep(0.02)
        self.assertTrue(calls, "review child never spawned")
        calls[0]["proc"].release()
        self.assertTrue(_wait_job_none(self.server.bench))

    def test_run_bad_pr_400(self):
        status, data = self._request("POST", "/api/bench/99/run", {
            "provider": "suoxie", "model": "gpt-6.1-terra"})
        self.assertEqual(status, 400, data)
        status, data = self._request("POST", "/api/bench/abc/run", {
            "provider": "suoxie", "model": "gpt-6.1-terra"})
        self.assertEqual(status, 400, data)
        self.assertEqual(self.calls, [])

    def test_run_no_key_400(self):
        with mock.patch.dict(os.environ, {"SUOXIE_API_KEY": ""}):
            status, data = self._request("POST", "/api/bench/3/run", {
                "provider": "suoxie", "model": "gpt-6.1-terra"})
        self.assertEqual(status, 400, data)
        self.assertIn("key", data["error"])
        self.assertEqual(self.calls, [])

    def test_run_all(self):
        status, data = self._request("POST", "/api/bench/run-all", {
            "provider": "suoxie", "model": "gpt-6.1-terra",
            "skip_judged": False})
        self.assertEqual(status, 202, data)
        self.assertEqual(data["job"]["kind"], "batch")
        self.assertTrue(_wait_job_none(self.server.bench))
        prs_run = [c["argv"][c["argv"].index(
                       "benchmark/qodo/run_one_pr.py") + 1]
                   for c in self.calls
                   if any("run_one_pr.py" in a for a in c["argv"])]
        self.assertEqual(prs_run, [str(n) for n in range(1, 17)])

    def test_log_endpoint(self):
        status, data = self._request("GET", "/api/bench/3/log")
        self.assertEqual(status, 200, data)
        self.assertEqual(data["lines"], ["line a", "line b"])
        status, data = self._request("GET", "/api/bench/4/log")
        self.assertEqual(status, 404, data)

    def test_list_endpoint_per_model(self):
        key = bench_mod.model_key("dashscope", "qwen3.8-flash")
        _make_model_qodo(self.qodo, key, "dashscope", "qwen3.8-flash", {
            3: {"gt": 5, "review": True,
                "judge": {"tp": 4, "fp": 0, "fn": 1, "precision": 1.0,
                          "recall": 0.8, "f1": 0.89}},
        })
        status, data = self._request(
            "GET", "/api/bench?provider=dashscope&model=qwen3.8-flash")
        self.assertEqual(status, 200, data)
        self.assertEqual(data["model"]["key"], key)
        self.assertEqual(data["summary"]["tp"], 7)
        self.assertEqual(len(data["models"]), 2)
        # No query params: the legacy model (the historical layout).
        status, data = self._request("GET", "/api/bench")
        self.assertEqual(data["model"]["key"], bench_mod.LEGACY_KEY)
        self.assertEqual(data["summary"]["tp"], 1)

    def test_log_endpoint_per_model(self):
        key = bench_mod.model_key("dashscope", "qwen3.8-flash")
        work = self.qodo / "runs" / key / "cal-3"
        work.mkdir(parents=True)
        (work / "bench.log").write_text("dash\n", encoding="utf-8")
        (work / "model.json").write_text(
            json.dumps({"provider": "dashscope", "model": "qwen3.8-flash"}),
            encoding="utf-8")
        status, data = self._request(
            "GET",
            "/api/bench/3/log?provider=dashscope&model=qwen3.8-flash")
        self.assertEqual(status, 200, data)
        self.assertEqual(data["lines"], ["dash"])

    def test_list_missing_subset_500(self):
        with tempfile.TemporaryDirectory() as tmp:
            server = create_server(0, Path(tmp) / "runs",
                                   qodo_dir=Path(tmp) / "empty-qodo")
            port = server.server_address[1]
            thread = threading.Thread(target=server.serve_forever,
                                      daemon=True)
            thread.start()
            try:
                conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
                conn.request("GET", "/api/bench")
                resp = conn.getresponse()
                data = json.loads(resp.read().decode("utf-8"))
                conn.close()
                self.assertEqual(resp.status, 500, data)
                self.assertIn("ts_subset.json", data["error"])
            finally:
                server.shutdown()
                server.server_close()
                thread.join(timeout=5)


def _make_model_qodo(root: Path, key, provider, model, prs=None):
    """A second model's data under runs/<key>/: model.json,
    pilot_results_<key>.json and per-PR files (same prs shape as
    _make_qodo, but the totals are that model's own)."""
    runs = root / "runs" / key
    pilot_prs = {}
    for n, spec in (prs or {}).items():
        work = runs / f"cal-{n}"
        work.mkdir(parents=True, exist_ok=True)
        if spec.get("meta") is not None:
            (work / "meta.json").write_text(
                json.dumps(spec["meta"]), encoding="utf-8")
        if spec.get("review"):
            (work / "review.json").write_text("{}", encoding="utf-8")
        if spec.get("judge") is not None:
            (work / "judge.json").write_text(
                json.dumps(spec["judge"]), encoding="utf-8")
            if spec.get("pilot", True):
                pilot_prs[f"cal-{n}"] = spec["judge"]
    (runs / "model.json").write_text(
        json.dumps({"provider": provider, "model": model}), encoding="utf-8")
    (root / f"pilot_results_{key}.json").write_text(
        json.dumps({"prs": pilot_prs,
                    "total": {"tp": 7, "fp": 8, "fn": 9, "precision": 0.5,
                              "recall": 0.4, "f1": 0.44,
                              "prs_scored": len(pilot_prs)}}),
        encoding="utf-8")
    return root


class TestBenchPerModel(unittest.TestCase):
    """One runs dir + totals file per model (2026-11-14): a new model's
    runs must not overwrite the legacy (suoxie/gpt-6.1-terra) data, and
    the dashboard must be able to list and switch between models."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        root = Path(self._tmp.name)
        self.qodo = _make_qodo(root / "qodo", {
            3: {"gt": 5, "review": True,
                "judge": {"tp": 1, "fp": 2, "fn": 3, "precision": 0.33,
                          "recall": 0.25, "f1": 0.28}},
            4: {"gt": 6},
        })
        self.key = bench_mod.model_key("dashscope", "qwen3.8-flash")
        _make_model_qodo(root / "qodo", self.key,
                         "dashscope", "qwen3.8-flash", {
            3: {"gt": 5, "review": True,
                "judge": {"tp": 4, "fp": 0, "fn": 1, "precision": 1.0,
                          "recall": 0.8, "f1": 0.89}},
        })
        self.store = CustomModelStore(root / "runs")
        self.calls = []
        self.runner = bench_mod.BenchRunner(
            self.qodo, self.store,
            spawn_child=_fake_spawn_factory(self.calls))
        self._key_env = mock.patch.dict(
            os.environ, {"SUOXIE_API_KEY": "test-key-env",
                         "DASHSCOPE_API_KEY": "test-key-dash"})
        self._key_env.start()
        self.addCleanup(self._key_env.stop)

    def test_model_key(self):
        self.assertEqual(bench_mod.model_key("suoxie", "gpt-6.1-terra"),
                         "suoxie__gpt-6-1-terra")
        self.assertEqual(bench_mod.LEGACY_KEY, "suoxie__gpt-6-1-terra")
        self.assertEqual(bench_mod.model_key("DashScope", "Qwen3.8-Flash"),
                         "dashscope__qwen3-8-flash")

    def test_list_models(self):
        models = bench_mod.list_models(self.qodo)
        self.assertEqual([m["key"] for m in models],
                         [bench_mod.LEGACY_KEY, self.key])
        self.assertEqual(models[0]["provider"], "suoxie")
        self.assertEqual(models[0]["judged_count"], 1)
        self.assertEqual(models[1]["provider"], "dashscope")
        self.assertEqual(models[1]["model"], "qwen3.8-flash")
        self.assertEqual(models[1]["judged_count"], 1)

    def test_list_prs_isolated_per_model(self):
        legacy = self.runner.list_prs()
        self.assertEqual(legacy["model"]["key"], bench_mod.LEGACY_KEY)
        rows = {r["pr"]: r for r in legacy["prs"]}
        self.assertEqual(rows[3]["status"], "judged")
        self.assertEqual(legacy["summary"]["tp"], 1)
        other = self.runner.list_prs("dashscope", "qwen3.8-flash")
        self.assertEqual(other["model"]["key"], self.key)
        rows = {r["pr"]: r for r in other["prs"]}
        self.assertEqual(rows[3]["status"], "judged")
        self.assertEqual(rows[4]["status"], "not_started")
        self.assertEqual(other["summary"]["tp"], 7)
        # The models list travels with the payload for the view filter.
        self.assertEqual(len(other["models"]), 2)

    def test_log_lines_per_model(self):
        (self.qodo / "runs" / "cal-3" / "bench.log").write_text(
            "legacy a\nlegacy b\n", encoding="utf-8")
        (self.qodo / "runs" / self.key / "cal-3" / "bench.log").write_text(
            "dash a\n", encoding="utf-8")
        self.assertEqual(
            self.runner.log_lines(3)["lines"], ["legacy a", "legacy b"])
        self.assertEqual(
            self.runner.log_lines(3, "dashscope", "qwen3.8-flash")["lines"],
            ["dash a"])

    def test_start_single_spawns_with_model_dirs(self):
        job = self.runner.start_single(3, "dashscope", "qwen3.8-flash")
        self.assertEqual(job["model_key"], self.key)
        self.assertTrue(_wait_job_none(self.runner))
        review = next(c for c in self.calls
                      if any("run_one_pr.py" in a for a in c["argv"]))
        judge = next(c for c in self.calls
                     if any("judge_pilot.py" in a for a in c["argv"]))
        runs_dir = str(self.qodo / "runs" / self.key)
        self.assertEqual(review["argv"][
            review["argv"].index("--runs-dir") + 1], runs_dir)
        self.assertEqual(judge["argv"][
            judge["argv"].index("--runs-dir") + 1], runs_dir)
        self.assertEqual(judge["argv"][
            judge["argv"].index("--pilot-results") + 1],
            str(self.qodo / f"pilot_results_{self.key}.json"))
        # The legacy model's files are untouched.
        legacy_judge = json.loads(
            (self.qodo / "runs" / "cal-3" / "judge.json").read_text())
        self.assertEqual((legacy_judge["tp"], legacy_judge["fp"]), (1, 2))
        # model.json identifies the new model's directory.
        self.assertEqual(json.loads(
            (self.qodo / "runs" / self.key / "model.json").read_text()),
            {"provider": "dashscope", "model": "qwen3.8-flash"})

    def test_start_all_skip_judged_is_per_model(self):
        # PR #3 is judged under the legacy model only: drop the new
        # model's judge entry so the two models actually differ, then a
        # full run with the new model must still run it (skip_judged
        # reads this model's totals, not the legacy ones).
        (self.qodo / "runs" / self.key / "cal-3" / "judge.json").unlink()
        pilot_path = self.qodo / f"pilot_results_{self.key}.json"
        pilot = json.loads(pilot_path.read_text())
        pilot["prs"] = {}
        pilot["total"]["prs_scored"] = 0
        pilot_path.write_text(json.dumps(pilot), encoding="utf-8")
        job = self.runner.start_all("dashscope", "qwen3.8-flash",
                                    skip_judged=True)
        self.assertEqual(job["kind"], "batch")
        self.assertTrue(_wait_job_none(self.runner))
        prs_run = [c["argv"][c["argv"].index(
                       "benchmark/qodo/run_one_pr.py") + 1]
                   for c in self.calls
                   if any("run_one_pr.py" in a for a in c["argv"])]
        self.assertIn("3", prs_run)


if __name__ == "__main__":
    unittest.main()
