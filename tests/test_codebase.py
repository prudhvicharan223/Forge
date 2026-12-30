import json
import tempfile
import unittest
from pathlib import Path

from codebase import CodeIndex


class CodeIndexTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        (self.root / "pkg").mkdir()
        (self.root / "pkg" / "__init__.py").write_text("", encoding="utf-8")
        (self.root / "pkg" / "calc.py").write_text(
            "class Calculator:\n    def add(self, a, b):\n        return a + b\n\n    def subtract(self, a, b):\n        return a - b\n",
            encoding="utf-8")
        (self.root / "pkg" / "ui.py").write_text(
            "import json\nfrom pkg.calc import Calculator\n\ndef render(total):\n    return json.dumps({'total': total})\n",
            encoding="utf-8")
        (self.root / "pkg" / "web.js").write_text(
            "import { helper } from './util.js';\n\nfunction renderPage() {\n  return helper('page');\n}\n",
            encoding="utf-8")
        (self.root / "pkg" / "util.js").write_text("export function helper(x) { return x; }\n", encoding="utf-8")
        self.index = CodeIndex(self.root)

    def tearDown(self):
        self.tmp.cleanup()

    def test_symbols_and_imports(self):
        self.index.refresh()
        entry = self.index.files["pkg/calc.py"]
        names = {s["name"] for s in entry["symbols"]}
        self.assertIn("Calculator", names)
        self.assertIn("add", names)
        self.assertIn("subtract", names)
        ui = self.index.files["pkg/ui.py"]
        self.assertIn("pkg.calc", ui["imports"])
        self.assertIn("pkg/calc.py", ui["deps"])
        self.assertIn("pkg/util.js", self.index.files["pkg/web.js"]["deps"])

    def test_incremental_refresh_sees_changes(self):
        self.index.refresh()
        self.assertNotIn("multiply", {s["name"] for s in self.index.files["pkg/calc.py"]["symbols"]})
        (self.root / "pkg" / "calc.py").write_text(
            (self.root / "pkg" / "calc.py").read_text() + "\ndef multiply(a, b):\n    return a * b\n",
            encoding="utf-8")
        self.index.invalidate()
        self.index.refresh()
        self.assertIn("multiply", {s["name"] for s in self.index.files["pkg/calc.py"]["symbols"]})
        (self.root / "pkg" / "util.js").unlink()
        self.index.invalidate()
        self.index.refresh()
        self.assertNotIn("pkg/util.js", self.index.files)

    def test_cache_file_written(self):
        self.index.refresh()
        self.assertTrue((self.root / ".agent" / "cache" / "index.json").is_file())
        again = CodeIndex(self.root)
        self.assertIn("pkg/calc.py", again.files)

    def test_references_across_files(self):
        out = self.index.find_references("Calculator")
        self.assertIn("pkg/calc.py:1 [DEF class]", out)
        self.assertIn("pkg/ui.py", out)
        out = self.index.find_references("render")
        self.assertIn("pkg/ui.py:4 [DEF def]", out)
        out = self.index.find_references("helper")
        self.assertIn("pkg/util.js:1 [DEF def]", out)
        self.assertIn("pkg/web.js", out)

    def test_search_ranks_relevant_files(self):
        results = self.index.relevant_files("subtract numbers calculator")
        self.assertEqual(results[0], "pkg/calc.py")
        results = self.index.relevant_files("render json")
        self.assertEqual(results[0], "pkg/ui.py")
        text = self.index.search_text("helper function javascript")
        self.assertIn("pkg/util.js", text)

    def test_outline_and_repo_map(self):
        repo_map = self.index.repo_map()
        self.assertIn("pkg/calc.py", repo_map)
        self.assertIn("Calculator", repo_map)
        outline = self.index.outline("pkg/calc.py")
        self.assertIn("def add", outline)
        self.assertIn("local deps", self.index.outline("pkg/ui.py"))

    def test_project_info_and_summary(self):
        info = self.index.project_info()
        self.assertEqual(info["files"], 5)
        summary = self.index.summary()
        self.assertIn("python", summary)
        self.assertIn("5 files", summary)

    def test_project_info_detects_framework_entry_point_and_tests(self):
        (self.root / "package.json").write_text(
            '{"main":"src/server.js","scripts":{"test":"jest"},'
            '"dependencies":{"next":"14.0.0","react":"18.0.0"}}',
            encoding="utf-8",
        )
        (self.root / "src").mkdir()
        (self.root / "src" / "server.js").write_text("module.exports = {};\n", encoding="utf-8")
        (self.root / "tests").mkdir()
        (self.root / "tests" / "test_app.py").write_text("def test_app(): pass\n", encoding="utf-8")

        info = self.index.project_info()

        self.assertEqual(info["type"], "node")
        self.assertEqual(info["frameworks"], ["Next.js", "React"])
        self.assertEqual(info["entry_points"], ["src/server.js"])
        self.assertEqual(info["test_files"], ["tests/test_app.py"])
        self.assertEqual(info["test_script"], "npm test --silent")

        package = json.loads((self.root / "package.json").read_text(encoding="utf-8"))
        package["main"] = "../outside.js"
        (self.root / "package.json").write_text(json.dumps(package), encoding="utf-8")
        info = self.index.project_info()
        self.assertNotIn("../outside.js", info["entry_points"])

        (self.root / "node_modules" / "hidden").mkdir(parents=True)
        (self.root / "node_modules" / "hidden" / "index.js").write_text(
            "module.exports = {};\n", encoding="utf-8"
        )
        package["main"] = "node_modules/hidden/index.js"
        (self.root / "package.json").write_text(json.dumps(package), encoding="utf-8")
        info = self.index.project_info()
        self.assertNotIn("node_modules/hidden/index.js", info["entry_points"])

    def test_project_info_detects_python_framework_from_requirements(self):
        (self.root / "requirements.txt").write_text(
            "fastapi>=0.100\nuvicorn>=0.23\n",
            encoding="utf-8",
        )

        info = self.index.project_info()

        self.assertEqual(info["type"], "python-project")
        self.assertEqual(info["frameworks"], ["FastAPI"])
        self.assertEqual(info["languages"]["python"], 3)


if __name__ == "__main__":
    unittest.main()
