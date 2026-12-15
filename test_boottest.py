#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""启动实测控制器测试（使用假的游戏进程，不真的启动 Ready or Not）。"""

import os
import shutil
import unittest
import uuid
import zipfile
from pathlib import Path

import ron_compat as compat
import ron_mod_manager as rmm
from ron_boottest import BootTestController, BootTestError
from ron_compat import GameBuild

TEST_TMP_ROOT = Path(__file__).resolve().parent / ".testtmp"


class FakeGameOps:
    def __init__(self, build):
        self.build = build
        self.running = False
        self.launches = 0
        self.crashes: list[str] = []
        self.errors: list[str] = []

    def is_running(self):
        return self.running

    def launch(self):
        if self.running:
            raise BootTestError("already running")
        self.launches += 1
        self.running = True
        return "steam://rungameid/1144200"

    def crash_folders_since(self, since_ts):
        return list(self.crashes)

    def log_errors(self):
        return list(self.errors)


class BootTestTests(unittest.TestCase):
    def setUp(self):
        TEST_TMP_ROOT.mkdir(parents=True, exist_ok=True)
        self.tmp = TEST_TMP_ROOT / f"boot_{os.getpid()}_{uuid.uuid4().hex[:8]}"
        self.tmp.mkdir()
        self.game = self.tmp / "Ready Or Not"
        (self.game / "ReadyOrNot" / "Content" / "Paks").mkdir(parents=True)
        (self.game / "ReadyOrNot" / "Binaries" / "Win64").mkdir(parents=True)
        self.data = self.tmp / "data"
        self.manager = rmm.RonModManager(game_dir=self.game, data_dir=self.data)
        self.build = GameBuild(str(self.game), "27084019", 1797265304, "steam")
        self.ops = FakeGameOps(self.build)
        self.session_path = self.data / "compat_session.json"

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def install_zip(self, name, files):
        archive = self.tmp / f"{name}.zip"
        with zipfile.ZipFile(archive, "w") as zf:
            for rel, content in files.items():
                zf.writestr(rel, content)
        return self.manager.install(self.manager.plan_install(archive, name=name))

    def make_controller(self):
        return BootTestController(
            self.manager,
            game_ops=self.ops,
            session_path=self.session_path,
            monitor_interval=3600,
        )

    def test_start_mark_restore(self):
        mod_a = self.install_zip("A", {"A.pak": b"a"})
        mod_b = self.install_zip("B", {"B.pak": b"b"})
        # 先把 B 禁用，测试旧的启用状态会被恢复
        self.manager.set_enabled(mod_b["id"], False)
        self.manager.attach_nexus(
            mod_b["id"],
            {
                "mod_id": 3160,
                "file_id": 9604,
                "name": "B",
                "page_updated_at": "2026-12-10T19:01:33Z",
                "file_uploaded_at": 1765000000,
            },
        )
        controller = self.make_controller()
        try:
            status = controller.start(mod_b["id"])
            self.assertTrue(status["active"])
            self.assertEqual(status["phase"], "launched")
            self.assertTrue(status["running"])
            self.assertEqual(self.ops.launches, 1)
            # 隔离：只启用 B
            self.assertFalse(self.manager.get_mod(mod_a["id"])["enabled"])
            self.assertTrue(self.manager.get_mod(mod_b["id"])["enabled"])
            self.assertTrue(self.session_path.is_file())

            # 测试期间不能重复开启
            with self.assertRaises(BootTestError):
                controller.start(mod_a["id"])

            # 模拟崩溃线索与日志线索
            self.ops.crashes = ["Crash_2026"]
            self.ops.errors = ["Failed to mount pak"]
            live = controller.status()
            self.assertTrue(live["crash_detected"])
            self.assertIn("Crash_2026", live["crash_folders"])
            self.assertTrue(live["log_errors"])
            self.ops.crashes = []
            self.ops.errors = []

            marked = controller.mark("ok")
            self.assertEqual(marked["result"]["result"], "ok")
            self.assertEqual(marked["result"]["nexus_file_id"], 9604)
            self.assertEqual(marked["result"]["build_key"], "steam:27084019")
            self.assertEqual(marked["status"]["phase"], "marked")

            records = compat.load_test_records(self.manager)
            self.assertIn(mod_b["id"], records)
            self.assertEqual(records[mod_b["id"]]["result"], "ok")
            # 游戏还在运行，不能恢复
            with self.assertRaises(BootTestError):
                controller.restore()
            self.ops.running = False
            restored = controller.restore()
            self.assertFalse(restored["active"])
            self.assertFalse(controller.active)
            self.assertFalse(self.session_path.exists())
            # 原来的启用状态恢复：A 启用、B 禁用
            self.assertTrue(self.manager.get_mod(mod_a["id"])["enabled"])
            self.assertFalse(self.manager.get_mod(mod_b["id"])["enabled"])
            # 当前构建下记录有效
            meta = self.manager.get_mod(mod_b["id"])["nexus"]
            self.assertEqual(compat.test_is_current(records[mod_b["id"]], self.build, meta), (True, ""))
        finally:
            controller.stop()

    def test_untracked_file_blocks_start(self):
        mod_a = self.install_zip("A", {"A.pak": b"a"})
        mods_dir = self.game / "ReadyOrNot" / "Content" / "Paks" / "~mods"
        (mods_dir / "manual.pak").write_bytes(b"manual")
        controller = self.make_controller()
        try:
            with self.assertRaises(BootTestError) as ctx:
                controller.start(mod_a["id"])
            self.assertIn("manual.pak", str(ctx.exception))
            self.assertEqual(self.ops.launches, 0)
            self.assertTrue(self.manager.get_mod(mod_a["id"])["enabled"])
            self.assertFalse(controller.active)
        finally:
            controller.stop()

    def test_group_start_mark_restore(self):
        mod_a = self.install_zip("A", {"A.pak": b"a"})
        mod_b = self.install_zip("B", {"B.pak": b"b"})
        self.manager.set_enabled(mod_b["id"], False)
        controller = self.make_controller()
        try:
            status = controller.start_group([mod_a["id"], mod_b["id"]])
            self.assertTrue(status["active"])
            self.assertEqual(status["mode"], "group")
            self.assertEqual(status["mod_count"], 2)
            self.assertEqual(status["phase"], "launched")
            self.assertTrue(self.manager.get_mod(mod_a["id"])["enabled"])
            self.assertTrue(self.manager.get_mod(mod_b["id"])["enabled"])
            self.assertEqual(self.ops.launches, 1)

            marked = controller.mark("ok")
            self.assertEqual(marked["result"]["mode"], "group")
            self.assertEqual(marked["result"]["result"], "ok")
            records = compat.load_test_records(self.manager)
            self.assertIn(compat.GROUP_TEST_KEY, records)
            self.assertEqual(set(records[compat.GROUP_TEST_KEY]["mod_ids"]), {mod_a["id"], mod_b["id"]})
            self.assertNotIn(mod_a["id"], records)
            self.assertNotIn(mod_b["id"], records)

            self.ops.running = False
            restored = controller.restore()
            self.assertFalse(restored["active"])
            self.assertTrue(self.manager.get_mod(mod_a["id"])["enabled"])
            self.assertFalse(self.manager.get_mod(mod_b["id"])["enabled"])
        finally:
            controller.stop()

    def test_cancel_restores_without_record(self):
        mod_a = self.install_zip("A", {"A.pak": b"a"})
        mod_b = self.install_zip("B", {"B.pak": b"b"})
        controller = self.make_controller()
        try:
            controller.start(mod_a["id"])
            self.assertFalse(self.manager.get_mod(mod_b["id"])["enabled"])
            self.ops.running = False
            result = controller.cancel()
            self.assertFalse(result["active"])
            self.assertEqual(self.manager.get_mod(mod_a["id"])["enabled"], True)
            self.assertEqual(self.manager.get_mod(mod_b["id"])["enabled"], True)
            self.assertEqual(compat.load_test_records(self.manager), {})
        finally:
            controller.stop()

    def test_resume_launched_session_restores(self):
        mod_a = self.install_zip("A", {"A.pak": b"a"})
        mod_b = self.install_zip("B", {"B.pak": b"b"})
        self.manager.set_enabled(mod_b["id"], False)
        controller = self.make_controller()
        try:
            controller.start(mod_a["id"])
            controller.stop()  # 模拟服务进程退出；会话文件应保留
            self.assertTrue(self.session_path.is_file())
        finally:
            controller.stop()

        # 新控制器加载会话：游戏已不在运行，应恢复快照并清理会话
        new_ops = FakeGameOps(self.build)
        resumed = BootTestController(
            self.manager,
            game_ops=new_ops,
            session_path=self.session_path,
            monitor_interval=3600,
        )
        try:
            self.assertFalse(resumed.active)
            self.assertFalse(self.session_path.exists())
            # 原状态：A 启用，B 禁用
            self.assertTrue(self.manager.get_mod(mod_a["id"])["enabled"])
            self.assertFalse(self.manager.get_mod(mod_b["id"])["enabled"])
        finally:
            resumed.stop()


if __name__ == "__main__":
    unittest.main(verbosity=2)
