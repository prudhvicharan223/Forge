"""Optional live Ollama integration tests.

Skipped automatically unless FORGE_TEST_LIVE_OLLAMA=1 is set and a real local
Ollama server is running (e.g. `ollama serve`).
"""

import os
import unittest

import ollama_client


@unittest.skipUnless(
    os.environ.get("FORGE_TEST_LIVE_OLLAMA") == "1",
    "Set FORGE_TEST_LIVE_OLLAMA=1 to run live tests against a real Ollama daemon.",
)
class LiveOllamaIntegrationTests(unittest.TestCase):
    def test_live_status_and_models(self):
        st = ollama_client.status()
        self.assertTrue(st["running"], st.get("guidance") or "Ollama server is not running.")
        self.assertTrue(st["is_local"])
        models = ollama_client.list_tags()
        self.assertIsInstance(models, list)
        if models:
            info = ollama_client.show_model(models[0]["name"])
            self.assertEqual(info["name"], models[0]["name"])


if __name__ == "__main__":
    unittest.main()
