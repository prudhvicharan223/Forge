# Forge v1.4.0

Forge v1.4.0 adds **adaptive `auto` Solo/Team execution routing**, **persistent secret-redacted task checkpoints & interruption recovery**, **hardware-aware automatic model selection (CPU-first 16 GB RAM + Intel GPU aware)**, **cross-file symbol search**, **project-wide redacted grep**, **file change history**, and **safe preview-first identifier refactoring** — preserving every v1.3.0 capability, zero external dependencies, and full Python 3.9+ / Windows compatibility.

## Downloads

| File | Best for | Notes |
|---|---|---|
| `Forge-Windows.exe` | Windows 10/11 (64-bit) | Single file. Python is bundled. Double-click to open the workspace. |
| `Forge-Windows.zip` | Windows | `Forge.exe`, `.env.example`, and a Windows readme in one folder. |
| `Forge-Windows-Portable.zip` | Windows with Python 3.9+ | Source files and `Start-Forge.bat`. No exe inside. |
| `SHA256SUMS.txt` | Everyone | SHA-256 checksums for the three files above. |

Direct link to the exe: https://github.com/prudhvicharan223/Forge/releases/latest/download/Forge-Windows.exe

## What's New in v1.4.0

### Adaptive Intelligence & Persistent Recovery
- **Adaptive `auto` mode (`choose_execution_mode()` in `agent_comm.py`)**: Automatically chooses lean `solo` execution for focused tasks and deploys the multi-agent `team` pipeline only when multi-domain complexity warrants it.
- **Persistent task checkpoints (`memory.py`)**: Saves atomic, secret-redacted checkpoints in `.agent/checkpoints/` on subtask updates, clears them automatically on completion, and allows resuming interrupted tasks via `GET /api/checkpoints` and `POST /api/chat` (`resume_task_id`).
- **Resume banner in Workspace**: Surfaces interrupted task checkpoints directly in the UI for one-click continuation.

### Hardware-Aware Local Model Selection
- **`select_best_model_for_task()` (`hardware.py`) & `POST /api/ollama/recommend_model`**: Selects the best installed local Ollama model for task complexity (`simple` / `moderate` / `complex`) while prioritizing CPU-first reliability on 16 GB RAM / Intel integrated graphics systems (never assuming unverified GPU acceleration).
- Strict `local_only` enforcement applies across `POST /api/ollama/recommend_model` and all `/api/ollama/*` routes.

### Code Studio Upgrades & APIs
- **Cross-file symbol search (`GET /api/symbols?q=`)**: Instant navigation to functions, classes, and definitions across the indexed codebase with direct jump-to-line.
- **Project-wide grep (`GET /api/grep?q=`)**: Fast literal text search across indexed files with automatic secret redaction.
- **File change history (`GET /api/history?path=`)**: Real history via `git log` with automatic fallback to `.agent/backups`.
- **Safe identifier rename (`POST /api/refactor/rename`)**: Whole-word regex refactor with preview mode (`apply=false`), syntax validation, atomic backup, and confirmation before writing.

## Quick Start

### Windows
1. Download `Forge-Windows.exe` and place it in your project folder (or pass `--cwd C:\path\to\project`).
2. Run it — Forge opens at `http://127.0.0.1:8765`.
3. Choose **Auto** mode (default recommended), configure a cloud key in `.env`, or run `ollama serve`.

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
