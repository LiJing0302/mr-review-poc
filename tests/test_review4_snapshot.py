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
from unittest import mock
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

    def test_npm_ci_installs_in_worktree_and_refreshes_preflight(self):
        s = self._create(str(self.repo), self.head)
        bindir = self.root / 'bin'; bindir.mkdir()
        npm = bindir / 'npm'
        npm.write_text('#!/bin/sh\nif [ "$1" = ci ]; then mkdir -p node_modules; echo installed; exit 0; fi\nexit 0\n')
        npm.chmod(0o755)
        with mock.patch.dict(os.environ, {'PATH':str(bindir)+os.pathsep+os.environ.get('PATH','')}):
            result = snap_mod.install_npm_dependencies(s, self.root / 'out')
        self.assertEqual(result['status'], 'completed')
        self.assertTrue(s.preflight['node_modules'])
        self.assertTrue((Path(s.worktree_path) / 'node_modules').is_dir())
        self.assertIn('installed', (self.root / 'out' / 'npm-ci.log').read_text())
        self.assertEqual((self.root / 'out' / 'npm-ci.log').stat().st_mode & 0o777, 0o600)

    def test_npm_ci_failure_stops_and_saves_log(self):
        s = self._create(str(self.repo), self.head)
        bindir = self.root / 'bin'; bindir.mkdir()
        npm = bindir / 'npm'; npm.write_text('#!/bin/sh\necho install-failed\nexit 4\n'); npm.chmod(0o755)
        with mock.patch.dict(os.environ, {'PATH':str(bindir)+os.pathsep+os.environ.get('PATH','')}):
            with self.assertRaisesRegex(SnapshotError, '退出码 4'):
                snap_mod.install_npm_dependencies(s, self.root / 'out')
        self.assertIn('install-failed', (self.root / 'out' / 'npm-ci.log').read_text())

    def test_npm_ci_rejects_changes_to_tracked_files(self):
        s = self._create(str(self.repo), self.head)
        bindir = self.root / 'bin'; bindir.mkdir()
        npm = bindir / 'npm'; npm.write_text('#!/bin/sh\necho changed >> README.md\n'); npm.chmod(0o755)
        with mock.patch.dict(os.environ, {'PATH':str(bindir)+os.pathsep+os.environ.get('PATH','')}):
            with self.assertRaisesRegex(SnapshotError, '修改了受 Git 跟踪的文件'):
                snap_mod.install_npm_dependencies(s, self.root / 'out')

    def test_npm_ci_skips_repos_without_lockfile(self):
        s = self._create(str(self.repo), self.head)
        Path(s.worktree_path, 'package-lock.json').unlink()
        self.assertEqual(snap_mod.install_npm_dependencies(s, self.root / 'out')['status'], 'skipped')

    def test_bad_sha_raises(self):
        with self.assertRaises(SnapshotError):
            create_snapshot(str(self.repo), "0" * 40)

    def test_reuse_refuses_unregistered_directory(self):
        parent = self.root / 'persistent'
        (parent / 'worktree').mkdir(parents=True)
        sentinel = parent / 'worktree' / 'keep.txt'
        sentinel.write_text('important')
        with self.assertRaisesRegex(SnapshotError, '不属于当前仓库'):
            create_snapshot(str(self.repo), self.head, worktree_parent=str(parent), reuse=True)
        self.assertEqual(sentinel.read_text(), 'important')

    def test_reuse_rejects_primary_checkout(self):
        parent = self.root / 'primary'
        parent.mkdir()
        # The proposed worktree path is a symlink to the real checkout.
        (parent / 'worktree').symlink_to(self.repo, target_is_directory=True)
        with self.assertRaises(SnapshotError):
            create_snapshot(str(self.repo), self.head, worktree_parent=str(parent), reuse=True)

    def test_reuse_recovers_interrupted_worktree_creation(self):
        parent = self.root / 'persistent'
        (parent / 'worktree').mkdir(parents=True)
        (parent / '.review4-worktree-owner').write_text(os.path.realpath(self.repo) + '\n')
        (parent / 'worktree' / 'partial').write_text('interrupted')
        s = self._create(str(self.repo), self.head, worktree_parent=str(parent), reuse=True)
        self.assertFalse((Path(s.worktree_path) / 'partial').exists())
        self.assertEqual(_git(Path(s.worktree_path), 'rev-parse', 'HEAD').stdout.strip(), self.head)

    def test_reuse_recovers_interrupted_git_index_write(self):
        parent = self.root / 'persistent'
        s = self._create(str(self.repo), self.head, worktree_parent=str(parent), reuse=True)
        gitdir = Path(_git(Path(s.worktree_path), 'rev-parse', '--absolute-git-dir').stdout.strip())
        (gitdir / 'index.lock').write_text('interrupted')
        s2 = create_snapshot(str(self.repo), self.head, worktree_parent=str(parent), reuse=True)
        self.assertEqual(_git(Path(s2.worktree_path), 'rev-parse', 'HEAD').stdout.strip(), self.head)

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
