"""A local mock of the four model APIs, used by tests and the demo.

It speaks the real wire formats for Anthropic, OpenAI, Gemini, and Ollama:
non-streaming and streaming (SSE for the first three, NDJSON for Ollama).
Replies are scripted in order. Each reply is a dict:
    {"text": "...", "tool_calls": [{"name": "...", "input": {...}}], "usage": {"input": 5, "output": 3}}
or {"status": 429, "retry_after": 1, "text": "slow down"} to simulate an error.
"""

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse

DEFAULT_REPLY = {"text": "(mock: no scripted reply)", "tool_calls": []}


class MockLLM:
    def __init__(self):
        self.replies = []
        self.requests = []
        self.lock = threading.Lock()
        handler = make_handler(self)
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        self.server.daemon_threads = True
        self.port = self.server.server_address[1]
        self.base = "http://127.0.0.1:%d" % self.port
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def queue(self, *replies):
        with self.lock:
            self.replies.extend(replies)

    def pop(self):
        with self.lock:
            if self.replies:
                return self.replies.pop(0)
        return dict(DEFAULT_REPLY)

    def remaining(self):
        with self.lock:
            return len(self.replies)

    def close(self):
        self.server.shutdown()
        self.server.server_close()


def make_handler(mock):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def _send_json(self, status, data):
            body = json.dumps(data).encode("utf-8")
            self.send_response(status)
            self.send_header("content-type", "application/json")
            self.send_header("content-length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            path = urlparse(self.path).path
            if path == "/api/tags":
                return self._send_json(200, {"models": [{"name": "llama3:8b"}]})
            if path in ("/v1/models", "/v1beta/models"):
                return self._send_json(200, {
                    "data": [{"id": "mock-model"}],
                    "models": [{"name": "models/mock-model"}],
                })
            if path == "/docs":
                body = b"<html><head><style>p{color:red}</style><script>bad()</script></head><body><h1>Widget Docs</h1><p>Use widget.start() to start the widget.</p></body></html>"
                self.send_response(200)
                self.send_header("content-type", "text/html")
                self.send_header("content-length", str(len(body)))
                self.end_headers()
                return self.wfile.write(body)
            self._send_json(404, {"error": "not found"})

        def do_POST(self):
            path = urlparse(self.path).path
            length = int(self.headers.get("content-length") or 0)
            try:
                body = json.loads(self.rfile.read(length).decode("utf-8") or "{}")
            except ValueError:
                body = {}
            with mock.lock:
                mock.requests.append({"path": path, "body": body, "headers": dict(self.headers)})
            reply = mock.pop()
            status = int(reply.get("status", 200))
            if status != 200:
                payload = json.dumps({"error": {"message": reply.get("text", "error")}}).encode("utf-8")
                self.send_response(status)
                self.send_header("content-type", "application/json")
                if reply.get("retry_after") is not None:
                    self.send_header("retry-after", str(reply["retry_after"]))
                self.send_header("content-length", str(len(payload)))
                self.end_headers()
                return self.wfile.write(payload)
            if path == "/v1/messages":
                return self.anthropic(reply, body)
            if path == "/v1/chat/completions":
                return self.openai(reply, body)
            if "/v1beta/models/" in path:
                return self.gemini(reply, body, ":streamGenerateContent" in path)
            if path == "/api/chat":
                return self.ollama(reply, body)
            self._send_json(404, {"error": "unknown path " + path})

        # ---------- Anthropic ----------
        def anthropic(self, reply, body):
            text = reply.get("text", "")
            calls = reply.get("tool_calls") or []
            usage = reply.get("usage") or {}
            if not body.get("stream"):
                blocks = []
                if text:
                    blocks.append({"type": "text", "text": text})
                for i, tc in enumerate(calls):
                    blocks.append({"type": "tool_use", "id": tc.get("id") or "toolu_%d" % (i + 1),
                                   "name": tc["name"], "input": tc.get("input") or {}})
                return self._send_json(200, {
                    "id": "msg_mock", "type": "message", "role": "assistant", "content": blocks,
                    "usage": {"input_tokens": usage.get("input", 7), "output_tokens": usage.get("output", 5)},
                })
            self.send_response(200)
            self.send_header("content-type", "text/event-stream")
            self.end_headers()

            def event(name, data):
                self.wfile.write(("event: %s\ndata: %s\n\n" % (name, json.dumps(data))).encode("utf-8"))

            event("message_start", {"type": "message_start", "message": {"usage": {"input_tokens": usage.get("input", 7)}}})
            index = 0
            if text:
                event("content_block_start", {"type": "content_block_start", "index": index,
                                              "content_block": {"type": "text", "text": ""}})
                mid = max(1, len(text) // 2)
                for piece in (text[:mid], text[mid:]):
                    if piece:
                        event("content_block_delta", {"type": "content_block_delta", "index": index,
                                                      "delta": {"type": "text_delta", "text": piece}})
                event("content_block_stop", {"type": "content_block_stop", "index": index})
                index += 1
            for tc in calls:
                event("content_block_start", {"type": "content_block_start", "index": index,
                                              "content_block": {"type": "tool_use", "id": tc.get("id") or "toolu_%d" % (index + 1),
                                                                "name": tc["name"], "input": {}}})
                raw = json.dumps(tc.get("input") or {})
                mid = max(1, len(raw) // 2)
                for piece in (raw[:mid], raw[mid:]):
                    event("content_block_delta", {"type": "content_block_delta", "index": index,
                                                  "delta": {"type": "input_json_delta", "partial_json": piece}})
                event("content_block_stop", {"type": "content_block_stop", "index": index})
                index += 1
            event("message_delta", {"type": "message_delta", "delta": {"stop_reason": "end_turn"},
                                    "usage": {"output_tokens": usage.get("output", 5)}})
            event("message_stop", {"type": "message_stop"})

        # ---------- OpenAI ----------
        def openai(self, reply, body):
            text = reply.get("text", "")
            calls = reply.get("tool_calls") or []
            usage = reply.get("usage") or {}
            model = body.get("model", "mock")
            if not body.get("stream"):
                message = {"role": "assistant", "content": text or None}
                if calls:
                    message["tool_calls"] = [{
                        "id": tc.get("id") or "call_%d" % (i + 1), "type": "function",
                        "function": {"name": tc["name"], "arguments": json.dumps(tc.get("input") or {})},
                    } for i, tc in enumerate(calls)]
                return self._send_json(200, {
                    "id": "chatcmpl_mock", "object": "chat.completion", "model": model,
                    "choices": [{"index": 0, "message": message,
                                 "finish_reason": "tool_calls" if calls else "stop"}],
                    "usage": {"prompt_tokens": usage.get("input", 7), "completion_tokens": usage.get("output", 5)},
                })
            self.send_response(200)
            self.send_header("content-type", "text/event-stream")
            self.end_headers()

            def chunk(delta, finish=None):
                payload = {"id": "chatcmpl_mock", "object": "chat.completion.chunk", "model": model,
                           "choices": [{"index": 0, "delta": delta, "finish_reason": finish}]}
                self.wfile.write(("data: %s\n\n" % json.dumps(payload)).encode("utf-8"))

            chunk({"role": "assistant", "content": ""})
            if text:
                mid = max(1, len(text) // 2)
                for piece in (text[:mid], text[mid:]):
                    if piece:
                        chunk({"content": piece})
            for i, tc in enumerate(calls):
                raw = json.dumps(tc.get("input") or {})
                chunk({"tool_calls": [{"index": i, "id": tc.get("id") or "call_%d" % (i + 1), "type": "function",
                                       "function": {"name": tc["name"], "arguments": ""}}]})
                mid = max(1, len(raw) // 2)
                for piece in (raw[:mid], raw[mid:]):
                    chunk({"tool_calls": [{"index": i, "function": {"arguments": piece}}]})
            chunk({}, "tool_calls" if calls else "stop")
            usage_chunk = {"id": "chatcmpl_mock", "object": "chat.completion.chunk", "model": model, "choices": [],
                           "usage": {"prompt_tokens": usage.get("input", 7), "completion_tokens": usage.get("output", 5)}}
            self.wfile.write(("data: %s\n\n" % json.dumps(usage_chunk)).encode("utf-8"))
            self.wfile.write(b"data: [DONE]\n\n")

        # ---------- Gemini ----------
        def gemini(self, reply, body, stream):
            text = reply.get("text", "")
            calls = reply.get("tool_calls") or []
            usage = reply.get("usage") or {}
            parts = []
            if text:
                parts.append({"text": text})
            for tc in calls:
                parts.append({"functionCall": {"name": tc["name"], "args": tc.get("input") or {}}})
            meta = {"promptTokenCount": usage.get("input", 7), "candidatesTokenCount": usage.get("output", 5)}
            if not stream:
                return self._send_json(200, {
                    "candidates": [{"content": {"role": "model", "parts": parts}, "finishReason": "STOP"}],
                    "usageMetadata": meta,
                })
            self.send_response(200)
            self.send_header("content-type", "text/event-stream")
            self.end_headers()
            chunks = []
            if text:
                mid = max(1, len(text) // 2)
                for piece in (text[:mid], text[mid:]):
                    if piece:
                        chunks.append({"candidates": [{"content": {"role": "model", "parts": [{"text": piece}]}}]})
            for tc in calls:
                chunks.append({"candidates": [{"content": {"role": "model", "parts": [
                    {"functionCall": {"name": tc["name"], "args": tc.get("input") or {}}}]}}]})
            for chunk in chunks:
                self.wfile.write(("data: %s\n\n" % json.dumps(chunk)).encode("utf-8"))
            self.wfile.write(("data: %s\n\n" % json.dumps({"candidates": [], "usageMetadata": meta})).encode("utf-8"))

        # ---------- Ollama ----------
        def ollama(self, reply, body):
            text = reply.get("text", "")
            calls = reply.get("tool_calls") or []
            usage = reply.get("usage") or {}
            model = body.get("model", "mock")
            message = {"role": "assistant", "content": text}
            if calls:
                message["tool_calls"] = [{"function": {"name": tc["name"], "arguments": tc.get("input") or {}}} for tc in calls]
            if not body.get("stream"):
                return self._send_json(200, {
                    "model": model, "message": message, "done": True,
                    "prompt_eval_count": usage.get("input", 7), "eval_count": usage.get("output", 5),
                })
            self.send_response(200)
            self.send_header("content-type", "application/x-ndjson")
            self.end_headers()
            if text:
                mid = max(1, len(text) // 2)
                for piece in (text[:mid], text[mid:]):
                    if piece:
                        self.wfile.write((json.dumps({"model": model, "message": {"role": "assistant", "content": piece}, "done": False}) + "\n").encode("utf-8"))
            if calls:
                self.wfile.write((json.dumps({"model": model, "message": {"role": "assistant", "content": "", "tool_calls": message["tool_calls"]}, "done": False}) + "\n").encode("utf-8"))
            self.wfile.write((json.dumps({"model": model, "message": {"role": "assistant", "content": ""}, "done": True,
                                          "prompt_eval_count": usage.get("input", 7), "eval_count": usage.get("output", 5)}) + "\n").encode("utf-8"))

    return Handler
