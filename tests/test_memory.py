import tempfile
import unittest
from pathlib import Path

from codebase import CodeIndex
from memory import Memory, redact


class MemoryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.memory = Memory(self.root)

    def tearDown(self):
        self.tmp.cleanup()

    def test_notes_persist_and_redact_secrets(self):
        self.memory.set_note("api", "key is sk-ant-abcdefghijklmnop and AIzaSyA1234567890abcdefghijklmnop")
        self.assertEqual(self.memory.get_note("api"), "key is [REDACTED] and [REDACTED]")
        reloaded = Memory(self.root)
        self.assertEqual(reloaded.get_note("api"), "key is [REDACTED] and [REDACTED]")
        self.assertIn("api:", reloaded.notes_text())

    def test_preferences_and_settings(self):
        self.memory.set_preference("language", "python")
        self.memory.update_settings(provider="ollama", model="qwen", mode="team", auto_approve=True, max_steps=12)
        reloaded = Memory(self.root)
        self.assertEqual(reloaded.data["preferences"]["language"], "python")
        self.assertEqual(reloaded.settings["provider"], "ollama")
        self.assertEqual(reloaded.settings["mode"], "team")
        self.assertTrue(reloaded.settings["auto_approve"])
        self.assertEqual(reloaded.settings["max_steps"], 12)
        self.assertIn("language: python", reloaded.preferences_text())

    def test_tasks_and_project_context(self):
        for i in range(5):
            self.memory.add_task("id%d" % i, "build feature %d" % i, "completed", "did it", {"steps": 1})
        self.assertEqual(len(self.memory.recent_tasks()), 5)
        text = self.memory.project_context(CodeIndex(self.root))
        self.assertIn("build feature 4", text)
        self.assertIn("Project:", text)

    def test_conversations_are_compacted(self):
        messages = [{"role": "user", "content": "secret sk-ant-abcdefghijklmnop"},
                    {"role": "assistant", "content": "done", "tool_calls": [{"id": "1"}]},
                    {"role": "tool_results", "results": [{"output": "big"}]}]
        self.memory.save_conversation("t1", messages)
        saved = self.memory.data["conversations"][-1]["messages"]
        self.assertEqual(len(saved), 2)
        self.assertEqual(saved[0]["content"], "secret [REDACTED]")
        self.assertNotIn("tool_calls", saved[1])

    def test_redact_helper(self):
        self.assertEqual(redact("token sk-1234567890abcdef here"), "token [REDACTED] here")
        self.assertEqual(redact("normal text"), "normal text")


if __name__ == "__main__":
    unittest.main()
