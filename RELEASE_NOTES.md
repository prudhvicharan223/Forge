# Forge v1.2.0

Forge v1.2.0 delivers a **complete 3-pane AI software engineering workspace redesign**, **advanced Ollama & hardware-aware local AI management**, **strict local-only privacy enforcement**, and **upgraded Code Studio & live agent observability** — while keeping zero external dependencies and full Python 3.9+ / Windows compatibility.

## Downloads

| File | Best for | Notes |
|---|---|---|
| `Forge-Windows.exe` | Windows 10/11 (64-bit) | Single file. Python is bundled. Double-click to open the workspace. |
| `Forge-Windows.zip` | Windows | `Forge.exe`, `.env.example`, and a Windows readme in one folder. |
| `Forge-Windows-Portable.zip` | Windows with Python 3.9+ | Source files and `Start-Forge.bat`. No exe inside. |
| `SHA256SUMS.txt` | Everyone | SHA-256 checksums for the three files above. |

Direct link to the exe: https://github.com/prudhvicharan223/Forge/releases/latest/download/Forge-Windows.exe

## Highlights

### Premium 3-Pane Developer Workspace UI
- **Original Forge visual identity.** Obsidian (default), Graphite, and Midnight Slate themes with hairline borders, tabular metrics, restrained amber-steel accent, custom SVG mark, and full `prefers-reduced-motion` support.
- **Collapsible left navigation & right intelligence panel.** View switching (`1`–`6`), Command Palette (`⌘K`), active project card, filterable task history, and live telemetry (provider/model, `LOCAL`/`CLOUD`, tokens, context meter, throughput `tok/s`, phase, elapsed time, running operation, modified files).
- **10-role Live Agent Pipeline.** Real-time status cards & inter-agent message bus for Architect, Developer, Frontend, Backend, Database, Debugger, Tester, Reviewer, Security, and Optimizer — strictly driven by real backend events.
- **Next-gen Task Composer.** Multiline input, workspace file attachments (`context_files`, path-guarded and secret-redacted), `Solo`/`Team` toggle, provider/model switching, Clear button, auto-approve toggle, and Send/Stop controls.

### Code Studio & Diff Viewer
- **Multi-tab syntax-highlighted editor.** Offline tokenizer for Python, JS/TS, JSON, HTML/XML, CSS, Shell, YAML, and SQL with line gutter, cursor readout, Tab indent, `⌘S` save, **Find & Replace (`⌘F`)**, optional **Autosave**, and dependency **Impact** analysis.
- **Real Diff Viewer (`GET /api/diff`).** Unified and Side-by-Side Before/After comparison backed by `git diff` / `git show HEAD:<path>` with automatic fallback to `.agent/backups`.
- **Collapsible Terminal drawer.** Command history and destructive-command confirmation.

### Advanced Ollama, Hardware Intelligence & Strict Local-Only Privacy
- **Model Load / Unload & Response Validation.** `POST /api/ollama/load` and `POST /api/ollama/unload` via official Ollama `/api/generate` (`keep_alive`), strict JSON payload validation, and cached tool-capability routing to avoid repeated HTTP 400 roundtrips.
- **Hardware detection & OOM guard (`hardware.py`).** Detects OS, CPU, RAM, disk, NVIDIA CUDA, AMD ROCm, Apple Silicon, and Intel GPUs, explicitly separating detected hardware from confirmed inference backend (`gpu_confirmed_for_inference`). Filters out models likely to exhaust RAM or free disk space.
- **Dynamic local context management (`engine.py`).** Scales `compress_messages()` to the configured Ollama `num_ctx`, plus per-loop `system_prompt()` caching invalidated on mutations.
- **Strict Local-only privacy.** Classifies Ollama endpoints as `localhost`, `private_lan`, or `public`; blocks cloud providers **and rejects public remote Ollama endpoints** when Local-only mode is enabled (including on `GET /api/models`, `POST /api/settings`, and `POST /api/chat`).
- **Quick Local Only toggle** directly inside the AI Model Control Center header.

## Quick Start

### Windows
1. Download `Forge-Windows.exe` and run it in your project folder (or pass `--cwd C:\path\to\project`).
2. Forge opens at `http://127.0.0.1:8765`.
3. Configure a cloud API key in `.env`, or install [Ollama](https://ollama.com/download), run `ollama serve`, and pull a model from **AI Models**.

### macOS & Linux
```bash
git clone https://github.com/prudhvicharan223/Forge.git forge
cd forge
python3 agent.py --serve --open
```

## Optional Live Ollama Integration Test
Unit tests use in-process mocked servers by default. To test against a real local Ollama daemon:
```bash
FORGE_TEST_LIVE_OLLAMA=1 python3 -m unittest tests/test_ollama_live.py -v
```
