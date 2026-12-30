"""Orchestrator: runs the autonomous single-agent or multi-agent pipeline.

- solo mode: one Senior Developer agent loop with all tools, then verification
  and root-cause Debugger self-repair if a check fails.
- team mode: Architect analyzes and plans; for complex multi-domain tasks,
  specialized agents (Database, Backend, Frontend, Tester) execute in
  dependency-ordered stages with concurrent independent work; simple tasks
  stay lean with Senior Developer only (never spawning unnecessary agents).
  All agents communicate through a structured MessageBus with conflict
  detection. Verification + Debugger repair run, followed by parallel Code
  Reviewer, Security Engineer, and Performance Optimizer reviews.
"""

import os
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import providers
import tools as toolkit
from agent_comm import (
    MessageBus, analyze_task, choose_execution_mode, parse_failure_context, replan_after_failure,
)
from codebase import CodeIndex
from engine import READ_ONLY_TOOL_NAMES, AgentLoop, Stats
from execution_engine import ExecutionEngine
from memory import Memory
from model_router import route_for_agent
from review_engine import format_findings, review_changes, summarize_findings

EXIT_RX = re.compile(r"\[exit code (\d+)\]")

SPECIALIST_LABELS = {
    "architect": "Architect",
    "planner": "Planner",
    "developer": "Senior Developer",
    "frontend": "Frontend Developer",
    "backend": "Backend Developer",
    "database": "Database Engineer",
    "devops": "DevOps Engineer",
    "debugger": "Debugger",
    "security": "Security",
    "optimizer": "Optimizer",
    "reviewer": "Code Reviewer",
    "tester": "Testing Agent",
}


def exit_code(output):
    match = EXIT_RX.search(output or "")
    return int(match.group(1)) if match else None


class Orchestrator:
    def __init__(self, root=".", provider="auto", model=None, mode="solo", approver=None,
                 auto_approve=False, max_steps=25, max_repairs=2, on_event=None,
                 max_tokens=4096, stream=True, memory=None, index=None, cancel_event=None,
                 base_url=None, provider_options=None, local_only=None, max_parallel=None):
        self.root = Path(root).resolve()
        self.memory = memory or Memory(self.root)
        settings = self.memory.settings
        self.local_only = bool(settings.get("local_only", False)) if local_only is None else bool(local_only)
        self.provider = providers.resolve_provider(provider, local_only=self.local_only)
        self.model = model or providers.default_model(self.provider)
        self.base_url = base_url or (settings.get("ollama_host") or None if self.provider == "ollama" else None)
        self.provider_options = dict(provider_options or {})
        if self.provider == "ollama":
            self.provider_options.setdefault("temperature", settings.get("ollama_temperature", 0.2))
            self.provider_options.setdefault("top_p", settings.get("ollama_top_p", 0.9))
            self.provider_options.setdefault("num_ctx", settings.get("ollama_num_ctx", 0))
            self.provider_options.setdefault("timeout", settings.get("ollama_timeout", 600))
            self.provider_options.setdefault("keep_alive", settings.get("ollama_keep_alive", "5m"))
            self.provider_options.setdefault("tool_mode", settings.get("ollama_tool_mode", "auto"))
            if max_tokens == 4096 and settings.get("ollama_max_tokens"):
                max_tokens = int(settings.get("ollama_max_tokens") or 4096)
        self.execution = "local" if providers.is_local_provider(self.provider, self.base_url) else "cloud"
        if max_parallel is not None:
            self.max_parallel = max(1, min(6, int(max_parallel)))
        elif self.provider == "ollama":
            self.max_parallel = max(1, min(4, int(settings.get("ollama_parallel") or 1)))
        else:
            self.max_parallel = 3
        self.mode = mode
        self.max_steps = max_steps
        self.max_repairs = max_repairs
        self.max_tokens = max_tokens
        self.stream = stream
        self.approver = approver
        self.on_event = on_event or (lambda kind, **data: None)
        self.index = index or CodeIndex(self.root)
        self.cancel_event = cancel_event or threading.Event()
        self.bus = MessageBus(on_message=lambda msg: self.emit("agent_message", message=msg))
        self.tool_ctx = toolkit.ToolContext(
            self.root, approver=self._approve, auto_approve=auto_approve,
            index=self.index, memory=self.memory, on_event=self._tool_event,
        )
        # v1.5 execution/verification engine shares the same tool context,
        # approvals, index, and memory as the agent loops.
        self.execution_engine = ExecutionEngine(
            self.root, ctx=self.tool_ctx, memory=self.memory, index=self.index,
            on_event=self.emit,
        )
        self._route_cache = {}
        self._active_analysis = None
        self._last_static_findings = []
        self._log_lock = threading.Lock()

    def cancel(self):
        """Request graceful cancellation of the active task."""
        self.cancel_event.set()

    def _is_cancelled(self):
        return self.cancel_event.is_set()

    # ---------- events ----------
    def emit(self, kind, **data):
        try:
            self.on_event(kind, **data)
        except Exception:
            pass

    def _set_subtask(self, task_plan, subtask_id, status, note=""):
        if not task_plan:
            return
        with self._log_lock:
            for item in task_plan.get("subtasks") or []:
                if item.get("id") == subtask_id:
                    item["status"] = status
                    if note:
                        item["note"] = str(note)[:200]
                    break
        self.emit("subtask_update", subtask_id=subtask_id, status=status, note=str(note)[:200])
        tid = getattr(self, "_active_task_id", None)
        if tid:
            try:
                self.memory.save_checkpoint(tid, {
                    "task": getattr(self, "_active_task_text", ""),
                    "mode": self.mode,
                    "status": "running",
                    "task_plan": task_plan,
                    "changed": self._changed_files(),
                })
            except Exception:
                pass

    def _relevant_context(self, task, max_chars=2400):
        try:
            return self.index.relevant_context(task, limit=6, max_chars=max_chars)
        except Exception:
            return ""

    def _tool_event(self, kind, **data):
        if kind == "approval_request":
            self.emit(kind, **data)

    def _approve(self, action, detail, destructive):
        if self._is_cancelled():
            return False
        return bool(self.approver(action, detail, destructive)) if self.approver else False

    # ---------- helpers ----------
    def _route_for_role(self, role, task_hint=""):
        cache = getattr(self, "_route_cache", None)
        if cache is None:
            cache = self._route_cache = {}
        if role in cache:
            return cache[role]
        route = {
            "provider": self.provider, "model": self.model, "base_url": self.base_url,
            "fallback_chain": [], "complexity": "", "reason": "orchestrator default route",
        }
        try:
            routed = route_for_agent(
                role, provider=self.provider, model=self.model, base_url=self.base_url,
                local_only=self.local_only,
                task=task_hint or getattr(self, "_active_task_text", ""),
                analysis=getattr(self, "_active_analysis", None),
                settings=self.memory.settings,
            )
            if routed:
                route = routed
        except Exception:
            pass
        # Never silently fail over to a different provider family when the
        # user explicitly selected a provider (unless they configured an
        # explicit fallback or per-role model in settings).
        settings = self.memory.settings or {}
        explicit_fallback = bool(settings.get("fallback_provider"))
        role_models = settings.get("role_models")
        if isinstance(role_models, str) and role_models.strip().startswith("{"):
            try:
                import json as _json
                parsed = _json.loads(role_models)
                role_models = parsed if isinstance(parsed, dict) else {}
            except Exception:
                role_models = {}
        elif not isinstance(role_models, dict):
            role_models = {}
        requested = str(getattr(self, "requested_provider", "") or "").lower()
        if (not self.local_only and requested not in ("", "auto") and not explicit_fallback
                and not (isinstance(role_models, dict) and role in role_models)):
            route["fallback_chain"] = [
                r for r in (route.get("fallback_chain") or [])
                if r.get("provider") == route.get("provider")
            ][:3]
        if self.local_only:
            route["fallback_chain"] = [
                r for r in (route.get("fallback_chain") or []) if r.get("provider") == "ollama"
            ][:3]
        cache[role] = route
        return route

    def _run_loop(self, role, task, total, logs, max_steps=None, tool_names=None,
                  extra_system="", context_block=None, label=None):
        route = self._route_for_role(role, task_hint=task)
        self.emit("agent_start", agent=role, label=label or role,
                  provider=route.get("provider"), model=route.get("model"),
                  complexity=route.get("complexity", ""))
        self.emit("model_route", agent=role, label=label or role,
                  provider=route.get("provider"), model=route.get("model"),
                  base_url=route.get("base_url"),
                  fallback_chain=route.get("fallback_chain") or [],
                  complexity=route.get("complexity", ""), reason=route.get("reason", ""))
        loop = AgentLoop(
            self.tool_ctx, route.get("provider") or self.provider,
            route.get("model") or self.model, role=role,
            max_steps=max_steps or self.max_steps, max_tokens=self.max_tokens,
            on_event=self.emit, stream=self.stream, extra_system=extra_system,
            tool_names=tool_names, label=label or role, cancel_event=self.cancel_event,
            provider_options=self.provider_options,
            base_url=route.get("base_url") if route.get("provider") == "ollama" else self.base_url,
            local_only=self.local_only,
            fallback_chain=route.get("fallback_chain") or [],
        )
        result = loop.run(task, context_block=context_block)
        total.merge(loop.stats)
        entry = {
            "role": role, "label": label or role, "ok": result.get("ok", False),
            "text": result.get("text", ""), "reason": result.get("reason", ""),
            "stats": result.get("stats", {}),
            "provider": getattr(loop, "used_provider", route.get("provider") or self.provider),
            "model": getattr(loop, "used_model", route.get("model") or self.model),
            "model_route": result.get("model_route") or route,
        }
        with self._log_lock:
            logs.append(entry)
        self.emit("agent_end", agent=role, label=label or role, ok=entry["ok"],
                  text=entry["text"], reason=entry["reason"], stats=entry["stats"])
        return result

    def _changed_files(self):
        with self.tool_ctx._lock:
            return sorted(self.tool_ctx.changed)

    def _change_context(self, max_chars=6000):
        changed = self._changed_files()
        if not changed:
            return "No files were changed."
        parts = ["Changed files: " + ", ".join(changed)]
        # Include change impact analysis from the dependency graph.
        try:
            impact = self.index.impact_of(changed, max_depth=3)
            if impact.get("direct"):
                parts.append("Direct dependents: " + ", ".join(impact["direct"][:10]))
            if impact.get("affected_tests"):
                parts.append("Affected tests: " + ", ".join(impact["affected_tests"][:10]))
        except Exception:
            pass
        # Include a compact diff when git is available.
        try:
            out, code = toolkit._git(self.tool_ctx, ["diff", "--stat"])
            if code == 0 and out.strip() and "(no output)" not in out:
                parts.append(out[:1500])
        except Exception:
            pass
        budget = max_chars
        for rel in changed:
            path = self.root / rel
            if not path.is_file():
                continue
            try:
                text = path.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            snippet = text[: min(2000, max(300, budget // max(1, len(changed))))]
            parts.append("--- %s ---\n%s" % (rel, snippet))
            budget -= len(snippet)
        return "\n".join(parts)

    # ---------- verification & advanced debugging ----------
    def _supervisor_evaluate(self, execution, findings):
        """Deterministic supervisor verdict over execution evidence + review."""
        summary = summarize_findings(findings or [])
        by_severity = summary.get("by_severity") or {}
        reasons = []
        executed = bool(execution.get("executed"))
        if not execution.get("passed", True):
            reasons.append("Execution verification failed (compile/build/tests).")
        if by_severity.get("critical"):
            reasons.append("%d critical static-review finding(s) must be fixed before delivery." % by_severity["critical"])
        if by_severity.get("high"):
            reasons.append("%d high-severity static-review finding(s) require attention." % by_severity["high"])
        if not executed:
            reasons.append("No executable verification ran (no compile/build/tests evidence).")
        if by_severity.get("medium"):
            reasons.append("%d medium-severity finding(s) recorded for review." % by_severity["medium"])
        if not execution.get("passed", True) or by_severity.get("critical") or by_severity.get("high"):
            status = "fail"
        elif not executed or by_severity.get("medium") or by_severity.get("low"):
            status = "warn"
        else:
            status = "pass"
        if status == "pass" and not reasons:
            reasons.append("Execution evidence passed and no blocking static findings were detected.")
        return {
            "status": status,
            "passed": status == "pass",
            "blocking": status == "fail",
            "executed": executed,
            "reasons": reasons,
            "findings_summary": summary,
            "verification": {
                "passed": bool(execution.get("passed", True)),
                "status": execution.get("status", ""),
                "failed_steps": list(execution.get("failed_steps") or []),
            },
        }

    def verify(self):
        """Verify changed files with the v1.5 execution engine + static review.

        Compatibility: the returned dict keeps the v1.4 keys (`ran`, `ok`,
        `issues`, `repairs`, `command`, `output`, `test_found`, `changed`,
        `affected_tests`, `diagnosis`) and adds structured v1.5 evidence
        (`steps`, `executed`, `passed`, `static_review`, `supervisor`, ...).
        """
        changed = self._changed_files()
        affected_tests = []
        if changed:
            try:
                affected_tests = list(self.index.impact_of(changed, max_depth=3).get("affected_tests") or [])[:12]
            except Exception:
                affected_tests = []

        execution = {"passed": True, "status": "passed", "executed": False, "steps": [],
                     "failed_steps": [], "output": "", "diagnoses": []}
        if not self._is_cancelled():
            try:
                execution = self.execution_engine.verify(
                    changed=changed, test_files=affected_tests,
                    run_build_if_available=True, run_smoke=False,
                )
            except Exception as exc:
                execution = {"passed": False, "status": "error", "executed": False, "steps": [],
                             "failed_steps": ["execution_engine"], "output": str(exc), "diagnoses": []}

        steps = list(execution.get("steps") or [])
        issues = []
        ran = False
        command = ""
        test_command_detected = toolkit.detect_test_command(self.root)
        for step in steps:
            kind = step.get("kind") or "step"
            status = step.get("status") or ""
            step_output = str(step.get("output") or "")
            if kind == "compile":
                for item in step.get("results") or []:
                    if not item.get("passed"):
                        issues.append("%s: %s" % (item.get("file", "compile"), str(item.get("output") or "")[-2000:]))
                continue
            if kind in ("tests", "targeted_tests"):
                if step.get("command"):
                    command = step["command"]
                if status == "denied":
                    continue
                if status not in ("skipped", ""):
                    ran = True
                if status in ("failed", "error", "timeout"):
                    issues.append("Tests failed (exit code %s):\n%s" % (step.get("exit_code"), step_output[-3000:]))
                continue
            if status in ("failed", "error", "timeout"):
                issues.append("%s failed (exit code %s):\n%s" % (kind, step.get("exit_code"), step_output[-3000:]))

        findings = []
        if changed and not self._is_cancelled():
            try:
                findings = review_changes(self.root, changed, index=self.index)
            except Exception:
                findings = []
        self._last_static_findings = findings
        summary = summarize_findings(findings)
        by_severity = summary.get("by_severity") or {}
        for finding in findings:
            if finding.get("severity") in ("critical", "high"):
                issues.append("Static review [%s/%s] %s:%s %s" % (
                    finding.get("severity"), finding.get("category"), finding.get("file"),
                    finding.get("line"), finding.get("message"),
                ))

        supervisor = self._supervisor_evaluate(execution, findings)
        ok = bool(execution.get("passed", True)) and not by_severity.get("critical") and not by_severity.get("high")
        if supervisor.get("status") == "fail":
            ok = False
        diagnosis = parse_failure_context(issues, root=self.root, index=self.index) if issues else None
        if diagnosis is not None and affected_tests:
            diagnosis["affected_tests"] = affected_tests
            extra = "Affected tests: " + ", ".join(affected_tests)
            diagnosis["brief"] = (diagnosis.get("brief", "") + ("\n" if diagnosis.get("brief") else "") + extra).strip()
        if diagnosis is not None:
            diagnosis["engine"] = list(execution.get("diagnoses") or [])
            if execution.get("diagnoses"):
                diagnosis["category"] = execution["diagnoses"][0].get("category", "")
        build_command = ""
        for step in steps:
            if step.get("kind") == "build" and step.get("command"):
                build_command = step["command"]
        output = str(execution.get("output") or "")
        result = {
            "ran": ran, "ok": ok, "passed": ok, "issues": issues, "repairs": 0,
            "command": command if ran else "", "output": output[-4000:],
            "full_output": output,
            "test_found": bool(test_command_detected or affected_tests or command),
            "test_command": command or test_command_detected,
            "build_command": build_command,
            "changed": changed,
            "affected_tests": affected_tests,
            "diagnosis": diagnosis,
            "steps": steps,
            "executed": bool(execution.get("executed")),
            "status": execution.get("status", "passed" if ok else "failed"),
            "static_review": findings,
            "findings": findings,
            "review_summary": summary,
            "supervisor": supervisor,
            "failure_history": self.execution_engine.failure_history(limit=5),
        }
        self.emit("verify", **result)
        self.emit("static_review", findings=findings, summary=summary)
        self.emit("supervisor", supervisor=supervisor)
        return result

    def _verify_repair(self, task, total, logs, task_plan=None):
        self._set_subtask(task_plan, "sub-verify", "running")
        check = self.verify()
        attempts = 0
        prior_attempts = []
        while not check["ok"] and attempts < self.max_repairs and not self._is_cancelled():
            attempts += 1
            problem = "\n\n".join(check["issues"])[:6000]
            diag = check.get("diagnosis") or parse_failure_context(check["issues"], root=self.root, index=self.index)
            diag_brief = diag.get("brief", "")
            # v1.5 deterministic repair plan: root-cause category, strategy,
            # and fixes that must not be repeated.
            try:
                repair_plan = self.execution_engine.plan_repair(
                    problem, changed=self._changed_files(),
                    max_attempts=max(1, self.max_repairs),
                    command=check.get("command") or check.get("test_command") or "",
                )
            except Exception:
                repair_plan = {}
            strategy_text = repair_plan.get("strategy", "") if isinstance(repair_plan, dict) else ""
            if task_plan is not None:
                updated = replan_after_failure(task_plan, "sub-verify", diag_brief or problem[:100], attempt=attempts)
                task_plan.clear()
                task_plan.update(updated)
                self.emit("plan", text="", task_plan=task_plan)
            self._set_subtask(task_plan, "sub-repair-%d" % attempts, "running")
            self.bus.send(
                sender="verifier", recipient="debugger", kind="diagnostic",
                subject="Verification failure (attempt %d)" % attempts,
                body=diag_brief or problem[:400],
                files=diag.get("primary_files", []),
                severity="high", priority=9,
            )
            self.emit("phase", name="repair", attempt=attempts)
            self.emit("repair_plan", attempt=attempts, plan=repair_plan)
            # Snapshot the pre-repair state so an ineffective final repair can
            # be rolled back without losing the pre-repair work.
            pre_repair_snapshot = {}
            try:
                pre_repair_snapshot = self.execution_engine.snapshot_content(self._changed_files())
            except Exception:
                pre_repair_snapshot = {}
            prompt_parts = [
                "The verification failed after the previous work on this task.",
                "Original task:\n%s" % task,
            ]
            if diag_brief:
                prompt_parts.append("Failure analysis:\n%s" % diag_brief)
            if strategy_text:
                prompt_parts.append("Repair strategy:\n%s" % strategy_text)
            if prior_attempts:
                prompt_parts.append(
                    "Previous repair attempt(s) did not fully resolve the failure:\n%s\n"
                    "Do NOT repeat the same unsuccessful approach."
                    % "\n".join("- Attempt %d: %s" % (i + 1, s) for i, s in enumerate(prior_attempts))
                )
            prompt_parts.append("Failure output:\n%s" % problem)
            prompt_parts.append(
                "Identify the true root cause, inspect related files and dependencies, "
                "apply the smallest targeted fix, and re-run the check to prove there are no regressions."
            )
            dbg_result = self._run_loop(
                "debugger",
                "\n\n".join(prompt_parts),
                total, logs, label="debugger #%d" % attempts,
            )
            self._set_subtask(task_plan, "sub-repair-%d" % attempts, "completed" if dbg_result.get("ok") else "failed")
            fix_summary = (dbg_result.get("text") or "no summary")[:240].replace("\n", " ")
            prior_attempts.append(fix_summary)
            try:
                self.execution_engine.record_repair_attempt(
                    {"kind": "verification",
                     "target": check.get("command") or (diag.get("primary_files") or ["verification"])[0],
                     "excerpt": problem},
                    fix_description=fix_summary,
                    outcome="debugger ok=%s" % dbg_result.get("ok", False),
                )
            except Exception:
                pass
            self.bus.send(
                sender="debugger", recipient="architect", kind="handoff",
                subject="Repair attempt %d completed" % attempts,
                body=(dbg_result.get("text") or "")[:600],
                files=self._changed_files(),
                severity="info", priority=7,
            )
            check = self.verify()
            if not check["ok"] and attempts >= self.max_repairs and self.max_repairs > 0 and pre_repair_snapshot:
                try:
                    rollback = self.execution_engine.restore_content(pre_repair_snapshot)
                except Exception as exc:
                    rollback = {"passed": False, "results": [], "error": str(exc)}
                check["rollback"] = rollback
                check["rolled_back"] = bool(rollback.get("passed"))
                self.emit("rollback", rollback=rollback, attempt=attempts)
        self._set_subtask(task_plan, "sub-verify", "completed" if check["ok"] else "failed")
        check["repairs"] = check.get("repairs", 0) + attempts
        check["repair_attempts"] = list(prior_attempts)
        return check

    # ---------- solo ----------
    def _run_solo(self, task, total, logs):
        task_plan = analyze_task(task, index=self.index, mode="solo")
        self.emit("plan", text="", task_plan=task_plan)
        self._set_subtask(task_plan, "sub-develop", "running")
        ctx_block = self._relevant_context(task)
        developer = self._run_loop("developer", task, total, logs, context_block=ctx_block)
        self._set_subtask(task_plan, "sub-develop", "completed" if developer.get("ok") else "failed", developer.get("reason", ""))
        if not developer.get("ok"):
            reason = developer.get("reason", "")
            if reason == "provider_error":
                return self._report(task, total, logs, "failed",
                                    "The model call failed: %s" % developer.get("text", ""), None,
                                    task_plan=task_plan)
            if reason == "cancelled":
                return self._report(task, total, logs, "cancelled", "Task cancelled by user.", None,
                                    task_plan=task_plan)
            if reason == "step_limit":
                note = "Stopped at the step limit. Some work may be incomplete."
            else:
                note = ""
        else:
            note = ""
        self.emit("phase", name="verify")
        check = self._verify_repair(task, total, logs, task_plan=task_plan)
        if self._is_cancelled():
            return self._report(task, total, logs, "cancelled", "Task cancelled by user.", check,
                                task_plan=task_plan)
        status = "completed" if check["ok"] and developer.get("ok") else "needs_attention"
        summary = developer.get("text", "")
        if note:
            summary = (summary + "\n\n" + note).strip()
        return self._report(task, total, logs, status, summary, check, task_plan=task_plan)

    def tool_ctx_changelog(self, logs):
        """Short pseudo-conversation for memory (role texts only)."""
        return [{"role": "user", "content": "[task logs]"}] + [
            {"role": "assistant", "content": "[%s] %s" % (e["label"], (e["text"] or "")[:1500])}
            for e in logs
        ]

    # ---------- team ----------
    def _run_team(self, task, total, logs):
        task_plan = analyze_task(task, index=self.index, mode="team")
        ctx_block = self._relevant_context(task)
        self.emit("phase", name="architect")
        self._set_subtask(task_plan, "sub-inspect", "running")
        plan_result = self._run_loop(
            "architect", task + "\n\nInspect the project and write the implementation plan.",
            total, logs, max_steps=min(6, self.max_steps), tool_names=READ_ONLY_TOOL_NAMES,
            context_block=ctx_block,
        )
        plan = plan_result.get("text", "")
        self._set_subtask(task_plan, "sub-inspect", "completed" if plan_result.get("ok") else "failed")
        if not plan_result.get("ok") and plan_result.get("reason") == "provider_error":
            return self._report(task, total, logs, "failed", "The model call failed: %s" % plan, None,
                                task_plan=task_plan)
        if plan_result.get("reason") == "cancelled" or self._is_cancelled():
            return self._report(task, total, logs, "cancelled", "Task cancelled by user.", None,
                                plan=plan, task_plan=task_plan)
        self.bus.send(
            sender="architect", recipient="all", kind="plan",
            subject="Implementation plan (%s task)" % task_plan["complexity"],
            body=plan[:1500],
            priority=10,
        )
        self.emit("plan", text=plan, task_plan=task_plan)

        # Simple/focused tasks: lean Senior Developer only (never spawn unnecessary agents).
        # Complex multi-domain tasks: run Planner + dependency-ordered specialist stages.
        stages = task_plan.get("stages") or []
        if not stages:
            self.emit("phase", name="develop")
            self._set_subtask(task_plan, "sub-develop", "running")
            dev_prompt = task
            if plan:
                dev_prompt = "Task:\n%s\n\nImplementation plan from the Architect:\n%s\n\nImplement the task now." % (
                    task, plan[:8000],
                )
            developer = self._run_loop("developer", dev_prompt, total, logs, label="developer",
                                       context_block=ctx_block)
            self._set_subtask(task_plan, "sub-develop", "completed" if developer.get("ok") else "failed")
            if developer.get("reason") == "provider_error":
                return self._report(task, total, logs, "failed",
                                    "The model call failed: %s" % developer.get("text", ""), None,
                                    plan=plan, task_plan=task_plan)
            if developer.get("reason") == "cancelled" or self._is_cancelled():
                return self._report(task, total, logs, "cancelled", "Task cancelled by user.", None,
                                    plan=plan, task_plan=task_plan)
            self.bus.send(
                sender="developer", recipient="all", kind="handoff",
                subject="Implementation complete",
                body=(developer.get("text") or "")[:800],
                files=self._changed_files(),
                priority=8,
            )
            primary_summary = developer.get("text", "") or plan
        else:
            # Explicit Planner decomposition pass for multi-domain tasks
            self.emit("phase", name="plan")
            self._set_subtask(task_plan, "sub-plan", "running")
            planner_res = self._run_loop(
                "planner",
                "Task:\n%s\n\nArchitect plan:\n%s\n\nSpecialist stages: %s\n\n"
                "Break this into concrete subtasks with clear non-overlapping file ownership." % (
                    task, (plan or "")[:4000], stages,
                ),
                total, logs, max_steps=min(4, self.max_steps), tool_names=READ_ONLY_TOOL_NAMES,
                label="Planner",
            )
            self._set_subtask(task_plan, "sub-plan", "completed" if planner_res.get("ok") else "failed")
            if planner_res.get("text"):
                self.bus.send(
                    sender="planner", recipient="all", kind="plan",
                    subject="Subtask schedule & file ownership",
                    body=planner_res["text"][:1200],
                    priority=9,
                )
            stage_summaries = []
            for idx, stage in enumerate(stages, 1):
                if self._is_cancelled():
                    return self._report(task, total, logs, "cancelled", "Task cancelled by user.", None,
                                        plan=plan, task_plan=task_plan)
                stage_name = "develop" if idx == 1 else ("stage-%d" % idx)
                self.emit("phase", name=stage_name, roles=stage)

                def run_specialist(role):
                    sid = "sub-%s-%d" % (role, idx)
                    self._set_subtask(task_plan, sid, "running")
                    team_ctx = self.bus.context_for(role, max_chars=1800)
                    sp_prompt = (
                        "Task:\n%s\n\nArchitect plan:\n%s\n\n"
                        "%s"
                        "Focus on your specialization (%s). Do not duplicate work assigned to other agents. "
                        "Finish with a concise handoff summary naming the files you created or changed."
                        % (
                            task, (plan or "")[:6000],
                            (team_ctx + "\n\n") if team_ctx else "",
                            SPECIALIST_LABELS.get(role, role),
                        )
                    )
                    before_files = set(self._changed_files())
                    res = self._run_loop(role, sp_prompt, total, logs,
                                         label=SPECIALIST_LABELS.get(role, role))
                    own_files = sorted(set(self._changed_files()) - before_files)
                    _granted, denied = self.bus.acquire_files(role, own_files)
                    if denied:
                        for d in denied:
                            self.bus.send(
                                sender="orchestrator", recipient=role, kind="conflict",
                                subject="Concurrent file ownership notice: %s" % d["file"],
                                body="%s is currently owned by %s" % (d["file"], d["owner"]),
                                files=[d["file"]], severity="medium", priority=9,
                            )
                    self.bus.release_files(role)
                    self._set_subtask(task_plan, sid, "completed" if res.get("ok") else "failed")
                    self.bus.send(
                        sender=role, recipient="all", kind="handoff",
                        subject="%s handoff" % SPECIALIST_LABELS.get(role, role),
                        body=(res.get("text") or "")[:800],
                        files=own_files,
                        priority=7,
                    )
                    return role, res

                if len(stage) > 1 and self.max_parallel > 1:
                    with ThreadPoolExecutor(max_workers=min(self.max_parallel, len(stage)), thread_name_prefix="spec") as pool:
                        outcomes = list(pool.map(run_specialist, stage))
                else:
                    outcomes = [run_specialist(r) for r in stage]

                for role, res in outcomes:
                    if res.get("reason") == "provider_error":
                        return self._report(task, total, logs, "failed",
                                            "The model call failed in %s: %s" % (role, res.get("text", "")),
                                            None, plan=plan, task_plan=task_plan)
                    if res.get("text"):
                        stage_summaries.append("### %s\n%s" % (SPECIALIST_LABELS.get(role, role), res["text"][:1000]))
            primary_summary = "\n\n".join(stage_summaries) or plan

        self.emit("phase", name="verify")
        check = self._verify_repair(task, total, logs, task_plan=task_plan)
        if self._is_cancelled():
            return self._report(task, total, logs, "cancelled", "Task cancelled by user.", check,
                                plan=plan, task_plan=task_plan)

        self.emit("phase", name="review")
        self._set_subtask(task_plan, "sub-review", "running")
        reviews = self._run_reviews(task, plan, total, logs)
        self._set_subtask(task_plan, "sub-review", "completed")
        conflicts = self.bus.detect_conflicts()
        if conflicts:
            self.emit("conflicts", conflicts=conflicts)
            for c in conflicts:
                self.bus.send(
                    sender="architect", recipient="all", kind="conflict",
                    subject="Conflict detected on %s" % c["file"],
                    body=c["reason"], files=[c["file"]], severity="medium", priority=9,
                )

        status = "completed" if check["ok"] else "needs_attention"
        return self._report(task, total, logs, status, primary_summary, check,
                            plan=plan, reviews=reviews, conflicts=conflicts, task_plan=task_plan)

    def _run_reviews(self, task, plan, total, logs):
        context = self._change_context()
        static_text = ""
        if getattr(self, "_last_static_findings", None):
            static_text = "\n\nDeterministic static review findings (evidence-based; severity-rated):\n%s" % format_findings(self._last_static_findings)
        base = (
            "Task:\n%s\n\nArchitect plan (short):\n%s\n\nWork summary:\n%s\n\nProject snapshot:\n%s%s\n\n"
            "You may use read-only tools to inspect files. Give a short list of concrete findings. "
            "If there are no real issues, say 'No issues found'."
            % (task, (plan or "")[:1500], self._developer_summary(logs), context, static_text)
        )
        roles = [("reviewer", "Code Reviewer"), ("security", "Security"), ("optimizer", "Optimizer")]
        results = []

        def run_one(item):
            role, label = item
            outcome = self._run_loop(role, base, total, logs, max_steps=min(8, self.max_steps),
                                     tool_names=READ_ONLY_TOOL_NAMES, label=label)
            text = outcome.get("text", "")
            severity = "info" if "no issues found" in text.lower() else "medium"
            self.bus.send(
                sender=role, recipient="architect", kind="finding",
                subject="%s review" % label, body=text[:1200],
                severity=severity, priority=6,
            )
            return outcome

        if self.max_parallel > 1:
            with ThreadPoolExecutor(max_workers=min(self.max_parallel, len(roles)), thread_name_prefix="review") as pool:
                outcomes = list(pool.map(run_one, roles))
        else:
            outcomes = [run_one(item) for item in roles]
        for (role, label), outcome in zip(roles, outcomes):
            results.append({
                "agent": role, "label": label, "text": outcome.get("text", ""),
                "ok": outcome.get("ok", False),
            })
        return results

    def _developer_summary(self, logs):
        for e in reversed(logs):
            if e["role"] in ("developer", "backend", "frontend", "database", "tester"):
                return (e["text"] or "")[:3000]
        return ""

    # ---------- report ----------
    def _report(self, task, total, logs, status, summary, check, plan=None,
                reviews=None, conflicts=None, task_plan=None):
        changed = self._changed_files()
        conflicts = conflicts or []
        lines = ["# Task report", "", "**Status:** %s" % status, "", "## Task", task, "",
                 "## Summary", summary or "(no summary from the agent)", ""]
        if plan:
            lines += ["## Plan", plan[:6000], ""]
        if task_plan and task_plan.get("specialists"):
            lines += ["## Team schedule",
                      "- Complexity: %s" % task_plan.get("complexity", "moderate"),
                      "- Domains: %s" % (", ".join(task_plan.get("domains") or []) or "general"),
                      "- Specialists: %s" % ", ".join(task_plan["specialists"]), ""]
        lines += ["## Changed files", "\n".join("- " + f for f in changed) if changed else "- (none)", ""]
        lines.append("## Verification")
        if check is None:
            lines.append("- Not run.")
        elif check["ok"]:
            lines.append("- Syntax check passed for changed files.")
            if check.get("repairs"):
                lines.append("- Auto-repair: %d repair attempt(s) before the check passed." % check["repairs"])
            if check["ran"]:
                lines.append("- Tests passed: `%s`" % check["command"])
            elif check["test_found"]:
                lines.append("- Tests were not run (not approved).")
            else:
                lines.append("- No test runner was found, so tests were not run.")
            if check.get("build_command"):
                lines.append("- Build passed: `%s`" % check["build_command"])
            if check.get("affected_tests"):
                lines.append("- Affected tests considered: %s" % ", ".join(check["affected_tests"][:8]))
        else:
            lines.append("- Verification FAILED after %d repair attempt(s):" % self.max_repairs)
            for issue in check["issues"]:
                lines.append("```\n%s\n```" % issue[-2000:])
            if check.get("rolled_back"):
                lines.append("- The final ineffective repair patch was rolled back to the pre-repair state.")
        supervisor = (check or {}).get("supervisor") if check else None
        if supervisor:
            lines.append("- Supervisor: %s (%s)" % (
                supervisor.get("status", ""), "; ".join(supervisor.get("reasons") or [])[:400],
            ))
        lines.append("")
        findings = (check or {}).get("findings") or (check or {}).get("static_review") or []
        if findings:
            lines.append("## Static review (deterministic)")
            for finding in findings[:20]:
                lines.append("- [%s/%s] %s:%s %s" % (
                    finding.get("severity"), finding.get("category"), finding.get("file"),
                    finding.get("line"), finding.get("message"),
                ))
                if finding.get("suggestion"):
                    lines.append("  Fix: %s" % finding["suggestion"])
            lines.append("")
        if reviews:
            lines.append("## Reviews")
            for review in reviews:
                lines.append("### %s" % review["label"])
                lines.append((review["text"] or "(no findings)")[:3000])
                lines.append("")
        if conflicts:
            lines.append("## Detected conflicts")
            for c in conflicts:
                lines.append("- **%s**: %s" % (c["file"], c["reason"]))
            lines.append("")
        lines += ["## Execution log", "| Agent | Status | Step count | Summary |", "|---|---|---|---|"]
        for e in logs:
            short = (e["text"] or "").replace("\n", " ").replace("|", "/")[:140]
            lines.append("| %s | %s | %s | %s |" % (
                e["label"], "ok" if e["ok"] else e["reason"] or "stopped",
                e["stats"].get("steps", 0), short,
            ))
        stats = total.snapshot()
        lines += [
            "", "## Usage and performance",
            "- Steps: %d, model calls: %d, tool calls: %d, tool errors: %d" % (
                stats["steps"], stats["llm_calls"], stats["tool_calls"], stats["errors"]),
            "- Tokens: %d in, %d out (%d total)" % (
                stats["input_tokens"], stats["output_tokens"], stats["total_tokens"]),
            "- Latency: %.2fs total (model %.2fs, tools %.2fs)" % (
                stats["latency_ms"] / 1000.0, stats["llm_ms"] / 1000.0, stats["tool_ms"] / 1000.0),
            "- Peak memory (RSS): %.1f MB" % stats["max_rss_mb"],
        ]
        if stats.get("dedup_hits"):
            lines.append("- Read deduplication hits: %d (%.1f KB saved)" % (
                stats["dedup_hits"], stats.get("dedup_bytes_saved", 0) / 1024.0))
        return {
            "status": status, "summary": summary or "", "report": "\n".join(lines),
            "changed": changed, "verification": check, "stats": stats,
            "logs": logs, "plan": plan or "", "reviews": reviews or [],
            "conflicts": conflicts, "messages": self.bus.all_messages(),
            "task_plan": task_plan or {}, "tool_stats": self.tool_ctx.tool_stats(),
            "provider": self.provider, "model": self.model, "mode": self.mode,
            "execution": self.execution, "local_only": self.local_only,
            "static_review": findings,
            "supervisor": (check or {}).get("supervisor") if check else {},
            "model_routes": dict(getattr(self, "_route_cache", {}) or {}),
        }

    # ---------- entry ----------
    def run(self, task, mode=None, resume_task_id=None):
        task_id = time.strftime("%Y%m%d-%H%M%S") + "-" + os.urandom(3).hex()
        requested_mode = mode or self.mode
        if requested_mode == "auto":
            chosen, reason = choose_execution_mode(task, index=self.index)
            self.mode = chosen
            self.emit("notice", message="Adaptive routing: %s" % reason)
        elif mode:
            self.mode = mode
        if resume_task_id:
            prev = self.memory.load_checkpoint(resume_task_id)
            if prev and prev.get("task"):
                done_ids = [
                    s.get("id") for s in ((prev.get("task_plan") or {}).get("subtasks") or [])
                    if s.get("status") == "completed"
                ]
                task = (
                    "%s\n\n[Resumed from interrupted task %s. Previously completed subtasks: %s. "
                    "Previously modified files: %s. Continue from where it stopped without redoing completed work.]"
                    % (
                        task, resume_task_id,
                        ", ".join(done_ids) or "none",
                        ", ".join(prev.get("changed") or []) or "none",
                    )
                )
        self._active_task_id = task_id
        self._active_task_text = task
        self._active_analysis = None
        self._route_cache = {}
        self._last_static_findings = []
        self.cancel_event.clear()
        self.emit("task_start", task_id=task_id, task=task, mode=self.mode,
                  requested_mode=requested_mode, provider=self.provider, model=self.model,
                  execution=self.execution, local_only=self.local_only)
        with self.tool_ctx._lock:
            self.tool_ctx.changed.clear()
        total = Stats()
        logs = []
        try:
            self.index.refresh()
            if self.mode == "team":
                report = self._run_team(task, total, logs)
            else:
                report = self._run_solo(task, total, logs)
        except Exception as exc:
            total.errors += 1
            report = self._report(task, total, logs, "failed", "Orchestrator error: %s" % exc, None)
        report["task_id"] = task_id
        report["mode"] = self.mode
        report["requested_mode"] = requested_mode
        report["task"] = task
        try:
            if report.get("status") == "completed":
                self.memory.clear_checkpoint(task_id)
            else:
                self.memory.save_checkpoint(task_id, {
                    "task": task, "mode": self.mode, "status": report.get("status"),
                    "task_plan": report.get("task_plan") or {},
                    "changed": report.get("changed") or [],
                    "summary": report.get("summary") or "",
                })
        except Exception:
            pass
        try:
            self.memory.add_task(
                task_id, task, report["status"], report["summary"],
                report["stats"], [e["label"] for e in logs],
                changed=report["changed"], mode=self.mode,
            )
            self.memory.save_conversation(task_id, self.tool_ctx_changelog(logs))
            if report.get("status") != "completed":
                check = report.get("verification") or {}
                issues = check.get("issues") or []
                if issues:
                    attempts_text = "; ".join(check.get("repair_attempts") or [])[:500]
                    self.execution_engine.record_failure(
                        "task", task_id, "\n".join(issues)[:4000],
                        attempted_fix=attempts_text,
                        context=("task: %s" % task)[:500],
                    )
        except Exception:
            pass
        self.emit("task_end", task_id=task_id, report=report)
        return report
