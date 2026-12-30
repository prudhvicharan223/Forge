"""Forge v1.5.0 test suite: architecture intelligence, autonomous execution,
self-repair, model routing, static review, engineering memory, and server/UI
integration. Uses the deterministic in-process MockLLM (no live models)."""

import json
import os
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest import mock as umock

import agent_comm
import engine
import memory as memory_mod
import model_router
import providers
import server as web_server
import tools
from codebase import CodeIndex
from execution_engine import ExecutionEngine
from memory import Memory
from orchestrator import Orchestrator
from review_engine import format_findings, review_changes, summarize_findings
from tests.mock_llm import MockLLM

GREET_OK = 'def greet(name):\n    return "Hello, " + name + "!"\n'
GREET_NO_BANG = 'def greet(name):\n    return "Hello, " + name\n'
TEST_GREET = (
    "import unittest\nfrom greet import greet\n\n"
    "class GreetTest(unittest.TestCase):\n"
    "    def test_greet(self):\n"
    "        self.assertEqual(greet('Ann'), 'Hello, Ann!')\n"
)


def write_project(root):
    (root / "appmod.py").write_text(
        '"""Core application logic."""\n\n\ndef compute(x):\n    return x * 2\n',
        encoding="utf-8",
    )
    (root / "main.py").write_text(
        "from appmod import compute\n\n\n"
        "if __name__ == '__main__':\n    print(compute(2))\n",
        encoding="utf-8",
    )
    (root / "test_appmod.py").write_text(
        "import unittest\nfrom appmod import compute\n\n"
        "class T(unittest.TestCase):\n    def test_compute(self):\n        self.assertEqual(compute(3), 6)\n",
        encoding="utf-8",
    )
    (root / "requirements.txt").write_text("flask==3.0.0\n", encoding="utf-8")


class ArchitectureIntelligenceTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        write_project(self.root)
        self.index = CodeIndex(self.root)
        self.index.refresh()

    def tearDown(self):
        self.tmp.cleanup()

    def test_architecture_profile(self):
        profile = self.index.architecture_profile()
        self.assertEqual(profile["languages"].get("python"), 3)
        self.assertIn("main.py", profile["entry_points"])
        self.assertIn("flask", profile["frameworks"])
        hub_files = [h["file"] for h in profile["hubs"]]
        self.assertIn("appmod.py", hub_files)
        self.assertEqual(profile["test_count"], 1)
        self.assertGreaterEqual(profile["public_symbols"], 2)
        flow_entries = [f["entry"] for f in profile["execution_flow"]]
        self.assertIn("main.py", flow_entries)

    def test_knowledge_graph_nodes_and_edges(self):
        graph = self.index.knowledge_graph()
        kinds = {n["id"]: n["kind"] for n in graph["nodes"]}
        self.assertEqual(kinds.get("appmod.py"), "file")
        self.assertEqual(kinds.get("test_appmod.py"), "test")
        triples = {(e["from"], e["to"], e["kind"]) for e in graph["edges"]}
        self.assertIn(("main.py", "appmod.py", "imports"), triples)
        self.assertIn(("test_appmod.py", "appmod.py", "tests"), triples)

    def test_affected_test_prediction(self):
        impact = self.index.impact_of(["appmod.py"])
        self.assertIn("test_appmod.py", impact["affected_tests"])
        self.assertIn("main.py", impact["direct"])

    def test_relevant_context_overflow_preserves_best_hit(self):
        for i in range(8):
            (self.root / ("zebra_%d.py" % i)).write_text(
                "def zebra_%d():\n    return 'stripes'  # zebra repeated zebra zebra\n" % i,
                encoding="utf-8",
            )
        self.index.refresh()
        context = self.index.relevant_context("zebra", limit=6, max_chars=250)
        self.assertTrue(context.strip())
        self.assertIn(".py", context)


class TaskAnalysisV15Tests(unittest.TestCase):
    def test_devops_role_registered(self):
        self.assertEqual(len(agent_comm.SPECIALIST_ROLES), 12)
        self.assertIn("devops", agent_comm.SPECIALIST_ROLES)
        self.assertIn("devops", engine.ROLE_PROMPTS)
        self.assertIn("devops", model_router.ROLE_PROFILES)

    def test_devops_task_requirements(self):
        with tempfile.TemporaryDirectory() as tmp:
            idx = CodeIndex(tmp)
            plan = agent_comm.analyze_task(
                "Add a Docker CI deployment pipeline using GitHub Actions and Terraform for the backend API",
                index=idx, mode="team",
            )
        self.assertIn("devops", plan["domains"])
        reqs = plan["requirements"]
        self.assertTrue(reqs["verification"])
        self.assertTrue(reqs["risks"])
        self.assertIn("assumption_policy", reqs)

    def test_mentioned_and_relevant_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "greet.py").write_text(GREET_OK, encoding="utf-8")
            idx = CodeIndex(root)
            plan = agent_comm.analyze_task("Fix the greeting in greet.py please", index=idx)
        self.assertIn("greet.py", plan["requirements"]["mentioned_files"])
        self.assertTrue(plan["relevant_files"])


class ReviewEngineV15Tests(unittest.TestCase):
    BAD = (
        "import pickle\nimport subprocess\n"
        "API_KEY = 'sk-proj-1234567890abcdefABCDEF'\n"
        "def f(cache=[]):\n"
        "    subprocess.run('ls', shell=True)\n"
        "    return pickle.loads(b'x')\n"
    )

    def test_python_findings_are_severity_rated_and_redacted(self):
        with tempfile.TemporaryDirectory() as tmp:
            Path(tmp, "bad.py").write_text(self.BAD, encoding="utf-8")
            findings = review_changes(tmp, ["bad.py"])
            text = format_findings(findings)
            severities = {f["severity"] for f in findings}
            self.assertIn("critical", severities)
            self.assertIn("high", severities)
            self.assertIn("bad.py:3", text)
            self.assertNotIn("sk-proj-1234567890abcdef", text)
            self.assertIn("[REDACTED]", text) if "sk-proj" in text else None
            summary = summarize_findings(findings)
            self.assertEqual(summary["total"], len(findings))
            self.assertGreaterEqual(summary["by_severity"].get("critical", 0), 1)

    def test_clean_file_has_no_blocking_findings(self):
        with tempfile.TemporaryDirectory() as tmp:
            Path(tmp, "clean.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
            findings = review_changes(tmp, ["clean.py"])
            blocking = [f for f in findings if f["severity"] in ("critical", "high")]
            self.assertEqual(blocking, [])

    def test_undeclared_dependency_flagged(self):
        with tempfile.TemporaryDirectory() as tmp:
            Path(tmp, "mod.py").write_text("import definitely_not_declared_xyz\n", encoding="utf-8")
            findings = review_changes(tmp, ["mod.py"])
            dep = [f for f in findings if f["category"] == "dependency"]
            self.assertTrue(dep)


class ExecutionEngineV15Tests(unittest.TestCase):
    def test_verify_runs_targeted_tests_and_smoke(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "greet.py").write_text(GREET_OK, encoding="utf-8")
            (root / "test_greet.py").write_text(TEST_GREET, encoding="utf-8")
            (root / "main.py").write_text("if __name__ == '__main__':\n    print('smoke-ok')\n", encoding="utf-8")
            engine_obj = ExecutionEngine(root, auto_approve=True)
            result = engine_obj.verify(changed=["greet.py"], test_files=["test_greet.py"], run_smoke=True)
            self.assertTrue(result["passed"], result["output"])
            self.assertTrue(result["executed"])
            kinds = [s["kind"] for s in result["steps"]]
            self.assertIn("targeted_tests", kinds)
            self.assertIn("smoke", kinds)

    def test_verify_failure_records_history_and_diagnosis(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "greet.py").write_text(GREET_NO_BANG, encoding="utf-8")
            (root / "test_greet.py").write_text(TEST_GREET, encoding="utf-8")
            engine_obj = ExecutionEngine(root, auto_approve=True)
            result = engine_obj.verify(changed=["greet.py"], test_files=["test_greet.py"])
            self.assertFalse(result["passed"])
            self.assertTrue(engine_obj.failure_history(limit=5))
            diagnosis = engine_obj.diagnose_failure("AssertionError: 'Hello, Ann' != 'Hello, Ann!'")
            self.assertEqual(diagnosis["category"], "test_assertion")

    def test_smoke_skips_long_running_server(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "app.py").write_text("from flask import Flask\napp = Flask(__name__)\napp.run()\n", encoding="utf-8")
            command, reason = tools.detect_smoke_command(root, ["app.py"])
            self.assertEqual(command, "")
            self.assertIn("skipped", reason)

    def test_targeted_commands_prefer_pytest_when_declared(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "pytest.ini").write_text("[pytest]\n", encoding="utf-8")
            (root / "test_x.py").write_text("def test_x():\n    pass\n", encoding="utf-8")
            commands = tools.targeted_test_commands(root, ["test_x.py"])
            self.assertEqual(len(commands), 1)
            self.assertIn("pytest", commands[0])

    def test_bounded_subprocess_output(self):
        with tempfile.TemporaryDirectory() as tmp:
            engine_obj = ExecutionEngine(tmp, auto_approve=True)
            command = "%s -c \"print('x' * 3000000)\"" % tools.python_command()
            result = engine_obj.run_command(command, timeout=60, kind="manual")
            # The writer exceeds the per-stream cap, so the process is stopped;
            # the bounded-output guarantee is what matters here.
            self.assertTrue(result["output_truncated"])
            self.assertLessEqual(len(result["output"]), 21000)

    def test_snapshot_restore_content_and_created_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "a.py").write_text("VALUE = 1\n", encoding="utf-8")
            engine_obj = ExecutionEngine(root, auto_approve=True)
            snapshot = engine_obj.snapshot_content(["a.py", "new.py"])
            (root / "a.py").write_text("VALUE = 2\n", encoding="utf-8")
            (root / "new.py").write_text("VALUE = 3\n", encoding="utf-8")
            restored = engine_obj.restore_content(snapshot)
            self.assertTrue(restored["passed"], restored)
            self.assertEqual((root / "a.py").read_text(encoding="utf-8"), "VALUE = 1\n")
            self.assertFalse((root / "new.py").exists())

    def test_command_denied_without_approval(self):
        with tempfile.TemporaryDirectory() as tmp:
            engine_obj = ExecutionEngine(tmp)  # no approver, no auto-approve
            result = engine_obj.run_command("echo hi", timeout=10)
            self.assertEqual(result["status"], "denied")


class ModelRouterV15Tests(unittest.TestCase):
    HW = {"ram_total_gb": 16, "ram_available_gb": 12, "disk_free_gb": 100, "gpu": {"available": False}}
    INSTALLED = [{"name": "qwen2.5-coder:1.5b"}, {"name": "qwen2.5-coder:7b"}]

    def test_local_only_never_selects_cloud(self):
        route = model_router.route_model(
            provider="openai", model="gpt-test", local_only=True,
            task="fix a typo", installed_models=self.INSTALLED, hardware_info=self.HW,
        )
        self.assertEqual(route["provider"], "ollama")
        self.assertTrue(all(r["provider"] == "ollama" for r in route["fallback_chain"]))

    def test_complexity_selects_local_model_size(self):
        simple = model_router.route_model(
            provider="ollama", model="", local_only=True, task="fix a typo",
            installed_models=self.INSTALLED, hardware_info=self.HW,
        )
        complex_route = model_router.route_model(
            provider="ollama", model="", local_only=True,
            task="redesign the distributed architecture and migrate the database schema for production",
            installed_models=self.INSTALLED, hardware_info=self.HW,
        )
        self.assertEqual(simple["model"], "qwen2.5-coder:1.5b")
        self.assertEqual(complex_route["complexity"], "complex")
        self.assertEqual(complex_route["model"], "qwen2.5-coder:7b")

    def test_explicit_model_is_preserved_with_best_as_fallback(self):
        route = model_router.route_model(
            provider="ollama", model="my-model", local_only=True, task="fix a typo",
            installed_models=self.INSTALLED, hardware_info=self.HW,
        )
        self.assertEqual(route["model"], "my-model")
        fallback_models = [r["model"] for r in route["fallback_chain"]]
        self.assertIn("qwen2.5-coder:1.5b", fallback_models)

    def test_cloud_fallback_uses_ready_provider(self):
        env = {k: v for k, v in os.environ.items() if k not in ("ANTHROPIC_API_KEY", "OPENAI_API_KEY", "GEMINI_API_KEY")}
        env["OPENAI_API_KEY"] = "test-key"
        with umock.patch.dict(os.environ, env, clear=True):
            route = model_router.route_model(
                provider="anthropic", model="", local_only=False, task="hello",
                installed_models=[], hardware_info=self.HW,
            )
        self.assertEqual(route["provider"], "anthropic")
        self.assertIn("openai", [r["provider"] for r in route["fallback_chain"]])

    def test_per_role_model_from_settings(self):
        settings = {"role_models": json.dumps({"tester": {"provider": "ollama", "model": "small-1b"}})}
        route = model_router.route_for_agent(
            "tester", provider="openai", model="gpt-test", local_only=False,
            task="run tests", settings=settings, installed_models=[{"name": "small-1b"}],
            hardware_info=self.HW,
        )
        self.assertEqual(route["provider"], "ollama")
        self.assertEqual(route["model"], "small-1b")


class MemoryV15Tests(unittest.TestCase):
    def test_engineering_memory_roundtrip_and_redaction(self):
        with tempfile.TemporaryDirectory() as tmp:
            mem = Memory(tmp)
            mem.set_engineering("decisions", "api-style", "REST under /api/v1")
            mem.set_engineering("bug", "flaky-login", "Token refresh race with key sk-proj-1234567890abcdefABCDEF")
            mem.set_engineering("failures", "cache-approach", "In-process cache caused stale reads")
            self.assertEqual(mem.get_engineering("decisions", "api-style"), "REST under /api/v1")
            stored_bug = mem.get_engineering("bugs", "flaky-login")
            self.assertNotIn("sk-proj-1234567890abcdef", stored_bug)
            hits = mem.search_engineering("stale cache reads")
            self.assertTrue(hits)
            self.assertEqual(mem.stats()["decisions"], 1)
            self.assertTrue(mem.delete_engineering("bugs", "flaky-login"))
            self.assertIsNone(mem.get_engineering("bugs", "flaky-login"))

    def test_project_context_includes_engineering_memory(self):
        with tempfile.TemporaryDirectory() as tmp:
            mem = Memory(tmp)
            mem.set_engineering("failures", "login-cache", "Avoid caching auth tokens in process memory")
            context = mem.project_context(query="login auth cache bug")
            self.assertIn("login-cache", context)

    def test_memory_tool_decision_actions(self):
        with tempfile.TemporaryDirectory() as tmp:
            mem = Memory(tmp)
            ctx = tools.ToolContext(tmp, memory=mem, auto_approve=True)
            out = tools.execute("memory", {"action": "decision", "key": "db", "value": "SQLite for v1"}, ctx)
            self.assertIn("Saved decision", str(out))
            out = tools.execute("memory", {"action": "decision", "key": "db"}, ctx)
            self.assertIn("SQLite", str(out))


class ToolsV15Tests(unittest.TestCase):
    def test_parallel_file_reservation_conflict(self):
        with tempfile.TemporaryDirectory() as tmp:
            ctx = tools.ToolContext(tmp, auto_approve=True)
            self.assertTrue(ctx.acquire_file("a.py", owner="agent-a"))
            tools.set_current_agent(ctx, "agent-b")
            blocked = tools.write_file(ctx, "a.py", "x = 1\n")
            self.assertIn("reserved by another active agent", blocked)
            tools.set_current_agent(ctx, "agent-a")
            allowed = tools.write_file(ctx, "a.py", "x = 1\n")
            self.assertNotIn("reserved", allowed)
            ctx.release_files_for("agent-a")
            self.assertIsNone(ctx.file_owner("a.py"))

    def test_static_review_tool(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ctx = tools.ToolContext(root, auto_approve=True)
            (root / "bad.py").write_text(ReviewEngineV15Tests.BAD, encoding="utf-8")
            out = tools.execute("static_review", {"paths": ["bad.py"]}, ctx)
            self.assertIn("bad.py", str(out))
            self.assertIn("Static review findings", str(out))


class OrchestratorV15Tests(unittest.TestCase):
    def setUp(self):
        self._old_host = os.environ.get("OLLAMA_HOST")
        self.mock = MockLLM()
        os.environ["OLLAMA_HOST"] = self.mock.base
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self):
        self.mock.close()
        self.tmp.cleanup()
        if self._old_host is None:
            os.environ.pop("OLLAMA_HOST", None)
        else:
            os.environ["OLLAMA_HOST"] = self._old_host

    def test_verify_returns_structured_v15_evidence(self):
        (self.root / "greet.py").write_text(GREET_NO_BANG, encoding="utf-8")
        (self.root / "test_greet.py").write_text(TEST_GREET, encoding="utf-8")
        orch = Orchestrator(self.root, provider="ollama", model="mock", mode="solo", auto_approve=True)
        orch.tool_ctx.changed.add("greet.py")
        check = orch.verify()
        self.assertFalse(check["ok"])
        self.assertTrue(check["executed"])
        self.assertIn("targeted_tests", [s["kind"] for s in check["steps"]])
        self.assertEqual(check["supervisor"]["status"], "fail")
        self.assertIsNotNone(check["diagnosis"])

    def test_critical_static_finding_blocks_verification(self):
        (self.root / "bad.py").write_text(ReviewEngineV15Tests.BAD, encoding="utf-8")
        orch = Orchestrator(self.root, provider="ollama", model="mock", mode="solo", auto_approve=True)
        orch.tool_ctx.changed.add("bad.py")
        check = orch.verify()
        self.assertFalse(check["ok"])
        self.assertTrue(any(f["severity"] == "critical" for f in check["findings"]))

    def test_failed_final_repair_is_rolled_back(self):
        (self.root / "greet.py").write_text(GREET_NO_BANG, encoding="utf-8")
        (self.root / "test_greet.py").write_text(TEST_GREET, encoding="utf-8")
        self.mock.queue(
            {"text": "inspect", "tool_calls": [{"name": "read_file", "input": {"path": "greet.py"}}]},
            {"text": "", "tool_calls": [{"name": "edit_file", "input": {
                "path": "greet.py", "old_string": 'return "Hello, " + name',
                "new_string": 'return "Hello " + name'}}]},
            {"text": "Developer changed greeting (still wrong)."},
            {"text": "", "tool_calls": [{"name": "edit_file", "input": {
                "path": "greet.py", "old_string": 'return "Hello " + name',
                "new_string": 'return "Hello " + name + "?"'}}]},
            {"text": "Debugger attempted a different wrong fix."},
        )
        events = []
        orch = Orchestrator(
            self.root, provider="ollama", model="mock", mode="solo", auto_approve=True,
            max_repairs=1, on_event=lambda kind, **data: events.append(dict(data, kind=kind)),
        )
        report = orch.run("Make greet pass its test")
        self.assertEqual(report["status"], "needs_attention")
        self.assertTrue(report["verification"].get("rolled_back"), report["verification"].get("rollback"))
        content = (self.root / "greet.py").read_text(encoding="utf-8")
        self.assertIn('return "Hello " + name\n', content)
        self.assertNotIn("?", content)
        self.assertTrue(any(e["kind"] == "rollback" for e in events))
        self.assertTrue(any(e["kind"] == "model_route" for e in events))

    def test_local_only_route_event(self):
        self.mock.queue({"text": "done"})
        events = []
        orch = Orchestrator(
            self.root, provider="ollama", model="mock", mode="solo", auto_approve=True,
            local_only=True, on_event=lambda kind, **data: events.append(dict(data, kind=kind)),
        )
        report = orch.run("Say done")
        self.assertEqual(report["status"], "completed")
        routes = [e for e in events if e["kind"] == "model_route"]
        self.assertTrue(routes)
        self.assertEqual(routes[0]["provider"], "ollama")
        self.assertTrue(all(r["provider"] == "ollama" for r in routes[0].get("fallback_chain") or []))


class ServerV15Tests(unittest.TestCase):
    def setUp(self):
        self._old_host = os.environ.get("OLLAMA_HOST")
        self._old_openai = os.environ.get("OPENAI_API_KEY")
        self.mock = MockLLM()
        os.environ["OLLAMA_HOST"] = self.mock.base
        os.environ.pop("OPENAI_API_KEY", None)
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        write_project(self.root)
        (self.root / "greet.py").write_text(GREET_OK, encoding="utf-8")
        (self.root / "test_greet.py").write_text(TEST_GREET, encoding="utf-8")
        (self.root / "bad.py").write_text(ReviewEngineV15Tests.BAD, encoding="utf-8")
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
        for key, old in (("OLLAMA_HOST", self._old_host), ("OPENAI_API_KEY", self._old_openai)):
            if old is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = old

    def get(self, path, raw=False):
        with urllib.request.urlopen(self.base + path, timeout=15) as response:
            data = response.read()
            return data if raw else json.loads(data)

    def post(self, path, body):
        request = urllib.request.Request(
            self.base + path, data=json.dumps(body).encode("utf-8"),
            headers={"content-type": "application/json"}, method="POST")
        try:
            with urllib.request.urlopen(request, timeout=30) as response:
                return response.status, json.loads(response.read())
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read())

    def test_architecture_and_graph_endpoints(self):
        arch = self.get("/api/architecture")
        self.assertIn("main.py", arch["profile"]["entry_points"])
        graph = self.get("/api/graph?limit=50")["graph"]
        self.assertTrue(graph["nodes"])
        self.assertTrue(graph["edges"])

    def test_search_results_shape(self):
        data = self.get("/api/search?q=greet")
        self.assertIsInstance(data["results"], list)
        self.assertIn("greet.py", [r["path"] for r in data["results"]])
        self.assertIn("summary", data["results"][0])
        self.assertIn("score", data["results"][0])

    def test_review_and_execute_endpoints(self):
        status, review = self.post("/api/review", {"paths": ["bad.py"]})
        self.assertEqual(status, 200)
        self.assertTrue(any(f["severity"] == "critical" for f in review["findings"]))
        self.assertNotIn("sk-proj-1234567890abcdef", json.dumps(review))
        status, executed = self.post("/api/execute", {"action": "verify", "paths": ["greet.py"]})
        self.assertEqual(status, 200)
        self.assertTrue(executed["ok"], executed)
        self.assertTrue(executed["executed"])
        status, destructive = self.post("/api/execute", {"action": "command", "command": "rm -rf build"})
        self.assertEqual(status, 200)
        self.assertTrue(destructive.get("needs_confirm"))

    def test_model_route_endpoint_local_only(self):
        status, route = self.post("/api/model/route", {"provider": "openai", "local_only": True, "task": "fix typo"})
        self.assertEqual(status, 200)
        self.assertEqual(route["provider"], "ollama")
        self.assertTrue(all(r["provider"] == "ollama" for r in route["fallback_chain"]))

    def test_memory_engineering_endpoints(self):
        status, saved = self.post("/api/memory", {"action": "failure", "key": "cache-x", "value": "stale reads"})
        self.assertEqual(status, 200)
        self.assertIn("cache-x", saved["failures"])
        data = self.get("/api/memory")
        self.assertIn("decisions", data)
        failures = self.get("/api/failures")
        self.assertIn("cache-x", failures["failures"])
        status, _deleted = self.post("/api/memory", {"action": "delete", "bucket": "failures", "key": "cache-x"})
        self.assertEqual(status, 200)
        self.assertNotIn("cache-x", self.get("/api/memory")["failures"])

    def test_ui_contains_v15_panels_and_badge(self):
        html = self.get("/", raw=True).decode("utf-8")
        self.assertIn('id="navAgentBadge">12', html)
        self.assertIn("Knowledge Graph", html)
        self.assertIn("Static Review", html)
        js = self.get("/app.js", raw=True).decode("utf-8")
        self.assertIn("devops", js)
        self.assertIn("/api/graph", js)
        self.assertIn("/api/review", js)
        self.assertIn("/api/execute", js)


if __name__ == "__main__":
    unittest.main()
