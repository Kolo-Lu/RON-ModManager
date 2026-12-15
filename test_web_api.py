#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""本地网页 API 测试：python test_web_api.py"""

import io
import json
import os
import shutil
import threading
import unittest
import urllib.error
import urllib.request
import uuid
import zipfile
from http.server import ThreadingHTTPServer
from pathlib import Path

import ron_mod_manager as rmm
import ron_mod_web as web

TEST_TMP_ROOT = Path(__file__).resolve().parent / ".testtmp"
HTML_PATH = Path(__file__).resolve().parent / "webui.html"


def make_zip_bytes(files):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for name, content in files.items():
            zf.writestr(name, content)
    return buf.getvalue()


class WebApiTests(unittest.TestCase):
    def setUp(self):
        TEST_TMP_ROOT.mkdir(parents=True, exist_ok=True)
        self.tmp = TEST_TMP_ROOT / f"web_{os.getpid()}_{uuid.uuid4().hex[:8]}"
        self.tmp.mkdir()
        self.game = self.tmp / "Ready Or Not"
        (self.game / "ReadyOrNot" / "Content" / "Paks").mkdir(parents=True)
        (self.game / "ReadyOrNot" / "Binaries" / "Win64").mkdir(parents=True)
        self.data = self.tmp / "data"
        self.manager = rmm.RonModManager(game_dir=self.game, data_dir=self.data)
        self.token = "test-token"
        self.app = web.LocalApp(self.manager, self.token, HTML_PATH.read_text(encoding="utf-8"))
        handler = type("TestHandler", (web.ApiHandler,), {"app": self.app})
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        self.port = self.server.server_address[1]
        self.base = f"http://127.0.0.1:{self.port}"
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)
        shutil.rmtree(self.tmp, ignore_errors=True)

    # ---- 请求辅助 ---------------------------------------------------------
    def request(self, method, path, body=None, token=True, host=None):
        data = None
        headers = {}
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(self.base + path, data=data, method=method, headers=headers)
        if token:
            req.add_header("X-Ronmm-Token", self.token)
        if host:
            req.add_header("Host", host)
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read().decode("utf-8"))

    def upload(self, name, zip_bytes):
        req = urllib.request.Request(
            self.base + "/api/upload?name=" + name, data=zip_bytes, method="POST"
        )
        req.add_header("X-Ronmm-Token", self.token)
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read().decode("utf-8"))

    # ---- 测试 -------------------------------------------------------------
    def test_html_and_auth(self):
        with urllib.request.urlopen(self.base + "/", timeout=10) as resp:
            self.assertEqual(resp.status, 200)
            self.assertIn("text/html", resp.headers.get("Content-Type", ""))
            self.assertIn("RON Mod Manager", resp.read().decode("utf-8"))

        status, body = self.request("GET", "/api/state", token=False)
        self.assertEqual(status, 403)
        self.assertFalse(body["ok"])

        status, body = self.request("GET", "/api/state")
        self.assertEqual(status, 200)
        self.assertEqual(body["state"]["summary"]["count"], 0)
        self.assertTrue(body["state"]["game_dir"])

    def test_upload_confirm_toggle_uninstall(self):
        zip_bytes = make_zip_bytes({"WebMod.pak": b"pak-data"})
        status, body = self.upload("WebMod.zip", zip_bytes)
        self.assertEqual(status, 200, body)
        self.assertEqual(body["plan"]["name"], "WebMod")
        plan_id = body["plan_id"]

        status, body = self.request("POST", "/api/confirm", {"plan_id": plan_id})
        self.assertEqual(status, 200, body)
        self.assertEqual(body["state"]["summary"]["count"], 1)
        mod_id = body["state"]["mods"][0]["id"]
        self.assertEqual(body["state"]["mods"][0]["source_name"], "WebMod.zip")
        target = self.game / "ReadyOrNot/Content/Paks/~mods/WebMod.pak"
        self.assertTrue(target.is_file())
        # 上传的临时压缩包已被清理
        self.assertEqual(list(self.app.uploads.iterdir()), [])

        status, body = self.request("POST", "/api/toggle", {"id": mod_id, "enabled": False})
        self.assertEqual(status, 200, body)
        self.assertFalse(target.exists())
        self.assertFalse(body["state"]["mods"][0]["enabled"])

        status, body = self.request("POST", "/api/toggle", {"id": mod_id, "enabled": True})
        self.assertEqual(status, 200, body)
        self.assertTrue(target.is_file())

        status, body = self.request("POST", "/api/uninstall", {"id": mod_id})
        self.assertEqual(status, 200, body)
        self.assertEqual(body["state"]["summary"]["count"], 0)
        self.assertFalse(target.exists())

    def test_conflict_reported(self):
        first = make_zip_bytes({"Same.pak": b"a"})
        status, body = self.upload("a.zip", first)
        self.assertEqual(status, 200, body)
        self.request("POST", "/api/confirm", {"plan_id": body["plan_id"]})

        second = make_zip_bytes({"Same.pak": b"b"})
        status, body = self.upload("b.zip", second)
        self.assertEqual(status, 409, body)
        self.assertFalse(body["ok"])
        self.assertTrue(any("Same.pak" in c for c in body["plan"]["conflicts"]))
        # 冲突的包上传文件也应被清理
        self.assertEqual(list(self.app.uploads.iterdir()), [])

    def test_empty_and_bad_uploads(self):
        status, body = self.upload(
            "notes.zip",
            make_zip_bytes({"readme.txt": b"x", "ReadyOrNot/Binaries/Win64/mod.dll": b"d"}),
        )
        self.assertEqual(status, 422, body)
        self.assertEqual(body.get("reason"), "empty")
        self.assertTrue(body["plan"]["skipped"])

        status, body = self.upload("broken.zip", b"not a zip at all")
        self.assertEqual(status, 400, body)
        self.assertFalse(body["ok"])
        self.assertEqual(list(self.app.uploads.iterdir()), [])

    def test_cancel_plan(self):
        status, body = self.upload("cancel.zip", make_zip_bytes({"Cancel.pak": b"x"}))
        self.assertEqual(status, 200, body)
        status, body2 = self.request("POST", "/api/cancel", {"plan_id": body["plan_id"]})
        self.assertEqual(status, 200, body2)
        status, body3 = self.request("POST", "/api/confirm", {"plan_id": body["plan_id"]})
        self.assertEqual(status, 400, body3)
        self.assertFalse((self.game / "ReadyOrNot/Content/Paks/~mods/Cancel.pak").exists())
        self.assertEqual(list(self.app.uploads.iterdir()), [])

    def test_set_game_validation_and_detect(self):
        status, body = self.request("POST", "/api/set-game", {"path": str(self.tmp)})
        self.assertEqual(status, 400, body)
        self.assertFalse(body["ok"])

        status, body = self.request("POST", "/api/detect", {})
        self.assertEqual(status, 200, body)
        self.assertIsInstance(body["candidates"], list)

    def test_set_all_and_unknown_route(self):
        for i in range(2):
            status, body = self.upload(f"m{i}.zip", make_zip_bytes({f"m{i}.pak": b"x"}))
            self.assertEqual(status, 200, body)
            self.request("POST", "/api/confirm", {"plan_id": body["plan_id"]})

        status, body = self.request("POST", "/api/set-all", {"enabled": False})
        self.assertEqual(status, 200, body)
        self.assertEqual(body["changed"], 2)
        self.assertEqual(body["state"]["summary"]["enabled"], 0)

        status, body = self.request("POST", "/api/nope", {})
        self.assertEqual(status, 404, body)


if __name__ == "__main__":
    unittest.main(verbosity=2)
