"""Codebase intelligence: incremental index, symbols, imports, references,
and keyword retrieval. Uses only the standard library and caches to
.agent/cache/index.json so a second run is fast.
"""

import ast
import json
import os
import re
from collections import Counter
from pathlib import Path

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
}
MAX_FILE_BYTES = 500_000
TOKEN_RX = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
STOP_WORDS = {
    "the", "and", "for", "that", "this", "with", "from", "are", "was", "were", "have",
    "has", "not", "but", "you", "your", "into", "will", "can", "all", "any", "our",
    "its", "then", "than", "when", "what", "how", "why", "use", "using", "used",
}


def _words(text):
    words = []
    for token in TOKEN_RX.findall(text or ""):
        word = token.lower()
        if len(word) < 2 or word in STOP_WORDS:
            continue
        words.append(word)
        # light stemming so "adds" matches "add"
        if len(word) > 3 and word.endswith("s") and not word.endswith("ss"):
            words.append(word[:-1])
    return words


class CodeIndex:
    def __init__(self, root):
        self.root = Path(root).resolve()
        self.files = {}  # rel -> entry
        self.dirty = True
        self._cache_path = self.root / ".agent" / "cache" / "index.json"
        self._load_cache()

    # ---------- persistence ----------
    def _load_cache(self):
        try:
            data = json.loads(self._cache_path.read_text(encoding="utf-8"))
            if isinstance(data, dict) and data.get("version") == 1:
                self.files = data.get("files", {})
        except (OSError, ValueError):
            self.files = {}

    def _save_cache(self):
        try:
            self._cache_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self._cache_path.with_suffix(".tmp")
            tmp.write_text(json.dumps({"version": 1, "files": self.files}), encoding="utf-8")
            os.replace(tmp, self._cache_path)
        except OSError:
            pass

    def invalidate(self):
        self.dirty = True

    # ---------- indexing ----------
    def _walk(self):
        found = []
        for current, dirs, names in os.walk(self.root):
            dirs[:] = sorted(d for d in dirs if d not in SKIP_DIRS)
            for name in sorted(names):
                if name.endswith((".pyc", ".min.js", ".map", ".lock")):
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
        return found

    def refresh(self, force=False):
        if not self.dirty and not force:
            return self
        found = self._walk()
        new_files = {}
        for rel, path, mtime, size in found:
            old = self.files.get(rel)
            if old and old.get("mtime") == mtime and old.get("size") == size:
                new_files[rel] = old
                continue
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
            entry["tokens"] = dict(counts.most_common(400))
            new_files[rel] = entry
        self.files = new_files
        self._resolve_imports()
        self.dirty = False
        self._save_cache()
        return self

    def _parse(self, rel, lang, text):
        symbols, imports = [], []
        if lang == "python":
            try:
                tree = ast.parse(text)
                for node in ast.walk(tree):
                    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                        symbols.append({"name": node.name, "kind": "def", "line": node.lineno})
                    elif isinstance(node, ast.ClassDef):
                        symbols.append({"name": node.name, "kind": "class", "line": node.lineno})
                    elif isinstance(node, ast.Import):
                        for alias in node.names:
                            imports.append(alias.name)
                    elif isinstance(node, ast.ImportFrom):
                        if node.module:
                            prefix = "." * node.level
                            imports.append(prefix + node.module)
            except SyntaxError:
                pass
        else:
            patterns = {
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
            }.get(lang, [])
            for rx, kind in patterns:
                for match in re.finditer(rx, text, re.MULTILINE):
                    groups = match.groups()
                    name = groups[0] if kind != "sql" else groups[1]
                    line = text.count("\n", 0, match.start()) + 1
                    symbols.append({"name": name, "kind": kind, "line": line})
            if lang in ("javascript", "typescript"):
                for match in re.finditer(r"""(?:from\s+|require\(\s*)['"]([^'"]+)['"]""", text):
                    imports.append(match.group(1))
            elif lang in ("c", "cpp"):
                for match in re.finditer(r'#include\s+"([^"]+)"', text):
                    imports.append(match.group(1))
            elif lang == "go":
                for match in re.finditer(r'"([\w./-]+/[\w.-]+)"', text):
                    imports.append(match.group(1))
            elif lang == "rust":
                for match in re.finditer(r"^\s*use\s+([\w:]+)", text, re.MULTILINE):
                    imports.append(match.group(1))
            elif lang == "java":
                for match in re.finditer(r"^\s*import\s+([\w.]+)", text, re.MULTILINE):
                    imports.append(match.group(1))
        seen, deduped = set(), []
        for sym in symbols:
            if sym["name"] in ("if", "for", "while", "switch", "catch", "return", "new", "else"):
                continue
            key = (sym["name"], sym["kind"])
            if key not in seen:
                seen.add(key)
                deduped.append(sym)
        return {"lang": lang, "symbols": deduped[:300], "imports": imports[:100], "deps": []}

    def _resolve_imports(self):
        """Map imports to local files in the repo (dependency graph)."""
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
            for imp in entry.get("imports", []):
                target = None
                if lang == "python":
                    if imp.startswith("."):
                        continue
                    for candidate in (imp, imp + ".__init__"):
                        if candidate in by_module and by_module[candidate] != rel:
                            target = by_module[candidate]
                            break
                elif lang in ("javascript", "typescript") and imp.startswith("."):
                    base = os.path.normpath(os.path.join(os.path.dirname(rel), imp)).replace("\\", "/")
                    for suffix in ("", ".js", ".ts", ".jsx", ".tsx", ".mjs", ".json", "/index.js", "/index.ts"):
                        if (base + suffix) in self.files and (base + suffix) != rel:
                            target = base + suffix
                            break
                elif lang in ("c", "cpp"):
                    base = os.path.normpath(os.path.join(os.path.dirname(rel), imp)).replace("\\", "/")
                    if base in self.files and base != rel:
                        target = base
                if target and target not in deps:
                    deps.append(target)
            entry["deps"] = deps

    # ---------- queries ----------
    def summary(self):
        self.refresh()
        langs = Counter(e["lang"] for e in self.files.values())
        total_lines = sum(e.get("lines", 0) for e in self.files.values())
        symbols = sum(len(e["symbols"]) for e in self.files.values())
        parts = ["%d files" % len(self.files), "%d lines" % total_lines, "%d symbols" % symbols]
        lang_text = ", ".join("%s:%d" % (k, v) for k, v in langs.most_common())
        return ", ".join(parts) + (" (" + lang_text + ")" if lang_text else "")

    def index(self):
        """Return the list of files with language, symbols, deps."""
        self.refresh()
        out = []
        for rel in sorted(self.files):
            e = self.files[rel]
            out.append({"path": rel, "lang": e["lang"], "lines": e.get("lines", 0),
                        "symbols": e["symbols"], "deps": e.get("deps", [])})
        return out

    def repo_map(self, budget_chars=6000):
        """A compact map of the repo for prompts."""
        self.refresh()
        lines, used = [], 0
        for rel in sorted(self.files):
            e = self.files[rel]
            syms = [s["name"] for s in e["symbols"] if s["kind"] in ("class", "def")][:12]
            line = "- %s (%s)" % (rel, e["lang"])
            if syms:
                line += ": " + ", ".join(syms)
            if e.get("deps"):
                line += " -> imports " + ", ".join(e["deps"][:4])
            if used + len(line) + 1 > budget_chars:
                lines.append("- ... (%d more files)" % (len(self.files) - len(lines)))
                break
            lines.append(line)
            used += len(line) + 1
        return "\n".join(lines) if lines else "(no source files yet)"

    def outline(self, path=None):
        self.refresh()
        if not path or path == ".":
            return self.repo_map(8000)
        rel = self._rel(path)
        if rel in self.files:
            e = self.files[rel]
            lines = ["%s (%s, %d lines)" % (rel, e["lang"], e.get("lines", 0))]
            if e["imports"]:
                lines.append("imports: " + ", ".join(e["imports"][:25]))
            if e.get("deps"):
                lines.append("local deps: " + ", ".join(e["deps"]))
            for sym in e["symbols"]:
                lines.append("  %s %s (line %d)" % (sym["kind"], sym["name"], sym["line"]))
            return "\n".join(lines)
        # a folder: list files under it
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
        symbol = (symbol or "").strip()
        if not symbol or not re.match(r"^[A-Za-z_#.$][\w.#$]*$", symbol):
            return "Error: symbol must be a simple name."
        self.refresh()
        rx = re.compile(r"(?<![\w$])" + re.escape(symbol) + r"(?![\w$])")
        hits = []
        for rel in sorted(self.files):
            entry = self.files[rel]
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
        """Rank files by keyword relevance. Returns [(rel, score, matched_words)]."""
        self.refresh()
        words = set(_words(query))
        if not words:
            return []
        total_docs = max(1, len(self.files))
        doc_freq = Counter()
        for entry in self.files.values():
            tokens = entry.get("tokens", {})
            for w in words:
                if w in tokens:
                    doc_freq[w] += 1
        scored = []
        for rel, entry in self.files.items():
            score = 0.0
            matched = []
            tokens = entry.get("tokens", {})
            sym_names = " ".join(s["name"].lower() for s in entry["symbols"])
            path_low = rel.lower()
            for w in words:
                idf = 1.0 + (total_docs - doc_freq.get(w, 0)) / total_docs
                tf = tokens.get(w, 0)
                if tf:
                    score += min(tf, 8) * idf
                    matched.append(w)
                if w in sym_names:
                    score += 6 * idf
                    matched.append(w)
                elif w in path_low:
                    score += 3
                    matched.append(w)
            if score > 0:
                scored.append((rel, score, matched))
        scored.sort(key=lambda item: (-item[1], item[0]))
        return scored[:limit]

    def relevant_files(self, query, limit=8):
        return [rel for rel, _, _ in self.score_files(query, limit)]

    def search_text(self, query, limit=8):
        results = self.score_files(query, limit)
        if not results:
            return "No relevant code found for: %s" % query
        words = set(_words(query))
        out = []
        for rel, score, matched in results:
            out.append("### %s (score %.1f, matched: %s)" % (rel, score, ", ".join(sorted(set(matched))[:6])))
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
        """Build a retrieval context block for a task, within a token budget."""
        self.refresh()
        files = self.relevant_files(query, limit=10)
        lines = []
        used = 0
        if files:
            lines.append("Relevant files for this task:")
            for rel in files:
                entry = self.files[rel]
                syms = [s["name"] for s in entry["symbols"] if s["kind"] in ("class", "def")][:10]
                item = "- %s (%s, %d lines)%s" % (rel, entry["lang"], entry.get("lines", 0),
                                                    (": " + ", ".join(syms)) if syms else "")
                if used + len(item) > token_budget * 3:
                    break
                lines.append(item)
                used += len(item)
        return "\n".join(lines)

    def project_info(self):
        """Detect project type, entry points, and test setup."""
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
