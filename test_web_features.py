#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""新网页接口测试：N 网检索/安装、密钥设置、兼容性、启动实测（全部使用假 N 网/假游戏）。"""

import base64
import copy
import hashlib
import io
import json
import os
import shutil
import threading
import time
import unittest
import urllib.error
import urllib.request
import uuid
import zipfile
from http.server import ThreadingHTTPServer
from pathlib import Path

import ron_compat as compat
import ron_mod_manager as rmm
import ron_mod_web as web
from ron_compat import GameBuild

TEST_TMP_ROOT = Path(__file__).resolve().parent / ".testtmp"
HTML_PATH = Path(__file__).resolve().parent / "webui.html"

GAME_TS = 1797265304
BUILD_ID = "27084019"


def make_zip_bytes(files):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for name, content in files.items():
            zf.writestr(name, content)
    return buf.getvalue()


ZIP_BYTES = make_zip_bytes({"Fake.pak": b"pak"})
PNG_BYTES = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8/5+hHgAHggJ/PWf1sQAAAABJRU5ErkJggg=="
)


class FakeNexus:
    def __init__(self):
        self.zip_bytes = ZIP_BYTES
        self.calls: list[dict] = []
        self.refresh_calls = 0
        self.last_search: dict = {}
        self.last_facets: dict = {}
        self.detail = {
            "mod_id": 3160,
            "name": "Fake Mod",
            "author": "Tester",
            "version": "1.0",
            "category": "Gameplay",
            "category_label": "玩法",
            "summary": "A fake mod for UI tests.",
            "description_text": "Long description",
            "created_at": "2024-01-01T00:00:00Z",
            "updated_at": "2026-12-14T00:00:00Z",
            "updated_ts": 1797206400,
            "downloads": 123,
            "endorsements": 45,
            "adult_content": False,
            "status": "published",
            "thumbnail": "",
            "url": "https://www.nexusmods.com/readyornot/mods/3160",
            "files": [
                {
                    "file_id": 9604,
                    "name": "Fake file",
                    "version": "1.0",
                    "category": "MAIN",
                    "category_label": "主文件",
                    "category_id": 1,
                    "size": 123,
                    "uploaded_at": 1797200000,
                    "description": "",
                    "uri": "FakeMod.zip",
                    "primary": True,
                    "manager": False,
                    "scanned": 3,
                }
            ],
            "latest_file_ts": 1797200000,
            "primary_file": None,
        }
        self.detail["primary_file"] = self.detail["files"][0]

    def options(self):
        return {
            "categories": [
                {"value": "Gameplay", "label": "玩法", "label_en": "Gameplay"}
            ],
            "sorts": [
                {"value": "createdAt", "label": "发布日期", "label_en": "Date Published"},
                {"value": "relevance", "label": "相关度", "label_en": "Relevance"},
            ],
            "languages": [
                {"value": "English", "label": "英语", "label_en": "English"},
            ],
            "file_categories": {"MAIN": "主文件"},
            "version": "test",
        }

    def search(
        self,
        query="",
        *,
        sort="createdAt",
        category="",
        categories=None,
        languages=None,
        chinese_only=False,
        page=0,
        page_size=20,
        seed=None,
    ):
        self.last_search = {
            "query": query,
            "sort": sort,
            "category": category,
            "categories": categories,
            "languages": languages,
            "chinese_only": chinese_only,
            "page": page,
            "page_size": page_size,
            "seed": seed,
        }
        return {
            "items": [
                {
                    "mod_id": 3160,
                    "name": "Fake Mod",
                    "author": "Tester",
                    "version": "1.0",
                    "category": "Gameplay",
                    "category_label": "玩法",
                    "summary": "A fake mod for UI tests.",
                    "updated_at": "2026-12-14T00:00:00Z",
                    "updated_ts": 1797206400,
                    "created_at": "2024-01-01T00:00:00Z",
                    "downloads": 123,
                    "endorsements": 45,
                    "adult_content": False,
                    "status": "published",
                    "thumbnail": "",
                    "url": "https://www.nexusmods.com/readyornot/mods/3160",
                }
            ],
            "total": 1,
            "page": page,
            "page_size": page_size,
            "query": query,
        }

    def filter_facets(self, query="", *, chinese_only=False):
        self.last_facets = {"query": query, "chinese_only": chinese_only}
        return {
            "categories": [{"value": "Gameplay", "count": 1}],
            "languages": [{"value": "English", "count": 1}],
        }

    def mod_detail(self, mod_id, *, refresh=False):
        if refresh:
            self.refresh_calls += 1
        return copy.deepcopy(self.detail)

    def validate_key(self):
        return {"user_id": 1, "name": "Tester", "is_premium": False, "is_supporter": False}

    def get_download_link(self, mod_id, file_id, *, key=None, expires=None):
        self.calls.append(
            {"mod_id": mod_id, "file_id": file_id, "key": key, "expires": expires}
        )
        return {"url": "http://example.invalid/fake.zip", "name": "fake", "short_name": "fake"}

    def download_file(self, url, dest, timeout=None):
        dest = Path(dest)
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(self.zip_bytes)
        return len(self.zip_bytes)


class FakeBootOps:
    def __init__(self, build):
        self.build = build
        self.running = False
        self.launches = 0

    def is_running(self):
        return self.running

    def launch(self):
        self.launches += 1
        self.running = True
        return "steam://rungameid/1144200"

    def crash_folders_since(self, since_ts):
        return []

    def log_errors(self):
        return []


class FakeAI:
    def __init__(self):
        self.chat_replies = []
        self.json_replies = []
        self.chat_calls = []
        self.json_calls = []

    def chat(self, messages, **kwargs):
        self.chat_calls.append(messages)
        if self.chat_replies:
            return self.chat_replies.pop(0)
        return "OK"

    def chat_json(self, messages, **kwargs):
        self.json_calls.append(messages)
        if not self.json_replies:
            raise AssertionError("FakeAI: no scripted chat_json reply")
        return copy.deepcopy(self.json_replies.pop(0))


class WebFeatureTests(unittest.TestCase):
    def setUp(self):
        self.env_backup = os.environ.pop("NEXUS_API_KEY", None)
        TEST_TMP_ROOT.mkdir(parents=True, exist_ok=True)
        self.tmp = TEST_TMP_ROOT / f"web2_{os.getpid()}_{uuid.uuid4().hex[:8]}"
        self.tmp.mkdir()
        self.lib = self.tmp / "SteamLibrary"
        self.game = self.lib / "steamapps" / "common" / "Ready Or Not"
        (self.game / "ReadyOrNot" / "Content" / "Paks").mkdir(parents=True)
        (self.game / "ReadyOrNot" / "Binaries" / "Win64").mkdir(parents=True)
        manifest = self.lib / "steamapps" / "appmanifest_1144200.acf"
        manifest.write_text(
            '"AppState"\n{\n'
            '\t"appid"\t\t"1144200"\n'
            f'\t"buildid"\t\t"{BUILD_ID}"\n'
            f'\t"LastUpdated"\t\t"{GAME_TS}"\n'
            '\t"installdir"\t\t"Ready Or Not"\n',
            encoding="utf-8",
        )
        self.data = self.tmp / "data"
        self.manager = rmm.RonModManager(game_dir=self.game, data_dir=self.data)
        self.build = GameBuild(str(self.game), BUILD_ID, GAME_TS, "steam")
        self.ops = FakeBootOps(self.build)
        self.nexus = FakeNexus()
        self.ai = FakeAI()
        self.official_calls = 0
        self.official_attempts = []
        latest_ts = GAME_TS - 5 * 86400
        older_ts = GAME_TS - 40 * 86400
        self.official_data = {
            "version": "1.6.1",
            "title": "RoN v1.6 'The Fifth Gate' Release Changelog (v1.6.1)",
            "codename": "The Fifth Gate",
            "release_ts": latest_ts,
            "url": "https://steamcommunity.com/games/1144200/announcements/detail/1851095567574906",
            "source": "Steam 官方公告",
            "fetched_at": int(time.time()),
            "versions": [
                {
                    "version": "1.6.1",
                    "title": "RoN v1.6 'The Fifth Gate' Release Changelog (v1.6.1)",
                    "codename": "The Fifth Gate",
                    "release_ts": latest_ts,
                    "url": "https://steamcommunity.com/games/1144200/announcements/detail/1851095567574906",
                    "gid": "1851095567574906",
                    "source": "Steam 官方公告",
                },
                {
                    "version": "1.5.0",
                    "title": "Ready or Not v1.5.0 Changelog",
                    "codename": "",
                    "release_ts": older_ts,
                    "url": "https://example.invalid/old",
                    "gid": "test-old",
                    "source": "Steam 官方公告",
                },
            ],
        }

        def fake_official(attempts=None):
            self.official_calls += 1
            self.official_attempts.append(attempts)
            return copy.deepcopy(self.official_data)

        self.token = "test-token"
        self.app = web.LocalApp(
            self.manager,
            self.token,
            HTML_PATH.read_text(encoding="utf-8"),
            nexus_client=self.nexus,
            boot_ops_factory=lambda: self.ops,
            ai_client_factory=lambda: self.ai,
            official_fetcher=fake_official,
        )
        handler = type("TestHandler", (web.ApiHandler,), {"app": self.app})
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        self.port = self.server.server_address[1]
        self.base = f"http://127.0.0.1:{self.port}"
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.app.on_exit()
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)
        shutil.rmtree(self.tmp, ignore_errors=True)
        if self.env_backup is not None:
            os.environ["NEXUS_API_KEY"] = self.env_backup

    # ---- 请求辅助 ---------------------------------------------------------
    def request(self, method, path, body=None):
        data = None
        headers = {"X-Ronmm-Token": self.token}
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(self.base + path, data=data, method=method, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read().decode("utf-8"))

    def raw_post(self, path, data):
        req = urllib.request.Request(
            self.base + path,
            data=data,
            method="POST",
            headers={"X-Ronmm-Token": self.token, "Content-Type": "application/octet-stream"},
        )
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read().decode("utf-8"))

    def install_mod(self, name="Fake Mod", files=None):
        archive = self.tmp / f"{name}.zip"
        with zipfile.ZipFile(archive, "w") as zf:
            for rel, content in (files or {"A.pak": b"a"}).items():
                zf.writestr(rel, content)
        return self.manager.install(self.manager.plan_install(archive, name=name))

    # ---- 测试 -------------------------------------------------------------
    def test_nexus_search_and_detail(self):
        status, body = self.request("POST", "/api/nexus/search", {"query": "tactical", "sort": "relevance"})
        self.assertEqual(status, 200, body)
        self.assertEqual(body["result"]["total"], 1)
        self.assertEqual(body["game"]["build_id"], BUILD_ID)
        item = body["result"]["items"][0]
        self.assertEqual(item["name"], "Fake Mod")
        self.assertEqual(body["result"]["category_counts"], [{"value": "Gameplay", "count": 1}])
        self.assertEqual(body["result"]["language_counts"], [{"value": "English", "count": 1}])
        self.assertIn("page_relation", item)
        # 假模组页面更新时间 2026-12-14 早于游戏构建 2026-12-15
        self.assertEqual(item["page_relation"]["state"], "old")

        status, body = self.request("POST", "/api/nexus/detail", {"mod_id": 3160})
        self.assertEqual(status, 200, body)
        self.assertEqual(body["detail"]["name"], "Fake Mod")
        self.assertEqual(body["timing"]["status"], "test")

        status, body = self.request("POST", "/api/nexus/options", {})
        self.assertEqual(status, 200, body)
        self.assertIn("categories", body["options"])
        self.assertIn("languages", body["options"])

    def test_nexus_language_and_chinese_filters(self):
        status, body = self.request(
            "POST",
            "/api/nexus/search",
            {
                "query": "tactical",
                "sort": "relevance",
                "categories": ["Gameplay"],
                "languages": ["English", "Simplified Chinese"],
                "chinese_only": True,
            },
        )
        self.assertEqual(status, 200, body)
        self.assertEqual(self.nexus.last_search["languages"], ["English", "Simplified Chinese"])
        self.assertTrue(self.nexus.last_search["chinese_only"])
        self.assertEqual(self.nexus.last_search["categories"], ["Gameplay"])
        self.assertTrue(self.nexus.last_facets["chinese_only"])
        self.assertEqual(self.nexus.last_facets["query"], "tactical")
        self.assertIn("language_counts", body["result"])

    def test_api_key_settings_masked(self):
        raw_key = "super-secret-nexus-key-1234"
        status, body = self.request("POST", "/api/settings/api-key", {"api_key": raw_key})
        self.assertEqual(status, 200, body)
        self.assertTrue(body["settings"]["api_key_set"])
        self.assertEqual(body["settings"]["api_key_source"], "file")
        self.assertTrue(body["settings"]["api_key_hint"].endswith("1234"))
        self.assertNotIn(raw_key, json.dumps(body, ensure_ascii=False))

        status, body = self.request("POST", "/api/settings", {})
        self.assertEqual(status, 200, body)
        self.assertNotIn(raw_key, json.dumps(body, ensure_ascii=False))
        self.assertTrue(body["settings"]["api_key_set"])
        self.assertIsNone(body["settings"]["account"])

        status, body = self.request("POST", "/api/settings/validate-key", {})
        self.assertEqual(status, 200, body)
        self.assertEqual(body["settings"]["account"]["name"], "Tester")
        self.assertFalse(body["settings"]["account"]["is_premium"])

        # 清除 key
        status, body = self.request("POST", "/api/settings/api-key", {"api_key": ""})
        self.assertEqual(status, 200, body)
        self.assertFalse(body["settings"]["api_key_set"])

    def test_static_assets_and_favicon(self):
        for path, prefix in (
            ("/assets/ron-hero.jpg", b"\xff\xd8"),
            ("/assets/ron-backdrop.jpg", b"\xff\xd8"),
            ("/assets/ron-header.jpg", b"\xff\xd8"),
            ("/assets/ron-logo.png", b"\x89PNG"),
            ("/favicon.ico", b"\x00\x00\x01\x00"),
        ):
            with urllib.request.urlopen(self.base + path, timeout=10) as resp:
                data = resp.read()
                self.assertEqual(resp.status, 200)
                self.assertTrue(data.startswith(prefix), path)
                self.assertTrue(resp.headers.get("Cache-Control"), path)
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            urllib.request.urlopen(self.base + "/assets/does-not-exist.png", timeout=10)
        self.assertEqual(ctx.exception.code, 404)

    def test_filename_keyword_matching(self):
        tokens = web._filename_search_tokens(
            "Pakchunk157 Mod WYK M60E6 FDE P 9743 1.0 2026-12-13T14-34Z GQPyT6KTM.rar"
        )
        self.assertEqual(tokens, ["WYK", "M60E6", "FDE"])
        self.assertEqual(web._nexus_search_queries(tokens)[0], "WYK M60E6 FDE")
        ranked = web._rank_nexus_candidates(
            tokens,
            [
                {"mod_id": 9274, "name": "WYK M60E6 - Tarkov Edition"},
                {"mod_id": 9743, "name": "WYK M60E6 (FDE) - U.S. Ordnance"},
            ],
        )
        self.assertEqual(ranked[0]["mod_id"], 9743)
        self.assertTrue(web._nexus_match_confident(ranked[0], ranked[1]))
        self.assertFalse(web._nexus_match_confident(ranked[1], None))

    def test_nexus_auto_associate_by_filename(self):
        mod = self.install_mod(
            "Pakchunk157 Mod WYK M60E6 FDE P 9743 1.0 2026-12-13T14-34Z GQPyT6KTM"
        )
        target = {
            "mod_id": 3160,
            "name": "WYK M60E6 (FDE) - U.S. Ordnance",
            "author": "Tester",
            "summary": "Weapon",
            "thumbnail": "",
            "url": "https://www.nexusmods.com/readyornot/mods/3160",
            "category": "Weapon",
            "category_label": "武器",
        }
        self.nexus.search = lambda *args, **kwargs: {"items": [dict(target)], "total": 1}
        status, body = self.request(
            "POST", "/api/nexus/auto-associate", {"id": mod["id"]}
        )
        self.assertEqual(status, 200, body)
        self.assertEqual(body["status"], "linked", body)
        state_mod = next(m for m in body["state"]["mods"] if m["id"] == mod["id"])
        self.assertEqual(state_mod["nexus"]["mod_id"], 3160)

    def test_mod_cover_upload_and_serving(self):
        mod = self.install_mod("Cover Mod")
        req = urllib.request.Request(
            self.base + "/api/mod-cover?id=" + mod["id"],
            data=PNG_BYTES,
            method="POST",
            headers={
                "X-Ronmm-Token": self.token,
                "Content-Type": "image/png",
            },
        )
        with urllib.request.urlopen(req, timeout=10) as resp:
            body = json.loads(resp.read().decode("utf-8"))
        self.assertEqual(resp.status, 200, body)
        state_mod = next(m for m in body["state"]["mods"] if m["id"] == mod["id"])
        cover_url = state_mod["cover_url"]
        self.assertTrue(cover_url.startswith("/mod-cover/"), cover_url)
        with urllib.request.urlopen(self.base + cover_url, timeout=10) as resp:
            data = resp.read()
            self.assertEqual(resp.status, 200)
            self.assertEqual(resp.headers.get_content_type(), "image/png")
            self.assertEqual(data, PNG_BYTES)
        cover_path = self.app.covers_dir / Path(cover_url).name
        self.assertTrue(cover_path.is_file())
        status, body = self.request("POST", "/api/uninstall", {"id": mod["id"]})
        self.assertEqual(status, 200, body)
        self.assertFalse(cover_path.exists())

    def test_nexus_nxm_install_and_compat_badge(self):
        future = int(__import__("time").time()) + 3600
        url = f"nxm://readyornot/mods/3160/files/9604?key=abc&expires={future}&user_id=42"
        status, body = self.request("POST", "/api/nexus/nxm", {"url": url})
        self.assertEqual(status, 200, body)
        self.assertEqual(body["plan"]["name"], "Fake Mod")
        self.assertEqual(body["plan"]["nexus"]["mod_id"], 3160)
        self.assertEqual(self.nexus.calls[-1]["key"], "abc")
        self.assertEqual(self.nexus.calls[-1]["file_id"], 9604)
        status, body = self.request("POST", "/api/confirm", {"plan_id": body["plan_id"]})
        self.assertEqual(status, 200, body)
        mod = body["state"]["mods"][0]
        self.assertEqual(mod["nexus"]["mod_id"], 3160)
        self.assertEqual(mod["nexus"]["file_id"], 9604)
        self.assertEqual(mod["compat"]["status"], "test")
        self.assertTrue(mod["compat"]["linked"])
        self.assertEqual(mod["compat"]["label"], "需实测")

        status, body = self.request("POST", "/api/compat/check", {"id": mod["id"], "refresh": True})
        self.assertEqual(status, 200, body)
        self.assertEqual(body["mod"]["nexus"]["file_id"], 9604)
        self.assertTrue(body["compat"]["linked"])
        self.assertGreaterEqual(self.nexus.refresh_calls, 1)

    def test_nexus_upload_associates_file(self):
        status, body = self.raw_post(
            "/api/nexus/upload?name=FakeMod.zip&mod_id=3160&file_id=9604", ZIP_BYTES
        )
        self.assertEqual(status, 200, body)
        self.assertEqual(body["plan"]["nexus"]["name"], "Fake Mod")
        status, body = self.request("POST", "/api/confirm", {"plan_id": body["plan_id"]})
        self.assertEqual(status, 200, body)
        self.assertEqual(body["state"]["mods"][0]["nexus"]["file_id"], 9604)
        self.assertEqual(list(self.app.uploads.iterdir()), [])

    def test_associate_existing_mod(self):
        mod = self.install_mod("Fake Mod", {"A.pak": b"a"})
        self.assertIsNone(self.request("GET", "/api/state")[1]["state"]["mods"][0]["nexus"])
        status, body = self.request(
            "POST", "/api/compat/associate",
            {"id": mod["id"], "url": "https://www.nexusmods.com/readyornot/mods/3160"},
        )
        self.assertEqual(status, 200, body)
        self.assertEqual(body["mod"]["nexus"]["mod_id"], 3160)
        self.assertEqual(body["mod"]["nexus"]["file_id"], 9604)
        self.assertTrue(body["compat"]["linked"])
        self.assertIn("refresh_note", body)

    def test_boot_test_web_flow(self):
        mod = self.install_mod("Fake Mod", {"A.pak": b"a"})
        status, body = self.request("POST", "/api/compat/test/start", {"id": mod["id"]})
        self.assertEqual(status, 200, body)
        self.assertEqual(body["status"]["phase"], "launched")
        self.assertTrue(body["status"]["active"])
        self.assertTrue(self.ops.running)
        self.assertEqual(self.ops.launches, 1)

        # 测试进行中不能切换模组
        status, body = self.request("POST", "/api/toggle", {"id": mod["id"], "enabled": False})
        self.assertEqual(status, 409, body)
        self.assertIn("启动实测", body["error"])

        status, body = self.request("GET", "/api/compat/test/status")
        self.assertEqual(status, 200, body)
        self.assertTrue(body["status"]["active"])

        status, body = self.request("POST", "/api/compat/test/mark", {"result": "ok"})
        self.assertEqual(status, 200, body)
        self.assertEqual(body["result"]["result"], "ok")
        self.assertEqual(body["status"]["phase"], "marked")

        self.ops.running = False
        status, body = self.request("POST", "/api/compat/test/restore", {})
        self.assertEqual(status, 200, body)
        self.assertFalse(body["status"]["active"])
        self.assertTrue(self.manager.get_mod(mod["id"])["enabled"])

        status, body = self.request("GET", "/api/state")
        self.assertEqual(status, 200, body)
        mod_state = body["state"]["mods"][0]
        self.assertEqual(mod_state["compat"]["status"], "tested_ok")
        self.assertEqual(mod_state["compat"]["label"], "启动实测通过")

    def test_group_boot_test_web_flow(self):
        mod_a = self.install_mod("Group A", {"A.pak": b"a"})
        mod_b = self.install_mod("Group B", {"B.pak": b"b"})
        status, body = self.request(
            "POST",
            "/api/compat/test/start",
            {"ids": [mod_a["id"], mod_b["id"]]},
        )
        self.assertEqual(status, 200, body)
        self.assertEqual(body["status"]["mode"], "group")
        self.assertEqual(body["status"]["mod_count"], 2)
        self.assertEqual(body["status"]["phase"], "launched")

        status, body = self.request("POST", "/api/compat/test/mark", {"result": "ok"})
        self.assertEqual(status, 200, body)
        self.assertEqual(body["result"]["mode"], "group")
        self.ops.running = False
        status, body = self.request("POST", "/api/compat/test/restore", {})
        self.assertEqual(status, 200, body)
        self.assertFalse(body["status"]["active"])

        status, body = self.request("GET", "/api/state")
        self.assertEqual(status, 200, body)
        group = body["state"]["group_test"]
        self.assertEqual(group["result"], "ok")
        self.assertEqual(group["count"], 2)
        self.assertTrue(group["valid"])

    def test_scan_mods_web_flow(self):
        mods_dir = self.game / "ReadyOrNot" / "Content" / "Paks" / "~mods"
        mods_dir.mkdir(parents=True, exist_ok=True)
        (mods_dir / "ScannedMod.pak").write_bytes(b"pak")
        status, body = self.request("POST", "/api/scan-mods", {})
        self.assertEqual(status, 200, body)
        self.assertEqual(len(body["groups"]), 1)
        group = body["groups"][0]
        self.assertEqual(group["name"], "ScannedMod")
        self.assertEqual(group["kind"], "PAK")

        status, body = self.request(
            "POST", "/api/scan-import", {"keys": [group["key"]]}
        )
        self.assertEqual(status, 200, body)
        self.assertEqual(body["imported"], 1)
        self.assertEqual(body["state"]["summary"]["count"], 1)
        self.assertEqual(body["state"]["mods"][0]["name"], "ScannedMod")

        status, body = self.request("POST", "/api/scan-mods", {})
        self.assertEqual(status, 200, body)
        self.assertEqual(body["groups"], [])

    def test_official_version_updates_compat_reference(self):
        mod = self.install_mod("Fake Mod", {"A.pak": b"a"})
        self.manager.attach_nexus(
            mod["id"],
            {
                "mod_id": 3160,
                "file_id": 9604,
                "page_updated_at": "2026-12-14T00:00:00Z",
                "file_uploaded_at": 1797200000,
            },
        )
        status, body = self.request("POST", "/api/official-version", {})
        self.assertEqual(status, 200, body)
        self.assertEqual(body["official"]["version"], "1.6.1")
        self.assertEqual(body["official"]["title"], self.official_data["title"])
        self.assertEqual(self.official_calls, 1)
        self.assertEqual(self.official_attempts, [2])

        game = body["state"]["game"]
        self.assertEqual(game["official"]["version"], "1.6.1")
        self.assertEqual(
            [v["version"] for v in game["official"]["versions"]],
            ["1.6.1", "1.5.0"],
        )
        self.assertEqual(game["updated_ts"], GAME_TS)
        self.assertEqual(game["compat_basis"], "official")
        self.assertEqual(game["compat_reference_ts"], GAME_TS - 5 * 86400)

        compat_state = body["state"]["mods"][0]["compat"]
        self.assertEqual(compat_state["status"], "likely")
        self.assertEqual(compat_state["label"], "较可能兼容")
        self.assertTrue(
            any("官方版本" in reason for reason in compat_state["heuristic"]["reasons"])
        )

        # 缓存命中，不重复请求官方公告
        status, body = self.request("POST", "/api/official-version", {})
        self.assertEqual(status, 200, body)
        self.assertEqual(self.official_calls, 1)
        # 强制刷新会重新请求
        status, body = self.request("POST", "/api/official-version", {"refresh": True})
        self.assertEqual(status, 200, body)
        self.assertEqual(self.official_calls, 2)
        self.assertTrue((self.data / "official_version.json").is_file())

        # 之后普通 state 也附带官方版本
        status, body = self.request("GET", "/api/state")
        self.assertEqual(status, 200, body)
        self.assertEqual(body["state"]["game"]["official"]["version"], "1.6.1")

        # 公告窗口滚动后，之前见过的旧版本仍保留在历史里
        self.official_data["versions"] = [self.official_data["versions"][0]]
        status, body = self.request("POST", "/api/official-version", {"refresh": True})
        self.assertEqual(status, 200, body)
        self.assertEqual(
            [v["version"] for v in body["state"]["game"]["official"]["versions"]],
            ["1.6.1", "1.5.0"],
        )

    def test_version_history_and_target_selection(self):
        mod = self.install_mod("Fake Mod", {"A.pak": b"a"})
        self.manager.attach_nexus(
            mod["id"],
            {
                "mod_id": 3160,
                "file_id": 9604,
                "page_updated_at": "2026-12-14T00:00:00Z",
                "file_uploaded_at": 1797200000,
            },
        )
        status, body = self.request("POST", "/api/official-version", {})
        self.assertEqual(status, 200, body)
        self.assertEqual(
            [v["version"] for v in body["state"]["game"]["official"]["versions"]],
            ["1.6.1", "1.5.0"],
        )

        status, body = self.request("POST", "/api/version-target", {"version": "1.5.0"})
        self.assertEqual(status, 200, body)
        game = body["state"]["game"]
        self.assertEqual(game["target"]["version"], "1.5.0")
        self.assertEqual(game["target"]["release_ts"], GAME_TS - 40 * 86400)
        self.assertEqual(game["compat_basis"], "target")
        self.assertEqual(game["compat_reference_ts"], GAME_TS - 40 * 86400)
        self.assertEqual(game["official"]["version"], "1.6.1")
        self.assertEqual(
            self.manager._settings.get("compat_target_version"), "1.5.0"
        )
        self.assertTrue(
            any(
                "所选版本" in reason
                for reason in body["state"]["mods"][0]["compat"]["heuristic"]["reasons"]
            )
        )

        # 选择最新版本等于恢复自动
        status, body = self.request("POST", "/api/version-target", {"version": "1.6.1"})
        self.assertEqual(status, 200, body)
        self.assertNotIn("compat_target_version", self.manager._settings)
        self.assertEqual(body["state"]["game"]["target"]["version"], "")
        self.assertEqual(body["state"]["game"]["compat_basis"], "official")

        status, body = self.request("POST", "/api/version-target", {"version": "9.9.9"})
        self.assertEqual(status, 400, body)
        status, body = self.request("POST", "/api/version-target", {"version": ""})
        self.assertEqual(status, 200, body)
        self.assertEqual(body["state"]["game"]["target"]["version"], "")

    def test_ai_settings_and_translation_cache(self):
        raw_key = "sk-test-secret-9876"
        status, body = self.request(
            "POST",
            "/api/settings/ai",
            {
                "provider": "deepseek",
                "base_url": "https://api.deepseek.com/v1",
                "model": "deepseek-chat",
                "api_key": raw_key,
                "auto_translate": True,
            },
        )
        self.assertEqual(status, 200, body)
        ai_view = body["settings"]["ai"]
        self.assertEqual(ai_view["provider"], "deepseek")
        self.assertEqual(ai_view["base_url"], "https://api.deepseek.com/v1")
        self.assertEqual(ai_view["model"], "deepseek-chat")
        self.assertTrue(ai_view["configured"])
        self.assertTrue(ai_view["api_key_set"])
        self.assertIn("9876", ai_view["api_key_hint"])
        self.assertTrue(ai_view["auto_translate"])
        self.assertNotIn(raw_key, json.dumps(body, ensure_ascii=False))

        self.ai.chat_replies = ["这条模组简介的中文。", "这是模组描述的中文译文。"]
        status, body = self.request("POST", "/api/nexus/translate", {"mod_id": 3160})
        self.assertEqual(status, 200, body)
        translation = body["translation"]
        self.assertEqual(translation["summary_zh"], "这条模组简介的中文。")
        self.assertEqual(translation["description_zh"], "这是模组描述的中文译文。")
        self.assertEqual(translation["mod_id"], 3160)
        self.assertEqual(len(self.ai.chat_calls), 2)
        self.assertIn("简介", self.ai.chat_calls[0][0]["content"])

        status, body = self.request("POST", "/api/nexus/detail", {"mod_id": 3160})
        self.assertEqual(status, 200, body)
        self.assertEqual(body["translation"]["description_zh"], "这是模组描述的中文译文。")

        # 缓存命中：不重复调用 AI
        status, body = self.request("POST", "/api/nexus/translate", {"mod_id": 3160})
        self.assertEqual(status, 200, body)
        self.assertEqual(len(self.ai.chat_calls), 2)

        self.ai.chat_replies = ["新的简介译文。", "新的描述译文。"]
        status, body = self.request(
            "POST", "/api/nexus/translate", {"mod_id": 3160, "refresh": True}
        )
        self.assertEqual(status, 200, body)
        self.assertEqual(body["translation"]["description_zh"], "新的描述译文。")
        self.assertEqual(len(self.ai.chat_calls), 4)
        self.assertTrue((self.data / "ai_translations.json").is_file())

        status, body = self.request("POST", "/api/settings/ai-test", {})
        self.assertEqual(status, 200, body)
        self.assertEqual(body["reply"], "OK")

        # 切换提供方：未填 endpoint/model 时用预设，两个 Key 互不覆盖
        status, body = self.request(
            "POST",
            "/api/settings/ai",
            {"provider": "openai", "api_key": "sk-openai-secret-0000"},
        )
        self.assertEqual(status, 200, body)
        openai_view = body["settings"]["ai"]
        self.assertEqual(openai_view["provider"], "openai")
        self.assertEqual(openai_view["base_url"], "https://api.openai.com/v1")
        self.assertTrue(openai_view["keys"]["deepseek"]["set"])
        self.assertTrue(openai_view["keys"]["openai"]["set"])
        self.assertNotIn("sk-openai-secret-0000", json.dumps(body, ensure_ascii=False))

        status, body = self.request(
            "POST", "/api/settings/ai", {"provider": "openai", "clear_key": True}
        )
        self.assertEqual(status, 200, body)
        self.assertFalse(body["settings"]["ai"]["api_key_set"])

        status, body = self.request("POST", "/api/settings/ai", {"provider": "gemini"})
        self.assertEqual(status, 400, body)

    def test_ai_classify_and_find(self):
        self.ai.json_replies = [
            {
                "items": [
                    {"mod_id": 3160, "category_zh": "玩法", "summary_zh": "战术 AI 模组", "tags_zh": ["联机", "AI"]},
                    {"mod_id": 1234, "category_zh": "未知分类", "summary_zh": "另一个模组", "tags_zh": []},
                    {"mod_id": 9999, "category_zh": "武器", "summary_zh": "不存在", "tags_zh": []},
                ]
            }
        ]
        status, body = self.request(
            "POST",
            "/api/ai/classify",
            {
                "items": [
                    {"mod_id": 3160, "name": "Fake Mod", "category": "Gameplay", "summary": "A fake mod."},
                    {"mod_id": 1234, "name": "Other", "category": "Weapons", "summary": "Other mod."},
                ]
            },
        )
        self.assertEqual(status, 200, body)
        self.assertEqual(len(body["items"]), 2)
        by_id = {item["mod_id"]: item for item in body["items"]}
        self.assertEqual(by_id[3160]["category_zh"], "玩法")
        self.assertEqual(by_id[3160]["summary_zh"], "战术 AI 模组")
        self.assertEqual(by_id[3160]["tags_zh"], ["联机", "AI"])
        self.assertEqual(by_id[1234]["category_zh"], "其它")
        self.assertNotIn(9999, by_id)

        self.ai.json_replies = [
            {"queries": ["tactical"], "categories": ["Gameplay"], "plan": "先搜战术。"},
            {
                "picks": [
                    {"mod_id": 3160, "reason": "符合需求", "category_zh": "玩法", "summary_zh": "战术模组"},
                    {"mod_id": 9999, "reason": "编造的", "category_zh": "武器", "summary_zh": "…"},
                ],
                "notes": "就这些。",
            },
        ]
        status, body = self.request(
            "POST", "/api/ai/find", {"prompt": "想要真实向战术模组"}
        )
        self.assertEqual(status, 200, body)
        self.assertEqual(body["queries"], ["tactical"])
        self.assertEqual(body["categories"], ["Gameplay"])
        self.assertEqual(len(body["picks"]), 1)
        pick = body["picks"][0]
        self.assertEqual(pick["mod_id"], 3160)
        self.assertEqual(pick["ai_reason"], "符合需求")
        self.assertEqual(pick["ai_category_zh"], "玩法")
        self.assertEqual(pick["ai_summary_zh"], "战术模组")
        self.assertIn("page_relation", pick)
        self.assertEqual(body["notes"], "就这些。")
        self.assertEqual(len(self.ai.json_calls), 3)

    def test_modpack_export_inspect_import(self):
        mod_a = self.install_mod("Pack A", {"A.pak": b"alpha"})
        mod_b = self.install_mod("Pack B", {"B.pak": b"beta"})
        self.manager.set_enabled(mod_b["id"], False)
        self.manager.attach_nexus(
            mod_a["id"],
            {
                "mod_id": 3160,
                "file_id": 9604,
                "name": "Fake Mod",
                "file_uploaded_at": 1797200000,
                "page_updated_at": "2026-12-14T00:00:00Z",
            },
        )
        status, body = self.request(
            "POST",
            "/api/modpack/export",
            {
                "include_files": True,
                "only_enabled": False,
                "pack_name": "联机测试包",
                "notes": "仅队友使用",
            },
        )
        self.assertEqual(status, 200, body)
        pack_path = Path(body["path"])
        self.assertTrue(pack_path.is_file())
        self.assertEqual(body["mod_count"], 2)
        self.assertEqual(body["file_count"], 2)
        self.assertEqual(body["build_id"], BUILD_ID)
        with zipfile.ZipFile(pack_path) as zf:
            names = set(zf.namelist())
            self.assertIn("modpack.json", names)
            self.assertIn("README.txt", names)
            manifest = json.loads(zf.read("modpack.json").decode("utf-8"))
            self.assertEqual(manifest["format"], "ronmodpack")
            self.assertTrue(manifest["include_files"])
            self.assertEqual(manifest["notes"], "仅队友使用")
            manifest_mods = {m["name"]: m for m in manifest["mods"]}
            self.assertEqual(set(manifest_mods), {"Pack A", "Pack B"})
            self.assertTrue(manifest_mods["Pack A"]["enabled"])
            self.assertFalse(manifest_mods["Pack B"]["enabled"])
            self.assertEqual(manifest_mods["Pack A"]["nexus"]["mod_id"], 3160)
            self.assertEqual(
                manifest_mods["Pack A"]["files"][0]["sha256"],
                hashlib.sha256(b"alpha").hexdigest(),
            )
            self.assertNotIn(str(self.game), json.dumps(manifest, ensure_ascii=False))
            self.assertIn(
                "files/" + manifest_mods["Pack A"]["files"][0]["rel"],
                names,
            )
        pack_bytes = pack_path.read_bytes()

        # 目标还在时导入：文件冲突，且上传文件和临时解包目录应清理
        status, body = self.raw_post("/api/modpack/inspect?name=pack.zip", pack_bytes)
        self.assertEqual(status, 400, body)
        self.assertIn("文件冲突", body["error"])
        self.assertEqual(list(self.app.imports_dir.iterdir()), [])

        for mod in list(self.manager.mods):
            self.manager.uninstall(mod["id"])
        stray = self.game / "ReadyOrNot" / "Content" / "Paks" / "~mods" / "Stray.pak"
        stray.write_bytes(b"stray")

        status, body = self.raw_post("/api/modpack/inspect?name=pack.zip", pack_bytes)
        self.assertEqual(status, 200, body)
        pack_id = body["pack_id"]
        self.assertEqual(body["summary"]["mod_count"], 2)
        self.assertEqual(body["summary"]["build_id"], BUILD_ID)
        self.assertTrue(any("不归本工具管理" in w for w in body["summary"]["warnings"]))
        self.assertEqual(list(self.app.imports_dir.glob("pack_*.zip")), [])
        self.assertEqual(len(self.app.pending_packs), 1)
        root = self.app.pending_packs[pack_id]["inspection"].root
        self.assertTrue(root.is_dir())

        status, body = self.request("POST", "/api/modpack/cancel", {"pack_id": pack_id})
        self.assertEqual(status, 200, body)
        self.assertTrue(body["cancelled"])
        self.assertFalse(root.exists())
        self.assertNotIn(pack_id, self.app.pending_packs)

        status, body = self.raw_post("/api/modpack/inspect?name=pack.zip", pack_bytes)
        self.assertEqual(status, 200, body)
        pack_id = body["pack_id"]
        status, body = self.request(
            "POST", "/api/modpack/confirm", {"pack_id": pack_id}
        )
        self.assertEqual(status, 200, body)
        self.assertEqual(body["installed"], 2)
        self.assertEqual(len(self.app.pending_packs), 0)
        self.assertEqual(list(self.app.imports_dir.iterdir()), [])
        by_name = {mod["name"]: mod for mod in body["state"]["mods"]}
        self.assertEqual(set(by_name), {"Pack A", "Pack B"})
        self.assertTrue(by_name["Pack A"]["enabled"])
        self.assertFalse(by_name["Pack B"]["enabled"])
        self.assertEqual(by_name["Pack A"]["nexus"]["mod_id"], 3160)
        rel_a = "ReadyOrNot/Content/Paks/~mods/A.pak"
        rel_b = "ReadyOrNot/Content/Paks/~mods/B.pak"
        self.assertEqual((self.game / rel_a).read_bytes(), b"alpha")
        self.assertFalse((self.game / rel_b).exists())
        self.assertEqual(
            (self.manager.stash_root / by_name["Pack B"]["id"] / rel_b).read_bytes(),
            b"beta",
        )

    def test_modpack_manifest_only_and_validation(self):
        self.install_mod("Manifest Only", {"A.pak": b"a"})
        status, body = self.request(
            "POST", "/api/modpack/export", {"include_files": False}
        )
        self.assertEqual(status, 200, body)
        pack_bytes = Path(body["path"]).read_bytes()
        self.assertFalse(body["include_files"])
        self.module_uninstall_all()
        status, body = self.raw_post(
            "/api/modpack/inspect?name=manifest-only.zip", pack_bytes
        )
        self.assertEqual(status, 400, body)
        self.assertIn("没有内嵌文件", body["error"])
        self.assertEqual(list(self.app.imports_dir.iterdir()), [])

    def test_modpack_rejects_wrong_build_and_tampered_file(self):
        self.install_mod("Tamper", {"A.pak": b"alpha"})
        status, body = self.request(
            "POST", "/api/modpack/export", {"include_files": True}
        )
        self.assertEqual(status, 200, body)
        pack_path = Path(body["path"])
        original_bytes = pack_path.read_bytes()
        with zipfile.ZipFile(io.BytesIO(original_bytes)) as zf:
            manifest = json.loads(zf.read("modpack.json").decode("utf-8"))
        rel = manifest["mods"][0]["files"][0]["rel"]

        def rewrite(mutate_manifest=None, mutate_file=None):
            out = io.BytesIO()
            with zipfile.ZipFile(io.BytesIO(original_bytes)) as src:
                with zipfile.ZipFile(out, "w") as dst:
                    for info in src.infolist():
                        content = src.read(info.filename)
                        if info.filename == "modpack.json" and mutate_manifest:
                            data = json.loads(content.decode("utf-8"))
                            mutate_manifest(data)
                            content = json.dumps(data, ensure_ascii=False).encode("utf-8")
                        if info.filename == mutate_file:
                            content = b"omega"
                        dst.writestr(info.filename, content)
            return out.getvalue()

        wrong_build = rewrite(
            mutate_manifest=lambda m: m["game_build"].__setitem__("build_id", "1")
        )
        status, body = self.raw_post(
            "/api/modpack/inspect?name=wrong-build.zip", wrong_build
        )
        self.assertEqual(status, 400, body)
        self.assertIn("版本不一致", body["error"])

        self.module_uninstall_all()
        tampered = rewrite(mutate_file="files/" + rel)
        status, body = self.raw_post(
            "/api/modpack/inspect?name=tampered.zip", tampered
        )
        self.assertEqual(status, 400, body)
        self.assertIn("校验失败", body["error"])
        self.assertEqual(list(self.app.imports_dir.iterdir()), [])

    def module_uninstall_all(self):
        for mod in list(self.manager.mods):
            self.manager.uninstall(mod["id"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
