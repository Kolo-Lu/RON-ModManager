#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Nexus 客户端测试（本地假 N 网，不访问外网）。"""

import json
import os
import shutil
import threading
import unittest
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import nexus_client as nx

TEST_TMP_ROOT = Path(__file__).resolve().parent / ".testtmp"

SEARCH_DATA = {
    "mods": {
        "totalCount": 2,
        "nodes": [
            {
                "modId": 3160,
                "name": "Gunfighter",
                "summary": "A <b>tactical</b> mod",
                "author": "Ninomae",
                "version": "9-1.0",
                "category": "Gameplay",
                "adultContent": False,
                "status": "published",
                "createdAt": "2023-12-14T14:02:07Z",
                "updatedAt": "2026-12-10T19:01:33Z",
                "endorsements": 10,
                "downloads": 100,
                "thumbnailUrl": "https://example.invalid/thumb.jpg",
            },
            {
                "modId": 2,
                "name": "Second",
                "summary": "",
                "author": "A",
                "version": "1",
                "category": "Weapons",
                "adultContent": False,
                "status": "published",
                "createdAt": "2024-01-01T00:00:00Z",
                "updatedAt": "2026-01-01T00:00:00Z",
                "endorsements": 1,
                "downloads": 2,
                "thumbnailUrl": "",
            },
        ],
    }
}

FACET_DATA = {
    "mods": {
        "facets": [
            {"facet": "categoryName", "value": "Weapons", "count": 7},
            {"facet": "categoryName", "value": "Gameplay", "count": 3},
            {"facet": "languageName", "value": "English", "count": 9},
            {"facet": "languageName", "value": "Simplified Chinese", "count": 2},
        ],
    }
}

DETAIL_DATA = {
    "mod": {
        "modId": 3160,
        "name": "Gunfighter",
        "summary": "A tactical mod",
        "description": "[b]Hello[/b] [url=https://example.invalid]link[/url]\n[img]x.jpg[/img]&amp;",
        "author": "Ninomae",
        "version": "9-1.0",
        "category": "Gameplay",
        "createdAt": "2023-12-14T14:02:07Z",
        "updatedAt": "2026-12-10T19:01:33Z",
        "downloads": 100,
        "endorsements": 10,
        "adultContent": False,
        "status": "published",
        "thumbnailUrl": "",
        "pictureUrl": "",
    },
    "modFiles": [
        {
            "fileId": 1,
            "name": "old main",
            "version": "1.0",
            "category": "ARCHIVED",
            "categoryId": 7,
            "size": 10,
            "sizeInBytes": "100",
            "date": 1700000000,
            "description": "",
            "uri": "old.zip",
            "primary": 0,
            "manager": 0,
            "scanned": 3,
        },
        {
            "fileId": 2,
            "name": "main",
            "version": "1.1",
            "category": "MAIN",
            "categoryId": 1,
            "size": 20,
            "sizeInBytes": "200",
            "date": 1765000000,
            "description": "cool",
            "uri": "main.zip",
            "primary": 1,
            "manager": 0,
            "scanned": 3,
        },
    ],
}


class FakeNexusHandler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        pass

    def _send_json(self, status, obj):
        body = json.dumps(obj).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        if not self.path.startswith("/graphql"):
            self._send_json(404, {"message": "not found"})
            return
        length = int(self.headers.get("Content-Length") or "0")
        body = json.loads(self.rfile.read(length).decode("utf-8"))
        headers = {k.lower(): v for k, v in self.headers.items()}
        self.server.requests.append(("graphql", body, headers))
        query = body.get("query", "")
        if "SearchMods" in query:
            self._send_json(200, {"data": SEARCH_DATA})
        elif "ModFilterFacets" in query:
            self._send_json(200, {"data": FACET_DATA})
        elif "ModDetail" in query:
            self._send_json(200, {"data": DETAIL_DATA})
        else:
            self._send_json(200, {"data": {}})

    def do_GET(self):
        parsed = urlsplit(self.path)
        headers = {k.lower(): v for k, v in self.headers.items()}
        self.server.requests.append(("get", self.path, headers))
        header_key = self.headers.get("apikey") or ""
        if parsed.path == "/v1/users/validate.json":
            if header_key != "good-key":
                self._send_json(403, {"message": "bad key"})
                return
            self._send_json(
                200,
                {"user_id": 42, "name": "TestUser", "is_premium": False, "is_supporter": True},
            )
            return
        if parsed.path.endswith("/download_link.json"):
            query = parse_qs(parsed.query)
            if header_key == "good-key" and query.get("key") == ["abc"] and query.get("expires") == ["4102444800"]:
                port = self.server.server_address[1]
                self._send_json(
                    200,
                    [
                        {
                            "name": "CDN",
                            "short_name": "CDN",
                            "uri": f"http://127.0.0.1:{port}/cdn/file.zip",
                        }
                    ],
                )
            else:
                self._send_json(403, {"message": "Premium only"})
            return
        if parsed.path == "/cdn/file.zip":
            body = b"PAK-DATA"
            self.send_response(200)
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        self._send_json(404, {"message": "not found"})


class NexusClientTests(unittest.TestCase):
    def setUp(self):
        TEST_TMP_ROOT.mkdir(parents=True, exist_ok=True)
        self.tmp = TEST_TMP_ROOT / f"nx_{os.getpid()}_{uuid.uuid4().hex[:8]}"
        self.tmp.mkdir()
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), FakeNexusHandler)
        self.server.requests = []
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        base = f"http://127.0.0.1:{self.port}"
        self.client = nx.NexusClient(
            lambda: "good-key",
            graphql_url=base + "/graphql",
            api_base=base + "/v1",
            timeout=5,
        )

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_search_query_normalization(self):
        result = self.client.search("tactical", sort="downloads", category="Gameplay", page=1, page_size=12)
        self.assertEqual(result["total"], 2)
        self.assertEqual(len(result["items"]), 2)
        item = result["items"][0]
        self.assertEqual(item["mod_id"], 3160)
        self.assertEqual(item["summary"], "A tactical mod")
        self.assertEqual(item["category_label"], "玩法")
        self.assertEqual(item["url"], "https://www.nexusmods.com/readyornot/mods/3160")
        self.assertGreater(item["updated_ts"], 0)

        graphql_req = [r for r in self.server.requests if r[0] == "graphql"][-1][1]
        variables = graphql_req["variables"]
        self.assertEqual(variables["sort"], [{"downloads": {"direction": "DESC"}}])
        self.assertEqual(variables["offset"], 12)
        self.assertEqual(variables["count"], 12)
        filter_text = json.dumps(variables["filter"])
        self.assertIn("Gameplay", filter_text)
        self.assertIn("tactical", filter_text)
        self.assertIn("adultContent", filter_text)
        self.assertIn('"value": false', filter_text)
        headers = graphql_req and [r for r in self.server.requests if r[0] == "graphql"][-1][2]
        self.assertEqual(headers.get("application-name"), "RON Mod Manager")
        self.assertTrue(headers.get("application-version"))

    def test_search_relevance_falls_back_without_query(self):
        self.client.search("", sort="relevance")
        variables = [r for r in self.server.requests if r[0] == "graphql"][-1][1]["variables"]
        self.assertEqual(variables["sort"], [{"downloads": {"direction": "DESC"}}])

    def test_search_defaults_to_publication_date(self):
        self.client.search("tactical")
        variables = [r for r in self.server.requests if r[0] == "graphql"][-1][1]["variables"]
        self.assertEqual(variables["sort"], [{"createdAt": {"direction": "DESC"}}])
        self.assertEqual(variables["count"], 20)
        self.client.search("")
        variables = [r for r in self.server.requests if r[0] == "graphql"][-1][1]["variables"]
        self.assertEqual(variables["sort"], [{"createdAt": {"direction": "DESC"}}])
        options = self.client.options()
        self.assertEqual(
            options["sorts"][0],
            {"value": "createdAt", "label": "发布日期", "label_en": "Date Published"},
        )

    def test_search_supports_nexus_sort_fields_and_categories(self):
        self.client.search("tactical", sort="uniqueDownloads", categories=["Gameplay", "Maps"])
        variables = [r for r in self.server.requests if r[0] == "graphql"][-1][1]["variables"]
        self.assertEqual(variables["sort"], [{"uniqueDownloads": {"direction": "DESC"}}])
        filter_text = json.dumps(variables["filter"], ensure_ascii=False)
        self.assertIn("Gameplay", filter_text)
        self.assertIn("Maps", filter_text)
        self.assertIn('"op": "OR"', filter_text)
        self.client.search("tactical", sort="name")
        variables = [r for r in self.server.requests if r[0] == "graphql"][-1][1]["variables"]
        self.assertEqual(variables["sort"], [{"name": {"direction": "ASC"}}])
        self.client.search("tactical", sort="random", seed=42)
        variables = [r for r in self.server.requests if r[0] == "graphql"][-1][1]["variables"]
        self.assertEqual(variables["sort"], [{"random": {"seed": 42}}])

    def test_language_and_chinese_description_filters(self):
        self.client.search("tactical", languages=["English", "Simplified Chinese"])
        variables = [r for r in self.server.requests if r[0] == "graphql"][-1][1]["variables"]
        filter_text = json.dumps(variables["filter"], ensure_ascii=False)
        self.assertIn("languageName", filter_text)
        self.assertIn("English", filter_text)
        self.assertIn("Simplified Chinese", filter_text)
        self.assertIn('"op": "OR"', filter_text)
        self.client.search("", chinese_only=True)
        variables = [r for r in self.server.requests if r[0] == "graphql"][-1][1]["variables"]
        filter_text = json.dumps(variables["filter"], ensure_ascii=False)
        self.assertIn("description", filter_text)
        self.assertIn("中文", filter_text)
        self.assertIn("的", filter_text)

    def test_filter_facets_and_options(self):
        facets = self.client.filter_facets("tactical", chinese_only=True)
        by_value = {item["value"]: item["count"] for item in facets["categories"]}
        self.assertEqual(by_value["Weapons"], 7)
        self.assertEqual(by_value["Gameplay"], 3)
        self.assertEqual(by_value["AI Configuration"], 0)
        languages = {item["value"]: item["count"] for item in facets["languages"]}
        self.assertEqual(languages["English"], 9)
        self.assertEqual(languages["Simplified Chinese"], 2)
        self.assertEqual(languages["Czech"], 0)
        request = [r for r in self.server.requests if r[0] == "graphql"][-1][1]
        self.assertIn("ModFilterFacets", request["query"])
        self.assertIn("tactical", json.dumps(request["variables"]["filter"]))
        self.assertIn("中文", json.dumps(request["variables"]["filter"], ensure_ascii=False))
        options = self.client.options()
        self.assertEqual(len(options["categories"]), 17)
        self.assertEqual(options["categories"][0]["value"], "AI Configuration")
        self.assertEqual(options["categories"][0]["label"], "AI 配置")
        self.assertEqual(options["sorts"][0]["label_en"], "Date Published")
        self.assertEqual(len(options["languages"]), 20)
        self.assertEqual(options["languages"][0]["value"], "Czech")
        self.assertEqual(options["languages"][0]["label"], "捷克语")
        self.assertEqual(
            [item["value"] for item in options["sorts"]],
            [
                "createdAt",
                "endorsements",
                "downloads",
                "uniqueDownloads",
                "updatedAt",
                "name",
                "size",
                "lastComment",
                "random",
            ],
        )

    def test_mod_detail_and_files(self):
        detail = self.client.mod_detail(3160)
        self.assertEqual(detail["name"], "Gunfighter")
        self.assertEqual(detail["mod_id"], 3160)
        self.assertEqual(len(detail["files"]), 2)
        self.assertEqual(detail["files"][0]["category"], "MAIN")
        self.assertEqual(detail["files"][0]["category_label"], "主文件")
        self.assertEqual(detail["files"][0]["file_id"], 2)
        self.assertEqual(detail["files"][0]["size"], 200)
        self.assertEqual(detail["primary_file"]["file_id"], 2)
        self.assertEqual(detail["latest_file_ts"], 1765000000)
        self.assertIn("Hello link", detail["description_text"])
        self.assertNotIn("[b]", detail["description_text"])
        self.assertNotIn("<b>", detail["description_text"])
        self.assertTrue(detail["description_text"].rstrip().endswith("&"))

        # 第二次命中缓存，不增加 GraphQL 请求
        count = sum(1 for r in self.server.requests if r[0] == "graphql")
        self.client.mod_detail(3160)
        count2 = sum(1 for r in self.server.requests if r[0] == "graphql")
        self.assertEqual(count, count2)
        # refresh 强制重新请求
        self.client.mod_detail(3160, refresh=True)
        count3 = sum(1 for r in self.server.requests if r[0] == "graphql")
        self.assertEqual(count3, count + 1)

    def test_validate_key(self):
        info = self.client.validate_key()
        self.assertEqual(info["name"], "TestUser")
        self.assertFalse(info["is_premium"])
        self.assertTrue(info["is_supporter"])
        req = [r for r in self.server.requests if r[0] == "get"][-1]
        self.assertEqual(req[2].get("apikey"), "good-key")
        self.assertEqual(req[2].get("application-name"), "RON Mod Manager")

    def test_validate_key_requires_key(self):
        client = nx.NexusClient(lambda: "", graphql_url=self.client.graphql_url, api_base=self.client.api_base)
        with self.assertRaises(nx.NexusError) as ctx:
            client.validate_key()
        self.assertEqual(ctx.exception.code, "no_api_key")

    def test_validate_key_reports_bad_key(self):
        client = nx.NexusClient(
            lambda: "bad-key",
            graphql_url=self.client.graphql_url,
            api_base=self.client.api_base,
            timeout=5,
        )
        with self.assertRaises(nx.NexusError) as ctx:
            client.validate_key()
        self.assertEqual(ctx.exception.code, "bad_key")
        self.assertIn("API key 无效", str(ctx.exception))

    def test_download_link_with_nxm_params(self):
        link = self.client.get_download_link(3160, 9604, key="abc", expires=4102444800)
        self.assertTrue(link["url"].endswith("/cdn/file.zip"))
        req = [r for r in self.server.requests if r[0] == "get"][-1]
        self.assertIn("key=abc", req[1])
        self.assertIn("expires=4102444800", req[1])
        self.assertEqual(req[2].get("apikey"), "good-key")

    def test_download_link_requires_premium_without_nxm(self):
        with self.assertRaises(nx.NexusError) as ctx:
            self.client.get_download_link(3160, 9604)
        self.assertEqual(ctx.exception.status, 403)
        self.assertIn("Mod Manager Download", str(ctx.exception))

    def test_download_file(self):
        dest = self.tmp / "sub" / "file.zip"
        total = self.client.download_file(
            f"http://127.0.0.1:{self.port}/cdn/file.zip", dest
        )
        self.assertEqual(total, 8)
        self.assertEqual(dest.read_bytes(), b"PAK-DATA")
        self.assertFalse(dest.with_name(dest.name + ".part").exists())

    # ---- 纯函数 -----------------------------------------------------------
    def test_clean_bbcode(self):
        text = nx.clean_bbcode(
            "[center][b]Title[/b][/center]\n"
            "[list][*]one\n[*]two[/list]\n"
            "[url=https://example.invalid]link[/url] [img]x.png[/img]&amp;"
        )
        self.assertIn("Title", text)
        self.assertIn("• one", text)
        self.assertIn("link", text)
        self.assertIn("&", text)
        self.assertNotIn("[b]", text)
        self.assertNotIn("x.png", text)
        self.assertNotIn("<", text)

    def test_parse_nxm(self):
        link = nx.parse_nxm(
            "nxm://readyornot/mods/3160/files/9604?key=abc&expires=4102444800&user_id=42"
        )
        self.assertEqual(link.mod_id, 3160)
        self.assertEqual(link.file_id, 9604)
        self.assertEqual(link.key, "abc")
        self.assertEqual(link.expires, 4102444800)
        self.assertEqual(link.user_id, "42")
        with self.assertRaises(nx.NexusError):
            nx.parse_nxm("nxm://skyrimspecialedition/mods/1/files/2?key=x&expires=1")
        with self.assertRaises(nx.NexusError):
            nx.parse_nxm("https://www.nexusmods.com/readyornot/mods/3160")
        with self.assertRaises(nx.NexusError):
            nx.parse_nxm("nxm://readyornot/collections/abc/revisions/1")
        expired = nx.parse_nxm("nxm://readyornot/mods/1/files/2?key=x&expires=1")
        self.assertTrue(expired.expired)

    def test_parse_mod_url(self):
        self.assertEqual(nx.parse_mod_url("3160"), 3160)
        self.assertEqual(
            nx.parse_mod_url("https://www.nexusmods.com/readyornot/mods/3160?tab=files"),
            3160,
        )
        with self.assertRaises(nx.NexusError):
            nx.parse_mod_url("https://www.nexusmods.com/skyrimspecialedition/mods/3160")
        with self.assertRaises(nx.NexusError):
            nx.parse_mod_url("nonsense")

    def test_build_stored_meta(self):
        detail = self.client.mod_detail(3160)
        file_info = detail["primary_file"]
        meta = nx.build_stored_meta(detail, file_info)
        self.assertEqual(meta["mod_id"], 3160)
        self.assertEqual(meta["file_id"], 2)
        self.assertEqual(meta["file_uploaded_at"], 1765000000)
        self.assertEqual(meta["file_category"], "主文件")
        self.assertTrue(meta["page_updated_at"].startswith("2026-12-10"))


if __name__ == "__main__":
    unittest.main(verbosity=2)
