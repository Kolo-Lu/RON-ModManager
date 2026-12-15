#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""核心逻辑测试：python test_ron_mod_manager.py"""

import os
import shutil
import unittest
import uuid
import zipfile
from pathlib import Path
from unittest import mock

import ron_mod_manager as rmm

TEST_TMP_ROOT = Path(__file__).resolve().parent / ".testtmp"


class RonModManagerTests(unittest.TestCase):
    def setUp(self):
        TEST_TMP_ROOT.mkdir(parents=True, exist_ok=True)
        self.tmp = TEST_TMP_ROOT / f"run_{os.getpid()}_{uuid.uuid4().hex[:8]}"
        self.tmp.mkdir()
        self.game = self.tmp / "Game" / "Ready Or Not"
        (self.game / "ReadyOrNot" / "Content" / "Paks").mkdir(parents=True)
        (self.game / "ReadyOrNot" / "Binaries" / "Win64").mkdir(parents=True)
        (self.game / "ReadyOrNot.exe").write_bytes(b"stub")
        self.data = self.tmp / "data"
        self.mgr = rmm.RonModManager(game_dir=self.game, data_dir=self.data)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def make_zip(self, name, files):
        path = self.tmp / name
        with zipfile.ZipFile(path, "w") as zf:
            for rel, content in files.items():
                zf.writestr(rel, content)
        return path

    # ---- 目录识别 ---------------------------------------------------------
    def test_custom_data_dir_config(self):
        appdata = self.tmp / "appdata"
        local = self.tmp / "localappdata"
        with mock.patch.dict(
            os.environ,
            {
                "APPDATA": str(appdata),
                "LOCALAPPDATA": str(local),
                "RONMM_DATA_DIR": "",
            },
            clear=False,
        ):
            default = local / "RONModManager"
            self.assertEqual(rmm.default_data_dir(), default)
            custom = self.tmp / "custom data"
            rmm.write_data_dir_config(custom)
            self.assertEqual(rmm.default_data_dir(), custom.resolve())
            self.assertTrue(rmm.data_dir_config_path().is_file())
            rmm.write_data_dir_config(None)
            self.assertFalse(rmm.data_dir_config_path().exists())
            self.assertEqual(rmm.default_data_dir(), default)

    def test_scan_untracked_mods(self):
        mods_dir = self.game / "ReadyOrNot" / "Content" / "Paks" / "~mods"
        (mods_dir / "FolderMod" / "sub").mkdir(parents=True)
        (mods_dir / "PakOne.pak").write_bytes(b"pak")
        (mods_dir / "PakOne.utoc").write_bytes(b"utoc")
        (mods_dir / "FolderMod" / "one.bank").write_bytes(b"bank")
        (mods_dir / "FolderMod" / "sub" / "two.ogg").write_bytes(b"ogg")

        groups = self.mgr.scan_untracked_mods()
        by_name = {group["name"]: group for group in groups}
        self.assertEqual(set(by_name), {"PakOne", "FolderMod"})
        self.assertEqual(len(by_name["PakOne"]["files"]), 2)
        self.assertEqual(len(by_name["FolderMod"]["files"]), 2)
        self.assertEqual(by_name["PakOne"]["kind"], "PAK")
        self.assertEqual(by_name["FolderMod"]["kind"], "FMOD + 语音")

        added = self.mgr.adopt_untracked_mods(["file:pakone"])
        self.assertEqual(len(added), 1)
        self.assertEqual(added[0]["name"], "PakOne")
        self.assertEqual(self.mgr.get_mod(added[0]["id"])["name"], "PakOne")

        remaining = self.mgr.scan_untracked_mods()
        self.assertEqual([group["name"] for group in remaining], ["FolderMod"])
        self.mgr.set_enabled(added[0]["id"], False)
        self.assertFalse((mods_dir / "PakOne.pak").exists())
        self.assertTrue(
            (self.data / "stash" / added[0]["id"] / "ReadyOrNot" / "Content" /
             "Paks" / "~mods" / "PakOne.pak").is_file()
        )

    def test_normalize_game_dir(self):
        self.assertEqual(rmm.RonModManager.normalize_game_dir(self.game), self.game.resolve())
        # 用户选了 ReadyOrNot 子目录也能自动上移
        self.assertEqual(
            rmm.RonModManager.normalize_game_dir(self.game / "ReadyOrNot"), self.game.resolve()
        )
        self.assertIsNone(rmm.RonModManager.normalize_game_dir(self.tmp))

    # ---- 安装 / 持久化 ----------------------------------------------------
    def test_install_pak_with_anchor(self):
        archive = self.make_zip(
            "Test Mod.zip",
            {
                "TestMod/ReadyOrNot/Content/Paks/~mods/TestMod.pak": b"pak",
                "TestMod/readme.txt": b"hi",
            },
        )
        plan = self.mgr.plan_install(archive)
        self.assertEqual(plan.conflicts, [])
        self.assertEqual(
            [f.rel for f in plan.files], ["ReadyOrNot/Content/Paks/~mods/TestMod.pak"]
        )
        entry = self.mgr.install(plan)
        target = self.game / "ReadyOrNot/Content/Paks/~mods/TestMod.pak"
        self.assertTrue(target.is_file())
        self.assertFalse(plan.staging_dir.exists())
        self.assertEqual(entry["name"], "Test Mod")
        self.assertTrue(entry["enabled"])

        # 重新打开仍能读到记录
        mgr2 = rmm.RonModManager(game_dir=self.game, data_dir=self.data)
        self.assertEqual(len(mgr2.mods), 1)
        self.assertEqual(mgr2.mods[0]["name"], "Test Mod")

    def test_loose_pak_and_paks_folder_redirect(self):
        archive = self.make_zip(
            "mixed.zip",
            {
                "Content/Paks/Alpha.pak": b"a",
                "Loose.pak": b"b",
            },
        )
        plan = self.mgr.plan_install(archive)
        rels = sorted(f.rel for f in plan.files)
        self.assertEqual(
            rels,
            [
                "ReadyOrNot/Content/Paks/~mods/Alpha.pak",
                "ReadyOrNot/Content/Paks/~mods/Loose.pak",
            ],
        )
        self.mgr.install(plan)

        # 直接导入单个 .pak 文件
        single = self.tmp / "Direct.pak"
        single.write_bytes(b"c")
        plan2 = self.mgr.plan_install(single)
        self.assertEqual(
            [f.rel for f in plan2.files], ["ReadyOrNot/Content/Paks/~mods/Direct.pak"]
        )
        self.mgr.install(plan2)
        self.assertTrue((self.game / "ReadyOrNot/Content/Paks/~mods/Direct.pak").is_file())

    def test_kind_defaults_and_binary_skipped(self):
        archive = self.make_zip(
            "audio.zip",
            {
                "voicepack/a.ogg": b"o",
                "sound/foo.bank": b"b",
                "intro.mp4": b"m",
                "ReadyOrNot/Binaries/Win64/foo.dll": b"d",
                "notes.txt": b"t",
            },
        )
        plan = self.mgr.plan_install(archive)
        rels = sorted(f.rel for f in plan.files)
        self.assertEqual(
            rels,
            [
                "ReadyOrNot/Content/FMOD/Desktop/foo.bank",
                "ReadyOrNot/Content/Movies/intro.mp4",
                "ReadyOrNot/Content/VO_MOD/voicepack/a.ogg",
            ],
        )
        self.assertTrue(any("foo.dll" in rel for rel, _ in plan.skipped))
        self.mgr.install(plan)
        self.assertTrue((self.game / "ReadyOrNot/Content/VO_MOD/voicepack/a.ogg").is_file())

    # ---- 冲突 -------------------------------------------------------------
    def test_conflict_with_untracked_file(self):
        mods_dir = self.game / "ReadyOrNot/Content/Paks/~mods"
        mods_dir.mkdir(parents=True)
        (mods_dir / "Taken.pak").write_bytes(b"native/other")
        archive = self.make_zip("conflict.zip", {"Taken.pak": b"x"})
        plan = self.mgr.plan_install(archive)
        self.assertTrue(any("Taken.pak" in c for c in plan.conflicts))
        with self.assertRaises(rmm.ManagerError):
            self.mgr.install(plan)

    def test_conflict_between_mods(self):
        a = self.make_zip("a.zip", {"Same.pak": b"a"})
        self.mgr.install(self.mgr.plan_install(a))
        b = self.make_zip("b.zip", {"Same.pak": b"b"})
        plan = self.mgr.plan_install(b)
        self.assertTrue(any("占用" in c for c in plan.conflicts))
        self.mgr.discard_plan(plan)

    # ---- 禁用 / 启用 / 卸载 -----------------------------------------------
    def test_disable_enable_uninstall(self):
        archive = self.make_zip("t.zip", {"Demo.pak": b"x"})
        entry = self.mgr.install(self.mgr.plan_install(archive))
        mod_id = entry["id"]
        target = self.game / "ReadyOrNot/Content/Paks/~mods/Demo.pak"
        self.assertTrue(target.is_file())

        self.mgr.set_enabled(mod_id, False)
        self.assertFalse(target.exists())
        self.assertTrue((self.data / "stash" / mod_id / "ReadyOrNot/Content/Paks/~mods/Demo.pak").is_file())
        self.assertFalse(self.mgr.get_mod(mod_id)["enabled"])

        self.mgr.set_enabled(mod_id, True)
        self.assertTrue(target.is_file())
        self.assertFalse((self.data / "stash" / mod_id).exists())

        self.mgr.uninstall(mod_id)
        self.assertFalse(target.exists())
        self.assertEqual(self.mgr.mods, [])
        self.assertFalse((self.data / "stash" / mod_id).exists())

    def test_disable_fails_when_file_missing(self):
        archive = self.make_zip("missing.zip", {"Gone.pak": b"x"})
        entry = self.mgr.install(self.mgr.plan_install(archive))
        (self.game / "ReadyOrNot/Content/Paks/~mods/Gone.pak").unlink()
        with self.assertRaises(rmm.ManagerError):
            self.mgr.set_enabled(entry["id"], False)
        self.assertTrue(self.mgr.get_mod(entry["id"])["enabled"])

    # ---- 异常输入 ---------------------------------------------------------
    def test_zip_slip_rejected(self):
        archive = self.make_zip(
            "evil.zip",
            {"../evil.txt": b"bad", "ok.pak": b"ok"},
        )
        with self.assertRaises(rmm.ManagerError):
            self.mgr.plan_install(archive)
        self.assertFalse((self.tmp / "evil.txt").exists())
        # 清理暂存目录
        staging = self.data / "staging"
        if staging.is_dir():
            self.assertEqual(list(staging.iterdir()), [])

    def test_empty_archive_yields_empty_plan(self):
        archive = self.make_zip("empty.zip", {"readme.txt": b"nothing here"})
        plan = self.mgr.plan_install(archive)
        self.assertEqual(plan.files, [])
        self.assertEqual(plan.conflicts, [])
        self.mgr.discard_plan(plan)

    def test_no_game_dir_raises(self):
        mgr = rmm.RonModManager(game_dir=None, data_dir=self.tmp / "otherdata")
        if mgr.game_dir is None:
            with self.assertRaises(rmm.ManagerError):
                mgr.plan_install(self.tmp / "x.pak")

    # ---- 其它游戏目录的库隔离 ---------------------------------------------
    def test_library_isolated_per_game_dir(self):
        archive = self.make_zip("iso.zip", {"Iso.pak": b"x"})
        self.mgr.install(self.mgr.plan_install(archive))
        other_game = self.tmp / "Game2" / "Ready Or Not"
        (other_game / "ReadyOrNot" / "Content" / "Paks").mkdir(parents=True)
        mgr2 = rmm.RonModManager(game_dir=other_game, data_dir=self.data)
        self.assertEqual(mgr2.mods, [])

    def test_attach_nexus_meta_persists(self):
        archive = self.make_zip("nx.zip", {"Nx.pak": b"x"})
        plan = self.mgr.plan_install(archive)
        plan.nexus = {
            "mod_id": 3160,
            "file_id": 9604,
            "page_updated_at": "2026-12-10T19:01:33Z",
            "file_uploaded_at": 1765000000,
        }
        entry = self.mgr.install(plan)
        self.assertEqual(entry["nexus"]["mod_id"], 3160)
        self.assertEqual(entry["nexus"]["file_id"], 9604)

        self.mgr.attach_nexus(entry["id"], {"mod_id": 3160})
        mgr2 = rmm.RonModManager(game_dir=self.game, data_dir=self.data)
        self.assertEqual(mgr2.mods[0]["nexus"]["mod_id"], 3160)
        self.assertNotIn("file_id", mgr2.mods[0]["nexus"])
        with self.assertRaises(rmm.ManagerError):
            self.mgr.attach_nexus(entry["id"], {"file_id": 1})


if __name__ == "__main__":
    unittest.main(verbosity=2)
