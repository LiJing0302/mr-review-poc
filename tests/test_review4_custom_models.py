"""Tests for custom models: review4.custom_models + serve /api/models
+ the create-run flow with a custom provider.

No real model calls, no network, no real keys: every key in this file
is a "test-key-..." fake. The create endpoint runs against an in-thread
server whose spawn is replaced by a fake that records argv + env_extra.
"""
import http.client
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from review4 import custom_models as cm
from review4 import diffparse, gate, trigger
from review4.custom_models import CustomModelStore
from review4.model_adapter import MockAdapter
from review4.reviewer import Reviewer
from review4.serve import create_server

BASE_CONFIG = {"providers": {
    "base-p": {"baseUrl": "https://base.example/v1",
               "api": "openai-completions", "apiKey": "$BASE_P_KEY",
               "models": [{"id": "base-model"}]}}}

SAMPLE = """diff --git a/src/chat.ts b/src/chat.ts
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
"""

GIT = shutil.which("git")


def _git(cwd, *args):
    subprocess.run(["git", "-C", str(cwd), *args], check=True,
                   capture_output=True, text=True, timeout=30)


def _git_out(cwd, *args):
    proc = subprocess.run(["git", "-C", str(cwd), *args], check=True,
                          capture_output=True, text=True, timeout=30)
    return proc.stdout.strip()


def _make_merge_repo(path: Path):
    """A repo with a real merge commit. Returns (merge, base, head)."""
    path.mkdir(parents=True, exist_ok=True)
    _git(path, "init", "-b", "main")
    _git(path, "config", "user.email", "t@t")
    _git(path, "config", "user.name", "t")
    (path / "a.txt").write_text("a\n")
    _git(path, "add", ".")
    _git(path, "commit", "-m", "base")
    base = _git_out(path, "rev-parse", "HEAD")
    _git(path, "checkout", "-b", "feature")
    (path / "b.txt").write_text("b\n")
    _git(path, "add", ".")
    _git(path, "commit", "-m", "feature")
    head = _git_out(path, "rev-parse", "HEAD")
    _git(path, "checkout", "main")
    _git(path, "merge", "--no-ff", "feature", "-m", "merge feature into main")
    merge = _git_out(path, "rev-parse", "HEAD")
    return merge, base, head


class _FakeProc:
    """A spawned child that blocks in wait() until released (or not at all)."""

    def __init__(self, block=True):
        self._event = threading.Event() if block else None
        self.waited = False

    def wait(self, timeout=None):
        self.waited = True
        if self._event is not None:
            self._event.wait(timeout=15)
        return 0

    def release(self):
        if self._event is not None:
            self._event.set()


class TestCustomModelStore(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.runs_root = Path(self._tmp.name) / "runs"
        self.store = CustomModelStore(self.runs_root)

    def _add(self, **kw):
        kw.setdefault("base_url", "https://custom.example/v1")
        kw.setdefault("model_id", "my-model")
        kw.setdefault("api", "openai-completions")
        return self.store.add(**kw)

    def test_add_memory_key(self):
        rec = self._add(key="test-key-abc123")
        self.assertEqual(rec["provider_id"], "custom-my-model")
        self.assertNotIn("test-key-abc123", json.dumps(rec))
        persisted = self.store.path.read_text(encoding="utf-8")
        self.assertNotIn("test-key-abc123", persisted)
        info = self.store.public_info("custom-my-model")
        self.assertTrue(info["key_configured"])
        self.assertEqual(info["key_source"], "memory")
        self.assertNotIn("key", info)
        self.assertNotIn("apiKey", info)
        var, env_extra, source = self.store.resolve_key("custom-my-model")
        self.assertEqual(var, "REVIEW4_CUSTOM_KEY_CUSTOM_MY_MODEL")
        self.assertEqual(env_extra, {var: "test-key-abc123"})
        self.assertEqual(source, "memory")

    def test_add_requires_key_or_env_var(self):
        with self.assertRaises(ValueError) as ctx:
            self._add()
        self.assertIn("key", str(ctx.exception))

    def test_add_env_var_source(self):
        rec = self._add(key_env_var="REVIEW4_TEST_CUSTOM_X")
        self.assertEqual(rec["provider_id"], "custom-my-model")
        with self.assertRaises(ValueError):
            self.store.resolve_key("custom-my-model")  # var unset
        with mock.patch.dict(os.environ, {"REVIEW4_TEST_CUSTOM_X": "test-key-env"}):
            var, env_extra, source = self.store.resolve_key("custom-my-model")
        self.assertEqual((var, env_extra, source),
                         ("REVIEW4_TEST_CUSTOM_X", None, "env"))

    def test_provider_id_collision(self):
        first = self._add(model_id="dup", key="test-key-1")
        second = self._add(model_id="dup", key="test-key-2")
        self.assertEqual(first["provider_id"], "custom-dup")
        self.assertEqual(second["provider_id"], "custom-dup-2")

    def test_merged_config_has_ref_not_key(self):
        self._add(key="test-key-abc123")
        merged = self.store.merged_config(BASE_CONFIG, "custom-my-model")
        self.assertEqual(
            merged["providers"]["custom-my-model"]["apiKey"],
            "$REVIEW4_CUSTOM_KEY_CUSTOM_MY_MODEL")
        self.assertNotIn("test-key-abc123", json.dumps(merged))
        self.assertEqual(merged["providers"]["base-p"], BASE_CONFIG["providers"]["base-p"])
        self.assertEqual(merged["providers"]["custom-my-model"]["models"],
                         [{"id": "my-model"}])
        self.assertEqual(merged["providers"]["custom-my-model"]["baseUrl"],
                         "https://custom.example/v1")

    def test_restart_loses_memory_key(self):
        self._add(key="test-key-abc123")
        fresh = CustomModelStore(self.runs_root)  # new process, same file
        self.assertIsNotNone(fresh.get("custom-my-model"))
        info = fresh.public_info("custom-my-model")
        self.assertFalse(info["key_configured"])
        self.assertEqual(info["key_source"], "none")
        with self.assertRaises(ValueError):
            fresh.resolve_key("custom-my-model")

    def test_delete_clears_key_and_config(self):
        self._add(key="test-key-abc123")
        self.store.delete("custom-my-model")
        self.assertIsNone(self.store.get("custom-my-model"))
        self.assertIsNone(self.store.public_info("custom-my-model"))
        with self.assertRaises(ValueError):
            self.store.resolve_key("custom-my-model")
        with self.assertRaises(ValueError):
            self.store.delete("custom-my-model")
        self.assertNotIn("custom-my-model",
                         self.store.path.read_text(encoding="utf-8"))

    def test_validation(self):
        for bad_url in ("", "not a url", "ftp://x.example/v1", "https://"):
            with self.assertRaises(ValueError, msg=bad_url):
                self._add(base_url=bad_url, key="test-key-1")
        with self.assertRaises(ValueError):
            self._add(model_id="  ", key="test-key-1")
        with self.assertRaises(ValueError):
            self._add(api="openai-foo", key="test-key-1")
        for bad_var in ("1BAD", "has space", "a-b"):
            with self.assertRaises(ValueError, msg=bad_var):
                self._add(key_env_var=bad_var)

    def test_set_key_and_env_var_switch(self):
        self._add(key_env_var="REVIEW4_TEST_CUSTOM_Y")
        with self.assertRaises(ValueError):
            self.store.set_key("custom-nope", "test-key-1")
        self.store.set_key("custom-my-model", "test-key-abc123")
        self.assertEqual(self.store.key_source("custom-my-model")[0], "memory")
        self.store.set_key_env_var("custom-my-model", "REVIEW4_TEST_CUSTOM_Z")
        # Memory key still wins while this process lives.
        self.assertEqual(self.store.key_source("custom-my-model"),
                         ("memory", "REVIEW4_CUSTOM_KEY_CUSTOM_MY_MODEL"))
        # After a restart only the env-var source survives.
        fresh = CustomModelStore(self.runs_root)
        self.assertEqual(fresh.key_source("custom-my-model"),
                         ("env", "REVIEW4_TEST_CUSTOM_Z"))

    def test_corrupt_file_ignored(self):
        self.store.path.parent.mkdir(parents=True, exist_ok=True)
        self.store.path.write_text("{not json", encoding="utf-8")
        fresh = CustomModelStore(self.runs_root)
        self.assertEqual(fresh.list_records(), [])

    def test_builtin_info_never_contains_key(self):
        base = cm.load_base_config()
        info = cm.public_builtin_info("suoxie", base["providers"]["suoxie"])
        self.assertFalse(info["custom"])
        self.assertNotIn("key", info)
        self.assertNotIn("apiKey", info)
        self.assertEqual(info["key_env_var"], "SUOXIE_API_KEY")
        self.assertIn("gpt-6.1-terra", info["models"])

    def test_load_base_config_missing(self):
        with self.assertRaises(RuntimeError):
            cm.load_base_config("/nonexistent/models.json")

    def test_key_env_var_naming(self):
        self.assertEqual(cm.key_env_var("custom-foo-bar"),
                         "REVIEW4_CUSTOM_KEY_CUSTOM_FOO_BAR")

    def test_derive_provider_id(self):
        self.assertEqual(cm.derive_provider_id("GPT 4o!", set()),
                         "custom-gpt-4o")
        self.assertEqual(cm.derive_provider_id("dup", {"custom-dup"}),
                         "custom-dup-2")


class TestModelsEndpoint(unittest.TestCase):
    def setUp(self):
        if not GIT:
            self.skipTest("git not available")
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        root = Path(self._tmp.name)
        self.repo = root / "repo"
        self.merge, self.base, self.head = _make_merge_repo(self.repo)
        self.runs_root = root / "runs"
        self.calls = []
        self.server = create_server(0, self.runs_root, repo=self.repo)
        self.server.spawn_review = self._fake_spawn
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever,
                                       daemon=True)
        self.thread.start()

    def tearDown(self):
        for call in self.calls:
            call["proc"].release()
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)

    def _fake_spawn(self, argv, cwd, log_path, env_extra=None):
        proc = _FakeProc()
        self.calls.append({"argv": list(argv), "cwd": str(cwd),
                           "log_path": str(log_path), "proc": proc,
                           "env_extra": env_extra})
        Path(log_path).write_text("fake runner log\n", encoding="utf-8")
        return proc, open(log_path, "ab")

    def _request(self, method, path, body=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        headers, payload = {}, None
        if body is not None:
            payload = json.dumps(body)
            headers["Content-Type"] = "application/json"
        conn.request(method, path, body=payload, headers=headers)
        resp = conn.getresponse()
        raw = resp.read()
        conn.close()
        ctype = resp.getheader("Content-Type") or ""
        if "application/json" in ctype:
            return resp.status, json.loads(raw.decode("utf-8"))
        return resp.status, raw

    def _add_custom(self, **kw):
        body = {"base_url": "https://custom.example/v1",
                "model": "my-model", "api": "openai-completions",
                "key": "test-key-abc123"}
        body.update(kw)
        status, data = self._request("POST", "/api/models", body)
        self.assertEqual(status, 201, data)
        return data["provider"]["provider"]

    def _create_run(self, provider, model, **extra):
        body = {"mode": "merge", "merge_sha": self.merge,
                "provider": provider, "model": model}
        body.update(extra)
        return self._request("POST", "/api/runs", body)

    # -- GET /api/models ----------------------------------------------------

    def test_list_models_has_builtins(self):
        status, data = self._request("GET", "/api/models")
        self.assertEqual(status, 200, data)
        by_id = {p["provider"]: p for p in data["providers"]}
        self.assertIn("suoxie", by_id)
        self.assertFalse(by_id["suoxie"]["custom"])
        self.assertIn("gpt-6.1-terra", by_id["suoxie"]["models"])
        self.assertEqual(data["defaults"],
                         {"provider": "suoxie", "model": "gpt-6.1-terra"})
        self.assertNotIn("apiKey", json.dumps(data))

    def test_add_and_list(self):
        pid = self._add_custom()
        self.assertEqual(pid, "custom-my-model")
        status, data = self._request("GET", "/api/models")
        self.assertEqual(status, 200, data)
        by_id = {p["provider"]: p for p in data["providers"]}
        info = by_id["custom-my-model"]
        self.assertTrue(info["custom"])
        self.assertTrue(info["key_configured"])
        self.assertEqual(info["key_source"], "memory")
        self.assertNotIn("test-key-abc123", json.dumps(data))

    def test_add_requires_key_source(self):
        status, data = self._request("POST", "/api/models", {
            "base_url": "https://custom.example/v1",
            "model": "my-model", "api": "openai-completions"})
        self.assertEqual(status, 400, data)
        self.assertIn("key", data["error"])

    def test_add_bad_url(self):
        status, data = self._request("POST", "/api/models", {
            "base_url": "ftp://x.example/v1", "model": "my-model",
            "key": "test-key-1"})
        self.assertEqual(status, 400, data)

    def test_delete_custom_and_builtin(self):
        pid = self._add_custom()
        status, data = self._request("DELETE", f"/api/models/{pid}")
        self.assertEqual(status, 200, data)
        status, data = self._request("GET", "/api/models")
        self.assertNotIn(pid, [p["provider"] for p in data["providers"]])
        status, data = self._request("DELETE", f"/api/models/{pid}")
        self.assertEqual(status, 404, data)
        status, data = self._request("DELETE", "/api/models/suoxie")
        self.assertEqual(status, 400, data)
        self.assertIn("内置", data["error"])

    # -- create run with a custom model --------------------------------------

    def test_create_run_custom_memory_key(self):
        pid = self._add_custom()
        status, data = self._create_run(pid, "my-model")
        self.assertEqual(status, 201, data)
        self.assertEqual(len(self.calls), 1)
        call = self.calls[0]
        argv = call["argv"]
        self.assertIn("--models-config", argv)
        models_path = Path(argv[argv.index("--models-config") + 1])
        self.assertTrue(models_path.is_file())
        text = models_path.read_text(encoding="utf-8")
        self.assertNotIn("test-key-abc123", text)
        merged = json.loads(text)
        self.assertEqual(
            merged["providers"][pid]["apiKey"],
            "$REVIEW4_CUSTOM_KEY_CUSTOM_MY_MODEL")
        self.assertIn("suoxie", merged["providers"])  # base kept
        self.assertNotIn("test-key-abc123", " ".join(argv))
        self.assertEqual(call["env_extra"],
                         {"REVIEW4_CUSTOM_KEY_CUSTOM_MY_MODEL": "test-key-abc123"})

    def test_create_run_custom_env_var(self):
        pid = self._add_custom(key=None, key_env_var="REVIEW4_TEST_CUSTOM_RUN")
        status, data = self._create_run(pid, "my-model")
        self.assertEqual(status, 400, data)
        self.assertIn("REVIEW4_TEST_CUSTOM_RUN", data["error"])
        with mock.patch.dict(os.environ,
                             {"REVIEW4_TEST_CUSTOM_RUN": "test-key-env"}):
            status, data = self._create_run(pid, "my-model")
        self.assertEqual(status, 201, data)
        call = self.calls[0]
        self.assertIn("--models-config", call["argv"])
        models_path = Path(call["argv"][call["argv"].index("--models-config") + 1])
        merged = json.loads(models_path.read_text(encoding="utf-8"))
        self.assertEqual(merged["providers"][pid]["apiKey"],
                         "$REVIEW4_TEST_CUSTOM_RUN")
        self.assertIsNone(call["env_extra"])  # child inherits serve env
        self.assertNotIn("test-key-env", " ".join(call["argv"]))

    def test_create_run_inline_key_after_restart(self):
        pid = self._add_custom()
        # Simulate a serve restart: a second server on the same runs
        # root sees the persisted config but no memory key.
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)
        server2 = create_server(0, self.runs_root, repo=self.repo)
        server2.spawn_review = self._fake_spawn
        port2 = server2.server_address[1]
        thread2 = threading.Thread(target=server2.serve_forever, daemon=True)
        thread2.start()
        self.server = server2
        self.port = port2
        self.thread = thread2
        status, data = self._create_run(pid, "my-model")
        self.assertEqual(status, 400, data)  # key lost on restart
        status, data = self._create_run(pid, "my-model",
                                        key="test-key-inline")
        self.assertEqual(status, 201, data)
        call = self.calls[0]
        self.assertEqual(call["env_extra"],
                         {"REVIEW4_CUSTOM_KEY_CUSTOM_MY_MODEL": "test-key-inline"})
        models_path = Path(call["argv"][call["argv"].index("--models-config") + 1])
        self.assertNotIn("test-key-inline",
                         models_path.read_text(encoding="utf-8"))

    def test_create_run_unknown_provider_passthrough(self):
        # Unknown providers still pass through to the runner, as before.
        status, data = self._create_run("p2", "m2")
        self.assertEqual(status, 201, data)
        call = self.calls[0]
        self.assertNotIn("--models-config", call["argv"])
        self.assertIsNone(call["env_extra"])

    def test_api_never_echoes_key(self):
        self._add_custom(key="test-key-never")
        for path in ("/api/models", "/api/runs"):
            status, data = self._request("GET", path)
            self.assertEqual(status, 200, data)
            self.assertNotIn("test-key-never", json.dumps(data))
        status, body = self._request("GET", "/")
        self.assertEqual(status, 200)
        self.assertNotIn("test-key-never", body.decode("utf-8"))

    def test_index_contains_model_section(self):
        status, body = self._request("GET", "/")
        self.assertEqual(status, 200)
        text = body.decode("utf-8")
        self.assertIn("模型", text)
        # 新工作台文案：模型页改叫“模型配置”，自定义服务只标“自定义”
        self.assertIn("模型配置", text)
        self.assertIn("自定义", text)
        self.assertIn('type="password"', text)


class TestTriggerAndGate(unittest.TestCase):
    def test_build_components_base_url(self):
        with tempfile.TemporaryDirectory() as tmp:
            config_path = Path(tmp) / "models.json"
            config_path.write_text(json.dumps({"providers": {
                "trig-p": {"baseUrl": "https://trig.example/v1",
                           "api": "openai-completions",
                           "apiKey": "$REVIEW4_TRIGGER_TEST_KEY",
                           "models": [{"id": "trig-model"}]}}}),
                encoding="utf-8")
            with mock.patch.dict(os.environ,
                                 {"REVIEW4_TRIGGER_TEST_KEY": "test-key-trig"}):
                _engine, reviewer, _ass, _snap = trigger.build_components(
                    "trig-p", "trig-model", models_config=str(config_path))
            self.assertEqual(reviewer.model_adapter.config.base_url,
                             "https://trig.example/v1")

    def test_gate_bundle_shows_base_url_not_key(self):
        reviewer = Reviewer(MockAdapter([{"content": "ok"}]))
        packet = diffparse.parse_diff(SAMPLE)
        bundle = gate.build_prompt_bundle(
            reviewer=reviewer, diff_text=SAMPLE,
            report={"items": [], "unknown": []}, mr_description=None,
            model_info={"provider": "custom-x", "model": "m",
                        "base_url": "https://g.example/v1"},
            packet=packet, unit={"unit_id": "unit-1", "kind": "full"})
        self.assertEqual(bundle["model"]["base_url"], "https://g.example/v1")
        self.assertEqual(bundle["model"]["provider"], "custom-x")
        self.assertNotIn("apiKey", json.dumps(bundle))


if __name__ == "__main__":
    unittest.main()
