"""Tests for editing built-in providers: review4.custom_models
overrides + serve PUT /api/models/<provider>, POST .../reset, and the
create-run flow with an overridden built-in.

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
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from review4 import custom_models as cm
from review4.custom_models import CustomModelStore
from review4.serve import create_server

BASE_CONFIG = {"providers": {
    "base-p": {"baseUrl": "https://base.example/v1",
               "api": "openai-completions", "apiKey": "$BASE_P_KEY",
               "verificationStructuredOutput": True,
               "models": [{"id": "base-model", "maxTokens": 100,
                           "contextWindow": 8000},
                          {"id": "base-model-2"}]},
    "plain-p": {"baseUrl": "https://plain.example/v1",
                "api": "openai-responses", "apiKey": "$PLAIN_P_KEY",
                "models": [{"id": "plain-model"}]}}}

THINK_CONFIG = {"providers": {
    "think-p": {"baseUrl": "https://think.example/v1",
                "api": "openai-completions", "apiKey": "$THINK_P_KEY",
                "models": [{"id": "think-model", "maxTokens": 100,
                            "samplingParams": {"enable_thinking": False}},
                           {"id": "plain-model"}]},
    "plain-p": {"baseUrl": "https://plain.example/v1",
                "api": "openai-completions", "apiKey": "$PLAIN_P_KEY",
                "models": [{"id": "plain-model"}]}}}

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


class TestBuiltinOverrides(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.runs_root = Path(self._tmp.name) / "runs"
        self.store = CustomModelStore(self.runs_root)

    def test_override_merges_effective_values(self):
        info = self.store.set_override(
            "base-p", BASE_CONFIG, base_url="https://new.example/v2",
            api="openai-responses", models=["base-model-2", "new-model"],
            key_env_var="REVIEW4_TEST_BASE_P")
        self.assertTrue(info["overridden"])
        self.assertEqual(sorted(info["overridden_fields"]),
                         ["api", "base_url", "key_env_var", "models"])
        self.assertEqual(info["base_url"], "https://new.example/v2")
        self.assertEqual(info["api"], "openai-responses")
        self.assertEqual(info["models"], ["base-model-2", "new-model"])
        self.assertEqual(info["key_env_var"], "REVIEW4_TEST_BASE_P")
        self.assertEqual(info["defaults"]["base_url"], "https://base.example/v1")
        self.assertEqual(info["defaults"]["models"],
                         ["base-model", "base-model-2"])
        # The base config dict itself is never mutated.
        self.assertEqual(BASE_CONFIG["providers"]["base-p"]["baseUrl"],
                         "https://base.example/v1")
        eff = self.store.effective_provider("base-p", BASE_CONFIG)
        self.assertEqual(eff["baseUrl"], "https://new.example/v2")
        self.assertEqual(eff["apiKey"], "$REVIEW4_TEST_BASE_P")
        self.assertEqual(eff["verificationStructuredOutput"], True)
        self.assertNotIn("test-key", json.dumps(self.store.path.read_text()))

    def test_override_models_preserve_entry_fields(self):
        self.store.set_override("base-p", BASE_CONFIG,
                                models=["base-model-2", "new-model"])
        eff = self.store.effective_provider("base-p", BASE_CONFIG)
        self.assertEqual(eff["models"],
                         [{"id": "base-model-2"},
                          {"id": "new-model"}])
        # base-model keeps its entry fields when it stays listed.
        self.store.set_override("base-p", BASE_CONFIG,
                                models=["base-model", "base-model-2"])
        eff = self.store.effective_provider("base-p", BASE_CONFIG)
        self.assertEqual(eff["models"][0],
                         {"id": "base-model", "maxTokens": 100,
                          "contextWindow": 8000})

    def test_override_partial_and_same_value_dropped(self):
        self.store.set_override("base-p", BASE_CONFIG,
                                base_url="https://new.example/v2")
        self.assertEqual(self.store.overridden_fields("base-p", BASE_CONFIG),
                         ["base_url"])
        # Submitting the built-in default value does not create an
        # override for that field.
        self.store.set_override("base-p", BASE_CONFIG,
                                base_url="https://base.example/v1")
        self.assertEqual(self.store.overridden_fields("base-p", BASE_CONFIG),
                         [])
        self.assertFalse(self.store.has_override("base-p"))

    def test_clear_override_restores_defaults_and_key(self):
        self.store.set_override("base-p", BASE_CONFIG,
                                base_url="https://new.example/v2",
                                key="test-key-override")
        self.assertTrue(self.store.has_override("base-p"))
        self.assertEqual(self.store.key_source("base-p", BASE_CONFIG)[0],
                         "memory")
        self.store.clear_override("base-p")
        self.assertFalse(self.store.has_override("base-p"))
        eff = self.store.effective_provider("base-p", BASE_CONFIG)
        self.assertEqual(eff["baseUrl"], "https://base.example/v1")
        self.assertEqual(self.store.overridden_fields("base-p", BASE_CONFIG),
                         [])
        with self.assertRaises(ValueError):
            self.store.clear_override("base-p")
        with self.assertRaises(ValueError):
            self.store.resolve_key("base-p", BASE_CONFIG)

    def test_builtin_memory_key_and_restart(self):
        self.store.set_key("base-p", "test-key-builtin", BASE_CONFIG)
        var, env_extra, source = self.store.resolve_key("base-p", BASE_CONFIG)
        self.assertEqual(var, "REVIEW4_CUSTOM_KEY_BASE_P")
        self.assertEqual(env_extra, {var: "test-key-builtin"})
        self.assertEqual(source, "memory")
        # A new store instance (serve restart) loses the memory key but
        # keeps the override; the env-var source then applies.
        fresh = CustomModelStore(self.runs_root)
        with mock.patch.dict(os.environ, {"BASE_P_KEY": ""}):
            with self.assertRaises(ValueError):
                fresh.resolve_key("base-p", BASE_CONFIG)
        with mock.patch.dict(os.environ, {"BASE_P_KEY": "test-key-env"}):
            var, env_extra, source = fresh.resolve_key("base-p", BASE_CONFIG)
        self.assertEqual((var, env_extra, source),
                         ("BASE_P_KEY", None, "env"))
        with mock.patch.dict(os.environ, {"BASE_P_KEY": ""}):
            with self.assertRaises(ValueError) as ctx:
                fresh.resolve_key("base-p", BASE_CONFIG)
            self.assertIn("BASE_P_KEY", str(ctx.exception))

    def test_builtin_override_env_var_wins(self):
        self.store.set_override("base-p", BASE_CONFIG,
                                key_env_var="REVIEW4_TEST_BASE_P2")
        with mock.patch.dict(os.environ,
                             {"REVIEW4_TEST_BASE_P2": "test-key-env2",
                              "BASE_P_KEY": "test-key-env"}):
            var, env_extra, source = self.store.resolve_key(
                "base-p", BASE_CONFIG)
        self.assertEqual((var, env_extra, source),
                         ("REVIEW4_TEST_BASE_P2", None, "env"))

    def test_merged_config_builtin_overridden(self):
        self.store.set_override("base-p", BASE_CONFIG,
                                base_url="https://new.example/v2",
                                key="test-key-abc123")
        merged = self.store.merged_config(BASE_CONFIG, "base-p")
        prov = merged["providers"]["base-p"]
        self.assertEqual(prov["baseUrl"], "https://new.example/v2")
        self.assertEqual(prov["apiKey"], "$REVIEW4_CUSTOM_KEY_BASE_P")
        self.assertEqual(prov["models"][0]["maxTokens"], 100)
        self.assertNotIn("test-key-abc123", json.dumps(merged))
        # The other provider is untouched.
        self.assertEqual(merged["providers"]["plain-p"],
                         BASE_CONFIG["providers"]["plain-p"])

    def test_merged_config_builtin_without_override_raises(self):
        # No override and no memory key: nothing to merge, the base
        # config's $VAR is the right key source.
        with self.assertRaises(ValueError):
            self.store.merged_config(BASE_CONFIG, "base-p")
        with self.assertRaises(ValueError):
            self.store.merged_config(BASE_CONFIG, "no-such-provider")

    def test_merged_config_builtin_memory_key_without_override(self):
        # With a memory key but no override the merge IS needed: it
        # redirects apiKey to the memory-key var, otherwise a child
        # would read the built-in $VAR (unset) and fail at adapter
        # init. No key value may appear in the merged config.
        self.store.set_key("base-p", "test-key-abc123", BASE_CONFIG)
        merged = self.store.merged_config(BASE_CONFIG, "base-p")
        prov = merged["providers"]["base-p"]
        self.assertEqual(prov["apiKey"], "$REVIEW4_CUSTOM_KEY_BASE_P")
        self.assertEqual(prov["baseUrl"], "https://base.example/v1")
        self.assertEqual(prov["models"][0]["maxTokens"], 100)
        self.assertNotIn("test-key-abc123", json.dumps(merged))

    def test_override_persists_across_store_instances(self):
        self.store.set_override("base-p", BASE_CONFIG,
                                base_url="https://new.example/v2",
                                key="test-key-abc123")
        fresh = CustomModelStore(self.runs_root)
        self.assertEqual(fresh.overridden_fields("base-p", BASE_CONFIG),
                         ["base_url"])
        self.assertEqual(fresh.key_source("base-p", BASE_CONFIG),
                         ("env", "BASE_P_KEY"))  # memory key is gone
        self.assertNotIn("test-key-abc123",
                         fresh.path.read_text(encoding="utf-8"))

    def test_update_custom(self):
        rec = self.store.add(base_url="https://custom.example/v1",
                             model_id="my-model", key="test-key-1")
        pid = rec["provider_id"]
        info = self.store.update_custom(
            pid, base_url="https://custom2.example/v1",
            models="my-model, other-model", api="openai-responses",
            key_env_var="REVIEW4_TEST_CUSTOM_EDIT", key="test-key-2")
        self.assertEqual(info["base_url"], "https://custom2.example/v1")
        self.assertEqual(info["models"], ["my-model", "other-model"])
        self.assertEqual(info["api"], "openai-responses")
        self.assertEqual(info["key_env_var"], "REVIEW4_TEST_CUSTOM_EDIT")
        self.assertEqual(info["key_source"], "memory")
        var, env_extra, source = self.store.resolve_key(pid)
        self.assertEqual(env_extra, {var: "test-key-2"})
        self.assertNotIn("test-key-2",
                         self.store.path.read_text(encoding="utf-8"))
        with self.assertRaises(ValueError):
            self.store.update_custom("custom-nope", base_url="https://x/v1")

    def test_set_key_unknown_provider_raises(self):
        with self.assertRaises(ValueError):
            self.store.set_key("no-such-provider", "test-key-1", BASE_CONFIG)
        with self.assertRaises(ValueError):
            self.store.set_override("no-such-provider", BASE_CONFIG,
                                    base_url="https://x.example/v1")


class TestThinkingOverride(unittest.TestCase):
    """The provider-level thinking switch (custom_models overrides)."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.runs_root = Path(self._tmp.name) / "runs"
        self.store = CustomModelStore(self.runs_root)

    def test_thinking_default_off_and_applicable_models(self):
        info = self.store.public_provider_info("think-p", THINK_CONFIG)
        self.assertEqual(info["thinking"], False)
        self.assertEqual(info["thinking_models"], ["think-model"])
        self.assertEqual(info["defaults"]["thinking"], False)
        self.assertFalse(info["overridden"])
        eff = self.store.effective_provider("think-p", THINK_CONFIG)
        self.assertEqual(
            eff["models"][0]["samplingParams"], {"enable_thinking": False})
        self.assertEqual(eff["models"][0]["maxTokens"], 100)
        self.assertNotIn("samplingParams", eff["models"][1])
        # A provider with no thinking model reports None.
        plain = self.store.public_provider_info("plain-p", THINK_CONFIG)
        self.assertIsNone(plain["thinking"])
        self.assertEqual(plain["thinking_models"], [])

    def test_thinking_on_applies_only_to_applicable_models(self):
        info = self.store.set_override("think-p", THINK_CONFIG, thinking=True)
        self.assertEqual(info["thinking"], True)
        self.assertTrue(info["overridden"])
        self.assertEqual(info["overridden_fields"], ["thinking"])
        eff = self.store.effective_provider("think-p", THINK_CONFIG)
        self.assertEqual(
            eff["models"][0]["samplingParams"], {"enable_thinking": True})
        self.assertEqual(eff["models"][0]["maxTokens"], 100)
        self.assertNotIn("samplingParams", eff["models"][1])
        # The merged config a review child reads carries it too.
        self.store.set_key("think-p", "test-key-abc123", THINK_CONFIG)
        merged = self.store.merged_config(THINK_CONFIG, "think-p")
        prov = merged["providers"]["think-p"]
        self.assertEqual(
            prov["models"][0]["samplingParams"], {"enable_thinking": True})
        self.assertNotIn("test-key-abc123", json.dumps(merged))

    def test_thinking_back_to_default_prunes_override(self):
        self.store.set_override("think-p", THINK_CONFIG, thinking=True)
        self.assertTrue(self.store.has_override("think-p"))
        self.store.set_override("think-p", THINK_CONFIG, thinking=False)
        self.assertFalse(self.store.has_override("think-p"))
        self.assertEqual(
            self.store.overridden_fields("think-p", THINK_CONFIG), [])
        eff = self.store.effective_provider("think-p", THINK_CONFIG)
        self.assertEqual(
            eff["models"][0]["samplingParams"], {"enable_thinking": False})

    def test_thinking_rejected_without_switch_or_bad_type(self):
        with self.assertRaises(ValueError):
            self.store.set_override("plain-p", THINK_CONFIG, thinking=True)
        with self.assertRaises(ValueError):
            self.store.set_override("think-p", THINK_CONFIG,
                                    thinking="true")

    def test_thinking_persists_and_clear_restores_default(self):
        self.store.set_override("think-p", THINK_CONFIG, thinking=True)
        fresh = CustomModelStore(self.runs_root)
        self.assertEqual(
            fresh.public_provider_info("think-p", THINK_CONFIG)["thinking"],
            True)
        fresh.clear_override("think-p")
        self.assertEqual(
            fresh.public_provider_info("think-p", THINK_CONFIG)["thinking"],
            False)


class TestEditEndpoint(unittest.TestCase):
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

    def _get_models(self):
        status, data = self._request("GET", "/api/models")
        self.assertEqual(status, 200, data)
        return {p["provider"]: p for p in data["providers"]}

    def _create_run(self, provider, model, **extra):
        body = {"mode": "merge", "merge_sha": self.merge,
                "provider": provider, "model": model}
        body.update(extra)
        return self._request("POST", "/api/runs", body)

    def _put_edit(self, provider, **body):
        return self._request("PUT", f"/api/models/{provider}", body)

    # -- GET /api/models: effective values, overrides, defaults ----------

    def test_list_shows_builtin_defaults(self):
        by_id = self._get_models()
        info = by_id["suoxie"]
        self.assertFalse(info["custom"])
        self.assertEqual(info["base_url"], "https://suoxie.codes/v1")
        self.assertEqual(info["api"], "openai-responses")
        self.assertEqual(info["models"], ["gpt-6.1-terra"])
        self.assertFalse(info["overridden"])
        self.assertEqual(info["overridden_fields"], [])
        self.assertEqual(info["defaults"]["base_url"],
                         "https://suoxie.codes/v1")
        self.assertEqual(info["defaults"]["key_env_var"], "SUOXIE_API_KEY")
        self.assertNotIn("apiKey", json.dumps(by_id))

    # -- thinking switch (dashscope qwen, real models.json) ---------------

    def test_list_shows_dashscope_thinking_off(self):
        by_id = self._get_models()
        info = by_id["dashscope"]
        self.assertEqual(info["thinking"], False)
        self.assertEqual(info["thinking_models"],
                         ["qwen3.6-plus", "qwen3.7-plus", "qwen3.8-flash"])
        self.assertEqual(info["defaults"]["thinking"], False)
        self.assertFalse(info["overridden"])
        # suoxie models do not declare the switch.
        self.assertIsNone(by_id["suoxie"]["thinking"])
        self.assertEqual(by_id["suoxie"]["thinking_models"], [])

    def test_edit_dashscope_thinking_on_then_off_prunes(self):
        status, data = self._put_edit("dashscope", thinking=True)
        self.assertEqual(status, 200, data)
        info = data["provider"]
        self.assertEqual(info["thinking"], True)
        self.assertTrue(info["overridden"])
        self.assertEqual(info["overridden_fields"], ["thinking"])
        by_id = self._get_models()
        self.assertEqual(by_id["dashscope"]["thinking"], True)
        # Back to the built-in default (off) drops the override.
        status, data = self._put_edit("dashscope", thinking=False)
        self.assertEqual(status, 200, data)
        self.assertEqual(data["provider"]["thinking"], False)
        self.assertFalse(data["provider"]["overridden"])
        self.assertEqual(data["provider"]["overridden_fields"], [])

    def test_edit_thinking_rejected_for_suoxie_and_bad_type(self):
        status, data = self._put_edit("suoxie", thinking=True)
        self.assertEqual(status, 400, data)
        status, data = self._put_edit("dashscope", thinking="true")
        self.assertEqual(status, 400, data)

    # -- PUT /api/models/<provider> ----------------------------------------

    def test_edit_builtin_persists_override_and_key(self):
        status, data = self._put_edit(
            "suoxie", base_url="https://suoxie-new.example/v1",
            key="test-key-edit")
        self.assertEqual(status, 200, data)
        info = data["provider"]
        self.assertEqual(info["base_url"], "https://suoxie-new.example/v1")
        self.assertTrue(info["overridden"])
        self.assertEqual(info["overridden_fields"], ["base_url"])
        self.assertEqual(info["key_source"], "memory")
        self.assertTrue(info["key_configured"])
        self.assertNotIn("test-key-edit", json.dumps(data))
        # The persisted file has the override but no key.
        text = self.server.custom_models.path.read_text(encoding="utf-8")
        self.assertIn("suoxie", text)
        self.assertNotIn("test-key-edit", text)
        # A fresh GET shows the effective value and the marker.
        by_id = self._get_models()
        self.assertEqual(by_id["suoxie"]["base_url"],
                         "https://suoxie-new.example/v1")
        self.assertEqual(by_id["suoxie"]["defaults"]["base_url"],
                         "https://suoxie.codes/v1")

    def test_edit_builtin_bad_values(self):
        status, data = self._put_edit("suoxie", base_url="ftp://x/v1")
        self.assertEqual(status, 400, data)
        status, data = self._put_edit("suoxie", api="openai-foo")
        self.assertEqual(status, 400, data)
        status, data = self._put_edit("no-such-provider",
                                      base_url="https://x.example/v1")
        self.assertEqual(status, 404, data)

    def test_edit_builtin_clear_models_override(self):
        # An empty models list clears that override field (back to
        # the built-in default); it is not an error for built-ins.
        self._put_edit("suoxie", models=["other-model"])
        by_id = self._get_models()
        self.assertEqual(by_id["suoxie"]["models"], ["other-model"])
        self.assertEqual(by_id["suoxie"]["overridden_fields"], ["models"])
        status, data = self._put_edit("suoxie", models=[])
        self.assertEqual(status, 200, data)
        self.assertEqual(data["provider"]["models"], ["gpt-6.1-terra"])
        self.assertEqual(data["provider"]["overridden_fields"], [])

    def test_edit_custom(self):
        status, data = self._request("POST", "/api/models", {
            "base_url": "https://custom.example/v1", "model": "my-model",
            "api": "openai-completions", "key": "test-key-1"})
        self.assertEqual(status, 201, data)
        pid = data["provider"]["provider"]
        status, data = self._put_edit(
            pid, base_url="https://custom2.example/v1",
            models=["my-model", "other"], key="test-key-2")
        self.assertEqual(status, 200, data)
        self.assertEqual(data["provider"]["base_url"],
                         "https://custom2.example/v1")
        self.assertEqual(data["provider"]["models"],
                         ["my-model", "other"])
        self.assertEqual(data["provider"]["key_source"], "memory")
        self.assertNotIn("test-key-2", json.dumps(data))

    def test_edit_builtin_env_var_and_clear(self):
        status, data = self._put_edit(
            "suoxie", key_env_var="REVIEW4_TEST_SUOXIE_EDIT")
        self.assertEqual(status, 200, data)
        self.assertEqual(data["provider"]["key_env_var"],
                         "REVIEW4_TEST_SUOXIE_EDIT")
        self.assertEqual(data["provider"]["overridden_fields"],
                         ["key_env_var"])
        # Clearing the env var field falls back to the built-in default.
        status, data = self._put_edit("suoxie", key_env_var="")
        self.assertEqual(status, 200, data)
        self.assertEqual(data["provider"]["key_env_var"], "SUOXIE_API_KEY")
        self.assertEqual(data["provider"]["overridden_fields"], [])

    # -- POST /api/models/<provider>/reset ---------------------------------

    def test_reset_builtin(self):
        self._put_edit("suoxie", base_url="https://suoxie-new.example/v1",
                       key="test-key-edit")
        by_id = self._get_models()
        self.assertTrue(by_id["suoxie"]["overridden"])
        status, data = self._request(
            "POST", "/api/models/suoxie/reset")
        self.assertEqual(status, 200, data)
        info = data["provider"]
        self.assertFalse(info["overridden"])
        self.assertEqual(info["base_url"], "https://suoxie.codes/v1")
        self.assertEqual(info["key_source"], "none")
        # Resetting again (nothing overridden) is a 400.
        status, data = self._request("POST", "/api/models/suoxie/reset")
        self.assertEqual(status, 400, data)
        # A custom provider has no "reset".
        status, data = self._request("POST", "/api/models", {
            "base_url": "https://custom.example/v1", "model": "my-model",
            "key": "test-key-1"})
        pid = data["provider"]["provider"]
        status, data = self._request("POST", f"/api/models/{pid}/reset")
        self.assertEqual(status, 400, data)
        status, data = self._request(
            "POST", "/api/models/no-such/reset")
        self.assertEqual(status, 404, data)

    # -- create run with a built-in -----------------------------------------

    def test_create_run_builtin_no_key_is_400(self):
        with mock.patch.dict(os.environ, {"SUOXIE_API_KEY": ""}):
            status, data = self._create_run("suoxie", "gpt-6.1-terra")
        self.assertEqual(status, 400, data)
        self.assertIn("key", data["error"])
        self.assertEqual(len(self.calls), 0)

    def test_create_run_builtin_env_key_no_merged_config(self):
        with mock.patch.dict(os.environ,
                             {"SUOXIE_API_KEY": "test-key-env"}):
            status, data = self._create_run("suoxie", "gpt-6.1-terra")
        self.assertEqual(status, 201, data)
        call = self.calls[0]
        self.assertNotIn("--models-config", call["argv"])
        self.assertIsNone(call["env_extra"])

    def test_create_run_builtin_inline_key(self):
        # A built-in with an inline (memory) key now gets a merged
        # config: without it the child would read the built-in $VAR
        # (unset here) and fail at adapter init. The merge redirects
        # apiKey to the memory-key var; the key itself only travels
        # in the child env, never in argv or the config file.
        with mock.patch.dict(os.environ, {"SUOXIE_API_KEY": ""}):
            status, data = self._create_run(
                "suoxie", "gpt-6.1-terra", key="test-key-inline")
        self.assertEqual(status, 201, data)
        call = self.calls[0]
        self.assertIn("--models-config", call["argv"])
        models_path = Path(call["argv"][call["argv"].index("--models-config") + 1])
        text = models_path.read_text(encoding="utf-8")
        self.assertNotIn("test-key-inline", text)
        merged = json.loads(text)
        self.assertEqual(merged["providers"]["suoxie"]["apiKey"],
                         "$REVIEW4_CUSTOM_KEY_SUOXIE")
        self.assertNotIn("test-key-inline", " ".join(call["argv"]))
        self.assertEqual(call["env_extra"],
                         {"REVIEW4_CUSTOM_KEY_SUOXIE": "test-key-inline"})

    def test_create_run_builtin_overridden_memory_key(self):
        self._put_edit("suoxie", base_url="https://suoxie-new.example/v1",
                       key="test-key-override")
        status, data = self._create_run("suoxie", "gpt-6.1-terra")
        self.assertEqual(status, 201, data)
        call = self.calls[0]
        self.assertIn("--models-config", call["argv"])
        models_path = Path(call["argv"][call["argv"].index("--models-config") + 1])
        text = models_path.read_text(encoding="utf-8")
        self.assertNotIn("test-key-override", text)
        merged = json.loads(text)
        prov = merged["providers"]["suoxie"]
        self.assertEqual(prov["baseUrl"], "https://suoxie-new.example/v1")
        self.assertEqual(prov["apiKey"], "$REVIEW4_CUSTOM_KEY_SUOXIE")
        self.assertEqual(prov["api"], "openai-responses")
        self.assertEqual(prov["models"][0]["id"], "gpt-6.1-terra")
        self.assertEqual(prov["models"][0]["maxTokens"], 8192)
        self.assertIn("haier-internal", merged["providers"])
        self.assertNotIn("test-key-override", " ".join(call["argv"]))
        self.assertEqual(call["env_extra"],
                         {"REVIEW4_CUSTOM_KEY_SUOXIE": "test-key-override"})

    def test_create_run_builtin_overridden_env_key(self):
        self._put_edit("suoxie", base_url="https://suoxie-new.example/v1",
                       key_env_var="REVIEW4_TEST_SUOXIE_RUN")
        with mock.patch.dict(os.environ, {"SUOXIE_API_KEY": ""}):
            status, data = self._create_run("suoxie", "gpt-6.1-terra")
        self.assertEqual(status, 400, data)
        self.assertIn("REVIEW4_TEST_SUOXIE_RUN", data["error"])
        with mock.patch.dict(os.environ,
                             {"REVIEW4_TEST_SUOXIE_RUN": "test-key-env"}):
            status, data = self._create_run("suoxie", "gpt-6.1-terra")
        self.assertEqual(status, 201, data)
        call = self.calls[0]
        models_path = Path(call["argv"][call["argv"].index("--models-config") + 1])
        merged = json.loads(models_path.read_text(encoding="utf-8"))
        self.assertEqual(merged["providers"]["suoxie"]["apiKey"],
                         "$REVIEW4_TEST_SUOXIE_RUN")
        self.assertIsNone(call["env_extra"])

    def test_create_run_dashscope_thinking_override_reaches_child(self):
        # Thinking on (via the dashboard switch) flows into the merged
        # config the review child reads; the default is off.
        self._put_edit("dashscope", thinking=True)
        with mock.patch.dict(os.environ,
                             {"DASHSCOPE_API_KEY": "test-key-env"}):
            status, data = self._create_run("dashscope", "qwen3.6-plus")
        self.assertEqual(status, 201, data)
        call = self.calls[0]
        self.assertIn("--models-config", call["argv"])
        models_path = Path(call["argv"][call["argv"].index("--models-config") + 1])
        merged = json.loads(models_path.read_text(encoding="utf-8"))
        qwen = merged["providers"]["dashscope"]["models"][0]
        self.assertEqual(qwen["id"], "qwen3.6-plus")
        self.assertEqual(qwen["samplingParams"], {"enable_thinking": True})
        self.assertIsNone(call["env_extra"])

    def test_create_run_builtin_unknown_model_is_400(self):
        with mock.patch.dict(os.environ,
                             {"SUOXIE_API_KEY": "test-key-env"}):
            status, data = self._create_run("suoxie", "no-such-model")
        self.assertEqual(status, 400, data)
        self.assertIn("no-such-model", data["error"])
        self.assertEqual(len(self.calls), 0)

    # -- key never leaks ------------------------------------------------------

    def test_api_never_echoes_key(self):
        self._put_edit("suoxie", key="test-key-never")
        status, data = self._request("GET", "/api/models")
        self.assertEqual(status, 200, data)
        self.assertNotIn("test-key-never", json.dumps(data))
        status, body = self._request("GET", "/")
        self.assertEqual(status, 200)
        self.assertNotIn("test-key-never", body.decode("utf-8"))

    def test_index_contains_edit_ui(self):
        status, body = self._request("GET", "/")
        self.assertEqual(status, 200)
        text = body.decode("utf-8")
        self.assertIn("管理模型服务", text)
        self.assertIn("恢复默认", text)
        self.assertIn("密钥已配置", text)
        self.assertIn('type="password"', text)


if __name__ == "__main__":
    unittest.main()
