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
from memory import Memory

EXIT_RX = re.compile(r"\[exit code (\d+)\]")
NON_CODE_EXTENSIONS = {
    ".adoc", ".gif", ".ico", ".jpeg", ".jpg", ".md", ".pdf", ".png",
    ".rst", ".svg", ".txt", ".webp",
}

SPECIALIST_LABELS = {
    "architect": "Architect",
    "planner": "Planner",
    "developer": "Senior Developer",
    "frontend": "Frontend Developer",
    "backend": "Backend Developer",
    "database": "Database Engineer",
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
    def _run_loop(self, role, task, total, logs, max_steps=None, tool_names=None,
                  extra_system="", context_block="", label=None):
        self.emit("agent_start", agent=role, label=label or role)
        loop = AgentLoop(
            self.tool_ctx, self.provider, self.model, role=role,
            max_steps=max_steps or self.max_steps, max_tokens=self.max_tokens,
            on_event=self.emit, stream=self.stream, extra_system=extra_system,
            tool_names=tool_names, label=label or role, cancel_event=self.cancel_event,
            provider_options=self.provider_options, base_url=self.base_url,
            local_only=self.local_only,
        )
        result = loop.run(task, context_block=context_block)
        total.merge(loop.stats)
        entry = {
            "role": role, "label": label or role, "ok": result.get("ok", False),
            "text": result.get("text", ""), "reason": result.get("reason", ""),
            "stats": result.get("stats", {}),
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
    def verify(self):
        """Compile changed files and run the detected test command."""
        issues = []
        compile_checked = []
        compile_unavailable = []
        for rel in self._changed_files():
            path = self.root / rel
            if not path.is_file() or path.suffix.lower() in NON_CODE_EXTENSIONS:
                continue
            if toolkit.language_of(rel):
                out = toolkit.compile_code(self.tool_ctx, rel)
                if out.startswith("Error:"):
                    issues.append(out)
                elif "syntax is not checked here" in out:
                    compile_unavailable.append(rel)
                else:
                    compile_checked.append(rel)
            else:
                compile_unavailable.append(rel)
        command = toolkit.detect_test_command(self.root)
        ran = False
        output = ""
        if command and not self._is_cancelled():
            output = toolkit.run_tests(self.tool_ctx)
            denied = output.startswith("Error: command was not approved")
            if not denied and not output.startswith("Error:"):
                ran = True
                code = exit_code(output)
                if code not in (0, None):
                    issues.append("Tests failed (exit code %s):\n%s" % (code, output[-3000:]))
        diagnosis = parse_failure_context(issues, root=self.root, index=self.index) if issues else None
        changed = self._changed_files()
        affected_tests = []
        if changed:
            try:
                affected_tests = list(self.index.impact_of(changed, max_depth=3).get("affected_tests") or [])[:12]
            except Exception:
                affected_tests = []
        if diagnosis is not None and affected_tests:
            extra = "Affected tests: " + ", ".join(affected_tests)
            diagnosis["affected_tests"] = affected_tests
            diagnosis["brief"] = (diagnosis.get("brief", "") + ("\n" if diagnosis.get("brief") else "") + extra).strip()
        result = {
            "ran": ran, "ok": not issues, "issues": issues, "repairs": 0,
            "command": command if ran else "", "output": output[-4000:],
            "test_found": bool(command), "changed": changed,
            "compile_checked": compile_checked,
            "compile_unavailable": compile_unavailable,
            "verification_level": (
                "tests" if ran else
                "syntax_only" if compile_checked and not compile_unavailable else
                "none" if any(Path(rel).suffix.lower() not in NON_CODE_EXTENSIONS for rel in changed) else
                "not_applicable"
            ),
            "affected_tests": affected_tests,
            "diagnosis": diagnosis,
        }
        result["verified"] = result["ok"] and result["verification_level"] != "none"
        self.emit("verify", **result)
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
            prompt_parts = [
                "The verification failed after the previous work on this task.",
                "Original task:\n%s" % task,
            ]
            if diag_brief:
                prompt_parts.append("Failure analysis:\n%s" % diag_brief)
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
            prior_attempts.append((dbg_result.get("text") or "no summary")[:240].replace("\n", " "))
            self.bus.send(
                sender="debugger", recipient="architect", kind="handoff",
                subject="Repair attempt %d completed" % attempts,
                body=(dbg_result.get("text") or "")[:600],
                files=self._changed_files(),
                severity="info", priority=7,
            )
            check = self.verify()
        if not check["ok"]:
            check["rollback"] = toolkit.rollback_changed(self.tool_ctx)
            self.emit("rollback", **check["rollback"])
        self._set_subtask(task_plan, "sub-verify", "completed" if check["verified"] else "failed")
        check["repairs"] = check.get("repairs", 0) + attempts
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
        status = "completed" if check["verified"] and developer.get("ok") else "needs_attention"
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

        status = "completed" if check["verified"] else "needs_attention"
        return self._report(task, total, logs, status, primary_summary, check,
                            plan=plan, reviews=reviews, conflicts=conflicts, task_plan=task_plan)

    def _run_reviews(self, task, plan, total, logs):
        context = self._change_context()
        base = (
            "Task:\n%s\n\nArchitect plan (short):\n%s\n\nWork summary:\n%s\n\nProject snapshot:\n%s\n\n"
            "You may use read-only tools to inspect files. Give a short list of concrete findings. "
            "If there are no real issues, say 'No issues found'."
            % (task, (plan or "")[:1500], self._developer_summary(logs), context)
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
            if check.get("compile_checked"):
                lines.append("- Syntax/build checks passed for: " + ", ".join(check["compile_checked"]))
            elif check.get("changed"):
                lines.append("- No changed files received a syntax/build check.")
            else:
                lines.append("- No changed files were available for syntax/build checks.")
            if check.get("compile_unavailable"):
                lines.append("- Syntax/build checks were unavailable for: " + ", ".join(check["compile_unavailable"]))
            if not check.get("verified"):
                lines.append("- No validation evidence was available for changed code; this task requires attention.")
            if check.get("repairs"):
                lines.append("- Auto-repair: %d repair attempt(s) before the check passed." % check["repairs"])
            if check["ran"]:
                lines.append("- Tests passed: `%s`" % check["command"])
            elif check["test_found"]:
                lines.append("- Tests were not run (not approved).")
            else:
                lines.append("- No test runner was found, so tests were not run.")
        else:
            lines.append("- Verification FAILED after %d repair attempt(s):" % self.max_repairs)
            for issue in check["issues"]:
                lines.append("```\n%s\n```" % issue[-2000:])
        if check is not None:
            rollback = check.get("rollback") or {}
            if rollback.get("restored"):
                lines.append("- Rolled back original files: " + ", ".join(rollback["restored"]))
            if rollback.get("removed"):
                lines.append("- Removed task-created files: " + ", ".join(rollback["removed"]))
            if rollback.get("skipped"):
                lines.append("- Rollback skipped files that could not be safely restored: " + ", ".join(rollback["skipped"]))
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
        except Exception:
            pass
        self.emit("task_end", task_id=task_id, report=report)
        return report
