"""Unit tests for repo/tarball reuse in benchmark/qodo/run_one_pr.py.

2026-11-14 user decision: keep both the base tarball and the built repo
after a run, so a re-run reuses them instead of re-downloading the 257MB
tarball. Reuse must be validated: the old check (``.git`` exists +
rev-parse works) accepted a half-built repo (killed between ``git apply``
and the head commit), and the reuse branch would then read HEAD~1/HEAD
as base/head and review the wrong SHAs.
"""
import importlib.util
import subprocess
import tempfile
import unittest
from pathlib import Path

IMPL = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location(
    "run_one_pr", IMPL / "benchmark" / "qodo" / "run_one_pr.py")
run_one_pr = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(run_one_pr)

BASE = "a" * 40
HEAD = "b" * 40


def _git(repo, *args):
    subprocess.run(["git", "-C", str(repo), *args], check=True,
                   capture_output=True, text=True)


def _build_repo(path, with_head=True, dirty=False, untracked=False):
    """Tiny git repo with commits literally named 'base <BASE>' / 'head <HEAD>'."""
    path.mkdir(parents=True, exist_ok=True)
    _git(path, "init", "-q")
    _git(path, "config", "user.email", "test@example.com")
    _git(path, "config", "user.name", "test")
    (path / "a.txt").write_text("one\n")
    _git(path, "add", "-A")
    _git(path, "commit", "-qm", f"base {BASE}")
    if with_head:
        (path / "a.txt").write_text("one\ntwo\n")
        _git(path, "add", "-A")
        _git(path, "commit", "-qm", f"head {HEAD}")
    if dirty:
        (path / "a.txt").write_text("modified\n")
    if untracked:
        (path / "node_modules").symlink_to("/nonexistent", target_is_directory=True)


class RepoReuseTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.work = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_fully_built(self):
        repo = self.work / "repo"
        _build_repo(repo)
        self.assertTrue(run_one_pr._repo_fully_built(repo, BASE, HEAD))

    def test_missing_head_commit(self):
        repo = self.work / "repo"
        _build_repo(repo, with_head=False)
        self.assertFalse(run_one_pr._repo_fully_built(repo, BASE, HEAD))

    def test_dirty_tracked_file(self):
        repo = self.work / "repo"
        _build_repo(repo, dirty=True)
        self.assertFalse(run_one_pr._repo_fully_built(repo, BASE, HEAD))

    def test_untracked_symlink_ignored(self):
        repo = self.work / "repo"
        _build_repo(repo, untracked=True)
        self.assertTrue(run_one_pr._repo_fully_built(repo, BASE, HEAD))

    def test_wrong_shas(self):
        repo = self.work / "repo"
        _build_repo(repo)
        self.assertFalse(run_one_pr._repo_fully_built(repo, "c" * 40, HEAD))

    def test_missing_repo(self):
        self.assertFalse(
            run_one_pr._repo_fully_built(self.work / "nope", BASE, HEAD))

    def test_cleanup_temp_keeps_repo_and_tarball(self):
        (self.work / "repo").mkdir()
        (self.work / "base.tar.gz").write_bytes(b"fake")
        (self.work / "base.tar.gz.part").write_bytes(b"fake")
        (self.work / "extract").mkdir()
        run_one_pr.cleanup_temp(self.work)
        self.assertTrue((self.work / "repo").exists())
        self.assertTrue((self.work / "base.tar.gz").exists())
        self.assertFalse((self.work / "base.tar.gz.part").exists())
        self.assertFalse((self.work / "extract").exists())


if __name__ == "__main__":
    unittest.main()
