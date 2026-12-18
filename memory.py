"""Memory layers, stored per project in .agent/memory.json and
.agent/settings.json:
- short-term conversation history (kept by the engine, persisted here)
- task execution history and state
- project notes (saved by the agent with the memory tool)
- user preferences and settings
- code index cache lives in codebase.CodeIndex
"""

import json
import os
import re
import time
from pathlib import Path

SECRET_RX = re.compile(r"\b(sk-[A-Za-z0-9_-]{12,}|AIza[0-9A-Za-z_-]{20,}|ghp_[A-Za-z0-9]{20,})\b")


def redact(text):
    """Hide API-key-like strings before saving to memory."""
    if not isinstance(text, str):
        return text
    return SECRET_RX.sub("[REDACTED]", text)


def _atomic_write_json(path, data):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, path)


class Memory:
    def __init__(self, root):
        self.root = Path(root).resolve()
        self.agent_dir = self.root / ".agent"
        self.path = self.agent_dir / "memory.json"
        self.settings_path = self.agent_dir / "settings.json"
        self.data = {
            "notes": {}, "preferences": {}, "tasks": [], "conversations": [],
            "created": time.time(),
        }
        self.settings = {"provider": "auto", "model": "", "auto_approve": False, "mode": "solo", "max_steps": 25}
        self._load()

    def _load(self):
        try:
            loaded = json.loads(self.path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                for key in self.data:
                    if key in loaded:
                        self.data[key] = loaded[key]
            self.data["notes"] = dict(self.data.get("notes") or {})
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

    def save(self):
        self.data["notes"] = {k: redact(str(v)) for k, v in self.data["notes"].items()}
        _atomic_write_json(self.path, self.data)

    def save_settings(self):
        _atomic_write_json(self.settings_path, self.settings)

    def update_settings(self, **values):
        for key, value in values.items():
            if key in self.settings and value is not None:
                self.settings[key] = value
        self.save_settings()
        return dict(self.settings)

    # ---------- notes ----------
    def set_note(self, key, value):
        self.data["notes"][str(key)] = redact(str(value))
        self.save()

    def get_note(self, key):
        return self.data["notes"].get(str(key))

    def notes_text(self):
        notes = self.data.get("notes") or {}
        if not notes:
            return "(no saved notes)"
        return "\n".join("- %s: %s" % (k, v) for k, v in sorted(notes.items()))

    # ---------- preferences ----------
    def set_preference(self, key, value):
        self.data["preferences"][str(key)] = redact(str(value))
        self.save()

    def preferences_text(self):
        prefs = self.data.get("preferences") or {}
        return "\n".join("- %s: %s" % (k, v) for k, v in sorted(prefs.items()))

    # ---------- tasks ----------
    def add_task(self, task_id, prompt, status, summary="", stats=None, agents=None):
        record = {
            "id": task_id, "prompt": redact(prompt)[:2000], "status": status,
            "summary": redact(summary)[:4000], "stats": stats or {},
            "agents": agents or [], "time": time.time(),
        }
        self.data["tasks"].append(record)
        self.data["tasks"] = self.data["tasks"][-50:]
        self.save()

    def task_history_text(self, limit=4):
        tasks = self.data.get("tasks") or []
        lines = []
        for t in tasks[-limit:]:
            lines.append("- [%s] %s -> %s" % (t.get("status"), (t.get("prompt") or "")[:120], (t.get("summary") or "")[:160]))
        return "\n".join(lines)

    def recent_tasks(self, limit=50):
        return list(self.data.get("tasks") or [])[-limit:][::-1]

    # ---------- conversations ----------
    def save_conversation(self, task_id, messages):
        """Store a compact copy of the conversation for the project memory."""
        compact = []
        for m in messages:
            role = m.get("role")
            if role == "user":
                compact.append({"role": "user", "content": redact(m.get("content", ""))[:2000]})
            elif role == "assistant":
                compact.append({"role": "assistant", "content": redact(m.get("content", ""))[:3000]})
        compact = compact[-30:]
        convo = {"id": task_id, "time": time.time(), "messages": compact}
        self.data["conversations"] = (self.data.get("conversations") or [])[-20:] + [convo]
        self.save()

    def project_context(self, index=None):
        parts = []
        if index is not None:
            try:
                parts.append("Project: %s." % index.summary())
            except Exception:
                pass
        prefs = self.preferences_text()
        if prefs:
            parts.append("User preferences:\n" + prefs)
        notes = self.data.get("notes") or {}
        if notes:
            parts.append("Project notes:\n" + self.notes_text())
        history = self.task_history_text()
        if history:
            parts.append("Recent tasks:\n" + history)
        return "\n\n".join(parts)
