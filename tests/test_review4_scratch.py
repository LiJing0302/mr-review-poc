"""Tests for review4.scratch (stdlib unittest).

Covers: REVIEW4_SCRATCH_DIR override, the ~/.cache default, the
fail-fast free-space guard, and create_snapshot landing under the
scratch root when no worktree_parent is given (the /tmp fix).
"""
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from review4 import scratch as scratch_mod
from review4.scratch import (
    MIN_FREE_BYTES, SCRATCH_ENV_VAR, require_scratch_space, scratch_free_bytes,
    scratch_root)
from review4.snapshot import create_snapshot, remove_snapshot


def _git(repo: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(repo), *args], capture_output=True,
                   text=True, check=True)


class TestScratchRoot(unittest.TestCase):
    def test_env_override_wins_and_is_created(self):
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "my-scratch"
            with mock.patch.dict(os.environ, {SCRATCH_ENV_VAR: str(target)}):
                self.assertEqual(scratch_root(), target)
                self.assertTrue(target.is_dir())

    def test_default_is_home_cache(self):
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop(SCRATCH_ENV_VAR, None)
            self.assertEqual(scratch_root(),
                             Path.home() / ".cache" / "review4" / "scratch")

    def test_require_space_raises_with_actionable_message(self):
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(RuntimeError) as cm:
                require_scratch_space(min_free_bytes=10 ** 18, root=tmp)
            msg = str(cm.exception)
            self.assertIn(tmp, msg)
            self.assertIn(SCRATCH_ENV_VAR, msg)

    def test_require_space_passes_on_real_disk(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(require_scratch_space(min_free_bytes=1, root=tmp),
                             Path(tmp))
            self.assertGreater(scratch_free_bytes(tmp), 0)

    def test_min_free_default_is_1gib(self):
        self.assertEqual(MIN_FREE_BYTES, 1024 * 1024 * 1024)


class TestSnapshotUsesScratch(unittest.TestCase):
    def test_create_snapshot_without_parent_lands_under_scratch(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            scratch_dir = root / "scratch"
            repo = root / "repo"
            repo.mkdir()
            (repo / "a.ts").write_text("export const x = 1;\n")
            _git(repo, "init", "-q")
            _git(repo, "config", "user.email", "test@example.com")
            _git(repo, "config", "user.name", "Test")
            _git(repo, "add", "-A")
            _git(repo, "commit", "-q", "-m", "base")
            head = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"],
                                  capture_output=True, text=True,
                                  check=True).stdout.strip()
            with mock.patch.dict(os.environ, {SCRATCH_ENV_VAR: str(scratch_dir)}):
                snap = create_snapshot(str(repo), head)
                try:
                    self.assertTrue(
                        str(Path(snap.worktree_path)).startswith(str(scratch_dir)),
                        f"worktree {snap.worktree_path} not under scratch {scratch_dir}")
                finally:
                    remove_snapshot(snap)
                # Cleanup removed the scratch parent dir too.
                self.assertFalse(Path(snap.worktree_path).exists())


if __name__ == "__main__":
    unittest.main()
