"""Tests for Forge v1.4.1 bug fixes and reliability upgrades."""

import json
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path

import hardware
import orchestrator
import server
from tests.mock_llm import MockLLM


class TestV141ReliabilityFixes(unittest.TestCase):
    def test_select_best_model_filters_embedding_models(self):
        hw = {
            "ram_total_gb": 16.0, "ram_available_gb": 11.0,
            "gpu": {"available": True, "vendor": "intel", "name": "Intel Iris Xe", "vram_gb": 0.0},
        }
        only_embed = hardware.select_best_model_for_task(
            "simple", ["nomic-embed-text:latest", "bge-large", "all-minilm"], hw
        )
        self.assertIsNone(only_embed["model"])
        self.assertIn("no suitable", only_embed["reason"].lower())

        mixed = hardware.select_best_model_for_task(
            "simple", ["nomic-embed-text:latest", "qwen2.5-coder:3b", "qwen2.5-coder:7b"], hw
        )
        self.assertEqual(mixed["model"], "qwen2.5-coder:3b")

    def test_symbol_search_ranks_exact_match_before_truncation(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            # Create 45 substring matches alphabetically BEFORE the exact match in z_tail.py
            for i in range(45):
                (root / ("a_%02d.py" % i)).write_text(
                    "def my_target_helper_%d():\n    return %d\n" % (i, i), encoding="utf-8"
                )
            (root / "z_tail.py").write_text("def target():\n    return 42\n", encoding="utf-8")
            app = server.App(root)
            hits = app.search_symbols("target", limit=10)
            self.assertEqual(hits[0]["name"], "target")
            self.assertEqual(hits[0]["path"], "z_tail.py")

    def test_grep_skips_binary_and_rename_rejects_binary(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "blob.bin").write_bytes(b"foo\x00bar\x00needle\x00")
            (root / "real.py").write_text("needle = 1\n", encoding="utf-8")
            app = server.App(root)
            hits = app.project_grep("needle")
            self.assertEqual([h["path"] for h in hits], ["real.py"])
            with self.assertRaises(ValueError):
                app.refactor_rename("blob.bin", "needle", "other", apply_change=False)

    def test_checkpoint_delete_endpoint_persists_dismissal(self):
        with tempfile.TemporaryDirectory() as tmp:
            httpd = server.make_server(tmp, host="127.0.0.1", port=0)
            port = httpd.server_address[1]
            t = threading.Thread(target=httpd.serve_forever, daemon=True)
            t.start()
            base = "http://127.0.0.1:%d" % port
            try:
                httpd.app.memory.save_checkpoint("ckpt-99", {
                    "task": "Old interrupted task", "mode": "solo", "status": "cancelled",
                })
                req = urllib.request.Request(
                    base + "/api/checkpoints/delete",
                    data=json.dumps({"task_id": "ckpt-99"}).encode("utf-8"),
                    headers={"content-type": "application/json"}, method="POST",
                )
                with urllib.request.urlopen(req, timeout=5) as r:
                    body = json.load(r)
                self.assertTrue(body["ok"])
                self.assertTrue(body["deleted"])
                self.assertIsNone(httpd.app.memory.load_checkpoint("ckpt-99"))

                bad = urllib.request.Request(
                    base + "/api/checkpoints/delete",
                    data=json.dumps({"task_id": "../evil"}).encode("utf-8"),
                    headers={"content-type": "application/json"}, method="POST",
                )
                with self.assertRaises(urllib.error.HTTPError) as ctx:
                    urllib.request.urlopen(bad, timeout=5)
                self.assertEqual(ctx.exception.code, 400)
            finally:
                httpd.shutdown()
                httpd.server_close()

    def test_verify_attaches_affected_tests_and_specialist_tracks_own_files(self):
        mock_srv = MockLLM()
        try:
            with tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                (root / "calc.py").write_text("def add(a, b):\n    return a - b\n", encoding="utf-8")
                (root / "test_calc.py").write_text(
                    "import unittest\nfrom calc import add\n"
                    "class T(unittest.TestCase):\n    def test_add(self):\n        self.assertEqual(add(2, 3), 5)\n",
                    encoding="utf-8",
                )
                orch = orchestrator.Orchestrator(
                    root, provider="ollama", model="mock", base_url=mock_srv.base,
                    mode="solo", auto_approve=True, stream=False,
                )
                orch.index.refresh()
                with orch.tool_ctx._lock:
                    orch.tool_ctx.changed.add("calc.py")
                check = orch.verify()
                self.assertFalse(check["ok"])
                self.assertIn("test_calc.py", check.get("affected_tests") or [])
                self.assertIn("test_calc.py", (check.get("diagnosis") or {}).get("brief", ""))
        finally:
            mock_srv.close()

    def test_verify_report_does_not_claim_checks_that_did_not_run(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "README.md").write_text("Documentation only.\n", encoding="utf-8")
            orch = orchestrator.Orchestrator(
                root, provider="ollama", model="mock",
                base_url="http://127.0.0.1:11434", mode="solo", stream=False,
            )
            orch.tool_ctx.changed.add("README.md")

            check = orch.verify()
            report = orch._report(
                "Review documentation", orchestrator.Stats(), [], "completed",
                "Updated documentation.", check,
            )

            self.assertTrue(check["ok"])
            self.assertEqual(check["verification_level"], "not_applicable")
            self.assertTrue(check["verified"])
            self.assertEqual(check["compile_unavailable"], [])
            self.assertIn("No changed files received a syntax/build check.", report["report"])
            self.assertIn("No test runner was found", report["report"])
            self.assertNotIn("Syntax check passed for changed files", report["report"])

            (root / "index.html").write_text("<html><body></body></html>\n", encoding="utf-8")
            orch.tool_ctx.changed.add("index.html")
            unverified = orch.verify()
            self.assertEqual(unverified["verification_level"], "none")
            self.assertFalse(unverified["verified"])

            (root / "module.py").write_text("VALUE = 1\n", encoding="utf-8")
            orch.tool_ctx.changed.add("module.py")
            syntax_check = orch.verify()
            self.assertEqual(syntax_check["verification_level"], "none")
            self.assertEqual(syntax_check["compile_checked"], ["module.py"])
            self.assertFalse(syntax_check["verified"])

    def test_failed_verification_rolls_back_tracked_file_changes(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            original = root / "module.py"
            original.write_text("VALUE = 1\n", encoding="utf-8")
            orch = orchestrator.Orchestrator(
                root, provider="ollama", model="mock",
                base_url="http://127.0.0.1:11434", mode="solo", stream=False,
            )
            orch.tool_ctx.read_files.add("module.py")
            self.assertIn("Replaced", orchestrator.toolkit.edit_file(
                orch.tool_ctx, "module.py", "VALUE = 1", "VALUE = 2"
            ))
            self.assertIn("Wrote", orchestrator.toolkit.write_file(
                orch.tool_ctx, "new_module.py", "VALUE = 3\n"
            ))

            rollback = orchestrator.toolkit.rollback_changed(orch.tool_ctx)

            self.assertEqual(original.read_text(encoding="utf-8"), "VALUE = 1\n")
            self.assertFalse((root / "new_module.py").exists())
            self.assertCountEqual(rollback["restored"], ["module.py"])
            self.assertCountEqual(rollback["removed"], ["new_module.py"])


if __name__ == "__main__":
    unittest.main()
