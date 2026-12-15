#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""AI 客户端单元测试：端点规范化、Chat Completions 格式、JSON 解析与错误映射。"""
import json
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import ai_client as ai


class FakeHandler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        pass

    def do_POST(self):  # noqa: N802
        length = int(self.headers.get("Content-Length") or "0")
        raw = self.rfile.read(length)
        body = json.loads(raw.decode("utf-8")) if raw else {}
        self.server.requests.append(
            {
                "path": self.path,
                "headers": dict(self.headers),
                "body": body,
            }
        )
        status, payload = self.server.responder(self.path, dict(self.headers), body)
        data = payload if isinstance(payload, bytes) else json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


class AIClientTests(unittest.TestCase):
    def setUp(self):
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), FakeHandler)
        self.server.requests = []
        self.server.responder = self._ok
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.base = f"http://127.0.0.1:{self.server.server_address[1]}"

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)

    @staticmethod
    def _ok(path, headers, body):
        return 200, {"choices": [{"message": {"content": "OK"}}]}

    def test_endpoint_normalization(self):
        self.assertEqual(
            ai.chat_endpoint("https://api.deepseek.com"),
            "https://api.deepseek.com/chat/completions",
        )
        self.assertEqual(
            ai.chat_endpoint("https://api.openai.com/v1/"),
            "https://api.openai.com/v1/chat/completions",
        )
        self.assertEqual(
            ai.chat_endpoint("https://example.test/v1/chat/completions"),
            "https://example.test/v1/chat/completions",
        )
        with self.assertRaises(ai.AIError):
            ai.chat_endpoint("ftp://example.test/v1")

    def test_chat_request_and_response(self):
        client = ai.AIClient(
            "openai", self.base + "/v1", "test-model", "secret-key", timeout=5
        )
        reply = client.chat(
            [{"role": "user", "content": "hello"}],
            temperature=0.4,
            max_tokens=32,
        )
        self.assertEqual(reply, "OK")
        req = self.server.requests[-1]
        self.assertEqual(req["path"], "/v1/chat/completions")
        self.assertEqual(req["headers"]["Authorization"], "Bearer secret-key")
        self.assertIn("RONModManager/", req["headers"]["User-Agent"])
        self.assertEqual(req["body"]["model"], "test-model")
        self.assertEqual(req["body"]["messages"][0]["content"], "hello")
        self.assertEqual(req["body"]["temperature"], 0.4)
        self.assertEqual(req["body"]["max_tokens"], 32)
        self.assertFalse(req["body"]["stream"])

        # 不带 /v1 的 base url
        client2 = ai.AIClient("deepseek", self.base, "deepseek-chat", "k2", timeout=5)
        client2.chat([{"role": "user", "content": "hi"}], temperature=None)
        self.assertEqual(self.server.requests[-1]["path"], "/chat/completions")
        self.assertNotIn("temperature", self.server.requests[-1]["body"])

    def test_requires_key_and_model(self):
        with self.assertRaises(ai.AIError) as ctx:
            ai.AIClient("openai", self.base, "m", "")
        self.assertEqual(ctx.exception.code, "no_api_key")
        with self.assertRaises(ai.AIError) as ctx:
            ai.AIClient("openai", self.base, "", "k")
        self.assertEqual(ctx.exception.code, "config")

    def test_chat_json_extracts_fenced_json(self):
        def responder(path, headers, body):
            return 200, {
                "choices": [
                    {
                        "message": {
                            "content": 'Here:\n```json\n{"items": [{"mod_id": 1, "category_zh": "玩法"}]}\n```'
                        }
                    }
                ]
            }

        self.server.responder = responder
        client = ai.AIClient("deepseek", self.base, "m", "k", timeout=5)
        data = client.chat_json([{"role": "user", "content": "classify"}])
        self.assertEqual(data["items"][0]["mod_id"], 1)

        def invalid(path, headers, body):
            return 200, {"choices": [{"message": {"content": "not json at all"}}]}

        self.server.responder = invalid
        with self.assertRaises(ai.AIError) as ctx:
            client.chat_json([{"role": "user", "content": "x"}])
        self.assertEqual(ctx.exception.code, "bad_json")

    def test_error_mapping(self):
        self.server.responder = lambda p, h, b: (
            401,
            {"error": {"message": "bad key"}},
        )
        client = ai.AIClient("openai", self.base, "m", "super-secret", timeout=5)
        with self.assertRaises(ai.AIError) as ctx:
            client.chat([{"role": "user", "content": "x"}])
        self.assertEqual(ctx.exception.code, "auth")
        self.assertEqual(ctx.exception.status, 401)
        self.assertIn("API Key 无效", str(ctx.exception))
        self.assertNotIn("super-secret", str(ctx.exception))

        self.server.responder = lambda p, h, b: (
            429,
            {"error": {"message": "slow down"}},
        )
        with self.assertRaises(ai.AIError) as ctx:
            client.chat([{"role": "user", "content": "x"}])
        self.assertEqual(ctx.exception.code, "rate_limited")

    def test_extract_json_and_split_chunks(self):
        self.assertEqual(ai.extract_json('前言 {"a": 1} 后记')["a"], 1)
        self.assertEqual(ai.extract_json("[1, 2]"), [1, 2])
        self.assertIsNone(ai.extract_json("nothing here"))
        self.assertEqual(ai.split_text_chunks("", 10), [])
        self.assertEqual(ai.split_text_chunks("short", 10), ["short"])
        text = "\n".join(f"line-{i:03d} " + "x" * 20 for i in range(100))
        chunks = ai.split_text_chunks(text, 200)
        self.assertGreater(len(chunks), 1)
        self.assertTrue(all(0 < len(c) <= 200 for c in chunks))
        self.assertIn("line-000", chunks[0])
        self.assertIn("line-099", chunks[-1])


if __name__ == "__main__":
    unittest.main(verbosity=2)
