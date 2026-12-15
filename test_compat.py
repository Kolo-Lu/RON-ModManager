#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""游戏构建识别、时间筛选、实测记录有效性测试。"""

import os
import shutil
import unittest
import uuid
from pathlib import Path

import ron_compat as compat
from ron_compat import GameBuild

TEST_TMP_ROOT = Path(__file__).resolve().parent / ".testtmp"


class CompatTests(unittest.TestCase):
    def setUp(self):
        TEST_TMP_ROOT.mkdir(parents=True, exist_ok=True)
        self.tmp = TEST_TMP_ROOT / f"compat_{os.getpid()}_{uuid.uuid4().hex[:8]}"
        self.tmp.mkdir()
        self.lib = self.tmp / "SteamLibrary"
        self.game = self.lib / "steamapps" / "common" / "Ready Or Not"
        self.paks = self.game / "ReadyOrNot" / "Content" / "Paks"
        self.paks.mkdir(parents=True)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def write_manifest(self, buildid="27084019", last_updated="1797265304"):
        manifest = self.lib / "steamapps" / "appmanifest_1144200.acf"
        manifest.write_text(
            '"AppState"\n{\n'
            '\t"appid"\t\t"1144200"\n'
            f'\t"buildid"\t\t"{buildid}"\n'
            f'\t"LastUpdated"\t\t"{last_updated}"\n'
            '\t"installdir"\t\t"Ready Or Not"\n',
            encoding="utf-8",
        )

    def test_read_game_build_from_steam_manifest(self):
        self.write_manifest()
        build = compat.read_game_build(self.game)
        self.assertEqual(build.build_id, "27084019")
        self.assertEqual(build.updated_ts, 1797265304)
        self.assertEqual(build.source, "steam")
        self.assertEqual(build.key, "steam:27084019")
        self.assertTrue(build.valid)
        data = build.to_dict()
        self.assertEqual(data["build_id"], "27084019")
        self.assertTrue(data["valid"])

    def test_read_game_build_falls_back_to_stock_paks(self):
        pak = self.paks / "pakchunk0-Windows.pak"
        pak.write_bytes(b"")
        stamp = 1780000000
        os.utime(pak, (stamp, stamp))
        # 非 stock 文件不应影响构建时间
        mod = self.paks / "pakchunk99-Mods-Test_P.pak"
        mod.write_bytes(b"")
        os.utime(mod, (stamp + 500, stamp + 500))
        build = compat.read_game_build(self.game)
        self.assertEqual(build.build_id, "")
        self.assertEqual(build.updated_ts, stamp)
        self.assertEqual(build.source, "paks")
        self.assertEqual(build.key, f"time:{stamp}")

    def test_missing_build_info(self):
        build = compat.read_game_build(self.game)
        self.assertEqual(build.source, "unknown")
        self.assertFalse(build.valid)
        result = compat.evaluate_times(build, file_ts=1790000000)
        self.assertEqual(result["status"], "unknown")
        self.assertEqual(result["tone"], "gray")

    def test_official_version_basis(self):
        base = GameBuild(str(self.game), "100", 1_800_000_000, "steam")
        self.assertEqual(base.compat_basis, "local")
        self.assertEqual(base.compat_ts, 1_800_000_000)
        official = {
            "version": "1.2.3",
            "title": "Ready or Not v1.2.3 Changelog",
            "release_ts": 1_799_000_000,
            "url": "https://example.invalid/announcement",
            "fetched_at": 1_800_100_000,
        }
        attached = compat.attach_official_version(base, official)
        self.assertEqual(attached.official_version, "1.2.3")
        self.assertEqual(attached.compat_basis, "official")
        self.assertEqual(attached.compat_ts, 1_799_000_000)
        result = compat.evaluate_times(attached, file_ts=1_799_500_000)
        self.assertEqual(result["status"], "likely")
        self.assertTrue(any("官方版本 v1.2.3" in r for r in result["reasons"]))
        data = attached.to_dict()
        self.assertEqual(data["official"]["version"], "1.2.3")
        self.assertEqual(data["compat_basis"], "official")
        self.assertEqual(data["updated_ts"], 1_800_000_000)

        # 本机 Steam 记录早于官方最新版本发布日 → 只提醒，并退回本机记录时间
        old_local = GameBuild(str(self.game), "99", 1_798_000_000, "steam")
        old_attached = compat.attach_official_version(old_local, official)
        self.assertEqual(old_attached.compat_basis, "local_before_official")
        self.assertEqual(old_attached.compat_ts, 1_798_000_000)
        result2 = compat.evaluate_times(old_attached, file_ts=1_799_500_000)
        self.assertTrue(any("可能尚未更新" in r for r in result2["reasons"]))

        # 非 Steam 构建不能把官方发布日期当成本机构建日期
        paks = GameBuild(str(self.game), "", 1_800_000_000, "paks")
        paks_attached = compat.attach_official_version(paks, official)
        self.assertEqual(paks_attached.compat_basis, "local")
        self.assertEqual(paks_attached.compat_ts, 1_800_000_000)
        self.assertEqual(compat.attach_official_version(base, None), base)

        target = {
            "version": "1.1.0",
            "title": "Ready or Not v1.1.0 Changelog",
            "release_ts": 1_798_500_000,
            "url": "https://example.invalid/old",
        }
        targeted = compat.attach_version_target(attached, target)
        self.assertEqual(targeted.compat_basis, "target")
        self.assertEqual(targeted.compat_ts, 1_798_500_000)
        self.assertEqual(targeted.target_version, "1.1.0")
        self.assertEqual(targeted.official_version, "1.2.3")
        result3 = compat.evaluate_times(targeted, file_ts=1_799_500_000)
        self.assertTrue(any("所选版本 v1.1.0" in r for r in result3["reasons"]))
        data3 = targeted.to_dict()
        self.assertEqual(data3["target"]["version"], "1.1.0")
        self.assertEqual(data3["compat_basis"], "target")

    def test_evaluate_times(self):
        build = GameBuild(str(self.game), "100", 1_800_000_000, "steam")
        newer = compat.evaluate_times(build, file_ts=1_800_000_000 + 3600)
        self.assertEqual(newer["status"], "likely")
        self.assertEqual(newer["label"], "较可能兼容")
        self.assertTrue(any("晚于" in r for r in newer["reasons"]))

        older = compat.evaluate_times(build, file_ts=1_800_000_000 - 10 * 86400)
        self.assertEqual(older["status"], "test")
        self.assertEqual(older["tone"], "amber")
        self.assertEqual(older["days_behind"], 10)
        self.assertTrue(any("早约 10 天" in r for r in older["reasons"]))

        # 页面在游戏更新后改过，但文件较旧：仍不能判成兼容
        page_new = compat.evaluate_times(
            build, page_updated_ts=1_800_000_000 + 100, file_ts=1_800_000_000 - 100
        )
        self.assertEqual(page_new["status"], "test")
        self.assertTrue(any("只是说明更新" in r for r in page_new["reasons"]))

        page_only = compat.evaluate_times(build, page_updated_ts=1_800_000_000 - 5 * 86400)
        self.assertEqual(page_only["status"], "test")
        self.assertEqual(page_only["days_behind"], 5)

    def test_summarize_linked_and_unlinked(self):
        build = GameBuild(str(self.game), "100", 1_800_000_000, "steam")
        meta = {
            "mod_id": 3160,
            "file_id": 9604,
            "page_updated_at": "2026-12-10T19:01:33Z",
            "file_uploaded_at": 1_800_000_000 - 100,
        }
        linked = compat.summarize(build, nexus_meta=meta)
        self.assertTrue(linked["linked"])
        self.assertEqual(linked["status"], "test")

        unlinked = compat.summarize(build, nexus_meta=None)
        self.assertFalse(unlinked["linked"])
        self.assertEqual(unlinked["status"], "unlinked")

    def test_test_record_validity_and_override(self):
        build = GameBuild(str(self.game), "100", 1_800_000_000, "steam")
        meta = {"mod_id": 3160, "file_id": 9604}
        record = {
            "result": "ok",
            "build_id": "100",
            "build_key": "steam:100",
            "nexus_file_id": 9604,
            "tested_at": "2026-12-15T12:00:00+08:00",
        }
        self.assertEqual(compat.test_is_current(record, build, meta), (True, ""))
        summary = compat.summarize(build, nexus_meta=meta, test_record=record)
        self.assertEqual(summary["status"], "tested_ok")
        self.assertEqual(summary["label"], "启动实测通过")

        # 游戏构建变了 → 旧结果失效
        new_build = GameBuild(str(self.game), "101", 1_800_000_100, "steam")
        ok, reason = compat.test_is_current(record, new_build, meta)
        self.assertFalse(ok)
        self.assertIn("游戏已更新", reason)
        stale = compat.summarize(new_build, nexus_meta=meta, test_record=record)
        self.assertNotIn(stale["status"], ("tested_ok", "tested_failed"))
        self.assertIsNotNone(stale["test"])
        self.assertFalse(stale["test"]["valid"])

        # 安装的文件变了 → 旧结果失效
        meta2 = {"mod_id": 3160, "file_id": 9999}
        ok, reason = compat.test_is_current(record, build, meta2)
        self.assertFalse(ok)
        self.assertIn("模组文件已变化", reason)

        # 未关联 N 网时（记录里也没有 N 网文件 ID）也能保留实测记录
        record_unlinked = dict(record)
        record_unlinked["nexus_file_id"] = None
        summary_unlinked = compat.summarize(build, nexus_meta=None, test_record=record_unlinked)
        self.assertTrue(summary_unlinked["test"]["valid"])
        self.assertEqual(summary_unlinked["status"], "tested_ok")


if __name__ == "__main__":
    unittest.main(verbosity=2)
