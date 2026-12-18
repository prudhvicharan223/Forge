# Forge v1.0.0

The first public release of Forge: an autonomous AI coding agent that runs in your terminal and in a browser workspace. It reads your project, plans, writes code with 21 tools, runs checks, and repairs failures on its own.

## Downloads

| File | Best for | Notes |
|---|---|---|
| `Forge-Windows.exe` | Windows 10/11 (64-bit) | Single file. Python is bundled. Double-click to open the workspace. |
| `Forge-Windows.zip` | Windows | `Forge.exe`, `.env.example`, and a Windows readme in one folder. |
| `Forge-Windows-Portable.zip` | Windows with Python 3.9+ | Source files and `Start-Forge.bat`. No exe inside. |
| `SHA256SUMS.txt` | Everyone | SHA-256 checksums for the three files above. |

Direct link to the exe: https://github.com/prudhvicharan223/Android-application-/releases/latest/download/Forge-Windows.exe

No API key is included. Forge reads keys from environment variables or a `.env` file on your machine.

## Highlights

- **Workspace in the browser.** Chat with live streamed output, file explorer, editor, terminal, approval cards, and a task report.
- **Solo and Team modes.** Solo uses one Developer agent. Team adds an Architect plan, a Debugger repair loop, parallel Reviewer, Security, and Optimizer agents, and a combined report.
- **Four model providers.** Anthropic Claude, OpenAI, Google Gemini, and local models through Ollama (default `qwen2.5-coder:7b`).
- **Codebase intelligence.** Incremental index of files, symbols, imports, and dependencies, with concept search, references, and outlines.
- **Safe tools.** Paths stay inside the project. Existing files must be read before a write. Originals are backed up. Commands, deletes, moves, installs, and commits ask first.
- **Zero dependencies for source runs.** Python 3.9+ standard library only. No pip install, no Node build step.

## Quick start on Windows

1. Put `Forge.exe` in your project folder, or run it with `--cwd C:\path\to\project`.
2. Double-click `Forge.exe`. The workspace opens at `http://127.0.0.1:8765`.
3. Add a provider key to `.env`, or install Ollama and pull `qwen2.5-coder:7b`.
4. Describe the task.

## Also available for macOS and Linux

```bash
git clone https://github.com/prudhvicharan223/Android-application-.git forge
cd forge
python3 agent.py --serve --open
```

## Checks

The release build runs the 59-test suite on Linux, builds `Forge.exe` on Windows with PyInstaller, and smoke-tests the exe: `--version`, `/api/state`, the web UI, and the static app files.
