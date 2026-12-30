"""Tool execution for the coding agent.

Every file path is checked against the repo root. Commands, deletes, moves,
package installs, and git writes need approval. Destructive commands always
need approval, even in auto-approve mode. Existing files are never silently
lost: they must be read first, and an original copy is saved in .agent/backups.
"""

import fnmatch
import html
import ipaddress
import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import urlparse
from urllib.request import HTTPRedirectHandler, Request, build_opener

SKIP_DIRS = {
    ".git", ".hg", ".svn", "node_modules", "__pycache__", ".venv", "venv",
    ".gradle", ".idea", ".kotlin", "build", "dist", ".build-outputs",
    ".pytest_cache", ".mypy_cache", "target", ".agent", ".next", "coverage",
}
MAX_OUTPUT = 20000
MAX_LINES = 2000
MAX_GREP_HITS = 100
MAX_SEARCH_BYTES = 2_000_000
MAX_SUBPROCESS_BYTES = 2_000_000

LANGUAGE_BY_EXT = {
    ".py": "python", ".c": "c", ".h": "c", ".cpp": "cpp", ".cc": "cpp", ".cxx": "cpp",
    ".hpp": "cpp", ".java": "java", ".js": "javascript", ".mjs": "javascript", ".cjs": "javascript",
    ".jsx": "javascript", ".ts": "typescript", ".tsx": "typescript", ".rs": "rust", ".go": "go",
    ".sql": "sql", ".html": "html", ".htm": "html", ".css": "css", ".json": "json",
    ".md": "markdown", ".sh": "shell",
}

READ_ONLY_TOOLS = {
    "list_files", "read_file", "grep", "glob", "search_code", "find_references",
    "outline", "change_impact", "git_status", "git_diff", "git_log", "fetch_url", "memory",
}

PACKAGE_NAME_RX = re.compile(r"^[A-Za-z0-9@._/\[\]<>=!~,:+\-]+$")

DESTRUCTIVE_PATTERNS = [
    r"\brm\s+(-[a-z]*[rf]|--recursive|--force)",
    r"\brm\s+-[a-z]+\s+-[a-z]*[rf]",
    r"\bfind\b.*\s(-delete|-exec\s+rm\b)",
    r"\bshutil\.rmtree\b",
    r"\b(del|erase)\s+.*(/s|/q)",
    r"\b(rd|rmdir)\s+.*(/s|/q)",
    r"\bRemove-Item\b.*-Recurse",
    r"\bgit\s+reset\s+--hard",
    r"\bgit\s+push\b.*(\s-f\b|--force|--force-with-lease)",
    r"\bgit\s+clean\s+-[a-z]*f",
    r"\bgit\s+branch\s+-D\b",
    r"\bgit\s+checkout\s+--\s*\.",
    r"\bgit\s+restore\s+\.",
    r"\bmkfs(\.\w+)?\b",
    r"\bdd\s+if=",
    r"\bsudo\b",
    r"\bchmod\s+(-R|--recursive)\b",
    r"\bchown\s+(-R|--recursive)\b",
    r"\bcurl\b[^|]*\|\s*(ba|z)?sh",
    r"\bwget\b[^|]*\|\s*(ba|z)?sh",
    r"\bbase64\b[^|]*\|\s*(ba|z)?sh",
    r"\b(nc|ncat|netcat)\b.*\s-e\b",
    r"\bDROP\s+(TABLE|DATABASE|SCHEMA)\b",
    r"\bTRUNCATE\s+TABLE\b",
    r"\bkillall\b",
    r">\s*/dev/(sd|nvme)",
    r"\bshutdown\b",
    r"\breboot\b",
    r":\(\)\s*\{",
]
DESTRUCTIVE_RX = re.compile("|".join(DESTRUCTIVE_PATTERNS), re.IGNORECASE)

TOOLS = [
    {
        "name": "list_files",
        "description": "List files and folders under a path in the repo. Build and hidden folders are skipped.",
        "input_schema": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "Folder path, relative to the repo root. Defaults to '.'."},
                "depth": {"type": "integer", "description": "How many folder levels to show. Defaults to 3."},
            },
        },
    },
    {
        "name": "read_file",
        "description": "Read a text file with line numbers. Use start_line and end_line for large files.",
        "input_schema": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "File path, relative to the repo root."},
                "start_line": {"type": "integer", "description": "First line to read (1-based). Optional."},
                "end_line": {"type": "integer", "description": "Last line to read (inclusive). Optional."},
            },
            "required": ["path"],
        },
    },
    {
        "name": "grep",
        "description": "Search file contents with a regular expression. Returns path:line:text hits.",
        "input_schema": {
            "type": "object",
            "properties": {
                "pattern": {"type": "string", "description": "Regular expression to search for."},
                "path": {"type": "string", "description": "Folder or file to search. Defaults to '.'."},
                "ignore_case": {"type": "boolean", "description": "Case-insensitive search. Optional."},
            },
            "required": ["pattern"],
        },
    },
    {
        "name": "glob",
        "description": "Find files by name pattern, for example '**/*.py' or 'src/**/*.ts'.",
        "input_schema": {
            "type": "object",
            "properties": {
                "pattern": {"type": "string", "description": "Glob pattern relative to the repo root."},
            },
            "required": ["pattern"],
        },
    },
    {
        "name": "write_file",
        "description": "Create a file or replace all of its content. Parent folders are created. To change an existing file you must read it first.",
        "input_schema": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "File path, relative to the repo root."},
                "content": {"type": "string", "description": "Full new file content."},
            },
            "required": ["path", "content"],
        },
    },
    {
        "name": "edit_file",
        "description": "Replace an exact text block in a file. old_string must match exactly, including whitespace. Read the file first.",
        "input_schema": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "File path, relative to the repo root."},
                "old_string": {"type": "string", "description": "Exact text to find."},
                "new_string": {"type": "string", "description": "Replacement text."},
                "replace_all": {"type": "boolean", "description": "Replace every match. Defaults to false."},
            },
            "required": ["path", "old_string", "new_string"],
        },
    },
    {
        "name": "delete_file",
        "description": "Delete a file. Needs user approval. A backup copy is saved.",
        "input_schema": {
            "type": "object",
            "properties": {"path": {"type": "string", "description": "File path, relative to the repo root."}},
            "required": ["path"],
        },
    },
    {
        "name": "move_file",
        "description": "Rename or move a file or folder. Needs user approval.",
        "input_schema": {
            "type": "object",
            "properties": {
                "source": {"type": "string", "description": "Current path."},
                "target": {"type": "string", "description": "New path."},
            },
            "required": ["source", "target"],
        },
    },
    {
        "name": "run_command",
        "description": "Run a shell command in the repo root. Needs user approval unless auto-approve is on. Destructive commands always need approval.",
        "input_schema": {
            "type": "object",
            "properties": {
                "command": {"type": "string", "description": "Shell command to run."},
                "timeout": {"type": "integer", "description": "Timeout in seconds. Defaults to 120."},
            },
            "required": ["command"],
        },
    },
    {
        "name": "run_tests",
        "description": "Detect the project test runner and run the tests. You can pass an optional command to run instead.",
        "input_schema": {
            "type": "object",
            "properties": {
                "command": {"type": "string", "description": "Optional test command. Default is auto-detected."},
                "timeout": {"type": "integer", "description": "Timeout in seconds. Defaults to 180."},
            },
        },
    },
    {
        "name": "compile_code",
        "description": "Syntax-check one file, or build the project for the file's language (C/C++, Python, JS/TS, etc.).",
        "input_schema": {
            "type": "object",
            "properties": {"path": {"type": "string", "description": "File path to check or build."}},
            "required": ["path"],
        },
    },
    {
        "name": "install_package",
        "description": "Install a package (Python pip or Node npm). Needs user approval.",
        "input_schema": {
            "type": "object",
            "properties": {
                "package": {"type": "string", "description": "Package name, with optional version, for example 'requests' or 'lodash@4'."},
                "manager": {"type": "string", "description": "Optional: pip, npm, or npm-dev."},
            },
            "required": ["package"],
        },
    },
    {
        "name": "git_status",
        "description": "Show git status, the current branch, and the last few commits.",
        "input_schema": {"type": "object", "properties": {}},
    },
    {
        "name": "git_diff",
        "description": "Show git diff for the working tree, or for one path.",
        "input_schema": {
            "type": "object",
            "properties": {"path": {"type": "string", "description": "Optional file or folder."}},
        },
    },
    {
        "name": "git_log",
        "description": "Show recent git commits.",
        "input_schema": {
            "type": "object",
            "properties": {"limit": {"type": "integer", "description": "Number of commits. Defaults to 10."}},
        },
    },
    {
        "name": "git_commit",
        "description": "Stage all changes and create a git commit. Needs user approval.",
        "input_schema": {
            "type": "object",
            "properties": {"message": {"type": "string", "description": "Commit message."}},
            "required": ["message"],
        },
    },
    {
        "name": "search_code",
        "description": "Search the codebase by concept or keyword. Returns the most relevant files and code snippets. Use this to find where something lives.",
        "input_schema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Words to search for, for example 'login password check'."},
                "limit": {"type": "integer", "description": "Max files to return. Defaults to 8."},
            },
            "required": ["query"],
        },
    },
    {
        "name": "find_references",
        "description": "Find every place a function, class, variable, or file name is defined and used across the repo.",
        "input_schema": {
            "type": "object",
            "properties": {"symbol": {"type": "string", "description": "Symbol name to locate."}},
            "required": ["symbol"],
        },
    },
    {
        "name": "outline",
        "description": "Show the functions, classes, and imports of one file, or of every file when path is omitted.",
        "input_schema": {
            "type": "object",
            "properties": {"path": {"type": "string", "description": "Optional file or folder."}},
        },
    },
    {
        "name": "change_impact",
        "description": "Analyze which files depend on the given file(s), directly and transitively, so you can predict change impact and pick tests.",
        "input_schema": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "File path relative to the repo root."},
                "max_depth": {"type": "integer", "description": "How many dependency hops to traverse. Defaults to 4."},
            },
            "required": ["path"],
        },
    },
    {
        "name": "fetch_url",
        "description": "Fetch a web page (for example documentation) and return its readable text.",
        "input_schema": {
            "type": "object",
            "properties": {
                "url": {"type": "string", "description": "http or https URL."},
                "query": {"type": "string", "description": "Optional words to pick the most relevant lines."},
            },
            "required": ["url"],
        },
    },
    {
        "name": "memory",
        "description": "Save or recall project notes, architecture, preferences, decisions, known bugs, and failed approaches. Actions: save, recall, list, search, delete, prefer, arch, decision, bug, failure, engineering.",
        "input_schema": {
            "type": "object",
            "properties": {
                "action": {"type": "string", "description": "save, recall, list, search, delete, prefer, or arch."},
                "key": {"type": "string", "description": "Note name or search query (for save/recall/delete/search/prefer/arch)."},
                "value": {"type": "string", "description": "Note text (for save/prefer/arch)."},
            },
            "required": ["action"],
        },
    },
]


class ToolContext:
    """Shared state for tool calls: repo root, approvals, read tracking, and observability."""

    def __init__(self, root, approver=None, auto_approve=False, index=None, memory=None, on_event=None):
        self.root = Path(root).resolve()
        self.approver = approver
        self.auto_approve = auto_approve
        self.index = index
        self.memory = memory
        self.on_event = on_event
        self.read_files = set()
        self.read_mtimes = {}
        self.changed = set()
        self._backed_up = set()
        self._lock = threading.RLock()
        self._tool_stats = {}  # name -> {"calls": int, "errors": int, "ms": float}
        self._backup_session = time.strftime("%Y%m%d-%H%M%S")
        self._file_owners = {}  # rel -> active agent owner token
        self._local = threading.local()

    def emit(self, kind, **data):
        if self.on_event:
            try:
                self.on_event(kind, **data)
            except Exception:
                pass

    def record_stat(self, name, ms, is_error=False):
        with self._lock:
            slot = self._tool_stats.setdefault(name, {"calls": 0, "errors": 0, "ms": 0.0})
            slot["calls"] += 1
            slot["ms"] += float(ms)
            if is_error:
                slot["errors"] += 1

    def tool_stats(self):
        with self._lock:
            return {k: dict(v, ms=round(v["ms"], 2)) for k, v in self._tool_stats.items()}

    # ----- active-agent file reservations (parallel-write protection) -----
    def _ensure_reservation_state(self):
        if not hasattr(self, "_local"):
            self._local = threading.local()
        if not hasattr(self, "_file_owners"):
            self._file_owners = {}
        if not hasattr(self, "_lock"):
            self._lock = threading.RLock()

    def set_current_agent(self, owner):
        self._ensure_reservation_state()
        self._local.owner = str(owner or "")

    def current_agent(self):
        self._ensure_reservation_state()
        return str(getattr(self._local, "owner", "") or "direct")

    def _owner_key(self, rel):
        return str(rel or "").replace("\\", "/").lstrip("./")

    def acquire_file(self, rel, owner=None):
        self._ensure_reservation_state()
        owner = str(owner or self.current_agent())
        key = self._owner_key(rel)
        if not key:
            return True
        with self._lock:
            current = self._file_owners.get(key)
            if current is None or current == owner:
                self._file_owners[key] = owner
                return True
            return False

    def release_file(self, rel, owner=None):
        self._ensure_reservation_state()
        owner = str(owner or self.current_agent())
        key = self._owner_key(rel)
        with self._lock:
            if self._file_owners.get(key) == owner:
                self._file_owners.pop(key, None)

    def release_files_for(self, owner):
        self._ensure_reservation_state()
        owner = str(owner or "")
        with self._lock:
            for key in [k for k, v in self._file_owners.items() if v == owner]:
                self._file_owners.pop(key, None)

    def file_owner(self, rel):
        self._ensure_reservation_state()
        with self._lock:
            return self._file_owners.get(self._owner_key(rel))

    def file_owners(self):
        self._ensure_reservation_state()
        with self._lock:
            return dict(self._file_owners)

    def ask(self, action, detail, destructive=False):
        """Return True when the user allows the action."""
        if destructive:
            if self.approver is not None:
                return bool(self.approver(action, detail, True))
            return False
        if self.auto_approve:
            return True
        if self.approver is not None:
            return bool(self.approver(action, detail, False))
        return False


def set_current_agent(ctx, owner):
    """Mark the calling thread's active agent owner on a ToolContext."""
    if isinstance(ctx, ToolContext):
        ctx.set_current_agent(owner)


def release_file_reservations(ctx, owner=None):
    """Release all file reservations held by an agent owner (or current thread)."""
    if isinstance(ctx, ToolContext):
        ctx.release_files_for(owner if owner is not None else ctx.current_agent())


def _reserve_file(ctx, rel):
    """Acquire a file reservation; return an error string when another agent owns it."""
    if not isinstance(ctx, ToolContext):
        return None
    if ctx.acquire_file(rel):
        return None
    owner = ctx.file_owner(rel) or "another agent"
    return ("Error: %s is reserved by another active agent (%s). Do not edit it concurrently; "
            "finish your own scope and report the conflict." % (rel, owner))


def _redact_strong_secrets(text):
    """Redact credential-shaped tokens from tool output sent to models/UI."""
    if not isinstance(text, str) or not text:
        return text
    try:
        from memory import SECRET_RX
        return SECRET_RX.sub("[REDACTED]", text)
    except Exception:
        return text


def _root(root):
    return Path(root).resolve()


def _safe_path(ctx_or_root, path):
    root = ctx_or_root.root if isinstance(ctx_or_root, ToolContext) else _root(ctx_or_root)
    raw = Path(os.path.expanduser(str(path)))
    full = raw.resolve() if raw.is_absolute() else (root / raw).resolve()
    if full != root and root not in full.parents:
        raise ValueError("Path is outside the repo: %s" % path)
    return full


def _rel(ctx_or_root, full):
    root = ctx_or_root.root if isinstance(ctx_or_root, ToolContext) else _root(ctx_or_root)
    try:
        return str(full.relative_to(root))
    except ValueError:
        return str(full)


def _truncate(text, limit=MAX_OUTPUT):
    if len(text) <= limit:
        return text
    half = limit // 2
    return text[:half] + "\n... [output truncated %d chars] ...\n" % (len(text) - limit) + text[-half:]


def _atomic_write_text(path, content):
    """Atomically write UTF-8 text via temp file + os.replace so crashes never truncate files."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=path.name + ".", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as handle:
            handle.write(content)
        if path.exists():
            try:
                shutil.copymode(path, tmp_name)
            except OSError:
                pass
        os.replace(tmp_name, path)
        if path.suffix.lower() == ".py":
            pycache = path.parent / "__pycache__"
            if pycache.is_dir():
                for pyc in pycache.glob(path.stem + ".*.pyc"):
                    _remove(pyc)
    except Exception:
        _remove(tmp_name)
        raise


def _backup(ctx, full):
    """Copy the current file to .agent/backups once per session."""
    if not isinstance(ctx, ToolContext) or not full.exists() or not full.is_file():
        return
    rel = _rel(ctx, full)
    with ctx._lock:
        if rel in ctx._backed_up:
            return
        ctx._backed_up.add(rel)
        session = ctx._backup_session
    try:
        target = ctx.root / ".agent" / "backups" / session / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(full, target)
    except OSError:
        pass


def restore_backup(ctx, rel):
    """Restore the most recent backup copy of `rel` from .agent/backups."""
    full = _safe_path(ctx, rel)
    clean_rel = _rel(ctx, full)
    backups_dir = ctx.root / ".agent" / "backups"
    if not backups_dir.is_dir():
        return "Error: no backups available."
    candidates = sorted(
        (d / clean_rel for d in backups_dir.iterdir() if d.is_dir() and (d / clean_rel).is_file()),
        reverse=True,
    )
    if not candidates:
        return "Error: no backup found for %s." % clean_rel
    reserved = _reserve_file(ctx, clean_rel)
    if reserved:
        return reserved
    full.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(candidates[0], full)
    if isinstance(ctx, ToolContext):
        ctx.changed.add(clean_rel)
        if ctx.index is not None:
            ctx.index.invalidate()
    return "Restored %s from backup %s." % (clean_rel, candidates[0].parent.name)


def _walk_files(base, root):
    files = []
    for current, dirs, names in os.walk(base):
        dirs[:] = sorted(d for d in dirs if d not in SKIP_DIRS)
        for name in sorted(names):
            if name in SKIP_DIRS:
                continue
            files.append(Path(current) / name)
    return files


def language_of(path):
    return LANGUAGE_BY_EXT.get(Path(str(path)).suffix.lower(), "")


def _strip_css_comments_and_strings(content):
    """Strip CSS comments and quoted strings so brace counting ignores literal braces."""
    out = []
    i = 0
    n = len(content)
    while i < n:
        ch = content[i]
        if ch == "/" and i + 1 < n and content[i + 1] == "*":
            end = content.find("*/", i + 2)
            i = n if end == -1 else end + 2
        elif ch in ('"', "'"):
            quote = ch
            i += 1
            while i < n:
                if content[i] == "\\":
                    i += 2
                    continue
                if content[i] == quote:
                    i += 1
                    break
                i += 1
        else:
            out.append(ch)
            i += 1
    return "".join(out)


def check_syntax_content(path, content):
    """Return an error string for invalid syntax, or '' when OK or not checkable."""
    lang = language_of(path)
    if lang == "python":
        try:
            compile(content, str(path), "exec")
            return ""
        except SyntaxError as exc:
            return "SyntaxError at line %s: %s" % (exc.lineno, exc.msg)
    if lang == "json":
        try:
            json.loads(content)
            return ""
        except ValueError as exc:
            return "JSON error: %s" % exc
    if lang == "javascript" and shutil.which("node"):
        tmp = _temp_check_file(".js", content)
        try:
            proc = subprocess.run(["node", "--check", tmp], capture_output=True, text=True, timeout=20)
            if proc.returncode != 0:
                return (proc.stderr or proc.stdout).strip()[:800]
        except (subprocess.TimeoutExpired, OSError) as exc:
            return ""  # Do not block edits if node hangs or fails to spawn
        finally:
            _remove(tmp)
    elif lang == "css":
        stripped = _strip_css_comments_and_strings(content)
        if stripped.count("{") != stripped.count("}"):
            return "CSS braces are not balanced"
    return ""


def _temp_check_file(suffix, content):
    import tempfile
    fd, name = tempfile.mkstemp(suffix=suffix, prefix="agentcheck_")
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(content)
    return name


def _remove(path):
    try:
        os.remove(path)
    except OSError:
        pass


# ---------- file tools ----------

def list_files(ctx, path=".", depth=3):
    base = _safe_path(ctx, path)
    if not base.exists():
        return "Error: path does not exist: %s" % path
    if base.is_file():
        return _rel(ctx, base)
    depth = max(1, int(depth))
    lines = []
    for current, dirs, files in os.walk(base):
        dirs[:] = sorted(d for d in dirs if d not in SKIP_DIRS)
        rel_dir = _rel(ctx, Path(current))
        level = 0 if rel_dir == "." else rel_dir.count(os.sep) + 1
        for d in dirs:
            lines.append("  " * max(0, level - 1) + (d + "/" if level else d + "/"))
        for f in sorted(files):
            if f in SKIP_DIRS:
                continue
            lines.append("  " * max(0, level - 1) + f)
        if level >= depth:
            dirs[:] = []
        if len(lines) >= 500:
            lines.append("... [list truncated at 500 entries]")
            break
    return "\n".join(lines) if lines else "(empty)"


def read_file(ctx, path, start_line=None, end_line=None):
    full = _safe_path(ctx, path)
    if not full.is_file():
        return "Error: file does not exist: %s" % path
    try:
        data = full.read_bytes()
        mtime = full.stat().st_mtime
    except OSError as exc:
        return "Error: cannot read %s: %s" % (path, exc)
    if b"\x00" in data[:4096]:
        return "Error: %s looks like a binary file." % path
    truncated_bytes = len(data) > MAX_SEARCH_BYTES
    text = data[:MAX_SEARCH_BYTES].decode("utf-8", errors="replace")
    if isinstance(ctx, ToolContext):
        rel = _rel(ctx, full)
        with ctx._lock:
            ctx.read_files.add(rel)
            ctx.read_mtimes[rel] = mtime
    lines = text.splitlines()
    total = len(lines)
    start = max(1, int(start_line or 1))
    end = min(total, int(end_line or total))
    if start > total and total > 0:
        return "Error: start_line %d is past end of file (%d lines)" % (start, total)
    shown = lines[start - 1:end] if total > 0 else []
    out = ["%6d\t%s" % (start + i, line) for i, line in enumerate(shown)]
    if len(out) > MAX_LINES:
        out = out[:MAX_LINES]
        out.append("... [read stopped at %d lines; ask for a smaller range]" % MAX_LINES)
    elif end < total:
        out.append("... [%d of %d lines shown; use start_line/end_line for more]" % (len(shown), total))
    if truncated_bytes:
        out.append("... [file truncated at %d bytes; total size %d bytes]" % (MAX_SEARCH_BYTES, len(data)))
    return "\n".join(out) if out else "(empty file)"


def grep(ctx, pattern, path=".", ignore_case=False):
    try:
        rx = re.compile(pattern, re.IGNORECASE if ignore_case else 0)
    except re.error as exc:
        return "Error: bad regex: %s" % exc
    base = _safe_path(ctx, path)
    if not base.exists():
        return "Error: path does not exist: %s" % path
    files = [base] if base.is_file() else _walk_files(base, ctx)
    hits = []
    for f in files:
        try:
            data = f.read_bytes()
        except OSError:
            continue
        if b"\x00" in data[:4096] or len(data) > MAX_SEARCH_BYTES:
            continue
        for n, line in enumerate(data.decode("utf-8", errors="replace").splitlines(), 1):
            if rx.search(line):
                hits.append("%s:%d: %s" % (_rel(ctx, f), n, line.strip()[:240]))
                if len(hits) >= MAX_GREP_HITS:
                    hits.append("... [stopped at %d matches]" % MAX_GREP_HITS)
                    return "\n".join(hits)
    return "\n".join(hits) if hits else "No matches."


def glob_files(ctx, pattern):
    pattern = str(pattern).replace("\\", "/").lstrip("/")
    if not pattern:
        return "Error: pattern is empty."
    matches = []
    for full in _walk_files(ctx.root, ctx):
        rel = _rel(ctx, full).replace("\\", "/")
        if fnmatch.fnmatch(rel, pattern) or Path(rel).match(pattern):
            matches.append(rel)
            if len(matches) >= 300:
                break
    return "\n".join(matches) if matches else "No files match %s." % pattern


def write_file(ctx, path, content):
    if not isinstance(content, str):
        return "Error: content must be text."
    full = _safe_path(ctx, path)
    if full == ctx.root or full.is_dir():
        return "Error: path is a folder: %s" % path
    rel = _rel(ctx, full)
    reserved = _reserve_file(ctx, rel)
    if reserved:
        return reserved
    if full.exists() and isinstance(ctx, ToolContext) and rel not in ctx.read_files:
        return "Error: %s already exists. Read it before you write to it, or use edit_file." % rel
    error = check_syntax_content(full, content)
    if error:
        return "Error: syntax check failed for %s; file not written: %s" % (rel, error)
    try:
        _backup(ctx, full)
        _atomic_write_text(full, content)
        mtime = full.stat().st_mtime
    except OSError as exc:
        return "Error: cannot write %s: %s" % (rel, exc)
    if isinstance(ctx, ToolContext):
        with ctx._lock:
            ctx.changed.add(rel)
            ctx.read_files.add(rel)
            ctx.read_mtimes[rel] = mtime
        if ctx.index is not None:
            ctx.index.invalidate()
    return "Wrote %d bytes to %s" % (len(content.encode("utf-8")), rel)


def edit_file(ctx, path, old_string, new_string, replace_all=False):
    if not isinstance(old_string, str) or not isinstance(new_string, str):
        return "Error: old_string and new_string must be text."
    full = _safe_path(ctx, path)
    rel = _rel(ctx, full)
    if not full.is_file():
        return "Error: file does not exist: %s" % path
    if old_string == "":
        return "Error: old_string must not be empty."
    reserved = _reserve_file(ctx, rel)
    if reserved:
        return reserved
    if isinstance(ctx, ToolContext) and rel not in ctx.read_files:
        return "Error: read %s before you edit it." % rel
    try:
        text = full.read_text(encoding="utf-8")
    except OSError as exc:
        return "Error: cannot read %s: %s" % (rel, exc)
    count = text.count(old_string)
    if count == 0:
        return "Error: old_string not found in %s. Read the file again and copy the exact text." % rel
    if count > 1 and not replace_all:
        return "Error: old_string occurs %d times in %s. Add more text to make it unique, or set replace_all." % (count, rel)
    new_text = text.replace(old_string, new_string) if replace_all else text.replace(old_string, new_string, 1)
    error = check_syntax_content(full, new_text)
    if error:
        return "Error: syntax check failed for %s; file not changed: %s" % (rel, error)
    try:
        _backup(ctx, full)
        _atomic_write_text(full, new_text)
        mtime = full.stat().st_mtime
    except OSError as exc:
        return "Error: cannot write %s: %s" % (rel, exc)
    if isinstance(ctx, ToolContext):
        with ctx._lock:
            ctx.changed.add(rel)
            ctx.read_mtimes[rel] = mtime
        if ctx.index is not None:
            ctx.index.invalidate()
    return "Replaced %d occurrence(s) in %s" % (count if replace_all else 1, rel)


def delete_file(ctx, path):
    full = _safe_path(ctx, path)
    rel = _rel(ctx, full)
    if full == ctx.root:
        return "Error: refusing to delete the repo root."
    if not full.is_file():
        return "Error: file does not exist: %s" % path
    reserved = _reserve_file(ctx, rel)
    if reserved:
        return reserved
    if not ctx.ask("delete_file", "Delete %s?" % rel, destructive=True):
        if isinstance(ctx, ToolContext):
            ctx.release_file(rel)
        return "Error: user denied deleting %s. Ask the user how to continue." % rel
    try:
        _backup(ctx, full)
        full.unlink()
    except OSError as exc:
        return "Error: cannot delete %s: %s" % (rel, exc)
    with ctx._lock:
        ctx.changed.add(rel)
        ctx.read_files.discard(rel)
        ctx.read_mtimes.pop(rel, None)
    if ctx.index is not None:
        ctx.index.invalidate()
    return "Deleted %s (backup saved in .agent/backups)." % rel


def move_file(ctx, source, target):
    src = _safe_path(ctx, source)
    dst = _safe_path(ctx, target)
    if src == ctx.root or dst == ctx.root:
        return "Error: refusing to move the repo root."
    if not src.exists():
        return "Error: source does not exist: %s" % source
    if src in dst.parents:
        return "Error: cannot move a folder into itself: %s -> %s" % (source, target)
    if dst.exists():
        return "Error: target already exists: %s" % target
    src_rel, dst_rel = _rel(ctx, src), _rel(ctx, dst)
    reserved = _reserve_file(ctx, src_rel) or _reserve_file(ctx, dst_rel)
    if reserved:
        if isinstance(ctx, ToolContext):
            ctx.release_file(src_rel)
        return reserved
    if not ctx.ask("move_file", "Move %s to %s?" % (src_rel, dst_rel), destructive=False):
        if isinstance(ctx, ToolContext):
            ctx.release_file(src_rel)
            ctx.release_file(dst_rel)
        return "Error: user denied the move. Ask the user how to continue."
    try:
        _backup(ctx, src) if src.is_file() else None
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(src), str(dst))
    except OSError as exc:
        return "Error: cannot move: %s" % exc
    with ctx._lock:
        ctx.changed.add(_rel(ctx, src))
        ctx.changed.add(_rel(ctx, dst))
    if ctx.index is not None:
        ctx.index.invalidate()
    return "Moved %s to %s" % (_rel(ctx, src), _rel(ctx, dst))


# ---------- commands ----------

def is_destructive(command):
    return bool(DESTRUCTIVE_RX.search(command or ""))


def _kill_process(proc):
    if proc.poll() is not None:
        return
    if os.name != "nt":
        try:
            os.killpg(proc.pid, signal.SIGKILL)
            return
        except OSError:
            pass
    try:
        proc.kill()
    except OSError:
        pass


def _run_subprocess(cmd, cwd, timeout=120, shell=False):
    """Run a subprocess with timeout, clean termination, and bounded output capture.

    Stdout/stderr are drained concurrently in bounded chunks. If either stream
    exceeds MAX_SUBPROCESS_BYTES the process is stopped and a truncation marker
    is appended, preventing runaway commands from exhausting Forge's memory.
    """
    timeout = max(1, int(timeout))
    kwargs = {
        "cwd": str(cwd),
        "stdout": subprocess.PIPE,
        "stderr": subprocess.PIPE,
        "text": True,
        "shell": shell,
        "bufsize": 8192,
    }
    if os.name != "nt":
        kwargs["start_new_session"] = True
    proc = subprocess.Popen(cmd, **kwargs)
    chunks = {0: [], 1: []}
    sizes = {0: 0, 1: 0}
    overflow = threading.Event()

    def reader(stream, idx):
        try:
            while True:
                chunk = stream.read(8192)
                if not chunk:
                    break
                remaining = MAX_SUBPROCESS_BYTES - sizes[idx]
                if remaining <= 0:
                    overflow.set()
                    _kill_process(proc)
                    break
                if len(chunk) > remaining:
                    chunks[idx].append(chunk[:remaining])
                    sizes[idx] += remaining
                    overflow.set()
                    _kill_process(proc)
                    break
                chunks[idx].append(chunk)
                sizes[idx] += len(chunk)
                if sizes[idx] >= MAX_SUBPROCESS_BYTES:
                    overflow.set()
                    _kill_process(proc)
                    break
        except (OSError, ValueError):
            pass

    threads = [
        threading.Thread(target=reader, args=(proc.stdout, 0), daemon=True),
        threading.Thread(target=reader, args=(proc.stderr, 1), daemon=True),
    ]
    for thread in threads:
        thread.start()
    try:
        proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        _kill_process(proc)
        try:
            proc.wait(timeout=5)
        except Exception:
            pass
        for thread in threads:
            thread.join(timeout=1)
        raise subprocess.TimeoutExpired(cmd, timeout)
    for thread in threads:
        thread.join(timeout=2)
    for stream in (proc.stdout, proc.stderr):
        try:
            stream.close()
        except Exception:
            pass
    stdout = "".join(chunks[0])
    stderr = "".join(chunks[1])
    if overflow.is_set():
        marker = "\n... [subprocess output truncated at %d bytes per stream; process stopped] ...\n" % MAX_SUBPROCESS_BYTES
        if stdout:
            stdout += marker
        else:
            stderr += marker
    return proc.returncode, stdout, stderr


def run_command(ctx, command, timeout=120, approval_extra=None):
    if not command or not str(command).strip():
        return "Error: command is empty."
    command = str(command)
    destructive = is_destructive(command)
    if destructive:
        label = "Run DESTRUCTIVE command"
    else:
        label = "Run command"
    if not ctx.ask(label, command, destructive=destructive):
        return "Error: command was not approved. Ask the user how to continue."
    try:
        code, stdout, stderr = _run_subprocess(command, ctx.root, timeout=timeout, shell=True)
    except subprocess.TimeoutExpired:
        return "Error: command timed out after %d seconds." % int(timeout)
    except OSError as exc:
        return "Error: cannot run command: %s" % exc
    parts = []
    if stdout:
        parts.append(stdout.rstrip())
    if stderr:
        parts.append("[stderr]\n" + stderr.rstrip())
    parts.append("[exit code %d]" % code)
    return _truncate("\n".join(parts))


def python_command():
    """Interpreter for test and pip commands. A frozen Forge.exe must use system Python."""
    if not getattr(sys, "frozen", False):
        return sys.executable
    if os.name == "nt":
        if shutil.which("python"):
            return "python"
        if shutil.which("py"):
            return "py -3"
        return "python"
    return "python3" if shutil.which("python3") else "python"


def _is_py_test_rel(rel):
    name = str(rel or "").replace("\\", "/").rsplit("/", 1)[-1].lower()
    return name.startswith("test_") or name.endswith("_test.py")


def _project_manifest_text(root):
    parts = []
    for name in ("pyproject.toml", "requirements.txt", "requirements-dev.txt", "setup.py",
                 "setup.cfg", "tox.ini", "pytest.ini", "Pipfile"):
        path = Path(root) / name
        if path.is_file():
            try:
                parts.append(path.read_text(encoding="utf-8", errors="replace")[:50000])
            except OSError:
                pass
    return "\n".join(parts)


def _uses_pytest(root):
    root = Path(root)
    if (root / "pytest.ini").is_file():
        return True
    text = _project_manifest_text(root).lower()
    return "pytest" in text or "[tool.pytest" in text


def detect_build_command(root):
    """Return a bounded project build command when one is unambiguously declared."""
    root = Path(root)
    pkg = root / "package.json"
    if pkg.is_file():
        try:
            scripts = json.loads(pkg.read_text(encoding="utf-8")).get("scripts") or {}
            if scripts.get("build"):
                return "npm run build --silent"
        except (OSError, ValueError):
            pass
    if (root / "Cargo.toml").is_file() and shutil.which("cargo"):
        return "cargo build"
    if (root / "go.mod").is_file() and shutil.which("go"):
        return "go build ./..."
    makefile = root / "Makefile"
    if makefile.is_file() and shutil.which("make"):
        try:
            text = makefile.read_text(encoding="utf-8", errors="replace")
            if re.search(r"(?m)^build\s*:", text):
                return "make build"
        except OSError:
            pass
    return ""


def targeted_test_commands(root, test_files):
    """Build targeted test commands for affected Python test files."""
    root = Path(root).resolve()
    rels = []
    for raw in test_files or []:
        rel = str(raw or "").replace("\\", "/").lstrip("./")
        if not rel or not _is_py_test_rel(rel):
            continue
        full = (root / rel).resolve()
        try:
            full.relative_to(root)
        except ValueError:
            continue
        if full.is_file() and rel not in rels:
            rels.append(rel)
    if not rels:
        return []
    if _uses_pytest(root):
        return ["%s -m pytest -q %s" % (python_command(), " ".join(shlex.quote(r) for r in rels))]
    commands = []
    for rel in rels:
        parent = rel.rsplit("/", 1)[0] if "/" in rel else "."
        pattern = rel.rsplit("/", 1)[-1]
        commands.append(
            "%s -m unittest discover -s %s -p %s" % (
                python_command(), shlex.quote(parent or "."), shlex.quote(pattern)
            )
        )
    return commands


LONG_RUNNING_MARKERS = (
    "serve_forever", "app.run(", ".run(", "uvicorn.run", "flask",
    "createserver", "create_server", "mainloop", "runserver",
    "listenandserve", "http.listen", ".listen(", "serve(",
)


def detect_smoke_command(root, changed=None):
    """Return (command, reason) for a bounded entrypoint smoke run.

    Long-running servers are deliberately skipped: Forge must not turn a
    verification step into an unbounded background process. Python files are
    only treated as entrypoints when named like one or guarded by
    ``if __name__ == "__main__"``.
    """
    root = Path(root).resolve()
    candidates = []
    for raw in changed or []:
        rel = str(raw or "").replace("\\", "/").lstrip("./")
        if rel and rel not in candidates:
            candidates.append(rel)
    for rel in ("main.py", "app.py", "server.py", "cli.py", "__main__.py", "manage.py",
                "src/main.py", "src/app.py", "main.js", "index.js", "src/index.js", "server.js"):
        if rel not in candidates:
            candidates.append(rel)
    entry_names = {"main.py", "app.py", "server.py", "cli.py", "__main__.py", "manage.py",
                   "main.js", "index.js", "server.js", "app.js"}
    skipped = []
    for rel in candidates:
        if _is_py_test_rel(rel) or rel.endswith((".json", ".md", ".txt", ".toml", ".yaml", ".yml", ".cfg")):
            continue
        full = root / rel
        if not full.is_file():
            continue
        try:
            if full.stat().st_size > 250000:
                continue
            raw = full.read_bytes()[:200000]
        except OSError:
            continue
        if b"\x00" in raw[:4096]:
            continue
        text = raw.decode("utf-8", errors="replace")
        low = text.lower()
        if any(marker in low for marker in LONG_RUNNING_MARKERS):
            skipped.append(rel)
            continue
        suffix = full.suffix.lower()
        name = full.name.lower()
        if suffix == ".py":
            if name not in entry_names and '__name__ == "__main__"' not in text and "__name__ == '__main__'" not in text:
                continue
            return "%s %s" % (python_command(), shlex.quote(rel)), "bounded Python entrypoint"
        if suffix == ".js":
            if name not in entry_names:
                continue
            if shutil.which("node"):
                return "node %s" % shlex.quote(rel), "bounded Node entrypoint"
            skipped.append(rel)
    if skipped:
        return "", "long-running or unavailable entrypoint skipped: %s" % ", ".join(skipped[:3])
    return "", "no bounded entrypoint found"


def detect_test_command(root):
    root = Path(root)
    pkg = root / "package.json"
    if pkg.is_file():
        try:
            scripts = json.loads(pkg.read_text(encoding="utf-8")).get("scripts") or {}
            if scripts.get("test"):
                return "npm test --silent"
        except (OSError, ValueError):
            pass
    if (root / "Cargo.toml").is_file():
        return "cargo test"
    if (root / "go.mod").is_file():
        return "go test ./..."
    if (root / "pom.xml").is_file():
        return "mvn test"
    if (root / "build.gradle.kts").is_file() or (root / "build.gradle").is_file():
        gradlew = "gradlew.bat" if os.name == "nt" else "./gradlew"
        return gradlew + " test"
    if (root / "Makefile").is_file() and (root / "tests").is_dir() and os.name != "nt":
        return "make test"
    py_tests = [p for p in root.rglob("test_*.py") if ".agent" not in p.parts] if _is_relative(root) else []
    if py_tests:
        if _uses_pytest(root):
            return "%s -m pytest -q" % python_command()
        return "%s -m unittest discover -s . -p 'test_*.py'" % python_command()
    return ""


def _is_relative(root):
    try:
        Path(root).resolve().relative_to(Path(root).resolve())
        return True
    except ValueError:
        return False


def run_tests(ctx, command=None, timeout=180):
    cmd = command or detect_test_command(ctx.root)
    if not cmd:
        return "Error: no test runner found. Add tests or pass a command."
    return run_command(ctx, cmd, timeout=timeout)


def compile_code(ctx, path):
    full = _safe_path(ctx, path)
    rel = _rel(ctx, full)
    lang = language_of(full)
    if not full.exists():
        return "Error: file does not exist: %s" % path
    if not lang:
        return "Error: unknown language for %s" % rel
    content = full.read_text(encoding="utf-8", errors="replace")
    error = check_syntax_content(full, content)
    if error:
        return "Error: %s failed: %s" % (rel, error)
    checks = {
        "c": ["gcc", ["-fsyntax-only", str(full)]],
        "cpp": ["g++", ["-fsyntax-only", str(full)]],
        "go": ["go", ["vet", str(full)]],
    }
    try:
        if lang in checks:
            tool_name, cmd = checks[lang]
            if not shutil.which(tool_name):
                return "OK: %s syntax is not checked here (%s is not installed)." % (rel, tool_name)
            code, stdout, stderr = _run_subprocess([tool_name] + cmd, ctx.root, timeout=60, shell=False)
            if code != 0:
                return "Error: %s failed:\n%s" % (tool_name, _truncate((stderr or stdout).strip()))
            return "OK: %s passes %s." % (rel, tool_name)
        if lang == "typescript":
            if shutil.which("tsc"):
                code, stdout, stderr = _run_subprocess(["tsc", "--noEmit", "--skipLibCheck", str(full)], ctx.root, timeout=120, shell=False)
                if code != 0:
                    return "Error: tsc failed:\n" + _truncate((stdout or stderr).strip())
                return "OK: %s passes tsc." % rel
            return "OK: TypeScript syntax is not checked here (tsc is not installed)."
        if lang == "java" and shutil.which("javac"):
            with tempfile.TemporaryDirectory(prefix="forge_javac_") as out_dir:
                code, stdout, stderr = _run_subprocess(["javac", "-d", out_dir, str(full)], ctx.root, timeout=60, shell=False)
            if code != 0:
                return "Error: javac failed:\n" + _truncate((stderr or stdout).strip())
            return "OK: %s passes javac." % rel
        if lang == "rust":
            if shutil.which("rustc") and (ctx.root / "Cargo.toml").is_file():
                code, stdout, stderr = _run_subprocess(["cargo", "check", "--quiet"], ctx.root, timeout=180, shell=False)
                if code != 0:
                    return "Error: cargo check failed:\n" + _truncate((stderr or stdout).strip())
                return "OK: cargo check passed."
            return "OK: %s syntax is not checked here (rustc/cargo is not installed)." % rel
    except subprocess.TimeoutExpired:
        return "Error: compiler check timed out for %s." % rel
    except OSError as exc:
        return "Error: compiler check failed for %s: %s" % (rel, exc)
    return "OK: %s syntax check passed." % rel


def install_package(ctx, package, manager=None):
    package = str(package or "").strip()
    if not package or package.startswith("-") or not PACKAGE_NAME_RX.match(package):
        return "Error: bad package name. Allowed characters: letters, digits, @._/[]<>=!~,:+-"
    if manager is None:
        manager = "pip" if not (ctx.root / "package.json").exists() else "npm"
    if manager == "pip":
        py_cmd = shlex.split(python_command()) if os.name != "nt" else python_command().split()
        argv = py_cmd + ["-m", "pip", "install", "--quiet", package]
    elif manager == "npm":
        argv = ["npm", "install", "--silent", package]
    elif manager == "npm-dev":
        argv = ["npm", "install", "--save-dev", "--silent", package]
    else:
        return "Error: unknown manager: %s" % manager
    display_cmd = " ".join(shlex.quote(a) for a in argv)
    if not ctx.ask("Install package", display_cmd, destructive=False):
        return "Error: user denied the install. Ask the user how to continue."
    try:
        code, stdout, stderr = _run_subprocess(argv, ctx.root, timeout=240, shell=False)
    except subprocess.TimeoutExpired:
        return "Error: install timed out after 240 seconds."
    except OSError as exc:
        return "Error: cannot run package manager: %s" % exc
    parts = []
    if stdout:
        parts.append(stdout.rstrip())
    if stderr:
        parts.append("[stderr]\n" + stderr.rstrip())
    parts.append("[exit code %d]" % code)
    return _truncate("\n".join(parts))


# ---------- git ----------

def _git(ctx, args, timeout=60):
    try:
        proc = subprocess.run(["git"] + args, cwd=str(ctx.root), capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return "Error: git failed: %s" % exc, 1
    out = (proc.stdout or "") + (("\n[stderr]\n" + proc.stderr.rstrip()) if proc.stderr.strip() else "")
    return _truncate(out.strip() or "(no output)"), proc.returncode


def git_status(ctx):
    out, code = _git(ctx, ["status", "--short", "--branch"])
    if code != 0:
        return "Error: not a git repository or git failed: %s" % out
    log, _ = _git(ctx, ["log", "--oneline", "-5"])
    return out + "\n\nRecent commits:\n" + (log or "(none)")


def git_diff(ctx, path=None):
    if path:
        full = _safe_path(ctx, path)
        rel = _rel(ctx, full)
        stat, _ = _git(ctx, ["diff", "--stat", "--", rel])
        full_diff, _ = _git(ctx, ["diff", "--", rel])
    else:
        stat, _ = _git(ctx, ["diff", "--stat"])
        full_diff, _ = _git(ctx, ["diff"])
    return _truncate(stat + "\n\n" + full_diff)


def git_log(ctx, limit=10):
    out, code = _git(ctx, ["log", "--oneline", "-n", str(max(1, int(limit or 10)))])
    return out if code == 0 else "Error: no commits yet."


def git_commit(ctx, message):
    if not message or not message.strip():
        return "Error: commit message is empty."
    if not ctx.ask("Git commit", "Stage all changes and commit: %s" % message, destructive=False):
        return "Error: user denied the commit."
    add, code = _git(ctx, ["add", "-A"])
    if code != 0:
        return "Error: git add failed: %s" % add
    out, code = _git(ctx, ["commit", "-m", message])
    if code != 0:
        return "Error: git commit failed: %s" % out
    return out


# ---------- web ----------

class _TextExtractor(HTMLParser):
    def __init__(self):
        super().__init__()
        self.parts = []
        self._skip = 0

    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style", "noscript", "svg"):
            self._skip += 1
        elif tag in ("p", "div", "br", "li", "h1", "h2", "h3", "h4", "tr", "pre", "code"):
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if tag in ("script", "style", "noscript", "svg") and self._skip:
            self._skip -= 1

    def handle_data(self, data):
        if not self._skip:
            self.parts.append(data)


BLOCKED_METADATA_HOSTS = {"169.254.169.254", "metadata.google.internal", "metadata.goog", "100.100.100.200"}


def _is_blocked_url(url):
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https"):
        return "only http and https URLs are allowed."
    host = (parsed.hostname or "").lower().strip("[]")
    if not host:
        return "URL has no host."
    if host in BLOCKED_METADATA_HOSTS:
        return "access to metadata endpoint %s is blocked." % host
    try:
        ip = ipaddress.ip_address(host)
        if ip.is_link_local:
            return "access to link-local address %s is blocked." % host
    except ValueError:
        pass
    return ""


class _SafeRedirectHandler(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        blocked = _is_blocked_url(newurl)
        if blocked:
            raise ValueError("Redirect blocked: " + blocked)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def fetch_url(url, query=None, timeout=20):
    blocked = _is_blocked_url(url)
    if blocked:
        return "Error: " + blocked
    try:
        request = Request(url, headers={"user-agent": "Mozilla/5.0 (coding-agent)"})
        opener = build_opener(_SafeRedirectHandler())
        with opener.open(request, timeout=timeout) as response:
            raw = response.read(1_500_000)
            ctype = response.headers.get("content-type", "")
    except Exception as exc:
        return "Error: cannot fetch %s: %s" % (url, exc)
    text = raw.decode("utf-8", errors="replace")
    if "html" in ctype or "<html" in text[:500].lower():
        parser = _TextExtractor()
        try:
            parser.feed(text)
            text = "".join(parser.parts)
        except Exception:
            pass
        text = html.unescape(text)
        text = re.sub(r"[ \t]+", " ", text)
        text = re.sub(r"\n\s*\n+", "\n", text)
    if query:
        words = [w.lower() for w in re.findall(r"[A-Za-z0-9_]+", query) if len(w) > 2]
        lines = text.splitlines()
        picked = []
        for i, line in enumerate(lines):
            low = line.lower()
            if any(w in low for w in words):
                picked.append(line.strip())
                if len(picked) >= 80:
                    break
        if picked:
            text = "\n".join(picked)
    return _truncate(text.strip()[:12000])


# ---------- code intelligence tools ----------

def _get_index(ctx):
    if ctx.index is None:
        from codebase import CodeIndex
        ctx.index = CodeIndex(ctx.root)
    return ctx.index


def search_code(ctx, query, limit=8):
    index = _get_index(ctx)
    return index.search_text(query, limit=max(1, min(20, int(limit or 8))))


def find_references(ctx, symbol):
    index = _get_index(ctx)
    return index.find_references(symbol)


def outline(ctx, path=None):
    index = _get_index(ctx)
    return index.outline(path)


def change_impact(ctx, path, max_depth=4):
    index = _get_index(ctx)
    rel = _rel(ctx, _safe_path(ctx, path))
    impact = index.impact_of([rel], max_depth=max(1, min(10, int(max_depth or 4))))
    lines = ["Change impact for %s:" % rel]
    direct = impact.get("direct", [])
    transitive = impact.get("transitive", [])
    deps = impact.get("dependencies", [])
    if deps:
        lines.append("Depends on: " + ", ".join(deps))
    if direct:
        lines.append("Direct dependents (break risk): " + ", ".join(direct))
    else:
        lines.append("Direct dependents: (none)")
    if transitive:
        lines.append("Transitive dependents: " + ", ".join(transitive))
    tests = impact.get("affected_tests", [])
    if tests:
        lines.append("Likely affected tests: " + ", ".join(tests))
    return "\n".join(lines)


def static_review(ctx, paths=None):
    """Deterministic static review of changed files or explicit paths."""
    clean = []
    if paths:
        for raw in paths:
            try:
                full = _safe_path(ctx, str(raw))
            except Exception:
                continue
            if full.is_file():
                rel = _rel(ctx, full)
                if rel not in clean:
                    clean.append(rel)
    elif isinstance(ctx, ToolContext):
        with ctx._lock:
            clean = sorted(ctx.changed)
    if not clean:
        return "Error: no files to review. Pass paths or change a file first."
    try:
        from review_engine import format_findings, review_changes
    except Exception as exc:
        return "Error: static review unavailable: %s" % exc
    index = ctx.index if isinstance(ctx, ToolContext) else None
    findings = review_changes(ctx.root, clean, index=index)
    return format_findings(findings)


def run_memory(ctx, action, key=None, value=None):
    if ctx.memory is None:
        return "Error: memory is not available in this session."
    action = str(action or "").strip().lower()
    if action == "save":
        if not key or value is None:
            return "Error: save needs key and value."
        ctx.memory.set_note(key, value)
        return "Saved note '%s'." % key
    if action == "recall":
        if not key:
            return ctx.memory.notes_text()
        found = ctx.memory.get_note(key)
        return found if found is not None else "No note named '%s'." % key
    if action == "list":
        return ctx.memory.notes_text()
    if action == "delete":
        if not key:
            return "Error: delete needs key."
        return "Deleted note '%s'." % key if ctx.memory.delete_note(key) else "No note named '%s'." % key
    if action == "search":
        if not key:
            return "Error: search needs key (query text)."
        hits = ctx.memory.search_notes(key)
        if not hits:
            return "No matching notes for '%s'." % key
        return "\n".join("- %s (%.2f): %s" % (k, s, v[:200]) for k, v, s in hits)
    if action == "prefer":
        if not key or value is None:
            return "Error: prefer needs key and value."
        ctx.memory.set_preference(key, value)
        return "Saved preference '%s'." % key
    if action == "arch":
        if not key:
            return ctx.memory.architecture_text() or "(no architecture notes)"
        if value is None:
            found = ctx.memory.get_architecture(key)
            return found if found is not None else "No architecture note named '%s'." % key
        ctx.memory.set_architecture(key, value)
        return "Saved architecture note '%s'." % key
    if action in ("decision", "bug", "failure"):
        bucket = {"decision": "decisions", "bug": "bugs", "failure": "failures"}[action]
        if not key:
            return ctx.memory.engineering_memory_text(bucket=bucket) or "(no %s recorded)" % bucket
        if value is None:
            found = ctx.memory.get_engineering(bucket, key)
            return found if found is not None else "No %s entry named '%s'." % (action, key)
        ctx.memory.set_engineering(bucket, key, value)
        return "Saved %s '%s'." % (action, key)
    if action == "engineering":
        return ctx.memory.engineering_memory_text(query=key) or "(no engineering memory)"
    return ("Error: memory action must be save, recall, list, search, delete, prefer, arch, "
            "decision, bug, failure, or engineering.")


def _req_str(args, key, allow_empty=False):
    if key not in args:
        raise KeyError(key)
    val = args[key]
    if not isinstance(val, str):
        raise ValueError("argument '%s' must be a string." % key)
    if not allow_empty and not val:
        raise ValueError("argument '%s' must not be empty." % key)
    return val


def _opt_int(args, key, default, low=None, high=None):
    val = args.get(key)
    if val is None:
        return default
    try:
        num = int(val)
    except (TypeError, ValueError):
        raise ValueError("argument '%s' must be an integer." % key)
    if low is not None:
        num = max(low, num)
    if high is not None:
        num = min(high, num)
    return num


# ---------- dispatch ----------

def execute(name, args, ctx):
    """Run one tool with argument validation and observability. `ctx` may be a ToolContext or path."""
    if not isinstance(ctx, ToolContext):
        ctx = ToolContext(ctx, auto_approve=True)
    if args is None:
        args = {}
    if not isinstance(args, dict):
        return "Error: tool arguments for %s must be an object." % name
    started = time.perf_counter()
    output = ""
    try:
        if name == "list_files":
            output = list_files(ctx, args.get("path", ".") or ".", _opt_int(args, "depth", 3, 1, 12))
        elif name == "read_file":
            output = read_file(ctx, _req_str(args, "path"), args.get("start_line"), args.get("end_line"))
        elif name == "grep":
            output = grep(ctx, _req_str(args, "pattern"), args.get("path", ".") or ".", bool(args.get("ignore_case")))
        elif name == "glob":
            output = glob_files(ctx, _req_str(args, "pattern"))
        elif name == "write_file":
            output = write_file(ctx, _req_str(args, "path"), _req_str(args, "content", allow_empty=True))
        elif name == "edit_file":
            output = edit_file(
                ctx, _req_str(args, "path"),
                _req_str(args, "old_string", allow_empty=True),
                _req_str(args, "new_string", allow_empty=True),
                bool(args.get("replace_all")),
            )
        elif name == "delete_file":
            output = delete_file(ctx, _req_str(args, "path"))
        elif name == "move_file":
            output = move_file(ctx, _req_str(args, "source"), _req_str(args, "target"))
        elif name == "run_command":
            output = run_command(ctx, _req_str(args, "command"), _opt_int(args, "timeout", 120, 1, 600))
        elif name == "run_tests":
            output = run_tests(ctx, args.get("command"), _opt_int(args, "timeout", 180, 1, 600))
        elif name == "compile_code":
            output = compile_code(ctx, _req_str(args, "path"))
        elif name == "install_package":
            output = install_package(ctx, _req_str(args, "package"), args.get("manager"))
        elif name == "git_status":
            output = git_status(ctx)
        elif name == "git_diff":
            output = git_diff(ctx, args.get("path"))
        elif name == "git_log":
            output = git_log(ctx, _opt_int(args, "limit", 10, 1, 200))
        elif name == "git_commit":
            output = git_commit(ctx, _req_str(args, "message"))
        elif name == "search_code":
            output = search_code(ctx, _req_str(args, "query"), _opt_int(args, "limit", 8, 1, 20))
        elif name == "find_references":
            output = find_references(ctx, _req_str(args, "symbol"))
        elif name == "outline":
            output = outline(ctx, args.get("path"))
        elif name == "change_impact":
            output = change_impact(ctx, _req_str(args, "path"), _opt_int(args, "max_depth", 4, 1, 10))
        elif name == "static_review":
            paths = args.get("paths")
            if paths is not None and not isinstance(paths, list):
                raise ValueError("argument 'paths' must be an array of strings.")
            output = static_review(ctx, paths)
        elif name == "fetch_url":
            output = fetch_url(_req_str(args, "url"), args.get("query"))
        elif name == "memory":
            output = run_memory(ctx, args.get("action", ""), args.get("key"), args.get("value"))
        else:
            output = "Error: unknown tool: %s" % name
    except KeyError as exc:
        output = "Error: missing argument %s for %s" % (exc, name)
    except ValueError as exc:
        output = "Error: %s" % exc
    except Exception as exc:  # keep the agent loop alive on bad tool input
        output = "Error: %s failed: %s" % (name, exc)
    is_error = isinstance(output, str) and (
        output.startswith("Error:") or ("[exit code " in output and "[exit code 0]" not in output)
    )
    ctx.record_stat(name, (time.perf_counter() - started) * 1000.0, is_error=is_error)
    return output
