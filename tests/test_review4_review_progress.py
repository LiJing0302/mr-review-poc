"""Tests for review4.review_progress, the /progress endpoint, and the UI hookup.

Covers the live-progress file (review_progress.json) that the runner
writes next to report.json / review.json / run.json, the dashboard
endpoint that serves it, and the dashboard card that renders it.
Does not touch reviewer.py / gate.py behaviour — only the new module,
the small runner wiring, the serve endpoint and index.html.
"""
import http.client
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from review4 import diffparse, trigger
from review4.assembler import Assembler
from review4.fact_engine import FactEngine
from review4.hunk_evidence import build_hunk_evidence
from review4.model_adapter import MockAdapter
from review4.registry import RunRegistry
from review4.review_progress import (PROGRESS_FILENAME, RecordingAdapter,
                                     ReviewProgress, hunk_states,
                                     load_progress, recording_spot_check)
from review4.reviewer import Reviewer
from review4.runner import real_snapshot_fn
from review4.serve import create_server

REPO_ROOT = Path(__file__).resolve().parents[1]
UI_PATH = REPO_ROOT / "review4" / "dashboard_ui" / "index.html"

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

FIXTURE = Path(__file__).resolve().parent / "fixtures" / "tiny_repo"


def _sample_evidence():
    packet = diffparse.parse_diff(SAMPLE)
    items = [{
        "id": "R-001", "module": "ast_changes", "kind": "symbol_modified",
        "file": "src/chat.ts", "line": 2, "symbol": "sendMessage",
        "summary": "sendMessage modified", "source": "ts_ast.js",
        "confidence": "confirmed", "cost_tokens": 40,
    }, {
        "id": "R-002", "module": "secrets", "kind": "secret",
        "file": "src/other.ts", "line": 1, "symbol": None,
        "summary": "possible key", "source": "regex",
        "confidence": "possible", "cost_tokens": 5,
    }]
    return build_hunk_evidence(packet, items, unknown=[{
        "id": "U-001", "category": "native_bridge",
        "description": "native call", "affected_files": ["src/chat.ts"],
        "affected_symbols": [], "impact_estimate": "low",
    }])


def _sample_review():
    return {"verdicts": [{
        "id": "V-001",
        "hunk_ref": {"file": "src/chat.ts", "hunk": 1,
                     "header": "@@ -1,3 +1,4 @@"},
        "report_item_refs": ["R-001"], "verdict": "risk",
        "scope": "introduced", "reason": "retry flag changes behaviour",
        "missing": None,
    }, {
        "id": "V-002",
        "hunk_ref": {"file": "src/chat.ts", "hunk": 2,
                     "header": "@@ -9,2 +9,3 @@"},
        "report_item_refs": [], "verdict": "not_risk",
        "scope": "introduced", "reason": "cosmetic", "missing": None,
    }]}


class TestReviewProgressUnit(unittest.TestCase):
    def test_roundtrip_and_final(self):
        with tempfile.TemporaryDirectory() as tmp:
            run_dir = Path(tmp) / "out"
            prog = ReviewProgress(run_dir, run_id="r1",
                                  model_info={"provider": "p", "model": "m"})
            prog.set_evidence(_sample_evidence())
            prog.record_model_request(
                1, 1200, ["spot_check"],
                usage={"input_tokens": 100, "output_tokens": 50})
            prog.record_model_request(
                2, 800, [], usage={"input_tokens": 200, "output_tokens": 30})
            prog.record_spot_check(
                {"anchor": "hunk:src/chat.ts:1", "kind": "read",
                 "path": "src/chat.ts"},
                {"ok": True, "output": "TOPSECRET-should-not-be-stored"})
            prog.set_final(_sample_review(), status="completed")
            doc = load_progress(run_dir)
            self.assertIsNotNone(doc)
            self.assertEqual(doc["version"], 1)
            self.assertEqual(doc["run_id"], "r1")
            self.assertEqual(doc["status"], "completed")
            self.assertEqual(doc["counts"]["model_requests"], 2)
            self.assertEqual(doc["counts"]["spot_checks"], 1)
            self.assertEqual(doc["counts"]["tokens_in"], 300)
            self.assertEqual(doc["counts"]["tokens_out"], 80)
            self.assertEqual(len(doc["events"]), 3)
            self.assertEqual(
                [e["type"] for e in doc["events"]],
                ["model_request", "model_request", "spot_check"])
            self.assertEqual(doc["verdict_counts"]["total"], 2)
            self.assertEqual(doc["verdict_counts"]["risk"], 1)
            self.assertEqual(doc["verdict_counts"]["not_risk"], 1)
            self.assertEqual(doc["verdicts"][0]["report_item_refs"], ["R-001"])
            # No secret / model output text is ever persisted.
            raw = (run_dir / PROGRESS_FILENAME).read_text(encoding="utf-8")
            self.assertNotIn("TOPSECRET", raw)
            # No overflow mechanism: hunks carry all their items.
            hunks = doc["evidence"]["hunks"]
            self.assertEqual(len(hunks), 1)
            self.assertEqual(hunks[0]["file"], "src/chat.ts")
            self.assertEqual([i["id"] for i in hunks[0]["items"]], ["R-001"])
            self.assertNotIn("overflow", hunks[0])
            self.assertEqual(doc["evidence"]["stats"]["total_items"], 2)
            self.assertEqual(doc["evidence"]["stats"]["attached_items"], 1)
            self.assertEqual(doc["evidence"]["stats"]["global_items"], 1)
            self.assertNotIn("overflow_items", doc["evidence"]["stats"])
            self.assertEqual(len(doc["evidence"]["global_items"]), 1)
            self.assertEqual(doc["evidence"]["global_items"][0]["item"]["id"],
                             "R-002")
            self.assertEqual(len(doc["evidence"]["unknown"]), 1)

    def test_load_progress_missing_and_malformed(self):
        with tempfile.TemporaryDirectory() as tmp:
            run_dir = Path(tmp) / "out"
            run_dir.mkdir()
            self.assertIsNone(load_progress(run_dir))
            (run_dir / PROGRESS_FILENAME).write_text("{not json",
                                                     encoding="utf-8")
            self.assertIsNone(load_progress(run_dir))
            (run_dir / PROGRESS_FILENAME).write_text(
                json.dumps({"version": 99}), encoding="utf-8")
            self.assertIsNone(load_progress(run_dir))

    def test_model_request_error_recorded_and_counted(self):
        with tempfile.TemporaryDirectory() as tmp:
            prog = ReviewProgress(Path(tmp), run_id="r1")
            prog.record_model_request(1, 120000, [], usage=None,
                                      error="timed out after 120s")
            doc = load_progress(Path(tmp))
            self.assertEqual(doc["counts"]["model_requests"], 1)
            self.assertEqual(doc["events"][0]["error"], "timed out after 120s")
            self.assertEqual(doc["events"][0]["tokens_in"], 0)

    def test_record_verdicts_accumulates_and_persists(self):
        with tempfile.TemporaryDirectory() as tmp:
            prog = ReviewProgress(Path(tmp), run_id="r1")
            prog.record_verdicts([
                {"file": "src/chat.ts", "hunk": 1, "verdict": "risk",
                 "issue": "retry flag", "reason": "must not be stored"},
                {"file": "src/chat.ts", "hunk": 2,
                 "verdict": "not_risk", "issue": "无风险"},
            ])
            prog.record_verdicts([
                {"file": "src/other.ts", "hunk": 1,
                 "verdict": "undetermined", "issue": "看不清"},
                "not-a-dict",
            ])
            prog.record_verdicts([])  # empty batch: no event
            doc = load_progress(Path(tmp))
            self.assertEqual(len(doc["verdicts_so_far"]), 3)
            self.assertEqual(doc["verdicts_so_far"][0],
                             {"file": "src/chat.ts", "hunk": 1,
                              "verdict": "risk", "issue": "retry flag"})
            events = [e for e in doc["events"] if e["type"] == "verdicts"]
            self.assertEqual([e["count"] for e in events], [2, 1])
            # Final verdicts stay separate until set_final.
            self.assertIsNone(doc["verdicts"])
            prog.set_final(_sample_review(), status="completed")
            doc = load_progress(Path(tmp))
            self.assertEqual(len(doc["verdicts"]), 2)
            self.assertEqual(len(doc["verdicts_so_far"]), 3)

    def test_set_final_without_review(self):
        with tempfile.TemporaryDirectory() as tmp:
            prog = ReviewProgress(Path(tmp), run_id="r1")
            prog.set_final(None, status="failed", error="boom")
            doc = load_progress(Path(tmp))
            self.assertEqual(doc["status"], "failed")
            self.assertEqual(doc["error"], "boom")
            self.assertIsNone(doc["verdicts"])
            self.assertIsNone(doc["verdict_counts"])

    def test_write_never_raises(self):
        # A progress file under a path that cannot be created must not
        # break the caller: write() swallows the error.
        prog = ReviewProgress(Path("/proc/definitely-not-a-dir/out"))
        prog.record_stage("reviewer", "started")  # must not raise
        self.assertEqual(prog.state["events"][0]["type"], "stage")


class TestHunkStates(unittest.TestCase):
    def test_pending_probed_judged(self):
        evidence = _sample_evidence()
        refs = [{"file": "src/chat.ts", "hunk": 1,
                 "header": "@@ -1,3 +1,4 @@"},
                {"file": "src/chat.ts", "hunk": 2,
                 "header": "@@ -9,2 +9,3 @@"}]
        prog = ReviewProgress(Path(tempfile.mkdtemp()), run_id="r1")
        prog.set_evidence(evidence)
        prog.record_spot_check(
            {"anchor": "hunk:src/chat.ts:2", "kind": "rg",
             "path": "src/chat.ts", "pattern": "retry"},
            {"ok": False, "error": "no match"})
        rows = hunk_states(refs, prog.to_dict())
        self.assertEqual(len(rows), 2)
        # Hunk 1: has evidence, no verdict, not probed -> pending.
        self.assertEqual(rows[0]["status"], "pending")
        self.assertEqual([i["id"] for i in rows[0]["evidence"]], ["R-001"])
        self.assertIsNone(rows[0]["verdict"])
        # Hunk 2: probed by a spot check, no verdict yet -> probed.
        self.assertEqual(rows[1]["status"], "probed")
        self.assertEqual(rows[1]["evidence"], [])
        self.assertEqual(len(rows[1]["probed_by"]), 1)
        self.assertEqual(rows[1]["probed_by"][0]["anchor"],
                         "hunk:src/chat.ts:2")
        # After the final verdicts land, both are judged.
        prog.set_final(_sample_review(), status="completed")
        rows = hunk_states(refs, prog.to_dict())
        self.assertEqual([r["status"] for r in rows], ["judged", "judged"])
        self.assertEqual(rows[0]["verdict"]["verdict"], "risk")
        self.assertEqual(rows[0]["verdict"]["report_item_refs"], ["R-001"])

    def test_multi_verdict_row(self):
        refs = [{"file": "src/chat.ts", "hunk": 1, "header": "@@ -1,3 +1,4 @@"}]
        prog = ReviewProgress(Path(tempfile.mkdtemp()), run_id="r1")
        review = {"verdicts": [
            {"id": "V-001",
             "hunk_ref": {"file": "src/chat.ts", "hunk": 1,
                          "header": "@@ -1,3 +1,4 @@"},
             "report_item_refs": ["R-001"], "verdict": "risk",
             "scope": "introduced", "reason": "token mismatch",
             "issue": "token 不匹配", "missing": None},
            {"id": "V-002",
             "hunk_ref": {"file": "src/chat.ts", "hunk": 1,
                          "header": "@@ -1,3 +1,4 @@"},
             "report_item_refs": ["R-002"], "verdict": "risk",
             "scope": "introduced", "reason": "container recreated",
             "issue": "每次调用新建容器", "missing": None},
        ]}
        prog.set_final(review, status="completed")
        rows = hunk_states(refs, prog.to_dict())
        self.assertEqual(rows[0]["status"], "judged")
        self.assertEqual(len(rows[0]["verdicts"]), 2)
        self.assertEqual([v["issue"] for v in rows[0]["verdicts"]],
                         ["token 不匹配", "每次调用新建容器"])
        self.assertEqual(rows[0]["verdict"]["id"], "V-001")

    def test_no_progress_means_all_pending(self):
        refs = [{"file": "src/chat.ts", "hunk": 1, "header": "@@ -1,3 +1,4 @@"}]
        rows = hunk_states(refs, None)
        self.assertEqual(rows[0]["status"], "pending")
        self.assertEqual(rows[0]["evidence"], [])
        self.assertEqual(rows[0]["probed_by"], [])


class TestRecordingWrappers(unittest.TestCase):
    def test_recording_adapter_records_and_delegates(self):
        with tempfile.TemporaryDirectory() as tmp:
            prog = ReviewProgress(Path(tmp), run_id="r1")
            inner = MockAdapter([{
                "content": "hi", "tool_calls": [
                    {"name": "spot_check", "arguments": {}}],
                "usage": {"input_tokens": 10, "output_tokens": 2}}])
            wrapped = RecordingAdapter(inner, prog)
            self.assertTrue(wrapped.supports_structured_output)
            content, tool_calls, usage = wrapped.call(
                [{"role": "user", "content": "x"}])
            self.assertEqual(content, "hi")
            self.assertEqual(usage["input_tokens"], 10)
            doc = load_progress(Path(tmp))
            self.assertEqual(doc["counts"]["model_requests"], 1)
            self.assertEqual(doc["counts"]["tokens_in"], 10)
            self.assertEqual(doc["events"][0]["tool_calls"], ["spot_check"])

    def test_recording_adapter_records_errors_then_reraises(self):
        with tempfile.TemporaryDirectory() as tmp:
            prog = ReviewProgress(Path(tmp), run_id="r1")
            inner = MockAdapter([])
            wrapped = RecordingAdapter(inner, prog)
            with self.assertRaises(RuntimeError):
                wrapped.call([{"role": "user", "content": "x"}])
            doc = load_progress(Path(tmp))
            self.assertEqual(doc["counts"]["model_requests"], 1)
            self.assertIn("script exhausted", doc["events"][0]["error"])

    def test_recording_spot_check(self):
        with tempfile.TemporaryDirectory() as tmp:
            prog = ReviewProgress(Path(tmp), run_id="r1")
            calls = []

            def _fn(req):
                calls.append(req)
                return {"ok": True, "output": "some code"}

            wrapped = recording_spot_check(prog, _fn)
            req = {"anchor": "U-001", "kind": "rg", "path": "src/chat.ts",
                   "pattern": "foo"}
            self.assertEqual(wrapped(req), {"ok": True, "output": "some code"})
            self.assertEqual(calls, [req])
            doc = load_progress(Path(tmp))
            self.assertEqual(doc["counts"]["spot_checks"], 1)
            self.assertEqual(doc["events"][0]["anchor"], "U-001")
            raw = (Path(tmp) / PROGRESS_FILENAME).read_text(encoding="utf-8")
            self.assertNotIn("some code", raw)


# -- runner end-to-end (real pipeline, mock model) ------------------------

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
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "head")
    head = _git(repo, "rev-parse", "HEAD").stdout.strip()
    diff = _git(repo, "diff", base, head).stdout
    return repo, base, head, diff


class TestRunnerWritesProgress(unittest.TestCase):
    def test_full_pipeline_writes_progress_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo, base, head, diff_text = _make_repo_with_head(root)
            hunks = diffparse.parse_diff(diff_text).hunk_refs()
            self.assertTrue(hunks, "fixture diff must have hunks")
            first = hunks[0]
            verdicts = [{
                "id": f"V-{i + 1:03d}",
                "hunk_ref": {"file": h["file"], "hunk": h["hunk"],
                             "header": h["header"]},
                "report_item_refs": [], "verdict": "not_risk",
                "scope": "introduced",
                "reason": "mock judgement for progress test",
                "missing": None,
            } for i, h in enumerate(hunks)]
            script = [
                {"content": None,
                 "tool_calls": [{"name": "spot_check",
                                 "arguments": {
                                     "anchor": f"hunk:{first['file']}:{first['hunk']}",
                                     "kind": "read", "path": first["file"]}}]},
                {"content": json.dumps({"verdicts": verdicts}),
                 "tool_calls": [],
                 "usage": {"prompt_tokens": 100, "completion_tokens": 50}},
            ]
            diff_path = root / "mr.diff"
            diff_path.write_text(diff_text)
            out = root / "out"
            review, record = trigger.run_review(
                repo=repo, base=base, head=head, diff=diff_path,
                provider="testprov", model="m1", output_dir=out,
                engine=FactEngine(), reviewer=Reviewer(MockAdapter(script)),
                assembler=Assembler(), snapshot_fn=real_snapshot_fn)
            self.assertTrue((out / "review_progress.json").is_file())
            doc = load_progress(out)
            self.assertEqual(doc["status"], "completed")
            self.assertEqual(doc["counts"]["model_requests"], 2)
            self.assertEqual(doc["counts"]["spot_checks"], 1)
            types = [e["type"] for e in doc["events"]]
            self.assertIn("model_request", types)
            self.assertIn("spot_check", types)
            self.assertIn("stage", types)
            # Evidence was recorded from the real fact engine run.
            self.assertTrue(doc["evidence"]["stats"].get("total_items", 0) > 0)
            self.assertEqual(doc["verdict_counts"]["total"], len(hunks))
            rows = hunk_states(hunks, doc)
            self.assertEqual([r["status"] for r in rows],
                             ["judged"] * len(hunks))
            # The review.json verdicts and the progress verdicts agree.
            saved = json.loads((out / "review.json").read_text())
            self.assertEqual(
                [v["id"] for v in doc["verdicts"]],
                [v["id"] for v in saved["verdicts"]])


# -- serve endpoint --------------------------------------------------------

class TestProgressEndpoint(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.runs_root = Path(self._tmp.name) / "runs"
        reg = RunRegistry(self.runs_root)
        reg.create_run("run1", meta={"repo": "/x", "base_sha": "b" * 40,
                                     "head_sha": "h" * 40, "provider": "p",
                                     "model": "m", "output_dir": "/x/out"})
        reg.set_diff("run1", diffparse.parse_diff(SAMPLE))
        prog = ReviewProgress(self.runs_root / "run1", run_id="run1")
        prog.set_evidence(_sample_evidence())
        prog.record_model_request(1, 500, [], usage={"input_tokens": 10,
                                                     "output_tokens": 2})
        prog.set_final(_sample_review(), status="completed")
        reg.create_run("run2", meta={"repo": "/x", "base_sha": "b" * 40,
                                     "head_sha": "h" * 40})
        self.server = create_server(0, self.runs_root)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever,
                                       daemon=True)
        self.thread.start()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)

    def _request(self, method, path):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        conn.request(method, path)
        resp = conn.getresponse()
        raw = resp.read()
        conn.close()
        return resp.status, json.loads(raw.decode("utf-8"))

    def test_progress_endpoint(self):
        status, data = self._request("GET", "/api/runs/run1/progress")
        self.assertEqual(status, 200)
        self.assertTrue(data["available"])
        self.assertEqual(data["progress"]["status"], "completed")
        self.assertEqual(data["progress"]["counts"]["model_requests"], 1)
        self.assertEqual(len(data["hunks"]), 1)
        row = data["hunks"][0]
        self.assertEqual(row["status"], "judged")
        self.assertEqual(row["verdict"]["verdict"], "risk")
        self.assertEqual([i["id"] for i in row["evidence"]], ["R-001"])
        self.assertEqual(len(data["progress"]["evidence"]["global_items"]), 1)

    def test_progress_no_file(self):
        status, data = self._request("GET", "/api/runs/run2/progress")
        self.assertEqual(status, 200)
        self.assertFalse(data["available"])
        self.assertIsNone(data["progress"])
        self.assertEqual(data["hunks"], [])

    def test_progress_unknown_run(self):
        status, _data = self._request("GET", "/api/runs/nope/progress")
        self.assertEqual(status, 404)

    def test_progress_bad_run_id(self):
        status, _data = self._request("GET", "/api/runs/../progress")
        self.assertEqual(status, 400)


# -- UI smoke ---------------------------------------------------------------

class TestProgressUI(unittest.TestCase):
    def test_index_has_progress_section(self):
        text = UI_PATH.read_text(encoding="utf-8")
        self.assertIn("/progress", text)
        self.assertIn("证据与进展", text)
        self.assertIn("定点核查事件表示模型实际请求过核查", text)
        self.assertIn("最终结论在评审结束后显示", text)
        self.assertIn("renderGraph", text)
        self.assertIn("verdicts_so_far", text)
        self.assertIn("已判", text)
        self.assertIn("<canvas id=\"evidence-canvas\"", text)
        self.assertIn("getContext('2d')", text)


if __name__ == "__main__":
    unittest.main()
