"""Tests for the review-conclusion visualization (GET /api/runs/<id>/review
and review_counts in GET /api/runs). Fixture review.json only; no model
calls, no network."""
import http.client
import json
import sys
import tempfile
import threading
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from review4.registry import RunRegistry
from review4.serve import create_server

REVIEW_FIXTURE = {
    "header": {"snapshot_sha": "a" * 40, "diff_sha": "d" * 64,
               "report_sha": "r" * 64, "partial": False},
    "verdicts": [
        {"id": "V-001",
         "hunk_ref": {"file": "src/a.ts", "hunk": 1,
                      "header": "@@ -1,3 +1,4 @@", "page": 1},
         "report_item_refs": ["R-001"], "verdict": "risk",
         "scope": "introduced", "reason": "effect 会重复聚焦", "missing": None},
        {"id": "V-002",
         "hunk_ref": {"file": "src/a.ts", "hunk": 2,
                      "header": "@@ -10,3 +11,3 @@", "page": 1},
         "report_item_refs": [], "verdict": "not_risk",
         "scope": "introduced", "reason": "纯样式调整", "missing": None},
        {"id": "V-003",
         "hunk_ref": {"file": "src/b.ts", "hunk": 1,
                      "header": "@@ -5,2 +5,3 @@", "page": 1},
         "report_item_refs": ["R-002"], "verdict": "not_risk",
         "scope": "introduced", "reason": "无逻辑风险", "missing": None},
        {"id": "V-004",
         "hunk_ref": {"file": "src/c.ts", "hunk": 1,
                      "header": "@@ -1,1 +1,1 @@", "page": 1},
         "report_item_refs": [], "verdict": "undetermined",
         "scope": "introduced", "reason": "模型未对该 hunk 给出判断",
         "missing": "model error: timed out after 120s"},
    ],
    "limitations": ["model returned no verdict list",
                    "hunk src/c.ts:1 unjudged (model error: timed out after 120s)"],
    "stats": {"model_requests": 4, "tokens_in": 185268, "tokens_out": 684,
              "duration_ms": 666754, "spot_checks_used": 4},
    "protocol": "review-4-fact-engine",
    "protocol_version": "4.0.0",
}


class TestReviewConclusion(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.runs_root = Path(self._tmp.name) / "runs"
        reg = RunRegistry(self.runs_root)
        # run1: dashboard-created, review.json in the run dir.
        reg.create_run("run1", meta={"repo": "/x", "base_sha": "b" * 40,
                                     "head_sha": "h" * 40, "provider": "p",
                                     "model": "m",
                                     "output_dir": str(self.runs_root / "run1")})
        (self.runs_root / "run1" / "review.json").write_text(
            json.dumps(REVIEW_FIXTURE, ensure_ascii=False), encoding="utf-8")
        # run2: no review.json at all.
        reg.create_run("run2", meta={"repo": "/x", "base_sha": "b" * 40,
                                     "head_sha": "h" * 40})
        # run3: CLI-style run, review.json in --output-dir, not the run dir.
        cli_out = Path(self._tmp.name) / "cli-out"
        cli_out.mkdir()
        (cli_out / "review.json").write_text(
            json.dumps(REVIEW_FIXTURE, ensure_ascii=False), encoding="utf-8")
        reg.create_run("run3", meta={"repo": "/x", "base_sha": "b" * 40,
                                     "head_sha": "h" * 40,
                                     "output_dir": str(cli_out)})
        # run4: malformed review.json -> treated as no review.
        reg.create_run("run4", meta={"repo": "/x", "base_sha": "b" * 40,
                                     "head_sha": "h" * 40})
        (self.runs_root / "run4" / "review.json").write_text(
            "{not json", encoding="utf-8")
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

    def test_review_endpoint_with_conclusion(self):
        status, data = self._request("GET", "/api/runs/run1/review")
        self.assertEqual(status, 200)
        self.assertTrue(data["available"])
        self.assertEqual(data["counts"], {"risk": 1, "not_risk": 2,
                                          "undetermined": 1, "total": 4})
        self.assertEqual(data["limitations"], REVIEW_FIXTURE["limitations"])
        self.assertEqual(data["stats"]["model_requests"], 4)
        self.assertEqual(data["stats"]["spot_checks_used"], 4)
        self.assertEqual(len(data["verdicts"]), 4)
        risk = next(v for v in data["verdicts"] if v["id"] == "V-001")
        self.assertEqual(risk["verdict"], "risk")
        self.assertEqual(risk["file"], "src/a.ts")
        self.assertEqual(risk["hunk"], 1)
        self.assertEqual(risk["header"], "@@ -1,3 +1,4 @@")
        self.assertEqual(risk["reason"], "effect 会重复聚焦")
        self.assertEqual(risk["report_item_refs"], ["R-001"])
        und = next(v for v in data["verdicts"] if v["id"] == "V-004")
        self.assertEqual(und["verdict"], "undetermined")
        self.assertIn("timed out", und["missing"])

    def test_review_endpoint_no_review_json(self):
        status, data = self._request("GET", "/api/runs/run2/review")
        self.assertEqual(status, 200)
        self.assertFalse(data["available"])
        self.assertEqual(data["counts"], {"risk": 0, "not_risk": 0,
                                          "undetermined": 0, "total": 0})
        self.assertEqual(data["verdicts"], [])
        self.assertEqual(data["limitations"], [])

    def test_review_endpoint_malformed_review_json(self):
        status, data = self._request("GET", "/api/runs/run4/review")
        self.assertEqual(status, 200)
        self.assertFalse(data["available"])
        self.assertEqual(data["counts"]["total"], 0)

    def test_review_endpoint_cli_output_dir_fallback(self):
        status, data = self._request("GET", "/api/runs/run3/review")
        self.assertEqual(status, 200)
        self.assertTrue(data["available"])
        self.assertEqual(data["counts"]["total"], 4)
        self.assertEqual(data["counts"]["risk"], 1)

    def test_list_includes_review_counts(self):
        status, data = self._request("GET", "/api/runs")
        self.assertEqual(status, 200)
        by_id = {r["run_id"]: r for r in data["runs"]}
        self.assertEqual(by_id["run1"]["review_counts"],
                         {"risk": 1, "not_risk": 2, "undetermined": 1, "total": 4})
        self.assertEqual(by_id["run3"]["review_counts"]["total"], 4)
        self.assertIsNone(by_id["run2"]["review_counts"])
        self.assertIsNone(by_id["run4"]["review_counts"])

    def test_review_unknown_run_and_bad_id(self):
        status, _ = self._request("GET", "/api/runs/nope/review")
        self.assertEqual(status, 404)
        status, _ = self._request("GET", "/api/runs/../review")
        self.assertEqual(status, 400)

    def test_index_serves_review_section(self):
        status, body = self._request("GET", "/")
        self.assertEqual(status, 200)
        text = body.decode("utf-8")
        self.assertIn("AI 评审结论", text)
        self.assertIn("<th>结论</th>", text)
        self.assertIn("未判定", text)


if __name__ == "__main__":
    unittest.main()
