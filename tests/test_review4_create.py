"""Tests for dashboard-created reviews: review4.mrcreate + serve POST /api/runs.

No real model calls, no network. Base/head derivation uses a real
temporary git repo (git is required; tests skip when it is missing).
The create endpoint runs against an in-thread server whose spawn is
replaced by a fake that records argv instead of launching a review.
"""
import http.client
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from review4 import diffparse, gate, report as report_mod, schemas, trigger
from review4.model_adapter import MockAdapter
from review4.mrcreate import (NotMergeCommitError, extract_sha, resolve_base_head,
                              resolve_merge, validate_sha)
from review4.registry import RunRegistry
from review4.reviewer import Reviewer
from review4.runner import Runner
from review4.schemas import ModuleStat, ReportItem
from review4.serve import create_server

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
"""

GIT = shutil.which("git")


def _git(cwd, *args):
    subprocess.run(["git", "-C", str(cwd), *args], check=True,
                   capture_output=True, text=True, timeout=30)


def _git_out(cwd, *args):
    proc = subprocess.run(["git", "-C", str(cwd), *args], check=True,
                          capture_output=True, text=True, timeout=30)
    return proc.stdout.strip()


def _make_merge_repo(path: Path):
    """A repo with a real merge commit. Returns (merge, base, head)."""
    path.mkdir(parents=True, exist_ok=True)
    _git(path, "init", "-b", "main")
    _git(path, "config", "user.email", "t@t")
    _git(path, "config", "user.name", "t")
    (path / "a.txt").write_text("a\n")
    _git(path, "add", ".")
    _git(path, "commit", "-m", "base")
    base = _git_out(path, "rev-parse", "HEAD")
    _git(path, "checkout", "-b", "feature")
    (path / "b.txt").write_text("b\n")
    _git(path, "add", ".")
    _git(path, "commit", "-m", "feature")
    head = _git_out(path, "rev-parse", "HEAD")
    _git(path, "checkout", "main")
    _git(path, "merge", "--no-ff", "feature", "-m", "merge feature into main")
    merge = _git_out(path, "rev-parse", "HEAD")
    return merge, base, head


class TestMrcreate(unittest.TestCase):
    def test_extract_sha(self):
        sha = "a" * 40
        self.assertEqual(extract_sha(sha), sha)
        self.assertEqual(extract_sha(f"merge feature into main {sha}"), sha)
        self.assertEqual(extract_sha(f"merge xxx into xxxx\ncommit {sha}\n"),
                         sha)
        self.assertEqual(extract_sha("A" * 40), "a" * 40)  # upper-case ok
        self.assertIsNone(extract_sha("no sha here"))
        self.assertIsNone(extract_sha("a" * 39))  # too short
        self.assertIsNone(extract_sha("a" * 64))  # 64-hex is not a 40-hex word
        self.assertIsNone(extract_sha(None))
        self.assertIsNone(extract_sha(123))

    def test_validate_sha(self):
        self.assertEqual(validate_sha("B" * 40), "b" * 40)
        self.assertEqual(validate_sha("  " + "c" * 40 + "  "), "c" * 40)
        for bad in ("", "xyz", "g" * 40, "a" * 39, "a" * 41, None, 42):
            with self.assertRaises(ValueError, msg=repr(bad)):
                validate_sha(bad)

    @unittest.skipUnless(GIT, "git not available")
    def test_resolve_merge_real_repo(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            merge, base, head = _make_merge_repo(repo)
            got_base, got_head = resolve_merge(repo, merge)
            self.assertEqual(got_base, base)
            self.assertEqual(got_head, head)
            # Pasted merge line: extraction happens at the serve layer,
            # resolve_merge itself takes a clean SHA.
            self.assertEqual(extract_sha(f"merge feature into main {merge}"),
                             merge)
            got_base, got_head = resolve_merge(
                repo, extract_sha(f"merge feature into main {merge}"))
            self.assertEqual((got_base, got_head), (base, head))

    @unittest.skipUnless(GIT, "git not available")
    def test_resolve_merge_not_a_merge(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            merge, base, head = _make_merge_repo(repo)
            with self.assertRaises(NotMergeCommitError) as ctx:
                resolve_merge(repo, head)  # head is a plain commit
            self.assertIn("不是合并提交", str(ctx.exception))
            self.assertIn("base+head", str(ctx.exception))

    @unittest.skipUnless(GIT, "git not available")
    def test_resolve_merge_errors(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            merge, base, head = _make_merge_repo(repo)
            with self.assertRaises(ValueError):
                resolve_merge(repo, "d" * 40)  # unknown commit
            with self.assertRaises(ValueError):
                resolve_merge(repo, "not-a-sha")
            with self.assertRaises(RuntimeError):
                resolve_merge(Path(tmp) / "nope", merge)  # missing repo
            plain = Path(tmp) / "plain"
            plain.mkdir()
            with self.assertRaises(RuntimeError):
                resolve_merge(plain, merge)  # not a git repo

    @unittest.skipUnless(GIT, "git not available")
    def test_resolve_base_head(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            merge, base, head = _make_merge_repo(repo)
            self.assertEqual(resolve_base_head(repo, base, head), (base, head))
            with self.assertRaises(ValueError):
                resolve_base_head(repo, "x", head)
            with self.assertRaises(ValueError):
                resolve_base_head(repo, base, "e" * 40)


# ---------------------------------------------------------------- endpoint

class _FakeProc:
    """A spawned child that blocks in wait() until released (or not at all)."""

    def __init__(self, block=True):
        self._event = threading.Event() if block else None
        self.waited = False

    def wait(self, timeout=None):
        self.waited = True
        if self._event is not None:
            self._event.wait(timeout=15)
        return 0

    def release(self):
        if self._event is not None:
            self._event.set()


class TestCreateEndpoint(unittest.TestCase):
    def setUp(self):
        if not GIT:
            self.skipTest("git not available")
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        root = Path(self._tmp.name)
        self.repo = root / "repo"
        self.merge, self.base, self.head = _make_merge_repo(self.repo)
        self.runs_root = root / "runs"
        self.calls = []
        # The create endpoint now checks the built-in provider's key
        # before spawning; these tests are about merge/base-head
        # resolution, so give the default provider a fake key for the
        # duration of the test (key checking itself is covered in
        # test_review4_model_edit.py).
        self._key_env = mock.patch.dict(
            os.environ, {"SUOXIE_API_KEY": "test-key-create"})
        self._key_env.start()
        self.addCleanup(self._key_env.stop)
        self.server = create_server(0, self.runs_root, repo=self.repo)
        self.server.spawn_review = self._fake_spawn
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

    def _fake_spawn(self, argv, cwd, log_path, env_extra=None):
        proc = _FakeProc()
        self.calls.append({"argv": list(argv), "cwd": str(cwd),
                           "log_path": str(log_path), "proc": proc,
                           "env_extra": env_extra})
        Path(log_path).write_text("fake runner log\n", encoding="utf-8")
        return proc, open(log_path, "ab")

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
        ctype = resp.getheader("Content-Type") or ""
        if "application/json" in ctype:
            return resp.status, json.loads(raw.decode("utf-8"))
        return resp.status, raw

    def _wait_status(self, run_id, want, timeout=5.0):
        deadline = time.monotonic() + timeout
        reg = RunRegistry(self.runs_root)
        while time.monotonic() < deadline:
            status = reg.read_status(run_id)
            if status is not None and status.get("status") == want:
                return status
            time.sleep(0.05)
        raise AssertionError(
            f"run {run_id} never became {want}: "
            f"{reg.read_status(run_id)}")

    # -- merge mode ---------------------------------------------------------

    def test_create_merge_mode(self):
        status, data = self._request("POST", "/api/runs", {
            "mode": "merge", "merge_sha": self.merge})
        self.assertEqual(status, 201, data)
        run_id = data["run_id"]
        self.assertEqual(data["base_sha"], self.base)
        self.assertEqual(data["head_sha"], self.head)
        self.assertEqual(data["merge_sha"], self.merge)
        self.assertTrue(data["require_approval"])
        reg = RunRegistry(self.runs_root)
        saved = reg.read_status(run_id)
        self.assertEqual(saved["status"], "starting")
        self.assertTrue(saved["require_approval"])
        self.assertEqual(saved["created_via"], "dashboard")
        self.assertEqual(saved["merge_sha"], self.merge)
        self.assertEqual(saved["output_dir"],
                         str(self.runs_root / run_id))
        self.assertEqual(len(self.calls), 1)
        argv = self.calls[0]["argv"]
        self.assertEqual(argv[:3], [sys.executable, "-m", "review4.run"])
        for flag, value in (("--repo", str(self.repo)), ("--base", self.base),
                            ("--head", self.head),
                            ("--output-dir", str(self.runs_root / run_id)),
                            ("--run-id", run_id)):
            self.assertIn(flag, argv)
            self.assertEqual(argv[argv.index(flag) + 1], value)
        self.assertIn("--require-approval", argv)
        self.assertIn("--runs-dir", argv)
        self.assertTrue((self.runs_root / run_id / "runner.log").is_file())

    def test_create_merge_pasted_sentence(self):
        status, data = self._request("POST", "/api/runs", {
            "mode": "merge",
            "merge_sha": f"merge feature into main (commit {self.merge})"})
        self.assertEqual(status, 201, data)
        self.assertEqual(data["base_sha"], self.base)
        self.assertEqual(data["head_sha"], self.head)

    def test_create_merge_approval_off(self):
        status, data = self._request("POST", "/api/runs", {
            "mode": "merge", "merge_sha": self.merge, "require_approval": False})
        self.assertEqual(status, 201, data)
        self.assertFalse(data["require_approval"])
        reg = RunRegistry(self.runs_root)
        self.assertFalse(reg.read_status(data["run_id"])["require_approval"])
        self.assertNotIn("--require-approval", self.calls[0]["argv"])

    def test_create_merge_approval_defaults_on(self):
        status, data = self._request("POST", "/api/runs", {
            "mode": "merge", "merge_sha": self.merge})
        self.assertEqual(status, 201, data)
        self.assertTrue(data["require_approval"])
        self.assertIn("--require-approval", self.calls[0]["argv"])

    def test_create_merge_not_a_merge(self):
        status, data = self._request("POST", "/api/runs", {
            "mode": "merge", "merge_sha": self.head})
        self.assertEqual(status, 400)
        self.assertIn("不是合并提交", data["error"])
        self.assertIn("base+head", data["error"])
        self.assertEqual(self.calls, [])  # nothing spawned

    def test_create_merge_bad_sha(self):
        status, data = self._request("POST", "/api/runs", {
            "mode": "merge", "merge_sha": "hello"})
        self.assertEqual(status, 400)
        self.assertIn("40 位", data["error"])
        status, data = self._request("POST", "/api/runs", {"mode": "merge"})
        self.assertEqual(status, 400)
        self.assertIn("40 位", data["error"])

    def test_create_unknown_mode_and_repo(self):
        status, data = self._request("POST", "/api/runs", {
            "mode": "weird", "merge_sha": self.merge})
        self.assertEqual(status, 400)
        status, data = self._request("POST", "/api/runs", {
            "mode": "merge", "merge_sha": self.merge,
            "repo": "/nonexistent/repo"})
        self.assertEqual(status, 400)
        self.assertIn("仓库", data["error"])

    # -- base+head mode -------------------------------------------------------

    def test_create_base_head_mode(self):
        status, data = self._request("POST", "/api/runs", {
            "mode": "base_head", "base_sha": self.base, "head_sha": self.head,
            "provider": "p2", "model": "m2"})
        self.assertEqual(status, 201, data)
        self.assertIsNone(data["merge_sha"])
        argv = self.calls[0]["argv"]
        self.assertEqual(argv[argv.index("--provider") + 1], "p2")
        self.assertEqual(argv[argv.index("--model") + 1], "m2")
        self.assertIn("--require-approval", argv)  # default on
        status, data = self._request("POST", "/api/runs", {
            "mode": "base_head", "base_sha": "x", "head_sha": self.head})
        self.assertEqual(status, 400)

    # -- config / log / watcher ------------------------------------------------

    def test_config_defaults(self):
        status, data = self._request("GET", "/api/config")
        self.assertEqual(status, 200)
        self.assertEqual(data["repo"], str(self.repo))
        self.assertEqual(data["provider"], "suoxie")
        self.assertEqual(data["model"], "gpt-6.1-terra")

    def test_run_log(self):
        status, data = self._request("POST", "/api/runs", {
            "mode": "merge", "merge_sha": self.merge})
        run_id = data["run_id"]
        status, log = self._request("GET", f"/api/runs/{run_id}/log")
        self.assertEqual(status, 200)
        self.assertIn("fake runner log", "\n".join(log["lines"]))
        self.assertEqual(log["total_lines"], 1)
        status, _ = self._request("GET", "/api/runs/nope/log")
        self.assertEqual(status, 404)

    def test_watcher_marks_failed_when_child_dies_before_start(self):
        def _dying_spawn(argv, cwd, log_path, env_extra=None):
            Path(log_path).write_text("traceback!\n", encoding="utf-8")
            return _FakeProc(block=False), open(log_path, "ab")
        self.server.spawn_review = _dying_spawn
        status, data = self._request("POST", "/api/runs", {
            "mode": "merge", "merge_sha": self.merge})
        self.assertEqual(status, 201, data)
        saved = self._wait_status(data["run_id"], "failed", timeout=5.0)
        self.assertIn("runner.log", saved["error"])

    def test_index_contains_create_form(self):
        status, body = self._request("GET", "/")
        self.assertEqual(status, 200)
        text = body.decode("utf-8")
        self.assertIn("新建评审", text)
        self.assertIn("人工审批", text)
        self.assertIn("merge commit SHA", text)


# ---------------------------------------------------------------- runner/trigger

class _FakeEngine:
    def retrieve(self, packet, snapshot):
        head = snapshot.get("snapshot_sha") if isinstance(snapshot, dict) \
            else snapshot.head_sha
        item = ReportItem(id="R-001", module="ast_changes", kind="symbol_modified",
                          file="src/chat.ts", line=1, symbol="sendMessage",
                          summary="sendMessage modified", source="ts_ast.js",
                          confidence="confirmed", cost_tokens=40)
        return report_mod.build_report(
            [item], [], {"ast_changes": ModuleStat(status="done", ms=5, items=1)},
            {"snapshot_sha": head, "diff_sha": "d" * 64, "base_sha": "b" * 40,
             "head_sha": head, "engine_version": "0.1.0",
             "module_versions": {}, "generated_at": "2026-01-01T00:00:00+00:00",
             "partial": False})


class _FakeReviewer:
    def __init__(self):
        self._real = Reviewer(MockAdapter([]))
        self.build_prompt = self._real.build_prompt

    def review(self, diff_text, report, mr_description=""):
        packet = diffparse.parse_diff(diff_text)
        verdicts = [{
            "id": f"V-{i + 1:03d}",
            "hunk_ref": {"file": h["file"], "hunk": h["hunk"],
                         "header": h["header"]},
            "report_item_refs": ["R-001"],
            "verdict": "not_risk", "scope": "introduced",
            "reason": "fake judgement", "missing": None,
        } for i, h in enumerate(packet.hunk_refs())]
        return {"header": {"snapshot_sha": report["header"]["snapshot_sha"],
                           "diff_sha": report["header"]["diff_sha"],
                           "report_sha": schemas.canonical_sha256(report),
                           "partial": False},
                "verdicts": verdicts, "limitations": [],
                "stats": {"model_requests": 1, "tokens_in": 10,
                          "tokens_out": 5, "duration_ms": 1,
                          "spot_checks_used": 0}}


class _FakeAssembler:
    def assemble(self, report, review, hunk_refs=None):
        return review, []


def _fake_snapshot(*, repo, base, head, snapshot_dir):
    return {"repo": str(repo), "base_sha": base, "head_sha": head,
            "snapshot_sha": head, "snapshot_dir": str(snapshot_dir),
            "clean": True}


class TestRunnerStartingFlip(unittest.TestCase):
    def test_precreated_starting_run_flips_to_running(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            runs_root = root / "runs"
            reg = RunRegistry(runs_root)
            reg.create_run("pre1", meta={"repo": "/x", "base_sha": "b" * 40,
                                         "head_sha": "h" * 40},
                           status="starting",
                           extra={"require_approval": False,
                                  "created_via": "dashboard",
                                  "merge_sha": "m" * 40})
            runner = Runner(_FakeEngine(), _FakeReviewer(), _FakeAssembler(),
                            snapshot_fn=_fake_snapshot, runs_dir=runs_root)
            review, record = runner.run(
                repo="/x", base="b" * 40, head="h" * 40, diff_text=SAMPLE,
                output_dir=root / "out", run_id="pre1",
                model_info={"provider": "p", "model": "m"})
            self.assertIsNotNone(review)
            saved = reg.read_status("pre1")
            self.assertEqual(saved["status"], "completed")
            # Pre-creation extras survive the runner's own create_run.
            self.assertFalse(saved["require_approval"])
            self.assertEqual(saved["created_via"], "dashboard")
            self.assertEqual(saved["merge_sha"], "m" * 40)
            self.assertEqual(record["run_id"], "pre1")

    def test_precreated_starting_run_with_approval(self):
        # The real dashboard flow: pre-created with approval on, runner
        # launched with --require-approval, human approves at the gate.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            runs_root = root / "runs"
            reg = RunRegistry(runs_root)
            reg.create_run("pre2", meta={"repo": "/x", "base_sha": "b" * 40,
                                         "head_sha": "h" * 40},
                           status="starting",
                           extra={"require_approval": True,
                                  "created_via": "dashboard"})
            runner = Runner(_FakeEngine(), _FakeReviewer(), _FakeAssembler(),
                            snapshot_fn=_fake_snapshot, runs_dir=runs_root,
                            require_approval=True)
            box = {}

            def _target():
                try:
                    box["result"] = runner.run(
                        repo="/x", base="b" * 40, head="h" * 40,
                        diff_text=SAMPLE, output_dir=root / "out",
                        run_id="pre2",
                        model_info={"provider": "p", "model": "m"})
                except BaseException as exc:  # noqa: BLE001 - re-raised below
                    box["error"] = exc

            thread = threading.Thread(target=_target, daemon=True)
            thread.start()
            gate_dir = runs_root / "pre2" / "gate" / "unit-1"
            deadline = time.monotonic() + 15.0
            while not (gate_dir / "status.json").is_file():
                if time.monotonic() > deadline:
                    raise AssertionError("gate files never appeared")
                time.sleep(0.05)
            gate.decide(gate_dir, "approved", by="test")
            thread.join(timeout=20)
            self.assertFalse(thread.is_alive())
            self.assertNotIn("error", box)
            review, record = box["result"]
            self.assertIsNotNone(review)
            saved = reg.read_status("pre2")
            self.assertEqual(saved["status"], "completed")
            self.assertTrue(saved["require_approval"])
            self.assertEqual(saved["created_via"], "dashboard")


class TestTriggerRunId(unittest.TestCase):
    def test_parser_accepts_run_id(self):
        args = trigger.build_parser().parse_args([
            "run", "--repo", "r", "--base", "b", "--head", "h",
            "--provider", "p", "--model", "m", "--output-dir", "o",
            "--run-id", "abc123"])
        self.assertEqual(args.run_id, "abc123")
        args = trigger.build_parser().parse_args([
            "run", "--repo", "r", "--base", "b", "--head", "h",
            "--provider", "p", "--model", "m", "--output-dir", "o"])
        self.assertIsNone(args.run_id)

    def test_run_review_forwards_run_id(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            diff_file = root / "mr.diff"
            diff_file.write_text(SAMPLE, encoding="utf-8")
            review, record = trigger.run_review(
                repo="/x", base="b" * 40, head="h" * 40, diff=str(diff_file),
                provider="p", model="m", output_dir=root / "out",
                engine=_FakeEngine(), reviewer=_FakeReviewer(),
                assembler=_FakeAssembler(), snapshot_fn=_fake_snapshot,
                run_id="given-id", runs_dir=root / "runs")
            self.assertEqual(record["run_id"], "given-id")
            self.assertIsNotNone(review)


if __name__ == "__main__":
    unittest.main()
