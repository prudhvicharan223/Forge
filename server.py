"""Web workspace server, built on the standard library only.

Serves the single-page UI in web/ and a small JSON API:
  GET  /api/state            settings, providers, stats
  GET  /api/files            project file list
  GET  /api/file?path=       read a file
  POST /api/file             save a file (with backup and syntax warning)
  GET  /api/models?provider= list models known to a provider
  GET  /api/search?q=        code search over the index
  POST /api/settings         save non-secret settings
  GET  /api/tasks            recent task history
  POST /api/chat             start a task; poll /api/task for events
  GET  /api/task?id=&since=  task events and report
  POST /api/approve          allow or deny a pending tool action
  POST /api/terminal         run a shell command typed by the user

Binds to 127.0.0.1 by default. API keys stay in environment variables and are
never sent to the browser.
"""

import json
import mimetypes
import os
import sys
import threading
import time
import traceback
import uuid
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import providers
import tools as toolkit
import version
from codebase import CodeIndex
from memory import Memory
from orchestrator import Orchestrator


def web_dir():
    """Folder that holds the web UI. A frozen build unpacks it to sys._MEIPASS."""
    base = getattr(sys, "_MEIPASS", None)
    return (Path(base) if base else Path(__file__).resolve().parent) / "web"


WEB_DIR = web_dir()
MAX_BODY = 3 * 1024 * 1024
MAX_FILE_VIEW = 1_000_000
TREE_SKIP = {".git", ".agent", "node_modules", "__pycache__", ".venv", "venv", "build", "dist",
             "target", ".pytest_cache", ".mypy_cache", ".gradle", ".idea", ".build-outputs", ".next"}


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
        return self.seq

    def events_since(self, since):
        with self.lock:
            return [e for e in self.events if e["seq"] > since]


class App:
    def __init__(self, root):
        self.root = Path(root).resolve()
        self.memory = Memory(self.root)
        self.index = CodeIndex(self.root)
        self.tasks = {}
        self.lock = threading.Lock()
        self.models_cache = {}

    # ---------- helpers ----------
    def safe_path(self, rel):
        ctx = toolkit.ToolContext(self.root)
        return toolkit._safe_path(ctx, rel)

    def rel(self, path):
        return toolkit._rel(self.root, path)

    def state(self):
        settings = dict(self.memory.settings)
        info = {}
        for name in providers.PROVIDER_ORDER:
            meta = providers.PROVIDERS[name]
            info[name] = {
                "ready": providers.provider_ready(name),
                "default_model": providers.default_model(name),
                "key_env": meta["env_key"],
                "base": providers.base_url_for(name),
            }
        last = self.memory.recent_tasks(1)
        return {
            "root": self.root.name, "root_path": str(self.root),
            "settings": settings, "providers": info,
            "last_stats": (last[0].get("stats") if last else None),
            "tool_count": len(toolkit.TOOLS),
            "version": version.__version__,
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
        return {"path": self.rel(full), "content": data.decode("utf-8", errors="replace"),
                "lang": toolkit.language_of(rel), "mtime": mtime, "size": len(data)}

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
        full.parent.mkdir(parents=True, exist_ok=True)
        full.write_text(content, encoding="utf-8")
        warning = toolkit.check_syntax_content(full, content)
        self.index.invalidate()
        return {"saved": True, "path": self.rel(full), "warning": warning,
                "bytes": len(content.encode("utf-8"))}

    def list_models(self, provider):
        if provider not in providers.PROVIDERS:
            raise ValueError("Unknown provider.")
        cached = self.models_cache.get(provider)
        if cached and time.time() - cached[0] < 60:
            return cached[1]
        names = providers.list_models(provider)
        default = providers.default_model(provider)
        if default not in names:
            names = [default] + names
        self.models_cache[provider] = (time.time(), names)
        return names

    def start_task(self, body):
        message = (body.get("message") or "").strip()
        if not message:
            raise ValueError("Message is empty.")
        if len(message) > 20000:
            raise ValueError("Message is too long.")
        settings = self.memory.settings
        mode = body.get("mode") or settings.get("mode") or "solo"
        if mode not in ("solo", "team"):
            mode = "solo"
        provider = body.get("provider") or settings.get("provider") or "auto"
        resolved = providers.resolve_provider(provider)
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
        task_id = uuid.uuid4().hex[:10]
        state = TaskState(task_id, message, mode)
        with self.lock:
            self.tasks[task_id] = state
            # keep the task table small
            if len(self.tasks) > 60:
                for old_id in list(self.tasks)[:len(self.tasks) - 60]:
                    if self.tasks[old_id].status != "running":
                        self.tasks.pop(old_id, None)
        thread = threading.Thread(
            target=self._run_task, args=(state, resolved, model, auto_approve, max_steps),
            name="task-" + task_id, daemon=True,
        )
        thread.start()
        return state

    def _run_task(self, state, provider, model, auto_approve, max_steps):
        def approver(action, detail, destructive):
            rid = uuid.uuid4().hex[:8]
            event = threading.Event()
            state.pending[rid] = event
            state.add("approval_request", request_id=rid, action=action, detail=detail, destructive=destructive)
            ok = event.wait(timeout=900)
            state.pending.pop(rid, None)
            allowed = bool(ok and state.approvals.pop(rid, False))
            state.add("approval_result", request_id=rid, allowed=allowed)
            return allowed

        try:
            self.memory.update_settings(provider=provider, model=model or "", mode=state.mode,
                                        auto_approve=auto_approve, max_steps=max_steps)
        except Exception:
            pass
        state.add("task_start", task_id=state.id, task=state.prompt, mode=state.mode, provider=provider, model=model)
        try:
            orch = Orchestrator(
                self.root, provider=provider, model=model, mode=state.mode,
                approver=approver, auto_approve=auto_approve, max_steps=max_steps,
                on_event=state.add, stream=True, memory=self.memory, index=self.index,
            )
            report = orch.run(state.prompt)
            state.report = report
            state.status = "done"
        except Exception as exc:
            state.error = "%s: %s" % (type(exc).__name__, exc)
            state.status = "error"
            state.add("task_error", message=state.error, trace=traceback.format_exc()[-2000:])
        finally:
            for rid, event in list(state.pending.items()):
                state.approvals[rid] = False
                event.set()

    def run_terminal(self, body):
        command = (body.get("command") or "").strip()
        if not command:
            raise ValueError("Command is empty.")
        if len(command) > 4000:
            raise ValueError("Command is too long.")
        confirm = bool(body.get("confirm"))
        destructive = toolkit.is_destructive(command)
        if destructive and not confirm:
            return {"needs_confirm": True, "destructive": True, "output": "This command looks destructive. Confirm to run it."}
        ctx = toolkit.ToolContext(self.root, auto_approve=True,
                                  approver=(lambda action, detail, d: True) if confirm else None)
        output = toolkit.run_command(ctx, command, timeout=120)
        return {"output": output, "needs_confirm": False}

    def task_snapshot(self, task_id, since=0):
        state = self.tasks.get(task_id)
        if not state:
            raise ValueError("Unknown task id.")
        return {
            "id": state.id, "status": state.status, "error": state.error,
            "events": state.events_since(since), "last_seq": state.seq,
            "report": state.report, "mode": state.mode,
        }


def make_handler(app, quiet=True):
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt, *args):
            if not quiet:
                super().log_message(fmt, *args)

        # ---------- responses ----------
        def send_json(self, status, data):
            body = json.dumps(data, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("content-type", "application/json; charset=utf-8")
            self.send_header("content-length", str(len(body)))
            self.send_header("cache-control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def send_bytes(self, status, body, ctype):
            self.send_response(status)
            self.send_header("content-type", ctype)
            self.send_header("content-length", str(len(body)))
            self.send_header("cache-control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def read_json(self):
            try:
                length = int(self.headers.get("content-length") or 0)
            except ValueError:
                length = 0
            if length > MAX_BODY:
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
            parsed = urlparse(self.path)
            route = parsed.path
            try:
                if route == "/favicon.ico":
                    self.send_response(204)
                    self.send_header("content-length", "0")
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
                if route == "/api/models":
                    provider = (self.query().get("provider") or ["auto"])[0]
                    provider = providers.resolve_provider(provider)
                    return self.send_json(200, {"provider": provider, "models": app.list_models(provider)})
                if route == "/api/search":
                    q = (self.query().get("q") or [""])[0].strip()
                    if not q:
                        raise ValueError("Missing query.")
                    return self.send_json(200, {"results": app.index.search_text(q, limit=10)})
                if route == "/api/tasks":
                    return self.send_json(200, {"tasks": app.memory.recent_tasks(30),
                                                "notes": app.memory.notes_text()})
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
                self.send_json(400, {"error": str(exc)})
            except Exception as exc:
                self.send_json(500, {"error": "%s: %s" % (type(exc).__name__, exc)})

        def do_POST(self):
            route = urlparse(self.path).path
            try:
                body = self.read_json()
                if route == "/api/chat":
                    state = app.start_task(body)
                    return self.send_json(200, {"task_id": state.id, "mode": state.mode})
                if route == "/api/approve":
                    task_id = body.get("task_id") or ""
                    rid = body.get("request_id") or ""
                    state = app.tasks.get(task_id)
                    if not state:
                        raise ValueError("Unknown task id.")
                    event = state.pending.get(rid)
                    if event is None:
                        return self.send_json(200, {"ok": True, "note": "Request already resolved."})
                    state.approvals[rid] = bool(body.get("allow"))
                    event.set()
                    return self.send_json(200, {"ok": True})
                if route == "/api/file":
                    rel = body.get("path") or ""
                    if not rel:
                        raise ValueError("Missing path.")
                    return self.send_json(200, app.save_file(rel, body.get("content", "")))
                if route == "/api/terminal":
                    return self.send_json(200, app.run_terminal(body))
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
                        if body["mode"] not in ("solo", "team"):
                            raise ValueError("Mode must be solo or team.")
                        allowed["mode"] = body["mode"]
                    if "auto_approve" in body:
                        allowed["auto_approve"] = bool(body["auto_approve"])
                    if "max_steps" in body:
                        allowed["max_steps"] = max(1, min(60, int(body["max_steps"])))
                    settings = app.memory.update_settings(**allowed)
                    return self.send_json(200, {"settings": settings})
                self.send_json(404, {"error": "Not found"})
            except ValueError as exc:
                self.send_json(400, {"error": str(exc)})
            except Exception as exc:
                self.send_json(500, {"error": "%s: %s" % (type(exc).__name__, exc)})

    return Handler


class ReusableHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def make_server(root=".", host="127.0.0.1", port=8765):
    app = App(root)
    server = ReusableHTTPServer((host, port), make_handler(app))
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
    import sys
    serve(".", "127.0.0.1", int(sys.argv[1]) if len(sys.argv) > 1 else 8765)
