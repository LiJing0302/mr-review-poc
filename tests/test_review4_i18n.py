"""Tests for review4.modules.i18n (item 44).

The locale helpers are unit-tested directly. The module is tested
end-to-end: a temp git repo is built from the tiny_repo fixture with a
locales/en.json + locales/zh.json, and the head commit adds a screen that
uses one existing key, one missing key, and hardcoded JSX strings.
No model API is called.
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

from review4.diffparse import parse_diff
from review4.fact_engine import FactEngine
from review4.modules import i18n as i18n_mod
from review4.snapshot import create_snapshot, remove_snapshot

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


def _make_repo(root: Path):
    repo = root / "repo"
    repo.mkdir()
    _copy_fixture(repo)
    (repo / "locales").mkdir()
    (repo / "locales" / "en.json").write_text(json.dumps({
        "home": {"title": "Home", "welcome": "Welcome"},
        "common": {"ok": "OK"},
    }), encoding="utf-8")
    (repo / "locales" / "zh.json").write_text(json.dumps({
        "home": {"title": "首页", "welcome": "欢迎"},
        "common": {"ok": "确定"},
    }), encoding="utf-8")
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test")
    with open(repo / ".git" / "info" / "exclude", "a", encoding="utf-8") as f:
        f.write("node_modules\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "base")
    base = _git(repo, "rev-parse", "HEAD").stdout.strip()

    (repo / "src" / "screens").mkdir(exist_ok=True)
    (repo / "src" / "screens" / "HomeScreen.tsx").write_text(
        'import { Text } from "react-native";\n'
        'import i18n from "../i18n";\n'
        'export function HomeScreen() {\n'
        '  const title = i18n.t("home.title");\n'
        '  const missing = i18n.t("home.bye");\n'
        '  return <Text>{title} {missing} Hello world</Text>;\n'
        '}\n', encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "head")
    head = _git(repo, "rev-parse", "HEAD").stdout.strip()
    diff = _git(repo, "diff", base, head).stdout
    return repo, base, head, diff


class TestLocaleHelpers(unittest.TestCase):
    def test_flatten_keys(self):
        keys = i18n_mod._flatten_keys(
            {"home": {"title": "x", "deep": {"a": 1}}, "ok": "y",
             "list": [1, 2]})
        self.assertEqual(keys, {"home.title", "home.deep.a", "ok", "list"})

    def test_find_locale_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "locales").mkdir()
            (root / "locales" / "en.json").write_text("{}", encoding="utf-8")
            (root / "src").mkdir()
            (root / "src" / "a.json").write_text("{}", encoding="utf-8")
            (root / "package.json").write_text("{}", encoding="utf-8")
            found = i18n_mod.find_locale_files(root)
            self.assertEqual([p.name for p in found], ["en.json"])


class TestI18nEndToEnd(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.repo, self.base, self.head, self.diff_text = _make_repo(self.root)
        self.packet = parse_diff(self.diff_text)
        self.snap = create_snapshot(str(self.repo), self.head, self.base)
        self.addCleanup(remove_snapshot, self.snap)

    def test_missing_key_and_hardcoded_string(self):
        rep = FactEngine().retrieve(self.packet, self.snap)
        self.assertEqual(rep.stats["i18n"].status, "done")
        missing = [it for it in rep.items
                   if it.module == "i18n" and it.kind == "i18n_missing_key"]
        self.assertEqual(len(missing), 1)
        self.assertIn("home.bye", missing[0].summary)
        self.assertEqual(missing[0].file, "src/screens/HomeScreen.tsx")
        hard = [it for it in rep.items
                if it.module == "i18n" and it.kind == "hardcoded_string"]
        self.assertTrue(any("Hello world" in it.summary for it in hard),
                        [it.summary for it in hard])
        # home.title exists in both locale files: no missing-key item.
        self.assertFalse(any("home.title" in it.summary for it in missing))
        self.assertFalse(rep.header["partial"])


if __name__ == "__main__":
    unittest.main()
