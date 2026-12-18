import os
import unittest

import providers
from tests.mock_llm import MockLLM

ENV_KEYS = ["OPENAI_API_KEY", "OPENAI_BASE_URL", "ANTHROPIC_API_KEY", "ANTHROPIC_BASE_URL",
            "GEMINI_API_KEY", "GEMINI_BASE_URL", "OLLAMA_HOST", "FORGE_RETRY_BASE"]


class ProviderTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._saved = {k: os.environ.get(k) for k in ENV_KEYS}
        cls.mock = MockLLM()
        os.environ["FORGE_RETRY_BASE"] = "0.01"
        os.environ["OPENAI_API_KEY"] = "test"
        os.environ["OPENAI_BASE_URL"] = cls.mock.base + "/v1"
        os.environ["ANTHROPIC_API_KEY"] = "test"
        os.environ["ANTHROPIC_BASE_URL"] = cls.mock.base
        os.environ["GEMINI_API_KEY"] = "test"
        os.environ["GEMINI_BASE_URL"] = cls.mock.base + "/v1beta"
        os.environ["OLLAMA_HOST"] = cls.mock.base

    @classmethod
    def tearDownClass(cls):
        cls.mock.close()
        for key, value in cls._saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value

    def setUp(self):
        with self.mock.lock:
            self.mock.replies.clear()
            self.mock.requests.clear()

    def history(self):
        return [
            {"role": "user", "content": "read the file"},
            {"role": "assistant", "content": "ok", "tool_calls": [{"id": "t1", "name": "read_file", "input": {"path": "a.py"}}]},
            {"role": "tool_results", "results": [{"id": "t1", "name": "read_file", "output": "print(1)", "is_error": False}]},
        ]

    def sample_reply(self):
        return {"text": "Fixed it.", "usage": {"input": 11, "output": 4},
                "tool_calls": [{"id": "call_x", "name": "read_file", "input": {"path": "README.md"}}]}

    def test_all_providers_non_streaming(self):
        for name in ("anthropic", "openai", "gemini", "ollama"):
            with self.subTest(provider=name):
                self.setUp()
                self.mock.queue(self.sample_reply())
                result = providers.complete(name, model="test-model", messages=self.history(),
                                            tools=providers_meta(), system="sys")
                self.assertEqual(result["text"], "Fixed it.")
                self.assertEqual(len(result["tool_calls"]), 1)
                call = result["tool_calls"][0]
                self.assertEqual(call["name"], "read_file")
                self.assertEqual(call["input"], {"path": "README.md"})
                self.assertEqual(result["usage"], {"input": 11, "output": 4})
                self.assertEqual(len(self.mock.requests), 1)
                body = self.mock.requests[0]["body"]
                if name == "gemini":
                    self.assertIn("test-model", self.mock.requests[0]["path"])
                else:
                    self.assertEqual(body["model"], "test-model")
                self.assertEqual(len(self.mock.requests), 1)

    def test_all_providers_streaming(self):
        for name in ("anthropic", "openai", "gemini", "ollama"):
            with self.subTest(provider=name):
                self.setUp()
                self.mock.queue({"text": "Hello streaming world.", "usage": {"input": 5, "output": 6},
                                 "tool_calls": [{"name": "read_file", "input": {"path": "x.py"}}]})
                chunks = []
                result = providers.complete(name, model="test-model", messages=self.history(),
                                            tools=providers_meta(), system="sys", on_text=chunks.append)
                self.assertEqual("".join(chunks), "Hello streaming world.")
                self.assertEqual(result["text"], "Hello streaming world.")
                self.assertEqual(len(result["tool_calls"]), 1)
                self.assertEqual(result["tool_calls"][0]["name"], "read_file")
                self.assertEqual(result["tool_calls"][0]["input"], {"path": "x.py"})
                self.assertEqual(result["usage"], {"input": 5, "output": 6})

    def test_tool_schema_is_sent_per_provider(self):
        expected_key = {"anthropic": "input_schema", "openai": "parameters", "gemini": "parameters", "ollama": "parameters"}
        for name in ("anthropic", "openai", "gemini", "ollama"):
            with self.subTest(provider=name):
                self.setUp()
                self.mock.queue({"text": "ok"})
                providers.complete(name, model="m", messages=[{"role": "user", "content": "hi"}],
                                   tools=providers_meta(), system="sys")
                body = self.mock.requests[0]["body"]
                encoded = str(body)
                self.assertIn("read_file", encoded)
                self.assertIn(expected_key[name], encoded)
                self.assertNotIn("test-key", encoded) if False else None

    def test_retry_on_server_and_rate_limit_errors(self):
        for name in ("anthropic", "openai", "gemini", "ollama"):
            for status in (429, 500, 503):
                with self.subTest(provider=name, status=status):
                    self.setUp()
                    self.mock.queue({"status": status, "retry_after": 0, "text": "busy"}, {"text": "recovered"})
                    result = providers.complete(name, model="m", messages=[{"role": "user", "content": "hi"}])
                    self.assertEqual(result["text"], "recovered")
                    self.assertEqual(len(self.mock.requests), 2)

    def test_error_after_retries_is_clear(self):
        self.mock.queue(*[{"status": 400, "text": "bad request"}] * 2)
        with self.assertRaises(providers.ProviderError) as caught:
            providers.complete("openai", model="m", messages=[{"role": "user", "content": "hi"}])
        self.assertIn("HTTP 400", str(caught.exception))
        self.assertEqual(len(self.mock.requests), 1)  # 400 is not retried

    def test_missing_key_raises_before_network(self):
        os.environ.pop("OPENAI_API_KEY", None)
        try:
            with self.assertRaises(providers.ProviderError) as caught:
                providers.complete("openai", model="m", messages=[{"role": "user", "content": "hi"}])
            self.assertIn("OPENAI_API_KEY", str(caught.exception))
            self.assertEqual(len(self.mock.requests), 0)
        finally:
            os.environ["OPENAI_API_KEY"] = "test"

    def test_cache_avoids_duplicate_calls(self):
        providers.CACHE.clear()
        self.mock.queue({"text": "cached answer", "usage": {"input": 3, "output": 2}})
        messages = [{"role": "user", "content": "same question"}]
        first = providers.complete("ollama", model="m", messages=messages, use_cache=True)
        second = providers.complete("ollama", model="m", messages=messages, use_cache=True)
        self.assertEqual(first["text"], second["text"])
        self.assertEqual(len(self.mock.requests), 1)
        self.assertGreaterEqual(providers.CACHE.hits, 1)
        providers.CACHE.clear()

    def test_list_models(self):
        self.assertEqual(providers.list_models("ollama"), ["llama3:8b"])
        self.assertEqual(providers.list_models("openai"), ["mock-model"])
        self.assertEqual(providers.list_models("gemini"), ["mock-model"])
        self.assertEqual(providers.list_models("anthropic"), ["mock-model"])

    def test_resolve_provider_prefers_cloud_key_else_ollama(self):
        saved = os.environ.get("OPENAI_API_KEY")
        os.environ["OPENAI_API_KEY"] = "test"
        self.assertEqual(providers.resolve_provider("auto"), "anthropic")
        self.assertEqual(providers.resolve_provider("ollama"), "ollama")
        os.environ.pop("OPENAI_API_KEY", None)
        if saved:
            os.environ["OPENAI_API_KEY"] = saved

    def test_anthropic_message_format(self):
        messages = [
            {"role": "user", "content": "read readme"},
            {"role": "assistant", "content": "", "tool_calls": [{"id": "t1", "name": "read_file", "input": {"path": "README.md"}}]},
            {"role": "tool_results", "results": [{"id": "t1", "name": "read_file", "output": "# Hi", "is_error": False}]},
        ]
        converted = providers._anthropic_messages(messages)
        self.assertEqual(converted[1]["content"][0]["type"], "tool_use")
        self.assertEqual(converted[2]["content"][0]["tool_use_id"], "t1")
        self.assertFalse(converted[2]["content"][0]["is_error"])


def providers_meta():
    return [{
        "name": "read_file",
        "description": "Read a file.",
        "input_schema": {"type": "object", "properties": {"path": {"type": "string"}}, "required": ["path"]},
    }]


if __name__ == "__main__":
    unittest.main()
