#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Ready or Not 版本与模组兼容性（时间筛选 + 实测记录的存储）。

说明：这里的“兼容”判断只是启发式筛选。优先使用 Steam 官方公告里的版本发布日期作为
时间基准；官方公告不可用、或本机 Steam 记录早于官方最新版本时，退回本机 Steam 记录
时间。Steam 的 LastUpdated 可能是安装/校验/重装时间，不等同于官方发布日期。
真正可信的结果来自启动实测（见 ron_boottest.py），并且实测结果会绑定当时的游戏构建
与 N 网文件。
"""
from __future__ import annotations

import re
from dataclasses import dataclass, replace
from datetime import datetime
from pathlib import Path
from typing import Optional

from ron_mod_manager import ManagerError, RonModManager, _game_key, _steam_libraries
from nexus_client import iso_to_unix

STEAM_APPID = "1144200"
GROUP_TEST_KEY = "__group__"


@dataclass(frozen=True)
class GameBuild:
    game_dir: str
    build_id: str
    updated_ts: int
    source: str  # steam / paks / unknown
    official_version: str = ""
    official_title: str = ""
    official_release_ts: int = 0
    official_url: str = ""
    official_fetched_ts: int = 0
    official_versions: tuple = ()
    target_version: str = ""
    target_title: str = ""
    target_release_ts: int = 0
    target_url: str = ""

    @property
    def key(self) -> str:
        if self.build_id:
            return f"steam:{self.build_id}"
        if self.updated_ts:
            return f"time:{self.updated_ts}"
        return "unknown"

    @property
    def valid(self) -> bool:
        return bool(self.build_id or self.updated_ts)

    @property
    def compat_basis(self) -> str:
        if self.target_version and self.target_release_ts:
            return "target"
        if (
            self.build_id
            and self.official_release_ts
            and self.updated_ts >= self.official_release_ts
        ):
            return "official"
        if (
            self.build_id
            and self.official_release_ts
            and self.updated_ts > 0
        ):
            return "local_before_official"
        return "local"

    @property
    def compat_ts(self) -> int:
        basis = self.compat_basis
        if basis == "target":
            return int(self.target_release_ts or 0)
        if basis == "official":
            return int(self.official_release_ts or 0)
        return int(self.updated_ts or 0)

    def to_dict(self) -> dict:
        return {
            "game_dir": self.game_dir,
            "build_id": self.build_id,
            "updated_ts": self.updated_ts,
            "updated_date": _fmt_date(self.updated_ts),
            "local_updated_ts": self.updated_ts,
            "local_updated_date": _fmt_date(self.updated_ts),
            "source": self.source,
            "key": self.key,
            "valid": self.valid,
            "official": {
                "version": self.official_version,
                "title": self.official_title,
                "release_ts": self.official_release_ts,
                "release_date": (
                    _fmt_date(self.official_release_ts)
                    if self.official_release_ts
                    else ""
                ),
                "url": self.official_url,
                "fetched_ts": self.official_fetched_ts,
                "versions": [dict(entry) for entry in self.official_versions],
            },
            "target": {
                "version": self.target_version,
                "title": self.target_title,
                "release_ts": self.target_release_ts,
                "release_date": (
                    _fmt_date(self.target_release_ts)
                    if self.target_release_ts
                    else ""
                ),
                "url": self.target_url,
            },
            "compat_reference_ts": self.compat_ts,
            "compat_reference_date": _fmt_date(self.compat_ts),
            "compat_basis": self.compat_basis,
        }


def _fmt_date(ts) -> str:
    try:
        ts = int(ts)
    except (TypeError, ValueError):
        return "未知"
    if ts <= 0:
        return "未知"
    return datetime.fromtimestamp(ts).strftime("%Y-%m-%d")


def _fmt_datetime(ts) -> str:
    try:
        ts = int(ts)
    except (TypeError, ValueError):
        return "未知"
    if ts <= 0:
        return "未知"
    return datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M")


def _version_tuple(version: str) -> tuple[int, ...]:
    values: list[int] = []
    for part in str(version or "").split("."):
        try:
            values.append(int(part))
        except ValueError:
            values.append(0)
    return tuple(values)


def _normalize_version_entry(entry) -> Optional[dict]:
    if not isinstance(entry, dict):
        return None
    version = str(entry.get("version") or "").strip()
    if not version:
        return None
    try:
        release_ts = int(
            entry.get("release_ts") or entry.get("published_ts") or 0
        )
    except (TypeError, ValueError):
        release_ts = 0
    if release_ts <= 0:
        return None
    return {
        "version": version,
        "title": str(entry.get("title") or ""),
        "codename": str(entry.get("codename") or ""),
        "release_ts": release_ts,
        "release_date": _fmt_date(release_ts),
        "url": str(entry.get("url") or ""),
        "gid": str(entry.get("gid") or ""),
        "source": str(entry.get("source") or "Steam 官方公告"),
        "feedlabel": str(entry.get("feedlabel") or ""),
    }


# --------------------------------------------------------------------------- #
# 游戏构建信息
# --------------------------------------------------------------------------- #
def _read_manifest_fields(path: Path) -> dict:
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return {}

    def grab(name: str) -> str:
        match = re.search(rf'"{re.escape(name)}"\s+"([^"]*)"', text)
        return match.group(1) if match else ""

    return {
        "buildid": grab("buildid") or grab("TargetBuildID"),
        "last_updated": grab("LastUpdated"),
        "installdir": grab("installdir"),
    }


def _find_manifest(game_dir: Path) -> Optional[Path]:
    candidates: list[Path] = []
    try:
        candidates.append(game_dir.parents[1] / f"appmanifest_{STEAM_APPID}.acf")
    except IndexError:
        pass
    try:
        for lib in _steam_libraries():
            candidates.append(lib / "steamapps" / f"appmanifest_{STEAM_APPID}.acf")
    except Exception:
        pass

    try:
        game_resolved = game_dir.resolve()
    except OSError:
        game_resolved = game_dir
    seen: set[str] = set()
    for candidate in candidates:
        key = str(candidate).casefold()
        if key in seen:
            continue
        seen.add(key)
        if not candidate.is_file():
            continue
        fields = _read_manifest_fields(candidate)
        install_dir = fields.get("installdir") or ""
        if install_dir:
            try:
                if (candidate.parent / "common" / install_dir).resolve() == game_resolved:
                    return candidate
            except OSError:
                pass
    # 只接受确实指向这个游戏目录的清单；找不到就退回 paks 时间，避免误用别的 RON 安装。
    return None


def _stock_pak_time(game_dir: Path) -> int:
    paks = game_dir / "ReadyOrNot" / "Content" / "Paks"
    if not paks.is_dir():
        return 0
    newest = 0
    try:
        for p in paks.iterdir():
            if not p.is_file():
                continue
            if not re.fullmatch(r"pakchunk\d+-Windows\.pak", p.name, re.IGNORECASE):
                continue
            try:
                newest = max(newest, int(p.stat().st_mtime))
            except OSError:
                pass
    except OSError:
        pass
    return newest


def read_game_build(game_dir) -> GameBuild:
    if not game_dir:
        return GameBuild("", "", 0, "unknown")
    game = Path(game_dir)
    manifest = _find_manifest(game)
    build_id = ""
    last_updated = 0
    if manifest is not None:
        fields = _read_manifest_fields(manifest)
        build_id = (fields.get("buildid") or "").strip()
        try:
            last_updated = int(fields.get("last_updated") or 0)
        except (TypeError, ValueError):
            last_updated = 0
    if last_updated <= 0:
        last_updated = _stock_pak_time(game)
    if build_id:
        source = "steam" if last_updated else "unknown"
        return GameBuild(str(game), build_id, last_updated, source)
    if last_updated:
        return GameBuild(str(game), "", last_updated, "paks")
    return GameBuild(str(game), "", 0, "unknown")


def attach_official_version(
    build: GameBuild, official: Optional[dict]
) -> GameBuild:
    """把官方公告信息附加到本机构建上；不修改本机构建号/Steam 记录时间。"""
    if not isinstance(official, dict):
        return build
    version = str(official.get("version") or "").strip()
    try:
        release_ts = int(
            official.get("release_ts") or official.get("published_ts") or 0
        )
    except (TypeError, ValueError):
        release_ts = 0
    if not version or release_ts <= 0:
        return build
    try:
        fetched_ts = int(official.get("fetched_at") or 0)
    except (TypeError, ValueError):
        fetched_ts = 0
    versions = []
    raw_versions = official.get("versions")
    if isinstance(raw_versions, list):
        for entry in raw_versions:
            normalized = _normalize_version_entry(entry)
            if normalized:
                versions.append(normalized)
    if not versions:
        latest = _normalize_version_entry(official)
        if latest:
            versions.append(latest)
    # 去重并按发布日期从新到旧排列
    by_version = {}
    for entry in versions:
        existing = by_version.get(entry["version"])
        if existing is None or entry["release_ts"] < existing["release_ts"]:
            by_version[entry["version"]] = entry
    versions = sorted(
        by_version.values(),
        key=lambda entry: (entry["release_ts"], _version_tuple(entry["version"])),
        reverse=True,
    )
    return replace(
        build,
        official_version=version,
        official_title=str(official.get("title") or ""),
        official_release_ts=release_ts,
        official_url=str(official.get("url") or ""),
        official_fetched_ts=fetched_ts,
        official_versions=tuple(versions),
    )


def attach_version_target(build: GameBuild, target: Optional[dict]) -> GameBuild:
    entry = _normalize_version_entry(target)
    if not entry:
        return build
    return replace(
        build,
        target_version=entry["version"],
        target_title=entry["title"],
        target_release_ts=entry["release_ts"],
        target_url=entry["url"],
    )


# --------------------------------------------------------------------------- #
# 实测记录
# --------------------------------------------------------------------------- #
def tests_path(manager: RonModManager) -> Optional[Path]:
    if not manager.game_dir:
        return None
    return manager.data_dir / f"compat_tests_{_game_key(manager.game_dir)}.json"


def load_test_records(manager: RonModManager) -> dict:
    path = tests_path(manager)
    if path is None:
        return {}
    data = manager._read_json(path, {"version": 1, "tests": {}})  # noqa: SLF001
    tests = data.get("tests") if isinstance(data, dict) else None
    if not isinstance(tests, dict):
        return {}
    return {str(k): v for k, v in tests.items() if isinstance(v, dict)}


def save_test_record(manager: RonModManager, mod_id: str, record: dict) -> None:
    path = tests_path(manager)
    if path is None:
        raise ManagerError("还没有设置游戏目录。")
    data = manager._read_json(path, {"version": 1, "tests": {}})  # noqa: SLF001
    tests = data.get("tests") if isinstance(data, dict) else {}
    if not isinstance(tests, dict):
        tests = {}
    tests[mod_id] = record
    manager._write_json(path, {"version": 1, "tests": tests})  # noqa: SLF001


def test_is_current(
    record: Optional[dict], build: GameBuild, nexus_meta: Optional[dict]
) -> tuple[bool, str]:
    if not isinstance(record, dict) or not record.get("result"):
        return False, "没有实测记录"
    if not build.valid:
        return False, "无法识别当前游戏版本"
    record_key = str(record.get("build_key") or "")
    if record_key != build.key:
        return False, "游戏已更新，旧构建的实测结果已失效"
    if build.source == "unknown":
        return False, "无法识别当前游戏版本"
    rec_file_id = record.get("nexus_file_id")
    cur_file_id = (nexus_meta or {}).get("file_id") if nexus_meta else None
    if rec_file_id is not None and cur_file_id is not None:
        if int(rec_file_id) != int(cur_file_id):
            return False, "模组文件已变化，请重新实测"
    if rec_file_id is not None and cur_file_id is None:
        return False, "模组缺少对应的 N 网文件信息，请重新核对或实测"
    return True, ""


# --------------------------------------------------------------------------- #
# 时间启发式
# --------------------------------------------------------------------------- #
def evaluate_times(game: GameBuild, *, page_updated_ts: int = 0, file_ts: int = 0) -> dict:
    reference_ts = int(game.compat_ts or 0)
    basis = game.compat_basis
    result = {
        "status": "unknown",
        "label": "无法核对",
        "tone": "gray",
        "reasons": [],
        "game_updated_ts": int(game.updated_ts or 0),
        "compat_reference_ts": reference_ts,
        "compat_basis": basis,
        "official_version": game.official_version,
        "official_release_ts": int(game.official_release_ts or 0),
        "target_version": game.target_version,
        "page_updated_ts": int(page_updated_ts or 0),
        "file_ts": int(file_ts or 0),
        "days_behind": 0,
    }
    reasons: list[str] = result["reasons"]
    if not reference_ts:
        reasons.append(
            "没有找到可用的版本参考时间（官方公告或本机 Steam 记录均缺失），无法做时间筛选。"
        )
        return result

    if basis == "target":
        reference_label = f"所选版本 v{game.target_version} 的公告发布日期"
        reasons.append(
            f"时间基准：所选版本 v{game.target_version} 的公告日期为 "
            f"{_fmt_date(reference_ts)}（仅用于时间筛选，不改变本机安装版本）。"
        )
        reasons.append(
            "历史版本只能按文件上传时间做初筛，不代表一定兼容你选的旧版本；"
            "请结合模组说明并做启动实测。"
        )
    elif basis == "official":
        reference_label = f"官方版本 v{game.official_version} 的公告发布日期"
        reasons.append(
            f"时间基准：官方版本 v{game.official_version} 的公告日期为 "
            f"{_fmt_date(reference_ts)}（本机 Steam build {game.build_id or '?'}）。"
        )
    elif basis == "local_before_official":
        reference_label = "本机 Steam 记录时间"
        reasons.append(
            f"本机 Steam 记录时间 {_fmt_date(game.updated_ts)} 早于官方最新版本 "
            f"v{game.official_version} 的公告日期 {_fmt_date(game.official_release_ts)}；"
            "本机可能尚未更新，请先在 Steam 里确认更新。当前暂按本机记录时间筛选。"
        )
    else:
        reference_label = "本机记录时间"
        if game.official_version and not game.build_id:
            reasons.append(
                f"官方最新版本是 v{game.official_version}"
                f"（{_fmt_date(game.official_release_ts)} 公告），但无法把本机非 Steam 构建"
                "对应到官方版本；时间筛选按本机记录时间判断。"
            )
        elif game.official_version:
            reasons.append(
                f"官方最新版本是 v{game.official_version}"
                f"（{_fmt_date(game.official_release_ts)} 公告），但本机缺少可用的 Steam"
                " 记录时间；时间筛选按本机记录时间判断。"
            )
        else:
            reasons.append(
                "官方版本信息暂不可用；时间筛选按本机 Steam 记录时间判断"
                "（可能是安装/校验/重装时间，不等同于官方发布日期）。"
            )
    if not file_ts and not page_updated_ts:
        reasons.append("N 网资料里没有可用的更新时间，无法做时间筛选。")
        return result

    game_ts = reference_ts
    if file_ts:
        file_ts = int(file_ts)
        days = max(0, (game_ts - file_ts) // 86400)
        result["days_behind"] = days
        if file_ts >= game_ts:
            result.update(status="likely", label="较可能兼容", tone="green")
            reasons.append(
                f"该文件/最新文件上传于 {_fmt_date(file_ts)}，晚于{reference_label} "
                f"{_fmt_date(game_ts)}。"
            )
            reasons.append("时间筛选只能排除明显过旧的模组，不等于保证兼容；仍建议做一次启动实测。")
        else:
            result.update(status="test", label="需实测", tone="amber")
            reasons.append(
                f"该文件/最新文件上传于 {_fmt_date(file_ts)}，早于{reference_label} "
                f"{_fmt_date(game_ts)}（早约 {days} 天）；RON 更新后旧模组可能失效。"
            )
        if page_updated_ts and int(page_updated_ts) >= game_ts and file_ts < game_ts:
            reasons.append(
                f"模组页在 {_fmt_date(page_updated_ts)} 修改过，但最新文件仍早于{reference_label}；"
                "可能只是说明更新，不能当作已适配的证据。"
            )
    else:
        page_updated_ts = int(page_updated_ts)
        days = max(0, (game_ts - page_updated_ts) // 86400)
        result["days_behind"] = days
        result.update(status="test", label="需实测", tone="amber")
        if page_updated_ts >= game_ts:
            reasons.append(
                f"模组页最后更新于 {_fmt_date(page_updated_ts)}，晚于{reference_label}；"
                "但缺少文件上传时间，不能判断实际文件是否更新过。"
            )
        else:
            reasons.append(
                f"模组页最后更新于 {_fmt_date(page_updated_ts)}，早于{reference_label} "
                f"{_fmt_date(game_ts)}（早约 {days} 天）；可能未适配。"
            )
    return result


def summarize(
    game: GameBuild,
    *,
    nexus_meta: Optional[dict] = None,
    test_record: Optional[dict] = None,
) -> dict:
    """返回一个模组在界面上的兼容性摘要（N 网资料 + 实测记录）。"""
    test_info = None
    if test_record:
        valid, stale_reason = test_is_current(test_record, game, nexus_meta)
        test_info = {
            "result": test_record.get("result") or "",
            "tested_at": test_record.get("tested_at") or "",
            "build_id": test_record.get("build_id") or "",
            "build_key": test_record.get("build_key") or "",
            "valid": valid,
            "stale_reason": stale_reason,
        }

    linked = isinstance(nexus_meta, dict) and bool(nexus_meta.get("mod_id"))
    if linked:
        page_ts = iso_to_unix(nexus_meta.get("page_updated_at") or "")
        try:
            file_ts = int(nexus_meta.get("file_uploaded_at") or 0)
        except (TypeError, ValueError):
            file_ts = 0
        heuristic = evaluate_times(game, page_updated_ts=page_ts, file_ts=file_ts)
    else:
        heuristic = {
            "status": "unlinked",
            "label": "未关联 N 网",
            "tone": "gray",
            "reasons": ["这个模组没有关联 N 网信息。关联后可以按更新时间先筛一遍；也可以直接做启动实测。"],
            "game_updated_ts": int(game.updated_ts or 0),
            "compat_reference_ts": int(game.compat_ts or 0),
            "compat_basis": game.compat_basis,
            "official_version": game.official_version,
            "official_release_ts": int(game.official_release_ts or 0),
            "target_version": game.target_version,
            "page_updated_ts": 0,
            "file_ts": 0,
            "days_behind": 0,
        }

    status = heuristic["status"]
    label = heuristic["label"]
    tone = heuristic["tone"]
    if test_info and test_info["valid"]:
        if test_info["result"] == "ok":
            status, label, tone = "tested_ok", "启动实测通过", "green"
        elif test_info["result"] == "failed":
            status, label, tone = "tested_failed", "启动实测失败", "red"

    return {
        "status": status,
        "label": label,
        "tone": tone,
        "heuristic": heuristic,
        "test": test_info,
        "linked": linked,
    }


def untracked_mod_files(manager: RonModManager) -> list[str]:
    """~mods 里不属于本工具任何记录的现有文件（会干扰隔离启动测试）。"""
    if not manager.game_dir:
        return []
    base = manager.game_dir / "ReadyOrNot" / "Content" / "Paks" / "~mods"
    if not base.is_dir():
        return []
    tracked: set[str] = set()
    for mod in manager.mods:
        for item in mod.get("files", []) or []:
            if isinstance(item, dict) and isinstance(item.get("rel"), str):
                tracked.add(item["rel"].casefold())
    found: list[str] = []
    try:
        for path in base.rglob("*"):
            if not path.is_file():
                continue
            try:
                rel = path.relative_to(manager.game_dir).as_posix()
            except ValueError:
                continue
            if rel.casefold() not in tracked:
                found.append(rel)
    except OSError:
        pass
    return sorted(found)


def game_updated_at(game: GameBuild) -> str:
    return _fmt_datetime(game.updated_ts)
