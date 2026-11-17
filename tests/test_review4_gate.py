"""Tests for review4.gate + runner gate wiring (stdlib unittest)."""
import json
import os
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from review4 import diffparse, gate, report as report_mod, schemas, trigger
from review4.gate import GateRejected
from review4.model_adapter import MockAdapter
from review4.registry import RunRegistry
from review4.reviewer import Reviewer
from review4.runner import Runner
from review4.schemas import ModuleStat, ReportItem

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
@@ -10,2 +11,3 @@ export function sendMessage(msg: string) {
 export function clearHistory() {
+  store.clear();
   return;
 }
"""


def _make_report(head_sha="h" * 40):
    from review4 import ENGINE_VERSION
    item = ReportItem(id="R-001", module="ast_changes", kind="symbol_modified",
                      file="src/chat.ts", line=1, symbol="sendMessage",
                      summary="sendMessage modified", source="ts_ast.js",
                      confidence="confirmed", cost_tokens=40)
    return report_mod.build_report(
        [item], [], {"ast_changes": ModuleStat(status="done", ms=5, items=1)},
        {"snapshot_sha": head_sha, "diff_sha": "d" * 64, "base_sha": "b" * 40,
         "head_sha": head_sha, "engine_version": ENGINE_VERSION,
         "module_versions": {}, "generated_at": "2026-01-01T00:00:00+00:00",
         "partial": False})


def _make_bundle(diff_text=SAMPLE, reviewer=None, packet=None):
    reviewer = reviewer or Reviewer(MockAdapter([]))
    packet = packet or diffparse.parse_diff(diff_text)
    unit = gate.make_unit("unit-1", "full", packet.hunk_refs())
    return gate.build_prompt_bundle(
        reviewer=reviewer, diff_text=diff_text, report=_make_report(),
        mr_description="test MR", model_info={"provider": "p", "model": "m"},
        packet=packet, unit=unit)


class TestGateBundle(unittest.TestCase):
    def test_bundle_matches_real_prompt(self):
        bundle = _make_bundle()
        self.assertEqual(bundle["unit_id"], "unit-1")
        self.assertEqual(bundle["kind"], "full")
        self.assertEqual(bundle["model"], {"provider": "p", "model": "m"})
        self.assertEqual(bundle["prompt_source"], "reviewer")
        roles = [m["role"] for m in bundle["messages"]]
        self.assertEqual(roles, ["system", "user"])
        self.assertIn("你是 MR 代码评审员", bundle["messages"][0]["content"])
        self.assertIn("store.send(msg, { retry: true })",
                      bundle["messages"][1]["content"])
        self.assertIn("R-001", bundle["messages"][1]["content"])
        names = [p["name"] for p in bundle["parts"]]
        for expected in ("instructions", "mr_description", "diff",
                         "evidence", "unknown"):
            self.assertIn(expected, names)
        diff_part = next(p for p in bundle["parts"] if p["name"] == "diff")
        self.assertEqual(diff_part["chars"], len(SAMPLE))
        self.assertEqual(bundle["totals"]["chars"],
                         sum(len(m["content"]) for m in bundle["messages"]))
        self.assertEqual(len(bundle["hunks"]), 2)
        self.assertEqual(bundle["hunks"][0]["file"], "src/chat.ts")
        self.assertEqual(bundle["report"]["total_items"], 1)
        self.assertEqual(bundle["report"]["attached_items"], 1)
        self.assertEqual(bundle["secret_redactions"], 0)
        tools = [t["function"]["name"] for t in bundle["tools"]]
        self.assertEqual(tools, ["spot_check"])

    def test_bundle_fallback_without_build_prompt(self):
        reviewer = SimpleNamespace()  # no build_prompt, no adapter
        bundle = _make_bundle(reviewer=reviewer)
        self.assertEqual(bundle["prompt_source"], "fallback")
        self.assertIn("store.send(msg, { retry: true })",
                      bundle["messages"][1]["content"])

    def test_scrub_redacts_adapter_key_in_diff(self):
        reviewer = Reviewer(MockAdapter([]))
        reviewer.model_adapter = SimpleNamespace(
            config=SimpleNamespace(api_key="SECRETKEY-12345678"))
        leaked = SAMPLE.replace(
            "+import { retry } from './retry';",
            "+const k = 'SECRETKEY-12345678';")
        bundle = _make_bundle(diff_text=leaked, reviewer=reviewer)
        self.assertNotIn("SECRETKEY-12345678",
                         json.dumps(bundle, ensure_ascii=False))
        self.assertGreaterEqual(bundle["secret_redactions"], 1)

    def test_scrub_bundle_direct(self):
        bundle, n = gate.scrub_bundle({"a": "xx SECRETKEY-12345678 yy"},
                                      ["SECRETKEY-12345678"])
        self.assertEqual(n, 1)
        self.assertEqual(bundle["a"], "xx [REDACTED] yy")
        _, n = gate.scrub_bundle({"a": "clean"}, ["SECRETKEY-12345678"])
        self.assertEqual(n, 0)
        # Short secrets are ignored (no false positives on short strings).
        _, n = gate.scrub_bundle({"a": "ab"}, ["ab"])
        self.assertEqual(n, 0)


class TestGateFiles(unittest.TestCase):
    def test_write_and_read_gate_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            run_dir = Path(tmp) / "run1"
            bundle = _make_bundle()
            unit = gate.make_unit("unit-1", "full")
            gate_dir = gate.write_gate_files(run_dir, unit, bundle)
            self.assertTrue((gate_dir / "prompt_bundle.json").is_file())
            status = gate.read_gate_status(run_dir, "unit-1")
            self.assertEqual(status["status"], "waiting_approval")
            self.assertEqual(gate.read_prompt_bundle(run_dir, "unit-1")["unit_id"],
                             "unit-1")
            self.assertEqual(gate.waiting_units(run_dir), ["unit-1"])

    def test_decide_first_wins(self):
        with tempfile.TemporaryDirectory() as tmp:
            gate_dir = Path(tmp) / "g"
            first = gate.decide(gate_dir, "approved", by="tester")
            self.assertEqual(first["decision"], "approved")
            second = gate.decide(gate_dir, "rejected", by="tester")
            self.assertTrue(second.get("already"))
            self.assertEqual(second["decision"], "approved")
            self.assertEqual(gate.read_decision(gate_dir)["decision"], "approved")
            with self.assertRaises(ValueError):
                gate.decide(gate_dir, "maybe")

    def test_wait_for_decision_pre_written(self):
        with tempfile.TemporaryDirectory() as tmp:
            gate_dir = Path(tmp) / "g"
            gate.decide(gate_dir, "approved")
            got = gate.wait_for_decision(gate_dir, poll_interval=0.01)
            self.assertEqual(got["decision"], "approved")

    def test_wait_for_decision_thread_writes(self):
        with tempfile.TemporaryDirectory() as tmp:
            gate_dir = Path(tmp) / "g"
            gate_dir.mkdir()
            threading.Timer(0.15, lambda: gate.decide(gate_dir, "approved")).start()
            got = gate.wait_for_decision(gate_dir, poll_interval=0.05)
            self.assertEqual(got["decision"], "approved")

    def test_wait_for_decision_rejected_raises(self):
        with tempfile.TemporaryDirectory() as tmp:
            gate_dir = Path(tmp) / "g"
            gate.decide(gate_dir, "rejected", note="nope")
            with self.assertRaises(GateRejected):
                gate.wait_for_decision(gate_dir, poll_interval=0.01)

    def test_wait_ignores_malformed_decision(self):
        with tempfile.TemporaryDirectory() as tmp:
            gate_dir = Path(tmp) / "g"
            gate_dir.mkdir()
            (gate_dir / "decision.json").write_text("{not json", encoding="utf-8")
            threading.Timer(0.15, lambda: gate.decide(gate_dir, "approved")).start()
            got = gate.wait_for_decision(gate_dir, poll_interval=0.05)
            self.assertEqual(got["decision"], "approved")


# ---------------------------------------------------------------- runner wiring

class _FakeEngine:
    def retrieve(self, packet, snapshot):
        head = snapshot.get("snapshot_sha") if isinstance(snapshot, dict) \
            else snapshot.head_sha
        return _make_report(head)


class _FakeReviewer:
    """Wraps the real Reviewer for build_prompt; canned verdicts for review()."""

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


def _run_in_thread(runner, kwargs):
    box = {}

    def _target():
        try:
            box["result"] = runner.run(**kwargs)
        except BaseException as exc:  # noqa: BLE001 - re-raised in the test
            box["error"] = exc
    thread = threading.Thread(target=_target, daemon=True)
    thread.start()
    return thread, box


class TestRunnerGate(unittest.TestCase):
    def _wait_gate(self, runs_root, run_id, timeout=15.0):
        gate_dir = runs_root / run_id / "gate" / "unit-1"
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if (gate_dir / "status.json").is_file():
                return gate_dir
            time.sleep(0.05)
        raise AssertionError("gate files never appeared")

    def test_approved_gate_runs_reviewer(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            runs_root = root / "runs"
            out = root / "out"
            runner = Runner(_FakeEngine(), _FakeReviewer(), _FakeAssembler(),
                            snapshot_fn=_fake_snapshot, runs_dir=runs_root,
                            require_approval=True)
            thread, box = _run_in_thread(runner, {
                "repo": "/x", "base": "b" * 40, "head": "h" * 40,
                "diff_text": SAMPLE, "output_dir": out, "run_id": "gate-ok",
                "model_info": {"provider": "p", "model": "m"}})
            gate_dir = self._wait_gate(runs_root, "gate-ok")
            gate.decide(gate_dir, "approved", by="test")
            thread.join(timeout=20)
            self.assertFalse(thread.is_alive())
            self.assertNotIn("error", box)
            review, record = box["result"]
            self.assertIsNotNone(review)
            self.assertEqual(len(review["verdicts"]), 2)
            self.assertEqual([s["name"] for s in record["stages"]],
                             ["snapshot", "diff", "engine", "gate", "reviewer",
                              "assembler"])
            gate_stage = next(s for s in record["stages"] if s["name"] == "gate")
            self.assertEqual(gate_stage["status"], "completed")
            self.assertTrue((out / "review.json").is_file())
            reg = RunRegistry(runs_root)
            self.assertEqual(reg.read_status("gate-ok")["status"], "completed")

    def test_rejected_gate_ends_cleanly_without_review(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            runs_root = root / "runs"
            out = root / "out"
            runner = Runner(_FakeEngine(), _FakeReviewer(), _FakeAssembler(),
                            snapshot_fn=_fake_snapshot, runs_dir=runs_root,
                            require_approval=True)
            thread, box = _run_in_thread(runner, {
                "repo": "/x", "base": "b" * 40, "head": "h" * 40,
                "diff_text": SAMPLE, "output_dir": out, "run_id": "gate-no",
                "model_info": {"provider": "p", "model": "m"}})
            gate_dir = self._wait_gate(runs_root, "gate-no")
            gate.decide(gate_dir, "rejected", by="test", note="looks wrong")
            thread.join(timeout=20)
            self.assertFalse(thread.is_alive())
            self.assertNotIn("error", box)
            review, record = box["result"]
            self.assertIsNone(review)
            self.assertEqual(record["verification"]["gate"]["decision"], "rejected")
            self.assertTrue((out / "report.json").is_file())
            self.assertTrue((out / "run.json").is_file())
            self.assertFalse((out / "review.json").exists())
            reg = RunRegistry(runs_root)
            self.assertEqual(reg.read_status("gate-no")["status"], "rejected")
            self.assertEqual(
                reg.read_status("gate-no")["units"][0]["status"], "rejected")

    def test_trigger_parses_approval_flags(self):
        args = trigger.build_parser().parse_args([
            "run", "--repo", "r", "--base", "b", "--head", "h",
            "--provider", "p", "--model", "m", "--output-dir", "o",
            "--require-approval", "--runs-dir", "/tmp/x"])
        self.assertTrue(args.require_approval)
        self.assertEqual(args.runs_dir, "/tmp/x")
        args = trigger.build_parser().parse_args([
            "run", "--repo", "r", "--base", "b", "--head", "h",
            "--provider", "p", "--model", "m", "--output-dir", "o"])
        self.assertFalse(args.require_approval)
        self.assertIsNone(args.runs_dir)


if __name__ == "__main__":
    unittest.main()
