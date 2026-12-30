"""Deterministic static review for Forge v1.5.0.

This module complements (not replaces) the LLM reviewer/security/optimizer
agents. It only reports concrete, evidence-backed patterns: unsafe execution
or deserialization, credential-shaped literals, SQL string composition,
mutable defaults, swallowed errors, unbounded network calls, missing
affected tests, and undeclared third-party imports. Severity is assigned by
pattern, and every finding carries a file, line, evidence summary, suggested
fix, and confidence level so speculative concerns are not presented as
confirmed vulnerabilities.
"""

import ast
import re
import sys
from pathlib import Path

from memory import SECRET_RX

SEVERITY_ORDER = {"critical": 0, "high": 1, "medium": 2, "low": 3, "info": 4}
SOURCE_LANGS = {
    ".py": "python", ".js": "javascript", ".mjs": "javascript", ".cjs": "javascript",
    ".jsx": "javascript", ".ts": "typescript", ".tsx": "typescript", ".go": "go",
    ".rs": "rust", ".java": "java", ".c": "c", ".h": "c", ".cpp": "cpp", ".cc": "cpp",
    ".cxx": "cpp", ".hpp": "cpp", ".cs": "csharp", ".rb": "ruby", ".php": "php",
    ".sql": "sql",
}
SECRET_NAME_RX = re.compile(r"(?i)(api[_-]?key|apikey|secret|password|passwd|access[_-]?token|auth[_-]?token|client[_-]?secret)")
PLACEHOLDER_RX = re.compile(r"(?i)(example|placeholder|changeme|change-me|your[-_]|todo|dummy|sample)")
STDLIB_EXTRA = {
    "__future__", "abc", "argparse", "ast", "asyncio", "base64", "collections",
    "contextlib", "csv", "dataclasses", "datetime", "email", "enum", "fnmatch",
    "functools", "glob", "hashlib", "html", "http", "importlib", "inspect", "io",
    "itertools", "json", "logging", "math", "os", "pathlib", "pprint", "queue",
    "random", "re", "secrets", "shutil", "signal", "socket", "ssl", "stat",
    "statistics", "string", "struct", "subprocess", "sys", "tempfile", "textwrap",
    "threading", "time", "traceback", "types", "typing", "unittest", "urllib",
    "uuid", "warnings", "weakref", "xml", "zipfile",
}
JS_PATTERNS = [
    (r"\beval\s*\(", "critical", "security", "JavaScript eval() executes arbitrary code.", "Remove eval() and parse the value explicitly."),
    (r"new\s+Function\s*\(", "high", "security", "JavaScript Function constructor creates code from a string.", "Use a fixed dispatch table instead of generated functions."),
    (r"dangerouslySetInnerHTML", "medium", "security", "React dangerouslySetInnerHTML can create an XSS sink if data is untrusted.", "Sanitize the HTML with a trusted sanitizer or render text nodes."),
    (r"\.innerHTML\s*=", "medium", "security", "Direct innerHTML assignment can create an XSS sink if data is untrusted.", "Use textContent or sanitize HTML before assignment."),
    (r"(?:execute|query)\s*\(\s*`[^`]*\$\{", "high", "security", "SQL appears to be built with template interpolation.", "Use parameterized queries with bound placeholders."),
    (r"child_process", "info", "security", "child_process usage requires command-argument review.", "Prefer execFile/spawn with fixed argv arrays and validated inputs."),
]


def _finding(severity, category, rel, line, message, evidence, suggestion, confidence="high"):
    return {
        "severity": severity,
        "category": category,
        "file": rel,
        "line": int(line or 1),
        "message": message,
        "evidence": str(evidence or "")[:240],
        "suggestion": suggestion,
        "confidence": confidence,
    }


def _is_test_rel(rel):
    low = "/" + str(rel or "").lower().replace("\\", "/")
    name = low.rsplit("/", 1)[-1]
    return (
        "/tests/" in low or "/test/" in low or name.startswith("test_")
        or name.endswith(("_test.py", ".test.js", ".spec.js", ".test.ts", ".spec.ts", "_test.go"))
    )


def _safe_evidence(text):
    return SECRET_RX.sub("[REDACTED]", str(text or "").strip())[:180]


def _dotted_name(node):
    parts = []
    cur = node
    while isinstance(cur, ast.Attribute):
        parts.append(cur.attr)
        cur = cur.value
    if isinstance(cur, ast.Name):
        parts.append(cur.id)
        return ".".join(reversed(parts))
    return ""


def _target_name(node):
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return node.attr
    return ""


def _python_findings(rel, text):
    findings = []
    secret_lines = set()
    try:
        tree = ast.parse(text)
    except SyntaxError as exc:
        findings.append(_finding(
            "high", "correctness", rel, exc.lineno or 1,
            "Python syntax error prevents this module from loading.",
            _safe_evidence(exc.text or str(exc.msg)),
            "Fix the syntax error and re-run compile/tests.", "high",
        ))
        return findings, secret_lines

    for node in ast.walk(tree):
        if isinstance(node, (ast.Assign, ast.AnnAssign)):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            value = node.value
            if isinstance(value, ast.Constant) and isinstance(value.value, str):
                literal = value.value
                if len(literal) >= 12 and not PLACEHOLDER_RX.search(literal):
                    for target in targets:
                        name = _target_name(target)
                        if name and SECRET_NAME_RX.search(name):
                            secret_lines.add(node.lineno)
                            findings.append(_finding(
                                "critical", "security", rel, node.lineno,
                                "Hardcoded credential assigned to %s." % name,
                                "Credential-like string literal assigned to %s." % name,
                                "Move the credential to an environment variable or secret store and rotate the exposed value.",
                                "high",
                            ))
        elif isinstance(node, ast.Call):
            dotted = _dotted_name(node.func)
            short = dotted.rsplit(".", 1)[-1] if dotted else ""
            line = getattr(node, "lineno", 1)
            if short in ("eval", "exec") and dotted in ("eval", "exec"):
                findings.append(_finding(
                    "critical", "security", rel, line,
                    "%s() executes arbitrary code." % short,
                    _safe_evidence(text.splitlines()[line - 1] if 1 <= line <= len(text.splitlines()) else dotted),
                    "Replace dynamic execution with explicit parsing or a fixed dispatch table.", "high",
                ))
            if dotted in ("os.system", "os.popen"):
                findings.append(_finding(
                    "high", "security", rel, line,
                    "%s runs a shell command string." % dotted,
                    dotted, "Use subprocess with an argv list and validated arguments.", "high",
                ))
            if dotted.startswith("subprocess.") and short in ("run", "Popen", "call", "check_call", "check_output"):
                for kw in node.keywords:
                    if kw.arg == "shell" and isinstance(kw.value, ast.Constant) and kw.value.value is True:
                        findings.append(_finding(
                            "high", "security", rel, line,
                            "subprocess called with shell=True.",
                            _safe_evidence(text.splitlines()[line - 1] if 1 <= line <= len(text.splitlines()) else dotted),
                            "Pass an argv list with shell=False and validate any user-supplied arguments.", "high",
                        ))
                        break
            if dotted in ("pickle.load", "pickle.loads", "dill.load", "dill.loads", "marshal.loads"):
                findings.append(_finding(
                    "high", "security", rel, line,
                    "%s deserializes untrusted-capable data." % dotted,
                    dotted, "Use JSON/protobuf or another data-only format for untrusted input.", "high",
                ))
            if dotted in ("yaml.load", "yaml.load_all"):
                safe = False
                for kw in node.keywords:
                    if kw.arg in ("Loader", "loader"):
                        loader_name = _dotted_name(kw.value) or ""
                        safe = "SafeLoader" in loader_name or "CSafeLoader" in loader_name
                if not safe:
                    findings.append(_finding(
                        "high", "security", rel, line,
                        "yaml.load is used without an explicit SafeLoader.",
                        dotted, "Use yaml.safe_load or pass SafeLoader explicitly.", "high",
                    ))
            if dotted.startswith("hashlib.") and short in ("md5", "sha1"):
                findings.append(_finding(
                    "medium", "security", rel, line,
                    "Weak hash algorithm %s is used." % short,
                    dotted, "Confirm this is not protecting passwords/tokens; use sha256+ for integrity or a password KDF for credentials.", "medium",
                ))
            if dotted.startswith("requests.") and short in ("get", "post", "put", "patch", "delete", "request"):
                if not any(kw.arg == "timeout" for kw in node.keywords):
                    findings.append(_finding(
                        "medium", "correctness", rel, line,
                        "requests.%s is called without an explicit timeout." % short,
                        dotted, "Add timeout=(connect, read) so a slow service cannot hang the task.", "medium",
                    ))
            if short in ("execute", "executemany", "executescript") and node.args:
                first = node.args[0]
                composed = isinstance(first, (ast.JoinedStr, ast.BinOp)) or (
                    isinstance(first, ast.Call) and isinstance(first.func, ast.Attribute) and first.func.attr == "format"
                )
                if composed:
                    findings.append(_finding(
                        "high", "security", rel, line,
                        "SQL appears to be composed as a string before execution.",
                        _safe_evidence(text.splitlines()[line - 1] if 1 <= line <= len(text.splitlines()) else short),
                        "Use parameterized queries; never format values into SQL text.", "high",
                    ))
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            defaults = list(node.args.defaults or []) + [d for d in (node.args.kw_defaults or []) if d is not None]
            if any(isinstance(d, (ast.List, ast.Dict, ast.Set, ast.ListComp, ast.DictComp, ast.SetComp)) for d in defaults):
                findings.append(_finding(
                    "medium", "correctness", rel, node.lineno,
                    "Function %s uses a mutable default argument." % node.name,
                    "def %s(...)" % node.name,
                    "Use None as the default and create the mutable value inside the function.", "medium",
                ))
            end_line = getattr(node, "end_lineno", None)
            if isinstance(end_line, int) and end_line - node.lineno + 1 > 120:
                findings.append(_finding(
                    "low", "maintainability", rel, node.lineno,
                    "Function %s is %d lines long." % (node.name, end_line - node.lineno + 1),
                    "def %s" % node.name,
                    "Extract cohesive helpers to reduce cognitive load and ease testing.", "medium",
                ))
        elif isinstance(node, ast.ExceptHandler):
            body = node.body or []
            if len(body) == 1 and isinstance(body[0], ast.Pass):
                findings.append(_finding(
                    "low", "error_handling", rel, node.lineno,
                    "An exception is swallowed with pass.",
                    "except%s: pass" % ((" " + _dotted_name(node.type)) if node.type else ""),
                    "Log or handle the failure explicitly so bugs are diagnosable.", "high",
                ))
    return findings, secret_lines


def _generic_findings(rel, text, skip_secret_lines=None):
    findings = []
    skip_secret_lines = set(skip_secret_lines or [])
    lines = text.splitlines()
    for match in SECRET_RX.finditer(text):
        line = text.count("\n", 0, match.start()) + 1
        if line in skip_secret_lines:
            continue
        findings.append(_finding(
            "critical", "security", rel, line,
            "Credential-shaped token is present in source text.",
            "Credential-like token (redacted).",
            "Remove the credential from source, rotate it if real, and load it from the environment/secret store.", "high",
        ))
    suffix = Path(rel).suffix.lower()
    if suffix in (".js", ".mjs", ".cjs", ".jsx", ".ts", ".tsx"):
        for pattern, severity, category, message, suggestion in JS_PATTERNS:
            for match in re.finditer(pattern, text):
                line = text.count("\n", 0, match.start()) + 1
                findings.append(_finding(
                    severity, category, rel, line, message,
                    _safe_evidence(lines[line - 1] if 1 <= line <= len(lines) else match.group(0)),
                    suggestion, "high" if severity in ("critical", "high") else "medium",
                ))
    return findings


def _manifest_text(root):
    parts = []
    for name in ("requirements.txt", "requirements-dev.txt", "pyproject.toml", "setup.py",
                 "setup.cfg", "Pipfile", "package.json", "Cargo.toml", "go.mod"):
        path = root / name
        if path.is_file():
            try:
                parts.append(path.read_text(encoding="utf-8", errors="replace")[:100000])
            except OSError:
                pass
    return "\n".join(parts).lower()


def _dependency_findings(root, rels, texts, index):
    findings = []
    manifest = _manifest_text(root)
    local_tops = set()
    if index is not None:
        try:
            index.refresh()
            for rel in index.files:
                if rel.endswith(".py"):
                    first = rel.split("/", 1)[0]
                    local_tops.add(first[:-3] if first.endswith(".py") else first)
        except Exception:
            pass
    stdlib = set(getattr(sys, "stdlib_module_names", set()) or set()) | STDLIB_EXTRA
    for rel in rels:
        if not rel.lower().endswith(".py") or _is_test_rel(rel):
            continue
        text = (texts or {}).get(rel)
        if text is None:
            path = root / rel
            if not path.is_file():
                continue
            try:
                text = path.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
        try:
            tree = ast.parse(text)
        except SyntaxError:
            continue
        for node in ast.walk(tree):
            imports = []
            if isinstance(node, ast.Import):
                imports = [(alias.name.split(".", 1)[0], node.lineno) for alias in node.names]
            elif isinstance(node, ast.ImportFrom):
                if node.level:
                    continue
                if node.module:
                    imports = [(node.module.split(".", 1)[0], node.lineno)]
            for top, line in imports:
                if not top or top in stdlib or top in local_tops:
                    continue
                if top.lower() in manifest:
                    continue
                findings.append(_finding(
                    "medium", "dependency", rel, line,
                    "Third-party Python import '%s' was not found in dependency manifests." % top,
                    "import %s" % top,
                    "Declare the dependency in requirements/pyproject or remove the import.", "medium",
                ))
    return findings


def _coverage_and_duplication_findings(rels, index):
    findings = []
    if index is None:
        return findings
    try:
        index.refresh()
    except Exception:
        return findings
    for rel in rels:
        if _is_test_rel(rel):
            continue
        entry = (index.files or {}).get(rel) or {}
        lang = entry.get("lang")
        symbols = [s for s in (entry.get("symbols") or []) if s.get("kind") in ("class", "def")]
        if lang not in ("python", "javascript", "typescript", "go", "rust", "java") or not symbols:
            continue
        try:
            affected = index.impact_of([rel], max_depth=2).get("affected_tests") or []
        except Exception:
            affected = []
        if not affected:
            findings.append(_finding(
                "low", "missing_tests", rel, 1,
                "No indexed test file depends on this changed source file.",
                "%s defines %d public symbol(s) and has no affected test in the index." % (rel, len(symbols)),
                "Add or update a focused test and run it through Forge verification.", "medium",
            ))
    seen = {}
    skip_names = {"main", "__init__", "test", "setUp", "tearDown"}
    for rel in rels:
        if _is_test_rel(rel):
            continue
        entry = (index.files or {}).get(rel) or {}
        for sym in entry.get("symbols") or []:
            if sym.get("kind") not in ("class", "def") or sym.get("scope"):
                continue
            name = sym.get("name")
            if not name or name in skip_names:
                continue
            key = (sym.get("kind"), name)
            if key in seen and seen[key] != rel:
                findings.append(_finding(
                    "low", "duplication", rel, int(sym.get("line") or 1),
                    "Public %s '%s' is also defined in %s." % (sym.get("kind"), name, seen[key]),
                    "%s in %s and %s" % (name, seen[key], rel),
                    "Confirm this is intentional; otherwise consolidate the implementation.", "medium",
                ))
            else:
                seen.setdefault(key, rel)
    return findings


def finding_key(finding):
    return (
        finding.get("severity"), finding.get("category"), finding.get("file"),
        finding.get("line"), finding.get("message"),
    )


def review_changes(root, rels, index=None, texts=None):
    """Review files under root. `texts` may override file contents (or None=deleted)."""
    root = Path(root).resolve()
    texts = dict(texts or {})
    unique = []
    for raw in rels or []:
        rel = str(raw or "").replace("\\", "/").lstrip("./")
        if rel and rel not in unique:
            unique.append(rel)
    findings = []
    for rel in unique:
        if rel in texts:
            text = texts[rel]
            if text is None:
                continue
        else:
            path = root / rel
            if not path.is_file():
                continue
            try:
                if path.stat().st_size > 1_000_000:
                    continue
                text = path.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
        if "\x00" in text[:4096]:
            continue
        secret_lines = set()
        if rel.lower().endswith(".py"):
            py_findings, secret_lines = _python_findings(rel, text)
            findings.extend(py_findings)
        findings.extend(_generic_findings(rel, text, secret_lines))
    findings.extend(_dependency_findings(root, unique, texts, index))
    findings.extend(_coverage_and_duplication_findings(unique, index))
    deduped = {}
    for finding in findings:
        deduped.setdefault(finding_key(finding), finding)
    return sorted(
        deduped.values(),
        key=lambda f: (SEVERITY_ORDER.get(f.get("severity"), 99), f.get("file", ""), int(f.get("line") or 1), f.get("category", "")),
    )


def summarize_findings(findings):
    by_severity = {}
    by_category = {}
    for finding in findings or []:
        by_severity[finding.get("severity", "info")] = by_severity.get(finding.get("severity", "info"), 0) + 1
        by_category[finding.get("category", "general")] = by_category.get(finding.get("category", "general"), 0) + 1
    return {"total": len(findings or []), "by_severity": by_severity, "by_category": by_category}


def format_findings(findings):
    if not findings:
        return "No deterministic static issues found in the reviewed files."
    lines = ["Static review findings (%d):" % len(findings)]
    for finding in findings:
        lines.append("- [%s/%s] %s:%s %s" % (
            finding.get("severity"), finding.get("category"), finding.get("file"),
            finding.get("line"), finding.get("message"),
        ))
        if finding.get("evidence"):
            lines.append("  Evidence: %s" % finding["evidence"])
        if finding.get("suggestion"):
            lines.append("  Fix: %s" % finding["suggestion"])
    return "\n".join(lines)
