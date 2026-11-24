"""Tests for review4.model_adapter and review4.reviewer (stdlib unittest).

Model tests use a local mock HTTP server (same pattern as
tests/test_pipeline.py: BaseHTTPRequestHandler simulating a provider).
No real model API is called. Reviewer tests use MockAdapter.
"""
import hashlib
import json
import os
import sys
import threading
import time
import types
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from review4 import diffparse, hunk_evidence, model_adapter, reviewer, schemas


# ---------------------------------------------------------------- mock provider

class _MockProviderHandler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length else b""
        try:
            payload = json.loads(raw.decode("utf-8")) if raw else {}
        except ValueError:
            payload = {}
        self.server.requests.append(
            (self.path, payload, dict(self.headers.items())))
        if getattr(self.server, "fail_with", None):
            status, body = self.server.fail_with
            data = body.encode() if isinstance(body, str) else body
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
            return
        reply = self._next_reply()
        if self.path.endswith("/chat/completions"):
            self._reply_completions(reply)
        elif self.path.endswith("/responses"):
            self._reply_responses(reply)
        else:
            self.send_response(404)
            self.end_headers()

    def _next_reply(self):
        replies = self.server.replies
        if replies:
            return replies.pop(0)
        return {"content": "", "tool_calls": [], "usage": {}}

    def _tool_calls_json(self, reply):
        return [{"id": tc.get("id", f"call-{i}"), "type": "function",
                 "function": {"name": tc.get("name", ""),
                              "arguments": json.dumps(tc.get("arguments") or {},
                                                     ensure_ascii=False)}}
                for i, tc in enumerate(reply.get("tool_calls") or [])]

    def _send(self, body: bytes, ctype: str):
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _reply_completions(self, reply):
        content = reply.get("content")
        tool_calls = self._tool_calls_json(reply)
        if getattr(self.server, "sse", False):
            delta = {}
            if content is not None:
                delta["content"] = content
            if tool_calls:
                delta["tool_calls"] = [
                    dict(tc, index=i) for i, tc in enumerate(tool_calls)]
            chunk = {"id": "test", "object": "chat.completion.chunk", "created": 1,
                     "model": "fake",
                     "choices": [{"index": 0, "delta": delta,
                                  "finish_reason": "tool_calls" if tool_calls else "stop"}]}
            body = ("data: " + json.dumps(chunk, ensure_ascii=False)
                    + "\n\ndata: [DONE]\n\n").encode()
            self._send(body, "text/event-stream")
            return
        msg = {}
        if content is not None:
            msg["content"] = content
        if tool_calls:
            msg["tool_calls"] = tool_calls
        body = json.dumps(
            {"id": "test", "object": "chat.completion", "created": 1, "model": "fake",
             "choices": [{"index": 0, "message": msg,
                          "finish_reason": "tool_calls" if tool_calls else "stop"}],
             "usage": reply.get("usage") or {}}, ensure_ascii=False).encode()
        self._send(body, "application/json")

    def _reply_responses(self, reply):
        output = []
        content = reply.get("content")
        if content is not None:
            output.append({"type": "message", "role": "assistant",
                           "content": [{"type": "output_text", "text": content}]})
        for i, tc in enumerate(reply.get("tool_calls") or []):
            output.append({"type": "function_call",
                           "call_id": tc.get("id", f"call-{i}"),
                           "name": tc.get("name", ""),
                           "arguments": json.dumps(tc.get("arguments") or {},
                                                  ensure_ascii=False)})
        body = json.dumps({"id": "resp-1", "object": "response", "model": "fake",
                           "output": output, "usage": reply.get("usage") or {}},
                          ensure_ascii=False).encode()
        self._send(body, "application/json")


def _start_server(**attrs):
    server = ThreadingHTTPServer(("127.0.0.1", 0), _MockProviderHandler)
    server.requests = []
    server.replies = []
    server.sse = False
    server.fail_with = None
    for k, v in attrs.items():
        setattr(server, k, v)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


def _adapter_for(server, api="openai-completions", **overrides):
    kwargs = {"provider": "mock", "model": "fake",
              "base_url": f"http://127.0.0.1:{server.server_address[1]}/v1",
              "api": api, "api_key": "fake", "max_tokens": 8192}
    kwargs.update(overrides)
    cfg = model_adapter.ModelConfig(**kwargs)
    return model_adapter.ModelAdapter(cfg)


# ---------------------------------------------------------------- model adapter

class TestModelAdapterCompletions(unittest.TestCase):
    def setUp(self):
        self.server = _start_server()
        self.addCleanup(self.server.shutdown)
        self.addCleanup(self.server.server_close)

    def test_json_basic_and_payload(self):
        self.server.replies = [{"content": "hello",
                                "usage": {"prompt_tokens": 10, "completion_tokens": 5,
                                          "total_tokens": 15}}]
        ad = _adapter_for(self.server)
        content, tool_calls, usage = ad.call([{"role": "user", "content": "hi"}])
        self.assertEqual(content, "hello")
        self.assertEqual(tool_calls, [])
        self.assertEqual(usage["total_tokens"], 15)
        path, payload, headers = self.server.requests[0]
        self.assertEqual(path, "/v1/chat/completions")
        self.assertEqual(payload["model"], "fake")
        self.assertEqual(payload["messages"], [{"role": "user", "content": "hi"}])
        self.assertIs(payload["stream"], False)
        self.assertEqual(payload["max_tokens"], 8192)
        self.assertEqual(headers.get("Authorization"), "Bearer fake")

    def test_max_tokens_field_compat(self):
        self.server.replies = [{"content": "ok"}]
        ad = _adapter_for(self.server, max_tokens_field="max_completion_tokens")
        ad.call([{"role": "user", "content": "hi"}])
        payload = self.server.requests[0][1]
        self.assertEqual(payload["max_completion_tokens"], 8192)
        self.assertNotIn("max_tokens", payload)

    def test_no_max_tokens_when_unset(self):
        self.server.replies = [{"content": "ok"}]
        ad = _adapter_for(self.server, max_tokens=None)
        ad.call([{"role": "user", "content": "hi"}])
        payload = self.server.requests[0][1]
        self.assertNotIn("max_tokens", payload)
        self.assertNotIn("max_completion_tokens", payload)

    def test_sampling_params_merged(self):
        self.server.replies = [{"content": "ok"}]
        ad = _adapter_for(self.server, sampling_params={
            "temperature": 0.5,
            "chat_template_kwargs": {"enable_thinking": True}})
        ad.call([{"role": "user", "content": "hi"}])
        payload = self.server.requests[0][1]
        self.assertEqual(payload["temperature"], 0.5)
        self.assertEqual(payload["chat_template_kwargs"], {"enable_thinking": True})

    def test_tools_returned_and_sent(self):
        self.server.replies = [{"content": None,
                                "tool_calls": [{"id": "c1", "name": "get_report_page",
                                                "arguments": {"page": 2}}]}]
        ad = _adapter_for(self.server)
        tools = [{"type": "function",
                  "function": {"name": "get_report_page", "description": "d",
                               "parameters": {"type": "object",
                                            "properties": {"page": {"type": "integer"}}}}}]
        content, tool_calls, _ = ad.call([{"role": "user", "content": "hi"}], tools=tools)
        self.assertIsNone(content)
        self.assertEqual(len(tool_calls), 1)
        self.assertEqual(tool_calls[0]["name"], "get_report_page")
        self.assertEqual(tool_calls[0]["arguments"], {"page": 2})
        self.assertEqual(tool_calls[0]["id"], "c1")
        self.assertEqual(self.server.requests[0][1]["tools"], tools)

    def test_sse_fallback(self):
        self.server.sse = True
        self.server.replies = [{"content": "hel",
                                "tool_calls": [{"id": "c9", "name": "spot_check",
                                                "arguments": {"anchor": "U-001"}}]}]
        ad = _adapter_for(self.server)
        content, tool_calls, _ = ad.call([{"role": "user", "content": "hi"}])
        self.assertEqual(content, "hel")
        self.assertEqual(len(tool_calls), 1)
        self.assertEqual(tool_calls[0]["name"], "spot_check")
        self.assertEqual(tool_calls[0]["arguments"], {"anchor": "U-001"})

    def test_response_format_passthrough_and_wrap(self):
        self.server.replies = [{"content": "{}"}, {"content": "{}"}]
        ad = _adapter_for(self.server)
        fmt = {"type": "json_schema",
               "json_schema": {"name": "review_verdicts", "schema": {"type": "object"}}}
        ad.call([{"role": "user", "content": "hi"}], response_format=fmt)
        self.assertEqual(self.server.requests[0][1]["response_format"], fmt)
        ad.call([{"role": "user", "content": "hi"}],
                response_format={"name": "x", "schema": {"type": "object"}})
        self.assertEqual(self.server.requests[1][1]["response_format"],
                         {"type": "json_schema",
                          "json_schema": {"name": "x", "schema": {"type": "object"}}})

    def test_http_error(self):
        self.server.fail_with = (500, '{"error": "boom"}')
        ad = _adapter_for(self.server)
        with self.assertRaises(model_adapter.ModelAdapterError) as cm:
            ad.call([{"role": "user", "content": "hi"}])
        self.assertIn("500", str(cm.exception))


class TestModelAdapterResponses(unittest.TestCase):
    def setUp(self):
        self.server = _start_server()
        self.addCleanup(self.server.shutdown)
        self.addCleanup(self.server.server_close)

    def test_basic_and_payload(self):
        self.server.replies = [{"content": "done",
                                "usage": {"prompt_tokens": 3, "completion_tokens": 2}}]
        ad = _adapter_for(self.server, api="openai-responses",
                          sampling_params={"temperature": 0.7,
                                           "chat_template_kwargs": {"enable_thinking": True}})
        content, tool_calls, usage = ad.call([{"role": "user", "content": "hi"}])
        self.assertEqual(content, "done")
        self.assertEqual(tool_calls, [])
        self.assertEqual(usage["completion_tokens"], 2)
        path, payload, _ = self.server.requests[0]
        self.assertEqual(path, "/v1/responses")
        self.assertEqual(payload["input"], [{"role": "user", "content": "hi"}])
        self.assertEqual(payload["max_output_tokens"], 8192)
        self.assertEqual(payload["temperature"], 0.7)
        self.assertNotIn("chat_template_kwargs", payload)

    def test_function_call_and_tool_conversion(self):
        self.server.replies = [{"content": None,
                                "tool_calls": [{"id": "fc1", "name": "spot_check",
                                                "arguments": {"anchor": "U-001", "kind": "rg"}}]}]
        ad = _adapter_for(self.server, api="openai-responses")
        tools = [{"type": "function",
                  "function": {"name": "spot_check", "description": "d",
                               "parameters": {"type": "object"}}}]
        content, tool_calls, _ = ad.call([{"role": "user", "content": "hi"}], tools=tools)
        self.assertIsNone(content)
        self.assertEqual(tool_calls[0]["name"], "spot_check")
        self.assertEqual(tool_calls[0]["arguments"], {"anchor": "U-001", "kind": "rg"})
        self.assertEqual(tool_calls[0]["id"], "fc1")
        sent_tools = self.server.requests[0][1]["tools"]
        self.assertEqual(sent_tools, [{"type": "function", "name": "spot_check",
                                       "description": "d",
                                       "parameters": {"type": "object"}}])

    def test_response_format_converted_to_text_format(self):
        self.server.replies = [{"content": "{}"}]
        ad = _adapter_for(self.server, api="openai-responses")
        ad.call([{"role": "user", "content": "hi"}],
                response_format={"type": "json_schema",
                                 "json_schema": {"name": "review_verdicts",
                                                 "schema": {"type": "object"}}})
        self.assertEqual(self.server.requests[0][1]["text"],
                         {"format": {"type": "json_schema", "name": "review_verdicts",
                                     "schema": {"type": "object"}}})

    def test_chat_history_converted_to_responses_input(self):
        self.server.replies = [{"content": "ok"}]
        ad = _adapter_for(self.server, api="openai-responses")
        messages = [
            {"role": "system", "content": "sys"},
            {"role": "user", "content": "hi"},
            {"role": "assistant", "content": "",
             "tool_calls": [{"id": "c1", "type": "function",
                             "function": {"name": "get_report_page",
                                          "arguments": json.dumps({"page": 2})}}]},
            {"role": "tool", "tool_call_id": "c1", "content": "page 2 text"},
        ]
        ad.call(messages)
        sent = self.server.requests[0][1]["input"]
        kinds = [(x.get("type") or x.get("role")) for x in sent]
        self.assertEqual(kinds, ["system", "user", "function_call", "function_call_output"])
        self.assertEqual(sent[2]["name"], "get_report_page")
        self.assertEqual(sent[3]["call_id"], "c1")
        self.assertEqual(sent[3]["output"], "page 2 text")


class TestModelConfig(unittest.TestCase):
    def test_resolve_api_key(self):
        os.environ["REVIEW4_TEST_KEY"] = "secret-1"
        try:
            self.assertEqual(model_adapter.resolve_api_key("$REVIEW4_TEST_KEY"), "secret-1")
            self.assertEqual(model_adapter.resolve_api_key("plain"), "plain")
            with self.assertRaises(ValueError):
                model_adapter.resolve_api_key("$REVIEW4_TEST_KEY_MISSING")
        finally:
            del os.environ["REVIEW4_TEST_KEY"]

    def test_resolve_model_and_config_file(self):
        cfg = model_adapter.load_models_config(
            str(Path(__file__).resolve().parents[1] / "examples" / "models.json"))
        os.environ["SUOXIE_API_KEY"] = "sx-test"
        os.environ["HAIER_MODEL_API_KEY"] = "haier-test"
        os.environ["DASHSCOPE_API_KEY"] = "ds-test"
        try:
            m = model_adapter.resolve_model(cfg, "suoxie", "gpt-6.1-terra")
            self.assertEqual(m.api, "openai-responses")
            self.assertEqual(m.api_key, "sx-test")
            self.assertTrue(m.supports_structured_output)
            q = model_adapter.resolve_model(cfg, "haier-internal", "Qwen3.8-27B")
            self.assertEqual(q.api, "openai-completions")
            self.assertEqual(q.max_tokens_field, "max_tokens")
            self.assertEqual(q.sampling_params["top_p"], 0.95)
            with self.assertRaises(ValueError):
                model_adapter.resolve_model(cfg, "nope", "gpt-6.1-terra")
            with self.assertRaises(ValueError):
                model_adapter.resolve_model(cfg, "suoxie", "nope")
        finally:
            for k in ("SUOXIE_API_KEY", "HAIER_MODEL_API_KEY", "DASHSCOPE_API_KEY"):
                del os.environ[k]

    def test_mock_adapter(self):
        mock = model_adapter.MockAdapter([
            {"content": "first", "usage": {"prompt_tokens": 1}},
            {"tool_calls": [{"name": "get_report_page", "arguments": {"page": 2}}]},
        ])
        content, tc, usage = mock.call([{"role": "user", "content": "hi"}])
        self.assertEqual(content, "first")
        # MockAdapter normalises usage to canonical keys (same contract
        # as the real adapter).
        self.assertEqual(usage, {"prompt_tokens": 1, "input_tokens": 1,
                                 "output_tokens": 0})
        _, tc2, _ = mock.call([{"role": "user", "content": "hi"}])
        self.assertEqual(tc2[0]["name"], "get_report_page")
        self.assertEqual(tc2[0]["arguments"], {"page": 2})
        self.assertEqual(len(mock.calls), 2)
        with self.assertRaises(RuntimeError):
            mock.call([{"role": "user", "content": "hi"}])


# ---------------------------------------------------------------- reviewer fixtures

DIFF = """diff --git a/src/chat.ts b/src/chat.ts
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
@@ -10,2 +11,3 @@ export function sendMessage(msg: string) {
 export function clearHistory() {
+  store.clear();
   return;
 }
"""


def _report_dict():
    r = schemas.ImpactReport(
        header={"snapshot_sha": "a" * 40,
                "diff_sha": hashlib.sha256(DIFF.encode()).hexdigest(),
                "base_sha": "c" * 40, "head_sha": "d" * 40,
                "engine_version": schemas.ENGINE_VERSION,
                "module_versions": {}, "generated_at": "2026-11-13T00:00:00+00:00",
                "partial": False},
        items=[
            schemas.ReportItem(id="R-001", module="impact_graph", kind="caller",
                               file="src/chat.ts", line=42, symbol="sendMessage",
                               summary="sendMessage called by ChatScreen",
                               source="codegraph callers sendMessage --json",
                               confidence="confirmed", cost_tokens=120),
            schemas.ReportItem(id="R-002", module="typecheck", kind="type_break",
                               file="src/chat.ts", line=10, symbol="sendMessage",
                               summary="sendMessage signature changed",
                               source="tsc --noEmit",
                               confidence="confirmed", cost_tokens=80),
        ],
        unknown=[schemas.UnknownItem(id="U-001", category="dynamic_dispatch",
                                     description="dynamic route name",
                                     affected_files=["src/nav.ts"])],
        stats={"impact_graph": schemas.ModuleStat(status="done", ms=10, items=1)},
    )
    return r.to_dict()


def _verdicts_json(undetermined_hunk=None):
    v1 = {"id": "V-001",
          "hunk_ref": {"file": "src/chat.ts", "hunk": 1, "header": "@@ -1,3 +1,4 @@ "},
          "report_item_refs": ["R-001"], "verdict": "risk", "scope": "introduced",
          "reason": "retry default flips behaviour", "missing": None}
    v2 = {"id": "V-002",
          "hunk_ref": {"file": "src/chat.ts", "hunk": 2,
                       "header": "@@ -10,2 +11,3 @@ export function sendMessage(msg: string) {"},
          "report_item_refs": ["R-002"], "verdict": "not_risk", "scope": "introduced",
          "reason": "clearHistory addition is safe", "missing": None}
    if undetermined_hunk == 1:
        v1["verdict"] = "undetermined"
        v1["missing"] = "need to see the nav table"
    if undetermined_hunk == 2:
        v2["verdict"] = "undetermined"
        v2["missing"] = "need to see the nav table"
    return json.dumps({"verdicts": [v1, v2]}, ensure_ascii=False)


def _fake_spot_check(output="line 42: sendMessage called here", ok=True):
    calls = []

    def _check(request):
        calls.append(dict(request))
        return {"ok": ok, "output": output, "error": None if ok else "read failed"}
    _check.calls = calls
    return _check


def _many_hunks_diff(n, path="src/big.ts"):
    parts = [f"diff --git a/{path} b/{path}\n"
             "index 1111111..2222222 100644\n"
             f"--- a/{path}\n+++ b/{path}\n"]
    line = 1
    for i in range(n):
        parts.append(f"@@ -{line},2 +{line},3 @@ function f{i}() {{\n")
        parts.append(f" const a{i} = {i};\n")
        parts.append(f"+const b{i} = {i};\n")
        parts.append(f" const c{i} = {i};\n")
        line += 3
    return "".join(parts)


def _report_for(diff):
    r = schemas.ImpactReport(
        header={"snapshot_sha": "a" * 40,
                "diff_sha": hashlib.sha256(diff.encode()).hexdigest(),
                "base_sha": "c" * 40, "head_sha": "d" * 40,
                "engine_version": schemas.ENGINE_VERSION,
                "module_versions": {}, "generated_at": "2026-11-13T00:00:00+00:00",
                "partial": False},
        items=[], unknown=[], stats={})
    return r.to_dict()


class _ChunkAdapter:
    """Exploration replies unparseable text; final calls verdict exactly
    the hunks named in the chunk instruction.

    fail_above: raise a timeout when a chunk lists more hunks than this.
    fail_hunks: {(file, hunk)} that always raise a timeout.
    explore_error: raise on the exploration (tools) call instead.
    extra_out_of_chunk: also emit a stray risk verdict for hunk 5 in
    chunks that do not contain it (must be filtered by the reviewer).
    chunk_sleep: seconds to sleep on each final call (deadline tests).
    """

    def __init__(self, fail_above=None, fail_hunks=(), explore_error=False,
                 extra_out_of_chunk=False, chunk_sleep=0.0, voluntary_k=0):
        self.calls = []
        self.fail_above = fail_above
        self.fail_hunks = set(fail_hunks)
        self.explore_error = explore_error
        self.extra_out_of_chunk = extra_out_of_chunk
        self.chunk_sleep = chunk_sleep
        # voluntary_k: exploration ends with a voluntary verdict
        # submission covering only the first k hunks (no tool calls).
        self.voluntary_k = voluntary_k
        self._vid = 0

    @property
    def supports_structured_output(self):
        return True

    def call(self, messages, tools=None, response_format=None, timeout=120):
        self.calls.append({"messages": messages, "tools": tools,
                           "response_format": response_format})
        if tools is not None:
            if self.explore_error:
                raise model_adapter.ModelAdapterError(
                    "curl request timed out after 120s")
            if self.voluntary_k:
                verdicts = []
                for num in range(1, self.voluntary_k + 1):
                    self._vid += 1
                    verdicts.append({
                        "id": f"V-{self._vid:03d}",
                        "hunk_ref": {"file": "src/big.ts", "hunk": num,
                                     "header": "@@ x @@"},
                        "report_item_refs": [], "verdict": "not_risk",
                        "scope": "introduced",
                        "reason": "voluntary exploration verdict",
                        "missing": None})
                return json.dumps({"verdicts": verdicts}), [], \
                    {"prompt_tokens": 10, "completion_tokens": 5}
            return "garbage", [], {}
        if self.chunk_sleep:
            time.sleep(self.chunk_sleep)
        refs = []
        for line in messages[-1]["content"].splitlines():
            if line.startswith("- ") and "#" in line:
                path, _, rest = line[2:].partition("#")
                num = rest.split(" ", 1)[0]
                if num.isdigit():
                    refs.append((path, int(num)))
        if self.fail_above is not None and len(refs) > self.fail_above:
            raise model_adapter.ModelAdapterError(
                "curl request timed out after 120s")
        if any(r in self.fail_hunks for r in refs):
            raise model_adapter.ModelAdapterError(
                "curl request timed out after 120s")
        verdicts = []
        for path, num in refs:
            self._vid += 1
            verdicts.append({
                "id": f"V-{self._vid:03d}",
                "hunk_ref": {"file": path, "hunk": num, "header": "@@ x @@"},
                "report_item_refs": [], "verdict": "not_risk",
                "scope": "introduced", "reason": "chunk test verdict",
                "missing": None})
        if (self.extra_out_of_chunk and refs
                and (refs[0][0], 5) not in refs):
            self._vid += 1
            verdicts.append({
                "id": f"V-{self._vid:03d}",
                "hunk_ref": {"file": refs[0][0], "hunk": 5,
                             "header": "@@ x @@"},
                "report_item_refs": [], "verdict": "risk",
                "scope": "introduced", "reason": "out of chunk stray",
                "missing": None})
        return json.dumps({"verdicts": verdicts}), [], \
            {"prompt_tokens": 10, "completion_tokens": 5}


class _ScriptAdapter:
    """Adapter stub driven by ("error", msg) / ("reply", content) steps.

    Used to simulate provider failures (e.g. HTTP 400 invalid_json_schema)
    that MockAdapter cannot raise.
    """

    def __init__(self, script):
        self.script = list(script)
        self.calls = []
        self._index = 0

    @property
    def supports_structured_output(self):
        return True

    def call(self, messages, tools=None, response_format=None, timeout=120):
        self.calls.append({"tools": tools, "response_format": response_format})
        if self._index >= len(self.script):
            raise RuntimeError("stub script exhausted")
        kind, value = self.script[self._index]
        self._index += 1
        if kind == "error":
            raise model_adapter.ModelAdapterError(value)
        return value, [], {}


# ---------------------------------------------------------------- reviewer

class TestReviewer(unittest.TestCase):
    def test_prompt_contains_definitions(self):
        mock = model_adapter.MockAdapter([])
        rev = reviewer.Reviewer(mock)
        report = _report_dict()
        evidence = hunk_evidence.build_hunk_evidence(
            diffparse.parse_diff(DIFF), report["items"], report["unknown"])
        msgs = rev.build_prompt(DIFF, evidence,
                                "fix retry", "rule: no direct store access")
        text = "\n".join(m["content"] for m in msgs)
        for word in ("risk", "not_risk", "undetermined", "introduced", "triggered",
                     "expanded", "preexisting_unaffected", "out_of_scope"):
            self.assertIn(word, text)
        self.assertIn("意图", text)
        self.assertIn("时序", text)
        self.assertIn("跨文件", text)
        self.assertIn("只引用报告里有的条目编号", text)
        self.assertIn("R-001", text)
        self.assertIn("U-001", text)
        self.assertIn("证据（按 hunk）", text)
        self.assertNotIn("get_report_page", text)
        self.assertIn("fix retry", text)
        self.assertIn("store.send(msg, { retry: true })", text)
        self.assertIn("每 MR 最多 10 次", text)

    def test_happy_path_no_tools_no_callbacks(self):
        mock = model_adapter.MockAdapter([
            {"content": _verdicts_json(),
             "usage": {"prompt_tokens": 100, "completion_tokens": 50}}])
        rev = reviewer.Reviewer(mock)  # no spot_check: no repo access
        out = rev.review(DIFF, _report_dict(), "fix retry")
        self.assertEqual(schemas.validate_review(out, _report_dict()), [])
        self.assertEqual(len(out["verdicts"]), 2)
        self.assertEqual(out["verdicts"][0]["verdict"], "risk")
        self.assertEqual(out["verdicts"][1]["verdict"], "not_risk")
        self.assertFalse(out["header"]["partial"])
        self.assertEqual(out["header"]["diff_sha"],
                         hashlib.sha256(DIFF.encode()).hexdigest())
        self.assertEqual(out["header"]["report_sha"],
                         schemas.canonical_sha256(_report_dict()))
        self.assertEqual(out["stats"]["model_requests"], 1)
        self.assertEqual(out["stats"]["tokens_in"], 100)
        self.assertEqual(out["stats"]["tokens_out"], 50)
        self.assertEqual(out["stats"]["spot_checks_used"], 0)

    def test_tools_only_spot_check(self):
        names = [t["function"]["name"] for t in reviewer.TOOLS]
        self.assertEqual(names, ["spot_check"])
        kinds = reviewer.TOOLS[0]["function"]["parameters"]["properties"]["kind"]["enum"]
        self.assertEqual(kinds, ["read", "rg", "exists"])
        self.assertIn("rg 无结果不能证明文件不存在", reviewer._SYSTEM_PROMPT)

    def test_unknown_tool_rejected(self):
        # A model that still asks for the removed get_report_page tool
        # gets an error result, not a page — then submits verdicts.
        mock = model_adapter.MockAdapter([
            {"tool_calls": [{"name": "get_report_page", "arguments": {"page": 2}}]},
            {"content": _verdicts_json()},
        ])
        rev = reviewer.Reviewer(mock)
        out = rev.review(DIFF, _report_dict())
        self.assertEqual(len(out["verdicts"]), 2)
        tool_msg = mock.calls[1]["messages"][-1]
        self.assertEqual(tool_msg["role"], "tool")
        self.assertIn("unknown tool", tool_msg["content"])

    def test_spot_check_anchor_unknown(self):
        report = _report_dict()
        check = _fake_spot_check()
        mock = model_adapter.MockAdapter([
            {"tool_calls": [{"name": "spot_check",
                             "arguments": {"anchor": "U-001", "kind": "read",
                                           "path": "src/nav.ts"}}]},
            {"content": _verdicts_json(undetermined_hunk=2)},
        ])
        rev = reviewer.Reviewer(mock, spot_check=check)
        out = rev.review(DIFF, report)
        self.assertEqual(len(check.calls), 1)
        self.assertEqual(check.calls[0]["anchor"], "U-001")
        self.assertEqual(out["stats"]["spot_checks_used"], 1)
        und = [v for v in out["verdicts"] if v["verdict"] == "undetermined"]
        self.assertEqual(len(und), 1)
        self.assertEqual(und[0]["missing"], "need to see the nav table")
        self.assertEqual(schemas.validate_review(out, report), [])

    def test_spot_check_hunk_anchor(self):
        check = _fake_spot_check()
        mock = model_adapter.MockAdapter([
            {"tool_calls": [{"name": "spot_check",
                             "arguments": {"anchor": "hunk:src/chat.ts:1",
                                           "kind": "rg", "pattern": "sendMessage"}}]},
            {"content": _verdicts_json()},
        ])
        rev = reviewer.Reviewer(mock, spot_check=check)
        rev.review(DIFF, _report_dict())
        self.assertEqual(len(check.calls), 1)
        self.assertEqual(check.calls[0]["kind"], "rg")

    def test_spot_check_bad_anchor_rejected(self):
        check = _fake_spot_check()
        mock = model_adapter.MockAdapter([
            {"tool_calls": [{"name": "spot_check",
                             "arguments": {"anchor": "U-999", "kind": "read",
                                           "path": "src/nav.ts"}}]},
            {"content": _verdicts_json()},
        ])
        rev = reviewer.Reviewer(mock, spot_check=check)
        out = rev.review(DIFF, _report_dict())
        self.assertEqual(len(check.calls), 0)
        self.assertEqual(out["stats"]["spot_checks_used"], 0)
        tool_msg = mock.calls[1]["messages"][-1]
        self.assertIn("not an unknown item id", tool_msg["content"])
        self.assertEqual(len(out["verdicts"]), 2)

    def test_spot_check_report_anchor(self):
        # R-xxx anchors a spot check to the report item's own location:
        # read needs no path (the runner resolves the item's file).
        check = _fake_spot_check()
        mock = model_adapter.MockAdapter([
            {"tool_calls": [{"name": "spot_check",
                             "arguments": {"anchor": "R-001", "kind": "read"}}]},
            {"content": _verdicts_json()},
        ])
        rev = reviewer.Reviewer(mock, spot_check=check)
        out = rev.review(DIFF, _report_dict())
        self.assertEqual(len(check.calls), 1)
        self.assertEqual(check.calls[0]["anchor"], "R-001")
        self.assertIsNone(check.calls[0]["path"])
        self.assertEqual(out["stats"]["spot_checks_used"], 1)

    def test_spot_check_report_anchor_unknown_rejected(self):
        check = _fake_spot_check()
        mock = model_adapter.MockAdapter([
            {"tool_calls": [{"name": "spot_check",
                             "arguments": {"anchor": "R-999", "kind": "read",
                                           "path": "src/chat.ts"}}]},
            {"content": _verdicts_json()},
        ])
        rev = reviewer.Reviewer(mock, spot_check=check)
        out = rev.review(DIFF, _report_dict())
        self.assertEqual(len(check.calls), 0)
        self.assertEqual(out["stats"]["spot_checks_used"], 0)
        tool_msg = mock.calls[1]["messages"][-1]
        self.assertIn("visible report item", tool_msg["content"])

    def test_spot_check_read_still_needs_path_without_report_anchor(self):
        # The path relaxation is only for R-xxx anchors: a hunk anchor
        # with kind=read and no path is still rejected.
        check = _fake_spot_check()
        mock = model_adapter.MockAdapter([
            {"tool_calls": [{"name": "spot_check",
                             "arguments": {"anchor": "hunk:src/chat.ts:1",
                                           "kind": "read"}}]},
            {"content": _verdicts_json()},
        ])
        rev = reviewer.Reviewer(mock, spot_check=check)
        out = rev.review(DIFF, _report_dict())
        self.assertEqual(len(check.calls), 0)
        tool_msg = mock.calls[1]["messages"][-1]
        self.assertIn("read requires path", tool_msg["content"])

    def test_validate_anchor_report_visibility(self):
        hunks = [{"file": "src/chat.ts", "hunk": 1}]
        ok = reviewer.Reviewer._validate_anchor
        self.assertIsNone(ok("R-001", set(), hunks, {"R-001", "R-002"}))
        self.assertIsNotNone(ok("R-002", set(), hunks, {"R-001"}))
        self.assertIsNotNone(ok("R-001", set(), hunks, set()))
        self.assertIsNotNone(ok("R-001", set(), hunks, None))

    def test_prompt_mentions_report_anchor(self):
        self.assertIn("R-xxx", reviewer._SYSTEM_PROMPT)
        self.assertIn("R-001", reviewer.TOOLS[0]["function"]["description"])

    def test_spot_check_budget(self):
        check = _fake_spot_check()
        calls = [{"tool_calls": [{"name": "spot_check",
                                  "arguments": {"anchor": "U-001", "kind": "read",
                                                "path": "src/nav.ts"}}]}] * 3
        calls.append({"content": _verdicts_json()})
        mock = model_adapter.MockAdapter(calls)
        rev = reviewer.Reviewer(mock, spot_check=check, max_spot_checks=2)
        out = rev.review(DIFF, _report_dict())
        self.assertEqual(len(check.calls), 2)
        self.assertEqual(out["stats"]["spot_checks_used"], 2)
        third_result = mock.calls[3]["messages"][-1]["content"]
        self.assertIn("budget exhausted", third_result)
        self.assertEqual(len(out["verdicts"]), 2)

    def test_budget_exhaustion_marks_undetermined(self):
        check = _fake_spot_check()
        probe = {"tool_calls": [{"name": "spot_check",
                                 "arguments": {"anchor": "U-001", "kind": "read",
                                               "path": "src/nav.ts"}}]}
        mock = model_adapter.MockAdapter([probe] * 2)
        rev = reviewer.Reviewer(mock, spot_check=check, max_requests=2)
        out = rev.review(DIFF, _report_dict())
        self.assertEqual(len(out["verdicts"]), 2)
        self.assertTrue(all(v["verdict"] == "undetermined" for v in out["verdicts"]))
        self.assertTrue(all(v["missing"] == "reviewer budget" for v in out["verdicts"]))
        self.assertTrue(out["header"]["partial"])
        self.assertEqual(schemas.validate_review(out, _report_dict()), [])

    def test_no_request_cap_by_default(self):
        # 2026-11-16: the budget is time-only. A model that calls tools 9
        # times and submits on the 10th call must complete with the
        # default Reviewer (the old bench cap of 8 would have killed
        # it); an explicit max_requests still caps.
        probe = {"tool_calls": [{"name": "spot_check",
                                 "arguments": {"anchor": "U-001", "kind": "read",
                                               "path": "src/nav.ts"}}]}
        mock = model_adapter.MockAdapter([probe] * 9 + [{"content": _verdicts_json()}])
        rev = reviewer.Reviewer(mock, spot_check=_fake_spot_check())
        out = rev.review(DIFF, _report_dict())
        self.assertEqual(len(out["verdicts"]), 2)
        self.assertEqual(out["stats"]["model_requests"], 10)
        self.assertEqual(out["verdicts"][0]["verdict"], "risk")

        capped = model_adapter.MockAdapter([probe] * 9 + [{"content": _verdicts_json()}])
        rev = reviewer.Reviewer(capped, spot_check=_fake_spot_check(),
                                max_requests=2)
        out = rev.review(DIFF, _report_dict())
        self.assertTrue(all(v["verdict"] == "undetermined" for v in out["verdicts"]))
        self.assertTrue(all(v["missing"] == "reviewer budget" for v in out["verdicts"]))

    def test_explore_deadline_forces_final_call(self):
        # 2026-11-16: a model that never stops calling tools must still
        # get its submission call: exploration stops reserve-seconds
        # before the time budget, and the final structured call runs.
        class _ProbingForeverAdapter:
            def __init__(self):
                self.calls = []

            @property
            def supports_structured_output(self):
                return True

            def call(self, messages, tools=None, response_format=None,
                     timeout=120):
                self.calls.append({"tools": tools,
                                   "response_format": response_format})
                time.sleep(0.01)
                if tools is None:
                    return _verdicts_json(), [], {"prompt_tokens": 10,
                                                  "completion_tokens": 5,
                                                  "total_tokens": 15}
                return None, [{"id": "mock-1", "name": "spot_check",
                               "arguments": {"anchor": "U-001", "kind": "read",
                                             "path": "src/nav.ts"},
                               "arguments_raw": json.dumps(
                                   {"anchor": "U-001", "kind": "read",
                                    "path": "src/nav.ts"})}], \
                    {"prompt_tokens": 10, "completion_tokens": 5,
                     "total_tokens": 15}

        adapter = _ProbingForeverAdapter()
        rev = reviewer.Reviewer(adapter, max_seconds=0.8,
                                final_reserve_seconds=0.2)
        out = rev.review(DIFF, _report_dict())
        self.assertEqual(len(out["verdicts"]), 2)
        self.assertEqual(out["verdicts"][0]["verdict"], "risk")
        self.assertEqual(out["verdicts"][1]["verdict"], "not_risk")
        self.assertFalse(out["header"]["partial"])
        # The model called tools past the old bench cap of 8 requests and
        # still handed in verdicts via the final call.
        self.assertGreater(out["stats"]["model_requests"], 8)
        self.assertIsNone(adapter.calls[-1]["tools"])

    def test_final_json_parse_and_repair(self):
        mock = model_adapter.MockAdapter([
            {"content": "not json at all"},
            {"content": _verdicts_json()},
        ])
        rev = reviewer.Reviewer(mock)
        out = rev.review(DIFF, _report_dict())
        self.assertEqual(len(out["verdicts"]), 2)
        self.assertEqual(out["stats"]["model_requests"], 2)
        repair = mock.calls[1]
        self.assertIsNone(repair["tools"])
        self.assertEqual(repair["response_format"]["json_schema"]["name"],
                         "review_verdicts")
        self.assertIn("只输出最终判断清单", repair["messages"][-1]["content"])

    def test_repair_failure_marks_undetermined(self):
        mock = model_adapter.MockAdapter([
            {"content": "garbage"},
            {"content": "still garbage"},
        ])
        rev = reviewer.Reviewer(mock)
        out = rev.review(DIFF, _report_dict())
        self.assertTrue(all(v["verdict"] == "undetermined" for v in out["verdicts"]))
        self.assertTrue(all(v["missing"] == "model output unparseable"
                            for v in out["verdicts"]))

    def test_chunked_submission_merges_all_chunks(self):
        # 2026-11-20: a 124-hunk pass cannot hand in all verdicts in one
        # 120s request (!5377 twice). Large passes submit in chunks.
        diff = _many_hunks_diff(5)
        adapter = _ChunkAdapter()
        rev = reviewer.Reviewer(adapter, final_chunk_size=2)
        out = rev.review(diff, _report_for(diff))
        self.assertEqual(schemas.validate_review(out, _report_for(diff)), [])
        self.assertEqual(len(out["verdicts"]), 5)
        self.assertTrue(all(v["verdict"] == "not_risk" for v in out["verdicts"]))
        self.assertFalse(any(v["missing"] == "no verdict from model"
                             for v in out["verdicts"]))
        # 1 exploration call + 3 chunk calls (2+2+1).
        self.assertEqual(out["stats"]["model_requests"], 4)
        # First chunk instruction lists hunks 1-2 only.
        first_chunk = adapter.calls[1]["messages"][-1]["content"]
        self.assertIn("src/big.ts#1", first_chunk)
        self.assertIn("src/big.ts#2", first_chunk)
        self.assertNotIn("src/big.ts#5", first_chunk)

    def test_voluntary_partial_submission_still_chunks_the_rest(self):
        # 2026-11-20 !5377: the model ended exploration with a
        # voluntary verdict JSON covering 30/124 hunks; chunked final
        # submission never ran and 94 hunks were filled unjudged.
        # Missing hunks must still go through chunked submission.
        diff = _many_hunks_diff(25)
        adapter = _ChunkAdapter(voluntary_k=2)
        rev = reviewer.Reviewer(adapter, final_chunk_size=10)
        out = rev.review(diff, _report_for(diff))
        self.assertEqual(schemas.validate_review(out, _report_for(diff)), [])
        self.assertEqual(len(out["verdicts"]), 25)
        self.assertTrue(all(v["verdict"] == "not_risk"
                            for v in out["verdicts"]))
        self.assertFalse(any(v["missing"] == "no verdict from model"
                             for v in out["verdicts"]))
        # 1 exploration call + 3 chunk calls for the missing 23 (10+10+3).
        self.assertEqual(out["stats"]["model_requests"], 4)
        # Chunk instructions ask only for missing hunks, never 1-2.
        for call in adapter.calls[1:]:
            content = call["messages"][-1]["content"]
            self.assertNotIn("src/big.ts#1 ", content)
            self.assertNotIn("src/big.ts#2 ", content)
        # The voluntary submission is recorded too, before chunk entries.
        self.assertEqual(rev.raw_output_log[0]["kind"], "voluntary")
        self.assertEqual(rev.raw_output_log[0]["matched_hunks"],
                         ["src/big.ts#1", "src/big.ts#2"])

    def test_unparsed_voluntary_text_recorded_in_raw_log(self):
        # 2026-11-23 !5377 run 5: the model ended exploration with a
        # long text reply that did not parse as verdict JSON; chunked
        # finals then covered everything and the unparsed text left
        # no trace. It must be recorded in the raw output log.
        diff = _many_hunks_diff(25)
        adapter = _ChunkAdapter()  # exploration returns "garbage"
        rev = reviewer.Reviewer(adapter, final_chunk_size=10)
        out = rev.review(diff, _report_for(diff))
        self.assertEqual(len(out["verdicts"]), 25)
        self.assertTrue(all(v["verdict"] == "not_risk"
                            for v in out["verdicts"]))
        first = rev.raw_output_log[0]
        self.assertEqual(first["kind"], "voluntary")
        self.assertEqual(first["error"], "unparseable output")
        self.assertEqual(first["raw_content"], "garbage")
        self.assertIsNone(first["parsed_count"])
        # Chunk entries follow the voluntary record.
        self.assertTrue(all(e["kind"] == "final"
                            for e in rev.raw_output_log[1:]))

    def test_on_verdicts_called_for_voluntary_and_chunks(self):
        # Live verdict batches: voluntary submission emits once,
        # then each chunk emits its own batch as it lands.
        diff = _many_hunks_diff(25)
        batches = []
        adapter = _ChunkAdapter(voluntary_k=2)
        rev = reviewer.Reviewer(adapter, final_chunk_size=10,
                                on_verdicts=batches.append)
        out = rev.review(diff, _report_for(diff))
        self.assertEqual(len(out["verdicts"]), 25)
        # 1 voluntary batch (2) + 3 chunk batches (10+10+3).
        self.assertEqual([len(b) for b in batches], [2, 10, 10, 3])
        flat = [item for b in batches for item in b]
        self.assertEqual(
            {(i["file"], i["hunk"]) for i in flat},
            {("src/big.ts", n) for n in range(1, 26)})
        self.assertTrue(all(i["verdict"] == "not_risk" for i in flat))
        self.assertTrue(all(set(i) == {"file", "hunk", "verdict", "issue"}
                            for i in flat))

    def test_on_verdicts_exception_does_not_break_review(self):
        diff = _many_hunks_diff(25)

        def boom(_delta):
            raise RuntimeError("progress sink down")

        rev = reviewer.Reviewer(_ChunkAdapter(voluntary_k=2),
                                final_chunk_size=10,
                                on_verdicts=boom)
        out = rev.review(diff, _report_for(diff))
        self.assertEqual(len(out["verdicts"]), 25)
        self.assertTrue(all(v["verdict"] == "not_risk"
                            for v in out["verdicts"]))
        self.assertEqual(schemas.validate_review(out, _report_for(diff)),
                         [])

    def test_chunk_timeout_splits_and_recovers(self):
        diff = _many_hunks_diff(6)
        adapter = _ChunkAdapter(fail_above=2)
        rev = reviewer.Reviewer(adapter, final_chunk_size=3)
        out = rev.review(diff, _report_for(diff))
        self.assertEqual(len(out["verdicts"]), 6)
        self.assertTrue(all(v["verdict"] == "not_risk" for v in out["verdicts"]))
        # 1 exploration + 1 failed chunk of 3 + 6 single-hunk chunks
        # (the halved size is kept for the remaining hunks).
        self.assertEqual(out["stats"]["model_requests"], 8)

    def test_chunk_failure_isolates_one_hunk(self):
        diff = _many_hunks_diff(5)
        adapter = _ChunkAdapter(fail_hunks={("src/big.ts", 3)})
        rev = reviewer.Reviewer(adapter, final_chunk_size=2)
        out = rev.review(diff, _report_for(diff))
        by_hunk = {v["hunk_ref"]["hunk"]: v for v in out["verdicts"]}
        self.assertEqual(len(out["verdicts"]), 5)
        self.assertEqual(by_hunk[3]["verdict"], "undetermined")
        self.assertEqual(by_hunk[3]["reason"], "模型未对该 hunk 给出判断")
        for n in (1, 2, 4, 5):
            self.assertEqual(by_hunk[n]["verdict"], "not_risk", n)
        self.assertTrue(any(
            "final submission failed for hunk src/big.ts:3" in lim
            for lim in out["limitations"]))
        self.assertEqual(schemas.validate_review(out, _report_for(diff)), [])

    def test_out_of_chunk_verdict_filtered(self):
        diff = _many_hunks_diff(5)
        adapter = _ChunkAdapter(extra_out_of_chunk=True)
        rev = reviewer.Reviewer(adapter, final_chunk_size=2)
        out = rev.review(diff, _report_for(diff))
        self.assertEqual(len(out["verdicts"]), 5)
        by_hunk = {v["hunk_ref"]["hunk"]: v for v in out["verdicts"]}
        # The stray risk verdict for hunk 5 in early chunks is filtered;
        # hunk 5 keeps its own chunk's not_risk.
        self.assertEqual(by_hunk[5]["verdict"], "not_risk")

    def test_raw_output_log_records_filtered_chunk(self):
        # 2026-11-23 !5377 follow-up: a chunk can burn output tokens
        # yet land zero verdicts. The raw final output must be kept
        # with hit/filter/missing diagnostics so the cause (empty
        # list vs wrong hunk vs bad fields) can be told apart later.
        diff = _many_hunks_diff(5)

        def vj(nums, start=1):
            verdicts = []
            for i, n in enumerate(nums):
                verdicts.append({
                    "id": f"V-{start + i:03d}",
                    "hunk_ref": {"file": "src/big.ts", "hunk": n,
                                 "header": "@@ x @@"},
                    "report_item_refs": [], "verdict": "not_risk",
                    "scope": "introduced", "reason": "raw log test",
                    "missing": None})
            return json.dumps({"verdicts": verdicts})

        adapter = _ScriptAdapter([
            ("reply", "garbage"),
            ("reply", vj([999])),
            ("reply", vj([3, 4], start=2)),
            ("reply", vj([5], start=4)),
        ])
        rev = reviewer.Reviewer(adapter, final_chunk_size=2)
        out = rev.review(diff, _report_for(diff))
        by_hunk = {v["hunk_ref"]["hunk"]: v for v in out["verdicts"]}
        self.assertEqual(by_hunk[1]["verdict"], "undetermined")
        self.assertEqual(by_hunk[3]["verdict"], "not_risk")
        # The unparsed exploration reply ("garbage") is recorded as a
        # voluntary entry before the three chunk entries.
        self.assertEqual(len(rev.raw_output_log), 4)
        self.assertEqual(rev.raw_output_log[0]["kind"], "voluntary")
        self.assertEqual(rev.raw_output_log[0]["error"],
                         "unparseable output")
        first = rev.raw_output_log[1]
        self.assertEqual(first["chunk_hunks"],
                         ["src/big.ts#1", "src/big.ts#2"])
        self.assertEqual(first["returned_hunks"], ["src/big.ts#999"])
        self.assertEqual(first["matched_hunks"], [])
        self.assertEqual(first["filtered_hunks"], ["src/big.ts#999"])
        self.assertEqual(first["missing_hunks"],
                         ["src/big.ts#1", "src/big.ts#2"])
        self.assertEqual(first["parsed_count"], 1)
        self.assertIn('"hunk": 999', first["raw_content"])

    def test_exploration_error_still_submits(self):
        diff = _many_hunks_diff(5)
        adapter = _ChunkAdapter(explore_error=True)
        rev = reviewer.Reviewer(adapter, final_chunk_size=2)
        out = rev.review(diff, _report_for(diff))
        self.assertEqual(len(out["verdicts"]), 5)
        self.assertTrue(all(v["verdict"] == "not_risk" for v in out["verdicts"]))
        self.assertTrue(any("exploration ended early" in lim
                            for lim in out["limitations"]))

    def test_chunked_deadline_stops_submission(self):
        diff = _many_hunks_diff(5)
        adapter = _ChunkAdapter(chunk_sleep=0.3)
        rev = reviewer.Reviewer(adapter, final_chunk_size=2,
                                max_seconds=0.3, final_reserve_seconds=0.05)
        out = rev.review(diff, _report_for(diff))
        by_hunk = {v["hunk_ref"]["hunk"]: v for v in out["verdicts"]}
        # Final deadline = 0.3 + 0.05*3 = 0.45s; chunks sleep 0.3s each:
        # chunk 1 (0-0.3) and chunk 2 (0.3-0.6) run, chunk 3 is cut off.
        for n in (1, 2, 3, 4):
            self.assertEqual(by_hunk[n]["verdict"], "not_risk", n)
        self.assertEqual(by_hunk[5]["verdict"], "undetermined")
        self.assertTrue(any("deadline reached" in lim
                            for lim in out["limitations"]))

    def test_undetermined_missing_filled(self):
        data = json.loads(_verdicts_json())
        data["verdicts"][0]["verdict"] = "undetermined"
        data["verdicts"][0]["missing"] = None
        mock = model_adapter.MockAdapter([{"content": json.dumps(data)}])
        rev = reviewer.Reviewer(mock)
        out = rev.review(DIFF, _report_dict())
        self.assertEqual(schemas.validate_review(out, _report_dict()), [])
        self.assertTrue(out["verdicts"][0]["missing"])

    def test_hunk_coverage_fills_missing_hunk(self):
        # Voluntary submission covers hunk 1 only; hunk 2 now goes
        # through chunked final submission (2026-11-20 !5377 fix).
        # When that call also yields no verdict, the hunk is filled.
        data = json.loads(_verdicts_json())
        mock = model_adapter.MockAdapter(
            [{"content": json.dumps({"verdicts": [data["verdicts"][0]]})},
             {"content": "still no verdicts"}])
        rev = reviewer.Reviewer(mock)
        out = rev.review(DIFF, _report_dict())
        self.assertEqual(len(out["verdicts"]), 2)
        filler = [v for v in out["verdicts"] if v["hunk_ref"]["hunk"] == 2][0]
        self.assertEqual(filler["verdict"], "undetermined")
        self.assertEqual(filler["missing"], "no verdict from model")

    def test_voluntary_bad_scope_verdicts_are_reasked(self):
        # 2026-11-20 !5391: the voluntary text submission carried
        # scope=None on every verdict; validation dropped all of
        # them and the pass judged 0 hunks. Coverage must be judged
        # on verdicts that survive validation, so dropped hunks are
        # re-asked through final submission.
        data = json.loads(_verdicts_json())
        for v in data["verdicts"]:
            v["scope"] = None
        mock = model_adapter.MockAdapter(
            [{"content": json.dumps(data)},
             {"content": _verdicts_json()}])
        rev = reviewer.Reviewer(mock)
        out = rev.review(DIFF, _report_dict())
        self.assertEqual(len(out["verdicts"]), 2)
        self.assertTrue(all(v["verdict"] != "undetermined"
                            for v in out["verdicts"]))
        self.assertFalse(any(v["missing"] == "no verdict from model"
                             for v in out["verdicts"]))
        self.assertTrue(any("bad scope" in lim
                            for lim in out["limitations"]))
        self.assertEqual(schemas.validate_review(out, _report_dict()), [])

    def test_bad_citation_refs_stripped_verdict_kept(self):
        # 2026-11-23: hunk 1's verdict cites only an unknown item.
        # The bogus ref is stripped but the verdict is kept (dropping
        # the whole verdict for one mistyped id loses real findings);
        # a risk left without surviving refs is noted in limitations.
        data = json.loads(_verdicts_json())
        data["verdicts"][0]["report_item_refs"] = ["R-999"]
        mock = model_adapter.MockAdapter(
            [{"content": json.dumps(data)}, {"content": "garbage"}])
        rev = reviewer.Reviewer(mock)
        out = rev.review(DIFF, _report_dict())
        h1 = [v for v in out["verdicts"] if v["hunk_ref"]["hunk"] == 1][0]
        self.assertEqual(h1["verdict"], "risk")
        self.assertEqual(h1["report_item_refs"], [])
        self.assertTrue(any("R-999" in lim for lim in out["limitations"]))
        self.assertTrue(any("without surviving evidence refs" in lim
                            for lim in out["limitations"]))
        self.assertEqual(schemas.validate_review(out, _report_dict()), [])

    def test_voluntary_clean_expands_to_not_risk(self):
        # Clean format: risk verdict for hunk 1, hunk 2 listed in
        # clean -> expanded back into a not_risk verdict so the
        # review output shape is unchanged.
        data = json.loads(_verdicts_json())
        data["verdicts"] = data["verdicts"][:1]
        data["clean"] = ["src/chat.ts#2"]
        mock = model_adapter.MockAdapter([{"content": json.dumps(data)}])
        rev = reviewer.Reviewer(mock)
        out = rev.review(DIFF, _report_dict())
        self.assertEqual(len(out["verdicts"]), 2)
        h2 = [v for v in out["verdicts"] if v["hunk_ref"]["hunk"] == 2][0]
        self.assertEqual(h2["verdict"], "not_risk")
        self.assertEqual(h2["reason"], "模型在 clean 清单中判定无风险")
        self.assertEqual(h2["issue"], "无风险")
        self.assertEqual(h2["report_item_refs"], [])
        self.assertIsNone(h2["missing"])
        self.assertFalse(any(v["missing"] == "no verdict from model"
                             for v in out["verdicts"]))
        self.assertEqual(schemas.validate_review(out, _report_dict()), [])
        self.assertEqual(rev.raw_output_log[0]["clean_hunks"],
                         ["src/chat.ts#2"])
        self.assertIn("src/chat.ts#2",
                      rev.raw_output_log[0]["matched_hunks"])

    def test_all_clean_submission(self):
        # A submission with zero verdicts and every hunk in clean
        # still counts as full model coverage.
        data = {"verdicts": [], "clean": ["src/chat.ts#1", "src/chat.ts#2"]}
        mock = model_adapter.MockAdapter([{"content": json.dumps(data)}])
        rev = reviewer.Reviewer(mock)
        out = rev.review(DIFF, _report_dict())
        self.assertEqual(len(out["verdicts"]), 2)
        self.assertTrue(all(v["verdict"] == "not_risk"
                            for v in out["verdicts"]))
        self.assertFalse(any(v["missing"] == "no verdict from model"
                             for v in out["verdicts"]))
        self.assertEqual(schemas.validate_review(out, _report_dict()), [])

    def test_clean_conflict_verdict_wins(self):
        # Same hunk in clean and in verdicts: the verdict wins and
        # the conflict is noted in limitations.
        data = json.loads(_verdicts_json())
        data["clean"] = ["src/chat.ts#1"]
        mock = model_adapter.MockAdapter([{"content": json.dumps(data)}])
        rev = reviewer.Reviewer(mock)
        out = rev.review(DIFF, _report_dict())
        h1 = [v for v in out["verdicts"] if v["hunk_ref"]["hunk"] == 1][0]
        self.assertEqual(h1["verdict"], "risk")
        self.assertTrue(any("conflicts with a verdict" in lim
                            for lim in out["limitations"]))
        self.assertEqual(schemas.validate_review(out, _report_dict()), [])

    def test_clean_unknown_hunk_dropped_and_noted(self):
        data = json.loads(_verdicts_json())
        data["clean"] = ["src/chat.ts#99", "src/nope.ts#1", "garbage"]
        mock = model_adapter.MockAdapter([{"content": json.dumps(data)}])
        rev = reviewer.Reviewer(mock)
        out = rev.review(DIFF, _report_dict())
        self.assertEqual(len(out["verdicts"]), 2)
        notes = [lim for lim in out["limitations"]
                 if "does not match any diff hunk" in lim]
        self.assertEqual(len(notes), 3)
        self.assertEqual(schemas.validate_review(out, _report_dict()), [])

    def test_clean_no_hunk_file_dropped_silently(self):
        # 2026-11-23 !5397: binary asset files are in the diff with no
        # hunks; a clean entry for one is not a limitation.
        hunks = [{"file": "src/chat.ts", "hunk": 1, "header": "@@ -1,1 +1,1 @@",
                  "lines": []}]
        raw, notes = reviewer.Reviewer._expand_clean(
            [], ["img/a.png#1", "src/nope.ts#1"], hunks,
            no_hunk_files={"img/a.png"})
        self.assertEqual(raw, [])
        self.assertEqual(len(notes), 1)
        self.assertIn("src/nope.ts#1", notes[0])

    def test_chunked_clean_covers_and_matches(self):
        # Chunked finals answering with clean only: hunks count as
        # matched in the raw log and coverage is complete.
        class _CleanChunkAdapter:
            @property
            def supports_structured_output(self):
                return True

            def call(self, messages, tools=None, response_format=None,
                     timeout=120):
                if tools is not None:
                    return "garbage", [], {}
                refs = []
                for line in messages[-1]["content"].splitlines():
                    if line.startswith("- ") and "#" in line:
                        path, _, rest = line[2:].partition("#")
                        num = rest.split(" ", 1)[0]
                        if num.isdigit():
                            refs.append(f"{path}#{num}")
                return json.dumps({"verdicts": [], "clean": refs}), [], \
                    {"prompt_tokens": 10, "completion_tokens": 5}

        diff = _many_hunks_diff(12)
        rev = reviewer.Reviewer(_CleanChunkAdapter(), final_chunk_size=10)
        out = rev.review(diff, _report_for(diff))
        self.assertEqual(len(out["verdicts"]), 12)
        self.assertTrue(all(v["verdict"] == "not_risk"
                            for v in out["verdicts"]))
        self.assertFalse(any(v["missing"] == "no verdict from model"
                             for v in out["verdicts"]))
        finals = [e for e in rev.raw_output_log if e["kind"] == "final"]
        self.assertEqual(len(finals), 2)
        for e in finals:
            self.assertEqual(e["clean_hunks"], e["chunk_hunks"])
            self.assertEqual(e["matched_hunks"], e["chunk_hunks"])
            self.assertEqual(e["missing_hunks"], [])

    def test_try_parse_verdicts_variants(self):
        self.assertEqual(
            reviewer.Reviewer._try_parse_verdicts("```json\n" + _verdicts_json() + "\n```"),
            json.loads(_verdicts_json())["verdicts"])
        self.assertEqual(
            reviewer.Reviewer._try_parse_verdicts(
                json.dumps(json.loads(_verdicts_json())["verdicts"])),
            json.loads(_verdicts_json())["verdicts"])
        self.assertIsNone(reviewer.Reviewer._try_parse_verdicts("no json here"))
        self.assertIsNone(reviewer.Reviewer._try_parse_verdicts(""))

    def test_verdict_schema_strict_shape(self):
        # suoxie rejects the schema unless EVERY object carries
        # additionalProperties:false and required listing every property
        # (cal-5 probe, 2026-11-13: hunk_ref missed both -> HTTP 400).
        def check(node):
            if isinstance(node, dict):
                if node.get("type") == "object":
                    self.assertIs(node.get("additionalProperties"), False)
                    props = node.get("properties") or {}
                    self.assertEqual(sorted(node.get("required") or []),
                                     sorted(props))
                for child in node.values():
                    check(child)
            elif isinstance(node, list):
                for child in node:
                    check(child)
        check(reviewer.VERDICT_JSON_SCHEMA)

    def test_schema_rejection_falls_back_to_text(self):
        schema_error = (
            "HTTP 400 from https://suoxie.codes/v1/responses: "
            "{\"error\":{\"code\":\"invalid_json_schema\",\"message\":"
            "\"Invalid schema for response_format 'review_verdicts'\"}}")
        stub = _ScriptAdapter([
            ("reply", "我先想想再判"),
            ("error", schema_error),
            ("reply", _verdicts_json()),
        ])
        rev = reviewer.Reviewer(stub)
        out = rev.review(DIFF, _report_dict())
        self.assertEqual(len(out["verdicts"]), 2)
        self.assertEqual(out["verdicts"][0]["verdict"], "risk")
        self.assertEqual(out["verdicts"][1]["verdict"], "not_risk")
        self.assertEqual(out["stats"]["model_requests"], 3)
        # Structured attempt carried response_format; text repair did not.
        self.assertIsNotNone(stub.calls[1]["response_format"])
        self.assertIsNone(stub.calls[2]["response_format"])
        # No wasted retry of the deterministic 400.
        self.assertEqual(len(stub.calls), 3)
        self.assertFalse(any("did not parse" in lim for lim in out["limitations"]))

    def test_transport_error_does_not_fall_back_to_text(self):
        transport_error = "request to https://suoxie.codes/v1/responses failed: timed out"
        stub = _ScriptAdapter([
            ("reply", "garbage"),
            ("error", transport_error),
            ("error", transport_error),
        ])
        rev = reviewer.Reviewer(stub)
        out = rev.review(DIFF, _report_dict())
        self.assertTrue(all(v["verdict"] == "undetermined" for v in out["verdicts"]))
        self.assertTrue(all(v["missing"].startswith("model error:")
                            for v in out["verdicts"]))
        # Loop + two structured attempts (one retry); no text fallback call.
        self.assertEqual(len(stub.calls), 3)
        self.assertTrue(all(c["response_format"] is not None for c in stub.calls[1:]))
        # The unparsed loop reply is logged for diagnosis.
        self.assertTrue(any("model text reply did not parse as verdict JSON" in lim
                            and "garbage" in lim for lim in out["limitations"]))

    def test_repair_unparsed_text_logged(self):
        mock = model_adapter.MockAdapter([
            {"content": "garbage-one"},
            {"content": "garbage-two"},
        ])
        rev = reviewer.Reviewer(mock)
        out = rev.review(DIFF, _report_dict())
        self.assertTrue(all(v["verdict"] == "undetermined" for v in out["verdicts"]))
        self.assertTrue(any("model text reply did not parse as verdict JSON" in lim
                            and "garbage-one" in lim for lim in out["limitations"]))
        self.assertTrue(any("structured repair reply did not parse as verdict JSON" in lim
                            and "garbage-two" in lim for lim in out["limitations"]))


class TestTokenMetering(unittest.TestCase):
    def test_responses_usage_counts_tokens_in(self):
        # Regression: the Responses API returns input_tokens, not
        # prompt_tokens; the old code counted 0 and the 30k budget
        # never fired.
        mock = model_adapter.MockAdapter([
            {"content": _verdicts_json(),
             "usage": {"input_tokens": 5000, "output_tokens": 200}}])
        rev = reviewer.Reviewer(mock)
        out = rev.review(DIFF, _report_dict(), "fix retry")
        self.assertEqual(out["stats"]["tokens_in"], 5000)
        self.assertEqual(out["stats"]["tokens_out"], 200)
        self.assertGreater(out["stats"]["tokens_in_estimated"], 0)
        self.assertIsNone(out["stats"]["context_window"])

    def test_input_guard_refuses_oversized_first_message(self):
        mock = model_adapter.MockAdapter([
            {"content": _verdicts_json()}])
        mock.config = types.SimpleNamespace(context_window=100,
                                            max_tokens=10)
        rev = reviewer.Reviewer(mock)
        out = rev.review(DIFF, _report_dict(), "fix retry")
        self.assertEqual(len(mock.calls), 0)
        self.assertEqual(out["stats"]["model_requests"], 0)
        self.assertTrue(all(v["verdict"] == "undetermined"
                            for v in out["verdicts"]))
        self.assertTrue(all(v["undetermined_kind"] == "not_executed"
                            for v in out["verdicts"]))
        self.assertTrue(any("context window" in (lim or "")
                            for lim in out["limitations"]))


class TestUndeterminedKind(unittest.TestCase):
    def test_model_undetermined_kind(self):
        mock = model_adapter.MockAdapter([
            {"content": _verdicts_json(undetermined_hunk=1)}])
        rev = reviewer.Reviewer(mock)
        out = rev.review(DIFF, _report_dict(), "fix retry")
        v1 = out["verdicts"][0]
        self.assertEqual(v1["verdict"], "undetermined")
        self.assertEqual(v1["undetermined_kind"], "model")
        self.assertEqual(out["stats"]["undetermined_by_kind"], {"model": 1})

    def test_fill_gaps_kinds(self):
        rev = reviewer.Reviewer(model_adapter.MockAdapter([]))
        hunks = [{"file": "a.ts", "hunk": 1, "header": "@@ -1 +1 @@",
                  "page": 1}]
        vs, _ = rev._fill_gaps([], hunks, "model error: boom")
        self.assertEqual(vs[0]["undetermined_kind"], "failed")
        vs, _ = rev._fill_gaps([], hunks, "model output unparseable")
        self.assertEqual(vs[0]["undetermined_kind"], "failed")
        vs, _ = rev._fill_gaps([], hunks, "reviewer budget")
        self.assertEqual(vs[0]["undetermined_kind"], "not_executed")
        vs, _ = rev._fill_gaps([], hunks, None)
        self.assertEqual(vs[0]["undetermined_kind"], "not_executed")


class TestReviewBatches(unittest.TestCase):
    def _one_verdict_json(self, hunk, verdict="not_risk"):
        header = ("@@ -1,3 +1,4 @@ " if hunk == 1
                  else "@@ -10,2 +11,3 @@ export function sendMessage(msg: string) {")
        v = {"id": "V-001",
             "hunk_ref": {"file": "src/chat.ts", "hunk": hunk, "header": header},
             "report_item_refs": ["R-001" if hunk == 1 else "R-002"],
             "verdict": verdict, "scope": "introduced",
             "reason": "safe", "missing": None}
        return json.dumps({"verdicts": [v]}, ensure_ascii=False)

    def test_two_batches_merge_and_coverage(self):
        from review4 import batches
        packet = diffparse.parse_diff(DIFF)
        plan = batches.plan_batches(packet, max_hunks=1)
        self.assertEqual(len(plan), 2)
        mock = model_adapter.MockAdapter([
            {"content": self._one_verdict_json(1, "risk")},
            {"content": self._one_verdict_json(2)},
        ])
        rev = reviewer.Reviewer(mock)
        persisted = []
        out = rev.review_batches(DIFF, _report_dict(), plan,
                                 on_batch=persisted.append)
        self.assertEqual([v["id"] for v in out["verdicts"]], ["V-001", "V-002"])
        self.assertEqual([v["verdict"] for v in out["verdicts"]],
                         ["risk", "not_risk"])
        self.assertEqual([c["status"] for c in out["coverage"]],
                         ["judged", "judged"])
        self.assertEqual([b["status"] for b in persisted],
                         ["completed", "completed"])
        self.assertEqual(out["stats"]["model_requests"], 2)
        self.assertEqual(len(mock.calls), 2)

    def test_reuse_skips_model_call(self):
        from review4 import batches
        packet = diffparse.parse_diff(DIFF)
        plan = batches.plan_batches(packet, max_hunks=1)
        reused = {"batch_id": "B-002", "status": "completed",
                  "failure_reason": None,
                  "verdicts": [json.loads(self._one_verdict_json(2))["verdicts"][0]],
                  "limitations": [],
                  "stats": {"model_requests": 1, "tokens_in": 10,
                            "tokens_out": 5, "tokens_in_estimated": 10,
                            "duration_ms": 1, "spot_checks_used": 0}}
        mock = model_adapter.MockAdapter([
            {"content": self._one_verdict_json(1, "risk")},
        ])
        rev = reviewer.Reviewer(mock)
        out = rev.review_batches(DIFF, _report_dict(), plan,
                                 reuse={"B-002": reused})
        self.assertEqual(len(mock.calls), 1)
        self.assertEqual(len(out["verdicts"]), 2)
        self.assertEqual([c["status"] for c in out["coverage"]],
                         ["judged", "judged"])
        self.assertTrue(any(s["reused"] for s in rev.last_batch_summary))


class TestMultiVerdict(unittest.TestCase):
    """One hunk may carry several verdicts (one per issue)."""

    def _v(self, vid, hunk, refs, verdict, issue, reason, scope="introduced"):
        header = ("@@ -1,3 +1,4 @@ " if hunk == 1
                  else "@@ -10,2 +11,3 @@ export function sendMessage(msg: string) {")
        return {"id": vid,
                "hunk_ref": {"file": "src/chat.ts", "hunk": hunk, "header": header},
                "report_item_refs": list(refs), "verdict": verdict,
                "scope": scope, "reason": reason, "issue": issue,
                "missing": None}

    def _multi_json(self, verdicts):
        return json.dumps({"verdicts": verdicts}, ensure_ascii=False)

    def test_prompt_says_per_issue(self):
        mock = model_adapter.MockAdapter([])
        rev = reviewer.Reviewer(mock)
        report = _report_dict()
        evidence = hunk_evidence.build_hunk_evidence(
            diffparse.parse_diff(DIFF), report["items"], report["unknown"])
        msgs = rev.build_prompt(DIFF, evidence)
        text = "\n".join(m["content"] for m in msgs)
        self.assertIn("按问题出判决", text)
        self.assertIn("同一 hunk 的多条 verdict issue 必须不同", text)
        self.assertIn("一句话问题名", text)
        self.assertNotIn("恰好一条 verdict", text)
        self.assertIn("按问题出判决；没有问题的 hunk 把「文件#编号」列进 clean，"
                      "不要逐条出 not_risk；每个 hunk 必须在 verdicts 或 clean "
                      "里出现恰好一次；同一问题只报一次",
                      reviewer._FINAL_INSTRUCTION)

    def test_prompt_self_check_second_issue(self):
        # 交卷前自查：模型找到一个问题就走，容易漏同 hunk 的第二个独立问题。
        mock = model_adapter.MockAdapter([])
        rev = reviewer.Reviewer(mock)
        report = _report_dict()
        evidence = hunk_evidence.build_hunk_evidence(
            diffparse.parse_diff(DIFF), report["items"], report["unknown"])
        msgs = rev.build_prompt(DIFF, evidence)
        text = "\n".join(m["content"] for m in msgs)
        self.assertIn(
            "交卷前逐 hunk 自查：除了已经报的问题，这个 hunk 还有没有"
            "原因、证据、修法都不同的第二个独立问题？"
            "有就再出一条 verdict，没有再交卷。", text)
        self.assertIn("交卷前逐 hunk 自查有没有第二个独立问题。",
                      reviewer._FINAL_INSTRUCTION)

    def test_prompt_three_categories_are_examples_not_whitelist(self):
        # 三类是重点举例不是白名单：白名单外的真问题也要报（2026-11-19 改措辞）。
        mock = model_adapter.MockAdapter([])
        rev = reviewer.Reviewer(mock)
        report = _report_dict()
        evidence = hunk_evidence.build_hunk_evidence(
            diffparse.parse_diff(DIFF), report["items"], report["unknown"])
        msgs = rev.build_prompt(DIFF, evidence)
        text = "\n".join(m["content"] for m in msgs)
        self.assertIn("重点判这三类", text)
        self.assertIn("这三类是重点举例，不是白名单：三类之外的真实风险也要报。",
                      text)
        self.assertNotIn("AI 只做三类事", text)
        self.assertNotIn("其余一律不归你", text)

    def test_prompt_deletion_only_hunk_checklist(self):
        # 纯删除 hunk 只判指定删除风险（2026-11-23 用户定：先提示词清单）。
        self.assertIn("纯删除 hunk 的判定范围", reviewer._SYSTEM_PROMPT)
        for phrase in ("守卫/校验被删", "初始化/默认行为被删", "清理逻辑被删",
                       "错误处理被删", "副作用被删", "承接它的新代码 hunk"):
            self.assertIn(phrase, reviewer._SYSTEM_PROMPT)
        self.assertIn("纯删除 hunk 只判系统提示里列的删除引发风险",
                      reviewer._FINAL_INSTRUCTION)
        self.assertIn("[删除风险-守卫]", reviewer._SYSTEM_PROMPT)

    def test_deletion_only_risk_needs_category_tag(self):
        # C 方案程序裁决（2026-11-23）：纯删除 hunk 的 risk 没标删除
        # 风险类别标签 → 降级 undetermined 并记 limitations；标了的
        # 保留；有新增行的 hunk 不受影响。
        hunks = [{"file": "src/chat.ts", "hunk": 1, "header": "@@ -1,3 +1,4 @@"},
                 {"file": "src/chat.ts", "hunk": 2, "header": "@@ -10,2 +11,3 @@"}]
        deletion_only = {("src/chat.ts", 2)}

        def raw(hunk, reason):
            return [{"id": "V-001",
                     "hunk_ref": {"file": "src/chat.ts", "hunk": hunk,
                                  "header": "@@ -1,3 +1,4 @@"},
                     "report_item_refs": [], "verdict": "risk",
                     "scope": "introduced", "reason": reason,
                     "issue": "问题", "missing": None}]

        rev = reviewer.Reviewer(model_adapter.MockAdapter([]))
        out, notes = rev._normalize_verdicts(
            raw(2, "删了默认选中逻辑"), [], hunks,
            deletion_only=deletion_only)
        self.assertEqual(out[0]["verdict"], "undetermined")
        self.assertTrue(any("deletion-only hunk risk" in n for n in notes))

        out, notes = rev._normalize_verdicts(
            raw(2, "[删除风险-初始化] 删了默认选中逻辑"), [], hunks,
            deletion_only=deletion_only)
        self.assertEqual(out[0]["verdict"], "risk")

        # 第六类（2026-11-24）：布局结构被删，[删除风险-布局] 标签保留 risk。
        out, notes = rev._normalize_verdicts(
            raw(2, "[删除风险-布局] 删了 width/height 100% 与 flex-end，"
                   "内容不再贴底撑满"), [], hunks,
            deletion_only=deletion_only)
        self.assertEqual(out[0]["verdict"], "risk")
        self.assertIn("[删除风险-布局]", reviewer._SYSTEM_PROMPT)

        out, notes = rev._normalize_verdicts(
            raw(1, "普通风险"), [], hunks, deletion_only=deletion_only)
        self.assertEqual(out[0]["verdict"], "risk")

    def test_prompt_no_evidence_hunk_judged_from_diff(self):
        # 没证据的 hunk 也要凭 diff 本身判（2026-11-19）：提示词要求每条
        # 判断引用 R-xxx，没证据的 hunk 没法满足就容易被跳过。空数组合规：
        # VERDICT_JSON_SCHEMA 的 report_item_refs 没有 minItems。
        mock = model_adapter.MockAdapter([])
        rev = reviewer.Reviewer(mock)
        report = _report_dict()
        evidence = hunk_evidence.build_hunk_evidence(
            diffparse.parse_diff(DIFF), report["items"], report["unknown"])
        msgs = rev.build_prompt(DIFF, evidence)
        text = "\n".join(m["content"] for m in msgs)
        self.assertIn(
            "没有证据条目的 hunk 也要判：直接凭 diff 本身判，"
            "没有可引用的条目时 report_item_refs 写空数组，"
            "不要因此漏判。", text)
        # 瘦身：已经不翻页了，提示词里不留翻页相关描述。
        self.assertNotIn("翻页", reviewer._SYSTEM_PROMPT)
        self.assertNotIn("页码", reviewer._SYSTEM_PROMPT)
        self.assertNotIn("翻页", reviewer._FINAL_INSTRUCTION)

    def test_two_risks_same_hunk_kept(self):
        mock = model_adapter.MockAdapter([
            {"content": self._multi_json([
                self._v("V-001", 1, ["R-001"], "risk", "token 不匹配",
                        "token 与注册的不一致"),
                self._v("V-002", 1, ["R-002"], "risk", "每次调用新建容器",
                        "每次调用都新建容器"),
                self._v("V-003", 2, ["R-002"], "not_risk", "无问题",
                        "clearHistory addition is safe"),
            ])}])
        rev = reviewer.Reviewer(mock)
        out = rev.review(DIFF, _report_dict())
        self.assertEqual(schemas.validate_review(out, _report_dict()), [])
        hunk1 = [v for v in out["verdicts"] if v["hunk_ref"]["hunk"] == 1]
        self.assertEqual(len(hunk1), 2)
        self.assertEqual([v["issue"] for v in hunk1],
                         ["token 不匹配", "每次调用新建容器"])
        self.assertEqual([c["status"] for c in out["coverage"]],
                         ["judged", "judged"])

    def test_risk_plus_not_risk_same_hunk_drops_not_risk(self):
        mock = model_adapter.MockAdapter([
            {"content": self._multi_json([
                self._v("V-001", 1, ["R-001"], "risk", "token 不匹配",
                        "token 与注册的不一致"),
                self._v("V-002", 1, ["R-002"], "not_risk", "无问题",
                        "looks safe"),
                self._v("V-003", 2, ["R-002"], "not_risk", "无问题",
                        "clearHistory addition is safe"),
            ])}])
        rev = reviewer.Reviewer(mock)
        out = rev.review(DIFF, _report_dict())
        self.assertEqual(len(out["verdicts"]), 2)
        self.assertTrue(all(v["hunk_ref"]["hunk"] != 1 or v["verdict"] == "risk"
                            for v in out["verdicts"]))
        self.assertTrue(any("already has a risk verdict" in lim
                            for lim in out["limitations"]))
        self.assertEqual(schemas.validate_review(out, _report_dict()), [])

    def test_duplicate_not_risk_same_hunk_dropped(self):
        mock = model_adapter.MockAdapter([
            {"content": self._multi_json([
                self._v("V-001", 1, ["R-001"], "not_risk", "无问题 A", "safe A"),
                self._v("V-002", 1, ["R-002"], "not_risk", "无问题 B", "safe B"),
                self._v("V-003", 2, ["R-002"], "not_risk", "无问题",
                        "clearHistory addition is safe"),
            ])}])
        rev = reviewer.Reviewer(mock)
        out = rev.review(DIFF, _report_dict())
        self.assertEqual(len(out["verdicts"]), 2)
        self.assertTrue(any("duplicate not_risk" in lim
                            for lim in out["limitations"]))

    def test_issue_derived_from_reason(self):
        v = self._v("V-001", 1, ["R-001"], "risk", "", "token 不匹配。还有别的")
        del v["issue"]
        mock = model_adapter.MockAdapter([
            {"content": self._multi_json([
                v,
                self._v("V-002", 2, ["R-002"], "not_risk", "无问题",
                        "clearHistory addition is safe"),
            ])}])
        rev = reviewer.Reviewer(mock)
        out = rev.review(DIFF, _report_dict())
        self.assertEqual(out["verdicts"][0]["issue"], "token 不匹配")
        self.assertFalse(any("has no issue label" in lim
                             for lim in out["limitations"]))

    def test_derive_issue(self):
        self.assertEqual(reviewer._derive_issue("token 不匹配。还有别的"),
                         "token 不匹配")
        self.assertEqual(reviewer._derive_issue("plain reason"), "plain reason")
        self.assertEqual(reviewer._derive_issue(""), "")
        self.assertEqual(reviewer._derive_issue(None), "")

    def test_carryover_prompt_and_outcomes(self):
        item = {"file": "src/chat.ts", "issue": "retry default flips behaviour",
                "reason": "retry 默认值改了行为", "prev_verdict": "risk",
                "head_sha": "e" * 40}
        payload = json.loads(_verdicts_json())
        payload["clean"] = []
        payload["carryover"] = [
            {"file": "src/chat.ts", "issue": "retry default flips behaviour",
             "outcome": "still_present", "note": "新快照里还在"}]
        mock = model_adapter.MockAdapter(
            [{"content": json.dumps(payload, ensure_ascii=False)}])
        rev = reviewer.Reviewer(mock)
        out = rev.review(DIFF, _report_dict(), "fix retry", carryover=[item])
        user_text = mock.calls[0]["messages"][1]["content"]
        self.assertIn("上一轮结论", user_text)
        self.assertIn("retry default flips behaviour", user_text)
        self.assertEqual(len(out["stats"]["carryover"]), 1)
        self.assertEqual(out["stats"]["carryover"][0]["outcome"],
                         "still_present")
        self.assertEqual(out["stats"]["carryover"][0]["prev_verdict"], "risk")

    def test_carryover_risk_without_evidence_dropped(self):
        item = {"file": "src/chat.ts", "issue": "retry default flips behaviour",
                "reason": "retry 默认值改了行为", "prev_verdict": "risk",
                "head_sha": "e" * 40}
        v1 = json.loads(_verdicts_json())["verdicts"][0]
        v1["report_item_refs"] = []
        payload = {"verdicts": [v1], "clean": ["src/chat.ts#2"],
                   "carryover": [
                       {"file": "src/chat.ts",
                        "issue": "retry default flips behaviour",
                        "outcome": "still_present", "note": ""}]}
        # The dropped risk leaves hunk 1 uncovered, so the gap fill
        # asks once more; the second reply judges it clean.
        gap_reply = {"verdicts": [], "clean": ["src/chat.ts#1"],
                     "carryover": []}
        mock = model_adapter.MockAdapter(
            [{"content": json.dumps(payload, ensure_ascii=False)},
             {"content": json.dumps(gap_reply, ensure_ascii=False)}])
        rev = reviewer.Reviewer(mock)
        out = rev.review(DIFF, _report_dict(), carryover=[item])
        self.assertFalse(any(v["verdict"] == "risk"
                             for v in out["verdicts"]))
        self.assertTrue(any("carried-over" in lim
                            for lim in out["limitations"]))

    def test_try_parse_submission_carryover(self):
        text = json.dumps({"verdicts": [], "clean": [], "carryover": [
            {"file": "a.ts", "issue": "x", "outcome": "fixed", "note": "gone"},
            {"file": "b.ts", "issue": "y", "outcome": "bogus", "note": ""}]})
        verdicts, clean, carry = reviewer.Reviewer._try_parse_submission(text)
        self.assertEqual(verdicts, [])
        self.assertEqual(carry, [{"file": "a.ts", "issue": "x",
                                  "outcome": "fixed", "note": "gone"}])

    def test_batch_status_aggregates(self):
        hunks = [{"file": "a.ts", "hunk": 1}]
        verdicts = [
            {"hunk_ref": {"file": "a.ts", "hunk": 1}, "verdict": "risk"},
            {"hunk_ref": {"file": "a.ts", "hunk": 1}, "verdict": "undetermined",
             "undetermined_kind": "failed"},
        ]
        self.assertEqual(reviewer._batch_status(verdicts, hunks), "completed")
        self.assertEqual(reviewer._batch_status(verdicts[1:], hunks), "failed")


if __name__ == "__main__":
    unittest.main()
