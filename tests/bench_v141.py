"""Repeatable Forge v1.4.1 benchmark suite (real execution via MockLLM + real repo indexing)."""

import json
import resource
import tempfile
import time
from pathlib import Path

import codebase
import memory
import orchestrator
from tests.mock_llm import MockLLM


def run_benchmarks():
    results = {
        "tasks": [],
        "indexing": {},
    }
    mock = MockLLM()
    try:
        # Scenario 1: Simple single-turn task completion (first-attempt success)
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "app.py").write_text("def ping():\n    return 'pong'\n", encoding="utf-8")
            mock.queue({"text": "Verified ping() returns 'pong'.", "usage": {"input": 120, "output": 24}})
            t0 = time.perf_counter()
            orch = orchestrator.Orchestrator(
                tmp, provider="ollama", model="mock", base_url=mock.base,
                mode="auto", auto_approve=True, stream=False,
            )
            rep = orch.run("Check what ping() returns")
            dt = (time.perf_counter() - t0) * 1000.0
            results["tasks"].append({
                "name": "simple_auto_solo",
                "status": rep["status"],
                "first_attempt": rep["status"] == "completed" and (rep.get("verification") or {}).get("repairs", 0) == 0,
                "repairs": (rep.get("verification") or {}).get("repairs", 0),
                "test_ok": bool((rep.get("verification") or {}).get("ok")),
                "duration_ms": round(dt, 1),
                "tokens": rep["stats"]["total_tokens"],
            })

        # Scenario 2: Bug detection & self-repair recovery on failing unit test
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
            dt = (time.perf_counter() - t0) * 1000.0
            results["tasks"].append({
                "name": "bug_detect_and_repair",
                "status": rep["status"],
                "first_attempt": False,
                "repairs": (rep.get("verification") or {}).get("repairs", 0),
                "test_ok": bool((rep.get("verification") or {}).get("ok")),
                "duration_ms": round(dt, 1),
                "tokens": rep["stats"]["total_tokens"],
            })

        # Scenario 3: Interrupted checkpoint recovery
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
            dt = (time.perf_counter() - t0) * 1000.0
            results["tasks"].append({
                "name": "checkpoint_recovery",
                "status": rep["status"],
                "first_attempt": rep["status"] == "completed",
                "repairs": (rep.get("verification") or {}).get("repairs", 0),
                "test_ok": bool((rep.get("verification") or {}).get("ok")),
                "duration_ms": round(dt, 1),
                "tokens": rep["stats"]["total_tokens"],
            })
    finally:
        mock.close()

    # Large repo indexing benchmark
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        for i in range(250):
            (root / ("mod_%03d.py" % i)).write_text(
                "def fn_%d(x):\n    return x + %d\n" % (i, i), encoding="utf-8"
            )
        t0 = time.perf_counter()
        idx = codebase.CodeIndex(root)
        idx.refresh()
        cold_ms = (time.perf_counter() - t0) * 1000.0
        t1 = time.perf_counter()
        idx.refresh()
        cached_ms = (time.perf_counter() - t1) * 1000.0
        t2 = time.perf_counter()
        hits = idx.score_files("fn_199", limit=3)
        search_ms = (time.perf_counter() - t2) * 1000.0
        results["indexing"] = {
            "files_250_cold_ms": round(cold_ms, 1),
            "files_250_cached_ms": round(cached_ms, 3),
            "files_250_search_ms": round(search_ms, 3),
            "top_hit": hits[0][0] if hits else None,
        }

    tasks = results["tasks"]
    results["summary"] = {
        "tasks_total": len(tasks),
        "completion_rate": round(sum(1 for t in tasks if t["status"] == "completed") / len(tasks), 3),
        "test_pass_rate": round(sum(1 for t in tasks if t["test_ok"]) / len(tasks), 3),
        "repair_success_rate": round(sum(1 for t in tasks if t["name"] == "bug_detect_and_repair" and t["status"] == "completed"), 3),
        "recovery_success_rate": round(sum(1 for t in tasks if t["name"] == "checkpoint_recovery" and t["status"] == "completed"), 3),
        "avg_duration_ms": round(sum(t["duration_ms"] for t in tasks) / len(tasks), 1),
        "total_tokens": sum(t["tokens"] for t in tasks),
        "peak_rss_mb": round(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024.0, 1),
    }
    return results


if __name__ == "__main__":
    print(json.dumps(run_benchmarks(), indent=2))
