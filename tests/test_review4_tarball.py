"""Unit tests for the tarball download hardening in benchmark/qodo/run_one_pr.py.

Regression test for 2026-11-14 (Mac): a 6.3MB partial of the 257MB cal.com
tarball was reused by existence check only and died in extractall with
EOFError. The driver now downloads to a temp file, renames atomically on
success, and validates integrity before use.
"""
import contextlib
import importlib.util
import io
import tarfile
import tempfile
import unittest
from pathlib import Path

IMPL = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location(
    "run_one_pr", IMPL / "benchmark" / "qodo" / "run_one_pr.py")
run_one_pr = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(run_one_pr)


def _make_tarball(path, content=b"hello"):
    with tarfile.open(path, "w:gz") as tf:
        info = tarfile.TarInfo("a.txt")
        info.size = len(content)
        tf.addfile(info, io.BytesIO(content))


class TarballTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.work = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_tarball_ok_valid(self):
        p = self.work / "good.tar.gz"
        _make_tarball(p)
        self.assertTrue(run_one_pr._tarball_ok(p))

    def test_tarball_ok_truncated(self):
        p = self.work / "good.tar.gz"
        _make_tarball(p)
        raw = p.read_bytes()
        bad = self.work / "bad.tar.gz"
        bad.write_bytes(raw[: len(raw) // 2])
        self.assertFalse(run_one_pr._tarball_ok(bad))

    def test_tarball_ok_missing(self):
        self.assertFalse(run_one_pr._tarball_ok(self.work / "nope.tar.gz"))

    def _fake_run(self, writer):
        def fake(cmd, cwd=None, timeout=600, check=True):
            out = Path(cmd[cmd.index("-o") + 1])
            writer(out)
            return None
        return fake

    def test_download_success_atomic(self):
        dest = self.work / "base.tar.gz"
        run_one_pr.run = self._fake_run(_make_tarball)
        run_one_pr._download_tarball("https://example.invalid/x.tar.gz", dest)
        self.assertTrue(dest.exists())
        self.assertTrue(run_one_pr._tarball_ok(dest))
        self.assertFalse(Path(str(dest) + ".part").exists())

    def test_download_curl_failure_leaves_nothing(self):
        dest = self.work / "base.tar.gz"

        def failing(cmd, cwd=None, timeout=600, check=True):
            raise RuntimeError("curl rc=18")

        run_one_pr.run = failing
        with self.assertRaises(RuntimeError):
            run_one_pr._download_tarball("https://example.invalid/x.tar.gz", dest)
        self.assertFalse(dest.exists())
        self.assertFalse(Path(str(dest) + ".part").exists())

    def test_download_logs_start_and_completion(self):
        dest = self.work / "base.tar.gz"
        run_one_pr.run = self._fake_run(_make_tarball)
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            run_one_pr._download_tarball("https://example.invalid/x.tar.gz", dest)
        out = buf.getvalue()
        # proxy=on/off depends on the ambient env (the sandbox has a
        # proxy); only assert the stable parts of the lines.
        self.assertIn("downloading tarball from example.invalid… (proxy=", out)
        self.assertIn("tarball 0.0 MB downloaded from example.invalid in", out)

    def test_download_falls_back_to_next_source(self):
        dest = self.work / "base.tar.gz"
        calls = []

        def flaky(cmd, cwd=None, timeout=600, check=True):
            url = next(a for a in cmd if a.startswith("https://"))
            calls.append(url)
            if "mirror" in url:
                raise RuntimeError("curl rc=7")
            _make_tarball(Path(cmd[cmd.index("-o") + 1]))

        run_one_pr.run = flaky
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            run_one_pr._download_tarball(
                ["https://mirror.invalid/x.tar.gz",
                 "https://example.invalid/x.tar.gz"], dest)
        self.assertTrue(dest.exists())
        self.assertEqual(len(calls), 2)
        self.assertIn("trying next source", buf.getvalue())

    def test_download_all_sources_fail(self):
        dest = self.work / "base.tar.gz"

        def failing(cmd, cwd=None, timeout=600, check=True):
            raise RuntimeError("curl rc=7")

        run_one_pr.run = failing
        with self.assertRaises(RuntimeError):
            run_one_pr._download_tarball(
                ["https://a.invalid/x.tar.gz",
                 "https://b.invalid/x.tar.gz"], dest)
        self.assertFalse(dest.exists())

    def test_tarball_urls_mirror_first(self):
        import os
        os.environ.pop("REVIEW4_TARBALL_MIRROR", None)
        urls = run_one_pr._tarball_urls("c" * 40)
        self.assertEqual(len(urls), 2)
        self.assertIn("mirror.ghproxy.com", urls[0])
        self.assertIn("codeload.github.com", urls[1])
        self.assertTrue(urls[0].endswith("c" * 40))
        self.assertTrue(urls[1].endswith("c" * 40))
        os.environ["REVIEW4_TARBALL_MIRROR"] = ""
        try:
            self.assertEqual(len(run_one_pr._tarball_urls("c" * 40)), 1)
        finally:
            os.environ.pop("REVIEW4_TARBALL_MIRROR", None)

    def test_download_short_file_rejected(self):
        dest = self.work / "base.tar.gz"

        def short_writer(out):
            _make_tarball(out)
            raw = out.read_bytes()
            out.write_bytes(raw[: len(raw) // 2])

        run_one_pr.run = self._fake_run(short_writer)
        with self.assertRaises(RuntimeError):
            run_one_pr._download_tarball("https://example.invalid/x.tar.gz", dest)
        self.assertFalse(dest.exists())
        self.assertFalse(Path(str(dest) + ".part").exists())


if __name__ == "__main__":
    unittest.main()
