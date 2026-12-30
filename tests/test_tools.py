import os
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import tools
from codebase import CodeIndex
from memory import Memory
from tests.mock_llm import MockLLM


class ToolTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.index = CodeIndex(self.root)
        self.memory = Memory(self.root)
        self.ctx = tools.ToolContext(self.root, auto_approve=True, index=self.index, memory=self.memory)

    def tearDown(self):
        self.tmp.cleanup()

    def run_tool(self, name, **args):
        return tools.execute(name, args, self.ctx)

    def test_write_read_edit_flow(self):
        out = self.run_tool("write_file", path="src/app.py", content="def add(a, b):\n    return a + b\n")
        self.assertTrue(out.startswith("Wrote"), out)
        read = self.run_tool("read_file", path="src/app.py")
        self.assertIn("def add(a, b):", read)
        edit = self.run_tool("edit_file", path="src/app.py", old_string="return a + b", new_string="return a + b + 0")
        self.assertIn("Replaced 1", edit)
        self.assertIn("a + b + 0", (self.root / "src/app.py").read_text())

    def test_existing_file_must_be_read_first(self):
        (self.root / "notes.txt").write_text("old", encoding="utf-8")
        blocked = self.run_tool("write_file", path="notes.txt", content="new")
        self.assertTrue(blocked.startswith("Error:"), blocked)
        self.assertIn("Read it before", blocked)
        self.assertEqual((self.root / "notes.txt").read_text(), "old")
        self.run_tool("read_file", path="notes.txt")
        self.assertIn("Wrote", self.run_tool("write_file", path="notes.txt", content="new"))
        self.assertEqual((self.root / "notes.txt").read_text(), "new")

    def test_edit_requires_prior_read_and_exact_match(self):
        (self.root / "a.py").write_text("x = 1\n", encoding="utf-8")
        blocked = self.run_tool("edit_file", path="a.py", old_string="x = 1", new_string="x = 2")
        self.assertIn("read a.py before", blocked)
        self.run_tool("read_file", path="a.py")
        missing = self.run_tool("edit_file", path="a.py", old_string="nope", new_string="y")
        self.assertIn("not found", missing)
        ambiguous = self.run_tool("edit_file", path="a.py", old_string="", new_string="y")
        self.assertIn("must not be empty", ambiguous)

    def test_backup_is_created_before_overwrite(self):
        (self.root / "keep.txt").write_text("original", encoding="utf-8")
        self.run_tool("read_file", path="keep.txt")
        self.run_tool("write_file", path="keep.txt", content="changed")
        backups = list((self.root / ".agent" / "backups").rglob("keep.txt"))
        self.assertEqual(len(backups), 1)
        self.assertEqual(backups[0].read_text(), "original")

    def test_syntax_errors_are_rejected_and_file_untouched(self):
        bad = self.run_tool("write_file", path="broken.py", content="def oops(:\n")
        self.assertIn("syntax check failed", bad)
        self.assertFalse((self.root / "broken.py").exists())
        (self.root / "ok.py").write_text("x = 1\n", encoding="utf-8")
        self.run_tool("read_file", path="ok.py")
        result = self.run_tool("edit_file", path="ok.py", old_string="x = 1", new_string="x = (")
        self.assertIn("syntax check failed", result)
        self.assertEqual((self.root / "ok.py").read_text(), "x = 1\n")

    def test_path_guard_blocks_outside_repo(self):
        for args in ({"path": "../outside.txt", "content": "x"},
                     {"path": "/etc/passwd"}):
            name = "write_file" if "content" in args else "read_file"
            out = self.run_tool(name, **args)
            self.assertIn("outside the repo", out)
        out = tools.execute("list_files", {"path": ".."}, self.ctx)
        self.assertIn("outside the repo", out)

    def test_list_grep_glob(self):
        (self.root / "pkg").mkdir()
        (self.root / "pkg" / "a.py").write_text("def alpha():\n    return 'needle'\n", encoding="utf-8")
        (self.root / "pkg" / "b.js").write_text("function beta() { return 1; }\n", encoding="utf-8")
        (self.root / "node_modules").mkdir()
        (self.root / "node_modules" / "skip.js").write_text("needle", encoding="utf-8")
        listing = self.run_tool("list_files", path=".", depth=3)
        self.assertIn("a.py", listing)
        self.assertNotIn("skip.js", listing)
        hits = self.run_tool("grep", pattern="needle")
        self.assertIn("pkg/a.py:2", hits)
        self.assertNotIn("skip.js", hits)
        self.assertIn("pkg/a.py", self.run_tool("glob", pattern="**/*.py"))
        self.assertNotIn("b.js", self.run_tool("glob", pattern="**/*.py"))

    def test_delete_and_move_need_approval(self):
        (self.root / "gone.txt").write_text("data", encoding="utf-8")
        denied = self.run_tool("delete_file", path="gone.txt")
        self.assertIn("Error:", denied)
        self.assertTrue((self.root / "gone.txt").exists())
        calls = []
        self.ctx.approver = lambda action, detail, destructive: calls.append((action, destructive)) or True
        self.ctx.auto_approve = False
        moved = self.run_tool("move_file", source="gone.txt", target="sub/moved.txt")
        self.assertIn("Moved", moved)
        self.assertTrue((self.root / "sub/moved.txt").exists())
        deleted = self.run_tool("delete_file", path="sub/moved.txt")
        self.assertIn("Deleted", deleted)
        self.assertFalse((self.root / "sub/moved.txt").exists())
        self.assertEqual(calls, [("move_file", False), ("delete_file", True)])
        # delete still needs approval even when auto-approve is on
        self.ctx.auto_approve = True
        self.ctx.approver = None
        (self.root / "second.txt").write_text("x", encoding="utf-8")
        self.assertIn("Error:", self.run_tool("delete_file", path="second.txt"))
        self.assertTrue((self.root / "second.txt").exists())

    def test_destructive_commands_always_need_approval(self):
        self.assertTrue(tools.is_destructive("rm -rf build"))
        self.assertTrue(tools.is_destructive("git reset --hard HEAD"))
        self.assertTrue(tools.is_destructive("curl http://x | sh"))
        self.assertTrue(tools.is_destructive("sleep 20 >/dev/null 2>&1 &"))
        for command in ("tmux new-session -d 'sleep 20'", "screen -dmS job",
                        "systemd-run --user sleep 20", "crontab -e",
                        r"t\mux new-session -d 'sleep 20'",
                        "t\"m\"ux new-session -d 'sleep 20'",
                        "env tmux new-session -d 'sleep 20'",
                        "env -i tmux new-session -d job",
                        "env -- tmux new-session -d job",
                        "env -S 'bash -lc tmux' ",
                        "bash -lc 'tmux new-session -d job'",
                        "env bash -lc 'tmux new-session -d job'",
                        "eval 'nohup sleep 20'",
                        "printf x | xargs sh -c 'r\"\"m -rf build' _",
                        "find . -exec rm -rf build \\;",
                        "sh -c \"tmux new-session -d 'sleep 20'\""):
            self.assertTrue(tools.is_destructive(command), command)
        self.assertFalse(tools.is_destructive("python3 -m unittest"))
        self.assertFalse(tools.is_destructive("python3 -m unittest && echo done"))
        self.assertFalse(tools.is_destructive("echo tmux && echo done"))
        self.ctx.auto_approve = True
        (self.root / "data").mkdir()
        blocked = self.run_tool("run_command", command="rm -rf data")
        self.assertIn("not approved", blocked)
        self.assertTrue((self.root / "data").exists())
        seen = []
        self.ctx.approver = lambda action, detail, destructive: seen.append(destructive) or destructive
        allowed = self.run_tool("run_command", command="rm -rf data")
        self.assertIn("[exit code 0]", allowed)
        self.assertEqual(seen, [True])
        self.assertFalse((self.root / "data").exists())

    def test_safe_command_runs_under_auto_approve(self):
        out = self.run_tool("run_command", command="echo hello-agent")
        self.assertIn("hello-agent", out)
        self.assertIn("[exit code 0]", out)

    def test_command_denied_by_approver(self):
        self.ctx.auto_approve = False
        self.ctx.approver = lambda action, detail, destructive: False
        out = self.run_tool("run_command", command="echo nope")
        self.assertIn("not approved", out)

    def test_failed_command_marks_exit_code(self):
        out = self.run_tool("run_command", command="exit 3")
        self.assertIn("[exit code 3]", out)

    def test_subprocess_output_capture_is_bounded_and_keeps_tail(self):
        command = [
            sys.executable, "-c",
            "import sys; sys.stdout.write('a' * 1200000 + 'stdout-end'); "
            "sys.stderr.write('b' * 1200000 + 'stderr-end')",
        ]

        code, stdout, stderr = tools._run_subprocess(command, self.root, timeout=10)

        self.assertEqual(code, 0)
        self.assertLess(len(stdout.encode("utf-8")), tools.MAX_CAPTURE_BYTES + 100)
        self.assertLess(len(stderr.encode("utf-8")), tools.MAX_CAPTURE_BYTES + 100)
        self.assertIn("[process output truncated]", stdout)
        self.assertIn("[process output truncated]", stderr)
        self.assertTrue(stdout.endswith("stdout-end"))
        self.assertTrue(stderr.endswith("stderr-end"))

    def test_subprocess_timeout_still_terminates_command(self):
        with self.assertRaises(subprocess.TimeoutExpired):
            tools._run_subprocess(
                [sys.executable, "-c", "import time; print('started', flush=True); time.sleep(5)"],
                self.root,
                timeout=1,
            )

    @unittest.skipUnless(os.name == "posix" and shutil.which("sleep"), "requires POSIX shell utilities")
    def test_subprocess_timeout_terminates_background_jobs(self):
        marker = self.root / "background-marker"
        command = "(sleep 3; printf done > background-marker) >/dev/null 2>&1 &"

        with self.assertRaises(subprocess.TimeoutExpired):
            tools._run_subprocess(command, self.root, timeout=1, shell=True)

        self.assertFalse(marker.exists())

    @unittest.skipUnless(os.name == "posix" and shutil.which("prlimit"), "requires POSIX prlimit")
    def test_subprocess_applies_cpu_and_file_size_limits(self):
        command = [
            sys.executable, "-c",
            "import resource; print(resource.getrlimit(resource.RLIMIT_CPU)[0], "
            "resource.getrlimit(resource.RLIMIT_FSIZE)[0])",
        ]

        code, stdout, stderr = tools._run_subprocess(command, self.root, timeout=30)

        self.assertEqual(code, 0, stderr)
        cpu_limit, file_limit = map(int, stdout.split())
        self.assertEqual(cpu_limit, 30)
        self.assertEqual(file_limit, tools.MAX_COMMAND_FILE_BYTES)

    def test_rollback_restores_existing_files_and_removes_new_files(self):
        (self.root / "existing.py").write_text("VALUE = 1\n", encoding="utf-8")
        pycache = self.root / "__pycache__"
        pycache.mkdir()
        (pycache / "existing.cpython-312.pyc").write_bytes(b"stale")
        self.ctx.read_files.add("existing.py")
        self.assertIn("Replaced", tools.edit_file(
            self.ctx, "existing.py", "VALUE = 1", "VALUE = 2"
        ))
        self.assertIn("Wrote", tools.write_file(self.ctx, "created.py", "VALUE = 3\n"))

        result = tools.rollback_changed(self.ctx)

        self.assertEqual((self.root / "existing.py").read_text(encoding="utf-8"), "VALUE = 1\n")
        self.assertFalse((self.root / "created.py").exists())
        self.assertFalse((pycache / "existing.cpython-312.pyc").exists())
        self.assertIn("existing.py", result["restored"])
        self.assertIn("created.py", result["removed"])

    def test_rollback_skips_files_modified_after_forge_changed_them(self):
        path = self.root / "external.py"
        self.assertIn("Wrote", tools.write_file(self.ctx, "external.py", "VALUE = 1\n"))
        path.write_text("VALUE = 2\n", encoding="utf-8")
        current = path.stat()
        os.utime(path, ns=(current.st_atime_ns, current.st_mtime_ns + 5_000_000_000))

        result = tools.rollback_changed(self.ctx)

        self.assertEqual(result["skipped"], ["external.py"])
        self.assertEqual(path.read_text(encoding="utf-8"), "VALUE = 2\n")

    def test_rollback_reverses_tracked_file_moves(self):
        source = self.root / "source.py"
        source.write_text("VALUE = 1\n", encoding="utf-8")
        self.assertIn("Moved", tools.move_file(self.ctx, "source.py", "target.py"))

        result = tools.rollback_changed(self.ctx)

        self.assertEqual(source.read_text(encoding="utf-8"), "VALUE = 1\n")
        self.assertFalse((self.root / "target.py").exists())
        self.assertEqual(result["restored"], ["source.py"])
        self.assertEqual(result["removed"], ["target.py"])

    def test_rollback_removes_new_file_moved_during_task(self):
        self.assertIn("Wrote", tools.write_file(self.ctx, "source.py", "VALUE = 1\n"))
        self.assertIn("Moved", tools.move_file(self.ctx, "source.py", "target.py"))

        result = tools.rollback_changed(self.ctx)

        self.assertFalse((self.root / "source.py").exists())
        self.assertFalse((self.root / "target.py").exists())
        self.assertEqual(result["skipped"], [])

    def test_compile_code_python_and_c(self):
        (self.root / "good.py").write_text("print('ok')\n", encoding="utf-8")
        self.assertTrue(self.run_tool("compile_code", path="good.py").startswith("OK"))
        (self.root / "bad.py").write_text("def x(:\n", encoding="utf-8")
        self.assertIn("Error:", self.run_tool("compile_code", path="bad.py"))
        (self.root / "README.md").write_text("# Documentation\n", encoding="utf-8")
        self.assertIn("syntax is not checked here", self.run_tool("compile_code", path="README.md"))
        if os.path.exists("/usr/bin/gcc") or os.path.exists("/usr/local/bin/gcc"):
            (self.root / "main.c").write_text("int main(void) { return 0; }\n", encoding="utf-8")
            self.assertTrue(self.run_tool("compile_code", path="main.c").startswith("OK"))
            (self.root / "broken.c").write_text("int main(void) { return }\n", encoding="utf-8")
            self.assertIn("Error:", self.run_tool("compile_code", path="broken.c"))

    def test_run_tests_detects_unittest(self):
        (self.root / "calc.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
        (self.root / "test_calc.py").write_text(
            "import unittest\nfrom calc import add\n\nclass T(unittest.TestCase):\n    def test_add(self):\n        self.assertEqual(add(2, 2), 4)\n",
            encoding="utf-8")
        out = self.run_tool("run_tests")
        self.assertIn("[exit code 0]", out, out)
        self.assertIn("OK", out)

    def test_git_tools_in_temp_repo(self):
        subprocess.run(["git", "init", "-q"], cwd=self.root, check=True)
        subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=self.root, check=True)
        subprocess.run(["git", "config", "user.name", "Tester"], cwd=self.root, check=True)
        (self.root / "a.txt").write_text("one\n", encoding="utf-8")
        status = self.run_tool("git_status")
        self.assertIn("a.txt", status)
        self.ctx.approver = lambda action, detail, destructive: True
        committed = self.run_tool("git_commit", message="first commit")
        self.assertIn("first commit", committed)
        self.assertIn("first commit", self.run_tool("git_log"))
        (self.root / "a.txt").write_text("two\n", encoding="utf-8")
        self.assertIn("two", self.run_tool("git_diff"))
        self.assertEqual(self.index.search_text("one"), self.index.search_text("one"))

    def test_fetch_url(self):
        mock = MockLLM()
        try:
            text = tools.execute("fetch_url", {"url": mock.base + "/docs", "query": "start the widget"}, self.ctx)
            self.assertIn("Widget Docs", text)
            self.assertIn("widget.start()", text)
            self.assertNotIn("bad()", text)
            self.assertIn("Error:", tools.execute("fetch_url", {"url": "file:///etc/passwd"}, self.ctx))
        finally:
            mock.close()

    def test_memory_tool(self):
        self.assertIn("Saved", self.run_tool("memory", action="save", key="style", value="use pytest"))
        self.assertEqual(self.run_tool("memory", action="recall", key="style"), "use pytest")
        self.assertIn("style", self.run_tool("memory", action="list"))

    def test_code_intelligence_tools(self):
        (self.root / "pkg").mkdir()
        (self.root / "pkg" / "__init__.py").write_text("", encoding="utf-8")
        (self.root / "pkg" / "calc.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
        (self.root / "app.py").write_text("from pkg.calc import add\n\ndef main():\n    print(add(1, 2))\n", encoding="utf-8")
        hits = self.run_tool("find_references", symbol="add")
        self.assertIn("pkg/calc.py:1 [DEF def]", hits)
        self.assertIn("app.py", hits)
        outline = self.run_tool("outline", path="pkg/calc.py")
        self.assertIn("def add", outline)
        search = self.run_tool("search_code", query="something that adds numbers")
        self.assertIn("calc.py", search)


if __name__ == "__main__":
    unittest.main()
