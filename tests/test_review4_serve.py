"""Tests for review4.serve (stdlib unittest + in-thread HTTP server)."""
import http.client
import json
import sys
import tempfile
import threading
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from review4 import diffparse, gate, report as report_mod
from review4.model_adapter import MockAdapter
from review4.registry import RunRegistry
from review4.reviewer import Reviewer
from review4.schemas import ModuleStat, ReportItem
from review4.serve import create_server, summarize_review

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


def _make_bundle():
    from review4 import ENGINE_VERSION
    item = ReportItem(id="R-001", module="ast_changes", kind="symbol_modified",
                      file="src/chat.ts", line=1, symbol="sendMessage",
                      summary="sendMessage modified", source="ts_ast.js",
                      confidence="confirmed", cost_tokens=40)
    rep = report_mod.build_report(
        [item], [], {"ast_changes": ModuleStat(status="done", ms=5, items=1)},
        {"snapshot_sha": "h" * 40, "diff_sha": "d" * 64, "base_sha": "b" * 40,
         "head_sha": "h" * 40, "engine_version": ENGINE_VERSION,
         "module_versions": {}, "generated_at": "2026-01-01T00:00:00+00:00",
         "partial": False})
    packet = diffparse.parse_diff(SAMPLE)
    unit = gate.make_unit("unit-1", "full", packet.hunk_refs())
    return gate.build_prompt_bundle(
        reviewer=Reviewer(MockAdapter([])), diff_text=SAMPLE, report=rep,
        mr_description="test MR", model_info={"provider": "p", "model": "m"},
        packet=packet, unit=unit)


class TestServe(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.runs_root = Path(self._tmp.name) / "runs"
        reg = RunRegistry(self.runs_root)
        reg.create_run("run1", meta={"repo": "/x", "base_sha": "b" * 40,
                                     "head_sha": "h" * 40, "provider": "p",
                                     "model": "m", "output_dir": "/x/out"})
        reg.set_diff("run1", diffparse.parse_diff(SAMPLE))
        gate.write_gate_files(self.runs_root / "run1",
                              gate.make_unit("unit-1", "full"),
                              _make_bundle())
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

    # -- helpers ----------------------------------------------------------

    def _request(self, method, path, body=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        headers = {}
        payload = None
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

    # -- tests --------------------------------------------------------------

    def test_index_serves_ui(self):
        status, body = self._request("GET", "/")
        self.assertEqual(status, 200)
        text = body.decode("utf-8")
        self.assertIn("Review Studio · 评审管理", text)
        self.assertNotIn("http://", text)  # no external URLs (offline UI)

    def test_npm_install_log_is_available_and_log_kind_is_restricted(self):
        (self.runs_root / 'run1' / 'npm-ci.log').write_text('install output\n')
        status, data = self._request('GET', '/api/runs/run1/log?kind=npm')
        self.assertEqual(status, 200)
        self.assertEqual(data['lines'], ['install output'])
        self.assertEqual(self._request('GET', '/api/runs/run1/log?kind=other')[0], 400)

    def test_list_runs(self):
        status, data = self._request("GET", "/api/runs")
        self.assertEqual(status, 200)
        ids = [r["run_id"] for r in data["runs"]]
        self.assertIn("run1", ids)
        self.assertIn("run2", ids)

    def test_run_detail(self):
        status, data = self._request("GET", "/api/runs/run1")
        self.assertEqual(status, 200)
        self.assertEqual(data["run_id"], "run1")
        self.assertEqual(len(data["hunks"]), 1)
        self.assertEqual(len(data["units"]), 1)
        self.assertIn("unit-1", data["gates"])
        self.assertEqual(data["gates"]["unit-1"]["status"], "waiting_approval")

    def test_gate_bundle(self):
        status, data = self._request("GET", "/api/runs/run1/gate")
        self.assertEqual(status, 200)
        self.assertEqual(data["unit_id"], "unit-1")
        self.assertEqual(data["status"], "waiting_approval")
        bundle = data["bundle"]
        self.assertEqual(bundle["model"], {"provider": "p", "model": "m"})
        self.assertTrue(any(m["role"] == "system" for m in bundle["messages"]))
        self.assertEqual(len(bundle["hunks"]), 1)

    def test_approve_writes_decision(self):
        status, data = self._request("POST", "/api/runs/run1/gate/approve",
                                     {"note": "looks fine"})
        self.assertEqual(status, 200)
        self.assertTrue(data["ok"])
        self.assertEqual(data["decision"]["decision"], "approved")
        decision = gate.read_decision(self.runs_root / "run1" / "gate" / "unit-1")
        self.assertEqual(decision["decision"], "approved")
        self.assertEqual(decision["note"], "looks fine")
        # Second approve: first decision wins, reported as already.
        status, data = self._request("POST", "/api/runs/run1/gate/approve")
        self.assertEqual(status, 200)
        self.assertTrue(data["decision"].get("already"))

    def test_reject_flow(self):
        status, data = self._request("POST", "/api/runs/run1/gate/reject")
        self.assertEqual(status, 200)
        decision = gate.read_decision(self.runs_root / "run1" / "gate" / "unit-1")
        self.assertEqual(decision["decision"], "rejected")

    def test_decide_without_gate_conflicts(self):
        status, data = self._request("POST", "/api/runs/run2/gate/approve")
        self.assertEqual(status, 409)
        status, _ = self._request("GET", "/api/runs/run2/gate")
        self.assertEqual(status, 404)

    def test_unknown_run_and_bad_id(self):
        status, _ = self._request("GET", "/api/runs/nope")
        self.assertEqual(status, 404)
        status, _ = self._request("GET", "/api/runs/..")
        self.assertEqual(status, 400)
        status, _ = self._request("GET", "/api/nope")
        self.assertEqual(status, 404)


class TestSummarizeReview(unittest.TestCase):
    def test_verdict_items_carry_issue(self):
        doc = {"verdicts": [
            {"id": "V-001",
             "hunk_ref": {"file": "src/chat.ts", "hunk": 1,
                          "header": "@@ -1,3 +1,4 @@"},
             "verdict": "risk", "scope": "introduced",
             "reason": "token mismatch", "issue": "token 不匹配",
             "missing": None, "report_item_refs": ["R-001"]},
            {"id": "V-002",
             "hunk_ref": {"file": "src/chat.ts", "hunk": 1,
                          "header": "@@ -1,3 +1,4 @@"},
             "verdict": "risk", "scope": "introduced",
             "reason": "container recreated", "missing": None,
             "report_item_refs": ["R-002"]},
        ]}
        out = summarize_review(doc)
        self.assertEqual(out["counts"], {"risk": 2, "not_risk": 0,
                                         "undetermined": 0, "total": 2})
        self.assertEqual(out["verdicts"][0]["issue"], "token 不匹配")
        # Legacy verdicts without an issue still summarize (empty label).
        self.assertEqual(out["verdicts"][1]["issue"], "")


if __name__ == "__main__":
    unittest.main()
