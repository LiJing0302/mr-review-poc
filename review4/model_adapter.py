"""Model access for review-4 (stdlib only).

Reads models.json (same format as examples/models.json), resolves the API
key from the environment, and calls the provider directly (no Pi):
  - openai-completions: POST {baseUrl}/chat/completions
  - openai-responses:   POST {baseUrl}/responses

The reviewer sees one uniform interface: call() returns
(content, tool_calls, usage) regardless of the underlying API.
call() accepts OpenAI chat-style messages; for the responses API the
adapter converts chat history (including tool calls / tool results) to
Responses input items, and converts the response back.

Structured output (response_format) and tools are never sent together:
some gateways reject the combination, and the old pipeline's tests
already assert structured calls carry no tools. The reviewer therefore
uses response_format only on the final, tool-free call.

MockAdapter returns canned replies from a preset script (tests only);
it never touches the network.
"""
from __future__ import annotations

import http.client
import json
import os
import subprocess
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field


class ModelAdapterError(Exception):
    """Raised on HTTP / network / malformed-response failures."""


class _TransportError(ModelAdapterError):
    """Transport failure only (not an HTTP error): the request never
    produced a usable response. _post retries these via curl; HTTP
    errors (wrong key, unknown model, ...) are raised as plain
    ModelAdapterError and are never retried."""


#: Browser User-Agent: Cloudflare-fronted gateways (suoxie.codes) reject
#: urllib's default "Python-urllib/..." UA with error 1010. Shared by the
#: urllib and curl transports.
_BROWSER_UA = ("Mozilla/5.0 (X11; Linux x86_64) "
               "AppleWebKit/537.36 (KHTML, like Gecko) "
               "Chrome/126.0.0.0 Safari/537.36")


def normalize_usage(usage) -> dict:
    """Normalise a provider usage dict to canonical token keys.

    OpenAI completions returns prompt_tokens/completion_tokens; the
    Responses API returns input_tokens/output_tokens. Keep every raw
    key (total_tokens, *_details, ...) and add the canonical
    input_tokens/output_tokens so callers never have to know which API
    produced the numbers. Missing counts are 0.

    (Before 2026-11-15 the reviewer read only prompt_tokens, so every
    Responses-API run reported tokens_in = 0 and the 30k budget never
    fired.)
    """
    raw = dict(usage or {})
    tokens_in = raw.get("input_tokens")
    if tokens_in is None:
        tokens_in = raw.get("prompt_tokens") or 0
    tokens_out = raw.get("output_tokens")
    if tokens_out is None:
        tokens_out = raw.get("completion_tokens") or 0
    raw["input_tokens"] = int(tokens_in)
    raw["output_tokens"] = int(tokens_out)
    return raw


def estimate_tokens(messages) -> int:
    """Pre-request input estimate (chars / 3, same estimator as
    report.item_token_cost).

    This is an ESTIMATE, not a guarantee: chars/3 can under-count
    non-ASCII text, so the post-request usage (normalize_usage) is
    the billed truth. It exists to refuse a request that is certain
    to overflow the model's context window before any tokens are
    spent — it must never be used to claim a request fits.
    """
    chars = 0
    for m in messages or []:
        content = m.get("content")
        if isinstance(content, str):
            chars += len(content)
        elif isinstance(content, list):
            for part in content:
                if isinstance(part, dict) and isinstance(part.get("text"), str):
                    chars += len(part["text"])
        for tc in (m.get("tool_calls") or []):
            chars += len(json.dumps(tc, ensure_ascii=False, default=str))
    return (chars + 2) // 3


@dataclass
class ModelConfig:
    provider: str
    model: str
    base_url: str
    api: str                      # openai-completions | openai-responses
    api_key: str
    max_tokens: int | None = None
    max_tokens_field: str = "max_tokens"
    sampling_params: dict = field(default_factory=dict)
    context_window: int | None = None
    supports_structured_output: bool = True


def load_models_config(path) -> dict:
    """Load a models.json file (same format as examples/models.json)."""
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def resolve_api_key(value) -> str:
    """Resolve an apiKey value: "$NAME" is read from the environment."""
    if not isinstance(value, str) or not value:
        raise ValueError("apiKey must be a non-empty string")
    if value.startswith("$"):
        name = value[1:]
        resolved = os.environ.get(name)
        if not resolved:
            raise ValueError(f"environment variable {name} is not set (apiKey {value!r})")
        return resolved
    return value


def resolve_model(config: dict, provider: str, model: str) -> ModelConfig:
    """Pick a provider/model out of a loaded models.json dict."""
    providers = config.get("providers") or {}
    if provider not in providers:
        raise ValueError(f"unknown provider {provider!r} (have: {sorted(providers)})")
    p = providers[provider]
    models = p.get("models") or []
    entry = next((m for m in models if m.get("id") == model), None)
    if entry is None:
        raise ValueError(
            f"unknown model {model!r} for provider {provider!r} "
            f"(have: {[m.get('id') for m in models]})")
    compat = entry.get("compat") or {}
    sampling = dict(entry.get("samplingParams") or {})
    return ModelConfig(
        provider=provider,
        model=model,
        base_url=(p.get("baseUrl") or "").rstrip("/"),
        api=p.get("api", "openai-completions"),
        api_key=resolve_api_key(p.get("apiKey", "")),
        max_tokens=entry.get("maxTokens"),
        max_tokens_field=compat.get("maxTokensField", "max_tokens"),
        sampling_params=sampling,
        context_window=entry.get("contextWindow"),
        supports_structured_output=bool(p.get("verificationStructuredOutput", True)),
    )


def _tool_to_completions(tool: dict) -> dict:
    """Normalise a tool to OpenAI completions style.

    Accepts completions style ({"type": "function", "function": {...}})
    or flat style ({"type": "function", "name": ..., "parameters": ...}).
    """
    if tool.get("type") == "function" and isinstance(tool.get("function"), dict):
        return tool
    fn = {k: v for k, v in tool.items() if k != "type"}
    return {"type": "function", "function": fn}


def _tool_to_responses(tool: dict) -> dict:
    """Normalise a tool to OpenAI responses style (flat, no "function" key)."""
    fn = tool.get("function") if isinstance(tool.get("function"), dict) else tool
    out = {"type": "function"}
    for k in ("name", "description", "parameters", "strict"):
        if k in fn:
            out[k] = fn[k]
    return out


def _chat_to_responses_input(messages: list) -> list:
    """Convert OpenAI chat-style history to Responses API input items.

    Assistant tool calls become function_call items; role=tool messages
    become function_call_output items. Everything else passes through
    as a message item.
    """
    out: list[dict] = []
    for m in messages:
        role = m.get("role")
        if role == "tool":
            out.append({"type": "function_call_output",
                        "call_id": m.get("tool_call_id"),
                        "output": m.get("content") or ""})
            continue
        tool_calls = m.get("tool_calls") or []
        content = m.get("content")
        if content:
            out.append({"role": role, "content": content})
        for tc in tool_calls:
            fn = tc.get("function") or {}
            args = fn.get("arguments")
            if not isinstance(args, str):
                args = json.dumps(args or {}, ensure_ascii=False)
            out.append({"type": "function_call",
                        "call_id": tc.get("id"),
                        "name": fn.get("name"),
                        "arguments": args})
        if not content and not tool_calls:
            out.append({"role": role, "content": ""})
    return out


def _normalise_tool_call(raw: dict) -> dict:
    """Normalise one raw tool call to {"id", "name", "arguments", "arguments_raw"}."""
    fn = raw.get("function") or {}
    name = fn.get("name") or raw.get("name") or ""
    args_raw = fn.get("arguments")
    if args_raw is None:
        args_raw = raw.get("arguments") or ""
    if not isinstance(args_raw, str):
        args_raw = json.dumps(args_raw, ensure_ascii=False)
    try:
        args = json.loads(args_raw) if args_raw else {}
    except (ValueError, TypeError):
        args = {}
    if not isinstance(args, dict):
        args = {}
    return {"id": raw.get("id") or raw.get("call_id") or "",
            "name": name, "arguments": args, "arguments_raw": args_raw}


def _parse_completions_response(data: dict):
    """Parse a non-streaming /chat/completions body."""
    choices = data.get("choices") or []
    if not choices:
        raise ModelAdapterError("completions response has no choices")
    msg = choices[0].get("message") or {}
    content = msg.get("content")
    tool_calls = [_normalise_tool_call(tc) for tc in (msg.get("tool_calls") or [])]
    usage = data.get("usage") or {}
    return content, tool_calls, usage


def _parse_completions_sse(body: bytes):
    """Parse a streaming /chat/completions body (SSE, data: {...} / [DONE]).

    Fallback for gateways that stream despite stream:false. Tool-call
    deltas are accumulated per index (arguments fragments concatenated).
    """
    content_parts: list[str] = []
    calls: dict[int, dict] = {}
    usage: dict = {}
    text = body.decode("utf-8", errors="replace")
    for line in text.splitlines():
        line = line.strip()
        if not line.startswith("data:"):
            continue
        payload = line[5:].strip()
        if payload in ("", "[DONE]"):
            continue
        try:
            chunk = json.loads(payload)
        except ValueError:
            continue
        if isinstance(chunk.get("usage"), dict):
            usage = chunk["usage"]
        for choice in chunk.get("choices") or []:
            delta = choice.get("delta") or {}
            if isinstance(delta.get("content"), str):
                content_parts.append(delta["content"])
            for tc in delta.get("tool_calls") or []:
                idx = tc.get("index", 0)
                cur = calls.setdefault(idx, {"id": "", "name": "", "arguments": ""})
                if tc.get("id"):
                    cur["id"] = tc["id"]
                fn = tc.get("function") or {}
                if fn.get("name"):
                    cur["name"] = fn["name"]
                if isinstance(fn.get("arguments"), str):
                    cur["arguments"] += fn["arguments"]
    tool_calls = []
    for idx in sorted(calls):
        c = calls[idx]
        tool_calls.append(_normalise_tool_call(
            {"id": c["id"], "function": {"name": c["name"], "arguments": c["arguments"]}}))
    return "".join(content_parts) or None, tool_calls, usage


def _parse_responses_response(data: dict):
    """Parse a /responses body (output items)."""
    content_parts: list[str] = []
    tool_calls: list[dict] = []
    for item in data.get("output") or []:
        if item.get("type") == "message":
            for part in item.get("content") or []:
                if part.get("type") == "output_text" and isinstance(part.get("text"), str):
                    content_parts.append(part["text"])
        elif item.get("type") == "function_call":
            tool_calls.append(_normalise_tool_call({
                "id": item.get("call_id"),
                "function": {"name": item.get("name"),
                             "arguments": item.get("arguments") or ""}}))
    content = "".join(content_parts) or None
    if content is None and isinstance(data.get("output_text"), str):
        content = data["output_text"]
    usage = data.get("usage") or {}
    return content, tool_calls, usage


class ModelAdapter:
    """Direct HTTP client for one provider/model (no Pi, no MCP)."""

    def __init__(self, config: ModelConfig):
        if config.api not in ("openai-completions", "openai-responses"):
            raise ValueError(f"unsupported api {config.api!r}")
        if not config.base_url:
            raise ValueError("base_url must be non-empty")
        if not config.api_key:
            raise ValueError("api_key must be non-empty")
        self.config = config

    @classmethod
    def from_config(cls, path, provider: str, model: str) -> "ModelAdapter":
        return cls(resolve_model(load_models_config(path), provider, model))

    @property
    def supports_structured_output(self) -> bool:
        return self.config.supports_structured_output

    # -- public ---------------------------------------------------------

    def call(self, messages, tools=None, response_format=None, timeout=120):
        """One model call.

        Returns (content, tool_calls, usage):
          content: str | None (assistant text, None when only tool calls)
          tool_calls: [{"id", "name", "arguments": dict, "arguments_raw": str}]
          usage: dict with canonical input_tokens/output_tokens (plus
            the provider's raw keys); may be {} when the provider
            reports nothing.
        Raises ModelAdapterError on HTTP / network / malformed responses.
        """
        if self.config.api == "openai-completions":
            content, tool_calls, usage = self._call_completions(
                messages, tools, response_format, timeout)
        else:
            content, tool_calls, usage = self._call_responses(
                messages, tools, response_format, timeout)
        return content, tool_calls, normalize_usage(usage)

    # -- completions ----------------------------------------------------

    def _call_completions(self, messages, tools, response_format, timeout):
        payload: dict = {"model": self.config.model, "messages": messages,
                         "stream": False}
        if self.config.max_tokens is not None:
            payload[self.config.max_tokens_field] = self.config.max_tokens
        for k, v in self.config.sampling_params.items():
            payload.setdefault(k, v)
        if tools:
            payload["tools"] = [_tool_to_completions(t) for t in tools]
        if response_format is not None:
            payload["response_format"] = self._completions_response_format(response_format)
        return self._post("/chat/completions", payload, timeout, _parse_completions_response,
                          sse_fallback=_parse_completions_sse)

    @staticmethod
    def _completions_response_format(response_format: dict) -> dict:
        if "type" in response_format:
            return response_format
        return {"type": "json_schema",
                "json_schema": {"name": response_format.get("name", "response"),
                                "schema": response_format.get("schema", response_format)}}

    # -- responses ------------------------------------------------------

    def _call_responses(self, messages, tools, response_format, timeout):
        payload: dict = {"model": self.config.model,
                         "input": _chat_to_responses_input(messages),
                         "stream": False}
        if self.config.max_tokens is not None:
            payload["max_output_tokens"] = self.config.max_tokens
        for k, v in self.config.sampling_params.items():
            if k == "chat_template_kwargs":
                continue  # not a responses-API field
            payload.setdefault(k, v)
        if tools:
            payload["tools"] = [_tool_to_responses(t) for t in tools]
        if response_format is not None:
            payload["text"] = {"format": self._responses_text_format(response_format)}
        return self._post("/responses", payload, timeout, _parse_responses_response)

    @staticmethod
    def _responses_text_format(response_format: dict) -> dict:
        if response_format.get("type") == "json_schema":
            js = response_format.get("json_schema") or {}
            return {"type": "json_schema", "name": js.get("name", "response"),
                    "schema": js.get("schema", {}),
                    **({"strict": js["strict"]} if "strict" in js else {})}
        if response_format.get("type") == "json_object":
            return {"type": "json_object"}
        # plain schema dict
        return {"type": "json_schema", "name": response_format.get("name", "response"),
                "schema": response_format.get("schema", response_format)}

    # -- transport ------------------------------------------------------

    def _post(self, path, payload, timeout, parse, sse_fallback=None):
        """POST a JSON payload; parse the response.

        Transport: urllib first; on a transport failure (proxy truncates
        a chunked read, connection reset, timeout) the same POST is
        retried once via curl, whose transfer is robust through this
        sandbox's egress proxy (freetoken-bots scan_via_curl precedent).
        HTTP errors are not retried. Model calls are stateless, so a
        retry cannot double-apply anything.
        """
        url = self.config.base_url + path
        body = json.dumps(payload, ensure_ascii=False).encode()
        try:
            raw, ctype = self._post_urllib(url, body, timeout)
        except _TransportError:
            raw, ctype = self._post_curl(url, body, timeout)
        if sse_fallback is not None and "text/event-stream" in ctype:
            return sse_fallback(raw)
        try:
            data = json.loads(raw.decode("utf-8"))
        except ValueError as e:
            raise ModelAdapterError(
                f"non-JSON response from {url}: {raw[:200]!r}") from e
        if not isinstance(data, dict):
            raise ModelAdapterError(f"unexpected response shape from {url}: {type(data)}")
        if data.get("error"):
            raise ModelAdapterError(f"provider error from {url}: {data['error']}")
        return parse(data)

    def _post_urllib(self, url, body, timeout):
        """One POST via urllib. Returns (raw_bytes, content_type).

        Raises ModelAdapterError on HTTP errors, _TransportError when no
        usable response arrived at all.
        """
        req = urllib.request.Request(
            url, data=body,
            headers={"Content-Type": "application/json",
                     "Accept": "application/json",
                     "User-Agent": _BROWSER_UA,
                     "Authorization": f"Bearer {self.config.api_key}"},
            method="POST")
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return resp.read(), resp.headers.get("Content-Type", "")
        except urllib.error.HTTPError as e:
            detail = e.read().decode("utf-8", errors="replace")[:500]
            raise ModelAdapterError(f"HTTP {e.code} from {url}: {detail}") from e
        except (urllib.error.URLError, TimeoutError, OSError,
                http.client.IncompleteRead) as e:
            # IncompleteRead: the egress proxy truncated a chunked
            # response mid-body (seen against suoxie.codes, 2026-11-13).
            raise _TransportError(f"request to {url} failed: {e}") from e

    def _post_curl(self, url, body, timeout):
        """One POST via curl (fallback transport). Returns (raw, ctype).

        Same request as _post_urllib; curl's transfer survives the
        proxy truncation that breaks urllib chunked reads. Raises
        ModelAdapterError on any failure. The API key travels in an
        -H argument (same as the freetoken-bots curl precedent); it is
        never included in error messages.
        """
        cmd = ["curl", "-sS", "--max-time", str(timeout),
               "--retry", "2", "--retry-all-errors",
               "-H", "Content-Type: application/json",
               "-H", "Accept: application/json",
               "-H", "User-Agent: " + _BROWSER_UA,
               "-H", "Authorization: Bearer " + self.config.api_key,
               "--data-binary", "@-",
               "-w", "\n%{http_code} %{content_type}",
               url]
        try:
            proc = subprocess.run(cmd, input=body, capture_output=True,
                                  timeout=timeout + 15)
        except subprocess.TimeoutExpired as e:
            raise ModelAdapterError(
                f"curl request to {url} timed out after {timeout}s") from e
        except OSError as e:
            raise ModelAdapterError(f"curl request to {url} failed: {e}") from e
        if proc.returncode != 0:
            err = proc.stderr.decode("utf-8", errors="replace").strip()[:300]
            raise ModelAdapterError(
                f"curl request to {url} failed (exit {proc.returncode}): {err}")
        out = proc.stdout
        try:
            raw, trailer = out.rsplit(b"\n", 1)
            code, _, ctype = trailer.decode("utf-8", errors="replace").partition(" ")
            status = int(code)
        except ValueError as e:
            raise ModelAdapterError(
                f"curl response from {url} has no status trailer: {out[-100:]!r}") from e
        if status != 200:
            detail = raw.decode("utf-8", errors="replace")[:500]
            raise ModelAdapterError(f"HTTP {status} from {url}: {detail}")
        return raw, ctype.strip()


class MockAdapter:
    """Test double: returns canned replies from a preset script.

    script: list of {"content": str|None, "tool_calls": [...], "usage": {...}}.
    tool_calls entries are {"id"?, "name", "arguments": dict}.
    Never touches the network. Raises RuntimeError when the script runs
    out (a test bug, not a model error — never retried as one).
    """

    def __init__(self, script, repeat_last=False):
        self.script = list(script)
        self.repeat_last = repeat_last
        self.calls: list[dict] = []   # (messages, tools, response_format)
        self._index = 0

    @property
    def supports_structured_output(self) -> bool:
        return True

    def call(self, messages, tools=None, response_format=None, timeout=120):
        self.calls.append({"messages": [dict(m) for m in messages],
                           "tools": tools,
                           "response_format": response_format,
                           "timeout": timeout})
        if self._index >= len(self.script):
            if self.repeat_last and self.script:
                reply = self.script[-1]
            else:
                raise RuntimeError(
                    f"MockAdapter script exhausted after {len(self.script)} calls")
        else:
            reply = self.script[self._index]
            self._index += 1
        content = reply.get("content")
        tool_calls = []
        for i, tc in enumerate(reply.get("tool_calls") or []):
            tool_calls.append({
                "id": tc.get("id", f"mock-{self._index}-{i}"),
                "name": tc.get("name", ""),
                "arguments": dict(tc.get("arguments") or {}),
                "arguments_raw": json.dumps(tc.get("arguments") or {},
                                            ensure_ascii=False),
            })
        return content, tool_calls, normalize_usage(reply.get("usage") or {})
