"""Worktree pool, dependency cache, and stage semaphores."""
import json
import os
import subprocess
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from review4 import pool
from review4 import snapshot as snap_mod
from review4.snapshot import create_snapshot


def _git(repo, *args):
    return subprocess.run(['git', '-C', str(repo), *args],
                          capture_output=True, text=True, check=True)


class PoolLayoutTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def test_slot_order_residents_first(self):
        with mock.patch.dict(os.environ, {'REVIEW4_POOL_RESIDENT': '2',
                                          'REVIEW4_POOL_TEMP': '1'}):
            dirs = pool.slot_dirs(self.root)
        self.assertEqual([(k, p.name) for k, p in dirs],
                         [('resident', 'resident-0'), ('resident', 'resident-1'),
                          ('temp', 'temp-0')])

    def test_slot_is_free_reflects_lease(self):
        slot = self.root / 'resident-0'
        slot.mkdir()
        self.assertTrue(pool.slot_is_free(slot))
        import fcntl
        fh = open(slot / '.review4-worktree.lock', 'a+')
        self.addCleanup(fh.close)
        fcntl.flock(fh, fcntl.LOCK_EX)
        self.assertFalse(pool.slot_is_free(slot))
        fh.close()
        self.assertTrue(pool.slot_is_free(slot))

    def test_model_slot_blocks_at_limit_and_fires_on_wait(self):
        env = {'REVIEW4_MODEL_SLOTS': '2'}
        with mock.patch.dict(os.environ, env):
            first = pool.acquire_model_slot(self.root)
            second = pool.acquire_model_slot(self.root)
            self.addCleanup(first.close)
            self.addCleanup(second.close)
            waited = threading.Event()
            acquired = []
            def grab():
                lease = pool.acquire_model_slot(
                    self.root, on_wait=waited.set)
                acquired.append(lease)
            thread = threading.Thread(target=grab, daemon=True)
            thread.start()
            self.assertTrue(waited.wait(5))
            time.sleep(0.3)
            self.assertEqual(acquired, [])
            first.close()
            thread.join(5)
            self.assertEqual(len(acquired), 1)
            acquired[0].close()

    def test_install_slot_limit(self):
        env = {'REVIEW4_INSTALL_SLOTS': '1'}
        with mock.patch.dict(os.environ, env):
            first = pool.acquire_install_slot(self.root)
            self.addCleanup(first.close)
            waited = threading.Event()
            done = []
            def grab():
                lease = pool.acquire_install_slot(
                    self.root, on_wait=waited.set)
                done.append(lease)
            thread = threading.Thread(target=grab, daemon=True)
            thread.start()
            self.assertTrue(waited.wait(5))
            first.close()
            thread.join(5)
            self.assertEqual(len(done), 1)
            done[0].close()


class DepsCacheTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.repo = self.root / 'repo'
        self.repo.mkdir()
        _git(self.repo, 'init', '-q')
        _git(self.repo, 'config', 'user.email', 't@t')
        _git(self.repo, 'config', 'user.name', 't')
        (self.repo / 'package.json').write_text(
            json.dumps({'name': 'x', 'version': '1.0.0'}))
        (self.repo / 'package-lock.json').write_text(
            json.dumps({'name': 'x', 'version': '1.0.0', 'lockfileVersion': 3}))
        (self.repo / '.gitignore').write_text('node_modules/\n.codegraph/\n')
        _git(self.repo, 'add', '.')
        _git(self.repo, 'commit', '-qm', 'init')
        self.head = _git(self.repo, 'rev-parse', 'HEAD').stdout.strip()
        self._snaps = []

    def _create(self, **kw):
        s = create_snapshot(str(self.repo), self.head, **kw)
        self._snaps.append(s)
        return s

    def tearDown(self):
        for s in self._snaps:
            if not s.persistent:
                snap_mod.remove_snapshot(s)

    def test_deps_hash_changes_with_lockfile(self):
        s = self._create()
        wt = Path(s.worktree_path)
        first = pool.deps_hash(wt)
        self.assertTrue(first)
        (wt / 'package-lock.json').write_text('{"changed": true}')
        self.assertNotEqual(pool.deps_hash(wt), first)

    def test_marker_roundtrip(self):
        parent = self.root / 'slot'
        parent.mkdir()
        self.assertIsNone(pool.read_deps_marker(parent))
        pool.write_deps_marker(parent, 'abc123')
        self.assertEqual(pool.read_deps_marker(parent), 'abc123')
        self.assertEqual((parent / '.review4-deps.json').stat().st_mode & 0o777, 0o600)

    def test_install_skipped_when_hash_matches(self):
        parent = self.root / 'slot'
        s = self._create(worktree_parent=str(parent), reuse=True)
        wt = Path(s.worktree_path)
        (wt / 'node_modules').mkdir()
        pool.write_deps_marker(parent, pool.deps_hash(wt))
        bindir = self.root / 'bin'; bindir.mkdir()
        npm = bindir / 'npm'
        npm.write_text('#!/bin/sh\necho should-not-run\nexit 9\n')
        npm.chmod(0o755)
        with mock.patch.dict(os.environ, {'PATH': str(bindir) + os.pathsep + os.environ.get('PATH', '')}):
            result = snap_mod.install_npm_dependencies(s, self.root / 'out')
        self.assertEqual(result['status'], 'cached')
        self.assertIn('跳过 npm ci', (self.root / 'out' / 'npm-ci.log').read_text())

    def test_install_clones_from_sibling_slot(self):
        pool_root = self.root / 'slots'
        src_slot = pool_root / 'resident-0'
        dst_slot = pool_root / 'resident-1'
        src = self._create(worktree_parent=str(src_slot), reuse=True)
        src_wt = Path(src.worktree_path)
        (src_wt / 'node_modules' / 'pkg').mkdir(parents=True)
        (src_wt / 'node_modules' / 'pkg' / 'index.js').write_text('x')
        pool.write_deps_marker(src_slot, pool.deps_hash(src_wt))
        dst = self._create(worktree_parent=str(dst_slot), reuse=True)
        bindir = self.root / 'bin'; bindir.mkdir()
        npm = bindir / 'npm'
        npm.write_text('#!/bin/sh\necho should-not-run\nexit 9\n')
        npm.chmod(0o755)
        env = {'PATH': str(bindir) + os.pathsep + os.environ.get('PATH', ''),
               'REVIEW4_POOL_ROOT': str(pool_root)}
        with mock.patch.dict(os.environ, env):
            result = snap_mod.install_npm_dependencies(dst, self.root / 'out')
        self.assertEqual(result['status'], 'cloned')
        copied = Path(dst.worktree_path) / 'node_modules' / 'pkg' / 'index.js'
        self.assertEqual(copied.read_text(), 'x')
        self.assertEqual(pool.read_deps_marker(dst_slot),
                         pool.deps_hash(Path(dst.worktree_path)))

    def test_install_runs_ci_and_writes_marker(self):
        parent = self.root / 'slot'
        s = self._create(worktree_parent=str(parent), reuse=True)
        bindir = self.root / 'bin'; bindir.mkdir()
        npm = bindir / 'npm'
        npm.write_text('#!/bin/sh\nif [ "$1" = ci ]; then mkdir -p node_modules; echo installed; exit 0; fi\nexit 0\n')
        npm.chmod(0o755)
        with mock.patch.dict(os.environ, {'PATH': str(bindir) + os.pathsep + os.environ.get('PATH', '')}):
            result = snap_mod.install_npm_dependencies(s, self.root / 'out')
        self.assertEqual(result['status'], 'completed')
        self.assertEqual(pool.read_deps_marker(parent),
                         pool.deps_hash(Path(s.worktree_path)))

    def test_reuse_keeps_node_modules_but_wipes_codegraph(self):
        parent = self.root / 'slot'
        s = self._create(worktree_parent=str(parent), reuse=True)
        wt = Path(s.worktree_path)
        (wt / 'node_modules').mkdir()
        (wt / 'node_modules' / 'keep.txt').write_text('keep')
        (wt / '.codegraph').mkdir()
        (wt / '.codegraph' / 'codegraph.db').write_text('stale')
        s2 = create_snapshot(str(self.repo), self.head,
                             worktree_parent=str(parent), reuse=True)
        self._snaps.append(s2)
        self.assertTrue((wt / 'node_modules' / 'keep.txt').is_file())
        self.assertFalse((wt / '.codegraph').exists())


if __name__ == '__main__':
    unittest.main()
