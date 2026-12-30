import re
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import engine
import server
import tools
import version

ROOT = Path(__file__).resolve().parent.parent


class PackagingTests(unittest.TestCase):
    def test_version_is_consistent(self):
        self.assertEqual((ROOT / "VERSION").read_text(encoding="utf-8").strip(), version.__version__)
        self.assertRegex(version.__version__, r"^\d+\.\d+\.\d+$")

    def test_frozen_web_dir_uses_bundle_folder(self):
        with tempfile.TemporaryDirectory() as tmp:
            web = Path(tmp) / "web"
            web.mkdir()
            with mock.patch.object(sys, "_MEIPASS", tmp, create=True):
                self.assertEqual(server.web_dir(), web)
        self.assertEqual(server.web_dir(), ROOT / "web")

    def test_python_command_for_source_runs(self):
        self.assertEqual(tools.python_command(), sys.executable)

    def test_engine_works_without_resource_module(self):
        # Windows has no resource module. The engine must import and report memory.
        self.assertGreaterEqual(engine.max_rss_mb(), 0.0)
        with mock.patch.object(engine, "resource", None), mock.patch.object(engine.sys, "platform", "unknown"):
            self.assertEqual(engine.max_rss_mb(), 0.0)

    def test_release_workflow_builds_windows_downloads(self):
        release = (ROOT / ".github/workflows/release.yml").read_text(encoding="utf-8")
        self.assertIn("packaging/Forge.spec", release)
        self.assertIn("Forge-Windows.exe", release)
        self.assertIn("Forge-Windows.zip", release)
        self.assertIn("Forge-Windows-Portable.zip", release)
        self.assertIn("gh release create", release)
        self.assertIn("run: python -m unittest discover -s tests -t . -v", release)

    def test_pages_workflow_and_landing_page_links(self):
        pages = (ROOT / ".github/workflows/pages.yml").read_text(encoding="utf-8")
        self.assertIn("actions/deploy-pages", pages)
        self.assertIn("path: docs", pages)
        self.assertIn("name: forge-pages-${{ github.run_id }}-${{ github.run_attempt }}", pages)
        self.assertIn("artifact_name: forge-pages-${{ github.run_id }}-${{ github.run_attempt }}", pages)
        html = (ROOT / "docs/index.html").read_text(encoding="utf-8")
        self.assertIn("releases/latest/download/Forge-Windows.exe", html)
        self.assertIn("releases/latest/download/Forge-Windows.zip", html)
        self.assertIn("ui-screenshot.png", html)
        self.assertTrue((ROOT / "docs/ui-screenshot.png").is_file())
        self.assertTrue((ROOT / "docs/style.css").is_file())
        self.assertTrue((ROOT / "docs/site.js").is_file())
        # Every local anchor target must exist as an id in the page.
        ids = set(re.findall(r'id="([^"]+)"', html))
        for target in re.findall(r'href="#([^"]+)"', html):
            self.assertIn(target, ids)


if __name__ == "__main__":
    unittest.main()
