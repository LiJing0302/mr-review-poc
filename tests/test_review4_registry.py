"""Tests for review4.registry (stdlib unittest)."""
import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from review4 import diffparse
from review4.registry import RunRegistry, default_runs_root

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


class TestRegistry(unittest.TestCase):
    def test_default_root_env_override(self):
        with tempfile.TemporaryDirectory() as tmp:
            prev = os.environ.get("REVIEW4_RUNS_DIR")
            os.environ["REVIEW4_RUNS_DIR"] = str(Path(tmp) / "custom-runs")
            try:
                root = default_runs_root()
            finally:
                if prev is None:
                    os.environ.pop("REVIEW4_RUNS_DIR", None)
                else:
                    os.environ["REVIEW4_RUNS_DIR"] = prev
            self.assertEqual(root, Path(tmp) / "custom-runs")
            self.assertTrue(root.is_dir())

    def test_create_run_writes_initial_status(self):
        with tempfile.TemporaryDirectory() as tmp:
            reg = RunRegistry(Path(tmp) / "runs")
            run_dir = reg.create_run("abc123", meta={
                "repo": "/x/repo", "base_sha": "b" * 40, "head_sha": "h" * 40,
                "provider": "p", "model": "m", "output_dir": "/x/out"})
            self.assertTrue((run_dir / "status.json").is_file())
            status = reg.read_status("abc123")
            self.assertEqual(status["status"], "running")
            self.assertEqual(status["repo"], "/x/repo")
            self.assertEqual(status["provider"], "p")
            self.assertEqual(status["stages"], [])
            self.assertIsNone(status["ended_at"])

    def test_create_run_merges_into_precreated_starting(self):
        with tempfile.TemporaryDirectory() as tmp:
            reg = RunRegistry(Path(tmp) / "runs")
            reg.create_run("r1", status="starting",
                           extra={"require_approval": True,
                                  "created_via": "dashboard",
                                  "merge_sha": "m" * 40})
            reg.set_stage("r1", "snapshot", "completed", ms=10)
            # The runner's own create_run must not clobber the live record.
            reg.create_run("r1", meta={"repo": "/x", "base_sha": "b" * 40,
                                       "head_sha": "h" * 40,
                                       "provider": "p", "model": "m",
                                       "output_dir": "/x/out"},
                           extra={"require_approval": True})
            status = reg.read_status("r1")
            self.assertEqual(status["status"], "starting")
            self.assertEqual(status["stages"],
                             [{"name": "snapshot", "status": "completed",
                               "ms": 10}])
            self.assertEqual(status["repo"], "/x")
            self.assertTrue(status["require_approval"])
            self.assertEqual(status["created_via"], "dashboard")
            self.assertEqual(status["merge_sha"], "m" * 40)

    def test_create_run_rejects_unknown_status(self):
        with tempfile.TemporaryDirectory() as tmp:
            reg = RunRegistry(Path(tmp) / "runs")
            with self.assertRaises(ValueError):
                reg.create_run("r1", status="nope")

    def test_stage_upsert_and_current_stage(self):
        with tempfile.TemporaryDirectory() as tmp:
            reg = RunRegistry(Path(tmp) / "runs")
            reg.create_run("r1")
            reg.set_stage("r1", "engine", "running")
            status = reg.read_status("r1")
            self.assertEqual(status["current_stage"], "engine")
            self.assertEqual(status["stages"],
                             [{"name": "engine", "status": "running"}])
            reg.set_stage("r1", "engine", "completed", ms=123)
            status = reg.read_status("r1")
            self.assertEqual(status["stages"],
                             [{"name": "engine", "status": "completed", "ms": 123}])
            reg.set_stage("r1", "engine", "failed", ms=150, error="boom")
            status = reg.read_status("r1")
            self.assertEqual(status["stages"][0]["status"], "failed")
            self.assertEqual(status["stages"][0]["error"], "boom")

    def test_status_transitions_set_ended_at(self):
        with tempfile.TemporaryDirectory() as tmp:
            reg = RunRegistry(Path(tmp) / "runs")
            reg.create_run("r1")
            reg.set_status("r1", "waiting_approval")
            self.assertEqual(reg.read_status("r1")["status"], "waiting_approval")
            self.assertIsNone(reg.read_status("r1")["ended_at"])
            reg.set_status("r1", "completed")
            status = reg.read_status("r1")
            self.assertEqual(status["status"], "completed")
            self.assertIsNotNone(status["ended_at"])
            with self.assertRaises(ValueError):
                reg.set_status("r1", "nope")

    def test_set_diff_records_hunks_and_default_unit(self):
        with tempfile.TemporaryDirectory() as tmp:
            reg = RunRegistry(Path(tmp) / "runs")
            reg.create_run("r1")
            packet = diffparse.parse_diff(SAMPLE)
            reg.set_diff("r1", packet)
            status = reg.read_status("r1")
            self.assertEqual(status["diff"]["hunks"], 2)
            self.assertEqual(status["diff"]["files"], 1)
            self.assertEqual(status["diff"]["added"], 3)
            self.assertEqual(status["diff"]["removed"], 1)
            self.assertEqual(len(status["hunks"]), 2)
            first = status["hunks"][0]
            self.assertEqual(first["file"], "src/chat.ts")
            self.assertEqual(first["hunk"], 1)
            self.assertEqual(first["added"], 2)
            self.assertEqual(first["removed"], 1)
            self.assertGreater(first["chars"], 0)
            # Default review unit: unit-1, kind full, covering all hunks.
            self.assertEqual(len(status["units"]), 1)
            unit = status["units"][0]
            self.assertEqual(unit["unit_id"], "unit-1")
            self.assertEqual(unit["kind"], "full")
            self.assertEqual(unit["status"], "pending")
            self.assertEqual(unit["hunks"], [{"file": "src/chat.ts", "hunk": 1},
                                             {"file": "src/chat.ts", "hunk": 2}])

    def test_set_unit_status(self):
        with tempfile.TemporaryDirectory() as tmp:
            reg = RunRegistry(Path(tmp) / "runs")
            reg.create_run("r1")
            reg.set_diff("r1", diffparse.parse_diff(SAMPLE))
            reg.set_unit_status("r1", "unit-1", "waiting_approval")
            unit = reg.read_status("r1")["units"][0]
            self.assertEqual(unit["status"], "waiting_approval")
            with self.assertRaises(ValueError):
                reg.set_unit_status("r1", "unit-1", "nope")

    def test_list_runs_newest_first_and_unknown(self):
        with tempfile.TemporaryDirectory() as tmp:
            reg = RunRegistry(Path(tmp) / "runs")
            reg.create_run("older")
            reg.create_run("newer")
            runs = reg.list_runs()
            self.assertEqual([r["run_id"] for r in runs], ["newer", "older"])
            self.assertIsNone(reg.read_status("missing"))
            (reg.runs_root / "nodata").mkdir()
            self.assertEqual(len(reg.list_runs()), 2)

    def test_invalid_run_id_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            reg = RunRegistry(Path(tmp) / "runs")
            for bad in ("../escape", "a/b", "", "..", "with space"):
                with self.assertRaises(ValueError, msg=bad):
                    reg.run_dir(bad)

    def test_hunk_summaries_sizes(self):
        packet = diffparse.parse_diff(SAMPLE)
        summaries = diffparse.hunk_summaries(packet)
        self.assertEqual(len(summaries), 2)
        # chars = header line + one marker + one newline per line.
        h1 = packet.files[0].hunks[0]
        expect = len(h1.header) + 1 + sum(len(l.text) + 2 for l in h1.lines)
        self.assertEqual(summaries[0]["chars"], expect)


if __name__ == "__main__":
    unittest.main()
