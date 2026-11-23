"""End-to-end integration test for review-4 (stdlib unittest).

Runs the real pipeline on the tiny_repo fixture: real snapshot
(worktree), real FactEngine (AST + tsc + CodeGraph + test mapping +
rules + unknown scan), Reviewer driven by a MockAdapter (no network),
real Assembler, via trigger.run_review. Asserts the three artifacts
exist and validate, stages run in order, and the reviewer wiring
(get_report_page + spot_check against the snapshot) actually worked.
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from review4 import schemas, trigger
from review4.assembler import Assembler
from review4.diffparse import parse_diff
from review4.fact_engine import FactEngine
from review4.model_adapter import MockAdapter
from review4.reviewer import Reviewer
from review4.runner import real_snapshot_fn, run_spot_check

FIXTURE = Path(__file__).resolve().parent / "fixtures" / "tiny_repo"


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
    """Temp repo with base + head commits; returns (repo, base, head, diff)."""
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
    nav = repo / "src" / "nav.ts"
    ntext = nav.read_text(encoding="utf-8")
    ntext = ntext.replace('  navigate("Chat" + tab);',
                          '  navigate("Chat" + tab + "!");\n'
                          '  callNative("OpenChat", { tab });')
    nav.write_text(ntext, encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "head")
    head = _git(repo, "rev-parse", "HEAD").stdout.strip()
    diff = _git(repo, "diff", base, head).stdout
    return repo, base, head, diff


class TestEndToEndMockModel(unittest.TestCase):
    def test_full_pipeline_with_mock_model(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo, base, head, diff_text = _make_repo_with_head(root)
            packet = parse_diff(diff_text)
            hunks = packet.hunk_refs()
            self.assertTrue(hunks, "fixture diff must have hunks")
            first = hunks[0]
            verdicts = [{
                "id": f"V-{i + 1:03d}",
                "hunk_ref": {"file": h["file"], "hunk": h["hunk"],
                             "header": h["header"]},
                "report_item_refs": [],
                "verdict": "not_risk", "scope": "introduced",
                "reason": "mock judgement for integration test",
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
            prev_tmpdir = os.environ.get("TMPDIR")
            review, record = trigger.run_review(
                repo=repo, base=base, head=head, diff=diff_path,
                provider="testprov", model="m1", output_dir=out,
                engine=FactEngine(), reviewer=Reviewer(MockAdapter(script)),
                assembler=Assembler(), snapshot_fn=real_snapshot_fn)
            for name in ("report.json", "review.json", "run.json"):
                self.assertTrue((out / name).is_file(), name)
            report = json.loads((out / "report.json").read_text())
            self.assertEqual(schemas.validate_report(report), [])
            self.assertEqual(schemas.validate_review(review, report), [])
            self.assertEqual([s["name"] for s in record["stages"]],
                             # trigger passes install_dependencies=True, so the
                             # dependencies stage runs (skipped: no lockfile).
                             ["snapshot", "dependencies", "diff", "engine",
                              "reviewer", "assembler"])
            self.assertTrue(all(s["status"] == "completed"
                                for s in record["stages"]))
            self.assertEqual(record["snapshot"]["snapshot_sha"], head)
            # Rules module ran as part of the fact engine.
            self.assertIn("rules", report["stats"])
            self.assertEqual(report["stats"]["rules"]["status"], "done")
            modules = {e["module"] for e in record["fact_queries"]}
            self.assertIn("rules", modules)
            # Reviewer wiring worked: a spot check against the snapshot.
            self.assertEqual(len(record["model_requests"]), 2)
            self.assertEqual(len(record["spot_checks"]), 1)
            self.assertTrue(record["spot_checks"][0]["ok"])
            self.assertIn(first["file"], record["spot_checks"][0]["path"])
            # Every hunk got at least one verdict (one per issue).
            covered = {(v["hunk_ref"]["file"], v["hunk_ref"]["hunk"])
                       for v in review["verdicts"]}
            self.assertEqual(covered, {(h["file"], h["hunk"]) for h in hunks})
            self.assertEqual(record["verification"]["budget"]["exceeded"], [])
            # Scratch: snapshot lives on the big-disk scratch root, not
            # /tmp, the run recorded it, and TMPDIR was restored.
            from review4.scratch import scratch_root as _scratch_root
            self.assertTrue(record["snapshot"]["snapshot_dir"].startswith(
                str(_scratch_root())))
            self.assertEqual(record["verification"]["scratch"]["dir"],
                             str(_scratch_root()))
            self.assertEqual(os.environ.get("TMPDIR"), prev_tmpdir)
            # The worktree snapshot was cleaned up (no lingering registration).
            proc = subprocess.run(["git", "-C", str(repo), "worktree", "list"],
                                  capture_output=True, text=True, check=True)
            self.assertEqual(len(proc.stdout.strip().splitlines()), 1)

    def test_spot_check_exists(self):
        # 2026-11-23 !5397 误报：模型用 rg 搜文件名判断图片不存在。
        # exists 是程序可查的事实，返回 true/false 都算 ok。
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "img.png").write_bytes(b"\x89PNG")
            result = run_spot_check(tmp, {"kind": "exists", "path": "img.png"})
            self.assertTrue(result["ok"])
            self.assertIn("exists: true", result["output"])
            result = run_spot_check(tmp, {"kind": "exists", "path": "nope.png"})
            self.assertTrue(result["ok"])
            self.assertIn("exists: false", result["output"])
            result = run_spot_check(tmp, {"kind": "exists", "path": "../x"})
            self.assertFalse(result["ok"])
            result = run_spot_check(tmp, {"kind": "exists"})
            self.assertFalse(result["ok"])

    def test_spot_check_refuses_path_escape(self):
        with tempfile.TemporaryDirectory() as tmp:
            result = run_spot_check(tmp, {"kind": "read", "path": "../escape.txt"})
            self.assertFalse(result["ok"])
            self.assertIn("escapes", result["error"])
            result = run_spot_check(tmp, {"kind": "rg", "pattern": "x",
                                          "path": ".."})
            self.assertFalse(result["ok"])

    def test_spot_check_report_anchor_read(self):
        with tempfile.TemporaryDirectory() as tmp:
            lines = [f"line {i} content" for i in range(1, 61)]
            lines[29] = "line 30 NEEDLE here"
            (Path(tmp) / "a.ts").write_text("\n".join(lines))
            items = {"R-001": {"id": "R-001", "file": "a.ts", "line": 30}}
            result = run_spot_check(tmp, {"anchor": "R-001", "kind": "read"},
                                    items)
            self.assertTrue(result["ok"])
            # Default window: item line +-25 -> lines 5..55.
            self.assertIn("line 30 NEEDLE here", result["output"])
            self.assertIn("line 5 content", result["output"])
            self.assertIn("line 55 content", result["output"])
            self.assertNotIn("line 56 content", result["output"])
            self.assertNotIn("line 4 content", result["output"])

    def test_spot_check_report_anchor_rg_scoped_to_item_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "a.ts").write_text("needle in a\n")
            (Path(tmp) / "b.ts").write_text("needle in b\n")
            items = {"R-001": {"id": "R-001", "file": "a.ts", "line": 1}}
            result = run_spot_check(tmp, {"anchor": "R-001", "kind": "rg",
                                          "pattern": "needle"}, items)
            self.assertTrue(result["ok"])
            # rg with a single-file scope prints "line:match" (no file
            # prefix): the a.ts match is there, the b.ts one is not.
            self.assertIn("needle in a", result["output"])
            self.assertNotIn("needle in b", result["output"])

    def test_spot_check_report_anchor_no_location(self):
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "a.ts").write_text("x\n")
            items = {"R-001": {"id": "R-001"}}
            result = run_spot_check(tmp, {"anchor": "R-001", "kind": "read"},
                                    items)
            self.assertFalse(result["ok"])
            self.assertIn("file", result["error"])
            items = {"R-001": {"id": "R-001", "file": "a.ts"}}
            result = run_spot_check(tmp, {"anchor": "R-001", "kind": "read"},
                                    items)
            self.assertFalse(result["ok"])
            self.assertIn("line", result["error"])
            # rg only needs the file, not a line.
            result = run_spot_check(tmp, {"anchor": "R-001", "kind": "rg",
                                          "pattern": "x"}, items)
            self.assertTrue(result["ok"])

    def test_spot_check_report_anchor_unknown(self):
        with tempfile.TemporaryDirectory() as tmp:
            result = run_spot_check(tmp, {"anchor": "R-999", "kind": "read"},
                                    {"R-001": {"id": "R-001", "file": "a.ts",
                                               "line": 1}})
            self.assertFalse(result["ok"])
            self.assertIn("unknown report item", result["error"])
            # No items map at all: same clean error.
            result = run_spot_check(tmp, {"anchor": "R-001", "kind": "read"})
            self.assertFalse(result["ok"])
            self.assertIn("unknown report item", result["error"])


if __name__ == "__main__":
    unittest.main()
