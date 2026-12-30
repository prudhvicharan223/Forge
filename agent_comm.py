"""Structured multi-agent communication, conflict detection, task planning,
and failure diagnosis for Forge's autonomous engineering system.

Standard-library only, Python 3.9+ compatible, thread-safe.
"""

import os
import re
import threading
import time
from collections import defaultdict
from pathlib import Path

# 11 specialized agent roles supported by Forge Team Mode
SPECIALIST_ROLES = (
    "architect",
    "planner",
    "developer",
    "frontend",
    "backend",
    "database",
    "devops",
    "debugger",
    "security",
    "optimizer",
    "reviewer",
    "tester",
)

DOMAIN_KEYWORDS = {
    "database": {
        "database", "schema", "sql", "sqlite", "postgres", "postgresql", "mysql",
        "mongodb", "mongo", "redis", "migration", "migrations", "orm", "sqlalchemy",
        "prisma", "table", "tables", "index", "foreign key", "query",
    },
    "backend": {
        "api", "endpoint", "endpoints", "rest", "graphql", "grpc", "server",
        "backend", "fastapi", "flask", "django", "express", "middleware",
        "auth", "authentication", "jwt", "webhook", "websocket", "service",
        "controller", "route", "routes",
    },
    "frontend": {
        "frontend", "ui", "ux", "react", "vue", "svelte", "angular", "next",
        "html", "css", "tailwind", "component", "components", "dashboard",
        "modal", "navbar", "responsive", "browser", "dom", "page", "layout",
        "form", "button", "styling", "theme",
    },
    "testing": {
        "unit test", "integration test", "e2e", "pytest", "unittest", "jest",
        "vitest", "playwright", "cypress", "test suite", "coverage", "tests for",
        "write tests", "add tests", "generate tests", "full test",
    },
    "devops": {
        "docker", "dockerfile", "kubernetes", "k8s", "ci/cd", "github actions",
        "gitlab ci", "pipeline", "deployment", "deploy", "terraform", "ansible",
        "nginx", "helm", "release engineering", "container", "containers",
    },
}

CONFLICT_PAIRS = [
    ({"remove", "delete", "drop", "eliminate"}, {"keep", "preserve", "retain", "add"}),
    ({"cache", "memoize", "caching"}, {"uncached", "disable cache", "remove cache", "no cache"}),
    ({"async", "asynchronous", "await"}, {"sync", "synchronous", "blocking"}),
    ({"inline", "merge", "combine"}, {"split", "extract", "decompose", "separate"}),
    ({"strict", "reject", "block"}, {"allow", "permissive", "relax", "fallback"}),
]

FILE_PATH_RX = re.compile(r"(?:^|[\s`'\"(,])([A-Za-z0-9_./-]+\.(?:py|js|jsx|ts|tsx|css|html|sql|go|rs|java|c|cpp|h|json))(?:[: line#\d]|$|[`'\"),;\s])")
PY_TRACE_RX = re.compile(r'File\s+"([^"]+)",\s+line\s+(\d+)(?:,\s+in\s+([\w<>]+))?')
GENERIC_LOC_RX = re.compile(r"([A-Za-z0-9_./-]+\.(?:py|js|jsx|ts|tsx|go|rs|java|c|cpp|h)):(\d+)")
EXC_RX = re.compile(r"\b([A-Za-z]*(?:Error|Exception|Warning|Fault|Failure)):\s*(.{1,200})")
TEST_FAIL_RX = re.compile(r"^(?:FAIL|ERROR):\s+([A-Za-z0-9_.]+)", re.MULTILINE)


class AgentMessage:
    """Structured message exchanged between Forge agents."""

    __slots__ = ("id", "sender", "recipient", "kind", "subject", "body", "files", "severity", "priority", "timestamp")

    def __init__(self, sender, recipient, kind="info", subject="", body="",
                 files=None, severity="info", priority=5, msg_id=None, timestamp=None):
        self.id = msg_id or ("msg-" + os.urandom(3).hex())
        self.sender = str(sender)
        self.recipient = str(recipient)
        self.kind = str(kind)  # plan, handoff, finding, conflict, diagnostic, summary, info
        self.subject = str(subject)[:200]
        self.body = str(body)[:4000]
        self.files = list(files or [])[:30]
        self.severity = str(severity)  # info, low, medium, high, critical
        self.priority = int(priority)
        self.timestamp = timestamp if timestamp is not None else time.time()

    def to_dict(self):
        return {
            "id": self.id,
            "sender": self.sender,
            "recipient": self.recipient,
            "kind": self.kind,
            "subject": self.subject,
            "body": self.body,
            "files": self.files,
            "severity": self.severity,
            "priority": self.priority,
            "timestamp": self.timestamp,
        }


def extract_mentioned_files(text):
    """Extract plausible relative source file paths referenced in agent text."""
    found = []
    seen = set()
    for match in FILE_PATH_RX.finditer(text or ""):
        path = match.group(1).strip().lstrip("./")
        if path and path not in seen and "://" not in path:
            seen.add(path)
            found.append(path)
        if len(found) >= 20:
            break
    return found


class MessageBus:
    """Thread-safe structured message bus with conflict detection and file reservations."""

    def __init__(self, on_message=None):
        self._lock = threading.RLock()
        self._messages = []
        self._conflicts = []
        self._file_owners = {}  # rel -> owner agent role
        self._on_message = on_message

    def acquire_files(self, owner, files):
        """Reserve files for exclusive writes by `owner`.

        Returns (granted, denied) lists. Re-entrant for the same owner.
        """
        granted = []
        denied = []
        owner = str(owner)
        with self._lock:
            for rel in files or []:
                key = str(rel).replace("\\", "/").lstrip("./")
                if not key:
                    continue
                current = self._file_owners.get(key)
                if current is None or current == owner:
                    self._file_owners[key] = owner
                    granted.append(key)
                else:
                    denied.append({"file": key, "owner": current})
        return granted, denied

    def release_files(self, owner, files=None):
        """Release reserved files held by `owner` (or all if files is None)."""
        owner = str(owner)
        with self._lock:
            if files is None:
                for key in [k for k, v in self._file_owners.items() if v == owner]:
                    self._file_owners.pop(key, None)
                return
            for rel in files:
                key = str(rel).replace("\\", "/").lstrip("./")
                if self._file_owners.get(key) == owner:
                    self._file_owners.pop(key, None)

    def file_owners(self):
        with self._lock:
            return dict(self._file_owners)

    def send(self, sender, recipient, kind="info", subject="", body="",
             files=None, severity="info", priority=5):
        if files is None and body:
            files = extract_mentioned_files(body)
        msg = AgentMessage(
            sender=sender, recipient=recipient, kind=kind,
            subject=subject, body=body, files=files,
            severity=severity, priority=priority,
        )
        with self._lock:
            self._messages.append(msg)
        if self._on_message:
            try:
                self._on_message(msg.to_dict())
            except Exception:
                pass
        return msg

    def messages(self, recipient=None, kind=None):
        with self._lock:
            result = []
            for msg in self._messages:
                if recipient and msg.recipient not in (recipient, "all", "*"):
                    continue
                if kind and msg.kind != kind:
                    continue
                result.append(msg.to_dict())
            return result

    def context_for(self, recipient, max_chars=2400):
        """Render relevant prior structured messages for an agent."""
        msgs = self.messages(recipient=recipient)
        if not msgs:
            return ""
        lines = ["Team messages for %s:" % recipient]
        used = len(lines[0])
        for m in sorted(msgs, key=lambda x: (-x["priority"], x["timestamp"]))[-10:]:
            files_part = (" [files: %s]" % ", ".join(m["files"][:4])) if m["files"] else ""
            entry = "- [%s -> %s | %s]%s %s" % (
                m["sender"], m["recipient"], m["kind"], files_part,
                (m["subject"] + ": " if m["subject"] else "") + m["body"][:350].replace("\n", " "),
            )
            if used + len(entry) + 1 > max_chars:
                break
            lines.append(entry)
            used += len(entry) + 1
        return "\n".join(lines) if len(lines) > 1 else ""

    def detect_conflicts(self):
        """Detect conflicting recommendations among distinct finding/review agents."""
        with self._lock:
            findings = [m for m in self._messages if m.kind in ("finding", "handoff")]
            by_file = defaultdict(list)
            for msg in findings:
                for f in msg.files:
                    by_file[f].append(msg)

            conflicts = []
            seen_pairs = set()
            for rel, msgs in sorted(by_file.items()):
                if len(msgs) < 2:
                    continue
                for i in range(len(msgs)):
                    for j in range(i + 1, len(msgs)):
                        a, b = msgs[i], msgs[j]
                        if a.sender == b.sender:
                            continue
                        pair_key = (rel, tuple(sorted((a.sender, b.sender))))
                        if pair_key in seen_pairs:
                            continue
                        text_a = (a.subject + " " + a.body).lower()
                        text_b = (b.subject + " " + b.body).lower()
                        for pos_set, neg_set in CONFLICT_PAIRS:
                            a_pos = any(re.search(r"\b" + re.escape(w) + r"\b", text_a) for w in pos_set)
                            a_neg = any(re.search(r"\b" + re.escape(w) + r"\b", text_a) for w in neg_set)
                            b_pos = any(re.search(r"\b" + re.escape(w) + r"\b", text_b) for w in pos_set)
                            b_neg = any(re.search(r"\b" + re.escape(w) + r"\b", text_b) for w in neg_set)
                            if (a_pos and b_neg) or (a_neg and b_pos):
                                seen_pairs.add(pair_key)
                                conflict = {
                                    "file": rel,
                                    "agents": [a.sender, b.sender],
                                    "reason": "Conflicting recommendations on %s between %s and %s (%s vs %s)" % (
                                        rel, a.sender, b.sender,
                                        "/".join(sorted(pos_set)[:2]), "/".join(sorted(neg_set)[:2]),
                                    ),
                                    "severity": "medium",
                                }
                                conflicts.append(conflict)
                                break
            self._conflicts = conflicts
            return list(conflicts)

    def all_messages(self):
        with self._lock:
            return [m.to_dict() for m in self._messages]

    def conflicts(self):
        with self._lock:
            return list(self._conflicts)


def _count_domain_hits(text_low, keywords):
    hits = 0
    for kw in keywords:
        if " " in kw:
            if kw in text_low:
                hits += 2
        elif re.search(r"\b" + re.escape(kw) + r"\b", text_low):
            hits += 1
    return hits


def _build_subtasks(task, complexity, active_domains, stages, mode="team"):
    """Build a structured, dependency-linked subtask DAG for progress tracking."""
    subtasks = []
    if mode == "team":
        subtasks.append({
            "id": "sub-inspect",
            "title": "Inspect codebase & design architecture",
            "role": "architect",
            "depends_on": [],
            "status": "pending",
            "complexity": "low" if complexity == "simple" else "medium",
            "tools": ["list_files", "search_code", "outline", "read_file"],
        })
        prev_ids = ["sub-inspect"]
        if stages:
            subtasks.append({
                "id": "sub-plan",
                "title": "Decompose tasks & define file ownership",
                "role": "planner",
                "depends_on": ["sub-inspect"],
                "status": "pending",
                "complexity": "low",
                "tools": ["search_code", "outline", "change_impact"],
            })
            prev_ids = ["sub-plan"]
            for idx, stage in enumerate(stages, 1):
                stage_ids = []
                for role in stage:
                    sid = "sub-%s-%d" % (role, idx)
                    subtasks.append({
                        "id": sid,
                        "title": "Implement %s scope" % role if role != "tester" else "Write & verify automated tests",
                        "role": role,
                        "depends_on": list(prev_ids),
                        "status": "pending",
                        "complexity": "high" if complexity == "complex" else "medium",
                        "tools": ["read_file", "edit_file", "write_file", "run_tests"],
                    })
                    stage_ids.append(sid)
                prev_ids = stage_ids
        else:
            subtasks.append({
                "id": "sub-develop",
                "title": "Implement requested changes",
                "role": "developer",
                "depends_on": list(prev_ids),
                "status": "pending",
                "complexity": complexity,
                "tools": ["read_file", "edit_file", "write_file", "compile_code"],
            })
            prev_ids = ["sub-develop"]
        subtasks.append({
            "id": "sub-verify",
            "title": "Syntax check & run automated tests",
            "role": "debugger",
            "depends_on": list(prev_ids),
            "status": "pending",
            "complexity": "medium",
            "tools": ["compile_code", "run_tests"],
        })
        subtasks.append({
            "id": "sub-review",
            "title": "Parallel code, security & performance review",
            "role": "reviewer",
            "depends_on": ["sub-verify"],
            "status": "pending",
            "complexity": "medium",
            "tools": ["read_file", "grep", "git_diff"],
        })
    else:
        subtasks = [
            {
                "id": "sub-develop",
                "title": "Inspect project & implement changes",
                "role": "developer",
                "depends_on": [],
                "status": "pending",
                "complexity": complexity,
                "tools": ["search_code", "read_file", "edit_file", "write_file"],
            },
            {
                "id": "sub-verify",
                "title": "Compile & run tests (auto-repair on failure)",
                "role": "debugger",
                "depends_on": ["sub-develop"],
                "status": "pending",
                "complexity": "medium",
                "tools": ["compile_code", "run_tests"],
            },
        ]
    return subtasks


def choose_execution_mode(task, index=None):
    """Adaptively choose 'solo' or 'team' execution based on task complexity.

    Returns (mode, reason). Keeps simple/focused tasks lean on 'solo' and
    deploys specialist 'team' mode only when multi-domain work warrants it.
    """
    plan = analyze_task(task, index=index, mode="team")
    if plan.get("complexity") == "complex" or len(plan.get("specialists") or []) >= 2:
        domains = ", ".join(plan.get("domains") or []) or "multi-domain"
        return "team", "Multi-domain task detected (%s) — deploying specialist team." % domains
    if len(plan.get("domains") or []) == 1 and len((task or "").split()) >= 28:
        return "team", "Substantial single-domain task — deploying architect + review pipeline."
    return "solo", "Focused task (%s complexity) — running lean solo execution." % plan.get("complexity", "simple")


def replan_after_failure(task_plan, failed_subtask_id, error_summary="", attempt=1):
    """Append a targeted repair subtask when execution or verification fails."""
    plan = dict(task_plan or {})
    subtasks = [dict(s) for s in (plan.get("subtasks") or [])]
    for s in subtasks:
        if s.get("id") == failed_subtask_id:
            s["status"] = "failed"
    repair_id = "sub-repair-%d" % int(attempt)
    if not any(s.get("id") == repair_id for s in subtasks):
        short_err = (str(error_summary or "failure").replace("\n", " ").strip())[:100]
        subtasks.append({
            "id": repair_id,
            "title": "Root-cause repair #%d (%s)" % (int(attempt), short_err),
            "role": "debugger",
            "depends_on": [failed_subtask_id] if failed_subtask_id else [],
            "status": "pending",
            "complexity": "high",
            "tools": ["read_file", "edit_file", "compile_code", "run_tests"],
        })
    plan["subtasks"] = subtasks
    plan["replanned"] = int(plan.get("replanned", 0)) + 1
    return plan


def _index_domain_hints(task, index):
    """Infer weak domain hints from the files most relevant to the task text."""
    hints = {}
    relevant = []
    if index is None or not str(task or "").strip():
        return hints, relevant
    try:
        scored = index.score_files(task, limit=5)
    except Exception:
        return hints, relevant
    try:
        files = dict(index.files)
    except Exception:
        files = {}
    for rel, _score, _matched in scored:
        relevant.append(rel)
        entry = files.get(rel) or {}
        low = rel.lower()
        lang = entry.get("lang")
        if lang == "sql" or low.endswith(".sql"):
            hints["database"] = hints.get("database", 0) + 1
        markers = (
            ("frontend", ("component", "/ui/", "page.", ".tsx", ".jsx", ".css", ".html")),
            ("backend", ("api", "server", "route", "backend", "controller", "service")),
            ("database", ("schema", "migration", "model", "db.")),
            ("devops", ("docker", "kubernetes", "k8s", ".github/workflows", "terraform", "deploy")),
        )
        for domain, needles in markers:
            if any(needle in low for needle in needles):
                hints[domain] = hints.get(domain, 0) + 1
    return hints, relevant


def _task_requirements(task, domain_scores, active_domains, complexity, specialists, relevant_files):
    """Turn a free-form request into explicit requirements, risks, and gaps."""
    text_low = (task or "").lower()
    mentioned = extract_mentioned_files(task or "")
    risks = []
    if "database" in active_domains:
        risks.append("Schema/data changes can break existing rows and downstream queries; prefer additive, reversible migrations.")
    if "backend" in active_domains and any(w in text_low for w in ("auth", "jwt", "token", "password", "permission")):
        risks.append("Authentication/authorization changes require security review and negative-path tests.")
    if "backend" in active_domains:
        risks.append("API contract changes can break frontend and external clients.")
    if "frontend" in active_domains:
        risks.append("UI changes need responsive and accessibility checks beyond syntax validation.")
    if "devops" in active_domains:
        risks.append("Deployment/CI changes can affect production credentials and release safety; keep secrets out of files and logs.")
    if any(w in text_low for w in ("delete", "drop table", "remove all", "migrate", "migration", "rename")):
        risks.append("Potentially destructive or compatibility-sensitive operation; use backups and verify rollback paths.")
    if "testing" in active_domains:
        risks.append("Tests must exercise production behavior, not merely mirror the implementation.")
    verification = ["Compile or syntax-check every changed file."]
    verification.append("Run affected tests first, then the full detected regression suite.")
    if any(d in active_domains for d in ("backend", "database", "devops")):
        verification.append("Run deterministic static review for security, correctness, and dependency risks.")
    if "frontend" in active_domains:
        verification.append("Check responsive markup and keyboard-accessible controls.")
    questions = []
    words = text_low.split()
    if len(words) <= 2:
        questions.append("What outcome should the completed change produce?")
    if not mentioned and not relevant_files and len(words) < 8:
        questions.append("Which module or files should be changed?")
    if any(p in text_low for p in ("build an app", "build a website", "make an app", "create an app")) and not active_domains:
        questions.append("What kind of application, platform, and core user flow are required?")
    return {
        "summary": (task or "").strip()[:300],
        "domains": list(active_domains),
        "domain_scores": dict(domain_scores),
        "mentioned_files": mentioned,
        "relevant_files": list(relevant_files or [])[:8],
        "word_count": len(words),
        "complexity": complexity,
        "specialists": list(specialists or []),
        "risks": risks,
        "verification": verification,
        "clarification_needed": bool(questions),
        "clarification_questions": questions,
        "assumption_policy": "If details are missing, state explicit assumptions and inspect the repository instead of inventing APIs or files.",
    }


def analyze_task(task, index=None, mode="team"):
    """Classify task complexity and produce a dependency-aware specialist schedule.

    Returns a dict:
      {
        "complexity": "simple" | "moderate" | "complex",
        "domains": [...],
        "specialists": [...],          # empty for simple/single-file tasks
        "stages": [[role, ...], ...],  # dependency-ordered parallelizable waves
        "reviews": ["reviewer", "security", "optimizer"],
        "subtasks": [{id, title, role, depends_on, status, complexity, tools}, ...],
      }
    Simple tasks intentionally return specialists=[] so we never spawn
    unnecessary agents.
    """
    text_low = (task or "").lower()
    word_count = len(text_low.split())
    domain_scores = {}
    for domain, keywords in DOMAIN_KEYWORDS.items():
        score = _count_domain_hits(text_low, keywords)
        if score > 0:
            domain_scores[domain] = score

    index_hints, relevant_files = _index_domain_hints(task, index)
    for domain, hint in index_hints.items():
        # Repository evidence can activate a domain, but text evidence remains stronger.
        domain_scores[domain] = domain_scores.get(domain, 0) + (1 if hint else 0)

    active_domains = [
        d for d, s in sorted(domain_scores.items(), key=lambda item: -item[1])
        if s >= 1
    ]

    build_domains = [d for d in ("database", "backend", "frontend", "devops") if d in domain_scores]
    wants_multi_agent = (
        len(build_domains) >= 2
        or ("testing" in domain_scores and len(build_domains) >= 1 and word_count >= 12)
        or (word_count >= 25 and any(s >= 2 for s in domain_scores.values()))
        or ("devops" in domain_scores and len(build_domains) >= 1 and word_count >= 14)
    )

    if not wants_multi_agent:
        complexity = "moderate" if (word_count >= 18 or len(active_domains) >= 1) else "simple"
        requirements = _task_requirements(
            task, domain_scores, active_domains, complexity, [], relevant_files
        )
        return {
            "complexity": complexity,
            "domains": active_domains,
            "specialists": [],
            "stages": [],
            "reviews": ["reviewer", "security", "optimizer"],
            "requirements": requirements,
            "relevant_files": relevant_files[:8],
            "subtasks": _build_subtasks(task, complexity, active_domains, [], mode=mode),
            "replanned": 0,
        }

    stages = []
    specialists = []
    if "database" in domain_scores:
        stages.append(["database"])
        specialists.append("database")
    stage2 = [r for r in ("backend", "frontend") if r in domain_scores]
    if stage2:
        stages.append(stage2)
        specialists.extend(stage2)
    if "devops" in domain_scores:
        stages.append(["devops"])
        specialists.append("devops")
    if "testing" in domain_scores:
        stages.append(["tester"])
        specialists.append("tester")

    complexity = "complex" if len(specialists) >= 2 else "moderate"
    requirements = _task_requirements(
        task, domain_scores, active_domains, complexity, specialists, relevant_files
    )
    return {
        "complexity": complexity,
        "domains": active_domains,
        "specialists": specialists,
        "stages": stages,
        "reviews": ["reviewer", "security", "optimizer"],
        "requirements": requirements,
        "relevant_files": relevant_files[:8],
        "subtasks": _build_subtasks(task, complexity, active_domains, stages, mode=mode),
        "replanned": 0,
    }


def parse_failure_context(issues, root=None, index=None):
    """Analyze verification/test failure output into structured root-cause hints.

    Returns dict with exceptions, locations, failed_tests, related_files, and brief text.
    """
    combined = "\n\n".join(str(i) for i in (issues or []))
    root_path = Path(root).resolve() if root else None

    def normalize(path_str):
        p = path_str.strip()
        if root_path:
            try:
                resolved = Path(p).resolve()
                if root_path in resolved.parents or resolved == root_path:
                    return str(resolved.relative_to(root_path)).replace("\\", "/")
            except Exception:
                pass
        return p.replace("\\", "/").lstrip("./")

    locations = []
    seen_locs = set()
    for match in PY_TRACE_RX.finditer(combined):
        rel = normalize(match.group(1))
        if rel.startswith("/") and ("site-packages" in rel or "/usr/lib/" in rel):
            continue
        loc = {"file": rel, "line": int(match.group(2)), "func": match.group(3) or ""}
        key = (loc["file"], loc["line"])
        if key not in seen_locs:
            seen_locs.add(key)
            locations.append(loc)
    for match in GENERIC_LOC_RX.finditer(combined):
        rel = normalize(match.group(1))
        loc = {"file": rel, "line": int(match.group(2)), "func": ""}
        key = (loc["file"], loc["line"])
        if key not in seen_locs:
            seen_locs.add(key)
            locations.append(loc)

    exceptions = []
    seen_exc = set()
    for match in EXC_RX.finditer(combined):
        item = "%s: %s" % (match.group(1), match.group(2).strip())
        if item not in seen_exc:
            seen_exc.add(item)
            exceptions.append(item)

    failed_tests = []
    seen_tests = set()
    for match in TEST_FAIL_RX.finditer(combined):
        tname = match.group(1).strip()
        if tname not in seen_tests:
            seen_tests.add(tname)
            failed_tests.append(tname)

    primary_files = list(dict.fromkeys(loc["file"] for loc in locations))[:10]
    related_deps = []
    if index is not None and primary_files:
        try:
            impact = index.impact_of(primary_files, max_depth=2)
            related_deps = sorted(set(impact.get("dependencies", []) + impact.get("direct", [])))[:8]
        except Exception:
            pass

    lines = []
    if exceptions:
        lines.append("Exceptions: " + " | ".join(exceptions[:4]))
    if failed_tests:
        lines.append("Failed tests: " + ", ".join(failed_tests[:6]))
    if locations:
        loc_str = ", ".join(
            "%s:%d%s" % (l["file"], l["line"], (" in " + l["func"]) if l["func"] else "")
            for l in locations[:6]
        )
        lines.append("Locations: " + loc_str)
    if related_deps:
        lines.append("Related dependency files: " + ", ".join(related_deps))

    return {
        "exceptions": exceptions[:6],
        "failed_tests": failed_tests[:10],
        "locations": locations[:10],
        "primary_files": primary_files,
        "related_files": related_deps,
        "brief": "\n".join(lines),
    }
