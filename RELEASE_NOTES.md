# Forge v1.1.0

Forge v1.1.0 brings **first-class local AI support via Ollama**, **hardware-aware model recommendations**, **privacy-enforced local-only execution**, and major **autonomous engineering platform upgrades** across multi-agent orchestration, code intelligence, security, and the web workspace.

## Downloads

| File | Best for | Notes |
|---|---|---|
| `Forge-Windows.exe` | Windows 10/11 (64-bit) | Single file. Python is bundled. Double-click to open the workspace. |
| `Forge-Windows.zip` | Windows | `Forge.exe`, `.env.example`, and a Windows readme in one folder. |
| `Forge-Windows-Portable.zip` | Windows with Python 3.9+ | Source files and `Start-Forge.bat`. No exe inside. |
| `SHA256SUMS.txt` | Everyone | SHA-256 checksums for the three files above. |

Direct link to the exe: https://github.com/prudhvicharan223/Forge/releases/latest/download/Forge-Windows.exe

No API key is included. Forge reads cloud keys from environment variables or a `.env` file on your machine, and keeps local Ollama settings separate from cloud credentials.

## Highlights

### Local AI / Ollama Integration
- **Official Ollama API client (`ollama_client.py`).** Supports `/api/version`, `/api/tags`, `/api/ps`, `/api/show`, streaming `/api/pull` with live progress and cancellation, `DELETE /api/delete` (with confirmation), `/api/generate`, and `/api/chat`.
- **Real-time streaming & cancellation.** Streams tokens immediately, handles malformed NDJSON/interrupted streams/OOM errors cleanly, and supports mid-stream cancellation.
- **Structured tool-call fallback.** Automatically falls back to structured JSON tool calling (`tool_mode: auto`) when a local model does not support native tool calling, while still enforcing Forge's full approval and safety workflow.
- **Hardware-aware recommendations (`hardware.py`).** Detects OS, CPU, RAM, disk space, and GPU (NVIDIA, ROCm, Apple Silicon, or honest CPU-only fallback) and suggests model tiers, context window, and parallelism.
- **Local privacy mode.** `local_only` blocks cloud providers completely, never silently falls back from Ollama to cloud APIs, and clearly marks `LOCAL` / `LOCAL · PRIV` vs `CLOUD` execution in both CLI and web UI.
- **Dedicated Local AI tab in the web UI.** View server status, hardware summary, installed & GPU/CPU-loaded models, pull models with live progress, inspect `/api/show` capabilities, delete with confirmation, and configure local parameters (`ollama_host`, `temperature`, `top_p`, `num_ctx`, `max_tokens`, `timeout`, `keep_alive`, `parallel`, `tool_mode`, `local_only`).
- **New CLI flags & interactive commands.** `--ollama-host`, `--temperature`, `--top-p`, `--num-ctx`, `--timeout`, `--keep-alive`, `--tool-mode`, `--local-only`, `--ollama-status`, `--list-local-models`, `--pull-model`, plus interactive `/ollama`, `/models`, `/model <name>`, and `/provider <name>`.

### Autonomous Engineering Platform Upgrades
- **10-role multi-agent DAG orchestration (`agent_comm.py`, `orchestrator.py`).** Structured `MessageBus` with conflict detection, task decomposition, concurrent specialists (honoring `ollama_parallel` on local models), failure diagnosis, and task cancellation.
- **Enhanced code intelligence (`codebase.py`).** Cache v2, CamelCase/snake_case BM25 ranking with precomputed token sets, Python AST scopes/signatures/docstrings, relative imports, dependents, cycle detection, architecture summary, inverted-index reference lookup, and the new `change_impact` tool (22 tools total).
- **Hardened memory & security (`memory.py`, `tools.py`, `server.py`).** Expanded secret redaction, atomic writes, `RLock` thread safety, `shell=False` package installation, expanded destructive command detection, SSRF metadata/redirect guards, and Origin/Host CSRF/DNS-rebinding protection with CSP security headers.
- **Workspace UI upgrades.** Stop button, live token/tool stats, agent messages & conflict panel, Code & Memory tab (semantic search, architecture summary, project memory editor), editor line gutter/cursor/Tab/Impact button, terminal history, task filter, and `max_repairs` control.

## Quick start on Windows

1. Put `Forge.exe` in your project folder, or run it with `--cwd C:\path\to\project`.
2. Double-click `Forge.exe`. The workspace opens at `http://127.0.0.1:8765`.
3. Add a cloud API key to `.env`, or install [Ollama](https://ollama.com/download), run `ollama serve`, and pull a model from the **Local AI** tab (or `ollama pull qwen2.5-coder:7b`).
4. Describe the task.

## Also available for macOS and Linux

```bash
git clone https://github.com/prudhvicharan223/Forge.git forge
cd forge
python3 agent.py --serve --open
```

## Checks

The release workflow runs `compileall`, `node --check web/app.js`, and the **96-test** suite on Linux, builds `Forge.exe` and `Forge-Windows-Portable.zip` on Windows (including `agent_comm.py`, `hardware.py`, and `ollama_client.py`), smoke-tests `Forge.exe`, and publishes SHA-256 checksums.
