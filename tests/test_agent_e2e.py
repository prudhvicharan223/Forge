import os
import tempfile
import unittest
from pathlib import Path

import providers
from orchestrator import Orchestrator
from tests.mock_llm import MockLLM

GREET = 'def greet(name):\n    return "Hello, " + name\n'
TEST_GREET = (
    "import unittest\nfrom greet import greet\n\n"
    "class GreetTest(unittest.TestCase):\n"
    "    def test_greet(self):\n"
    "        self.assertEqual(greet('Ann'), 'Hello, Ann!')\n"
)


class AgentEndToEndTests(unittest.TestCase):
    def setUp(self):
        self._old_host = os.environ.get("OLLAMA_HOST")
        self._old_retry = os.environ.get("FORGE_RETRY_BASE")
        self.mock = MockLLM()
        os.environ["OLLAMA_HOST"] = self.mock.base
        os.environ["FORGE_RETRY_BASE"] = "0.01"
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self):
        self.mock.close()
        self.tmp.cleanup()
        for key, old in (("OLLAMA_HOST", self._old_host), ("FORGE_RETRY_BASE", self._old_retry)):
            if old is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = old

    def test_solo_self_repair_after_failed_tests(self):
        (self.root / "greet.py").write_text(GREET, encoding="utf-8")
        (self.root / "test_greet.py").write_text(TEST_GREET, encoding="utf-8")
        self.mock.queue(
            {"text": "Let me inspect the code first.",
             "tool_calls": [{"name": "read_file", "input": {"path": "greet.py"}},
                            {"name": "read_file", "input": {"path": "test_greet.py"}}]},
            {"text": "", "tool_calls": [{"name": "edit_file", "input": {
                "path": "greet.py",
                "old_string": 'return "Hello, " + name',
                "new_string": 'return "Hello " + name'}}]},
            {"text": "Updated greet.py."},
            # Debugger agent after the failing test run:
            {"text": "The test expects a comma and an exclamation mark.",
             "tool_calls": [{"name": "edit_file", "input": {
                 "path": "greet.py",
                 "old_string": 'return "Hello " + name',
                 "new_string": 'return "Hello, " + name + "!"'}}]},
            {"text": "Fixed the greeting punctuation. Tests should pass now."},
        )
        events = []
        orch = Orchestrator(self.root, provider="ollama", model="mock", mode="solo",
                            auto_approve=True, on_event=lambda kind, **data: events.append(dict(data, kind=kind)))
        report = orch.run("Make the greet function pass its test.")

        self.assertEqual(self.mock.remaining(), 0, "all scripted replies should be used")
        self.assertEqual(report["status"], "completed", report["report"])
        self.assertTrue(report["verification"]["ok"])
        self.assertTrue(report["verification"]["ran"])
        self.assertEqual(report["changed"], ["greet.py"])
        self.assertEqual((self.root / "greet.py").read_text(),
                         'def greet(name):\n    return "Hello, " + name + "!"\n')
        roles = [entry["role"] for entry in report["logs"]]
        self.assertEqual(roles, ["developer", "debugger"])
        verifies = [e for e in events if e["kind"] == "verify"]
        self.assertEqual([v["ok"] for v in verifies], [False, True])
        self.assertIn("Tests passed", report["report"])
        self.assertIn("repair attempt", report["report"])
        # memory was updated
        tasks = orch.memory.recent_tasks()
        self.assertEqual(tasks[0]["status"], "completed")
        # usage was tracked
        self.assertGreater(report["stats"]["input_tokens"], 0)
        self.assertGreater(report["stats"]["output_tokens"], 0)
        self.assertGreaterEqual(report["stats"]["tool_calls"], 4)

    def test_team_pipeline_runs_architect_developer_and_parallel_reviews(self):
        self.mock.queue(
            {"text": "Plan:\n1. Create utils.py with double(x) that returns x * 2."},
            {"text": "Writing utils.py.",
             "tool_calls": [{"name": "write_file", "input": {
                 "path": "utils.py",
                 "content": 'def double(x):\n    """Return x times two."""\n    return x * 2\n'}}]},
            {"text": "Created utils.py with double(x)."},
            {"text": "No issues found."},
            {"text": "No issues found."},
            {"text": "No issues found."},
        )
        events = []
        orch = Orchestrator(self.root, provider="ollama", model="mock", mode="team",
                            auto_approve=True, on_event=lambda kind, **data: events.append(dict(data, kind=kind)))
        report = orch.run("Add a double(x) helper in utils.py.")

        self.assertEqual(self.mock.remaining(), 0, "all scripted replies should be used")
        self.assertEqual(report["status"], "completed", report["report"])
        roles = [entry["role"] for entry in report["logs"]]
        self.assertEqual(roles[0], "architect")
        self.assertEqual(roles[1], "developer")
        self.assertEqual(sorted(roles[2:]), ["optimizer", "reviewer", "security"])
        self.assertTrue((self.root / "utils.py").is_file())
        self.assertIn("Created utils.py", report["summary"])
        self.assertEqual(len(report["reviews"]), 3)
        self.assertIn("## Reviews", report["report"])
        self.assertIn("No test runner was found", report["report"])
        started = [e for e in events if e["kind"] == "agent_start"]
        self.assertEqual(len(started), 5)
        self.assertTrue(any(e["kind"] == "plan" for e in events))
        # parallel review agents each made a model call
        self.assertEqual(report["stats"]["llm_calls"], 6)

    def test_unvalidated_code_change_needs_attention(self):
        self.mock.queue(
            {"text": "", "tool_calls": [{"name": "write_file", "input": {
                "path": "index.html", "content": "<html><body>Hello</body></html>\n",
            }}]},
            {"text": "Created the page."},
        )
        orch = Orchestrator(
            self.root, provider="ollama", model="mock", mode="solo",
            auto_approve=True, stream=False,
        )

        report = orch.run("Create a basic HTML page.")

        self.assertEqual(report["status"], "needs_attention")
        self.assertEqual(report["verification"]["verification_level"], "none")
        self.assertFalse(report["verification"]["verified"])
        self.assertIn("No validation evidence was available", report["report"])

    def test_failed_verification_rolls_back_unfixed_source_changes(self):
        original = "def add(a, b):\n    return a - b\n"
        (self.root / "calc.py").write_text(original, encoding="utf-8")
        (self.root / "test_calc.py").write_text(
            "import unittest\nfrom calc import add\n"
            "class T(unittest.TestCase):\n"
            "    def test_add(self): self.assertEqual(add(2, 3), 5)\n",
            encoding="utf-8",
        )
        self.mock.queue(
            {"text": "", "tool_calls": [{"name": "read_file", "input": {"path": "calc.py"}}]},
            {"text": "", "tool_calls": [{"name": "edit_file", "input": {
                "path": "calc.py", "old_string": "return a - b", "new_string": "return a * b",
            }}]},
            {"text": "Updated the implementation."},
        )
        orch = Orchestrator(
            self.root, provider="ollama", model="mock", mode="solo",
            auto_approve=True, max_repairs=0, stream=False,
        )

        report = orch.run("Fix calc.add so the existing test passes.")

        self.assertEqual(report["status"], "needs_attention")
        self.assertEqual((self.root / "calc.py").read_text(encoding="utf-8"), original)
        self.assertEqual(report["verification"]["rollback"]["restored"], ["calc.py"])
        self.assertIn("Rolled back original files: calc.py", report["report"])

    def test_provider_error_is_reported_not_hidden(self):
        self.mock.queue(*[{"status": 400, "text": "model does not exist"}] * 4)
        orch = Orchestrator(self.root, provider="ollama", model="bad-model", mode="solo", auto_approve=True)
        report = orch.run("Do something")
        self.assertEqual(report["status"], "failed")
        self.assertIn("model does not exist", report["report"])

    def test_step_limit_is_reported(self):
        for _ in range(3):
            self.mock.queue({"text": "", "tool_calls": [{"name": "list_files", "input": {"path": "."}}]})
        orch = Orchestrator(self.root, provider="ollama", model="mock", mode="solo",
                            auto_approve=True, max_steps=2, max_repairs=0)
        report = orch.run("List files forever")
        self.assertEqual(report["status"], "needs_attention")
        self.assertIn("step limit", report["report"].lower())


if __name__ == "__main__":
    unittest.main()
