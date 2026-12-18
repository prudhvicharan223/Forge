"""Orchestrator: runs the agent pipeline.

- solo mode: one Developer agent loop with all tools, then verification and
  self-repair if a check fails.
- team mode: Architect plans, Developer builds, tests run, Debugger repairs
  failures, then Reviewer, Security and Optimizer agents review in parallel.
  A final report is assembled from real results.
"""

import os
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import providers
import tools as toolkit
from codebase import CodeIndex
from engine import READ_ONLY_TOOL_NAMES, AgentLoop, Stats
from memory import Memory

EXIT_RX = re.compile(r"\[exit code (\d+)\]")


def exit_code(output):
    match = EXIT_RX.search(output or "")
    return int(match.group(1)) if match else None


class Orchestrator:
    def __init__(self, root=".", provider="auto", model=None, mode="solo", approver=None,
                 auto_approve=False, max_steps=25, max_repairs=2, on_event=None,
                 max_tokens=4096, stream=True, memory=None, index=None):
        self.root = Path(root).resolve()
        self.provider = providers.resolve_provider(provider)
        self.model = model or providers.default_model(self.provider)
        self.mode = mode
        self.max_steps = max_steps
        self.max_repairs = max_repairs
        self.max_tokens = max_tokens
        self.stream = stream
        self.approver = approver
        self.on_event = on_event or (lambda kind, **data: None)
        self.memory = memory or Memory(self.root)
        self.index = index or CodeIndex(self.root)
        self.tool_ctx = toolkit.ToolContext(
            self.root, approver=self._approve, auto_approve=auto_approve,
            index=self.index, memory=self.memory, on_event=self._tool_event,
        )
        self._log_lock = threading.Lock()

    # ---------- events ----------
    def emit(self, kind, **data):
        try:
            self.on_event(kind, **data)
        except Exception:
            pass

    def _tool_event(self, kind, **data):
        if kind == "approval_request":
            self.emit(kind, **data)

    def _approve(self, action, detail, destructive):
        return bool(self.approver(action, detail, destructive)) if self.approver else False

    # ---------- helpers ----------
    def _run_loop(self, role, task, total, logs, max_steps=None, tool_names=None,
                  extra_system="", context_block="", label=None):
        self.emit("agent_start", agent=role, label=label or role)
        loop = AgentLoop(
            self.tool_ctx, self.provider, self.model, role=role,
            max_steps=max_steps or self.max_steps, max_tokens=self.max_tokens,
            on_event=self.emit, stream=self.stream, extra_system=extra_system,
            tool_names=tool_names, label=label or role,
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
        return sorted(self.tool_ctx.changed)

    def _change_context(self, max_chars=6000):
        changed = self._changed_files()
        if not changed:
            return "No files were changed."
        parts = ["Changed files: " + ", ".join(changed)]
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

    # ---------- verification ----------
    def verify(self):
        """Compile changed files and run the detected test command."""
        issues = []
        for rel in self._changed_files():
            path = self.root / rel
            if path.is_file() and toolkit.language_of(rel):
                out = toolkit.compile_code(self.tool_ctx, rel)
                if out.startswith("Error:"):
                    issues.append(out)
        command = toolkit.detect_test_command(self.root)
        ran = False
        output = ""
        if command:
            output = toolkit.run_tests(self.tool_ctx)
            denied = output.startswith("Error: command was not approved")
            if not denied and not output.startswith("Error:"):
                ran = True
                code = exit_code(output)
                if code not in (0, None):
                    issues.append("Tests failed (exit code %s):\n%s" % (code, output[-3000:]))
        result = {
            "ran": ran, "ok": not issues, "issues": issues, "repairs": 0,
            "command": command if ran else "", "output": output[-4000:],
            "test_found": bool(command), "changed": self._changed_files(),
        }
        self.emit("verify", **result)
        return result

    def _verify_repair(self, task, total, logs):
        check = self.verify()
        attempts = 0
        while not check["ok"] and attempts < self.max_repairs:
            attempts += 1
            problem = "\n\n".join(check["issues"])[:6000]
            self.emit("phase", name="repair", attempt=attempts)
            self._run_loop(
                "debugger",
                "The verification failed after the previous work on this task.\n"
                "Original task:\n%s\n\nFailure output:\n%s\n\n"
                "Find the root cause, fix the code, and re-run the check to prove it passes." % (task, problem),
                total, logs, label="debugger #%d" % attempts,
            )
            check = self.verify()
        check["repairs"] = check.get("repairs", 0) + attempts
        return check

    # ---------- solo ----------
    def _run_solo(self, task, total, logs):
        developer = self._run_loop("developer", task, total, logs)
        if not developer.get("ok"):
            reason = developer.get("reason", "")
            if reason == "provider_error":
                return self._report(task, total, logs, "failed",
                                    "The model call failed: %s" % developer.get("text", ""), None)
            if reason == "step_limit":
                note = "Stopped at the step limit. Some work may be incomplete."
            else:
                note = ""
        else:
            note = ""
        self.emit("phase", name="verify")
        check = self._verify_repair(task, total, logs)
        self.memory.save_conversation("solo-" + str(int(time.time())), self.tool_ctx_changelog(logs))
        status = "completed" if check["ok"] and developer.get("ok") else "needs_attention"
        summary = developer.get("text", "")
        if note:
            summary = (summary + "\n\n" + note).strip()
        return self._report(task, total, logs, status, summary, check)

    def tool_ctx_changelog(self, logs):
        """Short pseudo-conversation for memory (role texts only)."""
        return [{"role": "user", "content": "[task logs]"}] + [
            {"role": "assistant", "content": "[%s] %s" % (e["label"], (e["text"] or "")[:1500])}
            for e in logs
        ]

    # ---------- team ----------
    def _run_team(self, task, total, logs):
        self.emit("phase", name="architect")
        plan_result = self._run_loop(
            "architect", task + "\n\nInspect the project and write the implementation plan.",
            total, logs, max_steps=min(6, self.max_steps), tool_names=READ_ONLY_TOOL_NAMES,
        )
        plan = plan_result.get("text", "")
        if not plan_result.get("ok") and plan_result.get("reason") == "provider_error":
            return self._report(task, total, logs, "failed", "The model call failed: %s" % plan, None)
        self.emit("plan", text=plan)

        self.emit("phase", name="develop")
        dev_prompt = task
        if plan:
            dev_prompt = "Task:\n%s\n\nImplementation plan from the Architect:\n%s\n\nImplement the task now." % (task, plan[:8000])
        developer = self._run_loop("developer", dev_prompt, total, logs, label="developer")
        if developer.get("reason") == "provider_error":
            return self._report(task, total, logs, "failed",
                                "The model call failed: %s" % developer.get("text", ""), None)

        self.emit("phase", name="verify")
        check = self._verify_repair(task, total, logs)

        self.emit("phase", name="review")
        reviews = self._run_reviews(task, plan, total, logs)

        status = "completed" if check["ok"] else "needs_attention"
        summary = developer.get("text", "") or plan
        return self._report(task, total, logs, status, summary, check, plan=plan, reviews=reviews)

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
            return self._run_loop(role, base, total, logs, max_steps=min(8, self.max_steps),
                                  tool_names=READ_ONLY_TOOL_NAMES, label=label)

        with ThreadPoolExecutor(max_workers=3, thread_name_prefix="review") as pool:
            outcomes = list(pool.map(run_one, roles))
        for (role, label), outcome in zip(roles, outcomes):
            results.append({"agent": role, "label": label, "text": outcome.get("text", ""),
                            "ok": outcome.get("ok", False)})
        return results

    def _developer_summary(self, logs):
        for e in reversed(logs):
            if e["role"] == "developer":
                return (e["text"] or "")[:3000]
        return ""

    # ---------- report ----------
    def _report(self, task, total, logs, status, summary, check, plan=None, reviews=None):
        changed = self._changed_files()
        lines = ["# Task report", "", "**Status:** %s" % status, "", "## Task", task, "",
                 "## Summary", summary or "(no summary from the agent)", ""]
        if plan:
            lines += ["## Plan", plan[:6000], ""]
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
        else:
            lines.append("- Verification FAILED after %d repair attempt(s):" % self.max_repairs)
            for issue in check["issues"]:
                lines.append("```\n%s\n```" % issue[-2000:])
        lines.append("")
        if reviews:
            lines.append("## Reviews")
            for review in reviews:
                lines.append("### %s" % review["label"])
                lines.append((review["text"] or "(no findings)")[:3000])
                lines.append("")
        lines += ["## Execution log", "| Agent | Status | Step count | Summary |", "|---|---|---|---|"]
        for e in logs:
            short = (e["text"] or "").replace("\n", " ").replace("|", "/")[:140]
            lines.append("| %s | %s | %s | %s |" % (e["label"], "ok" if e["ok"] else e["reason"] or "stopped",
                                                    e["stats"].get("steps", 0), short))
        stats = total.snapshot()
        lines += ["", "## Usage and performance",
                  "- Steps: %d, model calls: %d, tool calls: %d, tool errors: %d" % (
                      stats["steps"], stats["llm_calls"], stats["tool_calls"], stats["errors"]),
                  "- Tokens: %d in, %d out (%d total)" % (
                      stats["input_tokens"], stats["output_tokens"], stats["total_tokens"]),
                  "- Latency: %.2fs total (model %.2fs, tools %.2fs)" % (
                      stats["latency_ms"] / 1000.0, stats["llm_ms"] / 1000.0, stats["tool_ms"] / 1000.0),
                  "- Peak memory (RSS): %.1f MB" % stats["max_rss_mb"]]
        return {
            "status": status, "summary": summary or "", "report": "\n".join(lines),
            "changed": changed, "verification": check, "stats": stats,
            "logs": logs, "plan": plan or "", "reviews": reviews or [],
            "provider": self.provider, "model": self.model, "mode": self.mode,
        }

    # ---------- entry ----------
    def run(self, task, mode=None):
        task_id = time.strftime("%Y%m%d-%H%M%S") + "-" + os.urandom(3).hex()
        if mode:
            self.mode = mode
        self.emit("task_start", task_id=task_id, task=task, mode=self.mode,
                  provider=self.provider, model=self.model)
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
        report["task"] = task
        try:
            self.memory.add_task(task_id, task, report["status"], report["summary"],
                                 report["stats"], [e["label"] for e in logs])
            self.memory.save_conversation(task_id, self.tool_ctx_changelog(logs))
        except Exception:
            pass
        self.emit("task_end", task_id=task_id, report=report)
        return report
