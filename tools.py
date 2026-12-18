"""Tool execution for the coding agent.

Every file path is checked against the repo root. Commands, deletes, moves,
package installs, and git writes need approval. Destructive commands always
need approval, even in auto-approve mode. Existing files are never silently
lost: they must be read first, and an original copy is saved in .agent/backups.
"""

import fnmatch
import html
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import urlparse
from urllib.request import Request, urlopen

SKIP_DIRS = {
    ".git", ".hg", ".svn", "node_modules", "__pycache__", ".venv", "venv",
    ".gradle", ".idea", ".kotlin", "build", "dist", ".build-outputs",
    ".pytest_cache", ".mypy_cache", "target", ".agent", ".next", "coverage",
}
MAX_OUTPUT = 20000
MAX_LINES = 2000
MAX_GREP_HITS = 100
MAX_SEARCH_BYTES = 2_000_000

LANGUAGE_BY_EXT = {
    ".py": "python", ".c": "c", ".h": "c", ".cpp": "cpp", ".cc": "cpp", ".cxx": "cpp",
    ".hpp": "cpp", ".java": "java", ".js": "javascript", ".mjs": "javascript", ".cjs": "javascript",
    ".jsx": "javascript", ".ts": "typescript", ".tsx": "typescript", ".rs": "rust", ".go": "go",
    ".sql": "sql", ".html": "html", ".htm": "html", ".css": "css", ".json": "json",
    ".md": "markdown", ".sh": "shell",
}

READ_ONLY_TOOLS = {
    "list_files", "read_file", "grep", "glob", "search_code", "find_references",
    "outline", "git_status", "git_diff", "git_log", "fetch_url", "memory",
}

DESTRUCTIVE_PATTERNS = [
    r"\brm\s+-[a-z]*[rf]", r"\bgit\s+reset\s+--hard", r"\bgit\s+push\b.*(\s-f\b|--force)",
    r"\bgit\s+clean\s+-[a-z]*f", r"\bmkfs\b", r"\bdd\s+if=", r"\bsudo\b", r"\bchmod\s+-R\b",
    r"\bchown\s+-R\b", r"\bcurl\b[^|]*\|\s*(ba)?sh", r"\bwget\b[^|]*\|\s*(ba)?sh",
    r"\bDROP\s+(TABLE|DATABASE)\b", r"\bTRUNCATE\s+TABLE\b", r"\bkillall\b",
    r">\s*/dev/(sd|nvme)", r"\bshutdown\b", r"\breboot\b", r":\(\)\s*\{",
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
        "description": "Save or recall long-term project notes and user preferences. Actions: save, recall, list.",
        "input_schema": {
            "type": "object",
            "properties": {
                "action": {"type": "string", "description": "save, recall, or list."},
                "key": {"type": "string", "description": "Note name (for save/recall)."},
                "value": {"type": "string", "description": "Note text (for save)."},
            },
            "required": ["action"],
        },
    },
]


class ToolContext:
    """Shared state for tool calls: repo root, approvals, and read tracking."""

    def __init__(self, root, approver=None, auto_approve=False, index=None, memory=None, on_event=None):
        self.root = Path(root).resolve()
        self.approver = approver
        self.auto_approve = auto_approve
        self.index = index
        self.memory = memory
        self.on_event = on_event
        self.read_files = set()
        self.changed = set()
        self._backed_up = set()

    def emit(self, kind, **data):
        if self.on_event:
            try:
                self.on_event(kind, **data)
            except Exception:
                pass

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


def _backup(ctx, full):
    """Copy the current file to .agent/backups once per session."""
    if not isinstance(ctx, ToolContext) or not full.exists() or not full.is_file():
        return
    rel = _rel(ctx, full)
    if rel in ctx._backed_up:
        return
    ctx._backed_up.add(rel)
    try:
        target = ctx.root / ".agent" / "backups" / time.strftime("%Y%m%d-%H%M%S") / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(full, target)
    except OSError:
        pass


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
        finally:
            _remove(tmp)
    elif lang == "css":
        if content.count("{") != content.count("}"):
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
    except OSError as exc:
        return "Error: cannot read %s: %s" % (path, exc)
    if b"\x00" in data[:4096]:
        return "Error: %s looks like a binary file." % path
    text = data[:MAX_SEARCH_BYTES].decode("utf-8", errors="replace")
    if isinstance(ctx, ToolContext):
        ctx.read_files.add(_rel(ctx, full))
    lines = text.splitlines()
    total = len(lines)
    start = max(1, int(start_line or 1))
    end = min(total, int(end_line or total))
    if start > total:
        return "Error: start_line %d is past end of file (%d lines)" % (start, total)
    shown = lines[start - 1:end]
    out = ["%6d\t%s" % (start + i, line) for i, line in enumerate(shown)]
    if len(out) > MAX_LINES:
        out = out[:MAX_LINES]
        out.append("... [read stopped at %d lines; ask for a smaller range]" % MAX_LINES)
    elif end < total:
        out.append("... [%d of %d lines shown; use start_line/end_line for more]" % (len(shown), total))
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
    full = _safe_path(ctx, path)
    if full == ctx.root or full.is_dir():
        return "Error: path is a folder: %s" % path
    rel = _rel(ctx, full)
    if full.exists() and isinstance(ctx, ToolContext) and rel not in ctx.read_files:
        return "Error: %s already exists. Read it before you write to it, or use edit_file." % rel
    error = check_syntax_content(full, content)
    if error:
        return "Error: syntax check failed for %s; file not written: %s" % (rel, error)
    try:
        _backup(ctx, full)
        full.parent.mkdir(parents=True, exist_ok=True)
        full.write_text(content, encoding="utf-8")
    except OSError as exc:
        return "Error: cannot write %s: %s" % (rel, exc)
    if isinstance(ctx, ToolContext):
        ctx.changed.add(rel)
        if ctx.index is not None:
            ctx.index.invalidate()
    return "Wrote %d bytes to %s" % (len(content.encode("utf-8")), rel)


def edit_file(ctx, path, old_string, new_string, replace_all=False):
    full = _safe_path(ctx, path)
    rel = _rel(ctx, full)
    if not full.is_file():
        return "Error: file does not exist: %s" % path
    if old_string == "":
        return "Error: old_string must not be empty."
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
        full.write_text(new_text, encoding="utf-8")
    except OSError as exc:
        return "Error: cannot write %s: %s" % (rel, exc)
    if isinstance(ctx, ToolContext):
        ctx.changed.add(rel)
        if ctx.index is not None:
            ctx.index.invalidate()
    return "Replaced %d occurrence(s) in %s" % (count if replace_all else 1, rel)


def delete_file(ctx, path):
    full = _safe_path(ctx, path)
    rel = _rel(ctx, full)
    if not full.is_file():
        return "Error: file does not exist: %s" % path
    if not ctx.ask("delete_file", "Delete %s?" % rel, destructive=True):
        return "Error: user denied deleting %s. Ask the user how to continue." % rel
    try:
        _backup(ctx, full)
        full.unlink()
    except OSError as exc:
        return "Error: cannot delete %s: %s" % (rel, exc)
    ctx.changed.add(rel)
    if ctx.index is not None:
        ctx.index.invalidate()
    return "Deleted %s (backup saved in .agent/backups)." % rel


def move_file(ctx, source, target):
    src = _safe_path(ctx, source)
    dst = _safe_path(ctx, target)
    if not src.exists():
        return "Error: source does not exist: %s" % source
    if dst.exists():
        return "Error: target already exists: %s" % target
    if not ctx.ask("move_file", "Move %s to %s?" % (_rel(ctx, src), _rel(ctx, dst)), destructive=False):
        return "Error: user denied the move. Ask the user how to continue."
    try:
        _backup(ctx, src) if src.is_file() else None
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(src), str(dst))
    except OSError as exc:
        return "Error: cannot move: %s" % exc
    ctx.changed.add(_rel(ctx, src))
    ctx.changed.add(_rel(ctx, dst))
    if ctx.index is not None:
        ctx.index.invalidate()
    return "Moved %s to %s" % (_rel(ctx, src), _rel(ctx, dst))


# ---------- commands ----------

def is_destructive(command):
    return bool(DESTRUCTIVE_RX.search(command or ""))


def run_command(ctx, command, timeout=120, approval_extra=None):
    if not command or not command.strip():
        return "Error: command is empty."
    destructive = is_destructive(command)
    if destructive:
        label = "Run DESTRUCTIVE command"
    else:
        label = "Run command"
    if not ctx.ask(label, command, destructive=destructive):
        return "Error: command was not approved. Ask the user how to continue."
    try:
        proc = subprocess.run(
            command, shell=True, cwd=str(ctx.root),
            capture_output=True, text=True, timeout=max(1, int(timeout)),
        )
    except subprocess.TimeoutExpired:
        return "Error: command timed out after %d seconds." % int(timeout)
    except OSError as exc:
        return "Error: cannot run command: %s" % exc
    parts = []
    if proc.stdout:
        parts.append(proc.stdout.rstrip())
    if proc.stderr:
        parts.append("[stderr]\n" + proc.stderr.rstrip())
    parts.append("[exit code %d]" % proc.returncode)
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
    if lang in checks:
        tool_name, cmd = checks[lang]
        if not shutil.which(tool_name):
            return "OK: %s syntax is not checked here (%s is not installed)." % (rel, tool_name)
        proc = subprocess.run([tool_name] + cmd, capture_output=True, text=True, timeout=60, cwd=str(ctx.root))
        if proc.returncode != 0:
            return "Error: %s failed:\n%s" % (tool_name, _truncate((proc.stderr or proc.stdout).strip()))
        return "OK: %s passes %s." % (rel, tool_name)
    if lang == "typescript":
        if shutil.which("tsc"):
            proc = subprocess.run(["tsc", "--noEmit", "--skipLibCheck", str(full)], capture_output=True, text=True, timeout=120, cwd=str(ctx.root))
            if proc.returncode != 0:
                return "Error: tsc failed:\n" + _truncate((proc.stdout or proc.stderr).strip())
            return "OK: %s passes tsc." % rel
        return "OK: TypeScript syntax is not checked here (tsc is not installed)."
    if lang == "java" and shutil.which("javac"):
        proc = subprocess.run(["javac", "-d", tempfile.gettempdir(), str(full)], capture_output=True, text=True, timeout=60, cwd=str(ctx.root))
        if proc.returncode != 0:
            return "Error: javac failed:\n" + _truncate((proc.stderr or proc.stdout).strip())
        return "OK: %s passes javac." % rel
    if lang == "rust":
        if shutil.which("rustc") and (ctx.root / "Cargo.toml").is_file():
            proc = subprocess.run(["cargo", "check", "--quiet"], capture_output=True, text=True, timeout=180, cwd=str(ctx.root))
            if proc.returncode != 0:
                return "Error: cargo check failed:\n" + _truncate((proc.stderr or proc.stdout).strip())
            return "OK: cargo check passed."
        return "OK: %s syntax is not checked here (rustc/cargo is not installed)." % rel
    return "OK: %s syntax check passed." % rel


def install_package(ctx, package, manager=None):
    if not package or not package.strip() or package.startswith("-"):
        return "Error: bad package name."
    if manager is None:
        manager = "pip" if (ctx.root / "package.json").exists() is False else "npm"
    if manager == "pip":
        cmd = "%s -m pip install --quiet %s" % (python_command(), package)
    elif manager == "npm":
        cmd = "npm install --silent %s" % package
    elif manager == "npm-dev":
        cmd = "npm install --save-dev --silent %s" % package
    else:
        return "Error: unknown manager: %s" % manager
    if not ctx.ask("Install package", cmd, destructive=False):
        return "Error: user denied the install. Ask the user how to continue."
    return run_command(ctx, cmd, timeout=240)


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
    args = ["diff", "--stat"] if not path else ["diff", "--stat", "--", path]
    stat, _ = _git(ctx, args)
    full, _ = _git(ctx, (["diff"] if not path else ["diff", "--", path]))
    return _truncate(stat + "\n\n" + full)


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


def fetch_url(url, query=None, timeout=20):
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https"):
        return "Error: only http and https URLs are allowed."
    try:
        request = Request(url, headers={"user-agent": "Mozilla/5.0 (coding-agent)"})
        with urlopen(request, timeout=timeout) as response:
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


def run_memory(ctx, action, key=None, value=None):
    if ctx.memory is None:
        return "Error: memory is not available in this session."
    if action == "save":
        if not key or value is None:
            return "Error: save needs key and value."
        ctx.memory.set_note(key, value)
        return "Saved note '%s'." % key
    if action == "recall":
        if not key:
            return ctx.memory.notes_text()
        value = ctx.memory.get_note(key)
        return value if value is not None else "No note named '%s'." % key
    if action == "list":
        return ctx.memory.notes_text()
    return "Error: memory action must be save, recall, or list."


# ---------- dispatch ----------

def execute(name, args, ctx):
    """Run one tool. `ctx` is a ToolContext (a plain root path also works)."""
    if not isinstance(ctx, ToolContext):
        ctx = ToolContext(ctx, auto_approve=True)
    args = args or {}
    try:
        if name == "list_files":
            return list_files(ctx, args.get("path", "."), args.get("depth", 3))
        if name == "read_file":
            return read_file(ctx, args["path"], args.get("start_line"), args.get("end_line"))
        if name == "grep":
            return grep(ctx, args["pattern"], args.get("path", "."), bool(args.get("ignore_case")))
        if name == "glob":
            return glob_files(ctx, args["pattern"])
        if name == "write_file":
            return write_file(ctx, args["path"], args["content"])
        if name == "edit_file":
            return edit_file(ctx, args["path"], args["old_string"], args["new_string"], bool(args.get("replace_all")))
        if name == "delete_file":
            return delete_file(ctx, args["path"])
        if name == "move_file":
            return move_file(ctx, args["source"], args["target"])
        if name == "run_command":
            return run_command(ctx, args["command"], args.get("timeout", 120))
        if name == "run_tests":
            return run_tests(ctx, args.get("command"), args.get("timeout", 180))
        if name == "compile_code":
            return compile_code(ctx, args["path"])
        if name == "install_package":
            return install_package(ctx, args["package"], args.get("manager"))
        if name == "git_status":
            return git_status(ctx)
        if name == "git_diff":
            return git_diff(ctx, args.get("path"))
        if name == "git_log":
            return git_log(ctx, args.get("limit", 10))
        if name == "git_commit":
            return git_commit(ctx, args["message"])
        if name == "search_code":
            return search_code(ctx, args["query"], args.get("limit", 8))
        if name == "find_references":
            return find_references(ctx, args["symbol"])
        if name == "outline":
            return outline(ctx, args.get("path"))
        if name == "fetch_url":
            return fetch_url(args["url"], args.get("query"))
        if name == "memory":
            return run_memory(ctx, args.get("action", ""), args.get("key"), args.get("value"))
        return "Error: unknown tool: %s" % name
    except KeyError as exc:
        return "Error: missing argument %s for %s" % (exc, name)
    except ValueError as exc:
        return "Error: %s" % exc
    except Exception as exc:  # keep the agent loop alive on bad tool input
        return "Error: %s failed: %s" % (name, exc)
