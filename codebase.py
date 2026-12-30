"""Codebase intelligence: incremental index, BM25 semantic-aware code search,
symbol relationship tracking, dependency graph (forward & reverse), change
impact analysis, cycle detection, and inverted reference index.

Uses only the standard library and caches to .agent/cache/index.json so a
second run is fast. Thread-safe for parallel multi-agent reviews.
"""

import ast
import json
import math
import os
import re
import threading
from collections import Counter, defaultdict, deque
from pathlib import Path

CACHE_VERSION = 2
MAX_FILES_DEFAULT = 5000
MAX_FILE_BYTES = 500_000

SKIP_DIRS = {
    ".git", ".hg", ".svn", "node_modules", "__pycache__", ".venv", "venv",
    ".gradle", ".idea", ".kotlin", "build", "dist", ".build-outputs",
    ".pytest_cache", ".mypy_cache", "target", ".agent", ".next", "coverage",
}
LANG_BY_EXT = {
    ".py": "python", ".c": "c", ".h": "c", ".cpp": "cpp", ".cc": "cpp", ".cxx": "cpp",
    ".hpp": "cpp", ".java": "java", ".js": "javascript", ".mjs": "javascript",
    ".cjs": "javascript", ".jsx": "javascript", ".ts": "typescript", ".tsx": "typescript",
    ".rs": "rust", ".go": "go", ".sql": "sql", ".html": "html", ".htm": "html",
    ".css": "css", ".json": "json", ".md": "markdown", ".sh": "shell",
    ".yaml": "yaml", ".yml": "yaml", ".toml": "toml", ".xml": "xml",
}

TOKEN_RX = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
CAMEL_RX = re.compile(r"([a-z0-9])([A-Z])")
CAMEL_ACRONYM_RX = re.compile(r"([A-Z]+)([A-Z][a-z])")
STOP_WORDS = {
    "the", "and", "for", "that", "this", "with", "from", "are", "was", "were", "have",
    "has", "not", "but", "you", "your", "into", "will", "can", "all", "any", "our",
    "its", "then", "than", "when", "what", "how", "why", "use", "using", "used",
    "self", "cls", "def", "return", "none", "true", "false", "import", "var", "let",
    "const", "function", "class",
}
IGNORED_SYMBOLS = {"if", "for", "while", "switch", "catch", "return", "new", "else"}

# Pre-compiled per-language regex patterns for fast indexing
_RAW_PATTERNS = {
    "javascript": [
        (r"\bclass\s+(\w+)", "class"),
        (r"\bfunction\s+(\w+)", "def"),
        (r"\b(?:const|let|var)\s+(\w+)\s*=\s*(?:async\s*)?(?:function|\([^)]*\)\s*=>|\w+\s*=>)", "def"),
        (r"^\s*(?:async\s+)?(\w+)\s*\([^)]*\)\s*\{", "def"),
    ],
    "typescript": [
        (r"\b(?:class|interface|type|enum)\s+(\w+)", "class"),
        (r"\bfunction\s+(\w+)", "def"),
        (r"\b(?:const|let|var)\s+(\w+)\s*=\s*(?:async\s*)?(?:function|\([^)]*\)\s*=>|\w+\s*=>)", "def"),
        (r"^\s*(?:public|private|protected|static|async|\s)*(\w+)\s*\([^)]*\)\s*(?::[^{]+)?\{", "def"),
    ],
    "go": [
        (r"^\s*func\s+(?:\([^)]*\)\s*)?(\w+)", "def"),
        (r"^\s*type\s+(\w+)\s+(?:struct|interface)", "class"),
    ],
    "rust": [
        (r"^\s*(?:pub\s+)?(?:async\s+)?fn\s+(\w+)", "def"),
        (r"^\s*(?:pub\s+)?(?:struct|enum|trait)\s+(\w+)", "class"),
    ],
    "java": [
        (r"\b(?:class|interface|enum|record)\s+(\w+)", "class"),
        (r"^\s*(?:(?:public|private|protected|static|final|abstract|synchronized)\s+)*[\w<>\[\],\s]+\s+(\w+)\s*\([^;]*\)\s*(?:throws\s+[\w,\s]+)?\{", "def"),
    ],
    "c": [
        (r"^\s*(?:static\s+|inline\s+)*[\w\s\*]+?\b(\w+)\s*\([^;{]*\)\s*\{", "def"),
        (r"^\s*(?:struct|enum|union)\s+(\w+)", "class"),
    ],
    "cpp": [
        (r"^\s*(?:static\s+|inline\s+|virtual\s+|template\s*<[^>]*>\s*)*[\w:\*&<>\s]+?\b(\w+)\s*\([^;{]*\)\s*(?:const\s*)?\{", "def"),
        (r"^\s*(?:class|struct|enum|namespace)\s+(\w+)", "class"),
    ],
    "sql": [(r"(?i)\bcreate\s+(?:or\s+replace\s+)?(table|view|index|function|procedure)\s+(\w+)", "class")],
    "css": [(r"^([.#]?[\w-]+(?:\s+[.#]?[\w-]+)*)\s*\{", "selector")],
    "html": [(r"<title>([^<]+)</title>", "title")],
}
COMPILED_PATTERNS = {
    lang: [(re.compile(rx, re.MULTILINE), kind) for rx, kind in items]
    for lang, items in _RAW_PATTERNS.items()
}
IMPORT_RX = {
    "js_ts": re.compile(r"""(?:from\s+|require\(\s*)['"]([^'"]+)['"]"""),
    "c_cpp": re.compile(r'#include\s+"([^"]+)"'),
    "go": re.compile(r'"([\w./-]+/[\w.-]+)"'),
    "rust": re.compile(r"^\s*use\s+([\w:]+)", re.MULTILINE),
    "java": re.compile(r"^\s*import\s+([\w.]+)", re.MULTILINE),
}


def _words(text, include_raw=True):
    """Tokenize code/text with CamelCase and snake_case splitting + light stemming."""
    words = []
    for token in TOKEN_RX.findall(text or ""):
        low = token.lower()
        if include_raw and len(low) >= 2 and low not in STOP_WORDS:
            words.append(low)
            if len(low) > 3 and low.endswith("s") and not low.endswith("ss"):
                words.append(low[:-1])
        # Fast-path: only split identifiers that contain underscores or internal uppercase
        if "_" in token or any("A" <= ch <= "Z" for ch in token[1:]):
            expanded = CAMEL_ACRONYM_RX.sub(r"\1 \2", token)
            expanded = CAMEL_RX.sub(r"\1 \2", expanded)
            for part in expanded.replace("_", " ").split():
                w = part.lower()
                if len(w) < 2 or w in STOP_WORDS:
                    continue
                if w != low or not include_raw:
                    words.append(w)
                    if len(w) > 3 and w.endswith("s") and not w.endswith("ss"):
                        words.append(w[:-1])
    return words


def _is_test_path(rel):
    low = rel.lower()
    name = low.rsplit("/", 1)[-1]
    return (
        "/tests/" in ("/" + low)
        or "/test/" in ("/" + low)
        or name.startswith("test_")
        or name.endswith(("_test.py", ".test.js", ".spec.js", ".test.ts", ".spec.ts", "_test.go", "test.java"))
    )


def _python_signature(node):
    """Format a compact Python function/async-function signature."""
    try:
        args = []
        pos = list(getattr(node.args, "posonlyargs", [])) + list(node.args.args)
        for a in pos[:6]:
            args.append(a.arg)
        if node.args.vararg:
            args.append("*" + node.args.vararg.arg)
        if node.args.kwarg:
            args.append("**" + node.args.kwarg.arg)
        if len(pos) > 6:
            args.append("...")
        return "(%s)" % ", ".join(args)
    except Exception:
        return "()"


class CodeIndex:
    def __init__(self, root, max_files=MAX_FILES_DEFAULT):
        self.root = Path(root).resolve()
        self.max_files = max(100, int(max_files))
        self.files = {}  # rel -> entry
        self.dependents = {}  # rel -> [files importing rel]
        self._inverted = {}  # lower token -> set(rel)
        self._sym_tokens = {}
        self._doc_tokens = {}
        self._path_tokens = {}
        self._df = Counter()
        self._avg_doc_len = 1.0
        self.dirty = True
        self._walk_sig = None
        self._lock = threading.RLock()
        self._cache_path = self.root / ".agent" / "cache" / "index.json"
        self._load_cache()

    # ---------- persistence ----------
    def _load_cache(self):
        try:
            data = json.loads(self._cache_path.read_text(encoding="utf-8"))
            if isinstance(data, dict) and data.get("version") == CACHE_VERSION:
                self.files = data.get("files", {})
                self._rebuild_derived()
        except (OSError, ValueError):
            self.files = {}

    def _save_cache(self):
        try:
            self._cache_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self._cache_path.with_suffix(".%d.tmp" % os.getpid())
            tmp.write_text(json.dumps({"version": CACHE_VERSION, "files": self.files}), encoding="utf-8")
            os.replace(tmp, self._cache_path)
        except OSError:
            pass

    def invalidate(self):
        with self._lock:
            self.dirty = True

    # ---------- indexing ----------
    def _walk(self):
        found = []
        for current, dirs, names in os.walk(self.root):
            dirs[:] = sorted(d for d in dirs if d not in SKIP_DIRS)
            for name in sorted(names):
                if name.endswith((".pyc", ".min.js", ".min.css", ".map", ".lock")):
                    continue
                path = Path(current) / name
                rel = str(path.relative_to(self.root)).replace("\\", "/")
                try:
                    stat = path.stat()
                except OSError:
                    continue
                if stat.st_size > MAX_FILE_BYTES:
                    continue
                if LANG_BY_EXT.get(path.suffix.lower()) is None and name not in ("Makefile", "Dockerfile"):
                    continue
                found.append((rel, path, stat.st_mtime, stat.st_size))
                if len(found) >= self.max_files:
                    return found
        return found

    def refresh(self, force=False):
        with self._lock:
            found = self._walk()
            signature = tuple((rel, mtime, size) for rel, _path, mtime, size in found)
            if not force and not self.dirty and getattr(self, "_walk_sig", None) == signature:
                return self
            new_files = {}
            changed = False
            for rel, path, mtime, size in found:
                old = self.files.get(rel)
                if not force and old and old.get("mtime") == mtime and old.get("size") == size:
                    new_files[rel] = old
                    continue
                changed = True
                try:
                    text = path.read_text(encoding="utf-8", errors="replace")
                except OSError:
                    continue
                lang = LANG_BY_EXT.get(path.suffix.lower(), name_lang(path.name))
                entry = self._parse(rel, lang, text)
                entry["mtime"] = mtime
                entry["size"] = size
                entry["lines"] = text.count("\n") + 1
                counts = Counter(_words(text))
                entry["tokens"] = dict(counts.most_common(500))
                entry["doc_len"] = sum(entry["tokens"].values())
                # Keep raw lowercase identifier set for fast exact reference lookup
                entry["raw_ids"] = sorted({t.lower() for t in TOKEN_RX.findall(text) if len(t) <= 64})[:1200]
                new_files[rel] = entry
            if set(new_files) != set(self.files):
                changed = True
            self.files = new_files
            self._resolve_imports()
            self._rebuild_derived()
            self.dirty = False
            self._walk_sig = signature
            if changed or force or not self._cache_path.exists():
                self._save_cache()
            return self

    def _rebuild_derived(self):
        """Build reverse dependency graph, inverted token index, and BM25 stats."""
        rev = defaultdict(list)
        inverted = defaultdict(set)
        df = Counter()
        total_len = 0
        sym_tok_cache = {}
        doc_tok_cache = {}
        path_tok_cache = {}
        for rel, entry in self.files.items():
            for dep in entry.get("deps", []):
                if rel not in rev[dep]:
                    rev[dep].append(rel)
            tokens = entry.get("tokens", {})
            total_len += entry.get("doc_len") or sum(tokens.values())
            for tok in tokens:
                df[tok] += 1
            raw_ids = entry.get("raw_ids")
            if raw_ids:
                for ident in raw_ids:
                    inverted[ident].add(rel)
            else:
                for tok in tokens:
                    inverted[tok].add(rel)
            sym_tok_cache[rel] = frozenset(
                _words(" ".join(s["name"] + " " + s.get("doc", "") for s in entry.get("symbols", [])))
            )
            doc_tok_cache[rel] = frozenset(_words(entry.get("doc", "")))
            path_tok_cache[rel] = frozenset(_words(rel))
        self.dependents = {k: sorted(v) for k, v in rev.items()}
        self._inverted = inverted
        self._sym_tokens = sym_tok_cache
        self._doc_tokens = doc_tok_cache
        self._path_tokens = path_tok_cache
        self._df = df
        self._avg_doc_len = max(1.0, total_len / max(1, len(self.files)))

    def _parse(self, rel, lang, text):
        symbols, imports, doc = [], [], ""
        if lang == "python":
            try:
                tree = ast.parse(text)
                doc = (ast.get_docstring(tree) or "").splitlines()[0][:140] if ast.get_docstring(tree) else ""

                def visit_body(body, scope=""):
                    for node in body:
                        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                            sdoc = ast.get_docstring(node)
                            sym = {
                                "name": node.name,
                                "kind": "def",
                                "line": node.lineno,
                                "sig": _python_signature(node),
                            }
                            if scope:
                                sym["scope"] = scope
                            if sdoc:
                                sym["doc"] = sdoc.splitlines()[0][:100]
                            symbols.append(sym)
                        elif isinstance(node, ast.ClassDef):
                            cdoc = ast.get_docstring(node)
                            bases = []
                            for b in node.bases[:3]:
                                if isinstance(b, ast.Name):
                                    bases.append(b.id)
                                elif isinstance(b, ast.Attribute):
                                    bases.append(b.attr)
                            sym = {"name": node.name, "kind": "class", "line": node.lineno}
                            if bases:
                                sym["bases"] = bases
                            if cdoc:
                                sym["doc"] = cdoc.splitlines()[0][:100]
                            symbols.append(sym)
                            visit_body(node.body, scope=node.name)

                visit_body(tree.body)
                for node in ast.walk(tree):
                    if isinstance(node, ast.Import):
                        for alias in node.names:
                            imports.append(alias.name)
                    elif isinstance(node, ast.ImportFrom):
                        prefix = "." * (node.level or 0)
                        if node.module:
                            imports.append(prefix + node.module)
                        elif prefix:
                            # `from . import foo`
                            for alias in node.names:
                                imports.append(prefix + alias.name)
            except SyntaxError:
                pass
        else:
            for rx, kind in COMPILED_PATTERNS.get(lang, []):
                for match in rx.finditer(text):
                    groups = match.groups()
                    name = groups[0] if kind != "sql" else groups[1]
                    line = text.count("\n", 0, match.start()) + 1
                    symbols.append({"name": name, "kind": kind, "line": line})
            if lang in ("javascript", "typescript"):
                for match in IMPORT_RX["js_ts"].finditer(text):
                    imports.append(match.group(1))
            elif lang in ("c", "cpp"):
                for match in IMPORT_RX["c_cpp"].finditer(text):
                    imports.append(match.group(1))
            elif lang == "go":
                for match in IMPORT_RX["go"].finditer(text):
                    imports.append(match.group(1))
            elif lang == "rust":
                for match in IMPORT_RX["rust"].finditer(text):
                    imports.append(match.group(1))
            elif lang == "java":
                for match in IMPORT_RX["java"].finditer(text):
                    imports.append(match.group(1))

        seen, deduped = set(), []
        for sym in symbols:
            if sym["name"] in IGNORED_SYMBOLS:
                continue
            key = (sym.get("scope", ""), sym["name"], sym["kind"])
            if key not in seen:
                seen.add(key)
                deduped.append(sym)
        return {
            "lang": lang,
            "doc": doc,
            "symbols": deduped[:300],
            "imports": list(dict.fromkeys(imports))[:120],
            "deps": [],
        }

    def _resolve_imports(self):
        """Map imports (including relative Python imports) to local repo files."""
        by_module = {}
        for rel in self.files:
            if rel.endswith(".py"):
                dotted = rel[:-3].replace("/", ".")
                by_module[dotted] = rel
                if dotted.endswith(".__init__"):
                    by_module[dotted[:-9]] = rel

        for rel, entry in self.files.items():
            deps = []
            lang = entry.get("lang")
            pkg_parts = rel.split("/")[:-1]
            for imp in entry.get("imports", []):
                target = None
                if lang == "python":
                    if imp.startswith("."):
                        dots = len(imp) - len(imp.lstrip("."))
                        rest = imp[dots:]
                        up = dots - 1
                        if up <= len(pkg_parts):
                            base_parts = pkg_parts[: len(pkg_parts) - up] if up else list(pkg_parts)
                            full_mod = ".".join(base_parts + ([rest] if rest else []))
                            for candidate in (full_mod, full_mod + ".__init__"):
                                if candidate in by_module and by_module[candidate] != rel:
                                    target = by_module[candidate]
                                    break
                    else:
                        for candidate in (imp, imp + ".__init__"):
                            if candidate in by_module and by_module[candidate] != rel:
                                target = by_module[candidate]
                                break
                elif lang in ("javascript", "typescript") and imp.startswith("."):
                    base = os.path.normpath(os.path.join(os.path.dirname(rel), imp)).replace("\\", "/")
                    for suffix in ("", ".js", ".ts", ".jsx", ".tsx", ".mjs", ".json", "/index.js", "/index.ts"):
                        cand = base + suffix
                        if cand in self.files and cand != rel:
                            target = cand
                            break
                elif lang in ("c", "cpp"):
                    base = os.path.normpath(os.path.join(os.path.dirname(rel), imp)).replace("\\", "/")
                    if base in self.files and base != rel:
                        target = base
                if target and target not in deps:
                    deps.append(target)
            entry["deps"] = deps

    # ---------- dependency graph & impact analysis ----------
    def dependency_graph(self):
        """Return forward deps, reverse dependents, and detected cycles."""
        with self._lock:
            self.refresh()
            nodes = {}
            for rel in sorted(self.files):
                nodes[rel] = {
                    "deps": list(self.files[rel].get("deps", [])),
                    "dependents": list(self.dependents.get(rel, [])),
                }
            return {"nodes": nodes, "cycles": self.find_cycles()}

    def find_cycles(self, max_cycles=10):
        """Detect circular import chains in the dependency graph."""
        with self._lock:
            self.refresh()
            WHITE, GRAY, BLACK = 0, 1, 2
            color = {}
            stack = []
            cycles = []
            seen_keys = set()

            def dfs(node):
                if len(cycles) >= max_cycles:
                    return
                color[node] = GRAY
                stack.append(node)
                for nxt in self.files.get(node, {}).get("deps", []):
                    c = color.get(nxt, WHITE)
                    if c == GRAY:
                        try:
                            start = stack.index(nxt)
                            cycle = stack[start:] + [nxt]
                            key = tuple(sorted(cycle[:-1]))
                            if key not in seen_keys:
                                seen_keys.add(key)
                                cycles.append(cycle)
                        except ValueError:
                            pass
                    elif c == WHITE and nxt in self.files:
                        dfs(nxt)
                stack.pop()
                color[node] = BLACK

            for rel in sorted(self.files):
                if color.get(rel, WHITE) == WHITE:
                    dfs(rel)
            return cycles

    def impact_of(self, paths, max_depth=4):
        """Compute direct/transitive dependents and likely affected tests for changed files."""
        with self._lock:
            self.refresh()
            normalized = [self._rel(p) for p in (paths or []) if p]
            seed = set(normalized)
            direct = set()
            transitive = set()
            dependencies = set()
            for rel in seed:
                for d in self.files.get(rel, {}).get("deps", []):
                    if d not in seed:
                        dependencies.add(d)
                for rev in self.dependents.get(rel, []):
                    if rev not in seed:
                        direct.add(rev)

            queue = deque((r, 1) for r in direct)
            visited = seed | direct
            while queue:
                curr, depth = queue.popleft()
                if depth >= max_depth:
                    continue
                for nxt in self.dependents.get(curr, []):
                    if nxt not in visited:
                        visited.add(nxt)
                        transitive.add(nxt)
                        queue.append((nxt, depth + 1))

            affected_tests = sorted(
                f for f in (seed | direct | transitive) if _is_test_path(f)
            )
            return {
                "files": sorted(seed),
                "dependencies": sorted(dependencies),
                "direct": sorted(direct),
                "transitive": sorted(transitive),
                "affected_tests": affected_tests,
            }

    def architecture_summary(self):
        """Summarize key architectural hubs, entry points, tests, and cycles."""
        with self._lock:
            self.refresh()
            hubs = sorted(
                ((rel, len(self.dependents.get(rel, []))) for rel in self.files),
                key=lambda item: (-item[1], item[0]),
            )
            top_hubs = [(r, c) for r, c in hubs[:6] if c > 0]
            test_files = [r for r in sorted(self.files) if _is_test_path(r)]
            cycles = self.find_cycles()
            return {
                "files": len(self.files),
                "test_files": len(test_files),
                "hubs": top_hubs,
                "cycles": cycles,
            }

    def architecture_profile(self):
        """Deep project understanding: languages, frameworks, entry points,
        execution flow, dependencies, and objective architectural problems."""
        with self._lock:
            self.refresh()
            info = self.project_info()
            langs = Counter(e["lang"] for e in self.files.values())
            test_files = [r for r in sorted(self.files) if _is_test_path(r)]
            cycles = self.find_cycles()

            frameworks = []
            dep_blobs = []
            for name in ("package.json", "pyproject.toml", "requirements.txt", "setup.py",
                         "Cargo.toml", "go.mod", "pom.xml", "build.gradle", "Gemfile"):
                p = self.root / name
                if p.is_file():
                    try:
                        dep_blobs.append(p.read_text(encoding="utf-8", errors="replace").lower())
                    except OSError:
                        pass
            for fw, marker in (
                ("flask", "flask"), ("django", "django"), ("fastapi", "fastapi"),
                ("starlette", "starlette"), ("tornado", "tornado"), ("pyramid", "pyramid"),
                ("pytest", "pytest"), ("celery", "celery"), ("sqlalchemy", "sqlalchemy"),
                ("react", "react"), ("vue", "vue"), ("angular", "@angular"),
                ("svelte", "svelte"), ("next.js", "next"), ("express", "express"),
                ("vite", "vite"), ("webpack", "webpack"), ("tailwind", "tailwindcss"),
                ("electron", "electron"), ("spring", "spring-boot"), ("actix", "actix"),
                ("gin", "gin-gonic"), ("pytorch", "torch"), ("tensorflow", "tensorflow"),
                ("scikit-learn", "scikit-learn"), ("numpy", "numpy"),
            ):
                if any(marker in blob for blob in dep_blobs):
                    frameworks.append(fw)

            entry_points = []
            for rel in sorted(self.files):
                base = os.path.basename(rel)
                lang = self.files[rel]["lang"]
                if base in ("__main__.py", "main.py", "app.py", "server.py", "cli.py",
                            "manage.py", "wsgi.py", "asgi.py", "index.js", "index.ts",
                            "main.js", "main.ts", "main.go", "main.rs", "Program.cs"):
                    entry_points.append(rel)
                elif lang == "python" and not _is_test_path(rel):
                    try:
                        text = (self.root / rel).read_text(encoding="utf-8", errors="replace")
                        if 'if __name__ == "__main__":' in text or "if __name__ == '__main__':" in text:
                            entry_points.append(rel)
                    except OSError:
                        pass
            entry_points = list(dict.fromkeys(entry_points))[:20]

            hubs = sorted(
                ((rel, len(self.dependents.get(rel, []))) for rel in self.files),
                key=lambda item: (-item[1], item[0]),
            )
            top_hubs = [{"file": r, "dependents": c} for r, c in hubs[:8] if c > 0]

            # Execution flow: entry points -> their direct dependencies (first wave)
            flow = []
            for ep in entry_points[:6]:
                deps = self.files.get(ep, {}).get("deps", [])
                if deps or len(self.dependents.get(ep, [])) > 0:
                    flow.append({"entry": ep, "imports": deps[:8],
                                 "dependents": self.dependents.get(ep, [])[:8]})

            problems = []
            for cycle in cycles:
                problems.append({
                    "kind": "circular_dependency", "severity": "warning",
                    "detail": " -> ".join(cycle), "files": list(dict.fromkeys(cycle)),
                })
            for r, c in hubs[:5]:
                if c >= 5:
                    problems.append({
                        "kind": "high_fanout_hub", "severity": "info",
                        "detail": "%s is imported by %d modules" % (r, c), "files": [r],
                    })
            orphans = [
                r for r in sorted(self.files)
                if self.files[r]["lang"] in ("python", "javascript", "typescript", "go", "rust", "java")
                and not self.files[r].get("deps") and not self.dependents.get(r)
                and not _is_test_path(r) and r not in entry_points
            ]
            if orphans:
                problems.append({
                    "kind": "orphan_modules", "severity": "info",
                    "detail": "%d module(s) have no local imports or dependents: %s"
                              % (len(orphans), ", ".join(orphans[:6])),
                    "files": orphans[:10],
                })
            large_files = [
                (r, e.get("lines", 0)) for r, e in self.files.items()
                if e.get("lines", 0) > 1000 and e["lang"] in ("python", "javascript", "typescript", "go", "rust", "java")
            ]
            for r, lines in sorted(large_files, key=lambda x: -x[1])[:5]:
                problems.append({
                    "kind": "large_module", "severity": "info",
                    "detail": "%s has %d lines" % (r, lines), "files": [r],
                })
            if self.files and len(test_files) == 0:
                problems.append({
                    "kind": "no_tests", "severity": "warning",
                    "detail": "No test files detected in the repository.", "files": [],
                })

            public_symbols = sum(
                1 for e in self.files.values() for s in e["symbols"]
                if s["kind"] in ("class", "def") and not s.get("scope")
            )
            return {
                "project_type": info.get("type", "unknown"),
                "languages": dict(langs.most_common()),
                "frameworks": frameworks,
                "scripts": info.get("scripts", []),
                "dependencies": info.get("deps", []),
                "entry_points": entry_points,
                "execution_flow": flow,
                "hubs": top_hubs,
                "test_files": test_files[:50],
                "test_count": len(test_files),
                "public_symbols": public_symbols,
                "cycles": cycles,
                "problems": problems,
                "files": len(self.files),
            }

    def knowledge_graph(self, max_nodes=180):
        """Return a navigable file + symbol knowledge graph for visualization."""
        with self._lock:
            self.refresh()
            rels = sorted(self.files, key=lambda r: (-len(self.dependents.get(r, [])), r))[:max_nodes]
            nodes = []
            for rel in rels:
                e = self.files[rel]
                top_syms = [s for s in e["symbols"] if s["kind"] in ("class", "def")][:12]
                nodes.append({
                    "id": rel, "label": os.path.basename(rel), "kind": "test" if _is_test_path(rel) else "file",
                    "lang": e["lang"], "lines": e.get("lines", 0),
                    "dependents": len(self.dependents.get(rel, [])),
                    "symbols": [{"name": s["name"], "kind": s["kind"], "line": s["line"]} for s in top_syms],
                })
            allowed = set(rels)
            edges = []
            for rel in rels:
                for dep in self.files[rel].get("deps", []):
                    if dep in allowed:
                        edges.append({"from": rel, "to": dep, "kind": "imports"})
            for rel in rels:
                for test in self.impact_of([rel], max_depth=1).get("affected_tests", []):
                    if test in allowed and test != rel:
                        edges.append({"from": test, "to": rel, "kind": "tests"})
            # de-duplicate directed edges
            seen = set()
            unique = []
            for edge in edges:
                key = (edge["from"], edge["to"], edge["kind"])
                if key not in seen:
                    seen.add(key)
                    unique.append(edge)
            return {"nodes": nodes, "edges": unique}

    # ---------- queries ----------
    def summary(self):
        with self._lock:
            self.refresh()
            langs = Counter(e["lang"] for e in self.files.values())
            total_lines = sum(e.get("lines", 0) for e in self.files.values())
            symbols = sum(len(e["symbols"]) for e in self.files.values())
            parts = ["%d files" % len(self.files), "%d lines" % total_lines, "%d symbols" % symbols]
            lang_text = ", ".join("%s:%d" % (k, v) for k, v in langs.most_common())
            return ", ".join(parts) + (" (" + lang_text + ")" if lang_text else "")

    def index(self):
        """Return the list of files with language, symbols, deps, and dependents."""
        with self._lock:
            self.refresh()
            out = []
            for rel in sorted(self.files):
                e = self.files[rel]
                out.append({
                    "path": rel,
                    "lang": e["lang"],
                    "lines": e.get("lines", 0),
                    "doc": e.get("doc", ""),
                    "symbols": e["symbols"],
                    "deps": e.get("deps", []),
                    "dependents": self.dependents.get(rel, []),
                })
            return out

    def repo_map(self, budget_chars=6000):
        """A compact map of the repo for prompts, prioritized by hub importance."""
        with self._lock:
            self.refresh()
            lines, used = [], 0
            ordered = sorted(self.files)
            for rel in ordered:
                e = self.files[rel]
                syms = [s["name"] for s in e["symbols"] if s["kind"] in ("class", "def") and not s.get("scope")][:10]
                if not syms:
                    syms = [s["name"] for s in e["symbols"] if s["kind"] in ("class", "def")][:10]
                line = "- %s (%s)" % (rel, e["lang"])
                if syms:
                    line += ": " + ", ".join(syms)
                if e.get("deps"):
                    line += " -> imports " + ", ".join(e["deps"][:4])
                if used + len(line) + 1 > budget_chars:
                    lines.append("- ... (%d more files)" % (len(ordered) - len(lines)))
                    break
                lines.append(line)
                used += len(line) + 1
            return "\n".join(lines) if lines else "(no source files yet)"

    def outline(self, path=None):
        with self._lock:
            self.refresh()
            if not path or path == ".":
                return self.repo_map(8000)
            rel = self._rel(path)
            if rel in self.files:
                e = self.files[rel]
                lines = ["%s (%s, %d lines)" % (rel, e["lang"], e.get("lines", 0))]
                if e.get("doc"):
                    lines.append("doc: " + e["doc"])
                if e["imports"]:
                    lines.append("imports: " + ", ".join(e["imports"][:25]))
                if e.get("deps"):
                    lines.append("local deps: " + ", ".join(e["deps"]))
                revs = self.dependents.get(rel, [])
                if revs:
                    lines.append("imported by: " + ", ".join(revs[:15]))
                for sym in e["symbols"]:
                    sig = sym.get("sig", "")
                    bases = ("(%s)" % ", ".join(sym["bases"])) if sym.get("bases") else ""
                    scope = (" [in %s]" % sym["scope"]) if sym.get("scope") else ""
                    doc = ("  # " + sym["doc"]) if sym.get("doc") else ""
                    lines.append("  %s %s%s%s%s (line %d)%s" % (
                        sym["kind"], sym["name"], sig, bases, scope, sym["line"], doc
                    ))
                return "\n".join(lines)
            prefix = rel.rstrip("/") + "/" if rel != "." else ""
            lines = []
            for name in sorted(self.files):
                if name.startswith(prefix):
                    e = self.files[name]
                    syms = [s["name"] for s in e["symbols"] if s["kind"] in ("class", "def")][:8]
                    lines.append("- %s (%s)%s" % (name, e["lang"], (": " + ", ".join(syms)) if syms else ""))
            return "\n".join(lines) if lines else "No indexed files under %s." % path

    def _rel(self, path):
        p = Path(path)
        if p.is_absolute():
            try:
                return str(p.resolve().relative_to(self.root)).replace("\\", "/")
            except ValueError:
                return str(path)
        return str(path).replace("\\", "/").lstrip("./")

    def find_references(self, symbol):
        """Find definitions and usages of `symbol` using the inverted index for speed."""
        symbol = (symbol or "").strip()
        if not symbol or not re.match(r"^[A-Za-z_#.$][\w.#$]*$", symbol):
            return "Error: symbol must be a simple name."
        with self._lock:
            self.refresh()
            sym_low = symbol.lower()
            # Use inverted index when the symbol is a plain identifier
            if re.match(r"^[A-Za-z_][A-Za-z0-9_]*$", symbol) and sym_low in self._inverted:
                candidates = sorted(self._inverted[sym_low])
            elif re.match(r"^[A-Za-z_][A-Za-z0-9_]*$", symbol):
                # Fallback: check if any file imports a local dep matching symbol
                candidates = [rel for rel, e in sorted(self.files.items()) if symbol in e.get("deps", [])]
            else:
                candidates = sorted(self.files)
            rx = re.compile(r"(?<![\w$])" + re.escape(symbol) + r"(?![\w$])")
            hits = []
            for rel in candidates:
                entry = self.files.get(rel)
                if not entry:
                    continue
                try:
                    text = (self.root / rel).read_text(encoding="utf-8", errors="replace")
                except OSError:
                    continue
                def_lines = {s["line"]: s["kind"] for s in entry["symbols"] if s["name"] == symbol}
                for n, line in enumerate(text.splitlines(), 1):
                    if rx.search(line):
                        tag = "DEF " + def_lines[n] if n in def_lines else "use"
                        hits.append("%s:%d [%s]: %s" % (rel, n, tag, line.strip()[:160]))
                        if len(hits) >= 120:
                            hits.append("... [stopped at 120 references]")
                            return "\n".join(hits)
                for dep in entry.get("deps", []):
                    if dep == symbol:
                        hits.append("%s imports %s" % (rel, symbol))
            return "\n".join(hits) if hits else "No references to %s." % symbol

    def score_files(self, query, limit=8):
        """Rank files with BM25 + symbol/path/docstring boosts. Returns [(rel, score, matched)]."""
        with self._lock:
            self.refresh()
            words = set(_words(query))
            if not words:
                return []
            total_docs = max(1, len(self.files))
            avgdl = self._avg_doc_len
            k1, b = 1.5, 0.75
            scored = []
            for rel, entry in self.files.items():
                score = 0.0
                matched = []
                tokens = entry.get("tokens", {})
                doc_len = entry.get("doc_len") or sum(tokens.values()) or 1
                sym_tokens = self._sym_tokens.get(rel) or ()
                doc_tokens = self._doc_tokens.get(rel) or ()
                path_low = rel.lower()
                path_tokens = self._path_tokens.get(rel) or ()
                for w in words:
                    df = self._df.get(w, 0)
                    idf = math.log(1.0 + (total_docs - df + 0.5) / (df + 0.5)) + 0.25
                    tf = tokens.get(w, 0)
                    if tf:
                        denom = tf + k1 * (1.0 - b + b * (doc_len / avgdl))
                        score += idf * ((tf * (k1 + 1.0)) / denom) * 4.0
                        matched.append(w)
                    if w in sym_tokens:
                        score += 5.5 * idf
                        matched.append(w)
                    if w in doc_tokens:
                        score += 2.0 * idf
                        matched.append(w)
                    if w in path_tokens or w in path_low:
                        score += 3.5 * idf
                        matched.append(w)
                if score > 0:
                    scored.append((rel, score, sorted(set(matched))))
            scored.sort(key=lambda item: (-item[1], item[0]))
            return scored[:limit]

    def relevant_files(self, query, limit=8):
        return [rel for rel, _, _ in self.score_files(query, limit)]

    def relevant_context(self, query, limit=6, max_chars=4000):
        """Return compact task-focused context (ranked files, key symbols, dependents)."""
        scored = self.score_files(query, limit=limit)
        if not scored:
            return ""
        files = [rel for rel, _, _ in scored]
        lines = ["Relevant project context:"]
        used = len(lines[0])
        with self._lock:
            for rel, score, matched in scored:
                entry = self.files.get(rel) or {}
                syms = [
                    ("%s%s" % (s.get("name", ""), s.get("sig") or s.get("signature") or ""))
                    for s in (entry.get("symbols") or [])[:6]
                    if s.get("name")
                ]
                deps = (entry.get("deps") or [])[:5]
                part = "- %s (score %.1f" % (rel, score)
                if matched:
                    part += ", matched: %s" % ", ".join(matched[:4])
                part += ")"
                if syms:
                    part += " symbols: " + ", ".join(syms)
                if deps:
                    part += " | imports: " + ", ".join(deps)
                if entry.get("doc"):
                    part += " | doc: " + str(entry["doc"])[:100]
                if used + len(part) + 1 > max_chars:
                    # Keep the best hit (possibly truncated) and skip oversized
                    # later entries instead of discarding the whole context.
                    if len(lines) == 1 and max_chars > len(lines[0]) + 20:
                        lines.append(part[: max_chars - len(lines[0]) - 1])
                    continue
                lines.append(part)
                used += len(part) + 1
        try:
            impact = self.impact_of(files[:3], max_depth=1)
            if impact.get("affected_tests"):
                extra = "Affected tests: " + ", ".join(impact["affected_tests"][:6])
                if used + len(extra) + 1 <= max_chars:
                    lines.append(extra)
        except Exception:
            pass
        return "\n".join(lines) if len(lines) > 1 else ""

    def search_text(self, query, limit=8):
        results = self.score_files(query, limit)
        if not results:
            return "No relevant code found for: %s" % query
        words = set(_words(query))
        out = []
        for rel, score, matched in results:
            out.append("### %s (score %.1f, matched: %s)" % (rel, score, ", ".join(matched[:6])))
            try:
                lines = (self.root / rel).read_text(encoding="utf-8", errors="replace").splitlines()
            except OSError:
                continue
            shown = 0
            for n, line in enumerate(lines, 1):
                low = line.lower()
                if any(w in low for w in words):
                    out.append("%5d: %s" % (n, line.strip()[:200]))
                    shown += 1
                    if shown >= 4:
                        break
            out.append("")
        return "\n".join(out).strip()

    def context_for(self, query, token_budget=3000):
        """Build a compact retrieval context block including dependency neighbors."""
        with self._lock:
            self.refresh()
            scored = self.score_files(query, limit=8)
            if not scored:
                return ""
            char_budget = max(400, int(token_budget) * 3)
            lines = ["Relevant files for this task:"]
            used = len(lines[0])
            top_rels = []
            for rel, score, _ in scored:
                entry = self.files[rel]
                syms = [s["name"] for s in entry["symbols"] if s["kind"] in ("class", "def")][:8]
                meta = "%s, %d lines" % (entry["lang"], entry.get("lines", 0))
                if entry.get("deps"):
                    meta += ", deps: " + ", ".join(entry["deps"][:3])
                revs = self.dependents.get(rel, [])
                if revs:
                    meta += ", used by: " + ", ".join(revs[:3])
                item = "- %s (%s)%s" % (rel, meta, (": " + ", ".join(syms)) if syms else "")
                if used + len(item) + 1 > char_budget:
                    break
                lines.append(item)
                used += len(item) + 1
                top_rels.append(rel)
            # Add concise impact hint for top 2 files
            if top_rels:
                impact = self.impact_of(top_rels[:2], max_depth=2)
                if impact["affected_tests"]:
                    note = "Related tests: " + ", ".join(impact["affected_tests"][:5])
                    if used + len(note) + 1 <= char_budget:
                        lines.append(note)
            return "\n".join(lines)

    def project_info(self):
        """Detect project type, entry points, and test setup."""
        with self._lock:
            self.refresh()
            info = {}
            root = self.root
            if (root / "package.json").exists():
                info["type"] = "node"
                try:
                    pkg = json.loads((root / "package.json").read_text(encoding="utf-8"))
                    info["scripts"] = list((pkg.get("scripts") or {}).keys())
                    info["deps"] = list((pkg.get("dependencies") or {}).keys())
                except (OSError, ValueError):
                    pass
            elif (root / "pyproject.toml").exists() or (root / "requirements.txt").exists() or (root / "setup.py").exists():
                info["type"] = "python-project"
            elif (root / "Cargo.toml").exists():
                info["type"] = "rust"
            elif (root / "go.mod").exists():
                info["type"] = "go"
            elif (root / "pom.xml").exists():
                info["type"] = "java-maven"
            elif (root / "build.gradle.kts").exists() or (root / "build.gradle").exists():
                info["type"] = "java-gradle"
            else:
                langs = Counter(e.get("lang") for e in self.files.values())
                info["type"] = langs.most_common(1)[0][0] if langs else "empty"
            info["files"] = len(self.files)
            return info


def name_lang(name):
    return {"Makefile": "make", "Dockerfile": "docker"}.get(name, "text")


def extract_relevant_snippet(root, rel, max_lines=80):
    """Return a small part of a file around its symbols."""
    path = Path(root) / rel
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return ""
    return "\n".join(lines[:max_lines])
