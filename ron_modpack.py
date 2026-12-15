#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Ready or Not 联机整合包：导出已安装模组、校验并导入。

包结构：
  modpack.json
  README.txt
  files/ReadyOrNot/...        （仅 include_files=True 时存在）

安全约束：
  * 只导出 / 导入本工具会管理的相对路径（~mods / FMOD / Movies / VO_MOD）
  * 导入要求游戏构建号一致；检查 SHA-256；拒绝路径穿越
  * 导入前先检查冲突；任何安装失败都会回滚本次已安装的模组
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import shutil
import zipfile
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path, PurePosixPath
from typing import Optional

from nexus_client import APP_VERSION
from ron_compat import read_game_build, untracked_mod_files
from ron_mod_manager import (
    PAK_EXTS,
    FileMapping,
    InstallPlan,
    ManagerError,
    clean_nexus_meta,
)

PACK_FORMAT = "ronmodpack"
PACK_VERSION = 1
MAX_PACK_BYTES = 16 * 1024 ** 3
MAX_MANIFEST_BYTES = 5 * 1024 ** 2

ALLOWED_PREFIXES = (
    "ReadyOrNot/Content/Paks/~mods/",
    "ReadyOrNot/Content/FMOD/",
    "ReadyOrNot/Content/Movies/",
    "ReadyOrNot/Content/VO_MOD/",
)


class PackError(ManagerError):
    """整合包相关的用户可读错误。"""


@dataclass
class PackInspection:
    root: Path
    manifest: dict
    plans: list[InstallPlan] = field(default_factory=list)
    enabled_flags: list[bool] = field(default_factory=list)
    summary: dict = field(default_factory=dict)


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with Path(path).open("rb") as fh:
        while True:
            block = fh.read(1024 * 1024)
            if not block:
                break
            digest.update(block)
    return digest.hexdigest()


def _safe_rel(value) -> Optional[str]:
    rel = str(value or "").strip()
    if not rel or len(rel) > 1024 or "\x00" in rel:
        return None
    if "\\" in rel or rel.startswith("/") or ":" in rel:
        return None
    parts = rel.split("/")
    if any((not part) or part in (".", "..") for part in parts):
        return None
    normalized = "/".join(parts)
    if not any(normalized.startswith(prefix) for prefix in ALLOWED_PREFIXES):
        return None
    return normalized


def _kind_for_rel(rel: str) -> str:
    ext = PurePosixPath(rel).suffix.lower()
    if ext in PAK_EXTS:
        return "pak"
    if ext == ".bank":
        return "fmod"
    if ext == ".mp4":
        return "movie"
    if ext == ".ogg":
        return "voice"
    return "other"


def _safe_archive_component(name: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]+", "_", name).strip("._") or "modpack"


def _build_dict(build) -> dict:
    return {
        "build_id": build.build_id,
        "updated_ts": build.updated_ts,
        "updated_date": build.to_dict().get("updated_date", ""),
        "source": build.source,
        "key": build.key,
    }


def _readme_text(manifest: dict) -> str:
    lines = [
        "RON Mod Manager 联机整合包",
        "=" * 28,
        f"整合包名称：{manifest.get('pack_name', '')}",
        f"导出时间：{manifest.get('created_at', '')}",
        f"游戏：Ready or Not {manifest.get('game_build', {}).get('build_id', '?')}（Steam build）",
        "",
        "文件说明：",
        "  modpack.json   机器可读的模组清单与文件校验值",
        "  files/         内嵌的模组文件（若本包包含文件）",
        "",
        "给队友的用法：",
        "  1. 确认你的 Ready or Not 与上面的 Steam build 完全一致；版本不同不要导入。",
        "  2. 启动 RON Mod Manager（run.bat），进入“整合包”页。",
        "  3. 把本 zip 拖入 / 选择导入，核对清单后确认。",
        "  4. 联机前关闭或禁用其他可能冲突的模组，保证所有队友的模组列表一致。",
        "",
        "包含的模组：",
    ]
    for mod in manifest.get("mods", []):
        flags = "启用" if mod.get("enabled") else "禁用"
        lines.append(
            f"  - {mod.get('name', '?')} [{flags}] · {len(mod.get('files', []))} 个文件"
        )
    lines.extend(
        [
            "",
            "注意：请只分享给队友用于联机，并遵守各模组作者的许可；不要把模组文件公开重新分发。",
            "",
        ]
    )
    return "\n".join(lines)


# --------------------------------------------------------------------------- #
# 导出
# --------------------------------------------------------------------------- #
def export_modpack(
    manager,
    dest_path: Path,
    *,
    include_files: bool = True,
    only_enabled: bool = True,
    pack_name: str = "",
    notes: str = "",
) -> dict:
    if not manager.game_dir:
        raise PackError("还没有设置 Ready or Not 游戏目录。")
    build = read_game_build(manager.game_dir)
    if not build.build_id:
        raise PackError(
            "无法识别当前 Ready or Not 的 Steam 构建号（找不到对应的 Steam 清单）。"
            "联机整合包需要按构建号校验，暂不支持这种安装。"
        )
    selected = [
        mod for mod in manager.mods if (not only_enabled or mod.get("enabled"))
    ]
    if not selected:
        raise PackError(
            "没有可导出的模组。请先安装模组，或者取消“只导出已启用的模组”。"
        )

    pack_name = (str(pack_name or "").strip() or
                 f"Ready or Not 联机整合包 {datetime.now().strftime('%Y-%m-%d')}")[:120]
    notes = str(notes or "").strip()[:500]
    dest_path = Path(dest_path)
    dest_path.parent.mkdir(parents=True, exist_ok=True)
    part_path = dest_path.with_name(dest_path.name + ".part")

    manifest_mods: list[dict] = []
    total_file_bytes = 0
    untracked = untracked_mod_files(manager)
    warnings: list[str] = []
    if untracked:
        warnings.append(
            f"~mods 里有 {len(untracked)} 个不归本工具管理的文件，它们不会被导出；"
            "队友不会自动拥有这些文件。"
        )

    archive = None
    try:
        archive = zipfile.ZipFile(part_path, "w", compression=zipfile.ZIP_DEFLATED)
        for mod in selected:
            base = (
                manager.game_dir
                if mod.get("enabled")
                else manager.stash_root / mod["id"]
            )
            files_manifest: list[dict] = []
            for item in mod.get("files", []) or []:
                raw_rel = item.get("rel") if isinstance(item, dict) else item
                rel = _safe_rel(raw_rel)
                if rel is None:
                    raise PackError(
                        f"模组「{mod.get('name', '?')}」包含不允许导出的文件路径：{raw_rel}"
                    )
                src = base / rel
                if not src.is_file():
                    raise PackError(
                        f"模组「{mod.get('name', '?')}」的文件缺失，无法导出：{rel}"
                    )
                size = src.stat().st_size
                total_file_bytes += size
                if total_file_bytes > MAX_PACK_BYTES:
                    raise PackError(
                        f"整合包超过 {MAX_PACK_BYTES // (1024 ** 3)} GB 上限，已取消导出。"
                    )
                digest = sha256_file(src)
                files_manifest.append(
                    {"rel": rel, "size": size, "sha256": digest}
                )
                if include_files:
                    archive.write(
                        src,
                        "files/" + rel,
                        compress_type=zipfile.ZIP_STORED,
                    )
            if not files_manifest:
                raise PackError(f"模组「{mod.get('name', '?')}」没有可导出的文件。")
            source_name = Path(str(mod.get("source") or "")).name
            manifest_mods.append(
                {
                    "name": mod.get("name", "?"),
                    "enabled": bool(mod.get("enabled")),
                    "kind": mod.get("kind", ""),
                    "source_name": source_name,
                    "nexus": clean_nexus_meta(mod.get("nexus")) or None,
                    "bytes": sum(f["size"] for f in files_manifest),
                    "files": files_manifest,
                }
            )

        manifest = {
            "format": PACK_FORMAT,
            "format_version": PACK_VERSION,
            "pack_name": pack_name,
            "created_at": datetime.now().astimezone().isoformat(timespec="seconds"),
            "game": {
                "id": "readyornot",
                "name": "Ready or Not",
                "nexus_domain": "readyornot",
                "steam_appid": "1144200",
            },
            "game_build": _build_dict(build),
            "include_files": bool(include_files),
            "notes": notes,
            "tool": {"name": "RON Mod Manager", "version": APP_VERSION},
            "mods": manifest_mods,
        }
        archive.writestr(
            "modpack.json",
            json.dumps(manifest, ensure_ascii=False, indent=2),
            compress_type=zipfile.ZIP_DEFLATED,
        )
        archive.writestr(
            "README.txt",
            _readme_text(manifest),
            compress_type=zipfile.ZIP_DEFLATED,
        )
        archive.close()
        archive = None
        os.replace(part_path, dest_path)
    except Exception:
        if archive is not None:
            try:
                archive.close()
            except Exception:
                pass
        try:
            part_path.unlink()
        except OSError:
            pass
        raise

    return {
        "path": str(dest_path),
        "name": dest_path.name,
        "size": dest_path.stat().st_size,
        "mod_count": len(manifest_mods),
        "file_count": sum(len(m["files"]) for m in manifest_mods),
        "total_file_bytes": total_file_bytes,
        "include_files": bool(include_files),
        "build_id": build.build_id,
        "warnings": warnings,
    }


# --------------------------------------------------------------------------- #
# 导入检查
# --------------------------------------------------------------------------- #
def _manifest_from_zip(zf: zipfile.ZipFile) -> dict:
    try:
        info = zf.getinfo("modpack.json")
    except KeyError:
        raise PackError("这不是 RON Mod Manager 整合包：缺少 modpack.json。")
    if info.is_dir() or info.file_size > MAX_MANIFEST_BYTES:
        raise PackError("整合包里的 modpack.json 大小异常。")
    try:
        raw = zf.read(info)
        manifest = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError) as exc:
        raise PackError("modpack.json 不是有效的 JSON。") from exc
    if not isinstance(manifest, dict):
        raise PackError("modpack.json 格式无效。")
    if manifest.get("format") != PACK_FORMAT:
        raise PackError("不是受支持的 RON Mod Manager 整合包格式。")
    try:
        version = int(manifest.get("format_version") or 0)
    except (TypeError, ValueError):
        version = 0
    if version < 1 or version > PACK_VERSION:
        raise PackError(f"整合包格式版本 {version} 不受支持。")
    return manifest


def _validate_pack_manifest(zf: zipfile.ZipFile, manifest: dict, manager) -> tuple[list[dict], int]:
    game = manifest.get("game") or {}
    if not isinstance(game, dict) or game.get("id") != "readyornot":
        raise PackError("这不是 Ready or Not 的整合包。")
    pack_build = manifest.get("game_build") or {}
    if not isinstance(pack_build, dict) or not pack_build.get("build_id"):
        raise PackError("整合包缺少游戏构建号，无法确认版本。")
    current = read_game_build(manager.game_dir)
    if not current.build_id:
        raise PackError(
            "无法识别你当前 Ready or Not 的 Steam 构建号，不能校验整合包版本。"
        )
    if str(pack_build.get("build_id")) != str(current.build_id):
        raise PackError(
            f"游戏版本不一致：整合包需要 Steam build {pack_build.get('build_id')}，"
            f"你当前是 build {current.build_id}。\n"
            "请先把双方的 Ready or Not 更新到同一个版本，再重新导出/导入整合包。"
        )
    if manifest.get("include_files") is not True:
        raise PackError(
            "这个整合包只有模组清单，没有内嵌文件，不能一键导入。"
            "请让导出者勾选“包含模组文件”后重新导出。"
        )

    raw_mods = manifest.get("mods")
    if not isinstance(raw_mods, list) or not raw_mods or len(raw_mods) > 500:
        raise PackError("整合包里的模组列表为空或数量异常。")

    names_in_zip = set(zf.namelist())
    mods: list[dict] = []
    total_bytes = 0
    seen_rels: set[str] = set()
    for index, raw_mod in enumerate(raw_mods):
        if not isinstance(raw_mod, dict):
            raise PackError(f"整合包第 {index + 1} 个模组记录无效。")
        name = str(raw_mod.get("name") or "").strip()[:200]
        if not name:
            raise PackError(f"整合包第 {index + 1} 个模组缺少名称。")
        enabled = bool(raw_mod.get("enabled", True))
        raw_files = raw_mod.get("files")
        if not isinstance(raw_files, list) or not raw_files:
            raise PackError(f"模组「{name}」在整合包里没有文件。")
        files: list[dict] = []
        for raw_file in raw_files:
            if not isinstance(raw_file, dict):
                raise PackError(f"模组「{name}」的文件记录无效。")
            rel = _safe_rel(raw_file.get("rel"))
            if rel is None:
                raise PackError(
                    f"模组「{name}」包含不允许导入的路径：{raw_file.get('rel')}"
                )
            key = rel.casefold()
            if key in seen_rels:
                raise PackError(f"整合包内文件重复：{rel}")
            seen_rels.add(key)
            digest = str(raw_file.get("sha256") or "").lower()
            if not re.fullmatch(r"[0-9a-f]{64}", digest):
                raise PackError(f"模组「{name}」的文件缺少有效的 SHA-256：{rel}")
            try:
                size = int(raw_file.get("size"))
            except (TypeError, ValueError):
                raise PackError(f"模组「{name}」的文件大小无效：{rel}")
            if size < 0:
                raise PackError(f"模组「{name}」的文件大小无效：{rel}")
            member = "files/" + rel
            if member not in names_in_zip:
                raise PackError(f"整合包缺少文件：{member}")
            info = zf.getinfo(member)
            if info.is_dir() or info.file_size != size:
                raise PackError(f"整合包文件大小与清单不一致：{rel}")
            total_bytes += size
            if total_bytes > MAX_PACK_BYTES:
                raise PackError(
                    f"整合包解压后超过 {MAX_PACK_BYTES // (1024 ** 3)} GB 上限，已拒绝。"
                )
            files.append({"rel": rel, "size": size, "sha256": digest})

        meta = clean_nexus_meta(raw_mod.get("nexus"))
        mods.append(
            {
                "name": name,
                "enabled": enabled,
                "source_name": str(raw_mod.get("source_name") or "")[:400],
                "nexus": meta or {},
                "files": files,
            }
        )
    return mods, total_bytes


def _precheck_conflicts(manager, mods: list[dict]) -> list[str]:
    occupied: dict[str, str] = {}
    for mod in manager.mods:
        for item in mod.get("files", []) or []:
            if isinstance(item, dict) and isinstance(item.get("rel"), str):
                occupied[item["rel"].casefold()] = mod.get("name", "?")
    conflicts: list[str] = []
    seen: set[str] = set()
    for mod in mods:
        for f in mod["files"]:
            rel = f["rel"]
            key = rel.casefold()
            if key in seen:
                conflicts.append(f"整合包内文件重复：{rel}")
                continue
            seen.add(key)
            if key in occupied:
                conflicts.append(f"目标已被现有模组「{occupied[key]}」占用：{rel}")
            elif (manager.game_dir / rel).exists():
                conflicts.append(f"游戏目录已有未管理文件：{rel}")
    return conflicts


def inspect_modpack(manager, archive_path: Path, root: Path) -> PackInspection:
    """校验并解出整合包，返回待确认的安装计划（不修改游戏目录）。"""
    archive_path = Path(archive_path)
    root = Path(root)
    if root.exists():
        shutil.rmtree(root, ignore_errors=True)
    root.mkdir(parents=True, exist_ok=True)
    try:
        try:
            zf = zipfile.ZipFile(archive_path)
        except (zipfile.BadZipFile, OSError) as exc:
            raise PackError("不是有效的整合包 zip 文件。") from exc
        with zf:
            manifest = _manifest_from_zip(zf)
            mods, total_bytes = _validate_pack_manifest(zf, manifest, manager)
            conflicts = _precheck_conflicts(manager, mods)
            if conflicts:
                raise PackError(
                    "文件冲突，无法导入：\n" + "\n".join(conflicts[:10])
                    + (f"\n… 另有 {len(conflicts) - 10} 条" if len(conflicts) > 10 else "")
                )

            plans: list[InstallPlan] = []
            enabled_flags: list[bool] = []
            state = {"total": 0}
            for index, mod in enumerate(mods):
                staging = root / f"mod_{index:03d}"
                staging.mkdir(parents=True, exist_ok=True)
                mappings: list[FileMapping] = []
                for f in mod["files"]:
                    rel = f["rel"]
                    target = staging / rel
                    target.parent.mkdir(parents=True, exist_ok=True)
                    try:
                        with zf.open("files/" + rel) as src, target.open("wb") as dst:
                            digest = hashlib.sha256()
                            written = 0
                            while True:
                                block = src.read(1024 * 1024)
                                if not block:
                                    break
                                dst.write(block)
                                digest.update(block)
                                written += len(block)
                    except (KeyError, OSError) as exc:
                        raise PackError(f"读取整合包文件失败：{rel}") from exc
                    if written != f["size"] or digest.hexdigest() != f["sha256"]:
                        raise PackError(f"文件校验失败（内容被修改或包已损坏）：{rel}")
                    state["total"] += written
                    if state["total"] > MAX_PACK_BYTES:
                        raise PackError("整合包解压后体积超过上限。")
                    mappings.append(
                        FileMapping(
                            src=target,
                            rel=rel,
                            size=written,
                            kind=_kind_for_rel(rel),
                        )
                    )
                plan = InstallPlan(
                    source=archive_path,
                    name=mod["name"],
                    staging_dir=staging,
                    files=mappings,
                    source_name=mod.get("source_name") or Path(archive_path).name,
                    nexus=mod.get("nexus") or {},
                )
                plans.append(plan)
                enabled_flags.append(mod["enabled"])

        summary = {
            "pack_name": manifest.get("pack_name") or "未命名整合包",
            "created_at": manifest.get("created_at") or "",
            "notes": manifest.get("notes") or "",
            "build_id": manifest.get("game_build", {}).get("build_id"),
            "current_build_id": read_game_build(manager.game_dir).build_id,
            "include_files": True,
            "mod_count": len(mods),
            "file_count": sum(len(m["files"]) for m in mods),
            "total_bytes": total_bytes,
            "tool": manifest.get("tool") or {},
            "mods": [
                {
                    "name": m["name"],
                    "enabled": m["enabled"],
                    "file_count": len(m["files"]),
                    "bytes": sum(f["size"] for f in m["files"]),
                    "nexus": {
                        key: m["nexus"].get(key)
                        for key in ("mod_id", "name", "file_id", "version", "page_url")
                        if m["nexus"].get(key) is not None
                    },
                }
                for m in mods
            ],
            "warnings": [],
        }
        return PackInspection(
            root=root,
            manifest=manifest,
            plans=plans,
            enabled_flags=enabled_flags,
            summary=summary,
        )
    except Exception:
        shutil.rmtree(root, ignore_errors=True)
        raise


# --------------------------------------------------------------------------- #
# 导入确认（修改游戏目录）
# --------------------------------------------------------------------------- #
def install_pack(manager, inspection: PackInspection) -> list[dict]:
    manifest = inspection.manifest
    pack_build = manifest.get("game_build", {}).get("build_id")
    current = read_game_build(manager.game_dir)
    if not current.build_id or str(pack_build) != str(current.build_id):
        raise PackError(
            f"游戏构建在确认前发生了变化：整合包需要 {pack_build}，当前是 {current.build_id or '未知'}。"
        )

    installed: list[dict] = []
    try:
        for plan, enabled in zip(inspection.plans, inspection.enabled_flags):
            try:
                entry = manager.install(plan)
            except Exception as exc:  # noqa: BLE001
                raise PackError(f"安装「{plan.name}」失败：{exc}") from exc
            installed.append(entry)
        for entry, enabled in zip(installed, inspection.enabled_flags):
            if not enabled:
                try:
                    manager.set_enabled(entry["id"], False)
                except Exception as exc:  # noqa: BLE001
                    raise PackError(
                        f"设置「{entry.get('name')}」的启用状态失败：{exc}"
                    ) from exc
        return installed
    except Exception:
        for entry in reversed(installed):
            try:
                manager.uninstall(entry["id"])
            except Exception:  # noqa: BLE001
                logging.exception("导入回滚时卸载失败：%s", entry.get("name"))
        raise
