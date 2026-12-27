"""Comprehensive tests for Forge v1.4.0 upgrades:
- Adaptive execution routing (choose_execution_mode & Orchestrator mode="auto")
- Persistent task checkpoints & interruption recovery (secret-redacted)
- Hardware-aware model selection (select_best_model_for_task, CPU-first 16 GB + Intel GPU)
- Large repository indexing & search accuracy (250+ files)
- Server APIs: /api/checkpoints, /api/symbols, /api/grep, /api/history, /api/refactor/rename, /api/ollama/recommend_model
"""

import json
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path

import agent_comm
import codebase
import hardware
import memory
import orchestrator
import server
from tests.mock_llm import MockLLM


class TestV14AdaptiveIntelligenceAndRecovery(unittest.TestCase):
    def test_adaptive_mode_selection_simple_vs_complex(self):
        mode_s, reason_s = agent_comm.choose_execution_mode("Write a helper function to add two numbers")
        self.assertEqual(mode_s, "solo")
        self.assertIn("solo", reason_s.lower())

        mode_c, reason_c = agent_comm.choose_execution_mode(
            "Build a PostgreSQL database schema, REST API backend endpoint, React frontend UI, and unit tests"
        )
        self.assertEqual(mode_c, "team")
        self.assertIn("team", reason_c.lower())

    def test_persistent_checkpoints_redact_secrets_and_support_resume(self):
        with tempfile.TemporaryDirectory() as tmp:
            mem = memory.Memory(tmp)
            saved = mem.save_checkpoint("task-001", {
                "task": "Migrate API with key sk-proj-secret1234567890",
                "mode": "team",
                "status": "cancelled",
                "task_plan": {"subtasks": [
                    {"id": "sub-inspect", "status": "completed"},
                    {"id": "sub-develop", "status": "pending"},
                ]},
                "changed": ["api.py"],
                "summary": "Stopped midway",
            })
            self.assertNotIn("sk-proj-secret1234567890", json.dumps(saved))
            self.assertIn("[REDACTED]", saved["task"])

            loaded = mem.load_checkpoint("task-001")
            self.assertIsNotNone(loaded)
            self.assertEqual(loaded["status"], "cancelled")
            self.assertEqual(loaded["changed"], ["api.py"])
            self.assertTrue(any(c["task_id"] == "task-001" for c in mem.list_checkpoints()))

            # Invalid task id rejected
            with self.assertRaises(ValueError):
                mem.load_checkpoint("../escape")

            # Resume through Orchestrator(mode="auto")
            mock_srv = MockLLM()
            mock_srv.queue({"text": "Resumed and finished cleanly."})
            events = []
            try:
                (Path(tmp) / "api.py").write_text("x = 1\n", encoding="utf-8")
                orch = orchestrator.Orchestrator(
                    tmp, provider="ollama", model="mock", base_url=mock_srv.base,
                    mode="auto", auto_approve=True, stream=False, memory=mem,
                    on_event=lambda k, **d: events.append((k, d)),
                )
                report = orch.run("Finish api.py cleanup", resume_task_id="task-001")
                self.assertEqual(report["status"], "completed")
                self.assertEqual(report["requested_mode"], "auto")
                self.assertEqual(report["mode"], "solo")
                self.assertTrue(any(k == "notice" and "adaptive" in d.get("message", "").lower() for k, d in events))
                self.assertIn("Resumed from interrupted task task-001", report["task"])
                # Completed task clears its own checkpoint automatically
                self.assertIsNone(mem.load_checkpoint(report["task_id"]))
            finally:
                mock_srv.close()

            self.assertTrue(mem.clear_checkpoint("task-001"))
            self.assertIsNone(mem.load_checkpoint("task-001"))


class TestV14HardwareModelSelectionAndLargeRepo(unittest.TestCase):
    def test_select_best_model_cpu_first_16gb_intel(self):
        hw = {
            "ram_total_gb": 16.0,
            "ram_available_gb": 11.5,
            "gpu": {"available": True, "vendor": "intel", "name": "Intel Iris Xe", "vram_gb": 0.0},
        }
        installed = ["qwen2.5-coder:3b", "qwen2.5-coder:7b", "qwen2.5-coder:32b"]
        simple = hardware.select_best_model_for_task("simple", installed, hw)
        self.assertEqual(simple["model"], "qwen2.5-coder:3b")

        balanced = hardware.select_best_model_for_task("moderate", installed, hw)
        self.assertIn(balanced["model"], ("qwen2.5-coder:3b", "qwen2.5-coder:7b"))
        self.assertNotEqual(balanced["model"], "qwen2.5-coder:32b")

        comp = hardware.select_best_model_for_task("complex", installed, hw)
        self.assertEqual(comp["model"], "qwen2.5-coder:7b")
        self.assertIn("confirmed dedicated GPU: no", comp["reason"])

        empty = hardware.select_best_model_for_task("simple", [], hw)
        self.assertIsNone(empty["model"])

    def test_large_repo_indexing_and_search_accuracy(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for i in range(250):
                (root / ("mod_%03d.py" % i)).write_text(
                    "def compute_metric_%d(val):\n    return val + %d\n" % (i, i),
                    encoding="utf-8",
                )
            t0 = time.perf_counter()
            idx = codebase.CodeIndex(root)
            idx.refresh()
            cold_ms = (time.perf_counter() - t0) * 1000.0
            self.assertEqual(len(idx.files), 250)
            self.assertLess(cold_ms, 5000.0)
            hits = idx.score_files("compute_metric_173", limit=3)
            self.assertTrue(hits)
            self.assertEqual(hits[0][0], "mod_173.py")


class TestV14ServerApis(unittest.TestCase):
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

    def test_symbols_grep_history_rename_checkpoints_and_recommend(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "math_util.py"
            p.write_text("def old_add(a, b):\n    return a + b\n\nval = old_add(2, 3)\n", encoding="utf-8")
            httpd, base = self._start(tmp)
            try:
                # Settings accepts auto mode
                code, body = self._post(base + "/api/settings", {"mode": "auto", "local_only": True})
                self.assertEqual(code, 200)
                self.assertEqual(body["settings"]["mode"], "auto")

                # Symbol search
                code, body = self._get(base + "/api/symbols?q=old_add")
                self.assertEqual(code, 200)
                self.assertTrue(any(s["name"] == "old_add" and s["path"] == "math_util.py" for s in body["symbols"]))

                # Project grep (redacts secrets automatically)
                (Path(tmp) / "notes.txt").write_text("token = sk-proj-supersecret123456\n", encoding="utf-8")
                code, body = self._get(base + "/api/grep?q=old_add")
                self.assertEqual(code, 200)
                self.assertGreaterEqual(len(body["hits"]), 2)
                code, body = self._get(base + "/api/grep?q=token")
                self.assertEqual(code, 200)
                self.assertNotIn("sk-proj-supersecret123456", json.dumps(body))

                # Safe refactor rename preview -> apply -> history
                code, body = self._post(base + "/api/refactor/rename", {
                    "path": "math_util.py", "old_name": "old_add", "new_name": "new_add", "apply": False,
                })
                self.assertEqual(code, 200)
                self.assertTrue(body["ok"])
                self.assertFalse(body["applied"])
                self.assertEqual(body["count"], 2)

                code, body = self._post(base + "/api/refactor/rename", {
                    "path": "math_util.py", "old_name": "old_add", "new_name": "new_add", "apply": True,
                })
                self.assertEqual(code, 200)
                self.assertTrue(body["applied"])
                self.assertIn("def new_add", p.read_text(encoding="utf-8"))

                # History sees the backup created by rename
                code, body = self._get(base + "/api/history?path=math_util.py")
                self.assertEqual(code, 200)
                self.assertTrue(body["entries"])

                # Invalid identifier rejected
                code, body = self._post(base + "/api/refactor/rename", {
                    "path": "math_util.py", "old_name": "bad name!", "new_name": "good",
                })
                self.assertEqual(code, 400)

                # Checkpoints endpoint
                code, body = self._get(base + "/api/checkpoints")
                self.assertEqual(code, 200)
                self.assertIsInstance(body["checkpoints"], list)

                # Local-only rejects public endpoint on recommend_model
                code, body = self._post(base + "/api/ollama/recommend_model", {
                    "complexity": "simple", "host": "https://public.ollama.example",
                })
                self.assertEqual(code, 400)
                self.assertIn("public", body["error"].lower())
            finally:
                httpd.shutdown()
                httpd.server_close()


if __name__ == "__main__":
    unittest.main()
