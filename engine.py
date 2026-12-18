"""Agent execution loop.

One AgentLoop runs one role: it calls the model, runs the requested tools
(read-only tools run in parallel), feeds results back, tracks state and usage,
and compresses history when it grows too large.
"""

import json
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor

try:
    import resource
except ImportError:  # Windows has no resource module
    resource = None

import providers
import tools as toolkit


def max_rss_mb():
    """Peak memory in MB. Uses resource on POSIX and psapi on Windows."""
    if resource is not None:
        return round(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024.0, 1)
    if sys.platform == "win32":
        try:
            import ctypes

            class ProcessMemoryCounters(ctypes.Structure):
                _fields_ = [
                    ("cb", ctypes.c_ulong),
                    ("PageFaultCount", ctypes.c_ulong),
                    ("PeakWorkingSetSize", ctypes.c_size_t),
                    ("WorkingSetSize", ctypes.c_size_t),
                    ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
                    ("QuotaPagedPoolUsage", ctypes.c_size_t),
                    ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
                    ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
                    ("PagefileUsage", ctypes.c_size_t),
                    ("PeakPagefileUsage", ctypes.c_size_t),
                ]

            counters = ProcessMemoryCounters()
            counters.cb = ctypes.sizeof(counters)
            kernel32 = ctypes.windll.kernel32
            psapi = ctypes.windll.psapi
            kernel32.GetCurrentProcess.restype = ctypes.c_void_p
            psapi.GetProcessMemoryInfo.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_ulong]
            handle = kernel32.GetCurrentProcess()
            if psapi.GetProcessMemoryInfo(handle, ctypes.byref(counters), counters.cb):
                return round(counters.PeakWorkingSetSize / (1024.0 * 1024.0), 1)
        except Exception:
            pass
    return 0.0

BASE_RULES = """You are an autonomous coding agent working inside a software project.

How you work:
- First inspect the project before changing it. Use search_code, outline, read_file, grep, and list_files.
- For multi-step tasks, make a short plan, then carry it out step by step.
- Read a file before you edit it. Copy old_string exactly from the current file.
- Use edit_file for small changes and write_file for new files or full rewrites.
- New or changed files must have valid syntax. The tools reject broken syntax, so fix errors when you see them.
- After coding, verify your work: run tests with run_tests, syntax-check with compile_code, or run the program with run_command.
- If a command fails, read the error, find the root cause, fix it, and run it again. Do not hide errors.
- Do not claim something works unless you ran a check and saw it pass.
- Do not touch files the task does not need. Do not delete or overwrite user files without need.
- Use the memory tool to save important project facts or user preferences for later tasks.
- If a command is denied, stop that action and ask the user how to continue.
- Finish with a short summary of what changed, what you ran, and what you could not verify.
"""

ROLE_PROMPTS = {
    "developer": "You are the Developer agent. You write and modify code to complete the task.",
    "architect": (
        "You are the Architect agent. Inspect the project with read-only tools. "
        "Then produce a concrete, ordered implementation plan: files to create or change, "
        "key functions, data flow, dependencies, and how to test it. Keep the plan short and specific. "
        "Do not ask questions; make reasonable choices and state them."
    ),
    "debugger": (
        "You are the Debugger agent. Find the root cause of the failure, not just the symptom. "
        "Read the relevant code and the error output, explain the root cause in one or two sentences, "
        "make the smallest correct fix, and re-run the failed check to prove it is fixed."
    ),
    "tester": (
        "You are the Testing agent. Write or improve automated tests for the requested behavior, "
        "run them, and report exactly what passed and what failed. Prefer real tests that exercise the code."
    ),
    "optimizer": (
        "You are the Optimization agent. Review the code for algorithmic efficiency, speed, and memory use. "
        "Only report real issues. For each, give file, line, impact, and a concrete fix. Do not edit files."
    ),
    "security": (
        "You are the Security agent. Review the code for vulnerabilities: injection, path traversal, "
        "unsafe deserialization, command injection, secrets in source, weak validation, missing auth checks. "
        "Only report real issues with file and line. Do not edit files."
    ),
    "reviewer": (
        "You are the Code Reviewer agent. Independently review correctness, clarity, edge cases, error handling, "
        "and maintainability. Compare what the code does against the task. List real problems by severity. Do not edit files."
    ),
}

READ_ONLY_TOOL_NAMES = toolkit.READ_ONLY_TOOLS | {"compile_code"}


class Stats:
    def __init__(self):
        self.start = time.time()
        self.steps = 0
        self.llm_calls = 0
        self.tool_calls = 0
        self.input_tokens = 0
        self.output_tokens = 0
        self.llm_ms = 0.0
        self.tool_ms = 0.0
        self.errors = 0
        self.lock = threading.Lock()

    def add_usage(self, usage, ms):
        with self.lock:
            self.llm_calls += 1
            self.llm_ms += ms
            self.input_tokens += int(usage.get("input", 0) or 0)
            self.output_tokens += int(usage.get("output", 0) or 0)

    def add_tool(self, ms, is_error=False):
        with self.lock:
            self.tool_calls += 1
            self.tool_ms += ms
            if is_error:
                self.errors += 1

    def merge(self, other):
        with self.lock:
            for key in ("steps", "llm_calls", "tool_calls", "input_tokens", "output_tokens", "errors"):
                setattr(self, key, getattr(self, key) + getattr(other, key))
            self.llm_ms += other.llm_ms
            self.tool_ms += other.tool_ms

    def snapshot(self):
        elapsed = time.time() - self.start
        return {
            "steps": self.steps,
            "llm_calls": self.llm_calls,
            "tool_calls": self.tool_calls,
            "input_tokens": self.input_tokens,
            "output_tokens": self.output_tokens,
            "total_tokens": self.input_tokens + self.output_tokens,
            "errors": self.errors,
            "latency_ms": int(elapsed * 1000),
            "llm_ms": int(self.llm_ms),
            "tool_ms": int(self.tool_ms),
            "max_rss_mb": max_rss_mb(),
            "cache": providers.CACHE.stats(),
        }


def tools_for(names=None):
    if names is None:
        return toolkit.TOOLS
    allowed = set(names)
    return [t for t in toolkit.TOOLS if t["name"] in allowed]


def compress_messages(messages, max_chars=160_000, keep_recent=6):
    """Shorten old tool outputs and large messages to control token use."""
    total = sum(len(str(m.get("content", ""))) + len(json.dumps(m.get("tool_calls", []), ensure_ascii=False)) for m in messages)
    if total <= max_chars:
        return
    cutoff = max(0, len(messages) - keep_recent)
    for index, m in enumerate(messages[:cutoff]):
        if m["role"] == "tool_results":
            for r in m["results"]:
                out = r.get("output", "")
                if len(out) > 1200:
                    r["output"] = out[:500] + "\n... [older output shortened to save context] ...\n" + out[-400:]


def message_text(m):
    """Plain text of one neutral message, for logs and UI."""
    role = m.get("role")
    if role == "user":
        return m.get("content", "")
    if role == "assistant":
        return m.get("content", "")
    if role == "tool_results":
        parts = []
        for r in m.get("results", []):
            parts.append("%s: %s" % (r.get("name"), (r.get("output") or "")[:400]))
        return "\n".join(parts)
    return ""


class AgentLoop:
    """Run one agent role with tools until it stops or hits the step limit."""

    def __init__(self, ctx, provider, model, role="developer", max_steps=25, max_tokens=4096,
                 on_event=None, stream=True, use_cache=False, extra_system="", tool_names=None, label=None):
        self.ctx = ctx
        self.provider = provider
        self.model = model
        self.role = role
        self.label = label or role
        self.max_steps = max(1, int(max_steps))
        self.max_tokens = max_tokens
        self.stream = stream
        self.use_cache = use_cache
        self.on_event = on_event or (lambda kind, **data: None)
        self.extra_system = extra_system
        self.messages = []
        self.stats = Stats()
        self.available_tools = tools_for(tool_names)
        self.enabled_names = {t["name"] for t in self.available_tools}
        self.context_block = ""

    # ---------- events ----------
    def emit(self, kind, **data):
        data.setdefault("role", self.role)
        data.setdefault("agent", self.role)
        data.setdefault("label", self.label)
        try:
            self.on_event(kind, **data)
        except Exception:
            pass

    # ---------- system prompt ----------
    def system_prompt(self):
        index = self.ctx.index
        parts = [BASE_RULES, ROLE_PROMPTS.get(self.role, "")]
        if role_needs_tools(self.role):
            parts.append(
                "Tools available: %s." % ", ".join(t["name"] for t in self.available_tools)
            )
        if index is not None:
            try:
                info = index.project_info()
                parts.append("Project: %s. Files: %d. Languages: %s." % (
                    info.get("type", "unknown"), info.get("files", 0), index.summary()))
                parts.append("Repo map:\n" + index.repo_map(4000))
            except Exception:
                pass
        if self.ctx.memory is not None:
            try:
                context = self.ctx.memory.project_context()
                if context:
                    parts.append(context)
            except Exception:
                pass
        if self.extra_system:
            parts.append(self.extra_system)
        return "\n\n".join(p for p in parts if p)

    # ---------- request helpers ----------
    def _request_messages(self):
        messages = [dict(m) for m in self.messages]
        if self.context_block and messages:
            for m in reversed(messages):
                if m["role"] == "user":
                    m["content"] = m["content"] + "\n\n" + self.context_block
                    break
        return messages

    def _call_model(self):
        started = time.time()

        def on_text(delta):
            if delta:
                self.emit("text", text=delta)

        reply = providers.complete(
            self.provider, model=self.model, messages=self._request_messages(),
            tools=self.available_tools, system=self.system_prompt(),
            max_tokens=self.max_tokens, on_text=on_text if self.stream else None,
            use_cache=self.use_cache and not self.available_tools,
        )
        elapsed_ms = (time.time() - started) * 1000
        self.stats.add_usage(reply.get("usage", {}), elapsed_ms)
        return reply

    # ---------- tool execution ----------
    def _run_calls(self, calls):
        """Execute tool calls. All-read-only batches run in parallel."""
        names = [c.get("name", "") for c in calls]
        parallel = len(calls) > 1 and all(n in READ_ONLY_TOOL_NAMES for n in names)

        def one(call):
            name = call.get("name", "")
            args = call.get("input", {}) or {}
            self.emit("tool_start", tool=name, args=args)
            start = time.time()
            if name not in self.enabled_names:
                output = "Error: tool %s is not available to this agent." % name
            else:
                output = toolkit.execute(name, args, self.ctx)
            is_error = isinstance(output, str) and (output.startswith("Error:") or "[exit code " in output and "[exit code 0]" not in output)
            self.stats.add_tool((time.time() - start) * 1000, is_error)
            self.emit("tool_end", tool=name, args=args, output=output, is_error=is_error)
            return {"id": call.get("id", ""), "name": name, "output": output, "is_error": is_error}

        if parallel:
            with ThreadPoolExecutor(max_workers=min(8, len(calls)), thread_name_prefix="tool") as pool:
                return list(pool.map(one, calls))
        return [one(c) for c in calls]

    # ---------- main loop ----------
    def run(self, task, context_block=""):
        self.messages.append({"role": "user", "content": task})
        self.context_block = context_block or self._build_context(task)
        consecutive_failures = 0
        stopped_reason = "done"

        for step in range(self.max_steps):
            self.stats.steps += 1
            compress_messages(self.messages)
            try:
                reply = self._call_model()
            except providers.ProviderError as exc:
                self.stats.errors += 1
                self.emit("error", message=str(exc))
                return {"ok": False, "text": "Model error: %s" % exc, "messages": self.messages,
                        "stats": self.stats.snapshot(), "reason": "provider_error", "role": self.role}

            text = reply.get("text", "")
            calls = reply.get("tool_calls", [])
            if text:
                self.emit("message", text=text, final=not calls)
            self.messages.append({"role": "assistant", "content": text, "tool_calls": calls})

            if not calls:
                return {"ok": True, "text": text or self.last_assistant_text(), "messages": self.messages,
                        "stats": self.stats.snapshot(), "reason": "done", "role": self.role}

            results = self._run_calls(calls)
            self.messages.append({"role": "tool_results", "results": results})

            failures = [r for r in results if r["is_error"]]
            consecutive_failures = consecutive_failures + 1 if failures else 0
            if failures and consecutive_failures >= 2:
                self.messages.append({
                    "role": "user",
                    "content": "A tool failed more than once. Stop, read the error carefully, find the root cause, "
                               "and try a different fix. Do not repeat the same failing call.",
                })
                consecutive_failures = 0
        else:
            stopped_reason = "step_limit"

        self.emit("notice", message="Reached step limit (%d) for %s." % (self.max_steps, self.role))
        return {"ok": False, "text": self.last_assistant_text(), "messages": self.messages,
                "stats": self.stats.snapshot(), "reason": stopped_reason, "role": self.role}

    def last_assistant_text(self):
        for m in reversed(self.messages):
            if m["role"] == "assistant" and m.get("content"):
                return m["content"]
        return ""

    def _build_context(self, task):
        index = self.ctx.index
        if index is None:
            return ""
        try:
            block = index.context_for(task, token_budget=1200)
        except Exception:
            return ""
        if not block:
            return ""
        return "<retrieved_context>\n%s\n</retrieved_context>" % block


def role_needs_tools(role):
    return role not in ("optimizer", "security", "reviewer")
