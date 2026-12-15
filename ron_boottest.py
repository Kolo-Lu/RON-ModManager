#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Ready or Not “启动实测”状态机（RON 专用）。

流程：
  1. 检查游戏未运行、没有未管理的 ~mods 文件；
  2. 记录所有模组的启用状态，暂时只启用被测模组；
  3. 通过 Steam 启动 Ready or Not；
  4. 用户在页面里确认“进到主菜单”或“启动失败”；
  5. 用户关闭游戏后，把之前的状态原样恢复。

结果绑定当前游戏构建和 N 网文件 ID；游戏或文件一变，旧结果自动失效。
任何一步失败都会尽量恢复原来的启用状态。测试期间请不要关闭本程序。
"""
from __future__ import annotations

import logging
import os
import re
import subprocess
import threading
import time
import uuid
from datetime import datetime
from pathlib import Path
from typing import Optional

from ron_compat import (
    GROUP_TEST_KEY,
    GameBuild,
    read_game_build,
    save_test_record,
    untracked_mod_files,
)
from ron_mod_manager import ManagerError, RonModManager

CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
STEAM_RUN_URI = "steam://rungameid/1144200"


class BootTestError(ManagerError):
    """启动实测相关的用户可读错误。"""


class GameOps:
    """真实的 Windows 游戏操作；测试里可以替换成假实现。"""

    def __init__(self, game_dir, build: Optional[GameBuild] = None):
        self.game_dir = Path(game_dir)
        self.build = build or read_game_build(self.game_dir)
        self.local_saved = Path(os.environ.get("LOCALAPPDATA", "")) / "ReadyOrNot" / "Saved"
        self.log_path = self.local_saved / "Logs" / "ReadyOrNot.log"
        self.crashes_dir = self.local_saved / "Crashes"
        self.exe_names = self._find_exe_names()
        self.use_steam = self.build.source == "steam" and bool(self.build.build_id)

    def _find_exe_names(self) -> set[str]:
        names: set[str] = set()
        w64 = self.game_dir / "ReadyOrNot" / "Binaries" / "Win64"
        try:
            for path in w64.glob("*Shipping*.exe"):
                names.add(path.name.casefold())
                names.add(path.stem.casefold())
        except OSError:
            pass
        for extra in ("ReadyOrNotSteam-Win64-Shipping", "ReadyOrNot-Win64-Shipping"):
            names.add(extra.casefold() + ".exe")
            names.add(extra.casefold())
        return names

    @staticmethod
    def _process_names() -> set[str]:
        if os.name != "nt":
            return set()
        try:
            proc = subprocess.run(
                ["tasklist", "/FO", "CSV", "/NH"],
                capture_output=True,
                timeout=15,
                creationflags=CREATE_NO_WINDOW,
            )
        except Exception as exc:  # noqa: BLE001
            logging.warning("tasklist failed: %s", exc)
            return set()
        try:
            text = proc.stdout.decode("mbcs", errors="ignore")
        except LookupError:
            text = proc.stdout.decode("utf-8", errors="ignore")
        names: set[str] = set()
        for line in text.splitlines():
            line = line.strip()
            if not line.startswith('"'):
                continue
            first = line.split('","', 1)[0].strip('"').strip()
            if first:
                names.add(first.casefold())
        return names

    def is_running(self) -> bool:
        names = self._process_names()
        return bool(names & self.exe_names)

    def launch(self) -> str:
        if self.is_running():
            raise BootTestError("Ready or Not 已经在运行，请先关闭游戏。")
        if self.use_steam:
            try:
                os.startfile(STEAM_RUN_URI)  # type: ignore[attr-defined]
            except OSError as exc:
                raise BootTestError(f"无法通过 Steam 启动游戏：{exc}") from exc
            return STEAM_RUN_URI
        w64 = self.game_dir / "ReadyOrNot" / "Binaries" / "Win64"
        candidates = sorted(w64.glob("*Shipping*.exe")) if w64.is_dir() else []
        exe = candidates[0] if candidates else self.game_dir / "ReadyOrNot.exe"
        if not exe.is_file():
            raise BootTestError("找不到 Ready or Not 的启动程序（Steam 清单也缺失）。")
        try:
            os.startfile(str(exe))  # type: ignore[attr-defined]
        except OSError as exc:
            raise BootTestError(f"无法启动游戏：{exc}") from exc
        return str(exe)

    def crash_folders_since(self, since_ts: float) -> list[str]:
        if not self.crashes_dir.is_dir():
            return []
        found: list[str] = []
        try:
            for entry in self.crashes_dir.iterdir():
                if not entry.is_dir():
                    continue
                try:
                    if entry.stat().st_mtime >= (since_ts - 5):
                        found.append(entry.name)
                except OSError:
                    pass
        except OSError:
            pass
        return sorted(found)[:6]

    def log_errors(self, limit: int = 6) -> list[str]:
        if not self.log_path.is_file():
            return []
        try:
            size = self.log_path.stat().st_size
            with self.log_path.open("rb") as fh:
                fh.seek(max(0, size - 260_000))
                text = fh.read().decode("utf-8", errors="ignore")
        except OSError:
            return []
        pattern = re.compile(
            r"(Fatal error|Unhandled Exception|Assertion failed|"
            r"Failed to (?:load|mount|open)|corrupt|pak.*(?:error|fail)|~mods)",
            re.IGNORECASE,
        )
        hits: list[str] = []
        seen: set[str] = set()
        for line in text.splitlines():
            if not pattern.search(line):
                continue
            clean = line.strip()
            if len(clean) > 320:
                clean = clean[:320] + "…"
            if clean and clean not in seen:
                seen.add(clean)
                hits.append(clean)
        return hits[-limit:]


class BootTestController:
    def __init__(
        self,
        manager: RonModManager,
        *,
        game_ops: Optional[GameOps] = None,
        lock=None,
        session_path: Optional[Path] = None,
        monitor_interval: float = 1.5,
    ):
        self.manager = manager
        self.lock = lock or threading.RLock()
        self.game_ops = game_ops or GameOps(manager.game_dir)
        self.session_path = Path(session_path) if session_path else manager.data_dir / "compat_session.json"
        self.monitor_interval = monitor_interval
        self.session: Optional[dict] = None
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._resume_existing()

    # ---- 生命周期 ---------------------------------------------------------- #
    @property
    def active(self) -> bool:
        return self.session is not None

    def _start_monitor(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._monitor_loop, daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()

    def _monitor_loop(self) -> None:
        while not self._stop.is_set():
            with self.lock:
                if self.session is None:
                    break
                if self.session.get("phase") in ("marked", "restoring"):
                    try:
                        running = self.game_ops.is_running()
                    except Exception:  # noqa: BLE001
                        running = True
                    if not running:
                        self._restore_locked()
            self._stop.wait(self.monitor_interval)

    def _resume_existing(self) -> None:
        if not self.session_path.is_file():
            return
        data = self.manager._read_json(self.session_path, None)  # noqa: SLF001
        if not isinstance(data, dict) or not isinstance(data.get("snapshot"), list):
            return
        try:
            session_game = Path(str(data.get("game_dir") or ""))
            manager_game = Path(str(self.manager.game_dir or ""))
            if not manager_game or session_game.resolve() != manager_game.resolve():
                logging.warning("compat_session 属于另一个游戏目录，暂不恢复：%s", session_game)
                return
        except OSError:
            return
        self.session = data
        phase = self.session.get("phase")
        try:
            running = self.game_ops.is_running()
        except Exception:  # noqa: BLE001
            running = False
        if phase == "prepared":
            if running:
                self.session["phase"] = "launched"
                self.session["launched_at"] = int(time.time())
                self._save_session()
                self._start_monitor()
            else:
                self._restore_locked()
        elif phase == "launched":
            if running:
                self._start_monitor()
            else:
                # 上次没来得及标记结果就退出了：恢复原状态，不记结果
                self._restore_locked()
        elif phase in ("marked", "restoring"):
            if not running:
                self._restore_locked()
            if self.session is not None:
                self._start_monitor()
        else:
            logging.warning("未知的 compat_session phase: %s", phase)
            self.session = None

    # ---- 持久化 ------------------------------------------------------------ #
    def _save_session(self) -> None:
        if self.session is None:
            return
        self.manager._write_json(self.session_path, self.session)  # noqa: SLF001

    def _delete_session_file(self) -> None:
        try:
            self.session_path.unlink()
        except OSError:
            pass

    def _release_session(self) -> None:
        self.session = None
        self._delete_session_file()

    # ---- 模组状态快照 ------------------------------------------------------ #
    def _apply_snapshot(self, snapshot: list[dict]) -> list[str]:
        errors: list[str] = []
        for item in snapshot:
            mod_id = item.get("id")
            want = bool(item.get("enabled"))
            mod = self.manager.get_mod(mod_id)
            if mod is None:
                continue
            if bool(mod.get("enabled")) == want:
                continue
            try:
                self.manager.set_enabled(mod_id, want)
            except Exception as exc:  # noqa: BLE001
                errors.append(f"{mod.get('name')}: {exc}")
        return errors

    def _restore_locked(self) -> bool:
        if self.session is None:
            return True
        errors = self._apply_snapshot(self.session.get("snapshot") or [])
        if errors:
            self.session["phase"] = "restoring"
            self.session["restore_error"] = "\n".join(errors[:6])
            self._save_session()
            return False
        logging.info("boot test restored %d mod states", len(self.session.get("snapshot") or []))
        self._release_session()
        return True

    # ---- 对外操作 ---------------------------------------------------------- #
    def status(self) -> dict:
        with self.lock:
            if self.session is None:
                return {"active": False}
            session = self.session
            phase = session.get("phase")
            try:
                running = self.game_ops.is_running()
            except Exception:  # noqa: BLE001
                running = False
            launched_at = int(session.get("launched_at") or 0)
            crash_folders: list[str] = []
            log_errors: list[str] = []
            if phase == "launched" and launched_at:
                try:
                    crash_folders = self.game_ops.crash_folders_since(launched_at)
                except Exception:  # noqa: BLE001
                    crash_folders = []
                try:
                    log_errors = self.game_ops.log_errors()
                except Exception:  # noqa: BLE001
                    log_errors = []
            now = int(time.time())
            mod_ids = list(session.get("mod_ids") or [])
            if not mod_ids and session.get("mod_id"):
                mod_ids = [session.get("mod_id")]
            return {
                "active": True,
                "test_id": session.get("test_id"),
                "phase": phase,
                "mode": session.get("mode") or "single",
                "mod_id": session.get("mod_id"),
                "mod_ids": mod_ids,
                "mod_count": len(mod_ids),
                "mod_names": list(session.get("mod_names") or []),
                "mod_name": session.get("mod_name"),
                "build_id": session.get("build_id"),
                "game_key": session.get("game_key"),
                "game_updated_ts": session.get("game_updated_ts"),
                "created_at": session.get("created_at"),
                "launched_at": launched_at,
                "elapsed_sec": max(0, now - launched_at) if launched_at else 0,
                "running": running,
                "crash_folders": crash_folders,
                "crash_detected": bool(crash_folders),
                "log_errors": log_errors,
                "marked": session.get("marked"),
                "restore_error": session.get("restore_error") or "",
                "snapshot_count": len(session.get("snapshot") or []),
                "can_restore": not running,
            }

    def _start_locked(self, targets: list[dict], mode: str) -> dict:
        if self.session is not None:
            raise BootTestError("还有一次启动实测没有结束，请先完成或恢复它。")
        if not self.manager.game_dir:
            raise BootTestError("还没有设置 Ready or Not 游戏目录。")
        if self.game_ops.is_running():
            raise BootTestError("Ready or Not 正在运行，请先关闭游戏再开始检测。")
        build = self.game_ops.build or read_game_build(self.manager.game_dir)
        if not build.valid:
            raise BootTestError(
                "无法识别当前 Ready or Not 的版本构建（找不到 Steam 清单或游戏 pak），"
                "不能记录可信的实测结果。"
            )
        untracked = untracked_mod_files(self.manager)
        if untracked:
            preview = "\n".join(untracked[:6])
            more = f"\n… 另有 {len(untracked) - 6} 个" if len(untracked) > 6 else ""
            raise BootTestError(
                "~mods 里有不归本工具管理的文件，隔离测试会被它们干扰。请先手动移出：\n"
                + preview + more
            )

        mod_ids = [mod["id"] for mod in targets]
        mod_names = [str(mod.get("name") or "") for mod in targets]
        if mode == "group":
            mod_id = ""
            mod_name = f"{len(targets)} 个模组（组合）"
        else:
            mod_id = mod_ids[0]
            mod_name = mod_names[0]
        snapshot = [
            {"id": m["id"], "enabled": bool(m.get("enabled"))}
            for m in self.manager.mods
        ]
        wanted = set(mod_ids)
        try:
            for mod in list(self.manager.mods):
                want = mod["id"] in wanted
                if bool(mod.get("enabled")) != want:
                    self.manager.set_enabled(mod["id"], want)
        except Exception as exc:  # noqa: BLE001
            self._apply_snapshot(snapshot)
            raise BootTestError(f"切换模组状态失败，已尝试恢复：{exc}") from exc

        now = int(time.time())
        self.session = {
            "test_id": uuid.uuid4().hex,
            "game_dir": str(self.manager.game_dir),
            "game_key": build.key,
            "build_id": build.build_id,
            "game_updated_ts": build.updated_ts,
            "mode": mode,
            "mod_id": mod_id,
            "mod_ids": mod_ids,
            "mod_names": mod_names,
            "mod_name": mod_name,
            "created_at": now,
            "launched_at": 0,
            "phase": "prepared",
            "snapshot": snapshot,
            "marked": None,
            "restore_error": "",
        }
        self._save_session()
        try:
            self.game_ops.launch()
        except Exception as exc:  # noqa: BLE001
            errors = self._apply_snapshot(snapshot)
            self._release_session()
            extra = ("；恢复时又遇到：" + "；".join(errors[:3])) if errors else ""
            raise BootTestError(f"启动游戏失败，已恢复原来的模组状态{extra}：{exc}") from exc
        self.session["phase"] = "launched"
        self.session["launched_at"] = int(time.time())
        self._save_session()
        self._start_monitor()
        return self.status()

    def start(self, mod_id: str) -> dict:
        with self.lock:
            target = self.manager.get_mod(mod_id)
            if target is None:
                raise BootTestError("找不到这个模组。")
            return self._start_locked([target], "single")

    def start_group(self, mod_ids: list[str]) -> dict:
        with self.lock:
            targets = []
            seen = set()
            for raw in mod_ids or []:
                mid = str(raw or "")
                if not mid or mid in seen:
                    continue
                seen.add(mid)
                mod = self.manager.get_mod(mid)
                if mod is None:
                    raise BootTestError("找不到所选模组，请刷新列表后重试。")
                targets.append(mod)
            if not targets:
                raise BootTestError("请先选择至少一个模组。")
            return self._start_locked(targets, "group")

    def mark(self, result: str) -> dict:
        if result not in ("ok", "failed"):
            raise BootTestError("实测结果只能是 ok 或 failed。")
        with self.lock:
            if self.session is None:
                raise BootTestError("当前没有正在进行的启动实测。")
            if self.session.get("phase") != "launched":
                raise BootTestError("当前阶段不能标记实测结果。")
            mode = self.session.get("mode") or "single"
            if mode == "group":
                record = {
                    "result": result,
                    "tested_at": datetime.now().astimezone().isoformat(timespec="seconds"),
                    "build_id": self.session.get("build_id") or "",
                    "build_key": self.session.get("game_key") or "",
                    "game_updated_ts": int(self.session.get("game_updated_ts") or 0),
                    "mode": "group",
                    "mod_ids": list(self.session.get("mod_ids") or []),
                    "mod_names": list(self.session.get("mod_names") or []),
                    "mod_name": self.session.get("mod_name") or "",
                }
                save_test_record(self.manager, GROUP_TEST_KEY, record)
            else:
                mod = self.manager.get_mod(self.session.get("mod_id", ""))
                if mod is None:
                    raise BootTestError("模组记录已不存在，无法保存实测结果。")
                nexus = mod.get("nexus") if isinstance(mod.get("nexus"), dict) else {}
                record = {
                    "result": result,
                    "tested_at": datetime.now().astimezone().isoformat(timespec="seconds"),
                    "build_id": self.session.get("build_id") or "",
                    "build_key": self.session.get("game_key") or "",
                    "game_updated_ts": int(self.session.get("game_updated_ts") or 0),
                    "mod_name": self.session.get("mod_name") or "",
                    "nexus_mod_id": nexus.get("mod_id"),
                    "nexus_file_id": nexus.get("file_id"),
                }
                save_test_record(self.manager, self.session["mod_id"], record)
            self.session["marked"] = record
            self.session["phase"] = "marked"
            self._save_session()
            logging.info("boot test marked %s as %s", self.session.get("mod_name"), result)
            return {"status": self.status(), "result": record}

    def restore(self) -> dict:
        with self.lock:
            if self.session is None:
                return {"active": False}
            if self.game_ops.is_running():
                raise BootTestError("游戏仍在运行。请先关闭 Ready or Not，再恢复模组状态。")
            if not self._restore_locked():
                raise BootTestError(
                    "恢复模组状态时出错，稍后会自动重试：\n" + self.session.get("restore_error", "")
                )
            return {"active": False}

    def cancel(self) -> dict:
        with self.lock:
            if self.session is None:
                return {"active": False}
            if self.game_ops.is_running():
                raise BootTestError("游戏仍在运行。请先关闭 Ready or Not，再取消并恢复。")
            if not self._restore_locked():
                raise BootTestError(
                    "取消时恢复模组状态出错，稍后会自动重试：\n" + self.session.get("restore_error", "")
                )
            return {"active": False}

    def shutdown_if_possible(self) -> bool:
        """应用退出前尝试恢复（游戏未运行时）。返回 True 表示已无活动会话。"""
        with self.lock:
            if self.session is None:
                return True
            try:
                if self.game_ops.is_running():
                    return False
            except Exception:  # noqa: BLE001
                return False
            return self._restore_locked()
