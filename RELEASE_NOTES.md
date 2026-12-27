# Forge v1.4.1

Forge v1.4.1 is a **post-release intelligence, reliability, and bug-fix upgrade** addressing real issues discovered during the v1.4.0 audit.

## Downloads

| File | Best for | Notes |
|---|---|---|
| `Forge-Windows.exe` | Windows 10/11 (64-bit) | Single file. Python is bundled. Double-click to open the workspace. |
| `Forge-Windows.zip` | Windows | `Forge.exe`, `.env.example`, and a Windows readme in one folder. |
| `Forge-Windows-Portable.zip` | Windows with Python 3.9+ | Source files and `Start-Forge.bat`. No exe inside. |
| `SHA256SUMS.txt` | Everyone | SHA-256 checksums for the three files above. |

Direct link to the exe: https://github.com/prudhvicharan223/Forge/releases/latest/download/Forge-Windows.exe

## Bugs Fixed & Reliability Improvements
- **Stale `.pyc` bytecode invalidation (`tools.py`)**: `_atomic_write_text()` now clears matching `__pycache__/<stem>.*.pyc` files whenever a `.py` file is rewritten, preventing false test failures caused by same-second identical-size edits during autonomous edit-test-repair cycles.
- **Hardware model selection (`hardware.py`)**: `select_best_model_for_task()` now filters out embedding/rerank models (`embed`, `bge-`, `minilm`, `rerank`) so embedding models are never picked for coding tasks.
- **Cross-file symbol search (`server.py`)**: `search_symbols()` now ranks exact and prefix matches across the full index *before* truncating to `limit`, preventing exact matches in later files from being shadowed.
- **Binary-file guards (`server.py`)**: `project_grep()` skips binary files containing null bytes, and `refactor_rename()` rejects binary files and enforces the 1 MB file limit.
- **Accurate specialist file ownership (`orchestrator.py`)**: `run_specialist()` now snapshots previously changed files and only registers files newly modified by that specialist (`own_files`), eliminating bogus cross-stage ownership conflicts.
- **Affected-test diagnostics (`orchestrator.py`)**: `verify()` now attaches `affected_tests` from `CodeIndex.impact_of(changed)` directly into the verification result and debugger diagnostic brief.
- **Persistent checkpoint dismissal (`server.py`, `web/*`)**: Added `POST /api/checkpoints/delete` and a **Dismiss** button in the interrupted checkpoint banner.
- **Unsaved rename protection (`web/app.js`)**: Blocks **Rename** when the active tab has unsaved edits so unsaved changes are never overwritten.
- **Repeatable benchmark suite (`tests/bench_v141.py`)**: Measures completion rate, first-attempt success, repair success, recovery success, duration, tokens, peak RSS, and 250-file indexing latency.
