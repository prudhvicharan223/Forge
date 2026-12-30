"""Memory layers, stored per project in .agent/memory.json and
.agent/settings.json:
- short-term conversation history (kept by the engine, persisted here)
- task execution history, previous solutions, and relevance retrieval
- project notes & architecture notes (saved by the agent with the memory tool)
- user preferences and settings
- code index cache lives in codebase.CodeIndex
"""

import json
import math
import os
import re
import tempfile
import threading
import time
from collections import Counter
from pathlib import Path

SECRET_PATTERNS = [
    # Provider / cloud / VCS tokens
    r"\b(?:sk-(?:proj-|ant-|live-|test-)?[A-Za-z0-9_-]{12,})",
    r"\bAIza[0-9A-Za-z_-]{20,}\b",
    r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{20,}\b",
    r"\bgithub_pat_[A-Za-z0-9_]{22,}\b",
    r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b",
    r"\bxox[baprs]-[A-Za-z0-9-]{10,}\b",
    r"\bgsk_[A-Za-z0-9]{20,}\b",
    r"\bhf_[A-Za-z0-9]{20,}\b",
    r"\beyJ[A-Za-z0-9_-]{10,}\.eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\b",
    # Private key blocks
    r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z0-9 ]*PRIVATE KEY-----",
    # Authorization headers
    r"(?i:\bBearer\s+[A-Za-z0-9._\-+/=]{16,})",
]
SECRET_RX = re.compile("|".join(SECRET_PATTERNS))
KV_SECRET_RX = re.compile(
    r"(?i)\b(api[_-]?key|secret[_-]?key|access[_-]?token|auth[_-]?token|password|passwd|client[_-]?secret)"
    r"(\s*[:=]\s*['\"]?)([^\s'\",;}{]{8,})"
)

WORD_RX = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
CAMEL_RX = re.compile(r"([a-z0-9])([A-Z])")
STOP_WORDS = {
    "the", "and", "for", "that", "this", "with", "from", "are", "was", "were", "have",
    "has", "not", "but", "you", "your", "into", "will", "can", "all", "any", "our",
    "its", "then", "than", "when", "what", "how", "why", "use", "using", "used",
}

MAX_TASKS = 80
MAX_CONVERSATIONS = 25
MAX_NOTES = 120
MAX_ENGINEERING_ENTRIES = 80
MAX_MEMORY_BYTES = 512_000


def redact(text):
    """Hide API keys, tokens, private keys, and credential assignments before saving."""
    if not isinstance(text, str):
        return text
    cleaned = SECRET_RX.sub("[REDACTED]", text)
    cleaned = KV_SECRET_RX.sub(lambda m: m.group(1) + m.group(2) + "[REDACTED]", cleaned)
    return cleaned


def redact_deep(value):
    """Recursively redact secrets inside strings, lists, and dicts."""
    if isinstance(value, str):
        return redact(value)
    if isinstance(value, list):
        return [redact_deep(item) for item in value]
    if isinstance(value, dict):
        return {redact(str(k)): redact_deep(v) for k, v in value.items()}
    return value


def _tokenize(text):
    if not text:
        return []
    expanded = CAMEL_RX.sub(r"\1 \2", str(text))
    words = []
    for token in WORD_RX.findall(expanded):
        for part in token.split("_"):
            w = part.lower()
            if len(w) < 2 or w in STOP_WORDS:
                continue
            words.append(w)
    return words


def _atomic_write_json(path, data):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(data, indent=2, ensure_ascii=False)
    fd, tmp_name = tempfile.mkstemp(prefix=path.name + ".", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(payload)
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.remove(tmp_name)
        except OSError:
            pass
        raise


def _similarity(tokens_a, tokens_b):
    if not tokens_a or not tokens_b:
        return 0.0
    set_a, set_b = set(tokens_a), set(tokens_b)
    inter = len(set_a & set_b)
    if not inter:
        return 0.0
    return inter / math.sqrt(len(set_a) * len(set_b))


class Memory:
    def __init__(self, root):
        self.root = Path(root).resolve()
        self.agent_dir = self.root / ".agent"
        self.path = self.agent_dir / "memory.json"
        self.settings_path = self.agent_dir / "settings.json"
        self._lock = threading.RLock()
        self.data = {
            "notes": {}, "architecture": {}, "preferences": {},
            "decisions": {}, "bugs": {}, "failures": {},
            "tasks": [], "conversations": [], "created": time.time(),
        }
        self.settings = {
            "provider": "auto", "model": "", "auto_approve": False,
            "mode": "solo", "max_steps": 25, "max_repairs": 2,
            # Local Ollama configuration (kept separate from cloud API credentials)
            "ollama_host": "",
            "ollama_temperature": 0.2,
            "ollama_top_p": 0.9,
            "ollama_num_ctx": 0,
            "ollama_max_tokens": 4096,
            "ollama_timeout": 600,
            "ollama_keep_alive": "5m",
            "ollama_parallel": 1,
            "ollama_tool_mode": "auto",
            "local_only": False,
            # v1.5 intelligent model routing (optional; empty = router defaults)
            "fallback_provider": "",
            "fallback_model": "",
            "fallback_base_url": "",
            "allow_local_fallback": False,
            "role_models": "",  # JSON object string: {"reviewer": {"provider": "...", "model": "..."}}
        }
        self._load()

    def _load(self):
        with self._lock:
            try:
                loaded = json.loads(self.path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    for key in self.data:
                        if key in loaded:
                            self.data[key] = loaded[key]
                for dict_key in ("notes", "architecture", "preferences", "decisions", "bugs", "failures"):
                    if not isinstance(self.data.get(dict_key), dict):
                        self.data[dict_key] = {}
                for list_key in ("tasks", "conversations"):
                    if not isinstance(self.data.get(list_key), list):
                        self.data[list_key] = []
            except (OSError, ValueError):
                pass
            try:
                loaded = json.loads(self.settings_path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    for key in list(self.settings):
                        if key in loaded and not isinstance(loaded[key], (dict, list)):
                            self.settings[key] = loaded[key]
            except (OSError, ValueError):
                pass

    def _compact_locked(self):
        """Deduplicate and safely bound memory size without losing notes/preferences."""
        # Deduplicate notes by normalized value keeping latest
        if len(self.data["notes"]) > MAX_NOTES:
            keys = sorted(self.data["notes"].keys())[-MAX_NOTES:]
            self.data["notes"] = {k: self.data["notes"][k] for k in keys}

        for bucket in ("decisions", "bugs", "failures"):
            entries = self.data.get(bucket) or {}
            if len(entries) > MAX_ENGINEERING_ENTRIES:
                keys = sorted(entries.keys())[-MAX_ENGINEERING_ENTRIES:]
                self.data[bucket] = {k: entries[k] for k in keys}
            else:
                self.data[bucket] = entries

        # Cap lists
        self.data["tasks"] = self.data["tasks"][-MAX_TASKS:]
        self.data["conversations"] = self.data["conversations"][-MAX_CONVERSATIONS:]

        # Enforce soft size cap by trimming oldest conversations first, then old tasks
        raw = json.dumps(self.data, ensure_ascii=False)
        while len(raw.encode("utf-8")) > MAX_MEMORY_BYTES and self.data["conversations"]:
            self.data["conversations"].pop(0)
            raw = json.dumps(self.data, ensure_ascii=False)
        while len(raw.encode("utf-8")) > MAX_MEMORY_BYTES and len(self.data["tasks"]) > 10:
            self.data["tasks"].pop(0)
            raw = json.dumps(self.data, ensure_ascii=False)

    def save(self):
        with self._lock:
            self.data["notes"] = {redact(str(k)): redact(str(v))[:4000] for k, v in self.data["notes"].items()}
            self.data["architecture"] = {redact(str(k)): redact(str(v))[:4000] for k, v in self.data["architecture"].items()}
            self.data["preferences"] = {redact(str(k)): redact(str(v))[:1000] for k, v in self.data["preferences"].items()}
            for bucket in ("decisions", "bugs", "failures"):
                self.data[bucket] = {
                    redact(str(k)): redact(str(v))[:4000]
                    for k, v in (self.data.get(bucket) or {}).items()
                }
            self._compact_locked()
            _atomic_write_json(self.path, self.data)

    def save_settings(self):
        with self._lock:
            _atomic_write_json(self.settings_path, self.settings)

    def update_settings(self, **values):
        with self._lock:
            for key, value in values.items():
                if key in self.settings and value is not None:
                    self.settings[key] = value
            self.save_settings()
            return dict(self.settings)

    # ---------- notes ----------
    def set_note(self, key, value):
        with self._lock:
            clean_key = redact(str(key)).strip()
            if not clean_key:
                return
            self.data["notes"][clean_key] = redact(str(value))[:4000]
            self.save()

    def get_note(self, key):
        with self._lock:
            return self.data["notes"].get(str(key))

    def delete_note(self, key):
        with self._lock:
            removed = self.data["notes"].pop(str(key), None)
            if removed is not None:
                self.save()
                return True
            return False

    def search_notes(self, query, limit=8):
        """Return [(key, value, score)] ranked by token relevance."""
        q_tokens = _tokenize(query)
        if not q_tokens:
            return []
        with self._lock:
            scored = []
            for bucket in (self.data.get("notes", {}), self.data.get("architecture", {})):
                for k, v in bucket.items():
                    text_tokens = _tokenize(k + " " + v)
                    sim = _similarity(q_tokens, text_tokens)
                    if sim > 0:
                        scored.append((k, v, sim))
            scored.sort(key=lambda item: -item[2])
            return scored[:limit]

    def notes_text(self, limit=None):
        with self._lock:
            notes = self.data.get("notes") or {}
            if not notes:
                return "(no saved notes)"
            items = sorted(notes.items())
            if limit:
                items = items[-limit:]
            return "\n".join("- %s: %s" % (k, v) for k, v in items)

    # ---------- architecture notes ----------
    def set_architecture(self, key, value):
        with self._lock:
            clean_key = redact(str(key)).strip()
            if not clean_key:
                return
            self.data["architecture"][clean_key] = redact(str(value))[:4000]
            self.save()

    def get_architecture(self, key=None):
        with self._lock:
            arch = self.data.get("architecture") or {}
            if key is None:
                return dict(arch)
            return arch.get(str(key))

    def delete_architecture(self, key):
        with self._lock:
            removed = (self.data.get("architecture") or {}).pop(str(key), None)
            if removed is not None:
                self.save()
                return True
            return False

    def delete_preference(self, key):
        with self._lock:
            removed = (self.data.get("preferences") or {}).pop(str(key), None)
            if removed is not None:
                self.save()
                return True
            return False

    def architecture_text(self):
        with self._lock:
            arch = self.data.get("architecture") or {}
            if not arch:
                return ""
            return "\n".join("- %s: %s" % (k, v) for k, v in sorted(arch.items()))

    # ---------- preferences ----------
    def set_preference(self, key, value):
        with self._lock:
            clean_key = redact(str(key)).strip()
            if not clean_key:
                return
            self.data["preferences"][clean_key] = redact(str(value))[:1000]
            self.save()

    def preferences_text(self):
        with self._lock:
            prefs = self.data.get("preferences") or {}
            return "\n".join("- %s: %s" % (k, v) for k, v in sorted(prefs.items()))

    # ---------- engineering memory: decisions, bugs, failures ----------
    ENGINEERING_BUCKETS = ("decisions", "bugs", "failures")

    def _engineering_bucket(self, bucket):
        name = str(bucket or "").strip().lower()
        aliases = {
            "decision": "decisions", "decisions": "decisions",
            "bug": "bugs", "bugs": "bugs", "known_bug": "bugs", "known-bug": "bugs",
            "failure": "failures", "failures": "failures", "failed": "failures",
            "failed_approach": "failures", "failed-approach": "failures",
        }
        if name not in aliases:
            raise ValueError("Engineering bucket must be decisions, bugs, or failures.")
        return aliases[name]

    def set_engineering(self, bucket, key, value):
        bucket = self._engineering_bucket(bucket)
        with self._lock:
            clean_key = redact(str(key)).strip()
            if not clean_key:
                return False
            self.data[bucket][clean_key] = redact(str(value))[:4000]
            self.save()
            return True

    def get_engineering(self, bucket, key):
        bucket = self._engineering_bucket(bucket)
        with self._lock:
            return (self.data.get(bucket) or {}).get(str(key))

    def delete_engineering(self, bucket, key):
        bucket = self._engineering_bucket(bucket)
        with self._lock:
            removed = (self.data.get(bucket) or {}).pop(str(key), None)
            if removed is not None:
                self.save()
                return True
            return False

    def engineering_entries(self, bucket=None):
        with self._lock:
            if bucket:
                name = self._engineering_bucket(bucket)
                return name, dict(self.data.get(name) or {})
            return None, {
                name: dict(self.data.get(name) or {}) for name in self.ENGINEERING_BUCKETS
            }

    def search_engineering(self, query, limit=8):
        """Return [(bucket, key, value, score)] ranked by token relevance."""
        q_tokens = _tokenize(query)
        if not q_tokens:
            return []
        scored = []
        with self._lock:
            for bucket in self.ENGINEERING_BUCKETS:
                for k, v in (self.data.get(bucket) or {}).items():
                    sim = _similarity(q_tokens, _tokenize(k + " " + v))
                    if sim > 0:
                        scored.append((bucket, k, v, sim))
        scored.sort(key=lambda item: -item[3])
        return scored[:limit]

    def engineering_memory_text(self, bucket=None, query=None, limit=6, max_chars=1400):
        blocks = []
        if query:
            hits = self.search_engineering(query, limit=limit)
            if hits:
                for b, k, v, _score in hits:
                    blocks.append("%s/%s: %s" % (b, k, v[:500]))
            elif not bucket:
                return ""
        if bucket:
            name = self._engineering_bucket(bucket)
            with self._lock:
                entries = dict(self.data.get(name) or {})
            if not entries:
                return ""
            items = sorted(entries.items())[-max(1, int(limit or 6)):]
            blocks.extend("%s/%s: %s" % (name, k, v[:500]) for k, v in items)
        elif not blocks:
            with self._lock:
                for name in self.ENGINEERING_BUCKETS:
                    entries = self.data.get(name) or {}
                    for k, v in sorted(entries.items())[-3:]:
                        blocks.append("%s/%s: %s" % (name, k, v[:400]))
        text = "\n".join(blocks)
        return text[:max_chars] if max_chars and len(text) > max_chars else text

    # ---------- tasks & solution retrieval ----------
    def add_task(self, task_id, prompt, status, summary="", stats=None, agents=None, changed=None, mode=None):
        with self._lock:
            clean_prompt = redact(prompt or "")[:2000]
            clean_summary = redact(summary or "")[:4000]
            # Deduplicate exact retry immediately following the same prompt+summary+status
            tasks = self.data["tasks"]
            if tasks and tasks[-1].get("prompt") == clean_prompt and tasks[-1].get("summary") == clean_summary and tasks[-1].get("status") == status:
                tasks[-1]["time"] = time.time()
                tasks[-1]["id"] = task_id
                if stats:
                    tasks[-1]["stats"] = redact_deep(stats)
                self.save()
                return
            record = {
                "id": task_id,
                "prompt": clean_prompt,
                "status": status,
                "summary": clean_summary,
                "stats": redact_deep(stats or {}),
                "agents": [redact(str(a)) for a in list(agents or [])],
                "changed": [redact(str(c)) for c in list(changed or [])][:50],
                "mode": mode or "",
                "time": time.time(),
            }
            tasks.append(record)
            self.data["tasks"] = tasks[-MAX_TASKS:]
            self.save()

    def relevant_tasks(self, query, limit=4):
        """Rank past tasks by relevance to `query`, boosting completed solutions and recency."""
        q_tokens = _tokenize(query)
        with self._lock:
            tasks = list(self.data.get("tasks") or [])
        if not tasks:
            return []
        if not q_tokens:
            return tasks[-limit:][::-1]
        now = time.time()
        scored = []
        for t in tasks:
            corpus = " ".join([
                t.get("prompt") or "",
                t.get("summary") or "",
                " ".join(t.get("changed") or []),
            ])
            sim = _similarity(q_tokens, _tokenize(corpus))
            if sim <= 0:
                continue
            age_days = max(0.0, (now - float(t.get("time") or now)) / 86400.0)
            recency = 1.0 / (1.0 + age_days * 0.1)
            status_boost = 1.25 if t.get("status") == "completed" else 0.9
            score = sim * status_boost * (0.7 + 0.3 * recency)
            scored.append((score, t))
        scored.sort(key=lambda item: -item[0])
        return [t for _, t in scored[:limit]]

    def task_history_text(self, limit=4, query=None):
        if query:
            tasks = self.relevant_tasks(query, limit=limit)
            if not tasks:
                tasks = self.recent_tasks(limit=limit)
        else:
            with self._lock:
                tasks = list(self.data.get("tasks") or [])[-limit:]
        lines = []
        for t in tasks:
            changed = ", ".join((t.get("changed") or [])[:4])
            extra = (" [files: %s]" % changed) if changed else ""
            lines.append("- [%s] %s -> %s%s" % (
                t.get("status"),
                (t.get("prompt") or "")[:120],
                (t.get("summary") or "")[:160],
                extra,
            ))
        return "\n".join(lines)

    def recent_tasks(self, limit=50):
        with self._lock:
            return list(self.data.get("tasks") or [])[-limit:][::-1]

    # ---------- persistent task checkpoints (interruption recovery) ----------
    def _checkpoint_dir(self):
        return self.root / ".agent" / "checkpoints"

    def _safe_task_id(self, task_id):
        raw = str(task_id or "").strip()
        if not raw or ".." in raw or "/" in raw or "\\" in raw or not re.match(r"^[A-Za-z0-9_.-]{1,80}$", raw):
            raise ValueError("Invalid task id.")
        return raw

    def save_checkpoint(self, task_id, state):
        """Atomically persist a secret-redacted task checkpoint for recovery."""
        tid = self._safe_task_id(task_id)
        payload = redact_deep({
            "task_id": tid,
            "updated_at": time.time(),
            "task": str(state.get("task") or "")[:4000],
            "mode": str(state.get("mode") or "solo"),
            "status": str(state.get("status") or "running"),
            "task_plan": state.get("task_plan") or {},
            "changed": list(state.get("changed") or [])[:100],
            "summary": str(state.get("summary") or "")[:2000],
        })
        with self._lock:
            _atomic_write_json(self._checkpoint_dir() / (tid + ".json"), payload)
        return payload

    def load_checkpoint(self, task_id):
        tid = self._safe_task_id(task_id)
        path = self._checkpoint_dir() / (tid + ".json")
        if not path.is_file():
            return None
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else None
        except (OSError, ValueError):
            return None

    def list_checkpoints(self, limit=15):
        cdir = self._checkpoint_dir()
        if not cdir.is_dir():
            return []
        items = []
        for p in sorted(cdir.glob("*.json"), key=lambda x: x.stat().st_mtime, reverse=True)[:limit]:
            try:
                data = json.loads(p.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    items.append(data)
            except (OSError, ValueError):
                continue
        return items

    def clear_checkpoint(self, task_id):
        tid = self._safe_task_id(task_id)
        path = self._checkpoint_dir() / (tid + ".json")
        try:
            if path.is_file():
                path.unlink()
                return True
        except OSError:
            pass
        return False

    # ---------- conversations ----------
    def save_conversation(self, task_id, messages):
        """Store a compact, secret-redacted copy of the conversation for project memory."""
        compact = []
        for m in messages:
            role = m.get("role")
            if role == "user":
                compact.append({"role": "user", "content": redact(m.get("content", ""))[:2000]})
            elif role == "assistant":
                compact.append({"role": "assistant", "content": redact(m.get("content", ""))[:3000]})
        compact = compact[-30:]
        with self._lock:
            convos = self.data.get("conversations") or []
            # Replace existing entry for the same task_id rather than duplicating it
            convos = [c for c in convos if c.get("id") != task_id]
            convos.append({"id": task_id, "time": time.time(), "messages": compact})
            self.data["conversations"] = convos[-MAX_CONVERSATIONS:]
            self.save()

    def stats(self):
        with self._lock:
            size_bytes = 0
            try:
                size_bytes = self.path.stat().st_size if self.path.exists() else 0
            except OSError:
                pass
            return {
                "notes": len(self.data.get("notes") or {}),
                "architecture": len(self.data.get("architecture") or {}),
                "preferences": len(self.data.get("preferences") or {}),
                "decisions": len(self.data.get("decisions") or {}),
                "bugs": len(self.data.get("bugs") or {}),
                "failures": len(self.data.get("failures") or {}),
                "tasks": len(self.data.get("tasks") or {}),
                "conversations": len(self.data.get("conversations") or {}),
                "size_bytes": size_bytes,
            }

    def project_context(self, index=None, query=None, max_chars=2400):
        """Assemble concise, high-relevance project memory for prompts."""
        parts = []
        if index is not None:
            try:
                parts.append("Project: %s." % index.summary())
            except Exception:
                pass
        prefs = self.preferences_text()
        if prefs:
            parts.append("User preferences:\n" + prefs[:500])
        arch = self.architecture_text()
        if arch:
            parts.append("Architecture notes:\n" + arch[:600])
        engineering = self.engineering_memory_text(query=query, limit=5, max_chars=900) if query else ""
        if engineering:
            parts.append("Relevant engineering memory (decisions, known bugs, failed approaches):\n" + engineering)
        with self._lock:
            notes = dict(self.data.get("notes") or {})
        if notes:
            if query and len(notes) > 6:
                ranked = self.search_notes(query, limit=6)
                if ranked:
                    parts.append("Relevant notes:\n" + "\n".join("- %s: %s" % (k, v[:200]) for k, v, _ in ranked))
                else:
                    parts.append("Project notes:\n" + self.notes_text(limit=6)[:600])
            else:
                parts.append("Project notes:\n" + self.notes_text()[:700])
        history = self.task_history_text(limit=4, query=query)
        if history:
            parts.append(("Relevant past tasks:\n" if query else "Recent tasks:\n") + history[:700])
        text = "\n\n".join(parts)
        return text[:max_chars] if len(text) > max_chars else text
