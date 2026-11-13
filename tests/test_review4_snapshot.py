"""Tests for review4.snapshot (stdlib unittest).

The fixture repo is copied to a temp dir and `git init`ed there; the
fixture source dir itself is never turned into a git repo. node_modules
is symlinked in (the fixture's own node_modules) and excluded from git
via .git/info/exclude, so the worktree stays a clean checkout without
node_modules — the realistic layout.
"""
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from review4 import snapshot as snap_mod
from review4.snapshot import SnapshotError, create_snapshot, remove_snapshot, resolve_tool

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


def _make_repo(root: Path) -> Path:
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
    return repo


class TestSnapshot(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.repo = _make_repo(self.root)
        self.head = _git(self.repo, "rev-parse", "HEAD").stdout.strip()
        self._snaps: list = []
        self.addCleanup(self._remove_all)

    def _remove_all(self):
        for s in self._snaps:
            remove_snapshot(s)

    def _create(self, *args, **kwargs):
        s = create_snapshot(*args, **kwargs)
        self._snaps.append(s)
        return s

    def test_create_validates_head_and_clean(self):
        s = self._create(str(self.repo), self.head)
        self.assertEqual(s.head_sha, self.head)
        self.assertTrue(Path(s.worktree_path).is_dir())
        self.assertTrue((Path(s.worktree_path) / "src" / "chat.ts").is_file())
        out = _git(Path(s.worktree_path), "rev-parse", "HEAD").stdout.strip()
        self.assertEqual(out, self.head)
        out = _git(Path(s.worktree_path), "status", "--porcelain").stdout.strip()
        self.assertEqual(out, "")

    def test_preflight(self):
        s = self._create(str(self.repo), self.head)
        # node_modules is gitignored: absent from the worktree, present in origin.
        self.assertFalse(s.preflight["node_modules"])
        self.assertFalse(s.preflight["codegraph_index"])
        self.assertTrue(s.preflight["tsc"])
        self.assertTrue(s.preflight["codegraph"])
        self.assertTrue(s.preflight["node"])
        self.assertIn("node_modules", s.tool_paths["tsc"])
        self.assertIn("codegraph", s.tool_paths["codegraph"])
        self.assertTrue(any("node_modules" in x for x in s.limitations))
        self.assertTrue(any("codegraph index" in x for x in s.limitations))

    def test_bad_sha_raises(self):
        with self.assertRaises(SnapshotError):
            create_snapshot(str(self.repo), "0" * 40)

    def test_not_a_repo_raises(self):
        plain = self.root / "plain"
        plain.mkdir()
        with self.assertRaises(SnapshotError):
            create_snapshot(str(plain), self.head)

    def test_remove_snapshot_cleans_worktree(self):
        s = self._create(str(self.repo), self.head)
        wt = Path(s.worktree_path)
        self.assertTrue(wt.is_dir())
        remove_snapshot(s)
        self._snaps.remove(s)
        self.assertFalse(wt.exists())
        listed = _git(self.repo, "worktree", "list", "--porcelain").stdout
        self.assertNotIn(str(wt), listed)

    def test_resolve_tool_order(self):
        empty = self.root / "empty"
        empty.mkdir()
        found = resolve_tool("tsc", str(empty), str(self.repo))
        self.assertIsNotNone(found)
        self.assertIn("node_modules", found)
        self.assertIsNone(resolve_tool("definitely-not-a-tool-xyz",
                                       str(empty), str(self.repo)))


if __name__ == "__main__":
    unittest.main()
