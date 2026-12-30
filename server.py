"""Web workspace server, built on the standard library only.

Serves the single-page UI in web/ and a JSON API:
  GET  /api/state            settings, providers, stats, summary
  GET  /api/files            project file list
  GET  /api/file?path=       read a file
  POST /api/file             save a file (atomic, with backup and syntax warning)
  GET  /api/models?provider= list models known to a provider
  GET  /api/search?q=        BM25 code search over the index
  GET  /api/index            architecture summary, symbols, dependencies, cycles
  GET  /api/impact?path=     change impact analysis for a file
  GET  /api/memory           project notes, architecture notes, preferences
  POST /api/memory           save or delete a project/architecture note
  GET  /api/stats            runtime cache, index, and memory stats
  POST /api/settings         save non-secret settings
  GET  /api/tasks            recent task history
  POST /api/chat             start a task; poll /api/task for events
  POST /api/cancel           request graceful cancellation of a running task
  GET  /api/task?id=&since=  task events and report
  POST /api/approve          allow or deny a pending tool action
  POST /api/terminal         run a shell command typed by the user
  GET  /api/architecture     deep architecture profile (languages/frameworks/entry points/problems)
  GET  /api/graph            knowledge graph nodes/edges for visualization
  GET|POST /api/review       deterministic static review findings
  POST /api/execute          bounded execution: command/tests/targeted/build/smoke/verify
  POST /api/model/route      intelligent model routing decision (no model call)
  GET  /api/failures         recorded failures, bugs, decisions, and execution failure history

Binds to 127.0.0.1 by default. API keys stay in environment variables and are
never sent to the browser. Enforces Origin/Host CSRF guards and security headers.
"""

import difflib
import json
import mimetypes
import os
import re
import subprocess
import sys
import threading
import time
import traceback
import uuid
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import hardware
import ollama_client
import providers
import tools as toolkit
import version
from codebase import CodeIndex
from execution_engine import ExecutionEngine
from memory import Memory, redact, redact_deep
from model_router import route_model
from orchestrator import Orchestrator
from review_engine import review_changes, summarize_findings


def web_dir():
    """Folder that holds the web UI. A frozen build unpacks it to sys._MEIPASS."""
    base = getattr(sys, "_MEIPASS", None)
    return (Path(base) if base else Path(__file__).resolve().parent) / "web"


WEB_DIR = web_dir()
MAX_BODY = 3 * 1024 * 1024
MAX_FILE_VIEW = 1_000_000
MAX_TASK_EVENTS = 2500
LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1", "[::1]"}
TREE_SKIP = {
    ".git", ".agent", "node_modules", "__pycache__", ".venv", "venv", "build", "dist",
    "target", ".pytest_cache", ".mypy_cache", ".gradle", ".idea", ".build-outputs", ".next",
}
CSP_HEADER = (
    "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
    "img-src 'self' data:; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'"
)


class TaskState:
    def __init__(self, task_id, prompt, mode):
        self.id = task_id
        self.prompt = prompt
        self.mode = mode
        self.status = "running"
        self.seq = 0
        self.events = []
        self.report = None
        self.error = ""
        self.pending = {}
        self.approvals = {}
        self.cancel_event = threading.Event()
        self.lock = threading.Lock()
        self.created = time.time()

    def add(self, kind, **data):
        if "agent" not in data and "role" in data:
            data["agent"] = data["role"]
        if not data.get("label"):
            data["label"] = data.get("agent") or data.get("role") or ""
        with self.lock:
            self.seq += 1
            self.events.append(dict(data, seq=self.seq, kind=kind, time=time.time()))
            if len(self.events) > MAX_TASK_EVENTS:
                del self.events[: len(self.events) - MAX_TASK_EVENTS]
            return self.seq

    def events_since(self, since):
        with self.lock:
            return [e for e in self.events if e["seq"] > since]

    def snapshot_meta(self, since):
        with self.lock:
            return {
                "id": self.id,
                "status": self.status,
                "error": self.error,
                "events": [e for e in self.events if e["seq"] > since],
                "last_seq": self.seq,
                "report": self.report,
                "mode": self.mode,
            }

    def set_pending(self, rid, event):
        with self.lock:
            self.pending[rid] = event

    def pop_pending(self, rid):
        with self.lock:
            return self.pending.pop(rid, None)

    def resolve_approval(self, rid, allow):
        with self.lock:
            event = self.pending.get(rid)
            if event is None:
                return False
            self.approvals[rid] = bool(allow)
            event.set()
            return True

    def pop_approval(self, rid):
        with self.lock:
            return bool(self.approvals.pop(rid, False))

    def cancel_all_pending(self):
        with self.lock:
            for rid, event in list(self.pending.items()):
                self.approvals[rid] = False
                event.set()


class PullJob:
    def __init__(self, job_id, model, base_url):
        self.id = job_id
        self.model = model
        self.base_url = base_url
        self.status = "starting"
        self.percent = 0
        self.completed = 0
        self.total = 0
        self.completed_label = "0 B"
        self.total_label = "0 B"
        self.done = False
        self.error = ""
        self.cancel_event = threading.Event()
        self.lock = threading.Lock()

    def update(self, ev):
        with self.lock:
            self.status = str(ev.get("status") or self.status)
            self.percent = int(ev.get("percent") or self.percent)
            self.completed = int(ev.get("completed") or self.completed)
            self.total = int(ev.get("total") or self.total)
            self.completed_label = str(ev.get("completed_label") or self.completed_label)
            self.total_label = str(ev.get("total_label") or self.total_label)
            self.done = bool(ev.get("done", self.done))

    def snapshot(self):
        with self.lock:
            return {
                "id": self.id,
                "model": self.model,
                "status": self.status,
                "percent": self.percent,
                "completed": self.completed,
                "total": self.total,
                "completed_label": self.completed_label,
                "total_label": self.total_label,
                "done": self.done,
                "error": self.error,
            }


class App:
    def __init__(self, root):
        self.root = Path(root).resolve()
        self.memory = Memory(self.root)
        self.index = CodeIndex(self.root)
        self.tasks = {}
        self.pulls = {}
        self.lock = threading.Lock()
        self.models_cache = {}
        self._models_lock = threading.Lock()
        self.tool_ctx = toolkit.ToolContext(
            self.root, auto_approve=True, index=self.index, memory=self.memory,
        )
        self.execution_engine = ExecutionEngine(
            self.root, ctx=self.tool_ctx, memory=self.memory, index=self.index,
        )

    # ---------- helpers ----------
    def safe_path(self, rel):
        ctx = toolkit.ToolContext(self.root)
        return toolkit._safe_path(ctx, rel)

    def rel(self, path):
        return toolkit._rel(self.root, path)

    def _ollama_host(self, override=None):
        return ollama_client.normalize_host(override or self.memory.settings.get("ollama_host") or None)

    def _require_allowed_ollama_host(self, override=None):
        """Return normalized Ollama host or raise ValueError if public host violates local_only."""
        url = self._ollama_host(override)
        if self.memory.settings.get("local_only") and ollama_client.classify_host(url) == "public":
            raise ValueError(
                "Local-only mode is enabled: refusing to contact public remote Ollama endpoint %s." % url
            )
        return url

    def ollama_models_detail(self, base_url=None):
        url = self._require_allowed_ollama_host(base_url)
        models = ollama_client.list_tags(url, timeout=5)
        running_map = {}
        try:
            for r in ollama_client.list_running(url, timeout=3):
                running_map[r["name"]] = r
        except Exception:
            pass
        for m in models:
            run = running_map.get(m["name"])
            m["loaded"] = bool(run)
            m["processor"] = run.get("processor", "") if run else ""
            m["gpu_percent"] = run.get("gpu_percent", 0) if run else 0
            m["context_length"] = run.get("context_length", 0) if run else 0
        return {"url": url, "models": models, "running": list(running_map.values())}

    def start_pull(self, model_name, base_url=None):
        clean = ollama_client.validate_model_name(model_name)
        url = self._ollama_host(base_url)
        job_id = uuid.uuid4().hex[:10]
        job = PullJob(job_id, clean, url)
        with self.lock:
            self.pulls[job_id] = job
            if len(self.pulls) > 30:
                for old_id in list(self.pulls)[: len(self.pulls) - 30]:
                    if self.pulls[old_id].done:
                        self.pulls.pop(old_id, None)

        def worker():
            try:
                ollama_client.pull_model(
                    clean, base_url=url,
                    on_progress=job.update,
                    cancel_event=job.cancel_event,
                )
                with job.lock:
                    job.done = True
                    job.status = "success"
                    job.percent = 100
                with self._models_lock:
                    self.models_cache.pop("ollama", None)
            except Exception as exc:
                with job.lock:
                    job.done = True
                    job.error = redact(str(exc))
                    job.status = "cancelled" if job.cancel_event.is_set() else "error"

        threading.Thread(target=worker, name="pull-" + job_id, daemon=True).start()
        return job.snapshot()

    def state(self):
        settings = dict(self.memory.settings)
        ollama_url = self._ollama_host()
        info = {}
        for name in providers.PROVIDER_ORDER:
            meta = providers.PROVIDERS[name]
            info[name] = {
                "ready": providers.provider_ready(name),
                "default_model": providers.default_model(name),
                "key_env": meta["env_key"],
                "base": ollama_url if name == "ollama" else providers.base_url_for(name),
                "is_local": providers.is_local_provider(name, ollama_url if name == "ollama" else None),
            }
        last = self.memory.recent_tasks(1)
        pref = settings.get("provider") or "auto"
        try:
            resolved = providers.resolve_provider(pref, local_only=bool(settings.get("local_only")))
        except providers.ProviderError:
            resolved = "ollama"
        exec_mode = "local" if providers.is_local_provider(resolved, ollama_url) else "cloud"
        return {
            "root": self.root.name, "root_path": str(self.root),
            "settings": settings, "providers": info,
            "execution_mode": exec_mode,
            "ollama_host_scope": ollama_client.classify_host(ollama_url),
            "last_stats": (last[0].get("stats") if last else None),
            "tool_count": len(toolkit.TOOLS),
            "version": version.__version__,
            "memory_stats": self.memory.stats(),
            "cache": providers.CACHE.stats(),
        }

    def list_files(self, limit=4000):
        entries = []
        for current, dirs, names in os.walk(self.root):
            dirs[:] = sorted(d for d in dirs if d not in TREE_SKIP and not d.startswith("."))
            for name in sorted(names):
                if name.endswith((".pyc", ".min.js", ".map")) or name.startswith("."):
                    continue
                full = Path(current) / name
                rel = self.rel(full)
                try:
                    size = full.stat().st_size
                except OSError:
                    size = 0
                entries.append({"path": rel, "size": size, "lang": toolkit.language_of(rel)})
                if len(entries) >= limit:
                    return entries
        return sorted(entries, key=lambda e: e["path"])

    def read_file(self, rel):
        full = self.safe_path(rel)
        if not full.is_file():
            raise ValueError("File does not exist.")
        data = full.read_bytes()
        if b"\x00" in data[:4096]:
            raise ValueError("Binary files cannot be opened here.")
        if len(data) > MAX_FILE_VIEW:
            raise ValueError("File is too large to open (limit 1 MB).")
        try:
            mtime = full.stat().st_mtime
        except OSError:
            mtime = 0
        return {
            "path": self.rel(full),
            "content": data.decode("utf-8", errors="replace"),
            "lang": toolkit.language_of(rel),
            "mtime": mtime,
            "size": len(data),
        }

    def _parse_diagnostics(self, warning):
        """Extract structured [{line, message, severity}] diagnostics from check_syntax_content."""
        if not warning:
            return []
        line = None
        m = re.search(r"\bline\s+(\d+)\b", str(warning), re.IGNORECASE)
        if m:
            try:
                line = int(m.group(1))
            except ValueError:
                line = None
        return [{"line": line, "message": str(warning)[:400], "severity": "error"}]

    def save_file(self, rel, content):
        if not isinstance(content, str):
            raise ValueError("Content must be text.")
        if len(content.encode("utf-8")) > MAX_FILE_VIEW:
            raise ValueError("File is too large to save (limit 1 MB).")
        full = self.safe_path(rel)
        if full == self.root or full.is_dir():
            raise ValueError("Path is a folder.")
        ctx = toolkit.ToolContext(self.root, auto_approve=True)
        if full.exists():
            toolkit._backup(ctx, full)
        toolkit._atomic_write_text(full, content)
        warning = toolkit.check_syntax_content(full, content)
        self.index.invalidate()
        return {
            "saved": True, "path": self.rel(full), "warning": warning,
            "diagnostics": self._parse_diagnostics(warning),
            "bytes": len(content.encode("utf-8")),
        }

    def format_content(self, rel, content):
        """Safe offline formatting without external dependencies."""
        if not isinstance(content, str):
            raise ValueError("Content must be text.")
        full = self.safe_path(rel)
        ext = full.suffix.lower()
        note = "Trimmed trailing whitespace and normalized newlines."
        if ext == ".json":
            try:
                parsed = json.loads(content)
                formatted = json.dumps(parsed, indent=2, ensure_ascii=False) + "\n"
                note = "Formatted JSON (2-space indent)."
            except ValueError as exc:
                return {"ok": False, "content": content, "error": "Invalid JSON: %s" % exc,
                        "diagnostics": self._parse_diagnostics(str(exc))}
        else:
            lines = content.replace("\r\n", "\n").replace("\r", "\n").split("\n")
            formatted = "\n".join(line.rstrip() for line in lines)
            if formatted and not formatted.endswith("\n"):
                formatted += "\n"
        warning = toolkit.check_syntax_content(full, formatted)
        return {
            "ok": not bool(warning),
            "content": formatted,
            "changed": formatted != content,
            "note": note,
            "warning": warning,
            "diagnostics": self._parse_diagnostics(warning),
        }

    def git_status(self):
        """Return structured git branch + changed file list for Code Studio."""
        ctx = toolkit.ToolContext(self.root, auto_approve=True)
        try:
            out, code = toolkit._git(ctx, ["status", "--porcelain", "-b"])
        except Exception:
            return {"is_git": False, "branch": "", "files": []}
        if code != 0 or not out:
            return {"is_git": False, "branch": "", "files": []}
        lines = [ln for ln in out.splitlines() if ln.strip() and "(no output)" not in ln]
        branch = ""
        files = []
        for ln in lines:
            if ln.startswith("## "):
                branch = ln[3:].split("...")[0].strip()
                continue
            if len(ln) >= 4:
                code_str = ln[:2].strip() or "M"
                path = ln[3:].strip()
                if " -> " in path:
                    path = path.split(" -> ", 1)[1].strip()
                status_label = (
                    "untracked" if "?" in code_str else
                    "added" if "A" in code_str else
                    "deleted" if "D" in code_str else
                    "renamed" if "R" in code_str else "modified"
                )
                files.append({"path": path, "code": code_str, "status": status_label})
        return {"is_git": True, "branch": branch, "files": files}

    def workflows(self):
        """Real engineering workflow templates executed by Forge's Orchestrator."""
        return [
            {"id": "explain-codebase", "title": "Explain Codebase", "mode": "solo",
             "prompt": "Inspect the project structure, entry points, key modules, and architecture. Produce a clear technical overview."},
            {"id": "generate-project", "title": "Generate Project", "mode": "team",
             "prompt": "Design and build a complete working project from this specification:\n"},
            {"id": "implement-feature", "title": "Multi-File Feature", "mode": "team",
             "prompt": "Implement the following feature cleanly across the required modules, with tests and verification:\n"},
            {"id": "debug-app", "title": "Debug Issue", "mode": "solo",
             "prompt": "Reproduce, diagnose the root cause of, and apply the smallest fix for this bug:\n"},
            {"id": "generate-tests", "title": "Generate & Run Tests", "mode": "solo",
             "prompt": "Write comprehensive deterministic tests covering normal behavior, edge cases, and error paths, then run them."},
            {"id": "refactor", "title": "Refactor Code", "mode": "team",
             "prompt": "Refactor the target module to improve clarity and maintainability while preserving exact public behavior and passing tests:\n"},
            {"id": "security-review", "title": "Security Audit", "mode": "team",
             "prompt": "Perform a security audit checking injection, path traversal, SSRF, CSRF, secrets, validation, and approval gates. Report real issues with file and line."},
            {"id": "optimize-perf", "title": "Optimize Performance", "mode": "team",
             "prompt": "Identify real algorithmic, I/O, caching, or memory bottlenecks and propose or apply measurable improvements."},
            {"id": "tech-docs", "title": "Technical Docs", "mode": "solo",
             "prompt": "Write concise, accurate technical documentation covering architecture, APIs, configuration, and usage based strictly on the real code."},
            {"id": "analyze-git", "title": "Analyze Git Changes", "mode": "solo",
             "prompt": "Inspect git status and git diff, summarize what changed, verify behavior, and flag any risks."},
            {"id": "regression-check", "title": "Regression Check", "mode": "solo",
             "prompt": "Use change impact analysis and existing tests to identify potential regressions in recent edits."},
            {"id": "explain-error", "title": "Explain Error & Fix", "mode": "solo",
             "prompt": "Explain this error/stack trace, identify the likely root cause in the codebase, and suggest a targeted fix:\n"},
        ]

    def list_models(self, provider):
        if provider not in providers.PROVIDERS:
            raise ValueError("Unknown provider.")
        if provider == "ollama":
            return providers.list_models("ollama", base_url=self._ollama_host())
        with self._models_lock:
            cached = self.models_cache.get(provider)
            if cached and time.time() - cached[0] < 60:
                return list(cached[1])
        names = providers.list_models(provider)
        default = providers.default_model(provider)
        if default not in names:
            names = [default] + names
        with self._models_lock:
            self.models_cache[provider] = (time.time(), list(names))
        return names

    def index_overview(self):
        arch = self.index.architecture_summary()
        return {
            "summary": self.index.summary(),
            "architecture": arch,
            "profile": self.index.architecture_profile(),
            "files": self.index.index()[:200],
        }

    # ---------- v1.5 intelligence / execution / routing ----------
    def search_results(self, query, limit=10):
        """Structured search results for the web UI ({path, score, summary})."""
        results = []
        for rel, score, matched in self.index.score_files(query, limit=limit):
            entry = (self.index.files or {}).get(rel) or {}
            symbols = [
                s.get("name") for s in (entry.get("symbols") or [])
                if s.get("kind") in ("class", "def") and s.get("name")
            ]
            doc_lines = str(entry.get("doc") or "").strip().splitlines()
            summary = doc_lines[0][:160] if doc_lines else (
                "Symbols: " + ", ".join(symbols[:6]) if symbols else ""
            )
            results.append({
                "path": rel, "score": round(float(score), 2), "matched": list(matched)[:8],
                "summary": summary, "lang": entry.get("lang", ""), "lines": entry.get("lines", 0),
            })
        return results

    def architecture_overview(self):
        return {
            "profile": self.index.architecture_profile(),
            "summary": self.index.summary(),
            "architecture": self.index.architecture_summary(),
        }

    def knowledge_graph_data(self, limit=180):
        try:
            limit = int(limit)
        except (TypeError, ValueError):
            limit = 180
        limit = max(20, min(300, limit))
        return self.index.knowledge_graph(max_nodes=limit)

    def changed_paths_from_git(self):
        paths = []
        try:
            for item in self.git_status().get("files") or []:
                rel = item.get("path")
                if rel and (self.root / rel).is_file() and rel not in paths:
                    paths.append(rel)
        except Exception:
            pass
        return paths

    def _clean_paths(self, paths):
        out = []
        for raw in paths or []:
            try:
                full = self.safe_path(str(raw))
            except Exception:
                continue
            if full.is_file():
                rel = self.rel(full)
                if rel not in out:
                    out.append(rel)
        return out

    def static_review(self, paths=None):
        rels = self._clean_paths(paths) if paths else self.changed_paths_from_git()
        if not rels:
            return {"findings": [], "summary": summarize_findings([]), "files": [],
                    "note": "No changed or existing files to review."}
        findings = review_changes(self.root, rels, index=self.index)
        return {"findings": findings, "summary": summarize_findings(findings), "files": rels}

    def _manual_engine(self, confirm=False):
        ctx = toolkit.ToolContext(
            self.root, approver=(lambda action, detail, destructive: bool(confirm)),
            auto_approve=True, index=self.index, memory=self.memory,
        )
        return ExecutionEngine(self.root, ctx=ctx, memory=self.memory, index=self.index)

    def run_execution(self, body):
        action = str(body.get("action") or "tests").strip().lower()
        confirm = bool(body.get("confirm"))
        try:
            timeout = max(1, min(600, int(body.get("timeout") or 180)))
        except (TypeError, ValueError):
            timeout = 180
        engine = self._manual_engine(confirm=confirm)
        paths = body.get("paths") or body.get("files") or []
        if not isinstance(paths, list):
            raise ValueError("paths must be a list.")
        if action == "command":
            command = str(body.get("command") or "").strip()
            if not command:
                raise ValueError("Command is empty.")
            if toolkit.is_destructive(command) and not confirm:
                return {"needs_confirm": True, "destructive": True, "action": action,
                        "output": "This command looks destructive. Confirm to run it."}
            result = engine.run_command(command, timeout=timeout, kind="manual")
        elif action == "tests":
            result = engine.run_tests(body.get("command") or None, timeout=timeout)
        elif action == "targeted_tests":
            result = engine.run_targeted_tests(body.get("test_files") or paths, timeout=timeout)
        elif action == "build":
            result = engine.run_build(timeout=timeout)
        elif action == "smoke":
            result = engine.run_smoke(paths, timeout=timeout, explicit_command=body.get("command") or None)
        elif action == "verify":
            changed = self._clean_paths(paths) if paths else self.changed_paths_from_git()
            affected = []
            if changed:
                try:
                    affected = list(self.index.impact_of(changed, max_depth=3).get("affected_tests") or [])[:12]
                except Exception:
                    affected = []
            execution = engine.verify(
                changed=changed, test_files=affected, run_build_if_available=True,
                run_smoke=bool(body.get("smoke")), timeout=timeout,
            )
            review = self.static_review(changed) if changed else {
                "findings": [], "summary": summarize_findings([]), "files": [],
            }
            findings = review.get("findings") or []
            by_severity = (review.get("summary") or {}).get("by_severity") or {}
            ok = bool(execution.get("passed")) and not by_severity.get("critical") and not by_severity.get("high")
            supervisor = {
                "status": "pass" if ok else "fail",
                "passed": ok, "blocking": not ok,
                "executed": bool(execution.get("executed")),
                "reasons": (["Verification passed."] if ok else ["Verification or blocking static findings failed."]),
                "findings_summary": review.get("summary"),
                "verification": {"passed": bool(execution.get("passed")),
                                   "failed_steps": list(execution.get("failed_steps") or [])},
            }
            result = {
                "action": "verify", "passed": ok, "ok": ok,
                "executed": execution.get("executed"), "steps": execution.get("steps"),
                "status": execution.get("status"), "output": execution.get("output"),
                "changed": changed, "affected_tests": affected,
                "findings": findings, "review_summary": review.get("summary"),
                "supervisor": supervisor, "diagnoses": execution.get("diagnoses"),
            }
        else:
            raise ValueError("Unsupported execution action.")
        return redact_deep(result)

    def model_route_info(self, body):
        settings = self.memory.settings
        provider = body.get("provider") or settings.get("provider") or "auto"
        local_only = bool(body.get("local_only", settings.get("local_only", False)))
        base_url = body.get("base_url")
        if not base_url and (local_only or str(provider).lower() == "ollama"):
            base_url = self._ollama_host(str(body.get("host") or "").strip() or None)
        route = route_model(
            provider=provider, model=str(body.get("model") or settings.get("model") or ""),
            base_url=base_url, local_only=local_only,
            task=str(body.get("task") or ""), role=body.get("role") or None,
            settings=settings, hardware_info=hardware.detect_hardware(self.root),
        )
        return redact_deep(route)

    def failure_overview(self, limit=20):
        try:
            limit = max(1, min(100, int(limit)))
        except (TypeError, ValueError):
            limit = 20
        return {
            "failures": dict(self.memory.data.get("failures") or {}),
            "bugs": dict(self.memory.data.get("bugs") or {}),
            "decisions": dict(self.memory.data.get("decisions") or {}),
            "history": self.execution_engine.failure_history(limit=limit),
            "stats": self.memory.stats(),
        }

    def diff_info(self, rel=None):
        """Return real git diff or before/after comparison using git HEAD or .agent/backups."""
        if not rel:
            changed = []
            unified = ""
            is_git = False
            try:
                proc = subprocess.run(
                    ["git", "status", "--porcelain"], cwd=str(self.root),
                    capture_output=True, text=True, timeout=5,
                )
                if proc.returncode == 0:
                    is_git = True
                    for line in proc.stdout.splitlines():
                        if len(line) >= 4:
                            changed.append({"status": line[:2].strip() or "M", "path": line[3:].strip()})
                    dproc = subprocess.run(
                        ["git", "diff", "--no-color"], cwd=str(self.root),
                        capture_output=True, text=True, timeout=8,
                    )
                    unified = dproc.stdout[:120000] if dproc.returncode == 0 else ""
            except Exception:
                pass
            if not is_git:
                bdir = self.root / ".agent" / "backups"
                if bdir.is_dir():
                    seen = set()
                    for p in sorted(bdir.rglob("*"), reverse=True):
                        if p.is_file():
                            rel_b = str(p.relative_to(bdir)).replace("\\", "/")
                            parts = rel_b.split("/", 1)
                            orig = parts[1] if len(parts) == 2 else rel_b
                            if orig not in seen and (self.root / orig).is_file():
                                seen.add(orig)
                                changed.append({"status": "B", "path": orig})
                                if len(changed) >= 40:
                                    break
            return {"is_git": is_git, "files": changed, "unified": redact(unified)}

        target = self.safe_path(rel)
        clean_rel = self.rel(target)
        if not target.is_file():
            raise ValueError("File not found: %s" % clean_rel)
        after = target.read_text(encoding="utf-8", errors="replace")[:120000]
        before = ""
        source = "new"
        try:
            proc = subprocess.run(
                ["git", "show", "HEAD:" + clean_rel], cwd=str(self.root),
                capture_output=True, text=True, timeout=5,
            )
            if proc.returncode == 0:
                before = proc.stdout[:120000]
                source = "git"
        except Exception:
            pass
        if source == "new":
            bdir = self.root / ".agent" / "backups"
            if bdir.is_dir():
                cands = sorted(bdir.glob("*/" + clean_rel), reverse=True)
                if cands and cands[0].is_file():
                    before = cands[0].read_text(encoding="utf-8", errors="replace")[:120000]
                    source = "backup"
        diff_lines = list(difflib.unified_diff(
            before.splitlines(), after.splitlines(),
            fromfile="a/" + clean_rel, tofile="b/" + clean_rel, lineterm="",
        ))
        return {
            "path": clean_rel,
            "source": source,
            "before": redact(before),
            "after": redact(after),
            "unified": redact("\n".join(diff_lines)[:120000]),
        }

    def search_symbols(self, query, limit=40):
        """Cross-file symbol search backed by CodeIndex, ranked before truncation."""
        q = (query or "").strip().lower()
        self.index.refresh()
        hits = []
        with self.index._lock:
            for rel, entry in sorted(self.index.files.items()):
                for sym in entry.get("symbols") or []:
                    name = str(sym.get("name") or "")
                    if not name:
                        continue
                    name_low = name.lower()
                    if q and q not in name_low and q not in rel.lower():
                        continue
                    rank = (
                        0 if (q and name_low == q) else
                        1 if (q and name_low.startswith(q)) else
                        2 if (q and q in name_low) else 3
                    )
                    hits.append((
                        rank, name_low, rel,
                        {
                            "path": rel,
                            "name": name,
                            "kind": sym.get("kind") or "symbol",
                            "line": int(sym.get("line") or 1),
                            "signature": sym.get("signature") or "",
                        },
                    ))
                    if len(hits) >= 2000:
                        break
        hits.sort(key=lambda item: (item[0], item[1], item[2]))
        return [item[3] for item in hits[:limit]]

    def project_grep(self, query, limit=60):
        """Fast, binary-safe, secret-redacted project-wide literal text search."""
        q = (query or "").strip()
        if not q:
            return []
        q_low = q.lower()
        self.index.refresh()
        hits = []
        with self.index._lock:
            rels = sorted(self.index.files.keys())
        for rel in rels:
            full = self.root / rel
            if not full.is_file():
                continue
            try:
                if full.stat().st_size > 250000:
                    continue
                raw = full.read_bytes()
                if b"\x00" in raw[:4096]:
                    continue
                text = raw.decode("utf-8", errors="replace")
            except OSError:
                continue
            for n, line in enumerate(text.splitlines(), 1):
                if q_low in line.lower():
                    hits.append({"path": rel, "line": n, "text": redact(line.strip()[:200])})
                    if len(hits) >= limit:
                        return hits
        return hits

    def file_history(self, rel, limit=15):
        """Return real file change history via git log or .agent/backups fallback."""
        target = self.safe_path(rel)
        clean_rel = self.rel(target)
        entries = []
        try:
            proc = subprocess.run(
                ["git", "log", "-n", str(int(limit)), "--pretty=format:%h|%at|%s", "--", clean_rel],
                cwd=str(self.root), capture_output=True, text=True, timeout=5,
            )
            if proc.returncode == 0 and proc.stdout.strip():
                for line in proc.stdout.splitlines():
                    parts = line.split("|", 2)
                    if len(parts) == 3:
                        entries.append({
                            "source": "git", "ref": parts[0],
                            "timestamp": int(parts[1]) if parts[1].isdigit() else 0,
                            "summary": redact(parts[2])[:200],
                        })
        except Exception:
            pass
        if not entries:
            bdir = self.root / ".agent" / "backups"
            if bdir.is_dir():
                for cand in sorted(bdir.glob("*/" + clean_rel), reverse=True)[:limit]:
                    try:
                        entries.append({
                            "source": "backup", "ref": cand.parent.name,
                            "timestamp": int(cand.stat().st_mtime),
                            "summary": "Local backup snapshot (%d bytes)" % cand.stat().st_size,
                        })
                    except OSError:
                        continue
        return {"path": clean_rel, "entries": entries}

    def refactor_rename(self, rel, old_name, new_name, apply_change=False):
        """Safe whole-word identifier rename inside a validated project file."""
        old_id = str(old_name or "").strip()
        new_id = str(new_name or "").strip()
        if not re.match(r"^[A-Za-z_][A-Za-z0-9_]*$", old_id) or not re.match(r"^[A-Za-z_][A-Za-z0-9_]*$", new_id):
            raise ValueError("Both old_name and new_name must be valid identifiers.")
        if old_id == new_id:
            raise ValueError("New name must differ from old name.")
        full = self.safe_path(rel)
        if not full.is_file():
            raise ValueError("File does not exist.")
        raw = full.read_bytes()
        if b"\x00" in raw[:4096]:
            raise ValueError("Binary files cannot be refactored.")
        if len(raw) > MAX_FILE_VIEW:
            raise ValueError("File is too large to refactor (limit 1 MB).")
        text = raw.decode("utf-8", errors="replace")
        rx = re.compile(r"(?<![A-Za-z0-9_])" + re.escape(old_id) + r"(?![A-Za-z0-9_])")
        updated, count = rx.subn(new_id, text)
        if count == 0:
            return {"ok": True, "path": self.rel(full), "count": 0, "applied": False, "warning": ""}
        warning = toolkit.check_syntax_content(full, updated)
        if warning:
            return {
                "ok": False, "path": self.rel(full), "count": count, "applied": False,
                "warning": warning, "diagnostics": self._parse_diagnostics(warning),
            }
        if apply_change:
            ctx = toolkit.ToolContext(self.root, auto_approve=True)
            toolkit._backup(ctx, full)
            toolkit._atomic_write_text(full, updated)
            self.index.invalidate()
        diff_lines = list(difflib.unified_diff(
            text.splitlines(), updated.splitlines(),
            fromfile="a/" + self.rel(full), tofile="b/" + self.rel(full), lineterm="",
        ))
        return {
            "ok": True, "path": self.rel(full), "count": count,
            "applied": bool(apply_change), "warning": "",
            "diff": redact("\n".join(diff_lines)[:20000]),
        }

    def start_task(self, body):
        message = (body.get("message") or "").strip()
        if not message:
            raise ValueError("Message is empty.")
        if len(message) > 20000:
            raise ValueError("Message is too long.")
        # Optional workspace file attachments (validated, bounded, secret-redacted)
        attached = body.get("context_files") or []
        if isinstance(attached, list) and attached:
            ctx_parts = []
            for raw_rel in attached[:6]:
                try:
                    p = self.safe_path(str(raw_rel))
                    if p.is_file() and p.stat().st_size <= 200000:
                        rel_name = self.rel(p)
                        snippet = redact(p.read_text(encoding="utf-8", errors="replace")[:12000])
                        ctx_parts.append("### %s\n```\n%s\n```" % (rel_name, snippet))
                except Exception:
                    continue
            if ctx_parts:
                message = message + "\n\nAttached workspace files for reference:\n" + "\n\n".join(ctx_parts)
        settings = self.memory.settings
        mode = body.get("mode") or settings.get("mode") or "auto"
        if mode not in ("solo", "team", "auto"):
            mode = "auto"
        resume_task_id = str(body.get("resume_task_id") or "").strip() or None
        provider = body.get("provider") or settings.get("provider") or "auto"
        local_only = bool(body.get("local_only", settings.get("local_only", False)))
        try:
            resolved = providers.resolve_provider(provider, local_only=local_only)
        except providers.ProviderError as exc:
            raise ValueError(str(exc))
        if local_only and resolved == "ollama":
            target_host = self._ollama_host()
            if ollama_client.classify_host(target_host) == "public":
                raise ValueError(
                    "Local-only privacy mode rejected public remote Ollama endpoint %s. "
                    "Use localhost or a private LAN address, or disable Local-only mode." % target_host
                )
        if not providers.provider_ready(resolved):
            env = providers.PROVIDERS[resolved]["env_key"]
            raise ValueError("Provider %s is not configured. Set %s on the server." % (resolved, env))
        model = (body.get("model") or "").strip() or None
        if model is None and settings.get("model") and body.get("provider") in (None, "", settings.get("provider")):
            model = settings.get("model") or None
        auto_approve = bool(body.get("auto_approve", settings.get("auto_approve", False)))
        try:
            max_steps = max(1, min(60, int(body.get("max_steps") or settings.get("max_steps") or 25)))
        except (TypeError, ValueError):
            max_steps = 25
        try:
            max_repairs = max(0, min(5, int(body.get("max_repairs") if body.get("max_repairs") is not None else settings.get("max_repairs", 2))))
        except (TypeError, ValueError):
            max_repairs = 2
        task_id = uuid.uuid4().hex[:10]
        state = TaskState(task_id, message, mode)
        with self.lock:
            self.tasks[task_id] = state
            if len(self.tasks) > 60:
                for old_id in list(self.tasks)[: len(self.tasks) - 60]:
                    if self.tasks[old_id].status != "running":
                        self.tasks.pop(old_id, None)
        thread = threading.Thread(
            target=self._run_task,
            args=(state, resolved, model, auto_approve, max_steps, max_repairs, local_only, resume_task_id),
            name="task-" + task_id, daemon=True,
        )
        thread.start()
        return state

    def cancel_task(self, task_id):
        with self.lock:
            state = self.tasks.get(task_id)
        if not state:
            raise ValueError("Unknown task id.")
        state.cancel_event.set()
        state.cancel_all_pending()
        state.add("notice", message="Cancellation requested.")
        return {"ok": True, "task_id": task_id}

    def _run_task(self, state, provider, model, auto_approve, max_steps, max_repairs, local_only=False, resume_task_id=None):
        def approver(action, detail, destructive):
            if state.cancel_event.is_set():
                return False
            rid = uuid.uuid4().hex[:8]
            event = threading.Event()
            state.set_pending(rid, event)
            state.add("approval_request", request_id=rid, action=action, detail=redact(detail), destructive=destructive)
            ok = event.wait(timeout=900)
            state.pop_pending(rid)
            allowed = bool(ok and state.pop_approval(rid))
            state.add("approval_result", request_id=rid, allowed=allowed)
            return allowed

        try:
            self.memory.update_settings(
                provider=provider, model=model or "", mode=state.mode,
                auto_approve=auto_approve, max_steps=max_steps, max_repairs=max_repairs,
                local_only=local_only,
            )
        except Exception:
            pass
        ollama_url = self._ollama_host() if provider == "ollama" else None
        exec_mode = "local" if providers.is_local_provider(provider, ollama_url) else "cloud"
        state.add("task_start", task_id=state.id, task=state.prompt, mode=state.mode,
                  provider=provider, model=model, execution=exec_mode, local_only=local_only)
        try:
            orch = Orchestrator(
                self.root, provider=provider, model=model, mode=state.mode,
                approver=approver, auto_approve=auto_approve, max_steps=max_steps,
                max_repairs=max_repairs, on_event=state.add, stream=True,
                memory=self.memory, index=self.index, cancel_event=state.cancel_event,
                base_url=ollama_url, local_only=local_only,
            )
            report = orch.run(state.prompt, resume_task_id=resume_task_id)
            state.report = report
            state.status = "done"
        except Exception as exc:
            state.error = redact("%s: %s" % (type(exc).__name__, exc))
            state.status = "error"
            state.add("task_error", message=state.error, trace=redact(traceback.format_exc()[-2000:]))
        finally:
            state.cancel_all_pending()

    def run_terminal(self, body):
        command = (body.get("command") or "").strip()
        if not command:
            raise ValueError("Command is empty.")
        if len(command) > 4000:
            raise ValueError("Command is too long.")
        confirm = bool(body.get("confirm"))
        destructive = toolkit.is_destructive(command)
        if destructive and not confirm:
            return {
                "needs_confirm": True, "destructive": True,
                "output": "This command looks destructive. Confirm to run it.",
            }
        ctx = toolkit.ToolContext(
            self.root, auto_approve=True,
            approver=(lambda action, detail, d: True) if confirm else None,
        )
        output = redact(toolkit.run_command(ctx, command, timeout=120))
        return {"output": output, "needs_confirm": False}

    def task_snapshot(self, task_id, since=0):
        with self.lock:
            state = self.tasks.get(task_id)
        if not state:
            raise ValueError("Unknown task id.")
        return state.snapshot_meta(since)


def _is_same_origin(origin_header, host_header):
    """Return True if Origin matches Host (CSRF protection)."""
    if not origin_header:
        return True
    parsed = urlparse(origin_header)
    if parsed.scheme not in ("http", "https"):
        return False
    origin_host = (parsed.netloc or "").lower()
    req_host = (host_header or "").lower()
    if not origin_host or not req_host:
        return False
    return origin_host == req_host


def make_handler(app, quiet=True, bound_host="127.0.0.1"):
    enforce_loopback_host = bound_host in LOOPBACK_HOSTS

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt, *args):
            if not quiet:
                super().log_message(fmt, *args)

        def _security_headers(self):
            self.send_header("x-content-type-options", "nosniff")
            self.send_header("x-frame-options", "DENY")
            self.send_header("referrer-policy", "no-referrer")
            self.send_header("content-security-policy", CSP_HEADER)

        def _check_request_origin(self, is_post=False):
            host = (self.headers.get("host") or "").strip()
            if enforce_loopback_host and host:
                host_only = host.split(":")[0].lower() if not host.startswith("[") else host.split("]")[0].lower() + "]"
                if host_only not in LOOPBACK_HOSTS:
                    self.send_json(403, {"error": "Invalid Host header."})
                    return False
            if is_post:
                origin = (self.headers.get("origin") or "").strip()
                if origin and not _is_same_origin(origin, host):
                    self.send_json(403, {"error": "Cross-origin POST rejected."})
                    return False
            return True

        # ---------- responses ----------
        def send_json(self, status, data):
            body = json.dumps(data, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("content-type", "application/json; charset=utf-8")
            self.send_header("content-length", str(len(body)))
            self.send_header("cache-control", "no-store")
            self._security_headers()
            self.end_headers()
            self.wfile.write(body)

        def send_bytes(self, status, body, ctype):
            self.send_response(status)
            self.send_header("content-type", ctype)
            self.send_header("content-length", str(len(body)))
            self.send_header("cache-control", "no-store")
            self._security_headers()
            self.end_headers()
            self.wfile.write(body)

        def read_json(self):
            ctype = (self.headers.get("content-type") or "").split(";")[0].strip().lower()
            if ctype and ctype != "application/json":
                raise ValueError("Content-Type must be application/json.")
            try:
                length = int(self.headers.get("content-length") or 0)
            except ValueError:
                length = 0
            if length < 0 or length > MAX_BODY:
                raise ValueError("Request body is too large.")
            raw = self.rfile.read(length) if length else b"{}"
            try:
                data = json.loads(raw.decode("utf-8") or "{}")
            except ValueError:
                raise ValueError("Bad JSON body.")
            if not isinstance(data, dict):
                raise ValueError("JSON body must be an object.")
            return data

        def query(self):
            return parse_qs(urlparse(self.path).query)

        # ---------- static ----------
        def serve_static(self, name):
            name = name.lstrip("/") or "index.html"
            if "/" in name or "\\" in name or name.startswith(".") or ".." in name or name not in ("index.html", "app.js", "style.css"):
                self.send_json(404, {"error": "Not found"})
                return
            path = WEB_DIR / name
            if not path.is_file():
                self.send_json(404, {"error": "Not found"})
                return
            ctype = mimetypes.guess_type(str(path))[0] or "application/octet-stream"
            if ctype.startswith("text/") or ctype in ("application/javascript", "application/json"):
                ctype += "; charset=utf-8"
            self.send_bytes(200, path.read_bytes(), ctype)

        # ---------- routes ----------
        def do_GET(self):
            if not self._check_request_origin(is_post=False):
                return
            parsed = urlparse(self.path)
            route = parsed.path
            try:
                if route == "/favicon.ico":
                    self.send_response(204)
                    self.send_header("content-length", "0")
                    self._security_headers()
                    self.end_headers()
                    return
                if route in ("/", "/index.html"):
                    return self.serve_static("index.html")
                if route in ("/app.js", "/style.css"):
                    return self.serve_static(route[1:])
                if route == "/api/state":
                    return self.send_json(200, app.state())
                if route == "/api/files":
                    return self.send_json(200, {"files": app.list_files()})
                if route == "/api/file":
                    rel = (self.query().get("path") or [""])[0]
                    if not rel:
                        raise ValueError("Missing path.")
                    return self.send_json(200, app.read_file(rel))
                if route == "/api/diff":
                    rel = (self.query().get("path") or [""])[0].strip() or None
                    return self.send_json(200, app.diff_info(rel))
                if route == "/api/git/status":
                    return self.send_json(200, app.git_status())
                if route == "/api/workflows":
                    return self.send_json(200, {"workflows": app.workflows()})
                if route == "/api/checkpoints":
                    return self.send_json(200, {"checkpoints": app.memory.list_checkpoints(15)})
                if route == "/api/symbols":
                    q = (self.query().get("q") or [""])[0].strip()
                    return self.send_json(200, {"symbols": app.search_symbols(q, limit=40)})
                if route == "/api/grep":
                    q = (self.query().get("q") or [""])[0].strip()
                    if not q:
                        raise ValueError("Missing query.")
                    return self.send_json(200, {"hits": app.project_grep(q, limit=60)})
                if route == "/api/history":
                    rel = (self.query().get("path") or [""])[0].strip()
                    if not rel:
                        raise ValueError("Missing path.")
                    return self.send_json(200, app.file_history(rel, limit=15))
                if route == "/api/models":
                    provider = (self.query().get("provider") or ["auto"])[0]
                    local_only = bool(app.memory.settings.get("local_only", False))
                    try:
                        provider = providers.resolve_provider(provider, local_only=local_only)
                    except providers.ProviderError as exc:
                        return self.send_json(400, {"error": str(exc)})
                    return self.send_json(200, {"provider": provider, "models": app.list_models(provider), "local_only": local_only})
                if route == "/api/hardware":
                    hw = hardware.detect_hardware(app.root)
                    return self.send_json(200, {"hardware": hw, "recommendations": hardware.recommend_for_hardware(hw)})
                if route == "/api/ollama/status":
                    host = (self.query().get("host") or [""])[0].strip() or None
                    return self.send_json(200, ollama_client.status(app._require_allowed_ollama_host(host)))
                if route == "/api/ollama/models":
                    host = (self.query().get("host") or [""])[0].strip() or None
                    allowed = app._require_allowed_ollama_host(host)
                    try:
                        return self.send_json(200, app.ollama_models_detail(allowed))
                    except Exception as exc:
                        return self.send_json(503, {"error": ollama_client.friendly_error(exc, allowed), "models": [], "running": []})
                if route == "/api/ollama/running":
                    host = (self.query().get("host") or [""])[0].strip() or None
                    allowed = app._require_allowed_ollama_host(host)
                    try:
                        return self.send_json(200, {"running": ollama_client.list_running(allowed)})
                    except Exception as exc:
                        return self.send_json(503, {"error": ollama_client.friendly_error(exc, allowed), "running": []})
                if route == "/api/ollama/show":
                    name = (self.query().get("name") or [""])[0].strip()
                    if not name:
                        raise ValueError("Missing model name.")
                    host = (self.query().get("host") or [""])[0].strip() or None
                    allowed = app._require_allowed_ollama_host(host)
                    try:
                        return self.send_json(200, ollama_client.show_model(name, base_url=allowed))
                    except ollama_client.OllamaError as exc:
                        raise ValueError(str(exc))
                if route == "/api/ollama/pull":
                    job_id = (self.query().get("id") or [""])[0].strip()
                    with app.lock:
                        job = app.pulls.get(job_id)
                    if not job:
                        raise ValueError("Unknown pull job id.")
                    return self.send_json(200, job.snapshot())
                if route == "/api/search":
                    q = (self.query().get("q") or [""])[0].strip()
                    if not q:
                        raise ValueError("Missing query.")
                    results = app.search_results(q, limit=10)
                    return self.send_json(200, {
                        "results": results,
                        "matches": results,
                        "text": app.index.search_text(q, limit=10),
                    })
                if route == "/api/index":
                    return self.send_json(200, app.index_overview())
                if route == "/api/architecture":
                    return self.send_json(200, app.architecture_overview())
                if route == "/api/graph":
                    limit = (self.query().get("limit") or ["180"])[0]
                    return self.send_json(200, {"graph": app.knowledge_graph_data(limit)})
                if route == "/api/review":
                    q = self.query()
                    paths = list(q.get("path") or [])
                    csv_paths = (q.get("paths") or [""])[0].strip()
                    if csv_paths:
                        paths.extend(p.strip() for p in csv_paths.split(",") if p.strip())
                    return self.send_json(200, app.static_review(paths or None))
                if route == "/api/failures":
                    return self.send_json(200, app.failure_overview())
                if route == "/api/model/route":
                    q = self.query()
                    return self.send_json(200, app.model_route_info({
                        "provider": (q.get("provider") or [""])[0],
                        "model": (q.get("model") or [""])[0],
                        "role": (q.get("role") or [""])[0],
                        "task": (q.get("task") or [""])[0],
                    }))
                if route == "/api/impact":
                    rel = (self.query().get("path") or [""])[0].strip()
                    if not rel:
                        raise ValueError("Missing path.")
                    app.safe_path(rel)
                    return self.send_json(200, app.index.impact_of([rel]))
                if route == "/api/memory":
                    return self.send_json(200, {
                        "notes": dict(app.memory.data.get("notes") or {}),
                        "architecture": app.memory.get_architecture(),
                        "preferences": dict(app.memory.data.get("preferences") or {}),
                        "decisions": dict(app.memory.data.get("decisions") or {}),
                        "bugs": dict(app.memory.data.get("bugs") or {}),
                        "failures": dict(app.memory.data.get("failures") or {}),
                        "stats": app.memory.stats(),
                    })
                if route == "/api/stats":
                    return self.send_json(200, {
                        "index": app.index.summary(),
                        "cache": providers.CACHE.stats(),
                        "memory": app.memory.stats(),
                        "version": version.__version__,
                    })
                if route == "/api/tasks":
                    return self.send_json(200, {
                        "tasks": app.memory.recent_tasks(30),
                        "notes": app.memory.notes_text(),
                    })
                if route == "/api/task":
                    q = self.query()
                    task_id = (q.get("id") or [""])[0]
                    try:
                        since = int((q.get("since") or ["0"])[0])
                    except ValueError:
                        since = 0
                    return self.send_json(200, app.task_snapshot(task_id, since))
                self.send_json(404, {"error": "Not found"})
            except ValueError as exc:
                self.send_json(400, {"error": redact(str(exc))})
            except Exception as exc:
                self.send_json(500, {"error": redact("%s: %s" % (type(exc).__name__, exc))})

        def do_POST(self):
            if not self._check_request_origin(is_post=True):
                return
            route = urlparse(self.path).path
            try:
                body = self.read_json()
                if route == "/api/chat":
                    state = app.start_task(body)
                    return self.send_json(200, {"task_id": state.id, "mode": state.mode})
                if route == "/api/cancel":
                    task_id = str(body.get("task_id") or "")
                    if not task_id:
                        raise ValueError("Missing task_id.")
                    return self.send_json(200, app.cancel_task(task_id))
                if route == "/api/approve":
                    task_id = body.get("task_id") or ""
                    rid = body.get("request_id") or ""
                    with app.lock:
                        state = app.tasks.get(task_id)
                    if not state:
                        raise ValueError("Unknown task id.")
                    if not state.resolve_approval(rid, bool(body.get("allow"))):
                        return self.send_json(200, {"ok": True, "note": "Request already resolved."})
                    return self.send_json(200, {"ok": True})
                if route == "/api/file":
                    rel = body.get("path") or ""
                    if not rel:
                        raise ValueError("Missing path.")
                    return self.send_json(200, app.save_file(rel, body.get("content", "")))
                if route == "/api/format":
                    rel = body.get("path") or ""
                    if not rel:
                        raise ValueError("Missing path.")
                    return self.send_json(200, app.format_content(rel, body.get("content", "")))
                if route == "/api/checkpoints/delete":
                    tid = str(body.get("task_id") or "").strip()
                    if not tid:
                        raise ValueError("Missing task_id.")
                    deleted = app.memory.clear_checkpoint(tid)
                    return self.send_json(200, {"ok": True, "deleted": deleted, "task_id": tid})
                if route == "/api/refactor/rename":
                    rel = body.get("path") or ""
                    if not rel:
                        raise ValueError("Missing path.")
                    return self.send_json(200, app.refactor_rename(
                        rel, body.get("old_name"), body.get("new_name"), apply_change=bool(body.get("apply")),
                    ))
                if route == "/api/ollama/recommend_model":
                    host = str(body.get("host") or "").strip() or None
                    allowed = app._require_allowed_ollama_host(host)
                    complexity = str(body.get("complexity") or "moderate").strip().lower()
                    hw = hardware.detect_hardware(app.root)
                    installed = []
                    try:
                        installed = ollama_client.list_tags(allowed, timeout=5)
                    except Exception:
                        installed = []
                    return self.send_json(200, hardware.select_best_model_for_task(complexity, installed, hw))
                if route == "/api/review":
                    paths = body.get("paths") or body.get("files") or ([body.get("path")] if body.get("path") else None)
                    if paths is not None and not isinstance(paths, list):
                        raise ValueError("paths must be a list.")
                    return self.send_json(200, app.static_review(paths))
                if route == "/api/execute":
                    return self.send_json(200, app.run_execution(body))
                if route == "/api/model/route":
                    return self.send_json(200, app.model_route_info(body))
                if route == "/api/terminal":
                    return self.send_json(200, app.run_terminal(body))
                if route == "/api/memory":
                    action = str(body.get("action") or "save").strip().lower()
                    key = str(body.get("key") or "").strip()
                    value = body.get("value")
                    bucket = str(body.get("bucket") or "").strip().lower()
                    bucket_map = {"decision": "decisions", "decisions": "decisions",
                                  "bug": "bugs", "bugs": "bugs",
                                  "failure": "failures", "failures": "failures"}
                    if action == "save":
                        if not key or value is None:
                            raise ValueError("key and value are required.")
                        app.memory.set_note(key, str(value))
                    elif action == "arch":
                        if not key or value is None:
                            raise ValueError("key and value are required.")
                        app.memory.set_architecture(key, str(value))
                    elif action == "prefer":
                        if not key or value is None:
                            raise ValueError("key and value are required.")
                        app.memory.set_preference(key, str(value))
                    elif action in bucket_map:
                        if not key or value is None:
                            raise ValueError("key and value are required.")
                        app.memory.set_engineering(bucket_map[action], key, str(value))
                    elif action == "delete":
                        if not key:
                            raise ValueError("key is required.")
                        if bucket in bucket_map:
                            app.memory.delete_engineering(bucket_map[bucket], key)
                        elif bucket == "architecture":
                            app.memory.delete_architecture(key)
                        elif bucket == "preferences":
                            app.memory.delete_preference(key)
                        else:
                            app.memory.delete_note(key)
                    elif action == "delete_engineering":
                        if not key or bucket not in bucket_map:
                            raise ValueError("bucket and key are required.")
                        app.memory.delete_engineering(bucket_map[bucket], key)
                    else:
                        raise ValueError("Unsupported memory action.")
                    return self.send_json(200, {
                        "ok": True,
                        "notes": dict(app.memory.data.get("notes") or {}),
                        "architecture": app.memory.get_architecture(),
                        "preferences": dict(app.memory.data.get("preferences") or {}),
                        "decisions": dict(app.memory.data.get("decisions") or {}),
                        "bugs": dict(app.memory.data.get("bugs") or {}),
                        "failures": dict(app.memory.data.get("failures") or {}),
                        "stats": app.memory.stats(),
                    })
                if route == "/api/ollama/pull":
                    model_name = str(body.get("name") or body.get("model") or "").strip()
                    if not model_name:
                        raise ValueError("Missing model name.")
                    host = str(body.get("host") or "").strip() or None
                    allowed = app._require_allowed_ollama_host(host)
                    try:
                        return self.send_json(200, app.start_pull(model_name, allowed))
                    except ollama_client.OllamaError as exc:
                        raise ValueError(str(exc))
                if route == "/api/ollama/pull/cancel":
                    job_id = str(body.get("id") or "").strip()
                    with app.lock:
                        job = app.pulls.get(job_id)
                    if not job:
                        raise ValueError("Unknown pull job id.")
                    job.cancel_event.set()
                    return self.send_json(200, {"ok": True, "id": job_id})
                if route == "/api/ollama/load":
                    model_name = str(body.get("name") or body.get("model") or "").strip()
                    if not model_name:
                        raise ValueError("Missing model name.")
                    host = str(body.get("host") or "").strip() or None
                    allowed = app._require_allowed_ollama_host(host)
                    keep_alive = body.get("keep_alive") if body.get("keep_alive") is not None else (app.memory.settings.get("ollama_keep_alive") or "5m")
                    num_ctx = body.get("num_ctx") if body.get("num_ctx") is not None else (app.memory.settings.get("ollama_num_ctx") or None)
                    try:
                        return self.send_json(200, ollama_client.load_model(
                            model_name, base_url=allowed, keep_alive=keep_alive, num_ctx=num_ctx
                        ))
                    except ollama_client.OllamaError as exc:
                        raise ValueError(str(exc))
                if route == "/api/ollama/unload":
                    model_name = str(body.get("name") or body.get("model") or "").strip()
                    if not model_name:
                        raise ValueError("Missing model name.")
                    host = str(body.get("host") or "").strip() or None
                    allowed = app._require_allowed_ollama_host(host)
                    try:
                        return self.send_json(200, ollama_client.unload_model(
                            model_name, base_url=allowed
                        ))
                    except ollama_client.OllamaError as exc:
                        raise ValueError(str(exc))
                if route == "/api/ollama/delete":
                    model_name = str(body.get("name") or body.get("model") or "").strip()
                    if not model_name:
                        raise ValueError("Missing model name.")
                    if not body.get("confirm"):
                        return self.send_json(200, {"needs_confirm": True, "name": model_name})
                    host = str(body.get("host") or "").strip() or None
                    allowed = app._require_allowed_ollama_host(host)
                    try:
                        res = ollama_client.delete_model(model_name, base_url=allowed)
                        with app._models_lock:
                            app.models_cache.pop("ollama", None)
                        return self.send_json(200, res)
                    except ollama_client.OllamaError as exc:
                        raise ValueError(str(exc))
                if route == "/api/ollama/generate":
                    model_name = str(body.get("model") or "").strip()
                    prompt = str(body.get("prompt") or "")
                    if not model_name or not prompt:
                        raise ValueError("model and prompt are required.")
                    allowed = app._require_allowed_ollama_host(str(body.get("host") or "").strip() or None)
                    settings = app.memory.settings
                    opts = {"num_predict": int(settings.get("ollama_max_tokens") or 1024)}
                    if settings.get("ollama_temperature") is not None:
                        opts["temperature"] = float(settings["ollama_temperature"])
                    if settings.get("ollama_top_p") is not None:
                        opts["top_p"] = float(settings["ollama_top_p"])
                    if settings.get("ollama_num_ctx"):
                        opts["num_ctx"] = int(settings["ollama_num_ctx"])
                    try:
                        res = ollama_client.generate(
                            model_name, prompt, base_url=allowed,
                            options=opts, keep_alive=settings.get("ollama_keep_alive") or None,
                            timeout=int(settings.get("ollama_timeout") or 300),
                        )
                        return self.send_json(200, res)
                    except ollama_client.OllamaError as exc:
                        raise ValueError(str(exc))
                if route == "/api/settings":
                    allowed = {}
                    if "provider" in body:
                        p = body["provider"]
                        if p != "auto" and p not in providers.PROVIDERS:
                            raise ValueError("Unknown provider.")
                        allowed["provider"] = p
                    if "model" in body:
                        allowed["model"] = str(body["model"] or "")[:200]
                    if "mode" in body:
                        if body["mode"] not in ("solo", "team", "auto"):
                            raise ValueError("Mode must be solo, team, or auto.")
                        allowed["mode"] = body["mode"]
                    if "auto_approve" in body:
                        allowed["auto_approve"] = bool(body["auto_approve"])
                    if "max_steps" in body:
                        allowed["max_steps"] = max(1, min(60, int(body["max_steps"])))
                    if "max_repairs" in body:
                        allowed["max_repairs"] = max(0, min(5, int(body["max_repairs"])))
                    if "ollama_host" in body:
                        raw_host = str(body["ollama_host"] or "").strip()
                        if raw_host and not raw_host.startswith(("http://", "https://")):
                            raw_host = "http://" + raw_host
                        allowed["ollama_host"] = raw_host[:300]
                    if "ollama_temperature" in body:
                        allowed["ollama_temperature"] = max(0.0, min(2.0, float(body["ollama_temperature"])))
                    if "ollama_top_p" in body:
                        allowed["ollama_top_p"] = max(0.05, min(1.0, float(body["ollama_top_p"])))
                    if "ollama_num_ctx" in body:
                        allowed["ollama_num_ctx"] = max(0, min(131072, int(body["ollama_num_ctx"])))
                    if "ollama_max_tokens" in body:
                        allowed["ollama_max_tokens"] = max(128, min(32768, int(body["ollama_max_tokens"])))
                    if "ollama_timeout" in body:
                        allowed["ollama_timeout"] = max(30, min(3600, int(body["ollama_timeout"])))
                    if "ollama_keep_alive" in body:
                        allowed["ollama_keep_alive"] = str(body["ollama_keep_alive"] or "")[:40]
                    if "ollama_parallel" in body:
                        allowed["ollama_parallel"] = max(1, min(8, int(body["ollama_parallel"])))
                    if "ollama_tool_mode" in body:
                        tm = str(body["ollama_tool_mode"] or "auto").lower()
                        if tm not in ("auto", "native", "fallback"):
                            raise ValueError("ollama_tool_mode must be auto, native, or fallback.")
                        allowed["ollama_tool_mode"] = tm
                    if "local_only" in body:
                        allowed["local_only"] = bool(body["local_only"])
                    if "fallback_provider" in body:
                        fp = str(body["fallback_provider"] or "").strip().lower()
                        if fp and fp not in providers.PROVIDERS:
                            raise ValueError("Unknown fallback provider.")
                        allowed["fallback_provider"] = fp
                    if "fallback_model" in body:
                        allowed["fallback_model"] = str(body["fallback_model"] or "")[:200]
                    if "fallback_base_url" in body:
                        allowed["fallback_base_url"] = str(body["fallback_base_url"] or "")[:300]
                    if "allow_local_fallback" in body:
                        allowed["allow_local_fallback"] = bool(body["allow_local_fallback"])
                    if "role_models" in body:
                        rm = body["role_models"]
                        if isinstance(rm, dict):
                            allowed["role_models"] = json.dumps(rm, ensure_ascii=False)[:8000]
                        elif isinstance(rm, str):
                            if rm.strip():
                                parsed_rm = json.loads(rm)
                                if not isinstance(parsed_rm, dict):
                                    raise ValueError("role_models must be a JSON object.")
                            allowed["role_models"] = rm[:8000]
                        else:
                            raise ValueError("role_models must be an object or JSON string.")
                    eff_local = allowed.get("local_only", bool(app.memory.settings.get("local_only", False)))
                    eff_host = allowed.get("ollama_host", app.memory.settings.get("ollama_host") or "")
                    if eff_local and ollama_client.classify_host(eff_host or None) == "public":
                        raise ValueError(
                            "Local-only privacy mode rejects public remote Ollama endpoint %s. "
                            "Use localhost or a private LAN address." % ollama_client.normalize_host(eff_host)
                        )
                    settings = app.memory.update_settings(**allowed)
                    return self.send_json(200, {"settings": settings})
                self.send_json(404, {"error": "Not found"})
            except ValueError as exc:
                self.send_json(400, {"error": redact(str(exc))})
            except Exception as exc:
                self.send_json(500, {"error": redact("%s: %s" % (type(exc).__name__, exc))})

    return Handler


class ReusableHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def make_server(root=".", host="127.0.0.1", port=8765):
    app = App(root)
    server = ReusableHTTPServer((host, port), make_handler(app, bound_host=host))
    server.app = app
    return server


def _open_browser(url):
    try:
        webbrowser.open(url)
    except Exception:
        pass


def serve(root=".", host="127.0.0.1", port=8765, open_browser=False):
    server = make_server(root, host, port)
    app = server.app
    browser_host = "127.0.0.1" if host in ("0.0.0.0", "::", "") else host
    url = "http://%s:%d" % (browser_host, port)
    print("Forge workspace: %s" % url)
    print("Project: %s" % app.root)
    print("Keep this window open. Press Ctrl+C to stop.")
    if open_browser:
        print("Opening %s in your browser..." % url)
        threading.Timer(0.6, _open_browser, args=(url,)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nStopped.")
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    serve(".", "127.0.0.1", int(sys.argv[1]) if len(sys.argv) > 1 else 8765)
