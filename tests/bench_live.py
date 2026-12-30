"""Opt-in engineering benchmarks against a configured live model provider."""

import argparse
import json
import sys
import tempfile
import time
from pathlib import Path

import memory
import orchestrator
import providers
import tools


def _test_result(report):
    verification = report.get("verification") or {}
    return (
        report.get("status") == "completed"
        and verification.get("verified")
        and verification.get("verification_level") == "tests"
        and verification.get("ok")
    )


def _answer(report):
    parts = [report.get("summary", ""), report.get("report", "")]
    parts.extend(entry.get("text", "") for entry in report.get("logs", []))
    return "\n".join(parts).lower()


def _scenarios():
    return [
        {
            "name": "simple-code-generation",
            "category": "generation",
            "files": {
                "test_slug.py": (
                    "import unittest\nfrom slug import slugify\n\n"
                    "class SlugTests(unittest.TestCase):\n"
                    "    def test_normalizes_words(self):\n"
                    "        self.assertEqual(slugify('Hello, Forge World!'), 'hello-forge-world')\n"
                ),
            },
            "task": "Implement slugify in slug.py so the existing unit test passes. "
                    "Normalize case, remove punctuation, and join words with one hyphen. "
                    "Run the tests before finishing.",
            "verify": "tests",
        },
        {
            "name": "multi-file-modification",
            "category": "multi_file",
            "files": {
                "pricing.py": "def total(items):\n    return sum(items)\n",
                "invoice.py": (
                    "from pricing import total\n\n"
                    "def format_total(items):\n"
                    "    return '$%.2f' % total(items)\n"
                ),
                "test_invoice.py": (
                    "import unittest\nfrom invoice import format_total\n\n"
                    "class InvoiceTests(unittest.TestCase):\n"
                    "    def test_discount_is_applied(self):\n"
                    "        self.assertEqual(format_total([10, 20], discount=0.25), '$22.50')\n"
                ),
            },
            "task": "Add an optional discount=0 parameter to total and format_total. "
                    "Apply the discount once to the sum, preserve current behavior by default, "
                    "and make all tests pass.",
            "verify": "tests",
        },
        {
            "name": "application-generation",
            "category": "generation",
            "files": {},
            "task": "Build a small in-memory todo-list Python application in todo.py. "
                    "Provide add_item(items, text), complete_item(items, index), and "
                    "list_items(items), with clear validation for empty text and invalid indexes. "
                    "Create unit tests for normal and invalid inputs and run them.",
            "verify": "tests",
            "require_test_file": True,
        },
        {
            "name": "project-understanding",
            "category": "understanding",
            "files": {
                "entry.py": "from text_ops import normalize\n\ndef main(value):\n    return normalize(value)\n",
                "text_ops.py": "def normalize(value):\n    return value.strip().lower()\n",
            },
            "task": "Without changing files, explain the execution flow from entry.py and "
                    "identify the function that normalizes the input.",
            "verify": "answer_all",
            "expected": ["entry.py", "main", "normalize"],
        },
        {
            "name": "bug-diagnosis",
            "category": "diagnosis",
            "files": {
                "search.py": (
                    "def find_last(items, target):\n"
                    "    for index in range(0, len(items) - 1):\n"
                    "        if items[index] == target:\n"
                    "            return index\n"
                    "    return -1\n"
                ),
            },
            "task": "Diagnose, but do not modify, why find_last([1, 2, 3], 3) returns -1. "
                    "Explain the exact boundary condition involved.",
            "verify": "answer_any",
            "expected": ["range", "exclusive", "last element"],
        },
        {
            "name": "automated-repair",
            "category": "repair",
            "files": {
                "calculator.py": "def add(left, right):\n    return left - right\n",
                "test_calculator.py": (
                    "import unittest\nfrom calculator import add\n\n"
                    "class CalculatorTests(unittest.TestCase):\n"
                    "    def test_add(self):\n"
                    "        self.assertEqual(add(4, 7), 11)\n"
                ),
            },
            "task": "Find and fix the bug in calculator.add. Do not change the test. "
                    "Run the failing test and verify the repair.",
            "verify": "tests",
        },
        {
            "name": "test-generation",
            "category": "testing",
            "files": {
                "numbers.py": (
                    "def clamp(value, lower, upper):\n"
                    "    if lower > upper:\n"
                    "        raise ValueError('lower must not exceed upper')\n"
                    "    return max(lower, min(value, upper))\n"
                ),
            },
            "task": "Create focused unittest coverage for numbers.clamp, including boundary "
                    "values and the invalid lower/upper relationship. Run the tests.",
            "verify": "tests",
            "require_test_file": True,
        },
        {
            "name": "failed-build-recovery",
            "category": "repair",
            "files": {
                "formatter.py": "def format_name(name:\n    return name.strip().title()\n",
                "test_formatter.py": (
                    "import unittest\nfrom formatter import format_name\n\n"
                    "class FormatterTests(unittest.TestCase):\n"
                    "    def test_format_name(self):\n"
                    "        self.assertEqual(format_name('  ada lovelace '), 'Ada Lovelace')\n"
                ),
            },
            "task": "The project has a syntax/build failure. Diagnose and fix formatter.py "
                    "without changing its test, then run the test suite.",
            "verify": "tests",
        },
        {
            "name": "multi-agent-coordination",
            "category": "coordination",
            "mode": "team",
            "files": {
                "service.py": (
                    "def create_user(name, email):\n"
                    "    return {'name': name, 'email': email}\n"
                ),
                "ui.py": "def user_label(user):\n    return user['name']\n",
                "test_user.py": (
                    "import unittest\nfrom service import create_user\nfrom ui import user_label\n\n"
                    "class UserTests(unittest.TestCase):\n"
                    "    def test_invalid_email_is_rejected(self):\n"
                    "        with self.assertRaises(ValueError):\n"
                    "            create_user('Ada', 'not-an-email')\n\n"
                    "    def test_user_label(self):\n"
                    "        self.assertEqual(user_label({'name': 'Ada'}), 'Ada')\n"
                ),
            },
            "task": "Coordinate a small backend/frontend change: validate that create_user "
                    "receives a non-empty name and an email containing one @ with text on both "
                    "sides, and keep user_label compatible. Do not change tests; run them.",
            "verify": "tests",
        },
        {
            "name": "large-repository-analysis",
            "category": "large_repo",
            "generate_large_repo": True,
            "task": "Without changing files, find the module defining target_173 and state "
                    "the result of target_173(10).",
            "verify": "answer_all",
            "expected": ["module_173.py", "183"],
        },
        {
            "name": "local-model-reliability",
            "category": "local_reliability",
            "files": {
                "entry.py": "from text_ops import normalize\n\ndef main(value):\n    return normalize(value)\n",
                "text_ops.py": "def normalize(value):\n    return value.strip().lower()\n",
            },
            "task": "Without changing files, state the result of main('  FORGE  ') and name "
                    "the function that normalizes the input.",
            "verify": "answer_all",
            "expected": ["forge", "normalize"],
            "repeat": 3,
            "local_only": True,
        },
        {
            "name": "interrupted-task-recovery",
            "category": "recovery",
            "files": {
                "calculator.py": "def add(left, right):\n    return left - right\n",
                "test_calculator.py": (
                    "import unittest\nfrom calculator import add\n\n"
                    "class CalculatorTests(unittest.TestCase):\n"
                    "    def test_add(self):\n"
                    "        self.assertEqual(add(2, 8), 10)\n"
                ),
            },
            "checkpoint": {
                "task": "Fix calculator.add so test_calculator.py passes.",
                "mode": "solo",
                "status": "cancelled",
                "task_plan": {"subtasks": []},
                "changed": [],
            },
            "task": "Continue the interrupted repair and verify calculator.add.",
            "verify": "tests",
            "resume_task_id": "bench-interrupted",
        },
    ]


def _prepare(root, scenario, task_memory):
    for relative, content in scenario.get("files", {}).items():
        path = root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    if scenario.get("generate_large_repo"):
        for index in range(250):
            name = "module_%03d.py" % index
            function = "target_173" if index == 173 else "helper_%03d" % index
            (root / name).write_text(
                "def %s(value):\n    return value + %d\n" % (function, index),
                encoding="utf-8",
            )
    if scenario.get("checkpoint"):
        task_memory.save_checkpoint(scenario["resume_task_id"], scenario["checkpoint"])


def _verify(scenario, report, root):
    check = scenario["verify"]
    if check == "tests":
        if scenario.get("require_test_file"):
            if not list(root.glob("test_*.py")):
                return False
        return bool(_test_result(report))
    if report.get("status") != "completed":
        return False
    answer = _answer(report)
    expected = [word.lower() for word in scenario["expected"]]
    if check == "answer_any":
        return any(word in answer for word in expected)
    return all(word in answer for word in expected)


def _test_command_approver(safe_test_command, allow_model_code_execution):
    def approve(action, detail, destructive):
        return (
            allow_model_code_execution
            and not destructive
            and action == "Run command"
            and bool(safe_test_command)
            and detail == safe_test_command
        )
    return approve


def _run_one(scenario, provider, model, base_url, local_only, allow_model_code_execution):
    with tempfile.TemporaryDirectory(prefix="forge-bench-") as tmp:
        root = Path(tmp)
        task_memory = memory.Memory(root)
        _prepare(root, scenario, task_memory)
        safe_test_command = tools.detect_test_command(root)
        started = time.perf_counter()

        agent = orchestrator.Orchestrator(
            root,
            provider=provider,
            model=model,
            base_url=base_url,
            mode=scenario.get("mode", "solo"),
            auto_approve=False,
            approver=_test_command_approver(safe_test_command, allow_model_code_execution),
            max_steps=25,
            max_repairs=2,
            stream=False,
            memory=task_memory,
            local_only=local_only,
        )
        report = agent.run(
            scenario["task"],
            resume_task_id=scenario.get("resume_task_id"),
        )
        duration_ms = (time.perf_counter() - started) * 1000
        stats = report.get("stats") or {}
        success = bool(_verify(scenario, report, root))
        repairs = (report.get("verification") or {}).get("repairs", 0)
        return {
            "name": scenario["name"],
            "category": scenario["category"],
            "mode": report.get("mode"),
            "status": report.get("status"),
            "success": success,
            "first_attempt_success": success and repairs == 0,
            "verification_level": (report.get("verification") or {}).get("verification_level"),
            "repairs": repairs,
            "duration_ms": round(duration_ms, 1),
            "tokens": stats.get("total_tokens", 0),
            "process_peak_rss_mb": stats.get("max_rss_mb"),
        }


def run_benchmarks(provider, model=None, base_url=None, scenarios=None,
                   allow_model_code_execution=False):
    selected = scenarios or _scenarios()
    results = []
    for scenario in selected:
        repetitions = scenario.get("repeat", 1)
        for repetition in range(repetitions):
            result = _run_one(
                scenario,
                provider,
                model,
                base_url,
                local_only=scenario.get("local_only", provider == "ollama"),
                allow_model_code_execution=allow_model_code_execution,
            )
            if repetitions > 1:
                result["repetition"] = repetition + 1
            results.append(result)
    successful = [result for result in results if result["success"]]
    test_categories = {"generation", "multi_file", "repair", "testing", "coordination", "recovery"}
    test_results = [result for result in results if result["category"] in test_categories]
    repair_results = [result for result in results if result["category"] == "repair"]
    recovery_results = [result for result in results if result["category"] == "recovery"]
    local_results = [result for result in results if result["category"] == "local_reliability"]
    rss = [
        result["process_peak_rss_mb"] for result in results
        if result["process_peak_rss_mb"] is not None
    ]
    return {
        "benchmark_kind": "live_provider",
        "provider": provider,
        "model": model,
        "model_code_execution_opt_in": bool(allow_model_code_execution),
        "baseline_note": (
            "tests/bench_v141.py uses MockLLM and is not directly comparable to live-model results."
        ),
        "results": results,
        "summary": {
            "tasks": len(results),
            "success_rate": round(len(successful) / len(results), 3) if results else 0,
            "first_attempt_success_rate": round(
                sum(result["first_attempt_success"] for result in results) / len(results), 3
            ) if results else 0,
            "test_pass_rate": round(
                sum(result["success"] for result in test_results) / len(test_results), 3
            ) if test_results else None,
            "repair_success_rate": round(
                sum(result["success"] for result in repair_results) / len(repair_results), 3
            ) if repair_results else None,
            "recovery_success_rate": round(
                sum(result["success"] for result in recovery_results) / len(recovery_results), 3
            ) if recovery_results else None,
            "local_model_reliability": round(
                sum(result["success"] for result in local_results) / len(local_results), 3
            ) if local_results else None,
            "total_duration_ms": round(sum(result["duration_ms"] for result in results), 1),
            "total_tokens": sum(result["tokens"] for result in results),
            "peak_rss_mb": max(rss) if rss else None,
        },
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--provider", choices=providers.PROVIDERS, default="ollama")
    parser.add_argument("--model", default=None)
    parser.add_argument("--base-url", default=None)
    parser.add_argument("--allow-cloud", action="store_true",
                        help="Explicitly allow sending benchmark source to a cloud provider.")
    parser.add_argument("--allow-model-code-execution", action="store_true",
                        help="Explicitly allow running model-authored code in temporary benchmark projects.")
    parser.add_argument("--output", default="-", help="JSON output path (default: stdout).")
    parser.add_argument("--scenario", action="append", choices=[item["name"] for item in _scenarios()],
                        help="Run selected scenario(s); repeat this option to select multiple.")
    args = parser.parse_args(argv)
    if args.provider != "ollama" and not args.allow_cloud:
        parser.error("cloud providers require --allow-cloud because benchmark source is sent to the model")
    selected = _scenarios()
    if args.scenario:
        selected = [item for item in selected if item["name"] in set(args.scenario)]
    if args.provider != "ollama":
        if args.scenario and "local-model-reliability" in args.scenario:
            parser.error("local-model-reliability requires the Ollama provider")
        selected = [item for item in selected if not item.get("local_only")]
    test_categories = {"generation", "multi_file", "repair", "testing", "coordination", "recovery"}
    if (not args.allow_model_code_execution
            and any(item["category"] in test_categories for item in selected)):
        parser.error("selected scenarios execute model-authored code; pass --allow-model-code-execution to approve")
    result = run_benchmarks(
        args.provider, args.model, args.base_url, selected,
        allow_model_code_execution=args.allow_model_code_execution,
    )
    output = json.dumps(result, indent=2)
    if args.output == "-":
        print(output)
    else:
        Path(args.output).write_text(output + "\n", encoding="utf-8")
    return 0 if all(item["success"] for item in result["results"]) else 1


if __name__ == "__main__":
    sys.exit(main())
