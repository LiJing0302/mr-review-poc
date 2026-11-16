"""Tests for review4.model_adapter transport (stdlib unittest).

Covers the browser User-Agent on outgoing requests: Cloudflare-fronted
gateways (suoxie.codes) reject urllib's default "Python-urllib/..." UA
with error 1010. Uses a stubbed urlopen; no network.
"""
import io
import json
import os
import sys
import unittest
import urllib.error
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from review4.model_adapter import (
    ModelAdapter, ModelAdapterError, ModelConfig, estimate_tokens,
    load_models_config, normalize_usage, resolve_model)


def _config():
    return ModelConfig(provider="suoxie", model="gpt-6.1-terra",
                       base_url="https://suoxie.codes/v1",
                       api="openai-responses", api_key="test-key")


class _FakeResponse:
    def __init__(self, payload, content_type="application/json"):
        self._raw = json.dumps(payload).encode()
        self.headers = {"Content-Type": content_type}

    def read(self):
        return self._raw

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class TestTransportHeaders(unittest.TestCase):
    def test_browser_user_agent_sent(self):
        seen = {}

        def fake_urlopen(req, timeout=None):
            seen["ua"] = req.get_header("User-agent")
            seen["auth"] = req.get_header("Authorization")
            return _FakeResponse({"output": [
                {"type": "message",
                 "content": [{"type": "output_text", "text": "OK"}]}],
                "usage": {}})

        with mock.patch("urllib.request.urlopen", fake_urlopen):
            content, calls, usage = ModelAdapter(_config()).call(
                [{"role": "user", "content": "Reply with exactly: OK"}])
        self.assertEqual(content, "OK")
        self.assertIn("Mozilla/5.0", seen["ua"])
        self.assertNotIn("Python-urllib", seen["ua"])
        self.assertEqual(seen["auth"], "Bearer test-key")

    def test_http_error_surfaces_as_adapter_error(self):
        def fake_urlopen(req, timeout=None):
            raise urllib.error.HTTPError(
                req.full_url, 403, "Forbidden", {},
                io.BytesIO(b"error code: 1010"))

        with mock.patch("urllib.request.urlopen", fake_urlopen):
            with self.assertRaises(ModelAdapterError) as cm:
                ModelAdapter(_config()).call(
                    [{"role": "user", "content": "hi"}])
        self.assertIn("403", str(cm.exception))

    def test_truncated_chunked_response_is_adapter_error_not_crash(self):
        import http.client

        def fake_urlopen(req, timeout=None):
            raise http.client.IncompleteRead(
                partial=b'{"output": [', expected=10387)

        # No curl fallback for the direct _post_urllib path: it surfaces
        # the transport failure as _TransportError (a ModelAdapterError).
        from review4.model_adapter import _TransportError
        with mock.patch("urllib.request.urlopen", fake_urlopen):
            with self.assertRaises(_TransportError):
                ModelAdapter(_config())._post_urllib(
                    "https://suoxie.codes/v1/responses", b"{}", 30)


def _curl_ok_result(body_dict):
    import types
    raw = json.dumps(body_dict).encode()
    return types.SimpleNamespace(returncode=0, stdout=raw + b"\n200 application/json",
                                 stderr=b"")


class TestCurlFallback(unittest.TestCase):
    def setUp(self):
        self.body = {"output": [
            {"type": "message",
             "content": [{"type": "output_text", "text": "OK"}]}],
            "usage": {}}

    def test_urllib_truncation_falls_back_to_curl(self):
        import http.client

        seen = {}

        def fake_urlopen(req, timeout=None):
            raise http.client.IncompleteRead(partial=b"", expected=100)

        def fake_run(cmd, **kwargs):
            seen["cmd"] = cmd
            seen["input"] = kwargs.get("input")
            return _curl_ok_result(self.body)

        with mock.patch("urllib.request.urlopen", fake_urlopen), \
                mock.patch("subprocess.run", fake_run):
            content, calls, usage = ModelAdapter(_config()).call(
                [{"role": "user", "content": "Reply with exactly: OK"}])
        self.assertEqual(content, "OK")
        self.assertEqual(seen["cmd"][0], "curl")
        self.assertIn("https://suoxie.codes/v1/responses", seen["cmd"])
        self.assertIn(b"Reply with exactly", seen["input"])
        self.assertIn("--retry-all-errors", seen["cmd"])

    def test_curl_failure_after_urllib_truncation_is_adapter_error(self):
        import http.client
        import types

        def fake_urlopen(req, timeout=None):
            raise http.client.IncompleteRead(partial=b"", expected=100)

        def fake_run(cmd, **kwargs):
            return types.SimpleNamespace(returncode=18, stdout=b"",
                                         stderr=b"transfer closed")

        with mock.patch("urllib.request.urlopen", fake_urlopen), \
                mock.patch("subprocess.run", fake_run):
            with self.assertRaises(ModelAdapterError):
                ModelAdapter(_config()).call(
                    [{"role": "user", "content": "hi"}])

    def test_http_error_does_not_trigger_curl_fallback(self):
        def fake_urlopen(req, timeout=None):
            raise urllib.error.HTTPError(
                req.full_url, 403, "Forbidden", {},
                io.BytesIO(b"error code: 1010"))

        def fake_run(cmd, **kwargs):
            raise AssertionError("curl must not run for HTTP errors")

        with mock.patch("urllib.request.urlopen", fake_urlopen), \
                mock.patch("subprocess.run", fake_run):
            with self.assertRaises(ModelAdapterError) as cm:
                ModelAdapter(_config()).call(
                    [{"role": "user", "content": "hi"}])
        self.assertIn("403", str(cm.exception))

    def test_urllib_success_never_calls_curl(self):
        def fake_run(cmd, **kwargs):
            raise AssertionError("curl must not run when urllib succeeds")

        with mock.patch("urllib.request.urlopen",
                        lambda req, timeout=None: _FakeResponse(self.body)), \
                mock.patch("subprocess.run", fake_run):
            content, _, _ = ModelAdapter(_config()).call(
                [{"role": "user", "content": "hi"}])
        self.assertEqual(content, "OK")


class TestNormalizeUsage(unittest.TestCase):
    def test_responses_keys(self):
        u = normalize_usage({"input_tokens": 5000, "output_tokens": 200,
                             "total_tokens": 5200})
        self.assertEqual(u["input_tokens"], 5000)
        self.assertEqual(u["output_tokens"], 200)
        self.assertEqual(u["total_tokens"], 5200)

    def test_completions_keys(self):
        u = normalize_usage({"prompt_tokens": 100, "completion_tokens": 50})
        self.assertEqual(u["input_tokens"], 100)
        self.assertEqual(u["output_tokens"], 50)
        self.assertEqual(u["prompt_tokens"], 100)

    def test_empty_usage(self):
        self.assertEqual(normalize_usage({}),
                         {"input_tokens": 0, "output_tokens": 0})
        self.assertEqual(normalize_usage(None),
                         {"input_tokens": 0, "output_tokens": 0})


class TestEstimateTokens(unittest.TestCase):
    def test_chars_over_three(self):
        self.assertEqual(estimate_tokens(
            [{"role": "user", "content": "x" * 300}]), 100)

    def test_tool_calls_counted(self):
        self.assertGreater(estimate_tokens(
            [{"role": "assistant", "content": None,
              "tool_calls": [{"id": "1", "name": "get_report_page",
                              "arguments": {"page": 2}}]}]), 0)


class TestSamplingParams(unittest.TestCase):
    """samplingParams from models.json reach the completions payload.

    The dashscope qwen models ship with enable_thinking:false (the
    dashboard default); the adapter merges samplingParams top-level
    into every /chat/completions body, which is what DashScope
    accepts (verified against the live gateway 2026-11-16: the same
    body with stream:false + max_tokens returned 200 with no
    reasoning tokens).
    """

    def test_resolve_dashscope_qwen_thinking_off(self):
        path = Path(__file__).resolve().parents[1] / "examples" / "models.json"
        config = load_models_config(path)
        with mock.patch.dict(os.environ,
                             {"DASHSCOPE_API_KEY": "test-key-dashscope"}):
            for model in ("qwen3.6-plus", "qwen3.7-plus", "qwen3.8-flash"):
                resolved = resolve_model(config, "dashscope", model)
                self.assertEqual(resolved.sampling_params,
                                 {"enable_thinking": False})
                self.assertEqual(resolved.api, "openai-completions")
                self.assertEqual(resolved.max_tokens_field, "max_tokens")

    def test_completions_payload_carries_enable_thinking(self):
        seen = {}

        def fake_urlopen(req, timeout=None):
            seen["payload"] = json.loads(req.data.decode("utf-8"))
            return _FakeResponse(
                {"choices": [{"message": {"content": "OK",
                                          "role": "assistant"},
                              "finish_reason": "stop"}],
                 "usage": {"prompt_tokens": 1, "completion_tokens": 1}})

        cfg = ModelConfig(
            provider="dashscope", model="qwen3.6-plus",
            base_url="https://dashscope.aliyuncs.com/compatible-mode/v1",
            api="openai-completions", api_key="<redacted>",
            max_tokens=8192, max_tokens_field="max_tokens",
            sampling_params={"enable_thinking": False})
        with mock.patch("urllib.request.urlopen", fake_urlopen):
            content, calls, usage = ModelAdapter(cfg).call(
                [{"role": "user", "content": "Say hello."}])
        self.assertEqual(content, "OK")
        self.assertEqual(seen["payload"]["model"], "qwen3.6-plus")
        self.assertIs(seen["payload"]["enable_thinking"], False)
        self.assertIs(seen["payload"]["stream"], False)
        self.assertEqual(seen["payload"]["max_tokens"], 8192)


if __name__ == "__main__":
    unittest.main()
