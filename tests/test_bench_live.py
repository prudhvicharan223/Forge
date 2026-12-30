import contextlib
import io
import json
import unittest
from unittest import mock

from tests import bench_live


class LiveBenchmarkTests(unittest.TestCase):
    def test_cloud_provider_requires_explicit_data_sharing_opt_in(self):
        with mock.patch.object(bench_live, "run_benchmarks") as run:
            with contextlib.redirect_stderr(io.StringIO()):
                with self.assertRaises(SystemExit) as raised:
                    bench_live.main(["--provider", "openai", "--scenario", "simple-code-generation"])

        self.assertEqual(raised.exception.code, 2)
        run.assert_not_called()

    def test_cloud_selection_excludes_local_model_reliability_case(self):
        with mock.patch.object(
            bench_live,
            "run_benchmarks",
            return_value={"results": [], "summary": {}, "provider": "openai"},
        ) as run, contextlib.redirect_stdout(io.StringIO()):
            result = bench_live.main([
                "--provider", "openai", "--allow-cloud", "--allow-model-code-execution",
            ])

        self.assertEqual(result, 0)
        selected = run.call_args.args[3]
        self.assertNotIn("local-model-reliability", [item["name"] for item in selected])

    def test_model_code_execution_requires_explicit_approval(self):
        with mock.patch.object(bench_live, "run_benchmarks") as run:
            with contextlib.redirect_stderr(io.StringIO()):
                with self.assertRaises(SystemExit) as raised:
                    bench_live.main(["--scenario", "simple-code-generation"])

        self.assertEqual(raised.exception.code, 2)
        run.assert_not_called()

    def test_test_command_approval_is_scoped_and_opt_in(self):
        approve = bench_live._test_command_approver("python -m unittest", False)
        self.assertFalse(approve("Run command", "python -m unittest", False))

        approve = bench_live._test_command_approver("python -m unittest", True)
        self.assertTrue(approve("Run command", "python -m unittest", False))
        self.assertFalse(approve("Run command", "python -m unittest; rm -rf .", False))
        self.assertFalse(approve("Run command", "python -m unittest", True))

    def test_base_url_is_not_written_to_results(self):
        scenario = next(
            item for item in bench_live._scenarios()
            if item["name"] == "project-understanding"
        )
        fake_result = {
            "name": scenario["name"],
            "category": scenario["category"],
            "success": True,
            "first_attempt_success": True,
            "verification_level": "not_applicable",
            "repairs": 0,
            "duration_ms": 1.0,
            "tokens": 2,
            "process_peak_rss_mb": 10,
        }
        with mock.patch.object(bench_live, "_run_one", return_value=fake_result):
            result = bench_live.run_benchmarks(
                "ollama",
                model="test",
                base_url="https://user:secret@example.test/?token=secret",
                scenarios=[scenario],
            )

        serialized = json.dumps(result)
        self.assertNotIn("base_url", result)
        self.assertNotIn("secret", serialized)

    def test_task_success_requires_test_verification(self):
        scenario = {"verify": "tests"}
        report = {
            "status": "completed",
            "verification": {"ok": True, "verified": True, "verification_level": "syntax_only"},
        }

        self.assertFalse(bench_live._verify(scenario, report, None))

        report["verification"]["verification_level"] = "tests"
        self.assertTrue(bench_live._verify(scenario, report, None))


if __name__ == "__main__":
    unittest.main()
