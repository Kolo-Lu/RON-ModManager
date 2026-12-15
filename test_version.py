#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""RON 官方版本解析、抓取与缓存测试（不访问真实外网）。"""
import json
import os
import shutil
import threading
import unittest
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import ron_version as ver

TEST_TMP_ROOT = Path(__file__).resolve().parent / ".testtmp"


def news_payload():
    return {
        "appnews": {
            "appid": 1144200,
            "newsitems": [
                {
                    "gid": "1851095567574906",
                    "title": "RoN v1.6 'The Fifth Gate' Release Changelog (v1.6.1)",
                    "date": 1796338980,
                    "feedname": "steam_community_announcements",
                    "feedlabel": "Community Announcements",
                    "url": "https://example.invalid/official",
                },
                {
                    "gid": "old",
                    "title": "Ready or Not v1.4.3 Changelog",
                    "date": 1777997021,
                    "feedname": "steam_community_announcements",
                    "feedlabel": "Community Announcements",
                },
                {
                    "gid": "other",
                    "title": "Ready or Not v1.9.9 update from a press site",
                    "date": 1899999999,
                    "feedname": "PlayGround.ru - официальная группа",
                    "feedlabel": "PlayGround.ru",
                },
                {
                    "gid": "warrants",
                    "title": "Announcing Warrants: A Ready or Not Story",
                    "date": 1796957511,
                    "feedname": "steam_community_announcements",
                    "feedlabel": "Community Announcements",
                },
            ],
        }
    }


class FakeNewsHandler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        pass

    def do_GET(self):  # noqa: N802
        self.server.hits.append(self.path)
        self.send_response(200 if self.server.status == 200 else 500)
        self.send_header("Content-Type", "application/json")
        data = json.dumps(news_payload()).encode("utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


class OfficialVersionTests(unittest.TestCase):
    def setUp(self):
        TEST_TMP_ROOT.mkdir(parents=True, exist_ok=True)
        self.tmp = TEST_TMP_ROOT / f"version_{os.getpid()}_{uuid.uuid4().hex[:8]}"
        self.tmp.mkdir()
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), FakeNewsHandler)
        self.httpd.hits = []
        self.httpd.status = 200
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()
        self.url = f"http://127.0.0.1:{self.httpd.server_address[1]}/news"

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=5)
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_parse_official_news_picks_latest_official_version(self):
        info = ver.parse_official_news(news_payload())
        self.assertEqual(info["version"], "1.6.1")
        self.assertEqual(info["codename"], "The Fifth Gate")
        self.assertEqual(info["gid"], "1851095567574906")
        self.assertEqual(info["release_ts"], 1796338980)
        self.assertEqual(info["source"], "Steam 官方公告")
        self.assertTrue(info["url"].endswith("/games/1144200/announcements/detail/1851095567574906"))
        # 非官方 feed 的新版本号不应被采纳
        self.assertNotEqual(info["version"], "1.9.9")
        versions = ver.parse_official_versions(news_payload())
        self.assertEqual([v["version"] for v in versions], ["1.6.1", "1.4.3"])

    def test_parse_returns_none_without_version_announcement(self):
        self.assertIsNone(ver.parse_official_news({"appnews": {"newsitems": []}}))
        self.assertIsNone(
            ver.parse_official_news(
                {
                    "appnews": {
                        "newsitems": [
                            {
                                "title": "Community Exhibit Vol. 30",
                                "date": 1,
                                "feedname": "steam_community_announcements",
                            }
                        ]
                    }
                }
            )
        )

    def test_fetch_official_version_adds_fetched_at(self):
        info = ver.fetch_official_version(timeout=5, url=self.url)
        self.assertEqual(info["version"], "1.6.1")
        self.assertTrue(info["fetched_at"] > 0)
        self.assertEqual([v["version"] for v in info["versions"]], ["1.6.1", "1.4.3"])
        self.assertEqual(self.httpd.hits, ["/news"])

    def test_fetch_failure_raises(self):
        self.httpd.status = 500
        with self.assertRaises(ver.VersionError):
            ver.fetch_official_version(timeout=5, url=self.url)

    def test_cache_roundtrip_and_freshness(self):
        info = ver.fetch_official_version(timeout=5, url=self.url)
        cache_path = self.tmp / "official_version.json"
        self.assertIsNone(ver.load_cached_version(cache_path))
        ver.save_cached_version(cache_path, info)
        loaded = ver.load_cached_version(cache_path)
        self.assertEqual(loaded["version"], "1.6.1")
        self.assertTrue(ver.cache_is_fresh(loaded, now=info["fetched_at"] + 60))
        self.assertFalse(
            ver.cache_is_fresh(loaded, now=info["fetched_at"] + ver.CACHE_TTL_SECONDS + 1)
        )
        old_cache = dict(info)
        old_cache.pop("versions", None)
        cache_path.write_text(json.dumps(old_cache), encoding="utf-8")
        migrated = ver.load_cached_version(cache_path)
        self.assertEqual(migrated["versions"][0]["version"], "1.6.1")
        cache_path.write_text("{broken", encoding="utf-8")
        self.assertIsNone(ver.load_cached_version(cache_path))


if __name__ == "__main__":
    unittest.main(verbosity=2)
