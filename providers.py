"""Model provider layer: OpenAI, Anthropic, Gemini, and Ollama.

All providers take and return the same neutral shapes:
- messages: {"role": "user", "content": str}
            {"role": "assistant", "content": str, "tool_calls": [{"id", "name", "input"}]}
            {"role": "tool_results", "results": [{"id", "name", "output", "is_error"}]}
- reply:    {"text": str, "tool_calls": [...], "usage": {"input": int, "output": int}, "model": str}

Features: streaming text, tool calling, token usage, retries with backoff,
rate-limit handling (Retry-After), and an optional response cache.
API keys come only from environment variables.
"""

import copy
import hashlib
import json
import os
import threading
import time
import urllib.error
import urllib.request
from collections import OrderedDict

ANTHROPIC_VERSION = "2023-06-01"
RETRY_CODES = {408, 409, 429, 500, 502, 503, 504, 529}

PROVIDERS = {
    "anthropic": {
        "default_model": "claude-sonnet-4-5",
        "env_key": "ANTHROPIC_API_KEY",
        "env_base": "ANTHROPIC_BASE_URL",
        "default_base": "https://api.anthropic.com",
    },
    "openai": {
        "default_model": "gpt-4.1",
        "env_key": "OPENAI_API_KEY",
        "env_base": "OPENAI_BASE_URL",
        "default_base": "https://api.openai.com/v1",
    },
    "gemini": {
        "default_model": "gemini-2.5-flash",
        "env_key": "GEMINI_API_KEY",
        "env_base": "GEMINI_BASE_URL",
        "default_base": "https://generativelanguage.googleapis.com/v1beta",
    },
    "ollama": {
        "default_model": "qwen2.5-coder:7b",
        "env_key": "OLLAMA_API_KEY",
        "env_base": "OLLAMA_HOST",
        "default_base": "http://localhost:11434",
    },
}
PROVIDER_ORDER = ["anthropic", "openai", "gemini", "ollama"]


class ProviderError(RuntimeError):
    pass


# ---------- config ----------

def load_dotenv(path):
    """Load KEY=VALUE lines from .env without overriding real env vars."""
    try:
        with open(path, "r", encoding="utf-8") as handle:
            lines = handle.read().splitlines()
    except OSError:
        return
    for line in lines:
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[7:].strip()
        if "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
            value = value[1:-1]
        if key and key not in os.environ:
            os.environ[key] = value


PLACEHOLDER_KEYS = {
    "MY_ANTHROPIC_API_KEY", "YOUR_API_KEY", "YOUR_OPENAI_API_KEY",
    "YOUR_GEMINI_API_KEY", "CHANGEME", "REPLACE_ME",
}


def api_key_for(provider):
    info = PROVIDERS.get(provider)
    if not info:
        return ""
    key = os.environ.get(info["env_key"], "").strip()
    if key.upper() in PLACEHOLDER_KEYS:
        return ""
    return key


def base_url_for(provider, override=None):
    info = PROVIDERS[provider]
    base = (override or os.environ.get(info["env_base"]) or info["default_base"]).strip()
    return base.rstrip("/")


def default_model(provider):
    return os.environ.get(PROVIDERS[provider]["env_key"].replace("_API_KEY", "_MODEL"), "") or PROVIDERS[provider]["default_model"]


def provider_ready(provider):
    if provider not in PROVIDERS:
        return False
    if provider == "ollama":
        return True
    return bool(api_key_for(provider))


def is_local_provider(provider, base_url=None):
    """Return True when prompts stay on the local machine / private LAN."""
    if provider != "ollama":
        return False
    import ollama_client
    return ollama_client.is_local_host(base_url or base_url_for("ollama"))


def resolve_provider(preferred="auto", local_only=False):
    """Pick a provider. 'auto' uses the first cloud provider with a key, else Ollama.

    When `local_only=True`, cloud providers are never selected.
    """
    if local_only:
        if preferred and preferred not in ("auto", "ollama"):
            raise ProviderError(
                "Local-only privacy mode is enabled. Switch off Local-only mode to use %s." % preferred
            )
        return "ollama"
    if preferred and preferred != "auto":
        if preferred not in PROVIDERS:
            raise ProviderError("Unknown provider: %s" % preferred)
        return preferred
    for name in PROVIDER_ORDER[:3]:
        if api_key_for(name):
            return name
    return "ollama"


# ---------- cache ----------

class ResponseCache:
    """Thread-safe LRU response cache that returns defensive copies."""

    def __init__(self, maxsize=128):
        self.maxsize = maxsize
        self._data = OrderedDict()
        self._lock = threading.Lock()
        self.hits = 0
        self.misses = 0

    def get(self, key):
        with self._lock:
            if key in self._data:
                self._data.move_to_end(key)
                self.hits += 1
                return copy.deepcopy(self._data[key])
            self.misses += 1
            return None

    def put(self, key, value):
        with self._lock:
            self._data[key] = copy.deepcopy(value)
            self._data.move_to_end(key)
            while len(self._data) > self.maxsize:
                self._data.popitem(last=False)

    def clear(self):
        with self._lock:
            self._data.clear()
            self.hits = 0
            self.misses = 0

    def stats(self):
        with self._lock:
            return {"entries": len(self._data), "hits": self.hits, "misses": self.misses}


CACHE = ResponseCache()


def _redact_key(message, api_key):
    if not message:
        return ""
    if api_key and len(api_key) >= 8:
        message = message.replace(api_key, "[REDACTED]")
    return message


# ---------- http ----------

def _clean_http_error(exc, api_key=""):
    try:
        detail = exc.read().decode("utf-8", errors="replace")
    except Exception:
        detail = ""
    finally:
        try:
            exc.close()
        except Exception:
            pass
    try:
        data = json.loads(detail)
        error = data.get("error", data)
        if isinstance(error, dict):
            detail = error.get("message") or json.dumps(error)
        elif isinstance(error, str):
            detail = error
    except ValueError:
        pass
    return _redact_key("HTTP %d: %s" % (exc.code, detail[:500]), api_key)


def _open(url, body, headers, timeout, max_retries=3, api_key=""):
    """Open a URL with retries on rate limits and server errors. Returns the response."""
    base_delay = float(os.environ.get("FORGE_RETRY_BASE", "1"))
    last_error = None
    for attempt in range(max_retries + 1):
        request = urllib.request.Request(
            url,
            data=json.dumps(body).encode("utf-8"),
            headers=dict({"content-type": "application/json"}, **headers),
            method="POST",
        )
        try:
            return urllib.request.urlopen(request, timeout=timeout)
        except urllib.error.HTTPError as exc:
            retry_after = exc.headers.get("retry-after") if exc.headers else None
            message = _clean_http_error(exc, api_key=api_key)
            if exc.code in RETRY_CODES and attempt < max_retries:
                wait = base_delay * (2 ** attempt)
                if retry_after:
                    try:
                        wait = min(15.0, max(wait, float(retry_after)))
                    except ValueError:
                        pass
                time.sleep(wait)
                last_error = message
                continue
            raise ProviderError(message)
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            reason = getattr(exc, "reason", exc)
            last_error = _redact_key("cannot connect to %s: %s" % (url, reason), api_key)
            if attempt < max_retries:
                time.sleep(base_delay * (2 ** attempt))
                continue
            raise ProviderError(last_error)
    raise ProviderError(last_error or "request failed")


def _iter_sse(response):
    """Yield parsed JSON objects from a text/event-stream response."""
    buffer = []
    for raw in response:
        line = raw.decode("utf-8", errors="replace").rstrip("\r\n")
        if line == "":
            if buffer:
                text = "\n".join(buffer)
                buffer = []
                try:
                    yield json.loads(text)
                except ValueError:
                    pass
            continue
        if line.startswith("data:"):
            value = line[5:].strip()
            if value and value != "[DONE]":
                buffer.append(value)
    if buffer:
        text = "\n".join(buffer)
        try:
            yield json.loads(text)
        except ValueError:
            pass


def _estimate_tokens(text):
    return max(1, len(text) // 4) if text else 0


def _parse_args(raw):
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str) and raw.strip():
        try:
            value = json.loads(raw)
            return value if isinstance(value, dict) else {}
        except ValueError:
            return {}
    return {}


# ---------- Anthropic ----------

def _anthropic_messages(messages):
    out = []

    def append_user(blocks):
        if out and out[-1]["role"] == "user":
            prev = out[-1]["content"]
            if isinstance(prev, str):
                prev = [{"type": "text", "text": prev}]
            if isinstance(blocks, str):
                blocks = [{"type": "text", "text": blocks}]
            out[-1]["content"] = prev + blocks
        else:
            out.append({"role": "user", "content": blocks})

    for m in messages:
        role = m["role"]
        if role == "user":
            append_user(m["content"])
        elif role == "assistant":
            blocks = []
            if m.get("content"):
                blocks.append({"type": "text", "text": m["content"]})
            for tc in m.get("tool_calls") or []:
                blocks.append({"type": "tool_use", "id": tc["id"], "name": tc["name"], "input": tc["input"]})
            out.append({"role": "assistant", "content": blocks or [{"type": "text", "text": ""}]})
        elif role == "tool_results":
            append_user([{
                "type": "tool_result",
                "tool_use_id": r["id"],
                "content": r["output"],
                "is_error": bool(r.get("is_error")),
            } for r in m["results"]])
    return out


def _anthropic_complete(api_key, base, model, messages, tools, system, max_tokens, on_text, timeout):
    url = base + ("/messages" if base.endswith("/v1") else "/v1/messages")
    body = {
        "model": model,
        "max_tokens": max_tokens,
        "system": system,
        "messages": _anthropic_messages(messages),
        "stream": bool(on_text),
    }
    if tools:
        body["tools"] = tools
    headers = {"x-api-key": api_key, "anthropic-version": ANTHROPIC_VERSION}
    text_parts, calls, usage = [], [], {"input": 0, "output": 0}
    with _open(url, body, headers, timeout, api_key=api_key) as response:
        if not on_text:
            data = json.load(response)
            for block in data.get("content", []):
                if block.get("type") == "text":
                    text_parts.append(block.get("text", ""))
                elif block.get("type") == "tool_use":
                    calls.append({"id": block.get("id", ""), "name": block.get("name", ""), "input": block.get("input") or {}})
            u = data.get("usage") or {}
            usage = {"input": u.get("input_tokens", 0), "output": u.get("output_tokens", 0)}
        else:
            blocks = {}
            for event in _iter_sse(response):
                kind = event.get("type")
                if kind == "message_start":
                    usage["input"] = (event.get("message", {}).get("usage") or {}).get("input_tokens", 0)
                elif kind == "content_block_start":
                    block = event.get("content_block") or {}
                    blocks[event.get("index", 0)] = {
                        "type": block.get("type"), "id": block.get("id", ""),
                        "name": block.get("name", ""), "json": "", "text": "",
                    }
                elif kind == "content_block_delta":
                    block = blocks.get(event.get("index", 0))
                    delta = event.get("delta") or {}
                    if not block:
                        continue
                    if delta.get("type") == "text_delta":
                        block["text"] += delta.get("text", "")
                        if delta.get("text"):
                            on_text(delta["text"])
                    elif delta.get("type") == "input_json_delta":
                        block["json"] += delta.get("partial_json", "")
                elif kind == "message_delta":
                    usage["output"] = (event.get("usage") or {}).get("output_tokens", usage["output"])
            for index in sorted(blocks):
                block = blocks[index]
                if block["type"] == "text":
                    text_parts.append(block["text"])
                elif block["type"] == "tool_use":
                    calls.append({"id": block["id"], "name": block["name"], "input": _parse_args(block["json"])})
    if on_text and not usage["input"]:
        usage["input"] = _estimate_tokens(json.dumps(_anthropic_messages(messages)))
        usage["output"] = _estimate_tokens("".join(text_parts))
    return {"text": "".join(text_parts).strip(), "tool_calls": calls, "usage": usage, "model": model}


# ---------- OpenAI (and compatible servers) ----------

def _openai_messages(messages, system):
    out = []
    if system:
        out.append({"role": "system", "content": system})
    for m in messages:
        role = m["role"]
        if role == "user":
            out.append({"role": "user", "content": m["content"]})
        elif role == "assistant":
            item = {"role": "assistant", "content": m.get("content") or ""}
            calls = m.get("tool_calls") or []
            if calls:
                item["tool_calls"] = [{
                    "id": tc["id"], "type": "function",
                    "function": {"name": tc["name"], "arguments": json.dumps(tc["input"], ensure_ascii=False)},
                } for tc in calls]
            out.append(item)
        elif role == "tool_results":
            for r in m["results"]:
                out.append({"role": "tool", "tool_call_id": r["id"], "content": r["output"]})
    return out


def _openai_tools(tools):
    return [{"type": "function", "function": {
        "name": t["name"], "description": t["description"], "parameters": t["input_schema"],
    }} for t in tools]


def _openai_complete(api_key, base, model, messages, tools, system, max_tokens, on_text, timeout):
    url = base + "/chat/completions"
    body = {
        "model": model,
        "messages": _openai_messages(messages, system),
        "max_tokens": max_tokens,
        "stream": bool(on_text),
    }
    if tools:
        body["tools"] = _openai_tools(tools)
    headers = {"authorization": "Bearer " + api_key} if api_key else {}
    text_parts, calls, usage = [], [], {"input": 0, "output": 0}
    with _open(url, body, headers, timeout, api_key=api_key) as response:
        if not on_text:
            data = json.load(response)
            if data.get("error") and not data.get("choices"):
                raise ProviderError(str(data["error"].get("message", data["error"])))
            choices = data.get("choices") or []
            msg = (choices[0].get("message") if choices else {}) or {}
            text_parts.append(msg.get("content") or "")
            for tc in msg.get("tool_calls") or []:
                fn = tc.get("function") or {}
                calls.append({"id": tc.get("id", ""), "name": fn.get("name", ""), "input": _parse_args(fn.get("arguments"))})
            u = data.get("usage") or {}
            usage = {"input": u.get("prompt_tokens", 0), "output": u.get("completion_tokens", 0)}
        else:
            pending = {}
            for chunk in _iter_sse(response):
                u = chunk.get("usage")
                if u:
                    usage = {"input": u.get("prompt_tokens", 0), "output": u.get("completion_tokens", 0)}
                for choice in chunk.get("choices") or []:
                    delta = choice.get("delta") or {}
                    if delta.get("content"):
                        text_parts.append(delta["content"])
                        on_text(delta["content"])
                    for tc in delta.get("tool_calls") or []:
                        index = tc.get("index", 0)
                        slot = pending.setdefault(index, {"id": "", "name": "", "arguments": ""})
                        if tc.get("id"):
                            slot["id"] = tc["id"]
                        fn = tc.get("function") or {}
                        if fn.get("name"):
                            slot["name"] += fn["name"]
                        if fn.get("arguments"):
                            slot["arguments"] += fn["arguments"]
            for index in sorted(pending):
                slot = pending[index]
                calls.append({"id": slot["id"] or "call_%d" % (index + 1), "name": slot["name"], "input": _parse_args(slot["arguments"])})
    if on_text and not usage["input"] and not usage["output"]:
        usage["input"] = _estimate_tokens(json.dumps(_openai_messages(messages, system)))
        usage["output"] = _estimate_tokens("".join(text_parts))
    return {"text": "".join(text_parts).strip(), "tool_calls": calls, "usage": usage, "model": model}


# ---------- Gemini ----------

def _gemini_messages(messages):
    contents = []

    def append_user(parts):
        if contents and contents[-1]["role"] == "user":
            contents[-1]["parts"].extend(parts)
        else:
            contents.append({"role": "user", "parts": list(parts)})

    for m in messages:
        role = m["role"]
        if role == "user":
            append_user([{"text": m["content"]}])
        elif role == "assistant":
            parts = []
            if m.get("content"):
                parts.append({"text": m["content"]})
            for tc in m.get("tool_calls") or []:
                parts.append({"functionCall": {"name": tc["name"], "args": tc["input"] or {}}})
            contents.append({"role": "model", "parts": parts or [{"text": ""}]})
        elif role == "tool_results":
            parts = [{
                "functionResponse": {"name": r["name"], "response": {"result": r["output"]}},
            } for r in m["results"]]
            if parts:
                append_user(parts)
    return contents


def _gemini_tools(tools):
    return [{"functionDeclarations": [{
        "name": t["name"], "description": t["description"], "parameters": t["input_schema"],
    } for t in tools]}]


def _gemini_complete(api_key, base, model, messages, tools, system, max_tokens, on_text, timeout):
    action = "streamGenerateContent?alt=sse" if on_text else "generateContent"
    url = "%s/models/%s:%s" % (base, model, action)
    body = {
        "contents": _gemini_messages(messages),
        "generationConfig": {"maxOutputTokens": max_tokens},
    }
    if system:
        body["systemInstruction"] = {"parts": [{"text": system}]}
    if tools:
        body["tools"] = _gemini_tools(tools)
    headers = {"x-goog-api-key": api_key}
    text_parts, calls, usage = [], [], {"input": 0, "output": 0}

    def handle_chunk(data):
        feedback = data.get("promptFeedback") or {}
        if feedback.get("blockReason"):
            raise ProviderError("Gemini blocked the prompt: %s" % feedback["blockReason"])
        u = data.get("usageMetadata") or {}
        if u:
            usage["input"] = u.get("promptTokenCount", usage["input"])
            usage["output"] = u.get("candidatesTokenCount", usage["output"])
        candidates = data.get("candidates") or []
        if not candidates:
            return
        parts = ((candidates[0].get("content") or {}).get("parts")) or []
        for part in parts:
            if part.get("text"):
                text_parts.append(part["text"])
                if on_text:
                    on_text(part["text"])
            if part.get("functionCall"):
                fc = part["functionCall"]
                calls.append({
                    "id": fc.get("id") or "call_%d" % (len(calls) + 1),
                    "name": fc.get("name", ""),
                    "input": fc.get("args") or {},
                })

    with _open(url, body, headers, timeout, api_key=api_key) as response:
        if on_text:
            for chunk in _iter_sse(response):
                handle_chunk(chunk)
        else:
            handle_chunk(json.load(response))
    if on_text and not usage["input"] and not usage["output"]:
        usage["input"] = _estimate_tokens(json.dumps(_gemini_messages(messages)))
        usage["output"] = _estimate_tokens("".join(text_parts))
    return {"text": "".join(text_parts).strip(), "tool_calls": calls, "usage": usage, "model": model}


# ---------- Ollama ----------

def _ollama_messages(messages, system):
    out = [{"role": "system", "content": system}] if system else []
    for m in messages:
        role = m["role"]
        if role == "user":
            out.append({"role": "user", "content": m["content"]})
        elif role == "assistant":
            item = {"role": "assistant", "content": m.get("content") or ""}
            calls = m.get("tool_calls") or []
            if calls:
                item["tool_calls"] = [{"function": {"name": tc["name"], "arguments": tc["input"]}} for tc in calls]
            out.append(item)
        elif role == "tool_results":
            for r in m["results"]:
                out.append({"role": "tool", "tool_name": r["name"], "content": r["output"]})
    return out


def _ollama_complete(api_key, base, model, messages, tools, system, max_tokens, on_text, timeout,
                     options=None, cancel_event=None):
    import ollama_client

    options = dict(options or {})
    tool_mode = str(options.get("tool_mode") or "auto").lower()
    cached_cap = ollama_client.cached_supports_tools(model, base, check_cached_only=True) if tool_mode == "auto" else None
    use_fallback = bool(tools) and (tool_mode == "fallback" or (tool_mode == "auto" and cached_cap is False))
    keep_alive = options.get("keep_alive")
    allowed_names = [t["name"] for t in (tools or [])]

    def build_options():
        opts = {"num_predict": max_tokens}
        if options.get("temperature") is not None:
            opts["temperature"] = float(options["temperature"])
        if options.get("top_p") is not None:
            opts["top_p"] = float(options["top_p"])
        if options.get("num_ctx") and int(options["num_ctx"]) > 0:
            opts["num_ctx"] = int(options["num_ctx"])
        return opts

    def run_once(fallback_mode):
        eff_system = system or ""
        if fallback_mode and tools:
            extra = ollama_client.format_fallback_tool_prompt(tools)
            eff_system = (eff_system + "\n\n" + extra).strip() if eff_system else extra
        url = ollama_client.normalize_host(base) + "/api/chat"
        body = {
            "model": model,
            "messages": _ollama_messages(messages, eff_system),
            "stream": bool(on_text),
            "options": build_options(),
        }
        if keep_alive is not None and keep_alive != "":
            body["keep_alive"] = keep_alive
        if tools and not fallback_mode:
            body["tools"] = [{"type": "function", "function": {
                "name": t["name"], "description": t["description"], "parameters": t["input_schema"],
            }} for t in tools]
        headers = {"authorization": "Bearer " + api_key} if api_key else {}
        text_parts, calls, usage = [], [], {"input": 0, "output": 0}

        def handle_message(data):
            if data.get("error"):
                raise ProviderError(ollama_client.friendly_error(data["error"], base, model))
            message = data.get("message") or {}
            if message.get("content"):
                text_parts.append(message["content"])
                if on_text:
                    on_text(message["content"])
            for call in message.get("tool_calls") or []:
                fn = call.get("function") or {}
                calls.append({
                    "id": call.get("id") or "call_%d" % (len(calls) + 1),
                    "name": fn.get("name", ""),
                    "input": _parse_args(fn.get("arguments")),
                })
            if data.get("done"):
                if data.get("prompt_eval_count"):
                    usage["input"] = data["prompt_eval_count"]
                if data.get("eval_count"):
                    usage["output"] = data["eval_count"]

        with _open(url, body, headers, timeout, api_key=api_key) as response:
            if on_text:
                for raw in response:
                    if cancel_event is not None and cancel_event.is_set():
                        break
                    line = raw.decode("utf-8", errors="replace").strip()
                    if not line:
                        continue
                    try:
                        handle_message(json.loads(line))
                    except ValueError:
                        continue
            else:
                raw_text = response.read().decode("utf-8", errors="replace").strip()
                try:
                    handle_message(json.loads(raw_text) if raw_text else {})
                except ValueError:
                    raise ProviderError(ollama_client.friendly_error("malformed response from Ollama", base, model))

        full_text = "".join(text_parts).strip()
        # Apply structured tool-call fallback when requested OR when model emitted fallback tags
        if tools and not calls and (fallback_mode or "<tool_call>" in full_text.lower()):
            cleaned, parsed = ollama_client.parse_tool_calls_from_text(full_text, allowed_names)
            if parsed:
                full_text = cleaned
                calls = parsed

        if on_text and not usage["input"] and not usage["output"]:
            usage["input"] = _estimate_tokens(json.dumps(_ollama_messages(messages, eff_system)))
            usage["output"] = _estimate_tokens("".join(text_parts))
        return {
            "text": full_text,
            "tool_calls": calls,
            "usage": usage,
            "model": model,
            "tool_fallback": bool(fallback_mode),
        }

    try:
        return run_once(use_fallback)
    except ProviderError as exc:
        msg_low = str(exc).lower()
        # Auto-fallback once when a local model rejects native tool calling
        if tools and not use_fallback and tool_mode == "auto" and (
            "does not support tools" in msg_low or "tool calling is not supported" in msg_low
        ):
            ollama_client.set_cached_supports_tools(model, False, base_url=base)
            try:
                return run_once(True)
            except ProviderError as retry_exc:
                raise ProviderError(ollama_client.friendly_error(retry_exc, base, model))
        raise ProviderError(ollama_client.friendly_error(exc, base, model))


# ---------- public API ----------

def complete(provider, model=None, messages=None, tools=None, system="", api_key=None,
             base_url=None, max_tokens=4096, on_text=None, timeout=None, use_cache=False,
             provider_options=None, cancel_event=None, local_only=False):
    """Run one model call. `on_text` enables streaming and gets each text piece."""
    if provider not in PROVIDERS:
        raise ProviderError("Unknown provider: %s" % provider)
    if local_only and provider != "ollama":
        raise ProviderError(
            "Local-only privacy mode is enabled. Refusing to send prompts to cloud provider %s." % provider
        )
    model = model or default_model(provider)
    messages = messages or []
    tools = tools or []
    base = base_url_for(provider, base_url)
    if local_only and provider == "ollama":
        import ollama_client
        if ollama_client.classify_host(base) == "public":
            raise ProviderError(
                "Local-only privacy mode rejected public remote Ollama endpoint %s. "
                "Use localhost or a private LAN address, or disable Local-only mode." % base
            )
    key = api_key if api_key is not None else api_key_for(provider)
    if provider != "ollama" and not key:
        env = PROVIDERS[provider]["env_key"]
        raise ProviderError("Missing %s. Add it to the environment or .env file." % env)
    if timeout is None:
        if provider == "ollama" and provider_options and provider_options.get("timeout"):
            timeout = int(provider_options["timeout"])
        else:
            timeout = 600 if provider == "ollama" else 180

    cache_key = None
    if use_cache and not on_text:
        digest = hashlib.sha256(json.dumps(
            [provider, base, model, system, messages, tools, max_tokens, provider_options or {}],
            sort_keys=True, ensure_ascii=False,
        ).encode("utf-8")).hexdigest()
        cache_key = digest
        cached = CACHE.get(cache_key)
        if cached is not None:
            return cached

    if provider == "anthropic":
        reply = _anthropic_complete(key, base, model, messages, tools, system, max_tokens, on_text, timeout)
    elif provider == "openai":
        reply = _openai_complete(key, base, model, messages, tools, system, max_tokens, on_text, timeout)
    elif provider == "gemini":
        reply = _gemini_complete(key, base, model, messages, tools, system, max_tokens, on_text, timeout)
    else:
        timeout = max(30, int(timeout))
        reply = _ollama_complete(
            key, base, model, messages, tools, system, max_tokens, on_text, timeout,
            options=provider_options, cancel_event=cancel_event,
        )

    if cache_key and (reply.get("text") or reply.get("tool_calls")):
        CACHE.put(cache_key, reply)
    return reply


def list_models(provider, timeout=5, base_url=None):
    """List model names known to the provider. Returns [] when offline or unauthorized."""
    if provider not in PROVIDERS:
        return []
    if provider == "ollama":
        try:
            import ollama_client
            return sorted({m["name"] for m in ollama_client.list_tags(base_url or base_url_for("ollama"), timeout=timeout)})
        except Exception:
            return []
    base = base_url_for(provider, base_url)
    key = api_key_for(provider)
    url, headers = None, {}
    if provider == "openai":
        url = base + "/models"
        headers = {"authorization": "Bearer " + key}
    elif provider == "anthropic":
        url = base + ("/models" if base.endswith("/v1") else "/v1/models")
        headers = {"x-api-key": key, "anthropic-version": ANTHROPIC_VERSION}
    elif provider == "gemini":
        url = base + "/models"
        headers = {"x-goog-api-key": key}
    if not url:
        return []
    try:
        request = urllib.request.Request(url, headers=headers)
        with urllib.request.urlopen(request, timeout=timeout) as response:
            data = json.load(response)
    except Exception:
        return []
    names = []
    for item in data.get("data", []) if isinstance(data.get("data"), list) else []:
        if item.get("id"):
            names.append(item["id"])
    for item in data.get("models", []) if isinstance(data.get("models"), list) else []:
        name = item.get("name", "")
        if name.startswith("models/"):
            name = name[len("models/"):]
        if name:
            names.append(name)
    return sorted(set(names))
