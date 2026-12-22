import json
import os
import tempfile
import threading
import time
import unittest
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

import engine
import hardware
import ollama_client
import providers
import server
import urllib.error
from orchestrator import Orchestrator


class FakeOllama:
    """In-process mocked Ollama HTTP server implementing the official API."""

    def __init__(self):
        self.models = [
            {
                "name": "llama3.2:3b",
                "model": "llama3.2:3b",
                "size": 2 * 1024 ** 3,
                "modified_at": "2026-01-01T00:00:00Z",
                "digest": "abc123def456",
                "details": {
                    "family": "llama",
                    "parameter_size": "3B",
                    "quantization_level": "Q4_K_M",
                    "format": "gguf",
                },
            },
            {
                "name": "qwen2.5-coder:7b",
                "model": "qwen2.5-coder:7b",
                "size": 4 * 1024 ** 3,
                "modified_at": "2026-01-02T00:00:00Z",
                "digest": "7890fedcba",
                "details": {
                    "family": "qwen2",
                    "parameter_size": "7B",
                    "quantization_level": "Q4_K_M",
                    "format": "gguf",
                },
            },
        ]
        self.running = [
            {
                "name": "llama3.2:3b",
                "size": 2 * 1024 ** 3,
                "size_vram": 2 * 1024 ** 3,
                "context_length": 8192,
                "expires_at": "2026-12-31T00:00:00Z",
            }
        ]
        self.requests = []
        self.reject_native_tools = False
        self.stream_error = None
        self.stream_malformed = False
        self.chat_handler = None
        self.pull_steps = [
            {"status": "pulling manifest", "completed": 0, "total": 0},
            {"status": "downloading", "completed": 50, "total": 100},
            {"status": "downloading", "completed": 100, "total": 100},
            {"status": "success", "completed": 100, "total": 100},
        ]
        self._server = None
        self._thread = None
        self.base_url = ""

    def __enter__(self):
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, fmt, *args):
                pass

            def _read_json(self):
                n = int(self.headers.get("content-length") or 0)
                if not n:
                    return {}
                return json.loads(self.rfile.read(n).decode("utf-8"))

            def _send_json(self, code, payload):
                data = json.dumps(payload).encode("utf-8")
                self.send_response(code)
                self.send_header("content-type", "application/json")
                self.send_header("content-length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def _send_ndjson(self, lines):
                self.send_response(200)
                self.send_header("content-type", "application/x-ndjson")
                self.end_headers()
                for line in lines:
                    if isinstance(line, str):
                        raw = (line + "\n").encode("utf-8")
                    else:
                        raw = (json.dumps(line) + "\n").encode("utf-8")
                    self.wfile.write(raw)
                    self.wfile.flush()

            def do_GET(self):
                fake.requests.append(("GET", self.path, None))
                if self.path == "/api/version":
                    return self._send_json(200, {"version": "0.6.5"})
                if self.path == "/api/tags":
                    return self._send_json(200, {"models": list(fake.models)})
                if self.path == "/api/ps":
                    return self._send_json(200, {"models": list(fake.running)})
                self._send_json(404, {"error": "not found"})

            def do_DELETE(self):
                body = self._read_json()
                fake.requests.append(("DELETE", self.path, body))
                if self.path == "/api/delete":
                    name = body.get("name")
                    before = len(fake.models)
                    fake.models = [m for m in fake.models if m["name"] != name]
                    if len(fake.models) == before:
                        return self._send_json(404, {"error": "model '%s' not found" % name})
                    return self._send_json(200, {})
                self._send_json(404, {"error": "not found"})

            def do_POST(self):
                body = self._read_json()
                fake.requests.append(("POST", self.path, body))
                if self.path == "/api/show":
                    name = body.get("name")
                    caps = ["completion"] if fake.reject_native_tools else ["completion", "tools"]
                    return self._send_json(200, {
                        "details": {"family": "llama", "parameter_size": "3B", "quantization_level": "Q4_K_M", "format": "gguf"},
                        "capabilities": caps,
                        "model_info": {"llama.context_length": 131072},
                        "parameters": "temperature 0.2",
                    })
                if self.path == "/api/pull":
                    name = body.get("name")
                    if not any(m["name"] == name for m in fake.models):
                        fake.models.append({
                            "name": name, "model": name, "size": 1024 ** 3,
                            "details": {"family": "phi", "parameter_size": "2B", "quantization_level": "Q4_K_M"},
                        })
                    return self._send_ndjson(fake.pull_steps)
                if self.path == "/api/generate":
                    if body.get("stream"):
                        return self._send_ndjson([
                            {"response": "Hello ", "done": False},
                            {"response": "local!", "done": True, "prompt_eval_count": 5, "eval_count": 2},
                        ])
                    return self._send_json(200, {
                        "response": "Generated: " + body.get("prompt", ""),
                        "done": True, "prompt_eval_count": 6, "eval_count": 4,
                    })
                if self.path == "/api/chat":
                    if fake.reject_native_tools and body.get("tools"):
                        return self._send_json(400, {"error": "does not support tools"})
                    if fake.stream_error and body.get("stream"):
                        return self._send_ndjson([
                            {"message": {"content": "part"}, "done": False},
                            {"error": fake.stream_error, "done": True},
                        ])
                    if fake.chat_handler:
                        res = fake.chat_handler(body)
                        if body.get("stream") and isinstance(res, list):
                            return self._send_ndjson(res)
                        if body.get("stream"):
                            return self._send_ndjson([res])
                        return self._send_json(200, res)
                    if body.get("stream"):
                        lines = [
                            {"message": {"content": "Local "}, "done": False},
                        ]
                        if fake.stream_malformed:
                            lines.append("{not valid json")
                        lines.append({"message": {"content": "answer."}, "done": True, "prompt_eval_count": 10, "eval_count": 3})
                        return self._send_ndjson(lines)
                    return self._send_json(200, {
                        "message": {"content": "Local answer."},
                        "done": True, "prompt_eval_count": 10, "eval_count": 3,
                    })
                self._send_json(404, {"error": "not found"})

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        port = self._server.server_address[1]
        self.base_url = "http://127.0.0.1:%d" % port
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()
        return self

    def __exit__(self, *args):
        if self._server:
            self._server.shutdown()
            self._server.server_close()


class TestOllamaClientAndProviders(unittest.TestCase):
    def setUp(self):
        ollama_client.clear_capability_cache()

    def test_status_tags_ps_show_and_installed(self):
        with FakeOllama() as fake:
            st = ollama_client.status(fake.base_url)
            self.assertTrue(st["running"])
            self.assertTrue(st["is_local"])
            self.assertEqual(st["version"], "0.6.5")
            self.assertEqual(st["models_count"], 2)
            self.assertEqual(st["running_count"], 1)

            tags = ollama_client.list_tags(fake.base_url)
            self.assertEqual([m["name"] for m in tags], ["llama3.2:3b", "qwen2.5-coder:7b"])
            self.assertAlmostEqual(tags[0]["size_gb"], 2.0, places=1)
            self.assertTrue(ollama_client.model_installed("llama3.2:3b", fake.base_url))
            self.assertFalse(ollama_client.model_installed("missing:9b", fake.base_url))

            ps = ollama_client.list_running(fake.base_url)
            self.assertEqual(ps[0]["processor"], "GPU")
            self.assertEqual(ps[0]["gpu_percent"], 100)

            info = ollama_client.show_model("llama3.2:3b", fake.base_url)
            self.assertTrue(info["supports_tools"])
            self.assertEqual(info["context_length"], 131072)

    def test_pull_progress_and_delete(self):
        with FakeOllama() as fake:
            events = []
            res = ollama_client.pull_model("phi3:mini", base_url=fake.base_url, on_progress=events.append)
            self.assertTrue(res["done"])
            self.assertEqual(events[-1]["percent"], 100)
            self.assertTrue(ollama_client.model_installed("phi3:mini", fake.base_url))

            deleted = ollama_client.delete_model("phi3:mini", base_url=fake.base_url)
            self.assertTrue(deleted["deleted"])
            self.assertFalse(ollama_client.model_installed("phi3:mini", fake.base_url))

    def test_generate_streaming_and_non_streaming(self):
        with FakeOllama() as fake:
            non_stream = ollama_client.generate("llama3.2:3b", "hi", base_url=fake.base_url)
            self.assertEqual(non_stream["text"], "Generated: hi")
            self.assertEqual(non_stream["usage"]["output"], 4)

            chunks = []
            streamed = ollama_client.generate("llama3.2:3b", "hi", base_url=fake.base_url, on_text=chunks.append)
            self.assertEqual("".join(chunks), "Hello local!")
            self.assertEqual(streamed["text"], "Hello local!")

    def test_options_streaming_and_malformed_ndjson(self):
        with FakeOllama() as fake:
            fake.stream_malformed = True
            chunks = []
            reply = providers.complete(
                "ollama", model="llama3.2:3b",
                messages=[{"role": "user", "content": "test"}],
                base_url=fake.base_url,
                on_text=chunks.append,
                provider_options={"temperature": 0.15, "top_p": 0.8, "num_ctx": 8192, "keep_alive": "10m"},
            )
            self.assertEqual(reply["text"], "Local answer.")
            self.assertEqual("".join(chunks), "Local answer.")
            chat_req = [r[2] for r in fake.requests if r[1] == "/api/chat"][-1]
            self.assertEqual(chat_req["options"]["temperature"], 0.15)
            self.assertEqual(chat_req["options"]["top_p"], 0.8)
            self.assertEqual(chat_req["options"]["num_ctx"], 8192)
            self.assertEqual(chat_req["keep_alive"], "10m")

    def test_stream_oom_error_friendly(self):
        with FakeOllama() as fake:
            fake.stream_error = "model requires more system memory (12.0 GiB)"
            with self.assertRaises(providers.ProviderError) as ctx:
                providers.complete(
                    "ollama", model="llama3.2:3b",
                    messages=[{"role": "user", "content": "hi"}],
                    base_url=fake.base_url,
                    on_text=lambda s: None,
                )
            self.assertIn("out of memory", str(ctx.exception).lower())

    def test_mid_stream_cancellation(self):
        with FakeOllama() as fake:
            ev = threading.Event()
            fake.chat_handler = lambda body: [
                {"message": {"content": "one "}, "done": False},
                {"message": {"content": "two "}, "done": False},
                {"message": {"content": "three"}, "done": True},
            ]
            chunks = []

            def on_text(piece):
                chunks.append(piece)
                ev.set()

            reply = providers.complete(
                "ollama", model="llama3.2:3b",
                messages=[{"role": "user", "content": "count"}],
                base_url=fake.base_url, on_text=on_text, cancel_event=ev,
            )
            self.assertEqual(len(chunks), 1)
            self.assertEqual(reply["text"], "one")

    def test_auto_fallback_retry_on_unsupported_native_tools(self):
        with FakeOllama() as fake:
            fake.reject_native_tools = True

            def handler(body):
                self.assertNotIn("tools", body)
                return {
                    "message": {
                        "content": 'Checking file.\n<tool_call>{"name": "read_file", "arguments": {"path": "README.md"}}</tool_call>'
                    },
                    "done": True, "prompt_eval_count": 12, "eval_count": 10,
                }

            fake.chat_handler = handler
            tools = [{
                "name": "read_file",
                "description": "Read a file",
                "input_schema": {"type": "object", "properties": {"path": {"type": "string"}}, "required": ["path"]},
            }]
            reply = providers.complete(
                "ollama", model="llama3.2:3b",
                messages=[{"role": "user", "content": "read readme"}],
                tools=tools, base_url=fake.base_url,
                provider_options={"tool_mode": "auto"},
            )
            self.assertTrue(reply["tool_fallback"])
            self.assertEqual(len(reply["tool_calls"]), 1)
            self.assertEqual(reply["tool_calls"][0]["name"], "read_file")
            self.assertEqual(reply["tool_calls"][0]["input"], {"path": "README.md"})
            self.assertEqual(reply["text"], "Checking file.")
            # Verify first attempt sent tools and second retried without tools
            chat_calls = [r[2] for r in fake.requests if r[1] == "/api/chat"]
            self.assertEqual(len(chat_calls), 2)
            self.assertIn("tools", chat_calls[0])
            self.assertNotIn("tools", chat_calls[1])

    def test_fallback_parser_rejects_unknown_tools(self):
        cleaned, calls = ollama_client.parse_tool_calls_from_text(
            '<tool_call>{"name": "evil_tool", "arguments": {"cmd": "rm -rf /"}}</tool_call>',
            allowed_names=["read_file"],
        )
        self.assertEqual(calls, [])
        self.assertIn("evil_tool", cleaned)

    def test_offline_friendly_error_no_cloud_fallback(self):
        with mock.patch.dict(os.environ, {"OPENAI_API_KEY": "sk-test-1234567890"}):
            with self.assertRaises(providers.ProviderError) as ctx:
                providers.complete(
                    "ollama", model="llama3.2:3b",
                    messages=[{"role": "user", "content": "hi"}],
                    base_url="http://127.0.0.1:1",
                )
            msg = str(ctx.exception).lower()
            self.assertTrue("cannot connect" in msg or "ollama" in msg)

    def test_local_only_blocks_cloud_providers(self):
        with mock.patch.dict(os.environ, {"OPENAI_API_KEY": "sk-test-1234567890"}):
            self.assertEqual(providers.resolve_provider("auto", local_only=True), "ollama")
            with self.assertRaises(providers.ProviderError):
                providers.resolve_provider("openai", local_only=True)
            with self.assertRaises(providers.ProviderError):
                providers.complete("openai", messages=[{"role": "user", "content": "secret"}], local_only=True)

    def test_hardware_detection_and_cpu_fallback(self):
        hw = hardware.detect_hardware(".")
        self.assertIn("ram_total_gb", hw)
        self.assertIn("cpu_count", hw)
        self.assertIn("gpu", hw)
        rec = hardware.recommend_for_hardware({
            "ram_total_gb": 6.0, "ram_available_gb": 4.0,
            "gpu": {"available": False, "vendor": "none", "name": "", "vram_gb": 0.0, "backend": "CPU"},
        })
        self.assertEqual(rec["tier"], "light")
        self.assertIn("CPU", rec["execution_guidance"])
        self.assertEqual(rec["recommended_parallel"], 1)
        self.assertTrue(len(rec["recommended_models"]) >= 1)


class TestOllamaOrchestratorAndServer(unittest.TestCase):
    def test_orchestrator_fallback_tool_passes_approval_gate(self):
        with tempfile.TemporaryDirectory() as tmp, FakeOllama() as fake:
            (Path(tmp) / "hello.txt").write_text("hi", encoding="utf-8")
            fake.reject_native_tools = True
            step = {"n": 0}
            approvals = []

            def approver(action, detail, destructive):
                approvals.append((action, detail))
                return False  # deny write to verify gate is enforced!

            def handler(body):
                step["n"] += 1
                if step["n"] == 1:
                    return {
                        "message": {
                            "content": '<tool_call>{"name": "run_command", "arguments": {"command": "echo hi"}}</tool_call>'
                        },
                        "done": True, "prompt_eval_count": 20, "eval_count": 12,
                    }
                return {"message": {"content": "Respecting denial."}, "done": True, "prompt_eval_count": 25, "eval_count": 6}

            fake.chat_handler = handler
            orch = Orchestrator(
                tmp, provider="ollama", model="llama3.2:3b", mode="solo",
                approver=approver, auto_approve=False, stream=False,
                base_url=fake.base_url, local_only=True, max_steps=5,
            )
            report = orch.run("run echo")
            self.assertEqual(report["execution"], "local")
            self.assertTrue(report["local_only"])
            self.assertTrue(len(approvals) >= 1)

    def test_server_ollama_endpoints(self):
        with tempfile.TemporaryDirectory() as tmp, FakeOllama() as fake:
            httpd = server.make_server(tmp, host="127.0.0.1", port=0)
            httpd.app.memory.update_settings(ollama_host=fake.base_url, provider="ollama", model="llama3.2:3b")
            port = httpd.server_address[1]
            t = threading.Thread(target=httpd.serve_forever, daemon=True)
            t.start()
            base = "http://127.0.0.1:%d" % port
            try:
                def get(path):
                    with urllib.request.urlopen(base + path, timeout=5) as r:
                        return json.load(r)

                def post(path, payload):
                    req = urllib.request.Request(
                        base + path, data=json.dumps(payload).encode("utf-8"),
                        headers={"content-type": "application/json"}, method="POST",
                    )
                    with urllib.request.urlopen(req, timeout=5) as r:
                        return json.load(r)

                st = get("/api/state")
                self.assertEqual(st["execution_mode"], "local")

                ost = get("/api/ollama/status")
                self.assertTrue(ost["running"])

                models = get("/api/ollama/models")
                self.assertEqual(len(models["models"]), 2)
                self.assertTrue(models["models"][0]["loaded"])
                self.assertEqual(models["models"][0]["processor"], "GPU")

                hw = get("/api/hardware")
                self.assertIn("recommendations", hw)

                show = get("/api/ollama/show?name=llama3.2:3b")
                self.assertTrue(show["supports_tools"])

                # Delete without confirm must NOT delete!
                guard = post("/api/ollama/delete", {"name": "qwen2.5-coder:7b"})
                self.assertTrue(guard["needs_confirm"])
                self.assertEqual(len(get("/api/ollama/models")["models"]), 2)

                # Pull new model and poll until done
                job = post("/api/ollama/pull", {"name": "tinyllama:1b"})
                for _ in range(30):
                    snap = get("/api/ollama/pull?id=" + job["id"])
                    if snap["done"]:
                        break
                    time.sleep(0.05)
                self.assertTrue(snap["done"])
                self.assertEqual(snap["percent"], 100)

                gen = post("/api/ollama/generate", {"model": "llama3.2:3b", "prompt": "ping"})
                self.assertEqual(gen["text"], "Generated: ping")

                loaded = post("/api/ollama/load", {"name": "llama3.2:3b", "keep_alive": "10m"})
                self.assertTrue(loaded["loaded"])
                unloaded = post("/api/ollama/unload", {"name": "llama3.2:3b"})
                self.assertTrue(unloaded["unloaded"])

                # Cloud-provider isolation: /api/models?provider=openai blocked when local_only=True
                post("/api/settings", {"local_only": True})
                with self.assertRaises(urllib.error.HTTPError) as caught:
                    get("/api/models?provider=openai")
                self.assertEqual(caught.exception.code, 400)
                self.assertEqual(get("/api/models?provider=auto")["provider"], "ollama")
            finally:
                httpd.shutdown()
                httpd.server_close()

    def test_load_unload_capability_cache_oom_guard_and_ctx_scaling(self):
        with FakeOllama() as fake:
            res_load = ollama_client.load_model("llama3.2:3b", base_url=fake.base_url, keep_alive="10m", num_ctx=4096)
            self.assertTrue(res_load["loaded"])
            gen_reqs = [r[2] for r in fake.requests if r[1] == "/api/generate"]
            self.assertEqual(gen_reqs[-1]["keep_alive"], "10m")
            self.assertEqual(gen_reqs[-1]["options"]["num_ctx"], 4096)

            res_unload = ollama_client.unload_model("llama3.2:3b", base_url=fake.base_url)
            self.assertTrue(res_unload["unloaded"])
            gen_reqs = [r[2] for r in fake.requests if r[1] == "/api/generate"]
            self.assertEqual(gen_reqs[-1]["keep_alive"], 0)

            # Capability cache skips repeated 400 roundtrip on second turn
            ollama_client.clear_capability_cache()
            fake.reject_native_tools = True
            fake.chat_handler = lambda body: {"message": {"content": "ok"}, "done": True}
            tools = [{"name": "read_file", "description": "r", "input_schema": {"type": "object", "properties": {}}}]
            before = len([r for r in fake.requests if r[1] == "/api/chat"])
            providers.complete("ollama", model="no-tools:1b", messages=[{"role": "user", "content": "1"}],
                               tools=tools, base_url=fake.base_url, provider_options={"tool_mode": "auto"})
            after_first = len([r for r in fake.requests if r[1] == "/api/chat"])
            self.assertEqual(after_first - before, 2)  # 1st attempt 400 + fallback retry
            providers.complete("ollama", model="no-tools:1b", messages=[{"role": "user", "content": "2"}],
                               tools=tools, base_url=fake.base_url, provider_options={"tool_mode": "auto"})
            after_second = len([r for r in fake.requests if r[1] == "/api/chat"])
            self.assertEqual(after_second - after_first, 1)  # direct fallback, no wasted 400!

        # OOM & low-disk guard avoids recommending models likely to exhaust memory/storage
        rec = hardware.recommend_for_hardware({
            "ram_total_gb": 16.0, "ram_available_gb": 14.0, "disk_free_gb": 4.0,
            "gpu": {"available": False, "vendor": "none", "name": "", "vram_gb": 0.0, "backend": "CPU"},
        })
        self.assertTrue(len(rec["skipped_models"]) >= 1)
        self.assertIn("disk", rec["execution_guidance"].lower())

        # Engine context-window scaling for local Ollama num_ctx
        with tempfile.TemporaryDirectory() as tmp:
            import tools as tk
            ctx = tk.ToolContext(tmp)
            loop = engine.AgentLoop(ctx, "ollama", "llama3.2:3b", provider_options={"num_ctx": 4096})
            self.assertEqual(loop._max_context_chars(), 12288)
            loop_cloud = engine.AgentLoop(ctx, "openai", "gpt-4o-mini")
            self.assertEqual(loop_cloud._max_context_chars(), 140000)

    def test_response_validation_rejects_malformed_api_payloads(self):
        class BadOllamaHandler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                body = b"[1, 2, 3]" if self.path == "/api/version" else b'{"models": "not-a-list"}'
                self.send_response(200)
                self.send_header("content-type", "application/json")
                self.send_header("content-length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        srv = ThreadingHTTPServer(("127.0.0.1", 0), BadOllamaHandler)
        port = srv.server_address[1]
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            base = "http://127.0.0.1:%d" % port
            with self.assertRaises(ollama_client.OllamaError):
                ollama_client.list_tags(base)
            with self.assertRaises(ollama_client.OllamaError):
                ollama_client.list_running(base)
        finally:
            srv.shutdown()
            srv.server_close()

    def test_strict_local_only_rejects_public_remote_ollama_endpoints(self):
        self.assertEqual(ollama_client.classify_host("http://localhost:11434"), "localhost")
        self.assertEqual(ollama_client.classify_host("http://127.0.0.1:11434"), "localhost")
        self.assertEqual(ollama_client.classify_host("http://192.168.1.42:11434"), "private_lan")
        self.assertEqual(ollama_client.classify_host("http://nas.local:11434"), "private_lan")
        self.assertEqual(ollama_client.classify_host("https://ollama.example.com"), "public")

        with self.assertRaises(providers.ProviderError) as ctx:
            providers.complete(
                "ollama", model="llama3.2:3b",
                messages=[{"role": "user", "content": "secret"}],
                base_url="https://ollama.example.com",
                local_only=True,
            )
        self.assertIn("public", str(ctx.exception).lower())

        with tempfile.TemporaryDirectory() as tmp:
            httpd = server.make_server(tmp, host="127.0.0.1", port=0)
            port = httpd.server_address[1]
            t = threading.Thread(target=httpd.serve_forever, daemon=True)
            t.start()
            base = "http://127.0.0.1:%d" % port
            try:
                def post(path, payload):
                    req = urllib.request.Request(
                        base + path, data=json.dumps(payload).encode("utf-8"),
                        headers={"content-type": "application/json"}, method="POST",
                    )
                    try:
                        with urllib.request.urlopen(req, timeout=5) as r:
                            return r.status, json.load(r)
                    except urllib.error.HTTPError as exc:
                        return exc.code, json.loads(exc.read())

                code, body = post("/api/settings", {
                    "local_only": True, "ollama_host": "https://ollama.example.com",
                })
                self.assertEqual(code, 400)
                self.assertIn("public", body["error"].lower())
            finally:
                httpd.shutdown()
                httpd.server_close()

    def test_intel_gpu_detection_is_honest_about_inference(self):
        lspci_out = "00:02.0 VGA compatible controller: Intel Corporation Iris Xe Graphics\n"
        with mock.patch("hardware.shutil.which", side_effect=lambda cmd: "/usr/bin/lspci" if cmd == "lspci" else None), \
             mock.patch("hardware.platform.system", return_value="Linux"), \
             mock.patch("hardware._run_cmd", return_value=lspci_out):
            gpu = hardware._detect_gpu()
            self.assertTrue(gpu["available"])
            self.assertEqual(gpu["vendor"], "intel")
            self.assertFalse(gpu["gpu_confirmed_for_inference"])
            rec = hardware.recommend_for_hardware({"ram_total_gb": 16.0, "ram_available_gb": 12.0, "gpu": gpu})
            self.assertIn("does not guarantee", rec["execution_guidance"].lower())
            self.assertIn("tier_guide", rec)


if __name__ == "__main__":
    unittest.main()
