#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""RON Mod Manager 本地网页界面（纯标准库）。

- 只监听 127.0.0.1 的随机端口，所有 /api/* 都要带启动时生成的 token。
- N 网检索走 v2 GraphQL（无需 API key）；下载走 v1（需要个人 API key / nxm key）。
- “启动实测”会暂时只启用一个模组并启动游戏，结果绑定当前游戏构建。
- 支持把 nxm:// 链接转发给正在运行的实例；没在运行就自己启动并排队处理。
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import shutil
import subprocess
import sys
import threading
import time
import uuid
import webbrowser
from collections import deque
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Optional
from urllib.parse import parse_qs, urlparse

import win_nxm
from ai_client import AIClient, AIError, AI_PRESETS, AI_PROVIDERS, split_text_chunks
from nexus_client import (
    APP_VERSION,
    CATEGORIES,
    NexusClient,
    NexusError,
    build_stored_meta,
    parse_mod_url,
    parse_nxm,
    pick_latest_file,
)
from ron_boottest import BootTestController, GameOps
from ron_compat import (
    GROUP_TEST_KEY,
    GameBuild,
    attach_official_version,
    attach_version_target,
    evaluate_times,
    load_test_records,
    read_game_build,
    summarize,
    test_is_current,
    untracked_mod_files,
)
from ron_version import (
    CACHE_NAME,
    cache_is_fresh,
    fetch_official_version,
    find_official_version,
    load_cached_version,
    save_cached_version,
)
from ron_mod_manager import (
    DATA_ENV,
    MAX_EXTRACT_BYTES,
    InstallPlan,
    ManagerError,
    RonModManager,
    _format_size,
    _mod_files,
    _safe_cover_name,
    clean_nexus_meta,
    default_data_dir,
    read_configured_data_dir,
    write_data_dir_config,
)
from ron_modpack import (
    MAX_PACK_BYTES,
    PackInspection,
    export_modpack,
    inspect_modpack,
    install_pack,
)

if getattr(sys, "frozen", False):
    SCRIPT_DIR = Path(getattr(sys, "_MEIPASS", Path(sys.executable).resolve().parent))
else:
    SCRIPT_DIR = Path(__file__).resolve().parent
HTML_PATH = SCRIPT_DIR / "webui.html"
ASSETS_DIR = SCRIPT_DIR / "assets"
ASSET_TYPES = {
    "ron-hero.jpg": "image/jpeg",
    "ron-header.jpg": "image/jpeg",
    "ron-backdrop.jpg": "image/jpeg",
    "ron-logo.png": "image/png",
    "favicon.png": "image/png",
    "favicon.ico": "image/x-icon",
}
MOD_COVER_TYPES = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".gif": "image/gif",
}
MAX_MOD_COVER_BYTES = 10 * 1024 * 1024

AI_CATEGORIES_ZH = (
    "武器",
    "配件",
    "玩法",
    "AI",
    "地图",
    "视觉",
    "角色/服装",
    "音频",
    "界面",
    "性能/优化",
    "其它",
)


class ApiError(Exception):
    def __init__(self, message: str, status: int = 400, extra: Optional[dict] = None):
        super().__init__(message)
        self.status = status
        self.extra = extra or {}


def _safe_upload_name(name: str) -> str:
    base = Path(str(name or "")).name.strip()
    base = "".join(
        ch for ch in base if ch.isprintable() and ch not in '<>:"/\\|?*'
    ).strip(". ")
    if not base:
        base = "mod.zip"
    stem, suffix = os.path.splitext(base)
    return (stem[:100] or "mod") + suffix[-16:]


def _as_int(value, label: str) -> int:
    try:
        number = int(value)
    except (TypeError, ValueError):
        raise ApiError(f"{label}编号无效。")
    if number <= 0:
        raise ApiError(f"{label}编号无效。")
    return number


def _mod_cover_extension(data: bytes) -> str:
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return ".png"
    if data.startswith(b"\xff\xd8\xff"):
        return ".jpg"
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return ".gif"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return ".webp"
    raise ApiError("只支持 PNG、JPG、GIF、WebP 图片。", 400)


_NEXUS_FILE_NOISE = {
    "mod", "mods", "file", "files", "update", "version", "final",
    "main", "optional", "pak", "paks", "pack", "repack",
}


def _filename_search_tokens(value: str) -> list[str]:
    """从下载文件名里提取 N 网检索词，去掉包号、版本、日期和随机串。"""
    name = Path(str(value or "")).name
    stem = Path(name).stem
    if Path(stem).suffix.lower() == ".tar":
        stem = Path(stem).stem
    text = re.sub(
        r"(?i)\b\d{4}[-_.]\d{2}[-_.]\d{2}(?:[t _-]\d{2}[-_:]\d{2}(?:[-_:]\d{2})?z?)?\b",
        " ",
        stem,
    )
    text = re.sub(r"(?i)\b\d{8,14}\b", " ", text)
    text = re.sub(r"(?i)(?<![a-z0-9])v?\d+(?:[._]\d+)+(?![a-z0-9])", " ", text)
    tokens = []
    seen = set()
    for token in re.findall(r"[^\W_]+", text, flags=re.UNICODE):
        low = token.casefold()
        if low in _NEXUS_FILE_NOISE:
            continue
        if low.startswith("pakchunk") or len(token) <= 1:
            continue
        if token.isdigit():
            continue
        if len(token) >= 8 and any(ch.isdigit() for ch in token) and any(ch.isalpha() for ch in token):
            continue
        if low in seen:
            continue
        seen.add(low)
        tokens.append(token)
    return tokens[:8]


def _nexus_word_key(token: str) -> str:
    word = str(token or "").casefold()
    if len(word) > 3 and word.endswith("s") and not word.endswith("ss"):
        word = word[:-1]
    return word


def _nexus_token_weight(token: str) -> float:
    size = len(str(token or ""))
    if size <= 3:
        return 1.0
    if size <= 6:
        return 1.5
    return 2.0


def _nexus_search_queries(tokens: list[str]) -> list[str]:
    queries = []
    seen = set()

    def add(parts):
        query = " ".join(parts).strip()[:100]
        key = query.casefold()
        if query and key not in seen:
            seen.add(key)
            queries.append(query)

    add(tokens)
    if len(tokens) > 2:
        add(tokens[:-1])
    if len(tokens) > 3:
        add(tokens[:-2])
    if len(tokens) > 2:
        add(tokens[1:])
    return queries[:3]


def _score_nexus_candidate(tokens: list[str], name: str) -> tuple[float, int]:
    candidate_tokens = {
        _nexus_word_key(token)
        for token in re.findall(r"[^\W_]+", str(name or ""), flags=re.UNICODE)
    }
    wanted = []
    seen = set()
    for token in tokens:
        key = _nexus_word_key(token)
        if key and key not in seen:
            seen.add(key)
            wanted.append(key)
    total = sum(_nexus_token_weight(token) for token in wanted)
    matched = [token for token in wanted if token in candidate_tokens]
    matched_weight = sum(_nexus_token_weight(token) for token in matched)
    return (round(matched_weight / total, 4) if total else 0.0), len(matched)


def _rank_nexus_candidates(tokens: list[str], items: list[dict]) -> list[dict]:
    ranked = []
    seen = set()
    for order, item in enumerate(items):
        if not isinstance(item, dict):
            continue
        try:
            mod_id = int(item.get("mod_id") or 0)
        except (TypeError, ValueError):
            continue
        if mod_id <= 0 or mod_id in seen:
            continue
        seen.add(mod_id)
        cand = dict(item)
        score, matched = _score_nexus_candidate(tokens, cand.get("name") or "")
        cand["match_score"] = score
        cand["matched_tokens"] = matched
        cand["_order"] = order
        ranked.append(cand)
    ranked.sort(
        key=lambda x: (
            -float(x.get("match_score") or 0),
            -int(x.get("matched_tokens") or 0),
            int(x.get("_order") or 0),
        )
    )
    return ranked


def _nexus_match_confident(top: Optional[dict], second: Optional[dict]) -> bool:
    if not top:
        return False
    if int(top.get("matched_tokens") or 0) < 2:
        return False
    score = float(top.get("match_score") or 0)
    if score < 0.8:
        return False
    if second and score - float(second.get("match_score") or 0) < 0.15:
        return False
    return True


def _nexus_candidate_view(item: dict) -> dict:
    return {
        "mod_id": int(item.get("mod_id") or 0),
        "name": item.get("name") or "",
        "author": item.get("author") or "",
        "summary": item.get("summary") or "",
        "thumbnail": item.get("thumbnail") or "",
        "url": item.get("url") or "",
        "category_label": item.get("category_label") or item.get("category") or "",
        "match_score": float(item.get("match_score") or 0),
        "matched_tokens": int(item.get("matched_tokens") or 0),
    }


def _pick_folder_dialog(description: str) -> Optional[str]:
    """用 Windows 自带的 WinForms 文件夹选择框；取消返回 None。"""
    if os.name != "nt":
        raise ApiError("目录选择窗口仅支持 Windows，请手动输入路径。")
    desc = description.replace("'", "''")
    script = f"""
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8
Add-Type -AssemblyName System.Windows.Forms
$owner = New-Object System.Windows.Forms.Form
$owner.TopMost = $true
$owner.ShowInTaskbar = $false
$owner.Opacity = 0
$owner.Show()
$dlg = New-Object System.Windows.Forms.FolderBrowserDialog
$dlg.Description = '{desc}'
$dlg.ShowNewFolderButton = $false
if ($dlg.ShowDialog($owner) -eq [System.Windows.Forms.DialogResult]::OK) {{
  [Console]::Out.Write($dlg.SelectedPath)
}}
$owner.Close()
"""
    encoded = base64.b64encode(script.encode("utf-16-le")).decode("ascii")
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        proc = subprocess.run(
            ["powershell.exe", "-NoProfile", "-STA", "-EncodedCommand", encoded],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=600,
            creationflags=flags,
        )
    except subprocess.TimeoutExpired as exc:
        raise ApiError("选择目录超时，请重试或手动输入路径。") from exc
    except OSError as exc:
        raise ApiError(f"无法打开目录选择窗口：{exc}") from exc
    if proc.returncode != 0:
        err = (proc.stderr or b"").decode("utf-8", errors="replace").strip()
        raise ApiError("无法打开目录选择窗口。" + (f"\n{err[:300]}" if err else ""))
    selected = (proc.stdout or b"").decode("utf-8", errors="replace").strip()
    return selected or None


class LocalApp:
    """供 HTTP 层调用的应用对象；改变模组文件的操作串行执行。"""

    UI_POLL_STALE_SEC = 45.0
    NEXUS_FILTER_TTL = 600.0

    def __init__(
        self,
        manager: RonModManager,
        token: str,
        html: str,
        *,
        nexus_client: Optional[NexusClient] = None,
        initial_nxm: Optional[str] = None,
        boot_ops_factory=None,
        ai_client_factory=None,
        official_fetcher=None,
    ):
        self.manager = manager
        self.token = token
        self.html = html
        self.lock = threading.RLock()
        self.pending: dict[str, tuple[InstallPlan, float]] = {}
        self.uploads = manager.data_dir / "uploads"
        self.uploads.mkdir(parents=True, exist_ok=True)
        self.covers_dir = manager.data_dir / "covers"
        self.covers_dir.mkdir(parents=True, exist_ok=True)

        self.secrets_path = manager.data_dir / "secrets.json"
        raw = manager._read_json(self.secrets_path, {})  # noqa: SLF001
        self._secrets = raw if isinstance(raw, dict) else {}
        self.nexus = nexus_client or NexusClient(self._nexus_api_key)
        self._nexus_filter_cache: dict[tuple[str, bool], tuple[float, dict]] = {}
        self._nexus_filter_lock = threading.Lock()
        saved_account = manager._settings.get("nexus_account")  # noqa: SLF001
        self.nexus_account: Optional[dict] = (
            saved_account if isinstance(saved_account, dict) else None
        )

        self.inbox: deque[str] = deque()
        if initial_nxm:
            self.inbox.append(initial_nxm)
        self._last_ui_poll = 0.0
        self.ui_url = ""

        self.boot_ops_factory = boot_ops_factory or (
            lambda: GameOps(self.manager.game_dir)
        )
        self.boot_test: Optional[BootTestController] = None
        self._resume_boot_test()

        self.ai_client_factory = ai_client_factory
        self.ai_lock = threading.Lock()
        self.translations_path = manager.data_dir / "ai_translations.json"
        self.exports_dir = manager.data_dir / "exports"
        self.exports_dir.mkdir(parents=True, exist_ok=True)
        self.imports_dir = manager.data_dir / "imports"
        self.imports_dir.mkdir(parents=True, exist_ok=True)
        self.pending_packs: dict[str, dict] = {}
        self._cleanup_old_imports()

        self.version_cache_path = manager.data_dir / CACHE_NAME
        self.official_fetcher = official_fetcher or fetch_official_version
        self.version_lock = threading.Lock()
        self.official_version_cache = load_cached_version(self.version_cache_path)
        self._official_error = ""

    # ---- 小工具 ------------------------------------------------------------ #
    @staticmethod
    def _unlink(path: Path) -> None:
        try:
            path.unlink()
        except OSError:
            pass

    def has_active_boot_test(self) -> bool:
        with self.lock:
            return bool(self.boot_test is not None and self.boot_test.active)

    def _require_no_boot_test(self) -> None:
        if self.has_active_boot_test():
            raise ApiError(
                "启动实测进行中。请先完成实测、关闭游戏并恢复模组状态，再操作。", 409
            )

    def _resume_boot_test(self) -> None:
        session_path = self.manager.data_dir / "compat_session.json"
        if not session_path.is_file():
            return
        try:
            ops = self.boot_ops_factory()
            controller = BootTestController(
                self.manager,
                game_ops=ops,
                lock=self.lock,
                session_path=session_path,
            )
        except Exception:  # noqa: BLE001
            logging.exception("恢复启动实测状态失败")
            return
        if controller.active:
            self.boot_test = controller
        else:
            controller.stop()

    # ---- 密钥 / 设置 -------------------------------------------------------- #
    def _nexus_api_key(self) -> str:
        env_key = (os.environ.get("NEXUS_API_KEY") or "").strip()
        if env_key:
            return env_key
        return str(self._secrets.get("nexus_api_key") or "").strip()

    def _api_key_source(self) -> str:
        if (os.environ.get("NEXUS_API_KEY") or "").strip():
            return "env"
        if str(self._secrets.get("nexus_api_key") or "").strip():
            return "file"
        return "none"

    def _save_secrets(self) -> None:
        self.manager._write_json(self.secrets_path, self._secrets)  # noqa: SLF001
        try:
            os.chmod(self.secrets_path, 0o600)
        except OSError:
            pass

    def _cleanup_old_imports(self) -> None:
        cutoff = time.time() - 24 * 3600
        try:
            for path in self.imports_dir.iterdir():
                try:
                    if path.is_dir() and path.stat().st_mtime < cutoff:
                        shutil.rmtree(path, ignore_errors=True)
                except OSError:
                    continue
        except OSError:
            pass

    # ---- AI 设置 / 客户端 -------------------------------------------------- #
    def _ai_config(self) -> dict:
        cfg = self.manager._settings.get("ai")  # noqa: SLF001
        if not isinstance(cfg, dict):
            cfg = {}
        provider = str(cfg.get("provider") or "deepseek").strip().lower()
        if provider not in AI_PRESETS:
            provider = "deepseek"
        preset = AI_PRESETS[provider]
        return {
            "provider": provider,
            "base_url": str(cfg.get("base_url") or preset["base_url"]).strip(),
            "model": str(cfg.get("model") or preset["model"]).strip(),
            "auto_translate": bool(cfg.get("auto_translate", False)),
        }

    def _ai_api_key(self, provider: str) -> str:
        preset = AI_PRESETS.get(provider) or AI_PRESETS["deepseek"]
        env_key = (os.environ.get(preset.get("env") or "") or "").strip()
        if env_key:
            return env_key
        keys = self._secrets.get("ai_api_keys")
        if isinstance(keys, dict):
            return str(keys.get(provider) or "").strip()
        return ""

    def _ai_key_source(self, provider: str) -> str:
        preset = AI_PRESETS.get(provider) or AI_PRESETS["deepseek"]
        if (os.environ.get(preset.get("env") or "") or "").strip():
            return "env"
        keys = self._secrets.get("ai_api_keys")
        if isinstance(keys, dict) and str(keys.get(provider) or "").strip():
            return "file"
        return "none"

    def _ai_view_locked(self) -> dict:
        cfg = self._ai_config()
        keys_view = {}
        for provider in AI_PROVIDERS:
            key = self._ai_api_key(provider)
            keys_view[provider] = {
                "set": bool(key),
                "source": self._ai_key_source(provider),
                "hint": (("…" + key[-4:]) if len(key) >= 8 else "已保存") if key else "",
            }
        active_key = self._ai_api_key(cfg["provider"])
        presets = {
            name: {
                "label": preset["label"],
                "base_url": preset["base_url"],
                "model": preset["model"],
                "env": preset["env"],
            }
            for name, preset in AI_PRESETS.items()
        }
        return {
            "provider": cfg["provider"],
            "base_url": cfg["base_url"],
            "model": cfg["model"],
            "auto_translate": cfg["auto_translate"],
            "api_key_set": bool(active_key),
            "api_key_source": self._ai_key_source(cfg["provider"]),
            "api_key_hint": keys_view[cfg["provider"]]["hint"],
            "configured": bool(active_key and cfg["base_url"] and cfg["model"]),
            "presets": presets,
            "keys": keys_view,
            "categories": list(AI_CATEGORIES_ZH),
        }

    def _make_ai_client(self) -> AIClient:
        if self.ai_client_factory is not None:
            return self.ai_client_factory()
        cfg = self._ai_config()
        key = self._ai_api_key(cfg["provider"])
        if not key:
            raise ApiError(
                "还没有配置 AI API Key。请到“设置”里填写 DeepSeek 或 OpenAI 格式的 API Key、Base URL 和模型。",
                400,
            )
        if not cfg["base_url"] or not cfg["model"]:
            raise ApiError("AI 配置不完整，请到“设置”里填写 Base URL 和模型。", 400)
        return AIClient(cfg["provider"], cfg["base_url"], cfg["model"], key)

    def settings_view(self) -> dict:
        with self.lock:
            key = self._nexus_api_key()
            hint = ""
            if key:
                hint = ("…" + key[-4:]) if len(key) >= 8 else "已保存"
            next_dir = ""
            if not os.environ.get(DATA_ENV):
                configured = read_configured_data_dir()
                if configured:
                    try:
                        if os.path.normcase(str(configured.resolve())) != os.path.normcase(
                            str(self.manager.data_dir.resolve())
                        ):
                            next_dir = str(configured)
                    except OSError:
                        next_dir = str(configured)
            return {
                "api_key_set": bool(key),
                "api_key_source": self._api_key_source(),
                "api_key_hint": hint,
                "account": self.nexus_account,
                "nxm": win_nxm.nxm_status(),
                "ai": self._ai_view_locked(),
                "data_dir": str(self.manager.data_dir),
                "data_dir_next": next_dir,
                "data_dir_configurable": not bool(os.environ.get(DATA_ENV)),
                "version": APP_VERSION,
            }

    def pick_data_dir(self) -> dict:
        selected = _pick_folder_dialog("选择新的数据目录（建议选择空文件夹）")
        return {"cancelled": not bool(selected), "path": selected or ""}

    def change_data_dir(self, path: str) -> dict:
        if os.environ.get(DATA_ENV):
            raise ApiError("当前数据目录由环境变量 RONMM_DATA_DIR 指定，不能在界面中更改。", 409)
        raw = str(path or "").strip().strip('"')
        if not raw:
            raise ApiError("请输入新的数据目录。")
        target = Path(raw).expanduser()
        if not target.is_absolute():
            raise ApiError("请输入完整的数据目录路径（例如 D:\\RONModManagerData）。")
        target = target.resolve()
        with self.lock:
            self._require_no_boot_test()
            current = self.manager.data_dir.resolve()
            current_key = os.path.normcase(str(current))
            target_key = os.path.normcase(str(target))
            if target_key == current_key:
                return {
                    "cancelled": False,
                    "restart_required": False,
                    "message": "当前已经在使用这个数据目录。",
                    "settings": self.settings_view(),
                }
            try:
                if os.path.commonpath([current_key, target_key]) == current_key:
                    raise ApiError("新的数据目录不能放在当前数据目录里面。")
            except ValueError:
                pass
            if target.exists():
                if not target.is_dir():
                    raise ApiError("新的数据目录路径指向了一个文件。")
                try:
                    if any(target.iterdir()):
                        raise ApiError("新的数据目录必须是空文件夹。")
                except OSError as exc:
                    raise ApiError(f"无法读取新的数据目录：{exc}") from exc
            existed = target.exists()
            try:
                target.mkdir(parents=True, exist_ok=True)
                def _skip_local(_dir, names):
                    skip = {
                        "last_url.txt",
                        "ron_mod_manager.log",
                        "data_dir.txt",
                        "staging",
                    }
                    return [name for name in names if name in skip or name.endswith(".log")]

                shutil.copytree(current, target, dirs_exist_ok=True, ignore=_skip_local)
                write_data_dir_config(target)
            except (OSError, ApiError) as exc:
                try:
                    if existed:
                        for child in list(target.iterdir()):
                            if child.is_dir() and not child.is_symlink():
                                shutil.rmtree(child, ignore_errors=True)
                            else:
                                child.unlink(missing_ok=True)
                    else:
                        shutil.rmtree(target, ignore_errors=True)
                except OSError:
                    pass
                if isinstance(exc, ApiError):
                    raise
                raise ApiError(f"复制数据目录失败：{exc}") from exc
            except Exception as exc:  # noqa: BLE001
                try:
                    if existed:
                        for child in list(target.iterdir()):
                            if child.is_dir() and not child.is_symlink():
                                shutil.rmtree(child, ignore_errors=True)
                            else:
                                child.unlink(missing_ok=True)
                    else:
                        shutil.rmtree(target, ignore_errors=True)
                except OSError:
                    pass
                raise ApiError(f"设置数据目录失败：{exc}") from exc
            return {
                "cancelled": False,
                "restart_required": True,
                "message": "已复制当前数据并保存新目录；请关闭并重新运行程序后生效。",
                "settings": self.settings_view(),
            }

    def save_api_key(self, api_key: str) -> dict:
        key = str(api_key or "").strip()
        if key:
            self._secrets["nexus_api_key"] = key
        else:
            self._secrets.pop("nexus_api_key", None)
        try:
            self._save_secrets()
        except Exception as exc:  # noqa: BLE001
            raise ApiError(f"保存 API key 失败：{exc}")
        self.nexus_account = None
        try:
            self.manager._settings.pop("nexus_account", None)  # noqa: SLF001
            self.manager._save_settings()  # noqa: SLF001
        except Exception:  # noqa: BLE001
            logging.exception("清除账号缓存失败")
        return self.settings_view()

    def validate_nexus_key(self) -> dict:
        info = self.nexus.validate_key()
        self.nexus_account = info
        try:
            self.manager._settings["nexus_account"] = info  # noqa: SLF001
            self.manager._save_settings()  # noqa: SLF001
        except Exception:  # noqa: BLE001
            logging.exception("保存账号信息失败")
        return self.settings_view()

    def set_nxm_handler(self, enabled: bool) -> dict:
        try:
            win_nxm.set_nxm_handler(bool(enabled))
        except Exception as exc:  # noqa: BLE001
            raise ApiError(f"设置 nxm 处理器失败：{exc}")
        return self.settings_view()

    def save_ai_settings(self, payload: dict) -> dict:
        with self.lock:
            provider = str(payload.get("provider") or "").strip().lower()
            if provider not in AI_PROVIDERS:
                raise ApiError("不支持的 AI 提供方；只支持 DeepSeek 和 OpenAI 格式。")
            preset = AI_PRESETS[provider]
            base_url = str(payload.get("base_url") or "").strip() or preset["base_url"]
            if not re.match(r"^https?://", base_url, re.IGNORECASE):
                raise ApiError("AI Base URL 需要以 http:// 或 https:// 开头。")
            if len(base_url) > 500:
                raise ApiError("AI Base URL 过长。")
            model = str(payload.get("model") or "").strip() or preset["model"]
            if len(model) > 200:
                raise ApiError("AI 模型名称过长。")
            auto = bool(payload.get("auto_translate"))

            keys = self._secrets.get("ai_api_keys")
            if not isinstance(keys, dict):
                keys = {}
            if payload.get("clear_key"):
                keys.pop(provider, None)
            else:
                new_key = str(payload.get("api_key") or "").strip()
                if new_key:
                    keys[provider] = new_key
            self._secrets["ai_api_keys"] = keys
            self.manager._settings["ai"] = {  # noqa: SLF001
                "provider": provider,
                "base_url": base_url,
                "model": model,
                "auto_translate": auto,
            }
            try:
                self._save_secrets()
                self.manager._save_settings()  # noqa: SLF001
            except Exception as exc:  # noqa: BLE001
                raise ApiError(f"保存 AI 设置失败：{exc}")
            return self.settings_view()

    def test_ai_connection(self) -> dict:
        client = self._make_ai_client()
        reply = client.chat(
            [
                {
                    "role": "system",
                    "content": "You are an API connection test. Reply with OK only.",
                },
                {"role": "user", "content": "Reply with exactly: OK"},
            ]
        )
        cfg = self._ai_config()
        return {
            "reply": reply.strip()[:100],
            "provider": cfg["provider"],
            "model": cfg["model"],
            "settings": self.settings_view(),
        }

    # ---- AI：描述翻译 ------------------------------------------------------ #
    def _translation_source_hash(self, detail: dict) -> str:
        raw = (detail.get("summary") or "") + "\n\n" + (detail.get("description_text") or "")
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()

    def _translation_items(self) -> dict:
        data = self.manager._read_json(  # noqa: SLF001
            self.translations_path, {"version": 1, "items": {}}
        )
        items = data.get("items") if isinstance(data, dict) else None
        return items if isinstance(items, dict) else {}

    def _cached_translation(self, detail: dict) -> Optional[dict]:
        source_hash = self._translation_source_hash(detail)
        with self.lock:
            entry = self._translation_items().get(str(detail.get("mod_id")))
        if isinstance(entry, dict) and entry.get("source_hash") == source_hash:
            return entry
        return None

    def _save_translation(self, mod_id: int, entry: dict) -> None:
        with self.lock:
            items = dict(self._translation_items())
            items[str(mod_id)] = entry
            self.manager._write_json(  # noqa: SLF001
                self.translations_path, {"version": 1, "items": items}
            )

    def nexus_translate(self, payload: dict) -> dict:
        mod_id = _as_int(payload.get("mod_id"), "模组")
        refresh = bool(payload.get("refresh"))
        detail = self.nexus.mod_detail(mod_id, refresh=refresh)
        if not refresh:
            cached = self._cached_translation(detail)
            if cached:
                return {"translation": cached}
        cfg = self._ai_config()
        client = self._make_ai_client()
        summary = str(detail.get("summary") or "").strip()
        description = str(detail.get("description_text") or "").strip()
        if not summary and not description:
            raise ApiError("这个模组页没有可翻译的文本。")
        source_hash = self._translation_source_hash(detail)

        summary_system = (
            "你是游戏模组页面的专业翻译。把用户给的 Ready or Not 模组简介翻译成简体中文。"
            "保留原意，不添加评论，不总结；如果原文已经是简体中文，原样返回。只输出译文。"
        )
        description_system = (
            "你是游戏模组页面的专业翻译。把用户给的 Ready or Not 模组描述翻译成简体中文。"
            "保留段落、列表、链接和技术术语；不要总结，不要添加说明；"
            "如果原文已经是简体中文，原样返回。只输出译文。"
        )

        with self.ai_lock:
            if not refresh:
                cached = self._cached_translation(detail)
                if cached:
                    return {"translation": cached}
            summary_zh = ""
            if summary:
                summary_zh = client.chat(
                    [
                        {"role": "system", "content": summary_system},
                        {"role": "user", "content": summary},
                    ],
                    temperature=0.2,
                ).strip()
            description_zh = ""
            chunks = split_text_chunks(description, 6000)
            if chunks:
                parts = []
                for index, chunk in enumerate(chunks):
                    label = (
                        f"（第 {index + 1}/{len(chunks)} 段）"
                        if len(chunks) > 1
                        else ""
                    )
                    reply = client.chat(
                        [
                            {"role": "system", "content": description_system + label},
                            {"role": "user", "content": chunk},
                        ],
                        temperature=0.2,
                    ).strip()
                    if reply:
                        parts.append(reply)
                description_zh = "\n\n".join(parts)

        record = {
            "mod_id": mod_id,
            "source_hash": source_hash,
            "summary_zh": summary_zh,
            "description_zh": description_zh,
            "translated_at": datetime.now().astimezone().isoformat(timespec="seconds"),
            "provider": cfg["provider"],
            "model": cfg["model"],
        }
        self._save_translation(mod_id, record)
        return {"translation": record}

    # ---- AI：分类 / 找模组 -------------------------------------------------- #
    def ai_classify(self, items) -> dict:
        if not isinstance(items, list):
            raise ApiError("分类请求格式无效。")
        cleaned = []
        seen = set()
        for item in items:
            if not isinstance(item, dict):
                continue
            try:
                mod_id = int(item.get("mod_id"))
            except (TypeError, ValueError):
                continue
            if mod_id <= 0 or mod_id in seen:
                continue
            seen.add(mod_id)
            cleaned.append(
                {
                    "mod_id": mod_id,
                    "name": str(item.get("name") or "")[:200],
                    "current_category": str(item.get("category") or "")[:100],
                    "summary": str(item.get("summary") or "")[:400],
                }
            )
            if len(cleaned) >= 20:
                break
        if not cleaned:
            raise ApiError("没有可分类的模组。")

        client = self._make_ai_client()
        messages = [
            {
                "role": "system",
                "content": (
                    "你是 Ready or Not 的模组整理助手。根据每个模组的名称、N 网分类和英文简介，"
                    "从以下中文分类中选出最合适的一个："
                    + "、".join(AI_CATEGORIES_ZH)
                    + "。再用不超过 60 字的中文概括模组内容，并给出最多 4 个中文标签。"
                    "不得修改 mod_id，不得添加输入列表之外的模组。"
                    '只输出 JSON，格式为 {"items":[{"mod_id":123,"category_zh":"武器",'
                    '"summary_zh":"…","tags_zh":["…"]}]}。'
                ),
            },
            {
                "role": "user",
                "content": "待分类模组：\n" + json.dumps(cleaned, ensure_ascii=False),
            },
        ]
        with self.ai_lock:
            data = client.chat_json(messages, temperature=0.2)
        raw_items = data.get("items") if isinstance(data, dict) else None
        if raw_items is None and isinstance(data, list):
            raw_items = data
        allowed = set(AI_CATEGORIES_ZH)
        by_id = {item["mod_id"]: item for item in cleaned}
        result = []
        seen_out = set()
        for raw in raw_items or []:
            if not isinstance(raw, dict):
                continue
            try:
                mod_id = int(raw.get("mod_id"))
            except (TypeError, ValueError):
                continue
            if mod_id not in by_id or mod_id in seen_out:
                continue
            seen_out.add(mod_id)
            category = str(raw.get("category_zh") or "其它").strip()
            if category not in allowed:
                category = "其它"
            tags = []
            for tag in raw.get("tags_zh") or []:
                if isinstance(tag, str) and tag.strip():
                    tags.append(tag.strip()[:20])
                if len(tags) >= 4:
                    break
            result.append(
                {
                    "mod_id": mod_id,
                    "category_zh": category,
                    "summary_zh": str(raw.get("summary_zh") or "").strip()[:200],
                    "tags_zh": tags,
                }
            )
        if not result:
            raise ApiError("AI 没有返回可用的分类结果。")
        return {"items": result, "categories": list(AI_CATEGORIES_ZH)}

    def ai_find(self, prompt: str) -> dict:
        prompt = str(prompt or "").strip()
        if not prompt:
            raise ApiError("请先描述你想要什么模组。")
        if len(prompt) > 500:
            raise ApiError("需求描述请不要超过 500 个字符。")
        client = self._make_ai_client()
        allowed_categories = [value for value, _label in CATEGORIES]
        plan_messages = [
            {
                "role": "system",
                "content": (
                    "你是 Ready or Not（Nexus Mods）的模组研究助手。"
                    "你不能编造模组；这一步只生成检索计划。只输出 JSON，不要解释，不要 Markdown。"
                ),
            },
            {
                "role": "user",
                "content": (
                    "用户需求：" + prompt + "\n"
                    "N 网可选分类：" + "、".join(allowed_categories) + "\n"
                    "请生成 2-4 个适合在 Nexus Mods 搜索的英文关键词（每个 1-3 个词）；"
                    "如需要，可从上面的分类中选择 0-2 个作为偏好。\n"
                    '只返回 JSON：{"queries":["..."],"categories":["..."],"plan":"一句中文说明"}'
                ),
            },
        ]
        with self.ai_lock:
            plan_data = client.chat_json(plan_messages, temperature=0.3)
            if not isinstance(plan_data, dict):
                raise AIError("AI 返回的检索计划格式无效。", code="bad_plan")
            queries = []
            seen_queries = set()
            for raw_query in plan_data.get("queries") or []:
                if not isinstance(raw_query, str):
                    continue
                query = raw_query.strip()
                if not query or len(query) > 80:
                    continue
                key = query.casefold()
                if key in seen_queries:
                    continue
                seen_queries.add(key)
                queries.append(query)
                if len(queries) >= 4:
                    break
            if not queries:
                raise AIError(
                    "AI 没有给出可用的搜索词，请把需求描述得更具体一些。",
                    code="bad_plan",
                )
            category_hints = [
                str(value)
                for value in (plan_data.get("categories") or [])
                if str(value) in allowed_categories
            ][:2]

            candidates_by_id: dict[int, dict] = {}
            for query in queries:
                result = self.nexus.search(
                    query, sort="relevance", page=0, page_size=5
                )
                for item in result.get("items") or []:
                    mod_id = item.get("mod_id")
                    if isinstance(mod_id, int) and mod_id not in candidates_by_id:
                        candidates_by_id[mod_id] = item
            candidates = list(candidates_by_id.values())[:24]
            if not candidates:
                raise ApiError("N 网没有找到相关模组，请换一种需求描述。")

            candidate_payload = [
                {
                    "mod_id": item.get("mod_id"),
                    "name": item.get("name"),
                    "nexus_category": item.get("category"),
                    "version": item.get("version"),
                    "summary": str(item.get("summary") or "")[:320],
                    "updated_ts": item.get("updated_ts"),
                    "downloads": item.get("downloads"),
                    "endorsements": item.get("endorsements"),
                }
                for item in candidates
            ]
            pick_messages = [
                {
                    "role": "system",
                    "content": (
                        "你是 Ready or Not 的整合模组推荐助手。"
                        "只能从候选列表中挑选，不能编造 mod_id。"
                        "根据用户需求选出最多 8 个最合适的模组；每个给出中文推荐理由、"
                        "中文分类和不超过 60 字的中文简介。中文分类必须从以下列表中选择："
                        + "、".join(AI_CATEGORIES_ZH)
                        + '。只输出 JSON，格式为 {"picks":[{"mod_id":123,"reason":"…",'
                        '"category_zh":"玩法","summary_zh":"…"}],"notes":"整体说明"}。'
                    ),
                },
                {
                    "role": "user",
                    "content": (
                        "用户需求：" + prompt + "\n"
                        "AI 初步建议的 N 网分类偏好："
                        + ("、".join(category_hints) if category_hints else "无")
                        + "\n候选模组（JSON）：\n"
                        + json.dumps(candidate_payload, ensure_ascii=False)
                    ),
                },
            ]
            pick_data = client.chat_json(pick_messages, temperature=0.2)
            if not isinstance(pick_data, dict):
                raise AIError("AI 返回的推荐结果格式无效。", code="bad_result")

        build = self._game_build()
        picks = []
        seen_picks = set()
        allowed_ai = set(AI_CATEGORIES_ZH)
        for raw in pick_data.get("picks") or []:
            if not isinstance(raw, dict):
                continue
            try:
                mod_id = int(raw.get("mod_id"))
            except (TypeError, ValueError):
                continue
            if mod_id not in candidates_by_id or mod_id in seen_picks:
                continue
            seen_picks.add(mod_id)
            item = dict(candidates_by_id[mod_id])
            category = str(raw.get("category_zh") or "").strip()
            if category not in allowed_ai:
                category = "其它"
            item["ai_reason"] = str(raw.get("reason") or "").strip()[:500]
            item["ai_category_zh"] = category
            item["ai_summary_zh"] = str(raw.get("summary_zh") or "").strip()[:300]
            item["page_relation"] = self._page_relation(item.get("updated_ts"), build)
            picks.append(item)
            if len(picks) >= 8:
                break

        fallback = False
        if not picks:
            fallback = True
            for original in candidates[:5]:
                item = dict(original)
                item["ai_reason"] = "AI 未返回有效选择，先按搜索结果顺序列出，请人工确认。"
                item["ai_category_zh"] = original.get("category_label") or "其它"
                item["ai_summary_zh"] = ""
                item["page_relation"] = self._page_relation(
                    original.get("updated_ts"), build
                )
                picks.append(item)

        notes = str(pick_data.get("notes") or "").strip()[:800]
        if fallback and not notes:
            notes = "AI 没有给出有效选择，已回退为搜索结果顺序。"
        return {
            "queries": queries,
            "categories": category_hints,
            "plan": str(plan_data.get("plan") or "").strip()[:500],
            "notes": notes,
            "picks": picks,
            "candidate_count": len(candidates),
            "fallback": fallback,
        }

    # ---- 联机整合包 -------------------------------------------------------- #
    @staticmethod
    def _safe_export_component(name: str) -> str:
        text = str(name or "").strip()
        text = re.sub(r'[<>:"/\\|?*\x00-\x1f]+', "_", text)
        text = text.strip(". ")
        return text[:80] or "RON_Modpack"

    def _expire_pending_packs_locked(self) -> None:
        cutoff = time.time() - 3600
        for pack_id, item in list(self.pending_packs.items()):
            if item.get("created", 0) < cutoff:
                self.pending_packs.pop(pack_id, None)
                shutil.rmtree(item["inspection"].root, ignore_errors=True)

    def export_modpack_bundle(self, payload: dict) -> dict:
        with self.lock:
            self._require_no_boot_test()
            if not self.manager.game_dir:
                raise ApiError("还没有设置 Ready or Not 游戏目录。")
            include_files = bool(payload.get("include_files", True))
            only_enabled = bool(payload.get("only_enabled", True))
            pack_name = str(payload.get("pack_name") or "").strip()[:120]
            notes = str(payload.get("notes") or "").strip()[:500]
            stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
            base = self._safe_export_component(pack_name or "RON_Modpack")
            path = self.exports_dir / f"{base}_{stamp}.zip"
            suffix = 2
            while path.exists():
                path = self.exports_dir / f"{base}_{stamp}_{suffix}.zip"
                suffix += 1
            return export_modpack(
                self.manager,
                path,
                include_files=include_files,
                only_enabled=only_enabled,
                pack_name=pack_name,
                notes=notes,
            )

    def open_exports_folder(self) -> dict:
        with self.lock:
            self.exports_dir.mkdir(parents=True, exist_ok=True)
            folder = self.exports_dir
        if os.name != "nt":
            raise ApiError("打开文件夹仅支持 Windows。")
        try:
            os.startfile(str(folder))  # type: ignore[attr-defined]
        except OSError as exc:
            raise ApiError(f"无法打开导出文件夹：{exc}")
        return {}

    def modpack_inspect(self, uploaded: Path, original_name: str) -> dict:
        with self.lock:
            self._require_no_boot_test()
            if not self.manager.game_dir:
                raise ApiError("还没有设置 Ready or Not 游戏目录。")
            self._expire_pending_packs_locked()
            root = self.imports_dir / uuid.uuid4().hex[:12]
            try:
                inspection = inspect_modpack(self.manager, uploaded, root)
            finally:
                self._unlink(uploaded)
            untracked = untracked_mod_files(self.manager)
            if untracked:
                inspection.summary["warnings"].append(
                    f"当前 ~mods 里有 {len(untracked)} 个不归本工具管理的文件；导入不会移除它们，"
                    "可能导致联机模组列表不一致。"
                )
            pack_id = uuid.uuid4().hex
            self.pending_packs[pack_id] = {
                "inspection": inspection,
                "created": time.time(),
                "name": str(original_name or ""),
            }
            return {"pack_id": pack_id, "summary": inspection.summary}

    def modpack_confirm(self, pack_id: str) -> dict:
        with self.lock:
            self._require_no_boot_test()
            self._expire_pending_packs_locked()
            item = self.pending_packs.pop(str(pack_id or ""), None)
            if item is None:
                raise ApiError("这个整合包已失效或已经被处理，请重新导入。", 404)
            inspection: PackInspection = item["inspection"]
            try:
                entries = install_pack(self.manager, inspection)
            except Exception:
                shutil.rmtree(inspection.root, ignore_errors=True)
                raise
            shutil.rmtree(inspection.root, ignore_errors=True)
            return {
                "installed": len(entries),
                "names": [entry.get("name", "?") for entry in entries],
                "summary": inspection.summary,
                "state": self._state_locked(),
            }

    def modpack_cancel(self, pack_id: str) -> dict:
        with self.lock:
            item = self.pending_packs.pop(str(pack_id or ""), None)
            if item is not None:
                shutil.rmtree(item["inspection"].root, ignore_errors=True)
            return {"cancelled": bool(item)}

    # ---- 官方版本（Steam 公告） --------------------------------------------- #
    def _merge_official_history(self, existing, fetched) -> dict:
        """合并新旧版本历史，避免滚动公告窗口把之前见过的旧版本挤掉。"""
        fetched = dict(fetched) if isinstance(fetched, dict) else {}
        by_version: dict[str, dict] = {}
        for source in (existing, fetched):
            if not isinstance(source, dict):
                continue
            entries = source.get("versions")
            if not isinstance(entries, list) or not entries:
                entries = (
                    [source]
                    if source.get("version") and (source.get("release_ts") or source.get("published_ts"))
                    else []
                )
            for entry in entries:
                if not isinstance(entry, dict):
                    continue
                version = str(entry.get("version") or "").strip()
                if not version:
                    continue
                try:
                    release_ts = int(entry.get("release_ts") or entry.get("published_ts") or 0)
                except (TypeError, ValueError):
                    continue
                if release_ts <= 0:
                    continue
                current = by_version.get(version)
                if current is None:
                    by_version[version] = dict(entry, release_ts=release_ts)
                else:
                    current_ts = int(current.get("release_ts") or current.get("published_ts") or 0)
                    if release_ts < current_ts:
                        by_version[version] = dict(entry, release_ts=release_ts)
        versions = sorted(
            by_version.values(),
            key=lambda entry: int(entry.get("release_ts") or 0),
            reverse=True,
        )
        if versions:
            fetched["versions"] = versions
        return fetched

    def refresh_official_version(
        self, force: bool = False, attempts: int = 2
    ) -> dict:
        with self.version_lock:
            now = time.time()
            with self.lock:
                cached = (
                    dict(self.official_version_cache)
                    if isinstance(self.official_version_cache, dict)
                    else None
                )
                error = self._official_error
            fresh = cache_is_fresh(cached, now=now)
            if not force and fresh:
                error = ""
            if force or not fresh:
                try:
                    attempt_count = int(attempts)
                except (TypeError, ValueError):
                    attempt_count = 2
                attempt_count = max(1, min(attempt_count, 3))
                try:
                    fetched = self.official_fetcher(attempts=attempt_count)
                except Exception as exc:  # noqa: BLE001
                    error = str(exc) or "获取官方版本失败"
                    with self.lock:
                        self._official_error = error
                    logging.warning("获取 RON 官方版本失败：%s", error)
                else:
                    if isinstance(fetched, dict) and fetched.get("version"):
                        fetched = self._merge_official_history(cached, fetched)
                        with self.lock:
                            self.official_version_cache = dict(fetched)
                            self._official_error = ""
                            cached = dict(fetched)
                        save_cached_version(self.version_cache_path, fetched)
                        error = ""
                        fresh = True
                    else:
                        error = "官方版本接口返回了无效数据"
                        with self.lock:
                            self._official_error = error
            stale = bool(cached and not cache_is_fresh(cached))
            return {"official": cached, "error": error, "stale": stale}

    def official_version_check(
        self, force: bool = False, attempts: int = 2
    ) -> dict:
        info = self.refresh_official_version(force=force, attempts=attempts)
        with self.lock:
            state = self._state_locked()
        return {**info, "state": state}

    def set_compat_target(self, version: str) -> dict:
        with self.lock:
            wanted = str(version or "").strip()
            if wanted.lower().startswith("v"):
                wanted = wanted[1:]
            official = self.official_version_cache
            if wanted:
                if not isinstance(official, dict):
                    raise ApiError("还没有官方版本历史，请先检查官方版本。")
                entry = find_official_version(official, wanted)
                if entry is None:
                    raise ApiError("官方版本历史里找不到这个版本。")
                if str(official.get("version") or "") == wanted:
                    wanted = ""
            if wanted:
                self.manager._settings["compat_target_version"] = wanted  # noqa: SLF001
            else:
                self.manager._settings.pop("compat_target_version", None)  # noqa: SLF001
            try:
                self.manager._save_settings()  # noqa: SLF001
            except Exception as exc:  # noqa: BLE001
                raise ApiError(f"保存兼容性参考版本失败：{exc}")
            return self._state_locked()

    # ---- 状态 -------------------------------------------------------------- #
    def _game_build(self) -> GameBuild:
        with self.lock:
            game_dir = self.manager.game_dir
            official = (
                dict(self.official_version_cache)
                if isinstance(self.official_version_cache, dict)
                else None
            )
            selected = str(
                self.manager._settings.get("compat_target_version") or ""  # noqa: SLF001
            ).strip()
        build = attach_official_version(read_game_build(game_dir), official)
        if (
            official
            and selected
            and selected != str(official.get("version") or "")
        ):
            target = find_official_version(official, selected)
            if target:
                build = attach_version_target(build, target)
        return build

    def _compat_for_mods_locked(self, game: GameBuild, mods: list[dict], tests: dict) -> list[dict]:
        rows = []
        for mod in mods:
            nexus = mod.get("nexus") if isinstance(mod.get("nexus"), dict) else None
            rows.append(
                {
                    "id": mod["id"],
                    "name": mod.get("name", "?"),
                    "enabled": bool(mod.get("enabled")),
                    "kind": mod.get("kind", ""),
                    "count": len(_mod_files(mod)),
                    "size": mod.get("bytes") or sum(
                        int(f.get("size", 0) or 0) for f in _mod_files(mod)
                    ),
                    "installed_at": mod.get("installed_at", ""),
                    "source_name": Path(mod.get("source", "")).name
                    if mod.get("source")
                    else "",
                    "nexus": nexus,
                    "compat": summarize(
                        game, nexus_meta=nexus, test_record=tests.get(mod["id"])
                    ),
                }
            )
        return rows

    def _state_locked(self) -> dict:
        mgr = self.manager
        build = self._game_build()
        tests = load_test_records(mgr) if mgr.game_dir else {}
        group_raw = tests.get(GROUP_TEST_KEY) if isinstance(tests, dict) else None
        group_test = None
        if isinstance(group_raw, dict):
            valid, stale_reason = test_is_current(group_raw, build, None)
            mod_ids = [str(x) for x in (group_raw.get("mod_ids") or []) if str(x)]
            mod_names = [str(x) for x in (group_raw.get("mod_names") or []) if str(x)]
            group_test = {
                "result": group_raw.get("result") or "",
                "tested_at": group_raw.get("tested_at") or "",
                "build_id": group_raw.get("build_id") or "",
                "build_key": group_raw.get("build_key") or "",
                "mod_ids": mod_ids,
                "mod_names": mod_names,
                "count": len(mod_ids),
                "valid": valid,
                "stale_reason": stale_reason,
            }

        mods = []
        for m in sorted(
            mgr.mods, key=lambda x: str(x.get("installed_at", "")), reverse=True
        ):
            files = _mod_files(m)
            missing = 0
            if mgr.game_dir:
                base = mgr.game_dir if m.get("enabled") else mgr.stash_root / m["id"]
                for f in files:
                    try:
                        if not (base / f["rel"]).exists():
                            missing += 1
                    except OSError:
                        missing += 1
            nexus = m.get("nexus") if isinstance(m.get("nexus"), dict) else None
            mods.append(
                {
                    "id": m["id"],
                    "name": m.get("name", "?"),
                    "enabled": bool(m.get("enabled")),
                    "kind": m.get("kind", ""),
                    "count": len(files),
                    "size": m.get("bytes")
                    or sum(int(f.get("size", 0) or 0) for f in files),
                    "installed_at": m.get("installed_at", ""),
                    "source_name": Path(m.get("source", "")).name
                    if m.get("source")
                    else "",
                    "missing": missing,
                    "files": [
                        {"rel": f["rel"], "size": int(f.get("size", 0) or 0)}
                        for f in files
                    ],
                    "nexus": nexus,
                    "cover_url": (
                        "/mod-cover/" + _safe_cover_name(m.get("cover"))
                        if _safe_cover_name(m.get("cover"))
                        else ""
                    ),
                    "compat": summarize(
                        build, nexus_meta=nexus, test_record=tests.get(m["id"])
                    ),
                }
            )
        return {
            "game_dir": str(mgr.game_dir) if mgr.game_dir else "",
            "mods_dir": str(mgr.mods_dir()) if mgr.game_dir else "",
            "data_dir": str(mgr.data_dir),
            "game": build.to_dict(),
            "mods": mods,
            "summary": {
                "count": len(mods),
                "enabled": sum(1 for m in mods if m["enabled"]),
            },
            "group_test": group_test,
            "test_active": bool(self.boot_test is not None and self.boot_test.active),
        }

    def state(self) -> dict:
        with self.lock:
            return self._state_locked()

    def scan_mods(self) -> dict:
        with self.lock:
            groups = self.manager.scan_untracked_mods()
            return {
                "groups": groups,
                "total_files": sum(len(group.get("files") or []) for group in groups),
                "total_bytes": sum(int(group.get("bytes") or 0) for group in groups),
            }

    def import_scanned_mods(self, keys=None) -> dict:
        with self.lock:
            self._require_no_boot_test()
            if keys is not None and not isinstance(keys, list):
                raise ApiError("扫描组列表格式无效。")
            added = self.manager.adopt_untracked_mods(keys)
            return {"state": self._state_locked(), "imported": len(added)}

    # ---- 游戏目录 ---------------------------------------------------------- #
    def detect(self) -> list[str]:
        return [str(p) for p in self.manager.detect_game_dirs()]

    def set_game(self, path: str) -> dict:
        path = str(path or "").strip().strip('"')
        if not path:
            raise ApiError("请输入 Ready or Not 游戏目录路径。")
        with self.lock:
            self._require_no_boot_test()
            self.manager.set_game_dir(Path(path))
            if self.boot_test is not None and not self.boot_test.active:
                self.boot_test.stop()
                self.boot_test = None
            return self._state_locked()

    def pick_game(self) -> dict:
        if self.has_active_boot_test():
            raise ApiError("启动实测进行中，暂时不能切换游戏目录。", 409)
        selected = _pick_folder_dialog(
            "选择 Ready or Not 游戏根目录（里面应有 ReadyOrNot 文件夹）"
        )
        if not selected:
            return {"cancelled": True, "state": self.state()}
        with self.lock:
            self._require_no_boot_test()
            self.manager.set_game_dir(Path(selected))
            return {"cancelled": False, "state": self._state_locked()}

    # ---- 上传 / 安装计划 ---------------------------------------------------- #
    def _expire_pending(self) -> None:
        cutoff = time.time() - 3600
        for pid, (plan, created) in list(self.pending.items()):
            if created < cutoff:
                self.pending.pop(pid, None)
                self.manager.discard_plan(plan)

    @staticmethod
    def _plan_payload(plan: InstallPlan) -> dict:
        payload = {
            "name": plan.name,
            "total_files": len(plan.files),
            "total_size": sum(f.size for f in plan.files),
            "files": [{"rel": f.rel, "size": f.size} for f in plan.files],
            "skipped": [{"path": rel, "reason": reason} for rel, reason in plan.skipped],
            "conflicts": list(plan.conflicts),
            "source_name": plan.source_name,
        }
        nexus = clean_nexus_meta(plan.nexus) if plan.nexus else None
        if nexus:
            payload["nexus"] = nexus
        return payload

    def _register_plan(
        self,
        uploaded: Path,
        original_name: str,
        *,
        display_name: Optional[str] = None,
        nexus_meta: Optional[dict] = None,
    ) -> dict:
        with self.lock:
            self._require_no_boot_test()
            self._expire_pending()
            display = (
                display_name or Path(original_name).stem or uploaded.name
            ).strip() or "未命名模组"
            try:
                plan = self.manager.plan_install(uploaded, name=display)
            except ManagerError:
                self._unlink(uploaded)
                raise
            except Exception:
                self._unlink(uploaded)
                raise
            plan.cleanup_source = True
            plan.source_name = original_name or uploaded.name
            clean_meta = clean_nexus_meta(nexus_meta) if nexus_meta else None
            if clean_meta:
                plan.nexus = clean_meta
            payload = self._plan_payload(plan)

            if plan.conflicts or not plan.files:
                self.manager.discard_plan(plan)
                if plan.conflicts:
                    raise ApiError(
                        "文件冲突，无法安装。",
                        409,
                        {"plan": payload, "reason": "conflict"},
                    )
                raise ApiError(
                    "包里没有可自动安装的文件。",
                    422,
                    {"plan": payload, "reason": "empty"},
                )

            plan_id = uuid.uuid4().hex
            self.pending[plan_id] = (plan, time.time())
            return {"plan_id": plan_id, "plan": payload}

    def upload_plan(self, uploaded: Path, original_name: str) -> dict:
        return self._register_plan(uploaded, original_name)

    def confirm(self, plan_id: str) -> dict:
        with self.lock:
            self._require_no_boot_test()
            self._expire_pending()
            item = self.pending.pop(str(plan_id or ""), None)
            if item is None:
                raise ApiError("这个安装计划已失效，请重新导入模组包。")
            entry = self.manager.install(item[0])
            return {
                "id": entry["id"],
                "name": entry["name"],
                "state": self._state_locked(),
            }

    def cancel(self, plan_id: str) -> dict:
        with self.lock:
            item = self.pending.pop(str(plan_id or ""), None)
            if item is not None:
                self.manager.discard_plan(item[0])
            return {}

    # ---- N 网 -------------------------------------------------------------- #
    def nexus_options(self) -> dict:
        return self.nexus.options()

    def _page_relation(self, updated_ts, game: GameBuild) -> dict:
        try:
            updated_ts = int(updated_ts or 0)
        except (TypeError, ValueError):
            updated_ts = 0
        reference_ts = game.compat_ts
        if not updated_ts or not reference_ts:
            return {"state": "unknown", "label": "更新时间未知", "tone": "gray"}
        if updated_ts >= reference_ts:
            return {"state": "new", "label": "页面较新", "tone": "green"}
        return {"state": "old", "label": "旧于参考版本", "tone": "amber"}

    def _nexus_filter_facets(self, query: str, chinese_only: bool) -> dict:
        key = (str(query or "").strip()[:100], bool(chinese_only))
        now = time.time()
        with self._nexus_filter_lock:
            cached = self._nexus_filter_cache.get(key)
            if cached and now - cached[0] < self.NEXUS_FILTER_TTL:
                return cached[1]
        getter = getattr(self.nexus, "filter_facets", None)
        if not callable(getter):
            return cached[1] if cached else {"categories": [], "languages": []}
        try:
            facets = getter(key[0], chinese_only=key[1])
        except Exception as exc:  # 筛选数量不是搜索成功的前提
            logging.warning("获取 N 网筛选数量失败：%s", exc)
            return cached[1] if cached else {"categories": [], "languages": []}
        with self._nexus_filter_lock:
            self._nexus_filter_cache[key] = (now, facets)
            if len(self._nexus_filter_cache) > 32:
                oldest = sorted(
                    self._nexus_filter_cache.items(),
                    key=lambda item: item[1][0],
                )[:8]
                for old_key, _old in oldest:
                    self._nexus_filter_cache.pop(old_key, None)
        return facets

    def nexus_search(self, payload: dict) -> dict:
        query = str(payload.get("query") or "")
        sort = str(payload.get("sort") or "createdAt")
        category = str(payload.get("category") or "")
        raw_categories = payload.get("categories") or []
        categories = (
            [str(value).strip() for value in raw_categories if str(value).strip()]
            if isinstance(raw_categories, list)
            else []
        )
        raw_languages = payload.get("languages") or []
        languages = (
            [str(value).strip() for value in raw_languages if str(value).strip()]
            if isinstance(raw_languages, list)
            else []
        )
        raw_chinese_only = payload.get("chinese_only", False)
        if isinstance(raw_chinese_only, str):
            chinese_only = raw_chinese_only.strip().lower() in {"1", "true", "yes", "on"}
        else:
            chinese_only = bool(raw_chinese_only)
        seed = payload.get("seed")
        try:
            page = max(0, int(payload.get("page") or 0))
        except (TypeError, ValueError):
            page = 0
        result = self.nexus.search(
            query,
            sort=sort,
            category=category,
            categories=categories,
            languages=languages,
            chinese_only=chinese_only,
            page=page,
            page_size=20,
            seed=seed,
        )
        build = self._game_build()
        for item in result.get("items") or []:
            item["page_relation"] = self._page_relation(item.get("updated_ts"), build)
        facets = self._nexus_filter_facets(query, chinese_only)
        result["category_counts"] = facets.get("categories", [])
        result["language_counts"] = facets.get("languages", [])
        return {"result": result, "game": build.to_dict()}

    def nexus_detail(self, payload: dict) -> dict:
        mod_id = _as_int(payload.get("mod_id"), "模组")
        detail = self.nexus.mod_detail(mod_id, refresh=bool(payload.get("refresh")))
        build = self._game_build()
        timing = evaluate_times(
            build,
            page_updated_ts=detail.get("updated_ts") or 0,
            file_ts=detail.get("latest_file_ts") or 0,
        )
        return {
            "detail": detail,
            "game": build.to_dict(),
            "timing": timing,
            "translation": self._cached_translation(detail),
        }

    @staticmethod
    def _find_file(detail: dict, file_id=None, file_uri: str = "") -> Optional[dict]:
        files = detail.get("files") or []
        if file_id not in (None, ""):
            try:
                wanted = int(file_id)
            except (TypeError, ValueError):
                wanted = 0
            for f in files:
                if int(f.get("file_id") or 0) == wanted:
                    return f
        if file_uri:
            target = str(file_uri).casefold()
            for f in files:
                if (f.get("uri") or "").casefold() == target:
                    return f
        return None

    def _detail_with_file(self, mod_id: int, file_id: int) -> tuple[dict, dict, dict]:
        detail = self.nexus.mod_detail(mod_id)
        file_info = self._find_file(detail, file_id)
        if file_info is None:
            detail = self.nexus.mod_detail(mod_id, refresh=True)
            file_info = self._find_file(detail, file_id)
        if file_info is None:
            raise ApiError(
                "N 网上找不到这个文件（可能已删除或归档），请刷新模组信息后重试。", 404
            )
        return detail, file_info, build_stored_meta(detail, file_info)

    def _download_and_register_locked(
        self, mod_id: int, file_id: int, *, key=None, expires=None
    ) -> dict:
        self._require_no_boot_test()
        detail, file_info, meta = self._detail_with_file(mod_id, file_id)
        link = self.nexus.get_download_link(
            mod_id, file_id, key=key, expires=expires
        )
        original_name = file_info.get("uri") or f"mod_{mod_id}_{file_id}.zip"
        safe = _safe_upload_name(original_name)
        dest = self.uploads / f"{uuid.uuid4().hex[:8]}_{safe}"
        try:
            self.nexus.download_file(link["url"], dest)
        except Exception:
            self._unlink(dest)
            raise
        return self._register_plan(
            dest,
            original_name,
            display_name=detail.get("name") or "",
            nexus_meta=meta,
        )

    def nexus_upload_plan(
        self, uploaded: Path, original_name: str, mod_id: int, file_id: int
    ) -> dict:
        with self.lock:
            self._require_no_boot_test()
            try:
                detail, file_info, meta = self._detail_with_file(mod_id, file_id)
                return self._register_plan(
                    uploaded,
                    original_name,
                    display_name=detail.get("name") or "",
                    nexus_meta=meta,
                )
            except Exception:
                self._unlink(uploaded)
                raise

    def nexus_download(self, payload: dict) -> dict:
        with self.lock:
            self._require_no_boot_test()
            mod_id = _as_int(payload.get("mod_id"), "模组")
            file_id = _as_int(payload.get("file_id"), "文件")
            return self._download_and_register_locked(mod_id, file_id)

    def nexus_nxm(self, payload: dict) -> dict:
        with self.lock:
            self._require_no_boot_test()
            link = parse_nxm(str(payload.get("url") or ""))
            if link.expired:
                raise ApiError(
                    "nxm 链接已过期。请回到 N 网页面重新点击“Mod Manager Download”。",
                    400,
                )
            return self._download_and_register_locked(
                link.mod_id,
                link.file_id,
                key=link.key or None,
                expires=link.expires or None,
            )

    # ---- nxm 收件箱 -------------------------------------------------------- #
    def get_inbox(self) -> dict:
        with self.lock:
            self._last_ui_poll = time.time()
            if self.boot_test is not None and self.boot_test.active:
                return {"items": []}
            items = list(self.inbox)
            self.inbox.clear()
        return {"items": items}

    def push_nxm(self, url: str) -> dict:
        url = str(url or "").strip()
        if not url:
            raise ApiError("缺少 nxm 链接。")
        link = parse_nxm(url)
        if link.expired:
            raise ApiError("nxm 链接已过期，请回 N 网页面重新点击下载。", 400)
        open_ui = False
        ui_url = ""
        with self.lock:
            self.inbox.append(url)
            if self.ui_url and time.time() - self._last_ui_poll > self.UI_POLL_STALE_SEC:
                open_ui = True
                ui_url = self.ui_url
        if open_ui:
            threading.Thread(
                target=self._open_browser, args=(ui_url,), daemon=True
            ).start()
        return {"queued": True}

    @staticmethod
    def _open_browser(url: str) -> None:
        try:
            webbrowser.open(url)
        except Exception:  # noqa: BLE001
            logging.exception("打开浏览器失败")

    # ---- 模组操作 ---------------------------------------------------------- #
    def set_mod_cover(self, mod_id: str, data: bytes) -> dict:
        ext = _mod_cover_extension(data)
        with self.lock:
            mod = self.manager.get_mod(str(mod_id or ""))
            if mod is None:
                raise ApiError("找不到这个模组。", 404)
            old_cover = _safe_cover_name(mod.get("cover"))
            name = uuid.uuid4().hex + ext
            path = self.covers_dir / name
            try:
                path.write_bytes(data)
            except OSError as exc:
                raise ApiError(f"保存模组图片失败：{exc}", 500) from exc
            mod["cover"] = name
            try:
                self.manager._save_library()  # noqa: SLF001
            except Exception:
                if old_cover:
                    mod["cover"] = old_cover
                else:
                    mod.pop("cover", None)
                self._unlink(path)
                raise
            if old_cover and old_cover != name:
                self._unlink(self.covers_dir / old_cover)
            return {"state": self._state_locked()}

    def toggle(self, mod_id: str, enabled: bool) -> dict:
        with self.lock:
            self._require_no_boot_test()
            self.manager.set_enabled(str(mod_id or ""), bool(enabled))
            return self._state_locked()

    def set_all(self, enabled: bool) -> dict:
        with self.lock:
            self._require_no_boot_test()
            changed = 0
            errors: list[str] = []
            for mod in list(self.manager.mods):
                if bool(mod.get("enabled")) != bool(enabled):
                    try:
                        self.manager.set_enabled(mod["id"], bool(enabled))
                        changed += 1
                    except Exception as exc:  # noqa: BLE001
                        errors.append(f"{mod.get('name')}: {exc}")
            return {
                "changed": changed,
                "errors": errors,
                "state": self._state_locked(),
            }

    def uninstall(self, mod_id: str) -> dict:
        with self.lock:
            self._require_no_boot_test()
            self.manager.uninstall(str(mod_id or ""))
            return self._state_locked()

    def open_mods(self) -> dict:
        with self.lock:
            path = self.manager.mods_dir()
            path.mkdir(parents=True, exist_ok=True)
        try:
            os.startfile(str(path))  # type: ignore[attr-defined]
        except Exception as exc:  # noqa: BLE001
            raise ApiError(f"打开文件夹失败：{exc}") from exc
        return {}

    # ---- 兼容性 ------------------------------------------------------------ #
    def _compat_payload_locked(self, mod_id: str) -> dict:
        mod = self.manager.get_mod(str(mod_id or ""))
        if mod is None:
            raise ApiError("找不到这个模组。", 404)
        build = self._game_build()
        tests = load_test_records(self.manager)
        nexus = mod.get("nexus") if isinstance(mod.get("nexus"), dict) else None
        compat = summarize(
            build, nexus_meta=nexus, test_record=tests.get(mod["id"])
        )
        return {
            "mod": {
                "id": mod["id"],
                "name": mod.get("name", ""),
                "enabled": bool(mod.get("enabled")),
                "kind": mod.get("kind", ""),
                "installed_at": mod.get("installed_at", ""),
                "source_name": Path(mod.get("source", "")).name
                if mod.get("source")
                else "",
                "file_count": len(_mod_files(mod)),
                "nexus": nexus,
            },
            "game": build.to_dict(),
            "compat": compat,
            "untracked": untracked_mod_files(self.manager),
        }

    def associate_nexus(self, mod_id: str, url: str, file_id=None) -> dict:
        with self.lock:
            self._require_no_boot_test()
            mod = self.manager.get_mod(str(mod_id or ""))
            if mod is None:
                raise ApiError("找不到这个模组。", 404)
            nid = parse_mod_url(url)
            detail = self.nexus.mod_detail(nid)
            selected = None
            if file_id not in (None, ""):
                selected = self._find_file(detail, file_id)
            if selected is None:
                selected = detail.get("primary_file") or pick_latest_file(
                    detail.get("files") or []
                )
            meta = build_stored_meta(detail, selected)
            self.manager.attach_nexus(mod["id"], meta)
            payload = self._compat_payload_locked(mod["id"])
            payload["refresh_note"] = (
                "已按 N 网最新文件关联；如果安装的不是这个文件，请重新实测确认。"
            )
            return payload

    def auto_associate_nexus(self, mod_id: str, candidate_mod_id=None) -> dict:
        with self.lock:
            self._require_no_boot_test()
            mod = self.manager.get_mod(str(mod_id or ""))
            if mod is None:
                raise ApiError("找不到这个模组。", 404)
            if candidate_mod_id not in (None, ""):
                nid = _as_int(candidate_mod_id, "模组")
                detail = self.nexus.mod_detail(nid)
                selected = detail.get("primary_file") or pick_latest_file(
                    detail.get("files") or []
                )
                self.manager.attach_nexus(
                    mod["id"], build_stored_meta(detail, selected)
                )
                return {
                    "status": "linked",
                    "mod_id": nid,
                    "name": detail.get("name") or mod.get("name") or "",
                    "state": self._state_locked(),
                }

            if isinstance(mod.get("nexus"), dict):
                return {
                    "status": "already",
                    "name": mod["nexus"].get("name") or mod.get("name") or "",
                    "state": self._state_locked(),
                }

            source = Path(mod.get("source") or "").name if mod.get("source") else ""
            tokens = _filename_search_tokens(source) or _filename_search_tokens(
                mod.get("name") or ""
            )
            keywords = " ".join(tokens)
            queries = _nexus_search_queries(tokens)
            if not queries:
                return {
                    "status": "not_found",
                    "keywords": keywords,
                    "queries": [],
                    "candidates": [],
                }

            items: list[dict] = []
            linked_top: Optional[dict] = None
            for query in queries:
                result = self.nexus.search(query, sort="relevance", page_size=10) or {}
                query_items = [
                    item for item in (result.get("items") or []) if isinstance(item, dict)
                ]
                items.extend(query_items)
                query_tokens = query.split()
                ranked_now = _rank_nexus_candidates(query_tokens, query_items)
                if len(query_tokens) >= 2 and _nexus_match_confident(
                    ranked_now[0] if ranked_now else None,
                    ranked_now[1] if len(ranked_now) > 1 else None,
                ):
                    linked_top = ranked_now[0]
                    break

            if linked_top:
                nid = int(linked_top["mod_id"])
                detail = self.nexus.mod_detail(nid)
                selected = detail.get("primary_file") or pick_latest_file(
                    detail.get("files") or []
                )
                self.manager.attach_nexus(
                    mod["id"], build_stored_meta(detail, selected)
                )
                return {
                    "status": "linked",
                    "mod_id": nid,
                    "name": detail.get("name") or linked_top.get("name") or mod.get("name") or "",
                    "keywords": keywords,
                    "queries": queries,
                    "state": self._state_locked(),
                }

            ranked = [
                item
                for item in _rank_nexus_candidates(tokens, items)
                if int(item.get("matched_tokens") or 0) > 0
            ]
            if not ranked:
                return {
                    "status": "not_found",
                    "keywords": keywords,
                    "queries": queries,
                    "candidates": [],
                }
            top = ranked[0]
            second = ranked[1] if len(ranked) > 1 else None
            if _nexus_match_confident(top, second):
                nid = int(top["mod_id"])
                detail = self.nexus.mod_detail(nid)
                selected = detail.get("primary_file") or pick_latest_file(
                    detail.get("files") or []
                )
                self.manager.attach_nexus(
                    mod["id"], build_stored_meta(detail, selected)
                )
                return {
                    "status": "linked",
                    "mod_id": nid,
                    "name": detail.get("name") or top.get("name") or mod.get("name") or "",
                    "keywords": keywords,
                    "queries": queries,
                    "state": self._state_locked(),
                }
            return {
                "status": "candidates",
                "keywords": keywords,
                "queries": queries,
                "candidates": [_nexus_candidate_view(item) for item in ranked[:8]],
            }

    def compat_check(self, mod_id: str, refresh: bool = True) -> dict:
        with self.lock:
            self._require_no_boot_test()
            mod = self.manager.get_mod(str(mod_id or ""))
            if mod is None:
                raise ApiError("找不到这个模组。", 404)
            meta = mod.get("nexus") if isinstance(mod.get("nexus"), dict) else None
            note = ""
            if meta and refresh:
                try:
                    detail = self.nexus.mod_detail(int(meta["mod_id"]), refresh=True)
                    file_info = self._find_file(
                        detail, meta.get("file_id"), meta.get("file_uri") or ""
                    )
                    if file_info is None and not meta.get("file_id"):
                        file_info = detail.get("primary_file") or pick_latest_file(
                            detail.get("files") or []
                        )
                    if file_info is not None:
                        self.manager.attach_nexus(
                            mod["id"], build_stored_meta(detail, file_info)
                        )
                    else:
                        note = (
                            "N 网上不再有已安装的对应文件（可能已被删除或归档），"
                            "沿用本地记录做时间判断。"
                        )
                except NexusError as exc:
                    note = f"无法从 N 网刷新，沿用本地记录：{exc}"
            payload = self._compat_payload_locked(mod["id"])
            if note:
                payload["refresh_note"] = note
            return payload

    # ---- 启动实测 ---------------------------------------------------------- #
    def boot_test_status(self) -> dict:
        with self.lock:
            controller = self.boot_test
            if controller is None:
                return {"active": False}
            try:
                status = controller.status()
            except Exception as exc:  # noqa: BLE001
                logging.exception("读取启动实测状态失败")
                raise ApiError(f"读取启动实测状态失败：{exc}", 500)
            if not status.get("active"):
                controller.stop()
                self.boot_test = None
            return status

    def start_boot_test(self, mod_id: str, mod_ids=None) -> dict:
        with self.lock:
            if self.boot_test is not None and self.boot_test.active:
                raise ApiError("已经有一次启动实测在进行。", 409)
            if self.boot_test is not None:
                self.boot_test.stop()
                self.boot_test = None
            try:
                ops = self.boot_ops_factory()
                controller = BootTestController(
                    self.manager,
                    game_ops=ops,
                    lock=self.lock,
                    session_path=self.manager.data_dir / "compat_session.json",
                )
            except Exception as exc:  # noqa: BLE001
                logging.exception("创建启动实测控制器失败")
                raise ApiError(f"无法准备启动实测：{exc}")
            if mod_ids is not None:
                if not isinstance(mod_ids, list):
                    raise ApiError("模组列表格式无效。")
                status = controller.start_group([str(x or "") for x in mod_ids])
            else:
                status = controller.start(str(mod_id or ""))
            self.boot_test = controller
            return status

    def mark_boot_test(self, result: str) -> dict:
        with self.lock:
            if self.boot_test is None:
                raise ApiError("当前没有正在进行的启动实测。", 409)
            data = self.boot_test.mark(str(result or ""))
            if not (data.get("status") or {}).get("active"):
                self.boot_test.stop()
                self.boot_test = None
            return data

    def restore_boot_test(self) -> dict:
        with self.lock:
            if self.boot_test is None:
                return {"active": False}
            try:
                status = self.boot_test.restore()
            except ManagerError:
                raise
            if not status.get("active"):
                self.boot_test.stop()
                self.boot_test = None
            return status

    def cancel_boot_test(self) -> dict:
        with self.lock:
            if self.boot_test is None:
                return {"active": False}
            status = self.boot_test.cancel()
            if not status.get("active"):
                self.boot_test.stop()
                self.boot_test = None
            return status

    def on_exit(self) -> None:
        with self.lock:
            controller = self.boot_test
            if controller is None:
                return
            if controller.active:
                try:
                    controller.shutdown_if_possible()
                except Exception:  # noqa: BLE001
                    logging.exception("退出时恢复启动实测状态失败")
            try:
                controller.stop()
            except Exception:  # noqa: BLE001
                pass
            self.boot_test = None


class ApiHandler(BaseHTTPRequestHandler):
    app: LocalApp = None  # type: ignore[assignment]
    server_version = f"RONModManager/{APP_VERSION}"

    def log_message(self, fmt, *args):  # noqa: N802
        line = fmt % args
        if "/api/nexus/inbox" in line or "/api/compat/test/status" in line:
            return
        logging.info("http %s %s", self.address_string(), line)

    # ---- 基础响应 ---------------------------------------------------------- #
    def _host_ok(self) -> bool:
        host = (self.headers.get("Host") or "").strip().lower()
        return host.startswith("127.0.0.1") or host.startswith("localhost")

    def _authorized(self) -> bool:
        supplied = self.headers.get("X-Ronmm-Token") or ""
        return hmac.compare_digest(supplied, self.app.token)

    def _send(
        self,
        body: bytes,
        content_type: str,
        status: int = 200,
        cache: str = "no-store",
    ) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", cache)
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _send_json(self, obj: dict, status: int = 200) -> None:
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self._send(body, "application/json; charset=utf-8", status)

    def _deny(self, status: int, message: str) -> None:
        self._send_json({"ok": False, "error": message}, status)

    def _serve_asset(self, name: str) -> None:
        content_type = ASSET_TYPES.get(name)
        if not content_type:
            self._deny(404, "找不到素材。")
            return
        try:
            body = (ASSETS_DIR / name).read_bytes()
        except OSError:
            self._deny(404, "找不到素材。")
            return
        self._send(body, content_type, cache="public, max-age=86400")

    def _serve_mod_cover(self, name: str) -> None:
        safe = _safe_cover_name(name)
        content_type = MOD_COVER_TYPES.get(Path(safe).suffix.lower()) if safe else None
        if not safe or not content_type:
            self._deny(404, "找不到图片。")
            return
        try:
            body = (self.app.covers_dir / safe).read_bytes()
        except OSError:
            self._deny(404, "找不到图片。")
            return
        self._send(body, content_type, cache="public, max-age=31536000, immutable")

    def _read_json(self) -> dict:
        try:
            length = int(self.headers.get("Content-Length") or "0")
        except ValueError:
            raise ApiError("请求格式无效。")
        if length < 0 or length > 1_000_000:
            raise ApiError("请求体过大或格式无效。", 413)
        if length == 0:
            return {}
        try:
            data = json.loads(self.rfile.read(length).decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            raise ApiError("请求内容不是有效的 JSON。")
        if not isinstance(data, dict):
            raise ApiError("请求内容格式无效。")
        return data

    # ---- GET --------------------------------------------------------------- #
    def do_GET(self):  # noqa: N802
        if not self._host_ok():
            self._deny(403, "只允许本机访问。")
            return
        parsed = urlparse(self.path)
        if parsed.path == "/":
            self._send(self.app.html.encode("utf-8"), "text/html; charset=utf-8")
            return
        if parsed.path == "/favicon.ico":
            self._serve_asset("favicon.ico")
            return
        if parsed.path == "/favicon.png":
            self._serve_asset("favicon.png")
            return
        if parsed.path.startswith("/assets/"):
            self._serve_asset(parsed.path[len("/assets/"):])
            return
        if parsed.path.startswith("/mod-cover/"):
            self._serve_mod_cover(parsed.path[len("/mod-cover/"):])
            return
        if not self._authorized():
            self._deny(403, "缺少或无效的访问令牌。")
            return
        try:
            if parsed.path == "/api/state":
                self._send_json({"ok": True, "state": self.app.state()})
                return
            if parsed.path == "/api/nexus/inbox":
                self._send_json({"ok": True, **self.app.get_inbox()})
                return
            if parsed.path == "/api/compat/test/status":
                self._send_json({"ok": True, "status": self.app.boot_test_status()})
                return
            self._deny(404, "未知接口。")
        except ApiError as exc:
            self._send_json({"ok": False, "error": str(exc), **exc.extra}, exc.status)
        except NexusError as exc:
            self._send_json(
                {"ok": False, "error": str(exc), "code": exc.code},
                exc.status if isinstance(exc.status, int) and 400 <= exc.status < 600 else 400,
            )
        except ManagerError as exc:
            self._send_json({"ok": False, "error": str(exc)}, 400)
        except (BrokenPipeError, ConnectionResetError):
            logging.info("客户端提前断开了连接")
        except Exception:
            logging.exception("GET 处理失败")
            self._send_json({"ok": False, "error": "服务器内部错误，请查看日志文件。"}, 500)

    # ---- POST -------------------------------------------------------------- #
    def do_POST(self):  # noqa: N802
        if not self._host_ok():
            self._deny(403, "只允许本机访问。")
            return
        if not self._authorized():
            self._deny(403, "缺少或无效的访问令牌。")
            return
        parsed = urlparse(self.path)
        try:
            if parsed.path == "/api/upload":
                self._handle_upload(parsed, nexus=False)
                return
            if parsed.path == "/api/nexus/upload":
                self._handle_upload(parsed, nexus=True)
                return
            if parsed.path == "/api/modpack/inspect":
                self._handle_pack_upload(parsed)
                return
            if parsed.path == "/api/mod-cover":
                self._handle_mod_cover(parsed)
                return

            data = self._read_json()
            if parsed.path == "/api/shutdown":
                if self.app.has_active_boot_test():
                    raise ApiError(
                        "启动实测还在进行。请先完成或取消实测，关闭游戏并恢复状态后再退出。",
                        409,
                    )
                self._send_json({"ok": True})
                threading.Thread(target=self._delayed_shutdown, daemon=True).start()
                return

            routes = {
                "/api/set-game": lambda: {"state": self.app.set_game(data.get("path", ""))},
                "/api/detect": lambda: {
                    "candidates": self.app.detect(),
                    "state": self.app.state(),
                },
                "/api/pick-game": self.app.pick_game,
                "/api/pick-data-dir": self.app.pick_data_dir,
                "/api/scan-mods": self.app.scan_mods,
                "/api/scan-import": lambda: self.app.import_scanned_mods(
                    data.get("keys")
                ),
                "/api/toggle": lambda: {
                    "state": self.app.toggle(
                        data.get("id", ""), bool(data.get("enabled"))
                    )
                },
                "/api/set-all": lambda: self.app.set_all(bool(data.get("enabled"))),
                "/api/uninstall": lambda: {
                    "state": self.app.uninstall(data.get("id", ""))
                },
                "/api/confirm": lambda: self.app.confirm(data.get("plan_id", "")),
                "/api/cancel": lambda: self.app.cancel(data.get("plan_id", "")),
                "/api/open-mods": self.app.open_mods,
                "/api/nexus/search": lambda: self.app.nexus_search(data),
                "/api/nexus/detail": lambda: self.app.nexus_detail(data),
                "/api/nexus/options": lambda: {"options": self.app.nexus_options()},
                "/api/nexus/download": lambda: self.app.nexus_download(data),
                "/api/nexus/nxm": lambda: self.app.nexus_nxm(data),
                "/api/nexus/push-nxm": lambda: self.app.push_nxm(data.get("url", "")),
                "/api/nexus/translate": lambda: self.app.nexus_translate(data),
                "/api/nexus/auto-associate": lambda: self.app.auto_associate_nexus(
                    data.get("id", ""), data.get("candidate_mod_id")
                ),
                "/api/ai/find": lambda: self.app.ai_find(data.get("prompt", "")),
                "/api/ai/classify": lambda: self.app.ai_classify(
                    data.get("items") or []
                ),
                "/api/settings": lambda: {"settings": self.app.settings_view()},
                "/api/official-version": lambda: self.app.official_version_check(
                    bool(data.get("refresh")), data.get("attempts", 2)
                ),
                "/api/version-target": lambda: {
                    "state": self.app.set_compat_target(data.get("version", ""))
                },
                "/api/settings/api-key": lambda: {
                    "settings": self.app.save_api_key(data.get("api_key", ""))
                },
                "/api/settings/validate-key": lambda: {
                    "settings": self.app.validate_nexus_key()
                },
                "/api/settings/nxm": lambda: {
                    "settings": self.app.set_nxm_handler(bool(data.get("enabled")))
                },
                "/api/settings/data-dir": lambda: self.app.change_data_dir(
                    data.get("path", "")
                ),
                "/api/settings/ai": lambda: {
                    "settings": self.app.save_ai_settings(data)
                },
                "/api/settings/ai-test": lambda: self.app.test_ai_connection(),
                "/api/modpack/export": lambda: self.app.export_modpack_bundle(data),
                "/api/modpack/open-folder": self.app.open_exports_folder,
                "/api/modpack/confirm": lambda: self.app.modpack_confirm(
                    data.get("pack_id", "")
                ),
                "/api/modpack/cancel": lambda: self.app.modpack_cancel(
                    data.get("pack_id", "")
                ),
                "/api/compat/associate": lambda: self.app.associate_nexus(
                    data.get("id", ""), data.get("url", ""), data.get("file_id")
                ),
                "/api/compat/check": lambda: self.app.compat_check(
                    data.get("id", ""), bool(data.get("refresh", True))
                ),
                "/api/compat/test/start": lambda: {
                    "status": self.app.start_boot_test(
                        data.get("id", ""), data.get("ids")
                    )
                },
                "/api/compat/test/mark": lambda: self.app.mark_boot_test(
                    data.get("result", "")
                ),
                "/api/compat/test/restore": lambda: {
                    "status": self.app.restore_boot_test()
                },
                "/api/compat/test/cancel": lambda: {
                    "status": self.app.cancel_boot_test()
                },
            }
            route = routes.get(parsed.path)
            if route is None:
                raise ApiError("未知接口。", 404)
            result = route() or {}
            payload = {"ok": True}
            payload.update(result)
            self._send_json(payload)
        except ApiError as exc:
            self._send_json(
                {"ok": False, "error": str(exc), **exc.extra}, exc.status
            )
        except NexusError as exc:
            self._send_json(
                {"ok": False, "error": str(exc), "code": exc.code},
                exc.status if isinstance(exc.status, int) and 400 <= exc.status < 600 else 400,
            )
        except AIError as exc:
            self._send_json(
                {"ok": False, "error": str(exc), "code": exc.code},
                exc.status if isinstance(exc.status, int) and 400 <= exc.status < 600 else 400,
            )
        except ManagerError as exc:
            self._send_json({"ok": False, "error": str(exc)}, 400)
        except (BrokenPipeError, ConnectionResetError):
            logging.info("客户端提前断开了连接")
        except Exception:
            logging.exception("API 处理失败")
            self._send_json({"ok": False, "error": "服务器内部错误，请查看日志文件。"}, 500)

    # ---- 上传 -------------------------------------------------------------- #
    def _handle_pack_upload(self, parsed) -> None:
        if self.app.has_active_boot_test():
            raise ApiError("启动实测进行中，不能导入整合包。", 409)
        query = parse_qs(parsed.query)
        name = (query.get("name") or ["modpack.zip"])[0]
        try:
            length = int(self.headers.get("Content-Length") or "0")
        except ValueError:
            raise ApiError("上传请求格式无效。")
        if length <= 0:
            raise ApiError("空文件，无法上传。")
        if length > MAX_PACK_BYTES:
            raise ApiError(
                f"整合包超过 {_format_size(MAX_PACK_BYTES)}，已拒绝。", 413
            )
        dest = self.app.imports_dir / f"pack_{uuid.uuid4().hex[:12]}.zip"
        dest.parent.mkdir(parents=True, exist_ok=True)
        remaining = length
        try:
            with dest.open("wb") as fh:
                while remaining > 0:
                    chunk = self.rfile.read(min(1024 * 1024, remaining))
                    if not chunk:
                        break
                    fh.write(chunk)
                    remaining -= len(chunk)
            if remaining > 0:
                raise ApiError("上传中断，请重试。")
            result = self.app.modpack_inspect(dest, name)
        except Exception:
            self.app._unlink(dest)
            raise
        self._send_json({"ok": True, **result})

    def _handle_upload(self, parsed, *, nexus: bool) -> None:
        if self.app.has_active_boot_test():
            raise ApiError("启动实测进行中，不能导入或下载模组。", 409)
        query = parse_qs(parsed.query)
        name = (query.get("name") or ["mod.zip"])[0]
        mod_id = file_id = 0
        if nexus:
            try:
                mod_id = int((query.get("mod_id") or [""])[0])
                file_id = int((query.get("file_id") or [""])[0])
            except (TypeError, ValueError):
                raise ApiError("缺少 N 网的 mod / 文件编号。")
            if mod_id <= 0 or file_id <= 0:
                raise ApiError("N 网的 mod / 文件编号无效。")
        try:
            length = int(self.headers.get("Content-Length") or "0")
        except ValueError:
            raise ApiError("上传请求格式无效。")
        if length <= 0:
            raise ApiError("空文件，无法上传。")
        if length > MAX_EXTRACT_BYTES:
            raise ApiError(
                f"文件超过 {_format_size(MAX_EXTRACT_BYTES)}，已拒绝。", 413
            )
        safe = _safe_upload_name(name)
        dest = self.app.uploads / f"{uuid.uuid4().hex[:8]}_{safe}"
        dest.parent.mkdir(parents=True, exist_ok=True)

        remaining = length
        try:
            with dest.open("wb") as fh:
                while remaining > 0:
                    chunk = self.rfile.read(min(1024 * 1024, remaining))
                    if not chunk:
                        break
                    fh.write(chunk)
                    remaining -= len(chunk)
            if remaining > 0:
                raise ApiError("上传中断，请重试。")
            if nexus:
                result = self.app.nexus_upload_plan(dest, name, mod_id, file_id)
            else:
                result = self.app.upload_plan(dest, name)
        except Exception:
            self.app._unlink(dest)
            raise
        payload = {"ok": True}
        payload.update(result)
        self._send_json(payload)

    def _handle_mod_cover(self, parsed) -> None:
        query = parse_qs(parsed.query)
        mod_id = (query.get("id") or [""])[0].strip()
        if not mod_id:
            raise ApiError("缺少模组编号。")
        try:
            length = int(self.headers.get("Content-Length") or "0")
        except ValueError as exc:
            raise ApiError("图片上传请求格式无效。") from exc
        if length <= 0:
            raise ApiError("空图片，无法上传。")
        if length > MAX_MOD_COVER_BYTES:
            raise ApiError("模组图片不能超过 10 MB。", 413)
        data = self.rfile.read(length)
        if len(data) != length:
            raise ApiError("图片上传中断，请重试。")
        result = self.app.set_mod_cover(mod_id, data)
        self._send_json({"ok": True, **result})

    def _delayed_shutdown(self) -> None:
        time.sleep(0.25)
        self.server.shutdown()


# --------------------------------------------------------------------------- #
def _find_nxm_argument(argv: list[str]) -> Optional[str]:
    if "--nxm" not in argv:
        return None
    index = argv.index("--nxm")
    if index + 1 >= len(argv):
        return ""
    return argv[index + 1]


def _set_console_title(title: str) -> None:
    if os.name != "nt":
        return
    try:
        import ctypes

        ctypes.windll.kernel32.SetConsoleTitleW(title)
    except Exception:  # noqa: BLE001
        pass


def main() -> int:
    _set_console_title("《严阵以待》模组管理器 - RON Mod Manager")
    initial_nxm = _find_nxm_argument(sys.argv[1:])
    if initial_nxm == "":
        print("用法：ron_mod_web.py [--nxm <nxm://readyornot/...>]")
        return 2

    data_dir = default_data_dir()
    try:
        data_dir.mkdir(parents=True, exist_ok=True)
        logging.basicConfig(
            filename=str(data_dir / "ron_mod_manager.log"),
            level=logging.INFO,
            encoding="utf-8",
            format="%(asctime)s [%(levelname)s] %(message)s",
            force=True,
        )
    except OSError as exc:
        print(f"无法创建数据目录或日志：{exc}")
        return 1

    if initial_nxm and win_nxm.forward_nxm(initial_nxm, data_dir):
        return 0

    try:
        html = HTML_PATH.read_text(encoding="utf-8")
    except OSError as exc:
        print(f"找不到界面文件 {HTML_PATH}：{exc}")
        return 1

    try:
        manager = RonModManager(data_dir=data_dir)
    except Exception as exc:  # noqa: BLE001
        logging.exception("初始化失败")
        print(f"初始化失败：{exc}")
        return 1

    token = secrets.token_urlsafe(24)
    app = LocalApp(manager, token, html, initial_nxm=initial_nxm)
    handler_cls = type("RonApiHandler", (ApiHandler,), {"app": app})
    try:
        server = ThreadingHTTPServer(("127.0.0.1", 0), handler_cls)
    except OSError as exc:
        print(f"无法监听本地端口：{exc}")
        return 1
    port = server.server_address[1]
    url = f"http://127.0.0.1:{port}/?token={token}"
    app.ui_url = url
    try:
        (data_dir / "last_url.txt").write_text(url, encoding="utf-8")
    except OSError:
        pass

    print("=" * 62)
    print(f"《严阵以待》模组管理器 RON Mod Manager v{APP_VERSION} 已启动")
    print(f"界面地址：{url}")
    print("保持此窗口打开；关闭本窗口，或点击页面上的“退出程序”，即可结束。")
    print("=" * 62)
    if not os.environ.get("RONMM_NO_BROWSER"):
        try:
            webbrowser.open(url)
        except Exception:  # noqa: BLE001
            logging.exception("打开浏览器失败")

    try:
        server.serve_forever(poll_interval=0.3)
    except KeyboardInterrupt:
        print("\n正在退出…")
    finally:
        try:
            app.on_exit()
        except Exception:  # noqa: BLE001
            logging.exception("退出收尾失败")
        server.server_close()
        try:
            if (data_dir / "last_url.txt").read_text(encoding="utf-8").strip() == url:
                (data_dir / "last_url.txt").unlink()
        except OSError:
            pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
