"""Comprehensive tests for Forge v1.3.0 upgrades:
- Structured subtask planning, Planner role, and replan_after_failure()
- MessageBus thread-safe per-file write reservation / conflict prevention
- Prompt-injection boundary rules in engine.BASE_RULES
- CodeIndex relevant_context() and config file indexing (.yaml/.toml/.xml)
- Strict local_only public-host rejection across ALL /api/ollama/* endpoints
- POST /api/file structured line diagnostics, POST /api/format, GET /api/git/status, GET /api/workflows
- Real Orchestrator plan & subtask_update events
"""

import json
import subprocess
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest import mock

import agent_comm
import codebase
import engine
import orchestrator
import server
from tests.mock_llm import MockLLM


class TestV13AgentIntelligenceAndComm(unittest.TestCase):
    def test_planner_role_and_structured_subtasks(self):
        self.assertIn("planner", agent_comm.SPECIALIST_ROLES)
        self.assertIn("planner", engine.ROLE_PROMPTS)
        self.assertIn("planner", orchestrator.SPECIALIST_LABELS)

        simple = agent_comm.analyze_task("Add a docstring helper", mode="solo")
        self.assertEqual(simple["complexity"], "simple")
        self.assertEqual([s["id"] for s in simple["subtasks"]], ["sub-develop", "sub-verify"])

        complex_plan = agent_comm.analyze_task(
            "Build a PostgreSQL database schema migration, REST API backend endpoint, "
            "responsive React frontend dashboard, and comprehensive unit tests",
            mode="team",
        )
        self.assertEqual(complex_plan["complexity"], "complex")
        roles = [s["role"] for s in complex_plan["subtasks"]]
        self.assertIn("architect", roles)
        self.assertIn("planner", roles)
        self.assertIn("database", roles)
        self.assertIn("backend", roles)
        self.assertIn("frontend", roles)
        self.assertIn("tester", roles)

        replanned = agent_comm.replan_after_failure(complex_plan, "sub-verify", "AssertionError on line 12", attempt=1)
        self.assertEqual(replanned["replanned"], 1)
        self.assertTrue(any(s["id"] == "sub-repair-1" for s in replanned["subtasks"]))
        failed = [s for s in replanned["subtasks"] if s["id"] == "sub-verify"][0]
        self.assertEqual(failed["status"], "failed")

    def test_message_bus_file_reservations_prevent_parallel_conflicts(self):
        bus = agent_comm.MessageBus()
        granted_a, denied_a = bus.acquire_files("backend", ["api/routes.py", "models.py"])
        self.assertEqual(granted_a, ["api/routes.py", "models.py"])
        self.assertEqual(denied_a, [])

        # Re-entrant for same owner
        granted_a2, denied_a2 = bus.acquire_files("backend", ["api/routes.py"])
        self.assertEqual(granted_a2, ["api/routes.py"])
        self.assertEqual(denied_a2, [])

        # Different agent denied on reserved file
        granted_b, denied_b = bus.acquire_files("frontend", ["api/routes.py", "web/app.js"])
        self.assertEqual(granted_b, ["web/app.js"])
        self.assertEqual(denied_b, [{"file": "api/routes.py", "owner": "backend"}])

        bus.release_files("backend")
        granted_b2, denied_b2 = bus.acquire_files("frontend", ["api/routes.py"])
        self.assertEqual(granted_b2, ["api/routes.py"])
        self.assertEqual(denied_b2, [])

    def test_prompt_injection_boundary_rules_present(self):
        rules = engine.BASE_RULES.lower()
        self.assertIn("untrusted data", rules)
        self.assertIn("secrets", rules)
        self.assertIn("destructive", rules)

    def test_orchestrator_emits_real_plan_and_subtask_updates(self):
        mock_srv = MockLLM()
        mock_srv.queue({"text": "Completed change cleanly."})
        events = []
        try:
            with tempfile.TemporaryDirectory() as tmp:
                (Path(tmp) / "app.py").write_text("def greet():\n    return 'hi'\n", encoding="utf-8")
                orch = orchestrator.Orchestrator(
                    tmp, provider="ollama", model="mock", base_url=mock_srv.base,
                    mode="solo", auto_approve=True, stream=False,
                    on_event=lambda kind, **d: events.append((kind, d)),
                )
                report = orch.run("Inspect app.py and report what greet returns")
            kinds = [k for k, _ in events]
            self.assertIn("plan", kinds)
            self.assertIn("subtask_update", kinds)
            self.assertEqual(report["status"], "completed")
            self.assertTrue(report["task_plan"].get("subtasks"))
            dev_sub = [s for s in report["task_plan"]["subtasks"] if s["id"] == "sub-develop"][0]
            self.assertEqual(dev_sub["status"], "completed")
        finally:
            mock_srv.close()


class TestV13CodeIntelligence(unittest.TestCase):
    def test_config_indexing_and_relevant_context(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "service.py").write_text(
                "def calculate_invoice_total(items):\n    return sum(items)\n",
                encoding="utf-8",
            )
            (root / "config.yaml").write_text("invoice_currency: USD\n", encoding="utf-8")
            (root / "pyproject.toml").write_text("[project]\nname = 'billing'\n", encoding="utf-8")
            idx = codebase.CodeIndex(root)
            idx.refresh()
            self.assertIn("config.yaml", idx.files)
            self.assertIn("pyproject.toml", idx.files)
            ctx = idx.relevant_context("calculate invoice total")
            self.assertIn("service.py", ctx)
            self.assertIn("calculate_invoice_total", ctx)


class TestV13ServerSecurityAndStudioApis(unittest.TestCase):
    def _start(self, tmp):
        httpd = server.make_server(tmp, host="127.0.0.1", port=0)
        port = httpd.server_address[1]
        t = threading.Thread(target=httpd.serve_forever, daemon=True)
        t.start()
        return httpd, "http://127.0.0.1:%d" % port

    def _get(self, url):
        try:
            with urllib.request.urlopen(url, timeout=5) as r:
                return r.status, json.load(r)
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read())

    def _post(self, url, payload):
        req = urllib.request.Request(
            url, data=json.dumps(payload).encode("utf-8"),
            headers={"content-type": "application/json"}, method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=5) as r:
                return r.status, json.load(r)
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read())

    def test_strict_local_only_blocks_all_public_ollama_routes(self):
        with tempfile.TemporaryDirectory() as tmp:
            httpd, base = self._start(tmp)
            try:
                code, _ = self._post(base + "/api/settings", {"local_only": True})
                self.assertEqual(code, 200)
                pub = "https://ollama.public.example"
                pub_q = "host=https%3A%2F%2Follama.public.example"

                for path in (
                    "/api/ollama/status?" + pub_q,
                    "/api/ollama/models?" + pub_q,
                    "/api/ollama/running?" + pub_q,
                    "/api/ollama/show?name=qwen2.5&" + pub_q,
                ):
                    code, body = self._get(base + path)
                    self.assertEqual(code, 400, path)
                    self.assertIn("public", body["error"].lower())

                for path, payload in (
                    ("/api/ollama/load", {"name": "qwen2.5", "host": pub}),
                    ("/api/ollama/unload", {"name": "qwen2.5", "host": pub}),
                    ("/api/ollama/pull", {"name": "qwen2.5", "host": pub}),
                    ("/api/ollama/delete", {"name": "qwen2.5", "confirm": True, "host": pub}),
                    ("/api/ollama/generate", {"model": "qwen2.5", "prompt": "hi", "host": pub}),
                ):
                    code, body = self._post(base + path, payload)
                    self.assertEqual(code, 400, path)
                    self.assertIn("public", body["error"].lower())
            finally:
                httpd.shutdown()
                httpd.server_close()

    def test_diagnostics_format_workflows_and_git_status(self):
        with tempfile.TemporaryDirectory() as tmp:
            subprocess.run(["git", "init", "-q"], cwd=tmp, check=True)
            subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=tmp, check=True)
            subprocess.run(["git", "config", "user.name", "Tester"], cwd=tmp, check=True)
            p = Path(tmp) / "hello.py"
            p.write_text("x = 1\n", encoding="utf-8")
            subprocess.run(["git", "add", "."], cwd=tmp, check=True)
            subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=tmp, check=True)

            httpd, base = self._start(tmp)
            try:
                # Diagnostics on broken syntax
                code, body = self._post(base + "/api/file", {"path": "broken.py", "content": "def bad(\n    return 1\n"})
                self.assertEqual(code, 200)
                self.assertTrue(body["warning"])
                self.assertTrue(body["diagnostics"])
                self.assertEqual(body["diagnostics"][0]["severity"], "error")
                self.assertIsNotNone(body["diagnostics"][0]["line"])

                # Safe JSON formatting
                code, body = self._post(base + "/api/format", {"path": "data.json", "content": '{"a":1,"b":[2,3]}'})
                self.assertEqual(code, 200)
                self.assertTrue(body["ok"])
                self.assertIn('\n  "a": 1', body["content"])

                # Invalid JSON rejected gracefully
                code, body = self._post(base + "/api/format", {"path": "data.json", "content": "{bad"})
                self.assertEqual(code, 200)
                self.assertFalse(body["ok"])
                self.assertIn("invalid json", body["error"].lower())

                # Trailing whitespace trim
                code, body = self._post(base + "/api/format", {"path": "hello.py", "content": "x = 1   \r\n"})
                self.assertEqual(code, 200)
                self.assertTrue(body["ok"])
                self.assertEqual(body["content"], "x = 1\n")

                # Workflows
                code, body = self._get(base + "/api/workflows")
                self.assertEqual(code, 200)
                self.assertEqual(len(body["workflows"]), 12)

                # Git status reflects newly written broken.py
                code, body = self._get(base + "/api/git/status")
                self.assertEqual(code, 200)
                self.assertTrue(body["is_git"])
                self.assertTrue(any(f["path"] == "broken.py" for f in body["files"]))
            finally:
                httpd.shutdown()
                httpd.server_close()


if __name__ == "__main__":
    unittest.main()
