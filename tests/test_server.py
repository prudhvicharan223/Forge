import json
import os
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path

import server as web_server
from tests.mock_llm import MockLLM


class ServerTests(unittest.TestCase):
    def setUp(self):
        self._old_host = os.environ.get("OLLAMA_HOST")
        self._old_retry = os.environ.get("FORGE_RETRY_BASE")
        self._old_openai = os.environ.get("OPENAI_API_KEY")
        self.mock = MockLLM()
        os.environ["OLLAMA_HOST"] = self.mock.base
        os.environ["FORGE_RETRY_BASE"] = "0.01"
        os.environ.pop("OPENAI_API_KEY", None)
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        (self.root / "greet.py").write_text('def greet(name):\n    return "Hello, " + name\n', encoding="utf-8")
        self.httpd = web_server.make_server(self.root, "127.0.0.1", 0)
        self.port = self.httpd.server_address[1]
        self.base = "http://127.0.0.1:%d" % self.port
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.mock.close()
        self.tmp.cleanup()
        for key, old in (("OLLAMA_HOST", self._old_host), ("FORGE_RETRY_BASE", self._old_retry),
                         ("OPENAI_API_KEY", self._old_openai)):
            if old is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = old

    def get(self, path, raw=False):
        with urllib.request.urlopen(self.base + path, timeout=10) as response:
            data = response.read()
            return data if raw else json.loads(data)

    def post(self, path, body):
        request = urllib.request.Request(
            self.base + path, data=json.dumps(body).encode("utf-8"),
            headers={"content-type": "application/json"}, method="POST")
        try:
            with urllib.request.urlopen(request, timeout=10) as response:
                return response.status, json.loads(response.read())
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read())

    def collect(self, task_id, since=0, until=None, timeout=20):
        events = []
        deadline = time.time() + timeout
        status = "running"
        while time.time() < deadline:
            data = self.get("/api/task?id=%s&since=%d" % (task_id, since))
            events.extend(data["events"])
            since = data["last_seq"]
            status = data["status"]
            if until and until(events, data):
                return data, events, since
            if status != "running":
                return data, events, since
            time.sleep(0.05)
        raise AssertionError("task did not finish: %s" % events)

    def test_ui_and_static_files(self):
        html = self.get("/", raw=True).decode("utf-8")
        self.assertIn("Forge", html)
        self.assertIn('src="app.js"', html)
        js = self.get("/app.js", raw=True).decode("utf-8")
        self.assertIn("/api/chat", js)
        self.assertIn("handleEvent", js)
        css = self.get("/style.css", raw=True).decode("utf-8")
        self.assertIn(".topbar", css)
        with self.assertRaises(urllib.error.HTTPError) as caught:
            self.get("/../server.py", raw=True)
        self.assertEqual(caught.exception.code, 404)

    def test_state_hides_secrets_and_lists_providers(self):
        state = self.get("/api/state")
        self.assertEqual(state["root"], self.root.name)
        self.assertEqual(set(state["providers"]), {"anthropic", "openai", "gemini", "ollama"})
        self.assertTrue(state["providers"]["ollama"]["ready"])
        self.assertFalse(state["providers"]["openai"]["ready"])
        text = json.dumps(state)
        self.assertNotIn("API_KEY=", text)

    def test_file_api_and_path_guard(self):
        files = self.get("/api/files")["files"]
        self.assertEqual([f["path"] for f in files], ["greet.py"])
        data = self.get("/api/file?path=greet.py")
        self.assertIn("def greet", data["content"])
        status, saved = self.post("/api/file", {"path": "greet.py", "content": 'def greet(name):\n    return "Hi " + name\n'})
        self.assertEqual(status, 200)
        self.assertTrue(saved["saved"])
        self.assertEqual(saved["warning"], "")
        self.assertEqual((self.root / "greet.py").read_text(), 'def greet(name):\n    return "Hi " + name\n')
        self.assertTrue(list((self.root / ".agent" / "backups").rglob("greet.py")))
        status, warned = self.post("/api/file", {"path": "bad.py", "content": "def x(:\n"})
        self.assertEqual(status, 200)
        self.assertIn("SyntaxError", warned["warning"])
        status, denied = self.post("/api/file", {"path": "../escape.py", "content": "x"})
        self.assertEqual(status, 400)
        self.assertIn("outside the repo", denied["error"])
        with self.assertRaises(urllib.error.HTTPError) as caught:
            self.get("/api/file?path=../secret.txt")
        self.assertEqual(caught.exception.code, 400)

    def test_settings_update(self):
        status, data = self.post("/api/settings", {"mode": "team", "auto_approve": True, "max_steps": 9, "model": "qwen"})
        self.assertEqual(status, 200)
        self.assertEqual(data["settings"]["mode"], "team")
        self.assertEqual(self.get("/api/state")["settings"]["max_steps"], 9)
        status, bad = self.post("/api/settings", {"mode": "invalid"})
        self.assertEqual(status, 400)

    def test_search_and_tasks_endpoints(self):
        search = self.get("/api/search?q=greet")
        self.assertIsInstance(search["results"], list)
        self.assertEqual(search["results"][0]["path"], "greet.py")
        self.assertIn("greet.py", search["text"])
        tasks = self.get("/api/tasks")
        self.assertIn("tasks", tasks)

    def test_terminal_echo_and_destructive_confirm(self):
        status, data = self.post("/api/terminal", {"command": "echo server-term"})
        self.assertEqual(status, 200)
        self.assertIn("server-term", data["output"])
        status, data = self.post("/api/terminal", {"command": "rm -rf nothing-here"})
        self.assertEqual(status, 200)
        self.assertTrue(data["needs_confirm"])
        self.assertTrue(data["destructive"])
        # file must still exist after a non-confirmed destructive command
        self.assertTrue((self.root / "greet.py").exists())

    def test_chat_task_lifecycle_with_auto_approve(self):
        self.mock.queue(
            {"text": "Inspecting the project.",
             "tool_calls": [{"name": "read_file", "input": {"path": "greet.py"}}]},
            {"text": "Adding a helper file.",
             "tool_calls": [{"name": "write_file", "input": {"path": "new_file.py", "content": "x = 1\n"}}]},
            {"text": "Done. Added new_file.py."},
        )
        status, started = self.post("/api/chat", {
            "message": "Create new_file.py", "provider": "ollama", "model": "mock", "mode": "solo", "auto_approve": True})
        self.assertEqual(status, 200)
        data, events, _ = self.collect(started["task_id"])
        self.assertEqual(data["status"], "done")
        kinds = [e["kind"] for e in events]
        self.assertIn("task_start", kinds)
        self.assertIn("tool_start", kinds)
        self.assertIn("tool_end", kinds)
        self.assertIn("verify", kinds)
        self.assertIn("task_end", kinds)
        self.assertEqual(data["report"]["status"], "completed")
        self.assertTrue((self.root / "new_file.py").exists())
        self.assertEqual(kinds[-1], "task_end")
        tool_ends = [e for e in events if e["kind"] == "tool_end"]
        self.assertTrue(all("output" in e for e in tool_ends))
        self.assertEqual(self.mock.remaining(), 0)

    def test_chat_requires_approval_for_commands(self):
        self.mock.queue(
            {"text": "", "tool_calls": [{"name": "run_command", "input": {"command": "echo approved-marker"}}]},
            {"text": "Ran the echo command."},
        )
        status, started = self.post("/api/chat", {
            "message": "Run echo", "provider": "ollama", "model": "mock", "mode": "solo", "auto_approve": False})
        self.assertEqual(status, 200)
        task_id = started["task_id"]
        data, events, since = self.collect(task_id, until=lambda evs, d: any(e["kind"] == "approval_request" for e in evs))
        request = [e for e in events if e["kind"] == "approval_request"][0]
        self.assertIn("echo approved-marker", request["detail"])
        self.assertEqual(data["status"], "running")
        status, answer = self.post("/api/approve", {"task_id": task_id, "request_id": request["request_id"], "allow": True})
        self.assertEqual(status, 200)
        self.assertTrue(answer["ok"])
        data, more, _ = self.collect(task_id, since=since)
        self.assertEqual(data["status"], "done")
        self.assertEqual(data["report"]["status"], "completed")
        tool_ends = [e for e in more if e["kind"] == "tool_end"]
        self.assertIn("approved-marker", tool_ends[0]["output"])
        self.assertEqual(self.mock.remaining(), 0)

    def test_chat_rejects_unknown_or_unconfigured(self):
        status, data = self.post("/api/chat", {"message": ""})
        self.assertEqual(status, 400)
        status, data = self.post("/api/chat", {"message": "hi", "provider": "openai", "model": "x"})
        self.assertEqual(status, 400)
        self.assertIn("OPENAI_API_KEY", data["error"])
        with self.assertRaises(urllib.error.HTTPError) as caught:
            self.get("/api/task?id=does-not-exist")
        self.assertEqual(caught.exception.code, 400)

    def test_diff_endpoint_and_context_files_attachment(self):
        # Saving creates a backup, so /api/diff must return real before/after content
        status, saved = self.post("/api/file", {"path": "greet.py", "content": 'def greet(name):\n    return "Hey, " + name\n'})
        self.assertEqual(status, 200)
        self.assertTrue(saved["saved"])
        listing = self.get("/api/diff")
        self.assertIn("files", listing)
        diff = self.get("/api/diff?path=greet.py")
        self.assertEqual(diff["path"], "greet.py")
        self.assertEqual(diff["source"], "backup")
        self.assertIn("Hello, ", diff["before"])
        self.assertIn("Hey, ", diff["after"])
        self.assertIn("-    return \"Hello, \" + name", diff["unified"])
        self.assertIn("+    return \"Hey, \" + name", diff["unified"])
        # Path traversal must be rejected on /api/diff
        with self.assertRaises(urllib.error.HTTPError) as caught:
            self.get("/api/diff?path=../server.py")
        self.assertEqual(caught.exception.code, 400)
        # context_files attaches safe workspace file excerpts and ignores escapes
        self.mock.queue({"text": "Reviewed attached file."})
        status, started = self.post("/api/chat", {
            "message": "Review this",
            "provider": "ollama",
            "model": "mock",
            "mode": "solo",
            "context_files": ["greet.py", "../secret.txt"],
        })
        self.assertEqual(status, 200)
        data, events, _ = self.collect(started["task_id"])
        self.assertEqual(data["status"], "done")
        start_ev = [e for e in events if e["kind"] == "task_start"][0]
        self.assertIn("greet.py", start_ev["task"])
        self.assertIn("Hey, ", start_ev["task"])
        self.assertNotIn("secret.txt", start_ev["task"])


if __name__ == "__main__":
    unittest.main()
