# Forge — Autonomous AI Coding Agent

Forge is a coding agent that understands a task, inspects the project, plans, writes code, runs checks, and repairs failures. It runs as a command-line tool or as a web workspace with a chat, file explorer, editor, and terminal.

It needs only **Python 3.9+ and the standard library**. There is nothing to install: no pip packages, no Node build step. The web UI is plain HTML, CSS, and JavaScript.

- **Website:** https://prudhvicharan223.github.io/Forge/
- **All releases:** https://github.com/prudhvicharan223/Forge/releases

## Download for Windows

[**Download Forge-Windows.exe**](https://github.com/prudhvicharan223/Forge/releases/latest/download/Forge-Windows.exe) — one file, Python is bundled, no install step.

1. Put `Forge.exe` in your project folder. Or run it from a terminal with `Forge.exe --cwd C:\path\to\project`.
2. Double-click `Forge.exe`. A console window opens and the workspace opens at http://127.0.0.1:8765. Keep the console window open while you use Forge.
3. Put your provider key in `.env` next to `Forge.exe` or in the project folder, or use Ollama. Then describe the task.

Other Windows files on the [Releases](https://github.com/prudhvicharan223/Forge/releases) page:

| File | What it is |
|---|---|
| `Forge-Windows.exe` | Single-file app with Python bundled. Windows 10/11 (64-bit). |
| `Forge-Windows.zip` | `Forge.exe`, `.env.example`, and `README-Windows.txt` in one folder. |
| `Forge-Windows-Portable.zip` | Source files and `Start-Forge.bat`. Needs Python 3.9+ installed. |
| `SHA256SUMS.txt` | SHA-256 checksums for the three files above. |

The exe is built on `windows-latest` by GitHub Actions and smoke-tested there: `--version`, the web API, and the bundled UI. The exe is not code-signed, so Windows SmartScreen may ask you to confirm. Python tests in your project use your installed Python (`python` or `py -3`).

On macOS or Linux, run from source:

```bash
python3 agent.py --serve --open
```

## Quick start

### 1. Pick a model provider

Forge supports four providers. API keys are read only from environment variables or the `.env` file. They are never hardcoded and never sent to the browser.

| Provider | Env var | Default model | Notes |
|---|---|---|---|
| Anthropic Claude | `ANTHROPIC_API_KEY` | `claude-sonnet-4-5` | Strong tool use |
| OpenAI | `OPENAI_API_KEY` | `gpt-4.1` | Also works with compatible servers via `OPENAI_BASE_URL` |
| Google Gemini | `GEMINI_API_KEY` | `gemini-2.5-flash` | |
| Ollama (local) | none needed | `qwen2.5-coder:7b` | Start with `ollama serve`, then `ollama pull qwen2.5-coder:7b` |

Copy `.env.example` to `.env` and set the key you have. Or export it in your shell. With `--provider auto` (the default), Forge uses the first cloud key it finds, in the order Anthropic, OpenAI, Gemini. If no key is set, it uses Ollama at `http://localhost:11434`.

Every provider supports streaming text, tool calling, token tracking, retries on rate limits and server errors, and a response cache. Change the endpoint with `ANTHROPIC_BASE_URL`, `OPENAI_BASE_URL`, `GEMINI_BASE_URL`, or `OLLAMA_HOST`.

### 2. Run a task (CLI)

```bash
python3 agent.py "Build a command-line todo app in Python with tests and run the tests"
```

The agent plans, writes files, runs checks, repairs errors, and prints a report with changed files, verification results, token use, and latency.

Interactive chat:

```bash
python3 agent.py
```

Inside the chat, `/team <task>` runs that task with the full multi-agent pipeline, and `/solo <task>` runs it with one agent.

### 3. Open the web workspace

```bash
python3 agent.py --serve --open
```

Open http://127.0.0.1:8765 (`--open` opens it for you). The workspace has:

![Forge workspace](docs/ui-screenshot.png)

- **Chat**: live streamed agent output, task progress chips, agent activity, approval cards, and the final report.
- **Explorer**: project file tree with a filter. Click a file to open it.
- **Architecture**: detected project type and frameworks, clickable entry points and dependency hubs, and import cycles.
- **Editor**: view and edit files with Save (Ctrl+S) and Reload. Changes are backed up first and syntax-checked.
- **Terminal**: run shell commands in the project. Destructive commands ask for confirmation.
- **Settings**: provider, model, mode, auto-approve, and max steps.

Use `--host` and `--port` to change the address. The server listens on `127.0.0.1` by default, so it is local only.

## CLI options

| Option | Meaning |
|---|---|
| `--provider auto\|anthropic\|openai\|gemini\|ollama` | Model provider. Default `auto`. |
| `--model NAME` | Model name. Default depends on provider. |
| `--base-url URL` | Override the provider base URL. |
| `--mode solo\|team` | `solo`: one agent loop. `team`: multi-agent pipeline. |
| `--max-steps N` | Tool steps per agent task. Default 25. |
| `--max-repairs N` | Automatic repair attempts after a failed check. Default 2. |
| `--max-tokens N` | Max reply tokens per model call. Default 4096. |
| `--yolo` | Allow commands without asking. Destructive commands still ask. |
| `--no-stream` | Turn off streamed text. |
| `--json` | Print the full report as JSON. |
| `--cwd DIR` | Project folder to work on. Default current folder. |
| `--serve` | Start the web workspace. |
| `--open` | Open the web workspace in the default browser. |
| `--host`, `--port` | Web server address. Default `127.0.0.1:8765`. |
| `--version` | Print the Forge version and exit. |

## How the agent works

1. You give a task.
2. The agent indexes the project: files, languages, symbols, imports, and dependencies. Only relevant files are pulled into context.
3. It reads, searches, plans, and calls tools one step at a time.
4. After coding, it verifies: changed files are syntax-checked and the project test runner runs (detected automatically).
5. If a check fails, a Debugger agent reads the error, fixes the root cause, and the check runs again. This repeats up to `--max-repairs` times.
6. It finishes with a report: summary, changed files, verification result, usage, and timing.

The report distinguishes passed tests, syntax/build-only checks, and cases where no validation command or supported syntax checker was available. Code changes without validation evidence finish as `needs_attention`, not `completed`.
If verification still fails after bounded repair attempts, Forge rolls back tool-tracked file edits where task backups and timestamps make restoration safe; untracked or externally modified files are reported as skipped.

### Solo mode and Team mode

- **Solo** runs one Developer agent loop with focused `relevant_context()`, then verification and self-repair (with live `plan` and `subtask_update` tracking).
- **Team** runs an 11-role dependency-aware pipeline (**Architect**, **Planner**, **Developer**, **Frontend**, **Backend**, **Database**, **Debugger**, **Tester**, **Code Reviewer**, **Security**, **Optimizer**):
  1. **Architect** inspects the project and writes an implementation plan.
  2. For complex multi-domain tasks, **Planner** decomposes subtasks with file ownership and stages execute with `MessageBus` file reservations. Simple tasks stay lean with **Senior Developer** only.
  3. **Verification & Debugger** run syntax checks and tests, replanning (`replan_after_failure`) on failures.
  4. **Code Reviewer**, **Security**, and **Optimizer** review the changes in parallel.

## v1.4.1 Highlights

- **Bug fixes from v1.4.0 audit**: Clears stale `.pyc` bytecode on `.py` rewrites (`tools.py`), excludes embedding models in `select_best_model_for_task()`, ranks symbol matches before truncation, adds binary-file guards to `/api/grep` and `/api/refactor/rename`, scopes specialist file reservations to `own_files`, attaches `affected_tests` to debugger diagnostics, adds persistent checkpoint dismissal (`POST /api/checkpoints/delete`), and blocks identifier rename on dirty tabs.
- **Deterministic benchmark harness**: `python3 -m tests.bench_v141` exercises the orchestrator with a scripted `MockLLM` and measures real repository indexing. Its model results are not live-model performance measurements.

## v1.4.0 Highlights

- **Adaptive `auto` execution routing**: `choose_execution_mode()` automatically selects `solo` for focused tasks and `team` for multi-domain tasks (`mode: "auto"` in UI, `Orchestrator`, and `/api/settings`).
- **Persistent task checkpoints & resume**: Atomic, secret-redacted checkpoints in `.agent/checkpoints/` survive interruptions and can be resumed via `GET /api/checkpoints` and `resume_task_id`.
- **Hardware-aware model selection**: `select_best_model_for_task()` / `POST /api/ollama/recommend_model` picks compact models for simple tasks and balanced models for complex tasks without assuming Intel integrated GPU acceleration.
- **Code Studio cross-file tools**: Symbol search (`GET /api/symbols`), secret-redacted project grep (`GET /api/grep`), file change history (`GET /api/history`), and preview-first safe identifier rename (`POST /api/refactor/rename`).

## v1.3.0 Highlights

- **Strict Local-only privacy**: Classifies Ollama hosts as `localhost`, `private_lan`, or `public`, and blocks **both** cloud providers and public remote Ollama endpoints across `providers.py` and **every** `/api/ollama/*` route in `server.py`.
- **Hardware-aware Ollama management**: Detects CPU, RAM, disk, NVIDIA, AMD, Apple Silicon, and Intel GPUs, explicitly separating detected hardware from confirmed inference acceleration (`gpu_confirmed_for_inference`). For 16 GB RAM + Intel integrated graphics systems, Forge recommends realistic CPU-first models (`qwen2.5-coder:3b` / `7b` Q4) rather than promising unverified GPU acceleration.
- **12 built-in Engineering Workflows** (`GET /api/workflows`) directly launching real Solo/Team orchestrator runs.
- **Code Studio upgrades**: Multi-tab syntax highlighting, Find & Replace (`Ctrl/Cmd+F`), Go to Line (`Ctrl/Cmd+G`), Safe Format (`Shift+Alt+F`, `POST /api/format`), structured syntax diagnostics with Jump-to-Line, Autosave, Unified & Side-by-Side Diff Viewer (`GET /api/diff`), and Explorer Git Status strip (`GET /api/git/status`).
- **Prompt-injection hardening**: Explicit untrusted-content boundary rules in `engine.BASE_RULES`, alongside Origin/Host CSRF guards, `x-frame-options: DENY`, secret redaction, path traversal protection, and destructive-action approval gates.

## Engineering benchmarks

Run the opt-in live-provider suite against real engineering tasks:

```bash
python3 -m tests.bench_live --provider ollama --model qwen2.5-coder:7b --allow-model-code-execution
```

It covers generation, multi-file changes, project understanding, diagnosis,
repair, test generation, failed-build recovery, team coordination, large-repo
analysis, local reliability, and checkpoint recovery. The harness reports
task/test success, first-attempt success, repairs, duration, token use, and peak
RSS as JSON; it does not install dependencies. Test scenarios require the
explicit `--allow-model-code-execution` flag because model-authored tests and
imports run with the current user's permissions; when enabled, only the
detected Python unittest command is approved in each temporary project. Cloud
providers require `--allow-cloud`. Use `--scenario` to limit cost and
`--output results.json` to save measurements. Connection URLs are not included
in output. Live-model results are not compared with v1.4.1 because the existing
baseline is mock-based. Results are only emitted when the suite is run; none
are claimed in this repository.

## Ollama Setup & Troubleshooting

1. Install Ollama from https://ollama.com/download and start `ollama serve`.
2. Open **AI Models** in Forge to verify connectivity, inspect hardware recommendations, pull/load/unload models, and toggle **Local Only** mode.
3. Optional live test against a real local Ollama daemon:
   ```bash
   FORGE_TEST_LIVE_OLLAMA=1 python3 -m unittest tests/test_ollama_live.py -v
   ```
4. If an endpoint is rejected in Local-only mode, verify `OLLAMA_HOST` / `ollama_host` points to `http://127.0.0.1:11434` (or a private LAN address) rather than a public domain.
  3. **Verify** compiles changed files and runs tests.
  4. **Debugger** repairs failures, up to the repair limit.
  5. **Reviewer**, **Security**, and **Optimizer** review the work in parallel, without editing files.
  6. A final report combines the plan, work summary, verification, and all findings.

## Tools

The agent has these tools. Each has a schema and returns plain text.

| Tool | Purpose | Approval |
|---|---|---|
| `list_files`, `glob`, `grep` | Explore files | none |
| `read_file` | Read a file with line numbers | none |
| `write_file`, `edit_file` | Create or change code | none, but an existing file must be read first and syntax must be valid |
| `delete_file` | Delete a file | always |
| `move_file` | Move or rename | yes, unless auto-approve |
| `run_command`, `run_tests` | Run commands and tests | yes, unless auto-approve; destructive commands always ask |
| `compile_code` | Syntax-check or build one file (Python, C, C++, JS, TS, Java, Rust, Go) | none |
| `install_package` | pip or npm install | yes, unless auto-approve |
| `git_status`, `git_diff`, `git_log` | Read git state | none |
| `git_commit` | Stage and commit | yes, unless auto-approve |
| `search_code`, `find_references`, `outline` | Code intelligence: concept search, references, symbols | none |
| `fetch_url` | Read documentation pages | none |
| `memory` | Save or recall project notes | none |

### Safety rules

- All paths must stay inside the project folder. Paths outside it are rejected.
- Commands, deletes, moves, installs, and commits need approval, unless auto-approve is on. Deletes and destructive commands (like `rm -rf`, `git reset --hard`, `sudo`, piping `curl` to `sh`) always need approval, even with `--yolo`.
- Command and test output capture is capped at 1 MB per stream, retaining the beginning and end of oversized output.
- On POSIX systems with `prlimit`, subprocesses inherit a per-command CPU-time cap and a 1 GiB maximum individual file size. Timeouts terminate the launched process group, including ordinary shell background jobs. Known detachment/scheduling tools, shell indirection, command wrappers, and pipelines (`nohup`, `setsid`, `tmux`, `screen`, `systemd-run`, `at`, `crontab`, `env`, `eval`, `xargs`, `find`, `parallel`, shell interpreters, and `|`) require destructive-action approval; other detachment mechanisms may escape process-group cleanup. Other platforms retain wall-clock timeout and output bounds. These controls are resource limiting, not filesystem or network isolation.
- Repository-derived context is escaped as JSON in the task message and is never interpolated into the system prompt.
- An existing file cannot be overwritten until the agent reads it.
- Changed files with invalid syntax are rejected and the agent must fix them.
- The original of every changed or deleted file is copied to `.agent/backups/` once per session.
- API-key-like strings are redacted from saved memory.
- Never put API keys in source files. Use `.env` or environment variables.

## Code intelligence

`codebase.py` builds an incremental index of the project:

- Languages: Python, C, C++, Java, JavaScript, TypeScript, Rust, Go, SQL, HTML, CSS, and more.
- Python uses `ast` for exact symbols and imports. Other languages use pattern parsers.
- Imports are resolved to local files to build a dependency graph.
- Project metadata reports detected languages, supported framework dependencies, conventional or manifest-declared entry points, indexed test files, and available manifest test scripts to agents.
- Agent prompts include dependency hubs and detected import cycles alongside the compact repository map.
- Search ranks files by keyword match against symbols, paths, and tokens (with light stemming).
- `find_references` lists definitions and uses of a symbol across files.
- The index is cached in `.agent/cache/index.json` and only changed files are re-parsed.

## Memory

Stored in the project folder under `.agent/`:

- `memory.json`: project notes, user preferences, task history, and compact conversation history.
- `settings.json`: UI settings (provider, model, mode, auto-approve, max steps). No secrets.
- `cache/index.json`: codebase index cache.
- `backups/`: copies of changed files.

The agent's history is compressed when it grows large: old tool outputs are shortened so token use stays controlled.

## Performance and usage tracking

Every task reports steps, model calls, tool calls, tool errors, input and output tokens, total latency, model time, tool time, and peak memory. Read-only tool calls in one model turn run in parallel. Repeated identical non-tool requests can use the in-memory response cache.

## Tests

```bash
python3 -m unittest discover -s tests -t .
```

The suite uses a local mock of all four model APIs (real wire formats, streaming and non-streaming) to test providers, retries, tools, safeguards, code indexing, memory, the end-to-end agent loop with self-repair, the team pipeline, the web server API, and the release and landing page files. No network or API key is needed.

## Project layout

```
agent.py         CLI entry point (task, chat, --serve, --open, --version)
version.py       Version string (kept in sync with VERSION)
orchestrator.py  Solo and team pipelines, verification, repair, reports
engine.py        Agent loop, parallel tools, streaming, context compression
providers.py     Anthropic, OpenAI, Gemini, Ollama: streaming, retries, cache
tools.py         All tools, approvals, safeguards, backups
codebase.py      Code index, symbols, imports, references, search
memory.py        Notes, preferences, task history, settings
server.py        Stdlib web server and JSON API
web/             Workspace UI (index.html, style.css, app.js)
docs/            GitHub Pages landing page and Windows download links
packaging/       PyInstaller spec and Windows launcher files
.github/         GitHub Actions: release builds and Pages deploy
tests/           Unit, integration, end-to-end tests and the mock model API
```

## Releases and Pages

- **Release workflow** (`.github/workflows/release.yml`): runs the tests on Linux, builds `Forge.exe` on Windows with PyInstaller, smoke-tests the exe, and packages the Windows downloads. Manual runs build and validate without publishing unless the `publish` input is explicitly enabled.
- **Pages workflow** (`.github/workflows/pages.yml`): publishes `docs/` to GitHub Pages. Enable Pages once in **Settings → Pages → Build and deployment → Source: GitHub Actions**. GitHub does not let the workflow token turn Pages on by itself.
- **Landing page** (`docs/index.html`): download links, feature tour, quick start, and FAQ. The primary buttons point to `releases/latest/download/Forge-Windows.exe`.

To cut a new version, update `VERSION` and `version.py`, then push to `main`. No secrets are needed: the release workflow uses the built-in `GITHUB_TOKEN`.
