#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""RON Mod Manager —— Ready or Not 专用模组管理器（纯标准库，核心逻辑）。

功能：
  * 自动探测 / 手动选择 Ready or Not 游戏目录
  * 导入 .zip / .7z / .rar / .pak / .utoc / .ucas / 文件夹
  * 自动把 .pak 类文件放到 Content/Paks/~mods，并识别 FMOD / 影片 / 语音包
  * 启用 / 禁用 / 卸载（只管理本工具安装的文件，不碰游戏原生文件）
  * 文件冲突检测，安装清单确认

用法：由同目录的 ron_mod_web.py 提供本地网页界面；或直接 import 使用本模块。
数据目录：默认 %LOCALAPPDATA%\\RONModManager，也可在设置里自定义（每个游戏目录一份 library_<hash>.json）
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import shutil
import subprocess
import time
import uuid
import zipfile
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path, PurePosixPath
from typing import Optional

APP_NAME = "RON Mod Manager"
DATA_ENV = "RONMM_DATA_DIR"
GAME_ENV = "RONMM_GAME_DIR"
DATA_DIR_CONFIG_NAME = "data_dir.txt"

MODS_REL = "ReadyOrNot/Content/Paks/~mods"
PAK_EXTS = {".pak", ".utoc", ".ucas", ".sig"}
BINARY_EXTS = {".dll", ".asi", ".exe"}
CONFIG_EXTS = {".ini", ".cfg", ".conf"}
SUPPORTED_EXTS = PAK_EXTS | {".bank", ".mp4", ".ogg"}
DOC_EXTS = {
    ".txt", ".md", ".pdf", ".png", ".jpg", ".jpeg", ".webp", ".gif",
    ".bmp", ".ico", ".url", ".html", ".htm", ".nfo", ".rtf", ".log",
}
MAX_EXTRACT_BYTES = 8 * 1024 ** 3  # 单个压缩包解压后的大小上限

# 模组包内路径段 -> 游戏目录下的路径前缀（"" 表示保留 ReadyOrNot 原样）
_ANCHOR_MAP = {
    "readyornot": "",
    "content": "ReadyOrNot/Content",
    "binaries": "ReadyOrNot/Binaries",
    "paks": "ReadyOrNot/Content/Paks",
    "~mods": "ReadyOrNot/Content/Paks/~mods",
    "fmod": "ReadyOrNot/Content/FMOD",
    "movies": "ReadyOrNot/Content/Movies",
    "vo_mod": "ReadyOrNot/Content/VO_MOD",
}


class ManagerError(Exception):
    """给用户看的错误。"""


# --------------------------------------------------------------------------- #
# 小工具
# --------------------------------------------------------------------------- #
def data_dir_config_path() -> Path:
    """启动配置的位置；它不随数据目录移动，用来记住自定义数据目录。"""
    appdata = os.environ.get("APPDATA")
    if appdata:
        return Path(appdata) / "RONModManager" / DATA_DIR_CONFIG_NAME
    return Path.home() / ".config" / "ron_mod_manager" / DATA_DIR_CONFIG_NAME


def read_configured_data_dir() -> Optional[Path]:
    path = data_dir_config_path()
    try:
        text = path.read_text(encoding="utf-8").strip().strip('"')
    except OSError:
        return None
    if not text:
        return None
    folder = Path(text).expanduser()
    if not folder.is_absolute():
        folder = (path.parent / folder).resolve()
    return folder


def write_data_dir_config(folder: Optional[Path]) -> None:
    path = data_dir_config_path()
    if folder is None:
        try:
            path.unlink()
        except FileNotFoundError:
            pass
        return
    target = Path(folder).expanduser().resolve()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(str(target), encoding="utf-8")


def default_data_dir() -> Path:
    env = os.environ.get(DATA_ENV)
    if env:
        return Path(env)
    configured = read_configured_data_dir()
    if configured:
        return configured
    local = os.environ.get("LOCALAPPDATA")
    if local:
        return Path(local) / "RONModManager"
    return Path.home() / ".ron_mod_manager"


def _game_key(path: Path) -> str:
    return hashlib.sha1(str(path).casefold().encode("utf-8")).hexdigest()[:12]


def _format_size(num: int) -> str:
    value = float(num or 0)
    for unit in ("B", "KB", "MB", "GB"):
        if value < 1024 or unit == "GB":
            if unit == "B":
                return f"{int(value)} B"
            return f"{value:.1f} {unit}"
        value /= 1024.0
    return f"{value:.1f} GB"


def _unsafe_zip_name(name: str) -> bool:
    name = name.replace("\\", "/")
    if name.startswith("/") or ":" in name:
        return True
    return any(part == ".." for part in name.split("/"))


def _verify_tree_inside(root: Path) -> None:
    """解压后确认所有普通文件都在 root 里；顺手删掉符号链接。"""
    base = root.resolve()
    for p in list(root.rglob("*")):
        if p.is_symlink():
            try:
                p.unlink()
            except OSError:
                pass
            continue
        try:
            p.resolve().relative_to(base)
        except (ValueError, OSError):
            raise ManagerError("解压结果包含指向外部的路径，已拒绝。")


def _extract_zip(archive: Path, dest: Path) -> None:
    try:
        with zipfile.ZipFile(archive) as zf:
            infos = zf.infolist()
            total = sum(i.file_size for i in infos)
            if total > MAX_EXTRACT_BYTES:
                raise ManagerError(
                    f"压缩包解压后超过 {_format_size(MAX_EXTRACT_BYTES)}，已拒绝。"
                )
            for info in infos:
                if _unsafe_zip_name(info.filename):
                    raise ManagerError(f"压缩包内含可疑路径，已拒绝：{info.filename}")
            zf.extractall(dest)
    except zipfile.BadZipFile as exc:
        raise ManagerError(f"不是有效的 zip 文件：{archive.name}") from exc
    _verify_tree_inside(dest)


def _find_extractor() -> Optional[tuple[Path, str]]:
    for name in ("7z", "7za", "7zz"):
        found = shutil.which(name)
        if found:
            return Path(found), "7z"
    for candidate in (
        Path(r"C:\Program Files\7-Zip\7z.exe"),
        Path(r"C:\Program Files (x86)\7-Zip\7z.exe"),
    ):
        if candidate.is_file():
            return candidate, "7z"
    tar_exe = shutil.which("tar")
    if not tar_exe:
        win_tar = Path(r"C:\Windows\System32\tar.exe")
        if win_tar.is_file():
            tar_exe = str(win_tar)
    if tar_exe:
        return Path(tar_exe), "tar"
    return None


def _extract_archive_with_tool(archive: Path, dest: Path) -> None:
    tool = _find_extractor()
    if tool is None:
        raise ManagerError(
            "系统里没有 7-Zip，也没有可用的 tar，无法解压 .7z / .rar。\n"
            "请安装 7-Zip，或改用 .zip 格式的模组包。"
        )
    exe, kind = tool
    if kind == "7z":
        args = [str(exe), "x", "-y", f"-o{dest}", str(archive)]
    else:
        args = [str(exe), "-xf", str(archive), "-C", str(dest)]
    try:
        proc = subprocess.run(
            args, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=900
        )
    except subprocess.TimeoutExpired as exc:
        raise ManagerError("解压超时，请检查压缩包是否损坏。") from exc
    except OSError as exc:
        raise ManagerError(f"调用解压工具失败：{exc}") from exc
    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout or b"").decode("utf-8", errors="replace").strip()
        raise ManagerError(f"解压失败（{kind}）：{err[:400]}")
    _verify_tree_inside(dest)


def _steam_libraries() -> list[Path]:
    """读取注册表和 libraryfolders.vdf，返回所有 Steam 库根目录。"""
    roots: list[Path] = []
    try:
        import winreg

        for hive, sub in (
            (winreg.HKEY_CURRENT_USER, r"Software\Valve\Steam"),
            (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\WOW6432Node\Valve\Steam"),
            (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Valve\Steam"),
        ):
            try:
                with winreg.OpenKey(hive, sub) as key:
                    for value in ("SteamPath", "InstallPath"):
                        try:
                            val = winreg.QueryValueEx(key, value)[0]
                        except OSError:
                            continue
                        if val:
                            roots.append(Path(val))
            except OSError:
                continue
    except ImportError:
        pass

    for base in (os.environ.get("ProgramFiles(x86)"), os.environ.get("ProgramFiles")):
        if base:
            roots.append(Path(base) / "Steam")

    libs: list[Path] = []
    seen: set[str] = set()

    def add(p: Path) -> None:
        try:
            resolved = Path(p).expanduser().resolve()
        except OSError:
            return
        key = str(resolved).casefold()
        if key not in seen:
            seen.add(key)
            libs.append(resolved)

    for root in roots:
        if root.is_dir():
            add(root)
        vdf = root / "steamapps" / "libraryfolders.vdf"
        try:
            text = vdf.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        for match in re.finditer(r'"path"\s+"([^"]+)"', text):
            add(Path(match.group(1).replace("\\\\", "\\")))
        # 旧版 libraryfolders.vdf：  "1"  "D:\\SteamLibrary"
        for match in re.finditer(r'"\d+"\s+"([A-Za-z]:[^"]+)"', text):
            add(Path(match.group(1).replace("\\\\", "\\")))
    return libs


# --------------------------------------------------------------------------- #
# 数据模型
# --------------------------------------------------------------------------- #
@dataclass
class FileMapping:
    src: Path
    rel: str
    size: int
    kind: str


@dataclass
class InstallPlan:
    source: Path
    name: str
    staging_dir: Path
    files: list[FileMapping] = field(default_factory=list)
    skipped: list[tuple[str, str]] = field(default_factory=list)
    conflicts: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    cleanup_source: bool = False  # 上传的临时压缩包，用完即删
    source_name: str = ""  # 展示给用户的来源文件名（上传时用原始文件名）
    nexus: dict = field(default_factory=dict)  # 来自 N 网的模组/文件元数据


_NEXUS_STR_KEYS = {
    "name": 300,
    "author": 200,
    "version": 100,
    "category": 100,
    "summary": 1200,
    "page_url": 500,
    "page_updated_at": 64,
    "thumbnail": 1000,
    "header_image": 1000,
    "file_name": 400,
    "file_uri": 400,
    "file_version": 100,
    "file_category": 100,
    "fetched_at": 64,
}
_NEXUS_INT_KEYS = ("mod_id", "file_id", "file_uploaded_at", "file_size")


def clean_nexus_meta(meta) -> Optional[dict]:
    """只保留已知字段，防止外部数据或手改 JSON 污染模组库。"""
    if not isinstance(meta, dict):
        return None
    try:
        mod_id = int(meta.get("mod_id"))
    except (TypeError, ValueError):
        return None
    if mod_id <= 0:
        return None
    out: dict = {"game_domain": "readyornot", "mod_id": mod_id}
    for key, limit in _NEXUS_STR_KEYS.items():
        value = meta.get(key)
        if isinstance(value, str) and value.strip():
            out[key] = value.strip()[:limit]
    for key in _NEXUS_INT_KEYS[1:]:
        if key not in meta or meta.get(key) in (None, ""):
            continue
        try:
            value = int(meta.get(key))
        except (TypeError, ValueError):
            continue
        if value >= 0:
            out[key] = value
    return out


def _mod_files(mod: dict) -> list[dict]:
    out: list[dict] = []
    for item in mod.get("files", []) or []:
        if isinstance(item, dict) and isinstance(item.get("rel"), str):
            out.append(item)
        elif isinstance(item, str):
            out.append({"rel": item, "size": 0})
    return out


_COVER_EXTS = {".png", ".jpg", ".jpeg", ".webp", ".gif"}


def _safe_cover_name(value) -> str:
    name = str(value or "").strip()
    if not re.fullmatch(r"[A-Za-z0-9._-]{1,80}", name):
        return ""
    if Path(name).suffix.lower() not in _COVER_EXTS:
        return ""
    return name


def _kind_summary(files: list[FileMapping]) -> str:
    seen = {f.kind for f in files}
    labels = []
    for key, label in (("pak", "PAK"), ("fmod", "FMOD"), ("voice", "语音"), ("movie", "影片")):
        if key in seen:
            labels.append(label)
    return " + ".join(labels) if labels else "其他"


def _scan_kind_summary(files: list[dict]) -> str:
    labels = []
    for row in files:
        suffix = PurePosixPath(str(row.get("rel") or "")).suffix.lower()
        if suffix in {".pak", ".utoc", ".ucas", ".sig"}:
            label = "PAK"
        elif suffix == ".bank":
            label = "FMOD"
        elif suffix == ".ogg":
            label = "语音"
        elif suffix == ".mp4":
            label = "影片"
        else:
            label = "其他"
        if label not in labels:
            labels.append(label)
    order = {"PAK": 0, "FMOD": 1, "语音": 2, "影片": 3, "其他": 4}
    return " + ".join(sorted(labels, key=lambda item: order[item]))


# --------------------------------------------------------------------------- #
# 核心管理器
# --------------------------------------------------------------------------- #
class RonModManager:
    def __init__(self, game_dir=None, data_dir=None):
        self.data_dir = Path(data_dir) if data_dir else default_data_dir()
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.staging_root = self.data_dir / "staging"
        self.stash_root = self.data_dir / "stash"
        self.settings_path = self.data_dir / "settings.json"
        self._settings = self._read_json(self.settings_path, {}) or {}
        if not isinstance(self._settings, dict):
            self._settings = {}

        self.game_dir: Optional[Path] = None
        self.mods: list[dict] = []
        self._library_path: Optional[Path] = None

        chosen = game_dir or os.environ.get(GAME_ENV) or self._settings.get("last_game_dir")
        if chosen:
            self.game_dir = self.normalize_game_dir(chosen)
        if self.game_dir is None:
            found = self.detect_game_dirs()
            if len(found) == 1:
                self.game_dir = found[0]

        self._reload_library()
        self._cleanup_staging()

    # ---- 路径与检测 ------------------------------------------------------- #
    @staticmethod
    def normalize_game_dir(path) -> Optional[Path]:
        try:
            p = Path(path).expanduser().resolve()
        except OSError:
            return None
        if (p / "ReadyOrNot" / "Content" / "Paks").is_dir():
            return p
        if p.name.casefold() == "readyornot" and (p / "Content" / "Paks").is_dir():
            return p.parent
        return None

    @staticmethod
    def detect_game_dirs() -> list[Path]:
        found: list[Path] = []

        def add(path) -> None:
            norm = RonModManager.normalize_game_dir(path)
            if norm is not None and norm not in found:
                found.append(norm)

        for lib in _steam_libraries():
            common = lib / "steamapps" / "common"
            try:
                entries = list(common.iterdir())
            except OSError:
                continue
            for entry in entries:
                if entry.name.casefold() in ("ready or not", "readyornot"):
                    add(entry)

        pf = os.environ.get("ProgramFiles", r"C:\Program Files")
        pf86 = os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")
        for base in (pf, pf86):
            for sub in (
                Path("Steam") / "steamapps" / "common" / "Ready Or Not",
                Path("Epic Games") / "ReadyOrNot",
                Path("Epic Games") / "Ready Or Not",
            ):
                add(Path(base) / sub)
        add(Path(r"C:\SteamLibrary\steamapps\common\Ready Or Not"))
        add(Path(r"D:\SteamLibrary\steamapps\common\Ready Or Not"))
        return found

    def set_game_dir(self, path) -> Path:
        norm = self.normalize_game_dir(path)
        if norm is None:
            raise ManagerError(
                "不是有效的 Ready or Not 游戏目录。\n"
                "请选择包含 ReadyOrNot\\Content\\Paks 文件夹的游戏根目录。"
            )
        if self.game_dir != norm:
            self.game_dir = norm
            self._settings["last_game_dir"] = str(norm)
            self._save_settings()
            self._reload_library()
        return norm

    def mods_dir(self) -> Path:
        if not self.game_dir:
            raise ManagerError("还没有设置 Ready or Not 游戏目录。")
        return self.game_dir / "ReadyOrNot" / "Content" / "Paks" / "~mods"

    # ---- JSON 读写 -------------------------------------------------------- #
    @staticmethod
    def _read_json(path: Path, default):
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return default
        except (OSError, ValueError):
            logging.warning("读取失败或 JSON 损坏：%s", path)
            return default

    @staticmethod
    def _write_json(path: Path, data) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, path)

    def _save_settings(self) -> None:
        self._write_json(self.settings_path, self._settings)

    def _reload_library(self) -> None:
        self.mods = []
        self._library_path = None
        if not self.game_dir:
            return
        self._library_path = self.data_dir / f"library_{_game_key(self.game_dir)}.json"
        data = self._read_json(self._library_path, {"mods": []})
        raw = data.get("mods") if isinstance(data, dict) else None
        self.mods = self._sanitize_mods(raw)

    @staticmethod
    def _sanitize_mods(raw) -> list[dict]:
        if not isinstance(raw, list):
            return []
        out: list[dict] = []
        for m in raw:
            if not isinstance(m, dict):
                continue
            if not isinstance(m.get("id"), str) or not isinstance(m.get("name"), str):
                continue
            files = []
            for f in _mod_files(m):
                try:
                    size = int(f.get("size", 0) or 0)
                except (TypeError, ValueError):
                    size = 0
                files.append({"rel": f["rel"], "size": size})
            try:
                total = int(m.get("bytes", 0) or 0)
            except (TypeError, ValueError):
                total = 0
            entry = {
                "id": m["id"],
                "name": m["name"],
                "source": str(m.get("source", "")),
                "installed_at": str(m.get("installed_at", "")),
                "enabled": bool(m.get("enabled", True)),
                "kind": str(m.get("kind", "")),
                "bytes": total,
                "files": files,
            }
            cover = _safe_cover_name(m.get("cover"))
            if cover:
                entry["cover"] = cover
            nexus = clean_nexus_meta(m.get("nexus"))
            if nexus:
                entry["nexus"] = nexus
            out.append(entry)
        return out

    def _save_library(self) -> None:
        if self._library_path is None:
            raise ManagerError("还没有设置游戏目录，无法保存模组列表。")
        self._write_json(self._library_path, {"version": 1, "mods": self.mods})

    def _cleanup_staging(self) -> None:
        if not self.staging_root.is_dir():
            return
        cutoff = time.time() - 24 * 3600
        for entry in self.staging_root.iterdir():
            try:
                if entry.is_dir() and entry.stat().st_mtime < cutoff:
                    shutil.rmtree(entry, ignore_errors=True)
            except OSError:
                pass

    # ---- 模组记录 --------------------------------------------------------- #
    def get_mod(self, mod_id: str) -> Optional[dict]:
        for mod in self.mods:
            if mod.get("id") == mod_id:
                return mod
        return None

    def _require_mod(self, mod_id: str) -> dict:
        mod = self.get_mod(mod_id)
        if mod is None:
            raise ManagerError("找不到该模组记录（列表可能已更新，请刷新）。")
        return mod

    def attach_nexus(self, mod_id: str, meta: dict) -> dict:
        """给本地模组关联 / 更新 N 网元数据。"""
        mod = self._require_mod(mod_id)
        clean = clean_nexus_meta(meta)
        if clean is None:
            raise ManagerError("N 网模组信息无效（缺少 mod_id）。")
        old = mod.get("nexus")
        mod["nexus"] = clean
        try:
            self._save_library()
        except Exception:
            if old is None:
                mod.pop("nexus", None)
            else:
                mod["nexus"] = old
            raise
        logging.info("attached nexus mod %s to %s", clean.get("mod_id"), mod.get("name"))
        return mod

    # ---- 分类 ------------------------------------------------------------- #
    @staticmethod
    def _classify_file(rel_parts: tuple[str, ...]) -> tuple[Optional[str], Optional[str], Optional[str]]:
        """返回 (游戏内相对路径, 类型, 跳过原因)。三者都为 None 表示静默忽略。"""
        parts = list(rel_parts)
        fname = parts[-1]
        ext = PurePosixPath(fname).suffix.lower()
        dir_parts = parts[:-1]

        if fname.casefold() in (".ds_store", "thumbs.db") or any(
            p.casefold() == "__macosx" for p in dir_parts
        ):
            return None, None, None

        if ext in BINARY_EXTS:
            return (
                None,
                None,
                f"可执行文件不自动安装：{'/'.join(parts)}（请按作者说明手动放到 ReadyOrNot/Binaries/Win64）",
            )
        if ext in CONFIG_EXTS:
            return None, None, f"配置文件不自动覆盖：{'/'.join(parts)}"
        if ext in DOC_EXTS:
            return None, None, None
        if ext not in SUPPORTED_EXTS:
            return None, None, f"不认识的文件类型，已跳过：{'/'.join(parts)}"

        target: Optional[str] = None
        folded = [p.casefold() for p in dir_parts]
        for idx, seg in enumerate(folded):
            if seg in _ANCHOR_MAP:
                prefix = _ANCHOR_MAP[seg]
                rest = "/".join(parts[idx + 1:])
                target = f"{prefix}/{rest}" if prefix else f"ReadyOrNot/{rest}"
                break

        if ext in PAK_EXTS:
            if target and target.casefold().startswith("readyornot/content/paks/~mods/"):
                return target, "pak", None
            return f"{MODS_REL}/{fname}", "pak", None

        kind = {".bank": "fmod", ".mp4": "movie", ".ogg": "voice"}[ext]
        if target:
            return target, kind, None
        if ext == ".bank":
            return f"ReadyOrNot/Content/FMOD/Desktop/{fname}", kind, None
        if ext == ".mp4":
            return f"ReadyOrNot/Content/Movies/{fname}", kind, None
        # .ogg 语音包：保留包内的文件夹结构（语音包文件夹名通常就是包名）
        return f"ReadyOrNot/Content/VO_MOD/{'/'.join(parts)}", kind, None

    # ---- 导入：解包 -> 计划 ------------------------------------------------ #
    def _extract_source(self, source: Path, dest: Path) -> None:
        if source.is_dir():
            shutil.copytree(source, dest, dirs_exist_ok=True, symlinks=False)
            return
        suffix = source.suffix.lower()
        if suffix == ".zip":
            _extract_zip(source, dest)
            return
        if suffix in (".7z", ".rar"):
            _extract_archive_with_tool(source, dest)
            return
        shutil.copy2(source, dest / source.name)

    def plan_install(self, source, name: Optional[str] = None) -> InstallPlan:
        if not self.game_dir:
            raise ManagerError("还没有设置 Ready or Not 游戏目录。")
        source = Path(source)
        if not source.exists():
            raise ManagerError(f"找不到文件或文件夹：{source}")
        if name is None:
            name = (source.name if source.is_dir() else source.stem).strip() or "未命名模组"

        self.staging_root.mkdir(parents=True, exist_ok=True)
        staging = self.staging_root / f"{int(time.time())}_{uuid.uuid4().hex[:8]}"
        staging.mkdir(parents=True)
        content = staging / "content"
        content.mkdir()
        try:
            self._extract_source(source, content)
            plan = InstallPlan(source=source, name=name, staging_dir=staging)
            all_files = [
                p for p in content.rglob("*") if p.is_file() and not p.is_symlink()
            ]
            for p in sorted(all_files, key=lambda x: str(x).casefold()):
                rel_parts = p.relative_to(content).parts
                target, kind, reason = self._classify_file(rel_parts)
                if target is None:
                    if reason:
                        plan.skipped.append(("/".join(rel_parts), reason))
                    continue
                plan.files.append(
                    FileMapping(src=p, rel=target, size=p.stat().st_size, kind=kind or "other")
                )
            self._check_conflicts(plan)
            return plan
        except Exception:
            shutil.rmtree(staging, ignore_errors=True)
            raise

    def _check_conflicts(self, plan: InstallPlan) -> None:
        occupied: dict[str, str] = {}
        for mod in self.mods:
            for item in _mod_files(mod):
                occupied[item["rel"].casefold()] = mod.get("name", "?")
        seen: set[str] = set()
        for fm in plan.files:
            key = fm.rel.casefold()
            if key in seen:
                plan.conflicts.append(f"包内文件重名，映射到同一位置：{fm.rel}")
            seen.add(key)
            if key in occupied:
                plan.conflicts.append(f"目标已被模组「{occupied[key]}」占用：{fm.rel}")
            elif self.game_dir and (self.game_dir / fm.rel).exists():
                plan.conflicts.append(f"目标位置已存在文件（不是本工具安装的）：{fm.rel}")

    def _cleanup_plan_files(self, plan: InstallPlan) -> None:
        shutil.rmtree(plan.staging_dir, ignore_errors=True)
        if plan.cleanup_source:
            try:
                plan.source.unlink()
            except OSError:
                pass

    def discard_plan(self, plan: InstallPlan) -> None:
        self._cleanup_plan_files(plan)

    # ---- 安装 / 启用 / 禁用 / 卸载 --------------------------------------- #
    def install(self, plan: InstallPlan) -> dict:
        try:
            if not self.game_dir:
                raise ManagerError("还没有设置 Ready or Not 游戏目录。")
            for fm in plan.files:
                if not fm.src.is_file():
                    raise ManagerError(f"暂存文件不存在：{fm.src}")
            plan.conflicts = []
            self._check_conflicts(plan)
            if plan.conflicts:
                raise ManagerError("存在文件冲突：" + "；".join(plan.conflicts[:3]))
            if not plan.files:
                raise ManagerError("没有可安装的文件。")

            moved: list[Path] = []
            try:
                for fm in plan.files:
                    dest = self.game_dir / fm.rel
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    if dest.exists():
                        raise ManagerError(f"目标位置已存在文件：{fm.rel}")
                    shutil.move(str(fm.src), str(dest))
                    moved.append(dest)
            except Exception:
                for dest in reversed(moved):
                    try:
                        dest.unlink()
                    except OSError:
                        pass
                raise

            entry = {
                "id": uuid.uuid4().hex,
                "name": plan.name,
                "source": plan.source_name or str(plan.source),
                "installed_at": datetime.now().astimezone().isoformat(timespec="seconds"),
                "enabled": True,
                "kind": _kind_summary(plan.files),
                "bytes": sum(f.size for f in plan.files),
                "files": [{"rel": f.rel, "size": f.size} for f in plan.files],
            }
            nexus = clean_nexus_meta(plan.nexus)
            if nexus:
                entry["nexus"] = nexus
            self.mods.append(entry)
            try:
                self._save_library()
            except Exception:
                self.mods.remove(entry)
                for dest in reversed(moved):
                    try:
                        dest.unlink()
                    except OSError:
                        pass
                raise
            logging.info("installed mod %s (%d files)", entry["name"], len(plan.files))
            return entry
        finally:
            self._cleanup_plan_files(plan)

    def set_enabled(self, mod_id: str, enabled: bool) -> None:
        mod = self._require_mod(mod_id)
        if bool(mod.get("enabled")) == enabled:
            return
        if not self.game_dir:
            raise ManagerError("还没有设置 Ready or Not 游戏目录。")
        rels = [item["rel"] for item in _mod_files(mod)]
        if not rels:
            raise ManagerError("该模组没有登记任何文件。")

        if enabled:
            pairs = [
                (self.stash_root / mod_id / rel, self.game_dir / rel) for rel in rels
            ]
        else:
            pairs = [
                (self.game_dir / rel, self.stash_root / mod_id / rel) for rel in rels
            ]

        action = "启用" if enabled else "禁用"
        missing = [str(src) for src, _ in pairs if not src.is_file()]
        if missing:
            raise ManagerError(f"无法{action}：以下文件缺失：\n" + "\n".join(missing[:8]))
        blocking = [str(dst) for _, dst in pairs if dst.exists()]
        if blocking:
            raise ManagerError("目标位置已存在文件，无法移动：\n" + "\n".join(blocking[:8]))

        done: list[tuple[Path, Path]] = []
        try:
            for src, dst in pairs:
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.move(str(src), str(dst))
                done.append((src, dst))
        except Exception:
            for src, dst in reversed(done):
                try:
                    src.parent.mkdir(parents=True, exist_ok=True)
                    shutil.move(str(dst), str(src))
                except OSError:
                    pass
            raise

        mod["enabled"] = enabled
        try:
            self._save_library()
        except Exception:
            for src, dst in reversed(done):
                try:
                    src.parent.mkdir(parents=True, exist_ok=True)
                    shutil.move(str(dst), str(src))
                except OSError:
                    pass
            mod["enabled"] = not enabled
            raise

        if enabled:
            shutil.rmtree(self.stash_root / mod_id, ignore_errors=True)
        logging.info("%s mod %s", action, mod.get("name"))

    def scan_untracked_mods(self) -> list[dict]:
        """扫描 ~mods 里已有但未登记的文件，按文件夹或同名文件分组。"""
        if not self.game_dir:
            raise ManagerError("还没有设置 Ready or Not 游戏目录。")
        base = self.mods_dir()
        if not base.is_dir():
            return []
        tracked: set[str] = set()
        for mod in self.mods:
            for item in _mod_files(mod):
                rel = item.get("rel")
                if isinstance(rel, str):
                    tracked.add(rel.casefold())

        groups: dict[str, dict] = {}
        try:
            paths = sorted(base.rglob("*"), key=lambda p: str(p).casefold())
        except OSError:
            paths = []
        for path in paths:
            if not path.is_file():
                continue
            try:
                rel = path.relative_to(self.game_dir).as_posix()
                rel_mods = path.relative_to(base)
            except (ValueError, OSError):
                continue
            if rel.casefold() in tracked:
                continue
            if len(rel_mods.parts) > 1:
                name = rel_mods.parts[0]
                key = "dir:" + name.casefold()
            else:
                name = path.stem
                key = "file:" + name.casefold()
            try:
                size = path.stat().st_size
            except OSError:
                size = 0
            bucket = groups.get(key)
            if bucket is None:
                bucket = {
                    "key": key,
                    "name": name,
                    "kind": "",
                    "bytes": 0,
                    "files": [],
                }
                groups[key] = bucket
            bucket["files"].append({"rel": rel, "size": size})
            bucket["bytes"] += size

        out = list(groups.values())
        for bucket in out:
            bucket["kind"] = _scan_kind_summary(bucket["files"])
            bucket["files"].sort(key=lambda row: str(row["rel"]).casefold())
        out.sort(key=lambda group: str(group["name"]).casefold())
        return out

    def adopt_untracked_mods(self, keys: Optional[list[str]] = None) -> list[dict]:
        """把扫描到的文件组加入本工具模组库，不移动文件。"""
        wanted = None
        if keys is not None:
            wanted = {str(key or "") for key in keys if str(key or "")}
            if not wanted:
                return []
        scanned = self.scan_untracked_mods()
        if wanted is not None:
            scanned = [group for group in scanned if group["key"] in wanted]
        if not scanned:
            return []
        now = datetime.now().astimezone().isoformat(timespec="seconds")
        added: list[dict] = []
        for group in scanned:
            entry = {
                "id": uuid.uuid4().hex,
                "name": group["name"],
                "source": "",
                "installed_at": now,
                "enabled": True,
                "kind": group["kind"],
                "bytes": group["bytes"],
                "files": [
                    {"rel": row["rel"], "size": row["size"]}
                    for row in group["files"]
                ],
            }
            self.mods.append(entry)
            added.append(entry)
        try:
            self._save_library()
        except Exception:
            del self.mods[-len(added):]
            raise
        logging.info("adopted %d scanned mod groups", len(added))
        return added


    def uninstall(self, mod_id: str) -> None:
        mod = self._require_mod(mod_id)
        if not self.game_dir:
            raise ManagerError("还没有设置 Ready or Not 游戏目录。")
        rels = [item["rel"] for item in _mod_files(mod)]
        if mod.get("enabled"):
            base = self.game_dir
        else:
            base = self.stash_root / mod_id

        errors: list[str] = []
        for rel in rels:
            path = base / rel
            try:
                if path.exists():
                    path.unlink()
            except OSError as exc:
                errors.append(f"{rel}: {exc}")
        if errors:
            # 记录保留，方便用户处理完后再卸载
            self._save_library()
            raise ManagerError("部分文件未能删除：\n" + "\n".join(errors[:8]))

        shutil.rmtree(self.stash_root / mod_id, ignore_errors=True)
        cover = _safe_cover_name(mod.get("cover"))
        if cover:
            try:
                (self.data_dir / "covers" / cover).unlink()
            except OSError:
                pass
        self.mods.remove(mod)
        self._save_library()
        logging.info("uninstalled mod %s", mod.get("name"))
