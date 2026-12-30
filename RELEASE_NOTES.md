# Forge v1.5.0

Forge v1.5.0 is the **Autonomous Software Engineering Revolution**: Forge moves from an assistant that edits and checks syntax to one that **understands the codebase, plans repairs, executes real verification, reviews its own changes, routes models per role, remembers decisions and failures, and rolls back failed repairs automatically.**

## Downloads

| File | Best for | Notes |
|---|---|---|
| `Forge-Windows.exe` | Windows 10/11 (64-bit) | Single file. Python is bundled. Double-click to open the workspace. |
| `Forge-Windows.zip` | Windows | `Forge.exe`, `.env.example`, and a Windows readme in one folder. |
| `Forge-Windows-Portable.zip` | Windows with Python 3.9+ | Source files and `Start-Forge.bat`. No exe inside. |
| `SHA256SUMS.txt` | Everyone | SHA-256 checksums for the three files above. |

Direct link to the exe: https://github.com/prudhvicharan223/Forge/releases/latest/download/Forge-Windows.exe

## Autonomous Execution Engine (`execution_engine.py`)

- **Real verification steps**: compile, build, targeted tests, and smoke runs execute inside the sandbox with per-command timeouts and bounded output (no unbounded subprocess dumps).
- **Approval-aware**: commands still respect interactive approvals and the conservative denylist; `auto_approve` is opt-in.
- **Failure diagnosis**: failures are classified into `missing_dependency`, `test_failure`, `syntax_error`, `import_error`, `api_error`, `config_error`, `missing_env`, `timeout`, and `unknown`, each with a concrete repair plan (affected tests, missing package, env hint, root cause).
- **Build/test detection**: `detect_build_command`, `targeted_test_commands`, and `detect_smoke_command` pick the right command for Python, Node, Go, Rust, and Java projects.
- **Snapshot rollback**: before each repair the pre-repair content is snapshotted; if the repair fails again, the original content is restored automatically and a rollback event is emitted.

## Architecture Intelligence (`codebase.py`)

- `architecture_profile()` infers project type, main language, frameworks, entry points, and deployment hints from an automated scan.
- `knowledge_graph()` exports nodes/edges (dependencies, dependents, symbols) for analysis and the new Knowledge Graph panel.
- `impact_of()` predicts affected files and tests for any change set.
- **Walk-signature refresh**: incremental indexing now detects files added outside Forge (no manual `invalidate()` needed), while unchanged repos skip the rescan entirely.

## Intelligent Model Routing (`model_router.py`)

- 12 per-role profiles (architect, planner, developer, frontend, backend, database, devops, debugger, tester, reviewer, security, optimizer) with complexity scoring.
- **Private explicit fallback chains**: `fallback_provider`, `fallback_model`, and `fallback_base_url` plus optional `role_models` overrides are honored exactly; no silent public-model substitution.
- **Local-only stays local**: fallback candidates are filtered against the privacy mode, and `allow_local_fallback` can be disabled entirely.
- `GET`/`POST /api/model/route` exposes the effective route for debugging.

## Static Review Engine (`review_engine.py`)

Deterministic AST/secret/JavaScript review: hardcoded credentials, `shell=True`, unsafe deserialization (`pickle`), SQL string building, mutable default arguments, and dependency risks — available as the `static_review` agent tool and at `GET`/`POST /api/review`. Evidence is secret-redacted before it reaches reports or the UI.

## Engineering Memory (`memory.py`)

First-class `decisions`, `bugs`, and `failures` buckets with deep redaction, search, and prompt injection through `project_context()` — Forge now recalls *why* a choice was made, which bug it fixed, and which approaches already failed, so repairs don't repeat dead ends. Managed via `GET`/`POST /api/memory` with `prefer`/`decision`/`bug`/`failure` actions.

## Other Improvements

- **12th specialist — DevOps**: Docker, CI/CD, and deployment configuration get their own agent prompt, scheduled stage, and UI presence (badge now reads 12 agents).
- **Thread-safe file reservations**: `write_file`/`edit_file`/`delete_file`/`move_file` all respect cross-agent reservations, preventing parallel-edit corruption.
- **Orchestrator evidence**: `verify` results now carry `executed`, `passed`, `steps`, `static_review`, `findings`, `review_summary`, `supervisor`, `failure_history`, and `build_command`; the final report includes static-review, supervisor, and rollback evidence.
- **Web Intelligence view**: architecture profile, knowledge graph, static review runner, execution evidence, and failure history panels, with live `model_route`, `execution_*`, `static_review`, `supervisor`, `repair_plan`, and `rollback` events.
- **Repeatable benchmark** (`python3 -m tests.bench_v15`): completion rate 1.0, test-pass rate 1.0, repair success 1.0, recovery success 1.0, rollback verified, 250-file cold index ~25 ms, static review ~0.6 ms, execution verify ~65 ms, peak RSS ~25.5 MB.

## Verification

- **156 tests pass** (1 skipped: live-Ollama tests are environment-gated) — including 37 new v1.5 tests covering architecture intelligence, task analysis, static review, execution verification, model routing, engineering memory, file reservations, rollback, and the new server endpoints/UI.
- Release workflow compiles the new modules, runs `node --check web/app.js`, builds `Forge.exe` with PyInstaller (new modules bundled via `hiddenimports`), and smoke-tests `--version` plus `/api/state` and the web UI.
