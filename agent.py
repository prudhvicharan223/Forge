#!/usr/bin/env python3
"""Command-line coding agent.

Run a task once:
    python3 agent.py "Build a todo CLI in Python and test it"

Or chat interactively:
    python3 agent.py

Solo mode uses one agent loop. Team mode adds an Architect plan, a Debugger
repair loop, and parallel Reviewer, Security, and Optimizer agents.
Use `python3 agent.py --serve` to start the web workspace.
"""

import argparse
import json
import os
import sys
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

import providers  # noqa: E402
import version  # noqa: E402
from orchestrator import Orchestrator  # noqa: E402

FROZEN = bool(getattr(sys, "frozen", False))


def make_cli_approver(yolo, stream_out=None):
    out = stream_out or sys.stdout

    def approver(action, detail, destructive):
        if yolo and not destructive:
            return True
        if not sys.stdin.isatty():
            print("\n[denied] %s needs approval, but input is not interactive: %s" % (action, detail), file=sys.stderr)
            return False
        print("\n" + "=" * 60, file=out)
        print("%s%s" % (action, "  (DESTRUCTIVE)" if destructive else ""), file=out)
        print(detail, file=out)
        print("=" * 60, file=out)
        try:
            answer = input("Allow? [y/N] ").strip().lower()
        except (EOFError, KeyboardInterrupt):
            answer = "n"
        return answer in ("y", "yes")
    return approver


class ConsolePrinter:
    """Print orchestrator events to the terminal."""

    def __init__(self, stream=True, show_thinking=False):
        self.stream = stream
        self._streamed = False
        self._at_line_start = True
        self._current_agent = ""

    def _line(self, text=""):
        print(text, flush=True)
        self._at_line_start = True

    def __call__(self, kind, **data):
        if kind == "agent_start":
            self._line("\n== %s ==" % data.get("label", data.get("agent", "")))
            self._streamed = False
            self._current_agent = data.get("agent", "")
        elif kind == "text" and self.stream:
            delta = data.get("text", "")
            if delta:
                sys.stdout.write(delta)
                sys.stdout.flush()
                self._streamed = True
                self._at_line_start = delta.endswith("\n")
        elif kind == "message":
            text = data.get("text", "")
            if self.stream and self._streamed:
                if not self._at_line_start:
                    self._line()
            elif text:
                self._line(text)
            self._streamed = False
        elif kind == "tool_start":
            args = json.dumps(data.get("args", {}), ensure_ascii=False)
            if len(args) > 160:
                args = args[:157] + "..."
            if not self._at_line_start:
                self._line()
            self._line("[tool] %s %s" % (data.get("tool", ""), args))
            self._streamed = False
        elif kind == "tool_end":
            output = data.get("output", "") or ""
            first = output.splitlines()[0] if output else ""
            mark = "FAIL" if data.get("is_error") else "ok"
            self._line("  -> [%s] %s" % (mark, first[:200]))
        elif kind == "plan":
            self._line("\n--- Plan ---\n%s\n------------" % data.get("text", ""))
        elif kind == "phase":
            if data.get("name") == "repair":
                self._line("\n-- Repair attempt %s --" % data.get("attempt", 1))
        elif kind == "verify":
            status = "passed" if data.get("ok") else "FAILED"
            self._line("\n[verify] %s%s" % (
                status, (" (tests: %s)" % data["command"]) if data.get("command") else " (no tests run)"))
            for issue in data.get("issues", []):
                self._line("  ! " + issue.splitlines()[0][:200])
        elif kind == "error":
            self._line("\n[error] %s" % data.get("message", ""))
            self._streamed = False
        elif kind == "notice":
            self._line("\n[notice] %s" % data.get("message", ""))


def run_once(args, task):
    approver = make_cli_approver(args.yolo)
    printer = ConsolePrinter(stream=not args.no_stream)
    orch = Orchestrator(
        root=args.cwd, provider=args.provider, model=args.model, mode=args.mode,
        approver=approver, auto_approve=args.yolo, max_steps=args.max_steps,
        max_repairs=args.max_repairs, on_event=printer, max_tokens=args.max_tokens,
        stream=not args.no_stream,
    )
    report = orch.run(task)
    printer("message", text="")
    print("\n" + "=" * 60)
    if args.json:
        print(json.dumps(report, indent=2, ensure_ascii=False))
    else:
        print(report["report"])
    print("=" * 60)
    return 0 if report["status"] == "completed" else 2


def interactive(args):
    approver = make_cli_approver(args.yolo)
    printer = ConsolePrinter(stream=not args.no_stream)
    orch = Orchestrator(
        root=args.cwd, provider=args.provider, model=args.model, mode=args.mode,
        approver=approver, auto_approve=args.yolo, max_steps=args.max_steps,
        max_repairs=args.max_repairs, on_event=printer, max_tokens=args.max_tokens,
        stream=not args.no_stream,
    )
    print("Coding agent ready in %s (%s: %s, mode: %s)" % (orch.root, orch.provider, orch.model, orch.mode))
    print("Provider: auto picks a cloud key if set, else Ollama. Change with --provider or .env.")
    print("Type a task and press Enter. Type 'exit' to quit. Type '/team <task>' or '/solo <task>' to switch mode.\n")
    while True:
        try:
            line = input("you> ").strip()
        except (EOFError, KeyboardInterrupt):
            print()
            break
        if not line:
            continue
        if line.lower() in ("exit", "quit", "/exit", "/quit"):
            break
        mode = None
        if line.startswith("/team "):
            mode, line = "team", line[6:].strip()
        elif line.startswith("/solo "):
            mode, line = "solo", line[6:].strip()
        if not line:
            continue
        try:
            report = orch.run(line, mode=mode)
            print("\n[Status] %s" % report["status"])
            print(report["report"])
            print()
        except providers.ProviderError as exc:
            print("Error: %s" % exc)
        except KeyboardInterrupt:
            print("\nStopped.")
    return 0


def main():
    parser = argparse.ArgumentParser(description="Autonomous coding agent (CLI and web workspace).")
    parser.add_argument("--version", action="version", version="Forge %s" % version.__version__,
                        help="Show the Forge version and exit.")
    parser.add_argument("task", nargs="*", help="Task for the agent. Omit for an interactive chat.")
    parser.add_argument("--provider", choices=["auto", "anthropic", "openai", "gemini", "ollama"], default="auto",
                        help="Model provider. 'auto' uses a cloud key if set, else Ollama.")
    parser.add_argument("--model", default=None, help="Model name. Default depends on the provider.")
    parser.add_argument("--base-url", default=None, help="Override the provider API base URL.")
    parser.add_argument("--mode", choices=["solo", "team"], default="solo", help="solo: one agent loop. team: multi-agent pipeline.")
    parser.add_argument("--max-steps", type=int, default=25, help="Tool steps per agent task. Default 25.")
    parser.add_argument("--max-repairs", type=int, default=2, help="Automatic repair attempts after a failed check. Default 2.")
    parser.add_argument("--max-tokens", type=int, default=4096, help="Max reply tokens per model call. Default 4096.")
    parser.add_argument("--yolo", action="store_true", help="Allow commands without asking. Destructive commands still ask.")
    parser.add_argument("--no-stream", action="store_true", help="Do not stream model text.")
    parser.add_argument("--json", action="store_true", help="Print the full report as JSON.")
    parser.add_argument("--cwd", default=".", help="Project folder to work in. Default is the current folder.")
    parser.add_argument("--serve", action="store_true", help="Start the web workspace UI.")
    parser.add_argument("--open", action="store_true", help="Open the web workspace in the default browser when the server starts.")
    parser.add_argument("--host", default="127.0.0.1", help="Web server host. Default 127.0.0.1.")
    parser.add_argument("--port", type=int, default=8765, help="Web server port. Default 8765.")
    args = parser.parse_args()

    root = Path(args.cwd).resolve()
    providers.load_dotenv(root / ".env")
    exe_dir = Path(sys.executable).resolve().parent if FROZEN else SCRIPT_DIR
    if exe_dir != root:
        providers.load_dotenv(exe_dir / ".env")
    if args.base_url:
        provider = providers.resolve_provider(args.provider)
        env_name = providers.PROVIDERS[provider]["env_base"]
        os.environ[env_name] = args.base_url

    # A downloaded Forge.exe opens the workspace when it is double-clicked.
    desktop_start = FROZEN and not args.task
    if args.serve or desktop_start:
        import server
        open_in_browser = args.open or (desktop_start and not args.serve)
        return server.serve(root, args.host, args.port, open_browser=open_in_browser)

    try:
        task = " ".join(args.task).strip()
        if task:
            return run_once(args, task)
        return interactive(args)
    except providers.ProviderError as exc:
        print("Error: %s" % exc, file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("\nStopped.", file=sys.stderr)
        return 130


if __name__ == "__main__":
    sys.exit(main())
