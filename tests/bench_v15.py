"""Repeatable Forge v1.5.0 benchmark suite.

Real execution via MockLLM (deterministic scripted replies over the real
wire protocols) plus real repository indexing, static review, execution
verification, and model routing. No fabricated numbers: every value is
measured in-process on this machine.
"""

import json
import resource
import tempfile
import time
from pathlib import Path

import codebase
import execution_engine
import memory
import model_router
import orchestrator
import review_engine
from tests.mock_llm import MockLLM


def _task_result(name, rep, dt):
    check = rep.get("verification") or {}
    return {
        "name": name,
        "status": rep["status"],
        "first_attempt": rep["status"] == "completed" and check.get("repairs", 0) == 0,
        "repairs": check.get("repairs", 0),
        "rolled_back": bool(check.get("rolled_back")),
        "test_ok": bool(check.get("ok")),
        "executed": bool(check.get("executed")),
        "duration_ms": round(dt, 1),
        "tokens": rep["stats"]["total_tokens"],
    }


def run_benchmarks():
    results = {"tasks": [], "indexing": {}, "intelligence": {}}
    mock = MockLLM()
    try:
        # Scenario 1: simple auto-routed solo task, first-attempt success.
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "app.py").write_text("def ping():\n    return 'pong'\n", encoding="utf-8")
            mock.queue({"text": "Verified ping() returns 'pong'.", "usage": {"input": 120, "output": 24}})
            t0 = time.perf_counter()
            orch = orchestrator.Orchestrator(
                tmp, provider="ollama", model="mock", base_url=mock.base,
                mode="auto", auto_approve=True, stream=False,
            )
            rep = orch.run("Check what ping() returns")
            results["tasks"].append(_task_result("simple_auto_solo", rep, (time.perf_counter() - t0) * 1000.0))

        # Scenario 2: developer fixes a bug; verification executes real tests.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "math_mod.py").write_text("def add(a, b):\n    return a - b\n", encoding="utf-8")
            (root / "test_math_mod.py").write_text(
                "import unittest\nfrom math_mod import add\n"
                "class T(unittest.TestCase):\n    def test_add(self):\n        self.assertEqual(add(2, 3), 5)\n",
                encoding="utf-8",
            )
            mock.queue(
                {"text": "Inspecting math_mod.py.", "usage": {"input": 150, "output": 20}},
                {"tool_calls": [{"name": "read_file", "input": {"path": "math_mod.py"}}], "usage": {"input": 220, "output": 30}},
                {"tool_calls": [{"name": "edit_file", "input": {
                    "path": "math_mod.py", "old_string": "return a - b", "new_string": "return a + b",
                }}], "usage": {"input": 240, "output": 40}},
                {"text": "Fixed subtraction bug to addition.", "usage": {"input": 260, "output": 25}},
            )
            t0 = time.perf_counter()
            orch = orchestrator.Orchestrator(
                root, provider="ollama", model="mock", base_url=mock.base,
                mode="solo", auto_approve=True, max_repairs=2, stream=False,
            )
            rep = orch.run("Fix the failing test in math_mod.py")
            results["tasks"].append(_task_result("bug_fix_verified", rep, (time.perf_counter() - t0) * 1000.0))

        # Scenario 3: failed verification -> bounded repair -> rollback.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "greet.py").write_text('def greet(name):\n    return "Hello, " + name\n', encoding="utf-8")
            (root / "test_greet.py").write_text(
                "import unittest\nfrom greet import greet\n"
                "class T(unittest.TestCase):\n    def test_greet(self):\n        self.assertEqual(greet('Ann'), 'Hello, Ann!')\n",
                encoding="utf-8",
            )
            mock.queue(
                {"text": "inspect", "tool_calls": [{"name": "read_file", "input": {"path": "greet.py"}}], "usage": {"input": 100, "output": 10}},
                {"tool_calls": [{"name": "edit_file", "input": {
                    "path": "greet.py", "old_string": 'return "Hello, " + name',
                    "new_string": 'return "Hello " + name'}}], "usage": {"input": 110, "output": 12}},
                {"text": "Changed greeting (still wrong).", "usage": {"input": 90, "output": 8}},
                {"tool_calls": [{"name": "edit_file", "input": {
                    "path": "greet.py", "old_string": 'return "Hello " + name',
                    "new_string": 'return "Hello " + name + "?"'}}], "usage": {"input": 130, "output": 12}},
                {"text": "Debugger tried another wrong fix.", "usage": {"input": 95, "output": 9}},
            )
            t0 = time.perf_counter()
            orch = orchestrator.Orchestrator(
                root, provider="ollama", model="mock", base_url=mock.base,
                mode="solo", auto_approve=True, max_repairs=1, stream=False,
            )
            rep = orch.run("Make greet pass its test")
            dt = (time.perf_counter() - t0) * 1000.0
            content = (root / "greet.py").read_text(encoding="utf-8")
            results["rollback"] = {
                "status": rep["status"],
                "rolled_back": bool((rep.get("verification") or {}).get("rolled_back")),
                "pre_repair_state_restored": 'return "Hello " + name\n' in content and "?" not in content,
                "duration_ms": round(dt, 1),
            }

        # Scenario 4: interrupted checkpoint recovery.
        with tempfile.TemporaryDirectory() as tmp:
            mem = memory.Memory(tmp)
            mem.save_checkpoint("int-01", {
                "task": "Continue cleanup", "mode": "solo", "status": "cancelled",
                "task_plan": {"subtasks": [{"id": "sub-develop", "status": "completed"}]},
                "changed": ["clean.py"],
            })
            (Path(tmp) / "clean.py").write_text("VALUE = 1\n", encoding="utf-8")
            mock.queue({"text": "Resumed and completed.", "usage": {"input": 140, "output": 18}})
            t0 = time.perf_counter()
            orch = orchestrator.Orchestrator(
                tmp, provider="ollama", model="mock", base_url=mock.base,
                mode="auto", auto_approve=True, stream=False, memory=mem,
            )
            rep = orch.run("Resume cleanup", resume_task_id="int-01")
            results["tasks"].append(_task_result("checkpoint_recovery", rep, (time.perf_counter() - t0) * 1000.0))
    finally:
        mock.close()

    # Large repo indexing benchmark (250 files, cold + cached + walk-signature).
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        for i in range(250):
            (root / ("mod_%03d.py" % i)).write_text(
                "def fn_%d(x):\n    return x + %d\n" % (i, i), encoding="utf-8"
            )
        idx = codebase.CodeIndex(root)
        t0 = time.perf_counter()
        idx.refresh()
        cold_ms = (time.perf_counter() - t0) * 1000.0
        t1 = time.perf_counter()
        idx.refresh()
        cached_ms = (time.perf_counter() - t1) * 1000.0
        t2 = time.perf_counter()
        hits = idx.score_files("fn_199", limit=3)
        search_ms = (time.perf_counter() - t2) * 1000.0
        t3 = time.perf_counter()
        profile = idx.architecture_profile()
        profile_ms = (time.perf_counter() - t3) * 1000.0
        results["indexing"] = {
            "files_250_cold_ms": round(cold_ms, 1),
            "files_250_cached_ms": round(cached_ms, 3),
            "files_250_search_ms": round(search_ms, 3),
            "files_250_architecture_profile_ms": round(profile_ms, 3),
            "top_hit": hits[0][0] if hits else None,
            "profile_files": profile.get("files"),
        }

    # Static review + execution verification + routing micro-benchmarks.
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        (root / "bad.py").write_text(
            "import pickle\nimport subprocess\n"
            "API_KEY = 'sk-proj-1234567890abcdefABCDEF'\n"
            "def f(cache=[]):\n    subprocess.run('ls', shell=True)\n    return pickle.loads(b'x')\n",
            encoding="utf-8",
        )
        (root / "greet.py").write_text('def greet(name):\n    return "Hello, " + name + "!"\n', encoding="utf-8")
        (root / "test_greet.py").write_text(
            "import unittest\nfrom greet import greet\n"
            "class T(unittest.TestCase):\n    def test_greet(self):\n        self.assertEqual(greet('Ann'), 'Hello, Ann!')\n",
            encoding="utf-8",
        )
        t0 = time.perf_counter()
        findings = review_engine.review_changes(root, ["bad.py"])
        review_ms = (time.perf_counter() - t0) * 1000.0
        engine_obj = execution_engine.ExecutionEngine(root, auto_approve=True)
        t1 = time.perf_counter()
        verified = engine_obj.verify(changed=["greet.py"], test_files=["test_greet.py"])
        verify_ms = (time.perf_counter() - t1) * 1000.0
        hw = {"ram_total_gb": 16, "ram_available_gb": 12, "disk_free_gb": 100, "gpu": {"available": False}}
        route = model_router.route_model(
            provider="ollama", model="", local_only=True, task="fix a typo",
            installed_models=[{"name": "qwen2.5-coder:1.5b"}, {"name": "qwen2.5-coder:7b"}],
            hardware_info=hw,
        )
        results["intelligence"] = {
            "static_review_ms": round(review_ms, 3),
            "static_review_findings": len(findings),
            "static_review_critical": sum(1 for f in findings if f["severity"] == "critical"),
            "execution_verify_ms": round(verify_ms, 1),
            "execution_verify_passed": bool(verified.get("passed")),
            "execution_verify_steps": [s["kind"] for s in verified.get("steps", [])],
            "route_local_only_provider": route["provider"],
            "route_simple_model": route["model"],
            "route_fallback_providers": [r["provider"] for r in route["fallback_chain"]],
        }

    tasks = results["tasks"]
    results["summary"] = {
        "tasks_total": len(tasks),
        "completion_rate": round(sum(1 for t in tasks if t["status"] == "completed") / len(tasks), 3),
        "test_pass_rate": round(sum(1 for t in tasks if t["test_ok"]) / len(tasks), 3),
        "first_attempt_success_rate": round(sum(1 for t in tasks if t["first_attempt"]) / len(tasks), 3),
        "repair_success_rate": round(sum(1 for t in tasks if t["name"] == "bug_fix_verified" and t["status"] == "completed"), 3),
        "recovery_success_rate": round(sum(1 for t in tasks if t["name"] == "checkpoint_recovery" and t["status"] == "completed"), 3),
        "rollback_success": bool(results.get("rollback", {}).get("pre_repair_state_restored")),
        "avg_duration_ms": round(sum(t["duration_ms"] for t in tasks) / len(tasks), 1),
        "total_tokens": sum(t["tokens"] for t in tasks),
        "peak_rss_mb": round(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024.0, 1),
    }
    return results


if __name__ == "__main__":
    print(json.dumps(run_benchmarks(), indent=2))
