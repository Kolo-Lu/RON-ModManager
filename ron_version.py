#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Ready or Not 官方版本信息（来自 Steam 官方公告）与本地缓存。

这里只负责“官方版本/发布日期和历史版本列表”；本机 Steam 构建号仍由
ron_compat.read_game_build 读取。两者会分开展示，避免把 Steam 的 LastUpdated
（可能是安装/校验/重装时间）误当成官方版本发布日期。
"""
from __future__ import annotations

import json
import logging
import re
import time
import urllib.error
import urllib.request
from datetime import datetime
from pathlib import Path
from typing import Optional

from nexus_client import APP_VERSION

OFFICIAL_APPID = "1144200"
OFFICIAL_NEWS_URL = (
    "https://api.steampowered.com/ISteamNews/GetNewsForApp/v2/"
    "?appid=1144200&count=250&maxlength=1&format=json"
)
OFFICIAL_FEED = "steam_community_announcements"
CACHE_TTL_SECONDS = 6 * 3600
CACHE_NAME = "official_version.json"
VERSION_RE = re.compile(r"\bv(\d+(?:\.\d+){1,4})\b", re.IGNORECASE)
UPDATE_WORDS = ("update", "changelog", "patch", "hotfix", "release")


class VersionError(Exception):
    """官方版本信息无法获取或无法解析。"""


def _version_key(version: str) -> tuple[int, ...]:
    return tuple(int(part) for part in str(version).split("."))


def _codename(title: str) -> str:
    match = re.search(r"['\"]([^'\"]{2,80})['\"]", title)
    return match.group(1).strip() if match else ""


def _date_text(ts) -> str:
    try:
        value = int(ts)
    except (TypeError, ValueError):
        return ""
    if value <= 0:
        return ""
    return datetime.fromtimestamp(value).strftime("%Y-%m-%d")


def _candidate_announcements(payload) -> list[dict]:
    """提取 Steam 官方公告里带版本号的 RON 更新条目。"""
    if not isinstance(payload, dict):
        return []
    news = (payload.get("appnews") or {}).get("newsitems")
    if not isinstance(news, list):
        return []
    candidates: list[dict] = []
    for item in news:
        if not isinstance(item, dict):
            continue
        if item.get("feedname") != OFFICIAL_FEED:
            continue
        title = str(item.get("title") or "").strip()
        if not title:
            continue
        versions = VERSION_RE.findall(title)
        if not versions:
            continue
        lower = title.casefold()
        if not any(word in lower for word in UPDATE_WORDS) and not re.match(
            r"^(ready or not|ron)\b", lower
        ):
            continue
        try:
            published_ts = int(item.get("date") or 0)
        except (TypeError, ValueError):
            published_ts = 0
        if published_ts <= 0:
            continue
        gid = str(item.get("gid") or "")
        url = (
            f"https://steamcommunity.com/games/{OFFICIAL_APPID}/announcements/detail/{gid}"
            if gid
            else str(item.get("url") or "")
        )
        candidates.append(
            {
                "version": max(versions, key=_version_key),
                "title": title,
                "codename": _codename(title),
                "release_ts": published_ts,
                "release_date": _date_text(published_ts),
                "url": url,
                "gid": gid,
                "source": "Steam 官方公告",
                "feedlabel": str(item.get("feedlabel") or ""),
            }
        )
    return candidates


def parse_official_versions(payload) -> list[dict]:
    """返回按公告日期从新到旧排列的唯一版本列表。

    同一版本可能有多次公告；用最早一次公告的日期作为该版本的发布日期。
    """
    candidates = _candidate_announcements(payload)
    if not candidates:
        return []
    by_version: dict[str, dict] = {}
    for entry in candidates:
        version = entry["version"]
        existing = by_version.get(version)
        if existing is None or entry["release_ts"] < existing["release_ts"]:
            by_version[version] = entry
    return sorted(
        by_version.values(),
        key=lambda entry: (entry["release_ts"], _version_key(entry["version"])),
        reverse=True,
    )


def parse_official_news(payload) -> Optional[dict]:
    """从 Steam 官方新闻响应里挑出最新的 RON 版本更新公告。"""
    versions = parse_official_versions(payload)
    return versions[0] if versions else None


def fetch_official_version(
    timeout: float = 10.0,
    url: Optional[str] = None,
    attempts: int = 2,
) -> dict:
    """访问 Steam 官方新闻 API；只在用户打开页面或主动刷新时调用。"""
    tries = max(1, min(int(attempts or 1), 3))
    last_error: Optional[VersionError] = None
    for attempt in range(tries):
        request = urllib.request.Request(
            url or OFFICIAL_NEWS_URL,
            headers={
                "Accept": "application/json",
                "User-Agent": f"RONModManager/{APP_VERSION}",
            },
        )
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                payload = json.loads(response.read().decode("utf-8", errors="replace"))
            versions = parse_official_versions(payload)
            if not versions:
                raise VersionError("Steam 官方公告里没有找到 RON 的版本更新条目。")
            info = dict(versions[0])
            info["versions"] = versions
            info["fetched_at"] = int(time.time())
            return info
        except VersionError as exc:
            last_error = exc
        except urllib.error.HTTPError as exc:
            last_error = VersionError(f"Steam 官方公告接口返回 HTTP {exc.code}。")
        except urllib.error.URLError as exc:
            last_error = VersionError(f"无法连接 Steam 官方公告接口：{exc.reason}")
        except (TimeoutError, OSError) as exc:
            last_error = VersionError(f"获取 Steam 官方公告超时或失败：{exc}")
        except ValueError:
            last_error = VersionError("Steam 官方公告返回了无法解析的 JSON。")
        if attempt + 1 < tries:
            time.sleep(0.8)
    raise last_error or VersionError("获取 Steam 官方公告失败。")


def load_cached_version(path) -> Optional[dict]:
    path = Path(path)
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    if not data.get("version"):
        return None
    if not data.get("release_ts"):
        # 兼容旧的发布日期字段名。
        if data.get("published_ts"):
            data["release_ts"] = data["published_ts"]
        else:
            return None
    if not data.get("version") or not data.get("release_ts"):
        return None
    versions = data.get("versions")
    if not isinstance(versions, list) or not versions:
        # 旧缓存没有历史列表：至少把当前版本作为一条历史记录。
        versions = [
            {
                "version": data.get("version"),
                "title": data.get("title") or "",
                "codename": data.get("codename") or "",
                "release_ts": data.get("release_ts"),
                "release_date": data.get("release_date") or _date_text(data.get("release_ts")),
                "url": data.get("url") or "",
                "gid": data.get("gid") or "",
                "source": data.get("source") or "Steam 官方公告",
                "feedlabel": data.get("feedlabel") or "",
            }
        ]
        data["versions"] = versions
    return data


def find_official_version(info: Optional[dict], version: str) -> Optional[dict]:
    """在缓存的官方版本历史里按版本号查找。"""
    if not isinstance(info, dict):
        return None
    wanted = str(version or "").strip().lstrip("vV")
    if not wanted:
        return None
    versions = info.get("versions")
    if not isinstance(versions, list) or not versions:
        versions = [info] if info.get("version") else []
    for entry in versions:
        if isinstance(entry, dict) and str(entry.get("version")) == wanted:
            return entry
    return None


def save_cached_version(path, info: dict) -> None:
    try:
        Path(path).write_text(
            json.dumps(info, ensure_ascii=False, indent=2), encoding="utf-8"
        )
    except OSError:
        logging.warning("写入官方版本缓存失败", exc_info=True)


def cache_is_fresh(info: Optional[dict], *, now: Optional[float] = None) -> bool:
    if not isinstance(info, dict) or not info.get("fetched_at"):
        return False
    try:
        age = (now if now is not None else time.time()) - float(info["fetched_at"])
    except (TypeError, ValueError):
        return False
    return 0 <= age < CACHE_TTL_SECONDS


# 缓存里的发布日期字段沿用 API 解析时的 release_ts；这里统一给读缓存的代码用。
def cached_release_ts(info: Optional[dict]) -> int:
    if not isinstance(info, dict):
        return 0
    try:
        return int(info.get("release_ts") or info.get("published_ts") or 0)
    except (TypeError, ValueError):
        return 0
