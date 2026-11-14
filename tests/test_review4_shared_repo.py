"""Unit tests for the shared-repo path in benchmark/qodo/run_one_pr.py.

2026-11-14 user decision: a new PR must not re-download the 257MB base
tarball. All PRs build a linked worktree off one shared bare blobless
clone of cal.com, seeded from any already-downloaded tarball; only the
blobs that differ from the seeded tree are fetched. The tarball path
stays as fallback. Tests use small local git repos over file:// URLs,
so no network is needed.
"""
import importlib.util
import io
import json
import os
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

IMPL = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location(
    "run_one_pr", IMPL / "benchmark" / "qodo" / "run_one_pr.py")
run_one_pr = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(run_one_pr)

GIT_ENV = {**os.environ,
           "GIT_AUTHOR_NAME": "test", "GIT_AUTHOR_EMAIL": "t@example.com",
           "GIT_COMMITTER_NAME": "test",
           "GIT_COMMITTER_EMAIL": "t@example.com"}


def _blob_present_locally(shared, blob):
    """True only if the blob is in the local object store. Plain
    ``cat-file -e`` would lazily fetch it from the promisor remote, so
    the check must run with GIT_NO_LAZY_FETCH=1."""
    env = {**os.environ, "GIT_NO_LAZY_FETCH": "1"}
    p = subprocess.run(["git", "-C", str(shared), "cat-file", "-e", blob],
                       capture_output=True, timeout=60, env=env)
    return p.returncode == 0


def _git(*args, cwd, check=True):
    p = subprocess.run(["git", *[str(a) for a in args]], cwd=str(cwd),
                       capture_output=True, text=True, env=GIT_ENV,
                       timeout=120)
    if check and p.returncode != 0:
        raise AssertionError(f"git {' '.join(map(str, args))} failed: "
                             f"{p.stdout} {p.stderr}")
    return p


def _make_upstream(root):
    """A tiny repo with two commits; returns (path, base_sha, tip_sha)."""
    up = root / "upstream"
    up.mkdir()
    _git("init", "-q", "-b", "main", cwd=up)
    # Let the local upload-pack honor partial-clone filters (as the real
    # GitHub server does); otherwise a file:// clone copies all blobs.
    _git("config", "uploadpack.allowFilter", "true", cwd=up)
    (up / "a.txt").write_text("alpha\n", encoding="utf-8")
    (up / "b.txt").write_text("beta\n", encoding="utf-8")
    _git("add", "-A", cwd=up)
    _git("commit", "-qm", "base", cwd=up)
    base = _git("rev-parse", "HEAD", cwd=up).stdout.strip()
    (up / "a.txt").write_text("alpha2\n", encoding="utf-8")
    _git("add", "-A", cwd=up)
    _git("commit", "-qm", "tip", cwd=up)
    tip = _git("rev-parse", "HEAD", cwd=up).stdout.strip()
    return up, base, tip


def _make_diff(up, base, out_path):
    """A diff against base that changes a.txt (as the PR diff would)."""
    wt = up.parent / "wt"
    _git("clone", "-q", "--no-local", str(up), str(wt), cwd=up.parent)
    _git("checkout", "-q", base, cwd=wt)
    (wt / "a.txt").write_text("alpha-pr\n", encoding="utf-8")
    p = _git("diff", cwd=wt)
    out_path.write_text(p.stdout, encoding="utf-8")
    return out_path


class PackGrowthTests(unittest.TestCase):
    def test_pack_bytes_missing_dir_is_zero(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(run_one_pr._pack_bytes(Path(tmp) / "nope"), 0)

    def test_pack_bytes_sums_tmp_pack_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            pack = Path(tmp) / "objects" / "pack"
            pack.mkdir(parents=True)
            (pack / "tmp_pack_aaa").write_bytes(b"x" * 1000)
            (pack / "tmp_pack_bbb").write_bytes(b"x" * 500)
            (pack / "pack-1234.pack").write_bytes(b"x" * 9999)
            self.assertEqual(run_one_pr._pack_bytes(Path(tmp)), 1500)

    def test_watcher_logs_speed_while_pack_grows(self):
        import contextlib
        import io
        import threading
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pack = root / "objects" / "pack"
            pack.mkdir(parents=True)
            target = pack / "tmp_pack_aaa"
            stop = threading.Event()
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                t = threading.Thread(
                    target=run_one_pr._watch_pack_growth,
                    args=(root, stop, "cloning shared repo"), kwargs={"interval": 0.05},
                    daemon=True)
                t.start()
                target.write_bytes(b"x" * 200000)
                time.sleep(0.2)
                stop.set()
                t.join(timeout=5)
            out = buf.getvalue()
            self.assertIn("cloning shared repo…", out)
            self.assertRegex(out, r"\d+\.\d MB in \d+s \(\d+ KB/s\)")


class OriginCandidatesTests(unittest.TestCase):
    def test_mirror_set(self):
        with mock.patch.dict(os.environ,
                             {"REVIEW4_TARBALL_MIRROR": "https://gh-proxy.com"}):
            urls = run_one_pr._git_origin_candidates()
        self.assertEqual(urls, [
            "https://gh-proxy.com/https://github.com/agentic-review-benchmarks/cal.com.git",
            "https://github.com/agentic-review-benchmarks/cal.com.git"])

    def test_mirror_empty_is_direct_only(self):
        with mock.patch.dict(os.environ, {"REVIEW4_TARBALL_MIRROR": ""}):
            self.assertEqual(run_one_pr._git_origin_candidates(), [
                "https://github.com/agentic-review-benchmarks/cal.com.git"])

    def test_mirror_unset_defaults(self):
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("REVIEW4_TARBALL_MIRROR", None)
            urls = run_one_pr._git_origin_candidates()
        self.assertTrue(urls[0].startswith("https://mirror.ghproxy.com/"))
        self.assertEqual(urls[1], "https://github.com/agentic-review-benchmarks/cal.com.git")


class RepoFullyBuiltTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.up, self.base, self.tip = _make_upstream(self.root)

    def _legacy_repo(self):
        repo = self.root / "legacy"
        _git("init", "-q", cwd=self.root)
        # Build the legacy shape in a fresh dir by hand.
        repo.mkdir()
        _git("init", "-q", cwd=repo)
        (repo / "a.txt").write_text("alpha\n", encoding="utf-8")
        _git("add", "-A", cwd=repo)
        _git("commit", "-qm", "base BASE", cwd=repo)
        (repo / "a.txt").write_text("alpha-pr\n", encoding="utf-8")
        _git("add", "-A", cwd=repo)
        _git("commit", "-qm", "head HEAD", cwd=repo)
        return repo

    def test_legacy_shape_true(self):
        repo = self._legacy_repo()
        self.assertTrue(run_one_pr._repo_fully_built(repo, "BASE", "HEAD"))

    def test_legacy_half_built_false(self):
        repo = self.root / "half"
        repo.mkdir()
        _git("init", "-q", cwd=repo)
        (repo / "a.txt").write_text("alpha\n", encoding="utf-8")
        _git("add", "-A", cwd=repo)
        _git("commit", "-qm", "base BASE", cwd=repo)
        self.assertFalse(run_one_pr._repo_fully_built(repo, "BASE", "HEAD"))

    def test_legacy_dirty_false(self):
        repo = self._legacy_repo()
        (repo / "a.txt").write_text("dirty\n", encoding="utf-8")
        self.assertFalse(run_one_pr._repo_fully_built(repo, "BASE", "HEAD"))

    def test_missing_repo_false(self):
        self.assertFalse(run_one_pr._repo_fully_built(
            self.root / "nope", "BASE", "HEAD"))


class SharedBuildTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.up, self.base, self.tip = _make_upstream(self.root)
        self.shared = self.root / "cal.com.git"
        url = f"file://{self.up}"
        run_one_pr.run(["git", "clone", "--bare", "--filter=blob:none",
                        url, str(self.shared)], timeout=120)
        self.diff = _make_diff(self.up, self.base, self.root / "pr.diff")

    def test_blobless_clone_has_commits_but_no_blobs(self):
        self.assertTrue(run_one_pr._shared_has_commit(self.shared, self.base))
        self.assertFalse(run_one_pr._shared_has_commit(self.shared, "0" * 40))
        blob = _git("rev-parse", f"{self.base}:a.txt", cwd=self.up).stdout.strip()
        self.assertFalse(_blob_present_locally(self.shared, blob),
                         "blobless clone must not have blobs")

    def test_shared_build_end_to_end(self):
        repo = self.root / "repo"
        out = run_one_pr._try_shared_build(self.shared, repo, self.base,
                                           "HEAD1", self.diff)
        self.assertIsNotNone(out)
        local_base, local_head = out
        self.assertEqual(local_base, self.base)
        self.assertEqual((repo / "a.txt").read_text(encoding="utf-8"), "alpha-pr\n")
        self.assertTrue(run_one_pr._repo_fully_built(repo, self.base, "HEAD1"))

    def test_shared_build_half_built_is_not_fully_built(self):
        repo = self.root / "repo2"
        run_one_pr.run(["git", "-C", str(self.shared), "worktree", "add",
                        "--detach", str(repo), self.base], timeout=120)
        # Checked out at base, no head commit yet.
        self.assertFalse(run_one_pr._repo_fully_built(repo, self.base, "HEAD1"))

    def test_try_shared_build_missing_base_returns_none(self):
        other = self.root / "other"
        other.mkdir()
        _git("init", "-q", "-b", "main", cwd=other)
        (other / "x.txt").write_text("x\n", encoding="utf-8")
        _git("add", "-A", cwd=other)
        _git("commit", "-qm", "unrelated", cwd=other)
        bare = self.root / "other.git"
        run_one_pr.run(["git", "clone", "--bare", "--filter=blob:none",
                        f"file://{other}", str(bare)], timeout=120)
        repo = self.root / "repo3"
        out = run_one_pr._try_shared_build(bare, repo, self.base, "HEAD1", self.diff)
        self.assertIsNone(out)
        self.assertFalse(repo.exists())

    def test_remove_worktree_cleans_metadata(self):
        repo = self.root / "repo4"
        run_one_pr.run(["git", "-C", str(self.shared), "worktree", "add",
                        "--detach", str(repo), self.base], timeout=120)
        run_one_pr._remove_worktree(self.shared, repo)
        self.assertFalse(repo.exists())
        listed = _git("-C", str(self.shared), "worktree", "list",
                      "--porcelain", cwd=self.root).stdout
        self.assertNotIn(str(repo), listed)

    def test_seed_from_tarball(self):
        # Tarball of the base tree (what codeload serves).
        tarball = self.root / "base.tar.gz"
        arc = subprocess.run(["git", "-C", str(self.up), "archive",
                              "--format=tar.gz", "--output", str(tarball),
                              self.base], capture_output=True, timeout=120)
        self.assertEqual(arc.returncode, 0, arc.stderr)
        blob = _git("rev-parse", f"{self.base}:a.txt", cwd=self.up).stdout.strip()
        self.assertFalse(_blob_present_locally(self.shared, blob))
        ok = run_one_pr._seed_shared_from_tarball(self.shared, tarball, self.base)
        self.assertTrue(ok, "seeded tree must equal the real base tree")
        self.assertTrue(_blob_present_locally(self.shared, blob),
                        "blob must be present after seeding")
        # A checkout after seeding needs no fetch: the blob is local.
        repo = self.root / "repo5"
        out = run_one_pr._try_shared_build(self.shared, repo, self.base,
                                           "HEAD1", self.diff)
        self.assertIsNotNone(out)


class EnsureSharedRepoTests(unittest.TestCase):
    def test_ensure_clones_and_seeds(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            up, base, tip = _make_upstream(root)
            # A fake qodo dir with a seed tarball + pr.json for cal-9.
            qodo = root / "qodo"
            runs = qodo / "runs" / "cal-9"
            runs.mkdir(parents=True)
            arc = subprocess.run(["git", "-C", str(up), "archive",
                                  "--format=tar.gz", "--output",
                                  str(runs / "base.tar.gz"), base],
                                 capture_output=True, timeout=120)
            self.assertEqual(arc.returncode, 0, arc.stderr)
            (runs / "pr.json").write_text(json.dumps({"base_sha": base}),
                                          encoding="utf-8")
            with mock.patch.object(run_one_pr, "QODO", qodo):
                with mock.patch.dict(os.environ,
                                     {"REVIEW4_TARBALL_MIRROR": ""}):
                    with mock.patch.object(
                            run_one_pr, "_git_origin_candidates",
                            return_value=[f"file://{up}"]):
                        shared = run_one_pr._ensure_shared_repo()
            self.assertTrue((shared / "HEAD").exists())
            self.assertTrue(run_one_pr._shared_has_commit(shared, base))
            blob = _git("rev-parse", f"{base}:a.txt", cwd=up).stdout.strip()
            self.assertTrue(_blob_present_locally(shared, blob),
                            "seed must have provided the blob")
            # Second call reuses the existing clone (no re-clone).
            with mock.patch.object(run_one_pr, "QODO", qodo):
                self.assertEqual(run_one_pr._ensure_shared_repo(), shared)


if __name__ == "__main__":
    unittest.main()
