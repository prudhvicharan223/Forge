"""Real execution and verification engine for Forge v1.5.0.

This module is the single place Forge runs builds/tests/smoke commands for
verification. It reuses the existing sandboxed tool layer for path safety,
approvals, bounded subprocess capture, syntax checks, and backups, and adds:
- structured results (passed/failed/skipped/error/timeout/denied),
- targeted affected-test execution,
- bounded entrypoint smoke checks (long-running servers are skipped),
- failure signatures, diagnosis hints, and repair-attempt memory,
- snapshot/rollback helpers built on the existing `.agent/backups` system.

A verification pass is never inferred from code generation: callers must use
the `passed`/`executed` evidence in these result dictionaries.
"""

import re
import subprocess
import threading
import time
from pathlib import Path

import tools

MAX_EXECUTION_OUTPUT_CHARS = 20000
MAX_FAILURE_EXCERPT_CHARS = 4000
EXCEPTION_RX = re.compile(r"\b([A-Za-z_][\w.]*(?:Error|Exception|Warning|Failure|Timeout))\b")
PATH_LINE_RX = re.compile(r"(?:^|[\s\"'(])([A-Za-z0-9_./\\-]+\.(?:py|js|ts|tsx|jsx|go|rs|java|c|cpp|h|cs|rb|php))(?::(\d+))?\b")


class ExecutionEngine:
    """Bounded, approval-aware execution/verification over one project root."""

    def __init__(self, root, ctx=None, memory=None, approver=None, auto_approve=False,
                 index=None, on_event=None, max_output_chars=MAX_EXECUTION_OUTPUT_CHARS):
        self.root = Path(root).resolve()
        self.memory = memory
        self.index = index
        self.on_event = on_event
        self.max_output_chars = max(1000, int(max_output_chars or MAX_EXECUTION_OUTPUT_CHARS))
        if ctx is not None:
            self.ctx = ctx
        else:
            self.ctx = tools.ToolContext(
                self.root, approver=approver, auto_approve=auto_approve,
                index=index, memory=memory, on_event=on_event,
            )
        self._lock = threading.RLock()
        self._failures = []

    # ---------- helpers ----------
    def emit(self, event_kind, **data):
        if self.on_event:
            try:
                self.on_event(event_kind, **data)
            except Exception:
                pass
        try:
            if self.ctx is not None and self.ctx.on_event and self.ctx.on_event is not self.on_event:
                self.ctx.on_event(event_kind, **data)
        except Exception:
            pass

    def _redact(self, text):
        text = str(text or "")
        try:
            text = tools._redact_strong_secrets(text)
        except Exception:
            pass
        if self.memory is not None:
            try:
                from memory import redact
                text = redact(text)
            except Exception:
                pass
        return text

    def _clean_rels(self, paths):
        out = []
        for raw in paths or []:
            rel = str(raw or "").replace("\\", "/").lstrip("./")
            if not rel or rel in out:
                continue
            try:
                full = tools._safe_path(self.ctx, rel)
            except Exception:
                continue
            out.append(tools._rel(self.ctx, full))
        return out

    def _exists(self, rel):
        try:
            return (self.root / rel).is_file()
        except Exception:
            return False

    def _excerpt(self, text, limit=MAX_FAILURE_EXCERPT_CHARS):
        clean = self._redact(text or "")
        clean = clean.replace(str(self.root) + "\\", "").replace(str(self.root) + "/", "")
        if len(clean) <= limit:
            return clean
        head = clean[: limit // 3]
        tail = clean[-(limit - len(head) - 40):]
        return head + "\n...[excerpt truncated]...\n" + tail

    def _bounded(self, text):
        clean = self._redact(text or "")
        if len(clean) <= self.max_output_chars:
            return clean, False
        return tools._truncate(clean, self.max_output_chars), True

    # ---------- failure memory / diagnosis ----------
    @staticmethod
    def failure_signature(kind, target, output):
        text = str(output or "")
        exceptions = EXCEPTION_RX.findall(text)
        exc = exceptions[-1].split(".")[-1] if exceptions else ""
        paths = PATH_LINE_RX.findall(text)
        basename = ""
        line = ""
        if paths:
            basename = Path(paths[-1][0].replace("\\", "/")).name
            line = paths[-1][1] or ""
        first_token = re.split(r"\s+", str(target or kind or "").strip())[0] if str(target or kind).strip() else str(kind)
        sig_text = "%s:%s:%s:%s:%s" % (kind, exc, basename, line, first_token)
        sig_text = re.sub(r"[^A-Za-z0-9_.\-:]+", "-", sig_text).strip("-")
        return sig_text[:120] or str(kind)

    def record_failure(self, kind, target, output, attempted_fix=None, context=None):
        signature = self.failure_signature(kind, target, output)
        entry = {
            "time": time.time(),
            "kind": str(kind or "command"),
            "target": str(target or "")[:300],
            "signature": signature,
            "excerpt": self._excerpt(output),
            "attempted_fix": str(attempted_fix or "")[:500],
            "context": str(context or "")[:500],
        }
        with self._lock:
            self._failures.append(entry)
            self._failures = self._failures[-100:]
        if self.memory is not None:
            try:
                key = entry["kind"] + ":" + signature
                existing = ""
                try:
                    existing = self.memory.get_engineering("failures", key) or ""
                except Exception:
                    existing = ""
                lines = [
                    "Target: %s" % entry["target"],
                    "Signature: %s" % signature,
                    "Latest excerpt:\n%s" % entry["excerpt"][-1500:],
                ]
                if entry["attempted_fix"]:
                    lines.append("Attempted fix: %s" % entry["attempted_fix"])
                if existing:
                    attempts = [ln for ln in existing.splitlines() if ln.startswith("- attempt:")]
                    attempts.append("- attempt: %s" % (entry["attempted_fix"] or entry["excerpt"].splitlines()[-1] if entry["excerpt"] else "failed"))
                    lines.append("\n".join(attempts[-5:]))
                self.memory.set_engineering("failures", key, "\n".join(lines))
            except Exception:
                pass
        return entry

    def record_repair_attempt(self, failure, fix_description, outcome=""):
        if not isinstance(failure, dict):
            return None
        return self.record_failure(
            failure.get("kind") or "repair",
            failure.get("target") or failure.get("signature") or "",
            failure.get("excerpt") or failure.get("output") or "",
            attempted_fix=str(fix_description or "")[:500],
            context=str(outcome or "")[:500],
        )

    def failure_history(self, signature=None, limit=20):
        with self._lock:
            items = list(self._failures)
        if signature:
            items = [f for f in items if f.get("signature") == signature]
        return items[-max(1, int(limit or 20)):][::-1]

    def attempted_fixes(self, signature, limit=5):
        fixes = []
        for entry in self.failure_history(signature=signature, limit=50):
            fix = str(entry.get("attempted_fix") or "").strip()
            if fix and fix not in fixes:
                fixes.append(fix)
            if len(fixes) >= limit:
                break
        return fixes

    def diagnose_failure(self, output, command=None, changed=None):
        text = str(output or "")
        low = text.lower()
        try:
            from agent_comm import parse_failure_context
            parsed = parse_failure_context(text) or {}
        except Exception:
            parsed = {}
        category = parsed.get("category") or "runtime"
        hints = []
        verification = []
        rels = self._clean_rels(changed)
        if "syntaxerror" in low or "indentationerror" in low or "invalid syntax" in low:
            category = "syntax"
            hints.append("A syntax error prevents the module from loading; fix compilation before runtime debugging.")
            verification.append("compile changed files")
        elif "modulenotfounderror" in low or "no module named" in low or "cannot find module" in low or "dll load failed" in low:
            category = "missing_dependency"
            hints.append("A required module/package could not be loaded. Check the import path and dependency manifest before installing anything.")
            verification.append("compile changed files")
            verification.append("run targeted tests")
        elif "assertionerror" in low or "assert" in low and ("failed" in low or "error" in low):
            category = "test_assertion"
            hints.append("A test assertion failed. Inspect the failing test name and expected/actual values in the output tail.")
            verification.append("run the failing test file directly")
            verification.append("run affected tests")
        elif "filenotfounderror" in low or "no such file" in low:
            category = "missing_file"
            hints.append("A required file or directory is missing. Verify generated paths and fixture locations.")
        elif "permissionerror" in low or "access is denied" in low or "permission denied" in low:
            category = "permission"
            hints.append("The process lacked permission for a file/network operation. Do not escalate privileges silently; fix paths or ask for approval.")
        elif "timeout" in low or "timed out" in low:
            category = "timeout"
            hints.append("The command exceeded its time bound. Look for long-running servers, interactive prompts, network waits, or infinite loops.")
        elif "connectionerror" in low or "name or service not known" in low or "could not resolve" in low:
            category = "network"
            hints.append("A network dependency failed. Check host/base URL configuration and whether the service is actually running.")
        elif "nameerror" in low or "attributeerror" in low or "typeerror" in low or "importerror" in low:
            category = "runtime"
            hints.append("A runtime name/type/import mismatch is likely. Inspect the traceback frame and the referenced symbol.")
        if not hints:
            hints.append("Inspect the traceback/test summary tail and the smallest relevant code path; do not repeat a previously ineffective fix.")
        for step in ("run targeted/affected tests", "run test suite when targeted tests pass", "static review changed files", "run build/smoke check when available"):
            if step not in verification:
                verification.append(step)
        relevant = []
        for rel, _line in PATH_LINE_RX.findall(text):
            clean = str(rel).replace("\\", "/").lstrip("./")
            try:
                clean = tools._rel(self.ctx, tools._safe_path(self.ctx, clean))
            except Exception:
                continue
            if clean not in relevant:
                relevant.append(clean)
        if rels:
            relevant = rels + [r for r in relevant if r not in rels]
        test_refs = [r for r in relevant if "test" in Path(r).name.lower()]
        return {
            "category": category,
            "signature": self.failure_signature(parsed.get("kind") or "failure", command or "", text),
            "hints": hints,
            "relevant_files": relevant[:12],
            "test_files": test_refs[:12],
            "verification_steps": verification,
            "parsed": parsed,
            "excerpt": self._excerpt(text),
            "command": str(command or "")[:300],
        }

    def plan_repair(self, failure_or_output, changed=None, max_attempts=3, command=None):
        if isinstance(failure_or_output, dict) and ("output" in failure_or_output or "excerpt" in failure_or_output):
            output = failure_or_output.get("output") or failure_or_output.get("excerpt") or ""
            kind = failure_or_output.get("kind") or "verification"
            target = failure_or_output.get("command") or failure_or_output.get("target") or ""
        else:
            output = str(failure_or_output or "")
            kind = "verification"
            target = command or ""
        diagnosis = self.diagnose_failure(output, command=target, changed=changed)
        signature = (failure_or_output.get("signature") if isinstance(failure_or_output, dict) else "") or diagnosis["signature"]
        attempts = self.attempted_fixes(signature, limit=10) if signature else []
        max_attempts = max(1, int(max_attempts or 3))
        if len(attempts) >= max_attempts:
            return {
                "action": "needs_attention",
                "signature": signature,
                "diagnosis": diagnosis,
                "attempts": attempts,
                "reason": "Bounded repair attempts exhausted (%d/%d) without a passing verification." % (len(attempts), max_attempts),
                "avoid_repeat": attempts,
            }
        category = diagnosis["category"]
        if category == "missing_dependency":
            action = "dependency_review"
            strategy = "Verify the import and dependency manifest; prefer fixing the import/path or declaring the dependency. Install only with explicit approval."
        elif category == "syntax":
            action = "repair_syntax"
            strategy = "Make the smallest syntax correction in the reported file/line, then compile before rerunning tests."
        elif category == "timeout":
            action = "inspect_hang"
            strategy = "Identify why the process did not terminate (server/interactive/network/loop); do not rerun the same unbounded command."
        else:
            action = "targeted_patch"
            strategy = "Inspect the traceback/failing test and relevant code, apply the smallest safe patch, then run targeted tests before the full suite."
        return {
            "action": action,
            "signature": signature,
            "diagnosis": diagnosis,
            "attempts": attempts,
            "avoid_repeat": attempts,
            "strategy": strategy,
            "max_attempts": max_attempts,
            "requires_approval_for_install": category == "missing_dependency",
        }

    # ---------- execution ----------
    def _ask(self, label, detail, destructive=False):
        try:
            return bool(self.ctx.ask(label, detail, destructive=destructive))
        except Exception:
            return False

    def run_command(self, command, timeout=120, kind="command", destructive=None, target=None):
        command = str(command or "").strip()
        started_at = time.time()
        if not command:
            return self._result(kind, command, "error", False, None, "", (time.time() - started_at) * 1000, error="Command is empty.")
        if destructive is None:
            destructive = tools.is_destructive(command)
        label = "Run DESTRUCTIVE command" if destructive else "Run command"
        if not self._ask(label, command, destructive=destructive):
            result = self._result(kind, command, "denied", False, None, "Command was not approved by the execution permission gate.", (time.time() - started_at) * 1000, error="denied")
            self.emit("execution_result", result=self._public_result(result))
            return result
        self.emit("execution_start", kind=kind, command=command, timeout=timeout)
        try:
            code, stdout, stderr = tools._run_subprocess(command, self.root, timeout=int(timeout), shell=True)
        except subprocess.TimeoutExpired:
            output = "Error: command timed out after %d seconds." % int(timeout)
            result = self._result(kind, command, "timeout", False, None, output, (time.time() - started_at) * 1000, error="timeout")
            self.record_failure(kind, target or command, output)
            self.emit("execution_result", result=self._public_result(result))
            return result
        except OSError as exc:
            output = "Error: cannot run command: %s" % exc
            result = self._result(kind, command, "error", False, None, output, (time.time() - started_at) * 1000, error=str(exc))
            self.record_failure(kind, target or command, output)
            self.emit("execution_result", result=self._public_result(result))
            return result
        parts = []
        if stdout:
            parts.append(stdout.rstrip())
        if stderr:
            parts.append("[stderr]\n" + stderr.rstrip())
        parts.append("[exit code %d]" % int(code))
        output, truncated = self._bounded("\n".join(parts))
        status = "passed" if int(code) == 0 else "failed"
        result = self._result(kind, command, status, status == "passed", int(code), output, (time.time() - started_at) * 1000, truncated=truncated)
        if status != "passed":
            self.record_failure(kind, target or command, output)
        self.emit("execution_result", result=self._public_result(result))
        return result

    def _result(self, kind, command, status, passed, exit_code, output, duration_ms, truncated=False, error=None):
        return {
            "kind": str(kind or "command"),
            "command": str(command or "")[:1000],
            "status": status,
            "passed": bool(passed),
            "exit_code": exit_code,
            "output": str(output or ""),
            "output_truncated": bool(truncated),
            "duration_ms": round(float(duration_ms or 0), 2),
            "error": str(error or "")[:1000],
            "started_at": time.time(),
        }

    def _public_result(self, result):
        public = dict(result or {})
        output = str(public.get("output") or "")
        public["output_excerpt"] = self._excerpt(output, 2000)
        return public

    def run_tests(self, test_command=None, timeout=180, kind="tests"):
        cmd = test_command or tools.detect_test_command(self.root)
        if not cmd:
            return self._result(kind, "", "skipped", False, None, "No test runner found for this project.", 0, error="no test runner")
        return self.run_command(cmd, timeout=timeout, kind=kind)

    def run_targeted_tests(self, test_files, timeout=180):
        rels = self._clean_rels(test_files)
        commands = tools.targeted_test_commands(self.root, rels)
        if not commands:
            return {
                "kind": "targeted_tests", "command": "", "status": "skipped", "passed": False,
                "exit_code": None, "output": "No targeted Python test files could be executed.", "output_truncated": False,
                "duration_ms": 0.0, "error": "no targeted tests", "commands": [], "results": [],
            }
        results = [self.run_tests(cmd, timeout=timeout, kind="targeted_tests") for cmd in commands]
        passed = all(r.get("passed") for r in results)
        output = "\n\n".join("$ %s\n%s" % (r.get("command"), r.get("output")) for r in results)
        bounded, truncated = self._bounded(output)
        return {
            "kind": "targeted_tests",
            "command": " && ".join(commands),
            "commands": commands,
            "status": "passed" if passed else "failed",
            "passed": passed,
            "exit_code": 0 if passed else 1,
            "output": bounded,
            "output_truncated": truncated,
            "duration_ms": round(sum(float(r.get("duration_ms") or 0) for r in results), 2),
            "error": "",
            "results": results,
        }

    def run_build(self, timeout=240):
        cmd = tools.detect_build_command(self.root)
        if not cmd:
            return self._result("build", "", "skipped", False, None, "No declared build command found.", 0, error="no build command")
        return self.run_command(cmd, timeout=timeout, kind="build")

    def run_smoke(self, changed=None, timeout=60, explicit_command=None):
        if explicit_command:
            return self.run_command(explicit_command, timeout=timeout, kind="smoke")
        cmd, reason = tools.detect_smoke_command(self.root, changed)
        if not cmd:
            return self._result("smoke", "", "skipped", False, None, reason, 0, error=reason)
        return self.run_command(cmd, timeout=timeout, kind="smoke")

    def compile_files(self, files):
        rels = self._clean_rels(files)
        results = []
        started = time.time()
        for rel in rels:
            try:
                output = tools.compile_code(self.ctx, rel)
            except Exception as exc:
                output = "Error: compile check failed for %s: %s" % (rel, exc)
            passed = not str(output).startswith("Error:")
            results.append({"file": rel, "passed": passed, "output": self._redact(output)})
            if not passed:
                self.record_failure("compile", rel, output)
        passed = all(r["passed"] for r in results) if results else True
        output = "\n".join(r["output"] for r in results) or "No files to compile."
        bounded, truncated = self._bounded(output)
        return {
            "kind": "compile", "command": "", "status": "passed" if passed else "failed",
            "passed": passed, "exit_code": 0 if passed else 1, "output": bounded,
            "output_truncated": truncated, "duration_ms": round((time.time() - started) * 1000, 2),
            "error": "", "results": results, "files": rels,
        }

    def verify(self, changed=None, test_files=None, run_build_if_available=True,
               run_smoke=False, timeout=180, build_timeout=240, smoke_timeout=60):
        started = time.time()
        changed = self._clean_rels(changed)
        steps = []
        if changed:
            steps.append(self.compile_files(changed))
        targeted = None
        if test_files:
            targeted = self.run_targeted_tests(test_files, timeout=timeout)
            steps.append(targeted)
        if run_build_if_available:
            build = self.run_build(timeout=build_timeout)
            if build.get("status") != "skipped":
                steps.append(build)
        if not test_files:
            tests = self.run_tests(timeout=timeout)
            if tests.get("status") != "skipped":
                steps.append(tests)
        elif targeted is not None and targeted.get("status") == "skipped":
            tests = self.run_tests(timeout=timeout)
            if tests.get("status") != "skipped":
                steps.append(tests)
        if run_smoke:
            smoke = self.run_smoke(changed, timeout=smoke_timeout)
            if smoke.get("status") != "skipped":
                steps.append(smoke)
        failed = [s for s in steps if s.get("status") in ("failed", "error", "timeout", "denied")]
        executed = [s for s in steps if s.get("status") not in ("skipped",)]
        passed = not failed
        output_parts = []
        for step in steps:
            label = step.get("kind") or "step"
            if step.get("command"):
                output_parts.append("$ %s" % step["command"])
            output_parts.append(str(step.get("output") or ""))
        output, truncated = self._bounded("\n\n".join(p for p in output_parts if p))
        diagnoses = []
        for step in failed:
            diagnoses.append(self.diagnose_failure(step.get("output") or "", command=step.get("command") or "", changed=changed))
        result = {
            "passed": passed,
            "status": "passed" if passed else "failed",
            "executed": bool(executed),
            "steps": steps,
            "failed_steps": [s.get("kind") for s in failed],
            "diagnoses": diagnoses,
            "output": output,
            "output_truncated": truncated,
            "duration_ms": round((time.time() - started) * 1000, 2),
            "changed": changed,
            "test_files": self._clean_rels(test_files),
        }
        self.emit("verification_result", result=self._public_result(result))
        return result

    # ---------- snapshot / rollback ----------
    def snapshot_files(self, files):
        snap = {}
        for rel in self._clean_rels(files):
            full = self.root / rel
            if full.is_file():
                try:
                    tools._backup(self.ctx, self.root / rel)
                except Exception:
                    pass
                snap[rel] = {"exists": True, "backup_session": getattr(self.ctx, "_backup_session", "")}
            else:
                snap[rel] = {"exists": False}
        return snap

    def snapshot_content(self, files, max_bytes=512000):
        """Capture small text-file contents for exact pre-repair rollback.

        The session backup copy (`.agent/backups`) only stores the first
        pre-edit version, which is wrong for rolling back a later repair
        attempt. This snapshot stores the current bytes so `restore_content`
        can undo exactly one repair attempt.
        """
        snap = {}
        for rel in self._clean_rels(files):
            full = self.root / rel
            if not full.is_file():
                snap[rel] = {"exists": False}
                continue
            try:
                if full.stat().st_size > max_bytes:
                    snap[rel] = {"exists": True, "skipped": True, "reason": "file too large for content snapshot"}
                    continue
                raw = full.read_bytes()
            except OSError:
                snap[rel] = {"exists": True, "skipped": True, "reason": "unreadable"}
                continue
            if b"\x00" in raw[:4096]:
                snap[rel] = {"exists": True, "skipped": True, "reason": "binary file"}
                continue
            snap[rel] = {"exists": True, "text": raw.decode("utf-8", errors="replace")}
        return snap

    def restore_content(self, snapshot):
        results = []
        for rel, info in (snapshot or {}).items():
            clean = self._clean_rels([rel])
            if not clean:
                continue
            rel = clean[0]
            info = info or {}
            full = self.root / rel
            try:
                if info.get("skipped"):
                    results.append({"file": rel, "action": "restore_content", "passed": False,
                                    "output": info.get("reason") or "Skipped; not restored."})
                    continue
                if not info.get("exists"):
                    if full.is_file():
                        tools._backup(self.ctx, self.root / rel)
                        full.unlink()
                    with self.ctx._lock:
                        self.ctx.changed.add(rel)
                        self.ctx.read_files.discard(rel)
                        self.ctx.read_mtimes.pop(rel, None)
                    if self.ctx.index is not None:
                        self.ctx.index.invalidate()
                    results.append({"file": rel, "action": "delete_created", "passed": True,
                                    "output": "Removed file created during the failed repair."})
                    continue
                text = info.get("text") or ""
                full.parent.mkdir(parents=True, exist_ok=True)
                if full.is_file():
                    tools._backup(self.ctx, self.root / rel)
                full.write_text(text, encoding="utf-8")
                mtime = full.stat().st_mtime
                with self.ctx._lock:
                    self.ctx.changed.add(rel)
                    self.ctx.read_files.add(rel)
                    self.ctx.read_mtimes[rel] = mtime
                if self.ctx.index is not None:
                    self.ctx.index.invalidate()
                results.append({"file": rel, "action": "restore_content", "passed": True,
                                "output": "Restored pre-repair content."})
            except OSError as exc:
                results.append({"file": rel, "action": "restore_content", "passed": False, "output": str(exc)})
        return {"passed": all(r.get("passed") for r in results) if results else True, "results": results}

    def rollback_snapshot(self, snapshot):
        results = []
        for rel, info in (snapshot or {}).items():
            clean = self._clean_rels([rel])
            if not clean:
                continue
            rel = clean[0]
            full = self.root / rel
            info = info or {}
            try:
                if info.get("exists"):
                    output = tools.restore_backup(self.ctx, rel)
                    ok = not str(output).startswith("Error:")
                    results.append({"file": rel, "action": "restore", "passed": ok, "output": str(output)})
                else:
                    if full.is_file():
                        if not self._ask("delete_file", "Delete newly created %s during rollback?" % rel, destructive=True):
                            results.append({"file": rel, "action": "delete_created", "passed": False, "output": "Deletion denied."})
                            continue
                        tools._backup(self.ctx, self.root / rel)
                        full.unlink()
                    results.append({"file": rel, "action": "delete_created", "passed": True, "output": "Removed newly created file."})
            except OSError as exc:
                results.append({"file": rel, "action": "rollback", "passed": False, "output": str(exc)})
        return {"passed": all(r.get("passed") for r in results) if results else True, "results": results}

    def rollback_files(self, files, delete_new=False):
        results = []
        for rel in self._clean_rels(files):
            if self._has_backup(rel):
                output = tools.restore_backup(self.ctx, rel)
                results.append({"file": rel, "action": "restore", "passed": not str(output).startswith("Error:"), "output": str(output)})
            elif delete_new and (self.root / rel).is_file():
                if not self._ask("delete_file", "Delete newly created %s during rollback?" % rel, destructive=True):
                    results.append({"file": rel, "action": "delete_created", "passed": False, "output": "Deletion denied."})
                    continue
                try:
                    tools._backup(self.ctx, self.root / rel)
                    (self.root / rel).unlink()
                    results.append({"file": rel, "action": "delete_created", "passed": True, "output": "Removed newly created file."})
                except OSError as exc:
                    results.append({"file": rel, "action": "delete_created", "passed": False, "output": str(exc)})
            else:
                results.append({"file": rel, "action": "none", "passed": False, "output": "No backup available for rollback."})
        return {"passed": all(r.get("passed") for r in results) if results else True, "results": results}

    def _has_backup(self, rel):
        backups = self.root / ".agent" / "backups"
        if not backups.is_dir():
            return False
        return any((d / rel).is_file() for d in backups.iterdir() if d.is_dir())


def create_execution_engine(root, **kwargs):
    return ExecutionEngine(root, **kwargs)
