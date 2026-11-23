"""Tests for review4.trigger and review4.runner (stdlib unittest).

The trigger is tested with fake engine/reviewer/assembler (the real Phase
1/2 components do not exist yet) and the fixture repo; the runner is
tested directly with the same fakes for stage order, budget recording and
run.json writing. No model API is called.
"""
import hashlib
import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from review4 import ENGINE_VERSION, schemas, trigger
from review4.runner import Runner, RunnerBudget, RunnerTimeoutError

ROOT = Path(__file__).resolve().parents[1]
TINY_REPO = ROOT / "tests" / "fixtures" / "tiny_repo"

SAMPLE_DIFF = """diff --git a/src/chat.ts b/src/chat.ts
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

BASE = "a" * 40
HEAD = "b" * 40


def _report_item():
    return schemas.ReportItem(
        id="R-1", module="impact_graph", kind="caller", file="src/chat.ts",
        line=3, symbol="sendMessage", summary="sendMessage called by ChatScreen",
        source="codegraph callers sendMessage --json", confidence="confirmed")


def _verdict():
    return schemas.Verdict(
        id="V-1",
        hunk_ref=schemas.HunkRef(file="src/chat.ts", hunk=1, header="@@ -1,3 +1,4 @@"),
        report_item_refs=["R-1"], verdict="risk", scope="introduced",
        reason="retry default flips behaviour")


def fake_snapshot(repo, base, head, snapshot_dir):
    return {"repo": str(repo), "base_sha": base, "head_sha": head,
            "snapshot_sha": head, "snapshot_dir": str(snapshot_dir), "clean": True}


class FakeEngine:
    def __init__(self, items=()):
        self.calls = []
        self.items = list(items)

    def retrieve(self, packet, snapshot):
        self.calls.append({"packet_sha": packet.sha256, "snapshot": snapshot})
        header = {"snapshot_sha": snapshot["head_sha"], "diff_sha": packet.sha256,
                  "base_sha": snapshot["base_sha"], "head_sha": snapshot["head_sha"],
                  "engine_version": ENGINE_VERSION, "module_versions": {},
                  "generated_at": "2026-11-13T00:00:00+00:00", "partial": False}
        return schemas.ImpactReport(
            header=header, items=list(self.items),
            stats={"impact_graph": schemas.ModuleStat(
                status="done", ms=5, items=len(self.items))}).to_dict()


class FakeReviewer:
    def __init__(self, verdicts=(), stats=None, raw_outputs=()):
        self.calls = []
        self.verdicts = list(verdicts)
        self.raw_output_log = list(raw_outputs)
        self.stats = stats or {"model_requests": 1, "tokens_in": 100,
                               "tokens_out": 50, "duration_ms": 10,
                               "spot_checks_used": 0}

    def review(self, diff_text, report, mr_description):
        self.calls.append({"diff_text": diff_text,
                           "report_items": len(report.get("items", [])),
                           "mr_description": mr_description})
        header = {"snapshot_sha": report["header"]["head_sha"],
                  "diff_sha": report["header"]["diff_sha"],
                  "report_sha": "e" * 64, "partial": False}
        return schemas.Review(header=header, verdicts=list(self.verdicts),
                              stats=dict(self.stats)).to_dict()


class FakeAssembler:
    def __init__(self, actions=None, mutate=None):
        self.calls = []
        self.actions = actions if actions is not None else ["dedupe: 0 removed"]
        self.mutate = mutate

    def assemble(self, report, review):
        self.calls.append({"report_items": len(report.get("items", [])),
                           "verdicts": len(review.get("verdicts", []))})
        out = dict(review)
        if self.mutate:
            out = self.mutate(out)
        return out, list(self.actions)


def _make_git_repo(tmp):
    """Two-commit git repo; returns (repo, base, head). Requires git."""
    repo = Path(tmp) / "repo"
    repo.mkdir()

    def git(*args):
        subprocess.run(["git", "-C", str(repo), *args], check=True,
                       capture_output=True, text=True)

    git("init", "-q")
    git("config", "user.email", "test@example.com")
    git("config", "user.name", "Test")
    (repo / "a.txt").write_text("one\n")
    git("add", ".")
    git("commit", "-qm", "one")
    base = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"],
                          capture_output=True, text=True, check=True).stdout.strip()
    (repo / "a.txt").write_text("one\ntwo\n")
    git("add", ".")
    git("commit", "-qm", "two")
    head = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"],
                          capture_output=True, text=True, check=True).stdout.strip()
    return repo, base, head


GIT = shutil.which("git")


class TestRunner(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.out = Path(self.tmp.name) / "out"
        self.engine = FakeEngine(items=[_report_item()])
        self.reviewer = FakeReviewer(verdicts=[_verdict()])
        self.assembler = FakeAssembler()

    def tearDown(self):
        self.tmp.cleanup()

    def _run(self, **kwargs):
        runner = Runner(self.engine, self.reviewer, self.assembler,
                        snapshot_fn=fake_snapshot, **kwargs)
        return runner.run(repo=TINY_REPO, base=BASE, head=HEAD,
                          diff_text=SAMPLE_DIFF, output_dir=self.out)

    def test_stage_order_and_artifacts(self):
        review, record = self._run()
        for name in ("report.json", "review.json", "run.json"):
            self.assertTrue((self.out / name).is_file(), name)
        self.assertEqual([s["name"] for s in record["stages"]],
                         ["snapshot", "diff", "engine", "reviewer", "assembler"])
        self.assertTrue(all(s["status"] == "completed" for s in record["stages"]))
        self.assertEqual(len(self.engine.calls), 1)
        self.assertEqual(len(self.reviewer.calls), 1)
        self.assertEqual(len(self.assembler.calls), 1)
        # The engine saw the parsed diff (proves the diff reached the pipeline).
        self.assertEqual(self.engine.calls[0]["packet_sha"],
                         hashlib.sha256(SAMPLE_DIFF.encode()).hexdigest())
        self.assertEqual(review["verdicts"][0]["id"], "V-1")
        self.assertEqual(record["snapshot"]["snapshot_sha"], HEAD)
        self.assertEqual(record["fact_queries"],
                         [{"module": "impact_graph", "query": "impact_graph",
                           "rows": 1, "ms": 5}])
        self.assertEqual(record["verification"]["assembler_actions"],
                         ["dedupe: 0 removed"])
        self.assertEqual(record["verification"]["review_validation"], [])
        self.assertEqual(record["verification"]["budget"]["exceeded"], [])
        self.assertEqual(len(record["run_id"]), 16)

    def test_reviewer_raw_outputs_artifact_written(self):
        raw = [{"n": 1, "kind": "final", "tokens_out": 123,
                "chunk_hunks": ["src/chat.ts#1"],
                "matched_hunks": [], "filtered_hunks": ["src/chat.ts#9"],
                "missing_hunks": ["src/chat.ts#1"],
                "raw_content": "{\"verdicts\": []}"}]
        self.reviewer = FakeReviewer(verdicts=[_verdict()], raw_outputs=raw)
        _, record = self._run()
        saved = json.loads(
            (self.out / "reviewer_raw_outputs.json").read_text())
        self.assertEqual(saved, raw)
        self.assertEqual(record["verification"]["reviewer_raw_outputs"],
                         {"count": 1, "zero_match_chunks": 1})

    def test_diff_artifact_written(self):
        self._run()
        saved = json.loads((self.out / "diff.json").read_text())
        self.assertEqual(saved["sha256"],
                         hashlib.sha256(SAMPLE_DIFF.encode()).hexdigest())
        self.assertEqual(saved["dropped_test_files"], [])
        self.assertEqual(len(saved["files"]), 1)
        f0 = saved["files"][0]
        self.assertEqual(f0["file"], "src/chat.ts")
        self.assertEqual(len(f0["hunks"]), 2)
        self.assertTrue(f0["hunks"][0]["header"].startswith("@@ -1,3 +1,4 @@"))
        self.assertTrue(f0["hunks"][1]["header"].startswith("@@ -10,2 +11,3 @@"))
        kinds = [x["kind"] for x in f0["hunks"][0]["lines"]]
        self.assertIn("add", kinds)
        self.assertIn("del", kinds)

    def test_budget_exceeded_is_recorded_and_surfaced(self):
        # An explicit request cap still flags and surfaces; the
        # default budget has no request-count check (2026-11-16:
        # time-only budget), so 45 requests pass silently by default.
        self.reviewer.stats["model_requests"] = 45
        review, record = self._run(budget=RunnerBudget(max_model_requests=40))
        self.assertEqual(record["verification"]["budget"]["exceeded"],
                         ["model_requests 45 > 40"])
        self.assertTrue(any("budget exceeded: model_requests 45 > 40" in s
                            for s in review["limitations"]))
        _, record = self._run()
        self.assertEqual(record["verification"]["budget"]["exceeded"], [])

    def test_duration_timeout_aborts_before_reviewer(self):
        runner = Runner(self.engine, self.reviewer, self.assembler,
                        budget=RunnerBudget(max_duration_seconds=0),
                        snapshot_fn=fake_snapshot)
        with self.assertRaises(RunnerTimeoutError):
            runner.run(repo=TINY_REPO, base=BASE, head=HEAD,
                       diff_text=SAMPLE_DIFF, output_dir=self.out)
        self.assertEqual(len(self.reviewer.calls), 0)
        record = json.loads((self.out / "run.json").read_text())
        self.assertEqual([s["name"] for s in record["stages"]],
                         ["snapshot", "diff", "engine"])
        self.assertIn("RunnerTimeoutError", record["verification"]["error"])
        self.assertFalse((self.out / "review.json").exists())

    def test_invalid_report_fails_the_engine_stage(self):
        class BadEngine(FakeEngine):
            def retrieve(self, packet, snapshot):
                return {"protocol": "wrong", "header": {}, "items": []}

        runner = Runner(BadEngine(), self.reviewer, self.assembler,
                        snapshot_fn=fake_snapshot)
        with self.assertRaises(ValueError):
            runner.run(repo=TINY_REPO, base=BASE, head=HEAD,
                       diff_text=SAMPLE_DIFF, output_dir=self.out)
        record = json.loads((self.out / "run.json").read_text())
        self.assertEqual(record["stages"][-1]["name"], "engine")
        self.assertEqual(record["stages"][-1]["status"], "failed")

    def test_bad_citation_is_marked_partial(self):
        def mutate(review):
            review = dict(review)
            verdicts = [dict(v) for v in review["verdicts"]]
            verdicts[0]["report_item_refs"] = ["R-999"]
            review["verdicts"] = verdicts
            return review

        runner = Runner(self.engine, self.reviewer, FakeAssembler(mutate=mutate),
                        snapshot_fn=fake_snapshot)
        review, record = runner.run(
            repo=TINY_REPO, base=BASE, head=HEAD, diff_text=SAMPLE_DIFF,
            output_dir=self.out)
        self.assertTrue(any("R-999" in e
                            for e in record["verification"]["review_validation"]))
        self.assertTrue(review["header"]["partial"])
        self.assertTrue(any("review validation failed" in s
                            for s in review["limitations"]))

    def test_default_snapshot_rejects_non_git_repo(self):
        runner = Runner(self.engine, self.reviewer, self.assembler)
        with self.assertRaises(RuntimeError):
            runner.run(repo=TINY_REPO, base=BASE, head=HEAD,
                       diff_text=SAMPLE_DIFF, output_dir=self.out)
        record = json.loads((self.out / "run.json").read_text())
        self.assertEqual(record["stages"][-1]["name"], "snapshot")
        self.assertEqual(record["stages"][-1]["status"], "failed")

    @unittest.skipUnless(GIT, "git is required")
    def test_default_snapshot_with_real_git_repo(self):
        repo, base, head = _make_git_repo(self.tmp.name)

        class CheckingEngine(FakeEngine):
            def retrieve(self, packet, snapshot):
                # The snapshot dir only exists during the run; check it here.
                archived = Path(snapshot["snapshot_dir"]) / "a.txt"
                assert archived.is_file(), "snapshot archive missing a.txt"
                assert archived.read_text() == "one\ntwo\n"
                return super().retrieve(packet, snapshot)

        runner = Runner(CheckingEngine(items=[_report_item()]),
                        self.reviewer, self.assembler)
        review, record = runner.run(repo=repo, base=base, head=head,
                                    diff_text=SAMPLE_DIFF, output_dir=self.out)
        snapshot = record["snapshot"]
        self.assertEqual(snapshot["snapshot_sha"], head)
        self.assertTrue(snapshot["clean"])
        self.assertEqual(review["verdicts"][0]["id"], "V-1")


class TestTrigger(unittest.TestCase):
    def test_parser_full_args(self):
        args = trigger.build_parser().parse_args([
            "run", "--repo", "r", "--base", "b", "--head", "h",
            "--diff", "d.diff", "--mr-description", "desc.txt",
            "--provider", "p", "--model", "m",
            "--models-config", "mc.json", "--rules-dir", "rules",
            "--output-dir", "o"])
        self.assertEqual((args.command, args.repo, args.base, args.head,
                          args.diff, args.mr_description, args.provider,
                          args.model, args.models_config, args.rules_dir,
                          args.output_dir),
                         ("run", "r", "b", "h", "d.diff", "desc.txt",
                          "p", "m", "mc.json", "rules", "o"))

    def test_parser_defaults_and_missing_required(self):
        args = trigger.build_parser().parse_args([
            "run", "--repo", "r", "--base", "b", "--head", "h",
            "--provider", "p", "--model", "m", "--output-dir", "o"])
        self.assertIsNone(args.diff)
        self.assertIsNone(args.mr_description)
        self.assertIsNone(args.models_config)
        self.assertIsNone(args.rules_dir)
        with self.assertRaises(SystemExit):
            trigger.build_parser().parse_args(["run", "--repo", "r"])
        with self.assertRaises(SystemExit):
            trigger.build_parser().parse_args(["bogus"])

    def test_resolve_diff_passthrough(self):
        # tiny_repo is not a git repo: success here proves --diff never runs git.
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "mr.diff"
            path.write_text(SAMPLE_DIFF)
            self.assertEqual(trigger.resolve_diff(
                repo=TINY_REPO, base=BASE, head=HEAD, diff_file=path), SAMPLE_DIFF)

    @unittest.skipUnless(GIT, "git is required")
    def test_resolve_diff_git(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo, base, head = _make_git_repo(tmp)
            diff = trigger.resolve_diff(repo=repo, base=base, head=head)
            self.assertIn("diff --git a/a.txt b/a.txt", diff)
            self.assertIn("+two", diff)

    def test_run_review_with_fakes(self):
        with tempfile.TemporaryDirectory() as tmp:
            diff_path = Path(tmp) / "mr.diff"
            diff_path.write_text(SAMPLE_DIFF)
            desc_path = Path(tmp) / "desc.txt"
            desc_path.write_text("MR description here")
            out = Path(tmp) / "out"
            engine = FakeEngine(items=[_report_item()])
            reviewer = FakeReviewer(verdicts=[_verdict()])
            assembler = FakeAssembler()
            review, record = trigger.run_review(
                repo=TINY_REPO, base=BASE, head=HEAD, diff=diff_path,
                mr_description=desc_path, provider="p", model="m",
                output_dir=out, engine=engine, reviewer=reviewer,
                assembler=assembler, snapshot_fn=fake_snapshot)
            for name in ("report.json", "review.json", "run.json"):
                self.assertTrue((out / name).is_file(), name)
            # --diff passthrough end to end: the engine saw the file's diff,
            # and the reviewer got the same diff text.
            self.assertEqual(engine.calls[0]["packet_sha"],
                             hashlib.sha256(SAMPLE_DIFF.encode()).hexdigest())
            self.assertEqual(reviewer.calls[0]["diff_text"], SAMPLE_DIFF)
            self.assertEqual(reviewer.calls[0]["mr_description"],
                             "MR description here")
            self.assertEqual(record["verification"]["model"],
                             {"provider": "p", "model": "m"})
            self.assertEqual(review["verdicts"][0]["id"], "V-1")

    def test_run_review_without_models_config_raises(self):
        # No components injected and no models config: the real-component
        # build must fail with a clear message, not a bare traceback.
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(RuntimeError) as ctx:
                trigger.run_review(repo=TINY_REPO, base=BASE, head=HEAD,
                                   provider="p", model="m",
                                   output_dir=Path(tmp) / "out",
                                   models_config=str(Path(tmp) / "nope.json"))
            self.assertIn("models config", str(ctx.exception))

    def test_build_components_with_temp_config(self):
        # Wiring only: a literal-key temp models.json builds real
        # components without touching the network.
        with tempfile.TemporaryDirectory() as tmp:
            cfg = {"providers": {"testprov": {
                "baseUrl": "http://127.0.0.1:9/v1",
                "api": "openai-completions", "apiKey": "test-key",
                "models": [{"id": "m1"}]}}}
            path = Path(tmp) / "models.json"
            path.write_text(json.dumps(cfg))
            engine, reviewer, assembler, snapshot_fn = trigger.build_components(
                "testprov", "m1", models_config=str(path))
            from review4.assembler import Assembler
            from review4.fact_engine import FactEngine
            from review4.reviewer import Reviewer
            self.assertIsInstance(engine, FactEngine)
            self.assertIsInstance(reviewer, Reviewer)
            self.assertIsInstance(assembler, Assembler)
            self.assertTrue(callable(snapshot_fn))
            self.assertEqual(reviewer.model_adapter.config.model, "m1")

    def test_main_entry_point(self):
        proc = subprocess.run(
            [sys.executable, "-m", "review4.run", "--help"],
            cwd=str(ROOT), capture_output=True, text=True, timeout=60)
        self.assertEqual(proc.returncode, 0)
        self.assertIn("run", proc.stdout)


if __name__ == "__main__":
    unittest.main()
