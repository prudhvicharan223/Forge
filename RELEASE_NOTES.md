# Forge v1.3.0

Forge v1.3.0 upgrades Forge into a structured, autonomous **AI software engineering agent platform** with an explicit **Planner** role (11 specialist roles total), dependency-linked **subtask execution & replanning on failure**, **thread-safe per-file write reservations**, **strict Local-only enforcement across every Ollama API endpoint**, **Code Studio Go-to-Line / Safe Format / Git Status / Diagnostics**, **12 built-in engineering workflows**, and **prompt-injection boundary hardening** — with zero external dependencies and full Python 3.9+ / Windows compatibility.

## Downloads

| File | Best for | Notes |
|---|---|---|
| `Forge-Windows.exe` | Windows 10/11 (64-bit) | Single file. Python is bundled. Double-click to open the workspace. |
| `Forge-Windows.zip` | Windows | `Forge.exe`, `.env.example`, and a Windows readme in one folder. |
| `Forge-Windows-Portable.zip` | Windows with Python 3.9+ | Source files and `Start-Forge.bat`. No exe inside. |
| `SHA256SUMS.txt` | Everyone | SHA-256 checksums for the three files above. |

Direct link to the exe: https://github.com/prudhvicharan223/Forge/releases/latest/download/Forge-Windows.exe

## What's New in v1.3.0

### Next-Generation Agent Intelligence & 11-Role Multi-Agent System
- **Explicit `planner` role** (`SPECIALIST_ROLES`, `ROLE_PROMPTS`, `SPECIALIST_LABELS`, Live Agent Pipeline UI) decomposing complex multi-domain tasks into ordered subtasks with explicit non-overlapping file ownership.
- **Structured subtask DAG (`analyze_task`)** tracking `pending` / `running` / `completed` / `failed` states emitted via real `plan` and `subtask_update` events — displayed in the live **Execution Plan** bar in the Workspace.
- **Dynamic replanning (`replan_after_failure`)** appending targeted root-cause repair subtasks when verification fails.
- **Thread-safe per-file write reservation** (`MessageBus.acquire_files` / `release_files`) detecting and flagging concurrent ownership conflicts across parallel specialist stages.
- **Focused context injection** via `CodeIndex.relevant_context()` combining BM25 ranking, symbol signatures, imports, and affected tests within a strict character budget.

### Code Intelligence & Engineering Workflows
- **Config indexing**: `.yaml`, `.yml`, `.toml`, and `.xml` files are now indexed and searchable alongside Python, JS/TS, Java, C, C++, Rust, Go, HTML, CSS, SQL, JSON, Markdown, and Shell.
- **12 real engineering workflows (`GET /api/workflows`)**: Explain Codebase, Generate Project, Multi-File Feature, Debug Issue, Generate & Run Tests, Refactor Code, Security Audit, Optimize Performance, Technical Docs, Analyze Git Changes, Regression Check, and Explain Error & Fix — wired straight into Forge's Orchestrator.

### Strict Local-Only Privacy & Security Hardening
- **Closed all Ollama endpoint gaps (`server.py`)**: `_require_allowed_ollama_host()` enforces `local_only` across **every** `/api/ollama/*` route (`status`, `models`, `running`, `show`, `pull`, `load`, `unload`, `delete`, `generate`), rejecting public remote endpoints with HTTP `400`.
- **Prompt-injection resistance (`engine.py`)**: Added explicit untrusted-content boundary rules to `BASE_RULES` treating external files, web pages, READMEs, and tool outputs as untrusted data.

### Code Studio Upgrades
- **Go to Line (`Ctrl/Cmd+G`)** button and shortcut.
- **Safe offline formatting (`Shift+Alt+F`, `POST /api/format`)**: JSON pretty-printing with validation, trailing whitespace trimming, newline normalization, and syntax checking.
- **Structured syntax diagnostics (`POST /api/file`)**: Returns `diagnostics: [{line, message, severity}]` with one-click **Jump to line** inside the editor banner.
- **Git Status strip (`GET /api/git/status`)**: Shows current branch and modified/added/deleted/untracked files inside the Explorer — click any file to jump directly into the Diff Viewer.

## Quick Start

### Windows
1. Download `Forge-Windows.exe` and place it in your project folder (or pass `--cwd C:\path\to\project`).
2. Run it — Forge opens at `http://127.0.0.1:8765`.
3. Configure a cloud API key in `.env`, or install [Ollama](https://ollama.com/download), run `ollama serve`, and pull a model from **AI Models**.

### macOS & Linux
```bash
git clone https://github.com/prudhvicharan223/Forge.git forge
cd forge
python3 agent.py --serve --open
```

## Optional Live Ollama Test
```bash
FORGE_TEST_LIVE_OLLAMA=1 python3 -m unittest tests/test_ollama_live.py -v
```
