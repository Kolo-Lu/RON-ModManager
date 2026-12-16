#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Ready or Not 专用的 Nexus Mods 客户端（只读 GraphQL + v1 下载链接）。

- 检索/详情/文件列表走 v2 GraphQL，不需要 API key。
- 仅下载链接（download_link.json）和账号验证走 v1 REST，必须提供个人 API key。
- 免费账号下载：nxm:// 链接提供 key + expires，转给同一接口即可；Premium 才是无 key 的 API 下载。
- 所有请求都带 Application-Name / Application-Version 标识，遵守 Nexus API 使用政策。
"""
from __future__ import annotations

import copy
import html
import json
import os
import random
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Optional

APP_NAME = "RON Mod Manager"
APP_VERSION = "0.8.3"
GAME_DOMAIN = "readyornot"
GAME_ID = 4205

DEFAULT_GRAPHQL_URL = "https://api.nexusmods.com/v2/graphql"
DEFAULT_API_V1 = "https://api.nexusmods.com/v1"
MOD_PAGE_URL = "https://www.nexusmods.com/readyornot/mods/{mod_id}"

# 分类名取自 RON 的 Nexus 模组列表；界面同时提供中文标签和 N 网英文原名
CATEGORIES = (
    ("AI Configuration", "AI 配置"),
    ("AI Modification", "AI 修改"),
    ("AI Voice", "AI 语音"),
    ("Attachments", "配件"),
    ("Audio", "音频"),
    ("Ballistic Shield", "防弹盾"),
    ("Characters", "角色"),
    ("Gameplay", "玩法"),
    ("Items", "物品"),
    ("Loadouts", "配装"),
    ("Maps", "地图"),
    ("Miscellaneous", "杂项"),
    ("Outfits", "服装"),
    ("Scripts", "脚本"),
    ("User Interface", "界面"),
    ("Visuals", "视觉"),
    ("Weapons", "武器"),
)
CATEGORY_LABELS_ZH = dict(CATEGORIES)

# N 网“语言支持”筛选项；顺序与英文原名与 N 网一致
LANGUAGES = (
    ("Czech", "捷克语"),
    ("Dutch", "荷兰语"),
    ("English", "英语"),
    ("French", "法语"),
    ("German", "德语"),
    ("Hungarian", "匈牙利语"),
    ("Italian", "意大利语"),
    ("Japanese", "日语"),
    ("Korean", "韩语"),
    ("Polish", "波兰语"),
    ("Portuguese (Brazil)", "葡萄牙语（巴西）"),
    ("Portuguese (Portugal)", "葡萄牙语（葡萄牙）"),
    ("Russian", "俄语"),
    ("Simplified Chinese", "简体中文"),
    ("Spanish (Latin America)", "西班牙语（拉丁美洲）"),
    ("Spanish (Spain)", "西班牙语（西班牙）"),
    ("Thai", "泰语"),
    ("Turkish", "土耳其语"),
    ("Ukrainian", "乌克兰语"),
    ("Vietnamese", "越南语"),
)

# N 网没有“描述含任意汉字”的正则筛选；这里用一组高频中文词做全文近似。
CHINESE_DESCRIPTION_TERMS = (
    "的", "了", "是", "在", "有", "这", "个", "中文", "武器", "模组",
)

# 排序项对齐 N 网下拉框；relevance 仅供内部 AI 找模组使用，不展示在下拉框里
SORT_OPTIONS = (
    ("createdAt", "发布日期", "Date Published"),
    ("endorsements", "支持数", "Endorsements"),
    ("downloads", "下载量", "Downloads"),
    ("uniqueDownloads", "独立下载量", "Unique Downloads"),
    ("updatedAt", "最近更新", "Last Updated"),
    ("name", "模组名称", "Mod Name"),
    ("size", "文件大小", "File Size"),
    ("lastComment", "最后评论", "Last Comment"),
    ("random", "惊喜", "Surprise"),
)
SORT_FIELDS = {
    "createdAt": ("createdAt", "DESC"),
    "endorsements": ("endorsements", "DESC"),
    "downloads": ("downloads", "DESC"),
    "uniqueDownloads": ("uniqueDownloads", "DESC"),
    "updatedAt": ("updatedAt", "DESC"),
    "name": ("name", "ASC"),
    "size": ("size", "DESC"),
    "lastComment": ("lastComment", "DESC"),
    "random": ("random", None),
    "relevance": ("relevance", "DESC"),
}
SORT_ALIASES = {"updated": "updatedAt"}

FILE_CATEGORY_LABELS = {
    "MAIN": "主文件",
    "UPDATE": "更新",
    "OPTIONAL": "可选",
    "MISCELLANEOUS": "杂项",
    "OLD_VERSION": "旧版本",
    "ARCHIVED": "已归档",
    "REMOVED": "已移除",
}
_FILE_ORDER = {
    "MAIN": 0,
    "UPDATE": 1,
    "OPTIONAL": 2,
    "MISCELLANEOUS": 3,
    "OLD_VERSION": 4,
    "ARCHIVED": 5,
    "REMOVED": 6,
}


class NexusError(Exception):
    def __init__(self, message: str, status: Optional[int] = None, code: str = ""):
        super().__init__(message)
        self.status = status
        self.code = code


@dataclass
class NxmLink:
    game: str
    mod_id: int
    file_id: int
    key: str = ""
    expires: int = 0
    user_id: str = ""

    @property
    def expired(self) -> bool:
        return bool(self.expires) and time.time() > self.expires + 30


# --------------------------------------------------------------------------- #
# 文本与时间
# --------------------------------------------------------------------------- #
def iso_to_unix(value) -> int:
    if not value:
        return 0
    text = str(value).strip()
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return int(dt.timestamp())
    except (ValueError, TypeError):
        return 0


def plain_text(value, limit: int = 2000) -> str:
    if not value:
        return ""
    text = re.sub(r"(?is)<[^>]+>", "", str(value))
    text = html.unescape(text).replace("\xa0", " ").strip()
    if len(text) > limit:
        text = text[:limit].rstrip() + "…"
    return text


def clean_bbcode(value, limit: int = 40000) -> str:
    """把 N 网 BBCode / HTML 描述转成安全的纯文本（页面再用 textContent 显示）。"""
    if not value:
        return ""
    text = str(value)
    text = re.sub(r"(?i)<br\s*/?>", "\n", text)
    text = re.sub(r"(?is)\[img[^\]]*\].*?\[/img\]", "", text)
    text = re.sub(r"(?is)\[url=[^\]]*\](.*?)\[/url\]", r"\1", text)
    text = re.sub(r"(?is)\[url\](.*?)\[/url\]", r"\1", text)
    text = re.sub(r"(?i)\[list[^\]]*\]", "\n", text)
    text = re.sub(r"(?i)\[/list\]", "\n", text)
    text = re.sub(r"(?i)\[\*\]", "• ", text)
    text = re.sub(r"(?i)\[br\s*/?\]", "\n", text)
    text = re.sub(r"(?i)\[hr\s*/?\]", "\n", text)
    tag_names = (
        "b|i|u|s|center|left|right|quote|code|spoiler|size|font|color|table|tr|td|th|"
        "p|div|span|indent|youtube|video|media|attach|pre|heading|hr"
    )
    text = re.sub(rf"(?i)\[/?(?:{tag_names})(?:=[^\]]*)?\]", "", text)
    text = re.sub(r"(?s)<[^>]+>", "", text)
    text = html.unescape(text)
    text = text.replace("\r\n", "\n").replace("\r", "\n").replace("\xa0", " ")
    text = "\n".join(line.rstrip() for line in text.split("\n"))
    text = re.sub(r"\n{3,}", "\n\n", text).strip()
    if len(text) > limit:
        text = text[:limit].rstrip() + "\n…（内容过长，已截断）"
    return text


def parse_nxm(url: str) -> NxmLink:
    raw = str(url or "").strip().strip('"').strip("'")
    parsed = urllib.parse.urlsplit(raw)
    if parsed.scheme.lower() != "nxm":
        raise NexusError("不是有效的 nxm 链接。", code="bad_nxm")
    host = (parsed.hostname or "").lower()
    if host != GAME_DOMAIN:
        raise NexusError("这个 nxm 链接不是 Ready or Not 的模组文件。", code="wrong_game")
    parts = [p for p in parsed.path.split("/") if p]
    if len(parts) < 4 or parts[0].lower() != "mods" or parts[2].lower() != "files":
        raise NexusError("不支持这个 nxm 链接类型（只支持单个模组文件）。", code="bad_nxm")
    try:
        mod_id = int(parts[1])
        file_id = int(parts[3])
    except (TypeError, ValueError):
        raise NexusError("nxm 链接里的 mod / 文件编号无效。", code="bad_nxm")
    query = urllib.parse.parse_qs(parsed.query)
    key = (query.get("key") or [""])[0]
    try:
        expires = int((query.get("expires") or ["0"])[0] or 0)
    except (TypeError, ValueError):
        expires = 0
    user_id = (query.get("user_id") or [""])[0]
    if mod_id <= 0 or file_id <= 0:
        raise NexusError("nxm 链接里的 mod / 文件编号无效。", code="bad_nxm")
    return NxmLink(
        game=host,
        mod_id=mod_id,
        file_id=file_id,
        key=key,
        expires=expires,
        user_id=user_id,
    )


def parse_mod_url(value: str) -> int:
    """从 N 网模组 URL（或纯数字）里取出 RON 的 mod id。"""
    raw = str(value or "").strip()
    if not raw:
        raise NexusError("请输入 N 网模组页面地址。", code="bad_url")
    if raw.isdigit():
        mod_id = int(raw)
        if mod_id > 0:
            return mod_id
    parsed = urllib.parse.urlsplit(raw)
    host = (parsed.hostname or "").lower()
    if host not in ("www.nexusmods.com", "nexusmods.com"):
        raise NexusError("请输入 nexusmods.com 的模组页面地址。", code="bad_url")
    parts = [p for p in parsed.path.split("/") if p]
    if len(parts) < 3 or parts[0].lower() != GAME_DOMAIN or parts[1].lower() != "mods":
        raise NexusError("这个链接不是 Ready or Not 的 N 网模组页面。", code="bad_url")
    try:
        mod_id = int(parts[2])
    except ValueError:
        raise NexusError("链接里的 mod 编号无效。", code="bad_url")
    if mod_id <= 0:
        raise NexusError("链接里的 mod 编号无效。", code="bad_url")
    return mod_id


def pick_latest_file(files: list[dict]) -> Optional[dict]:
    """关联本地模组时，用最像“当前在用版本”的文件来估算。"""
    if not files:
        return None
    preferred = [f for f in files if f.get("category") in ("MAIN", "UPDATE", "OPTIONAL", "MISCELLANEOUS")]
    pool = preferred or files
    return max(pool, key=lambda f: (int(f.get("uploaded_at") or 0), bool(f.get("primary"))))


def build_stored_meta(detail: dict, file_info: Optional[dict] = None) -> dict:
    """把详情（+ 可选文件）压成可存进模组库的 N 网元数据。"""
    meta = {
        "mod_id": detail.get("mod_id"),
        "name": detail.get("name") or "",
        "author": detail.get("author") or "",
        "version": detail.get("version") or "",
        "category": detail.get("category") or "",
        "summary": (detail.get("summary") or "")[:1200],
        "page_url": detail.get("url") or "",
        "page_updated_at": detail.get("updated_at") or "",
        "thumbnail": detail.get("thumbnail") or "",
        "header_image": detail.get("header_image") or detail.get("thumbnail") or "",
        "fetched_at": datetime.now().astimezone().isoformat(timespec="seconds"),
    }
    if file_info:
        meta.update(
            {
                "file_id": file_info.get("file_id"),
                "file_name": file_info.get("name") or "",
                "file_uri": file_info.get("uri") or "",
                "file_version": file_info.get("version") or "",
                "file_category": file_info.get("category_label") or "",
                "file_uploaded_at": file_info.get("uploaded_at") or 0,
                "file_size": file_info.get("size") or 0,
            }
        )
    return meta


# --------------------------------------------------------------------------- #
# GraphQL / REST
# --------------------------------------------------------------------------- #
_SEARCH_QUERY = """
query SearchMods($filter: ModsFilter, $sort: [ModsSort!], $offset: Int, $count: Int) {
  mods(filter: $filter, sort: $sort, offset: $offset, count: $count) {
    totalCount
    nodes {
      modId
      name
      summary
      author
      version
      category
      adultContent
      status
      createdAt
      updatedAt
      endorsements
      downloads
      thumbnailUrl
    }
  }
}
"""

_FILTER_FACETS_QUERY = """
query ModFilterFacets($filter: ModsFilter) {
  mods(filter: $filter, facets: {categoryName: [], languageName: []}, count: 1, sort: [{createdAt: {direction: DESC}}]) {
    facets {
      facet
      value
      count
    }
  }
}
"""

_DETAIL_QUERY = """
query ModDetail($modId: ID!, $gameId: ID!) {
  mod(modId: $modId, gameId: $gameId) {
    modId
    name
    summary
    description
    author
    version
    category
    createdAt
    updatedAt
    downloads
    endorsements
    adultContent
    status
    thumbnailUrl
    pictureUrl
  }
  modFiles(modId: $modId, gameId: $gameId) {
    fileId
    name
    version
    category
    categoryId
    size
    sizeInBytes
    date
    description
    uri
    primary
    manager
    scanned
  }
}
"""


class NexusClient:
    def __init__(
        self,
        api_key_getter: Callable[[], str],
        *,
        graphql_url: str = "",
        api_base: str = "",
        timeout: float = 30.0,
    ):
        self._api_key_getter = api_key_getter
        self.graphql_url = (
            graphql_url
            or os.environ.get("RONMM_NEXUS_GRAPHQL_URL")
            or DEFAULT_GRAPHQL_URL
        )
        self.api_base = (
            api_base
            or os.environ.get("RONMM_NEXUS_API_BASE")
            or DEFAULT_API_V1
        ).rstrip("/")
        self.timeout = timeout
        self._detail_cache: dict[int, tuple[float, dict]] = {}
        self._cache_lock = threading.Lock()
        self._cache_ttl = 600.0
        self._min_interval = 0.25
        self._last_request = 0.0
        self._request_lock = threading.Lock()

    # ---- 基础 HTTP --------------------------------------------------------- #
    @staticmethod
    def _base_headers() -> dict:
        return {
            "Accept": "application/json",
            "User-Agent": f"RONModManager/{APP_VERSION}",
            "Application-Name": APP_NAME,
            "Application-Version": APP_VERSION,
        }

    def api_key(self) -> str:
        try:
            return (self._api_key_getter() or "").strip()
        except Exception:
            return ""

    def _rate_wait(self) -> None:
        with self._request_lock:
            now = time.monotonic()
            wait = self._min_interval - (now - self._last_request)
            if wait > 0:
                time.sleep(wait)
            self._last_request = time.monotonic()

    @staticmethod
    def _error_detail(raw: bytes) -> str:
        text = (raw or b"").decode("utf-8", errors="replace").strip()
        if not text:
            return ""
        try:
            obj = json.loads(text)
        except ValueError:
            return re.sub(r"\s+", " ", text)[:260]
        if isinstance(obj, dict):
            errors = obj.get("errors")
            if isinstance(errors, list) and errors:
                first = errors[0]
                if isinstance(first, dict):
                    return str(first.get("message") or "")[:260]
                return str(first)[:260]
            for key in ("message", "error", "detail"):
                if obj.get(key):
                    return str(obj[key])[:260]
        return ""

    def _request_json(
        self,
        url: str,
        *,
        method: str = "GET",
        json_body=None,
        authenticated: bool = False,
        context: str = "N 网",
    ):
        headers = self._base_headers()
        data = None
        if json_body is not None:
            headers["Content-Type"] = "application/json"
            data = json.dumps(json_body).encode("utf-8")
        if authenticated:
            key = self.api_key()
            if not key:
                raise NexusError(
                    "还没有配置 Nexus API key。请在“设置”里填写个人 API key；"
                    "免费账号的 nxm 下载也需要它。",
                    code="no_api_key",
                )
            headers["apikey"] = key

        self._rate_wait()
        request = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
                raw = response.read()
                charset = response.headers.get_content_charset() or "utf-8"
                text = raw.decode(charset, errors="replace")
                return json.loads(text)
        except urllib.error.HTTPError as exc:
            status = exc.code
            retry_after = exc.headers.get("Retry-After") if exc.headers else None
            try:
                raw = exc.read()
            except Exception:
                raw = b""
            detail = self._error_detail(raw)
            if status == 429:
                wait = f"（约 {retry_after} 秒后可重试）" if retry_after else ""
                raise NexusError(
                    f"N 网 API 请求过于频繁，请稍后再试{wait}。", status=429, code="rate_limited"
                ) from exc
            if status in (401, 403):
                extra = f"\n{detail}" if detail else ""
                raise NexusError(
                    f"N 网拒绝了请求（HTTP {status}）。可能是 API key 无效、账号没有权限，"
                    f"或免费账号需要从 N 网页面点击“Mod Manager Download”生成 nxm 链接后再试。{extra}",
                    status=status,
                    code="auth",
                ) from exc
            raise NexusError(
                f"{context}请求失败（HTTP {status}）" + (f"：{detail}" if detail else ""),
                status=status,
            ) from exc
        except urllib.error.URLError as exc:
            raise NexusError(f"无法连接 N 网：{exc.reason}", code="network") from exc
        except TimeoutError as exc:
            raise NexusError("N 网请求超时，请检查网络后重试。", code="timeout") from exc
        except ValueError as exc:
            raise NexusError("N 网返回了无法解析的响应。", code="bad_response") from exc

    def _graphql(self, query: str, variables=None) -> dict:
        data = self._request_json(
            self.graphql_url,
            method="POST",
            json_body={"query": query, "variables": variables or {}},
            context="N 网检索",
        )
        if isinstance(data, dict) and data.get("errors"):
            errors = data.get("errors") or []
            messages = []
            for item in errors[:2]:
                if isinstance(item, dict):
                    messages.append(str(item.get("message") or "unknown"))
                else:
                    messages.append(str(item))
            raise NexusError("N 网查询失败：" + "；".join(messages))
        return data.get("data") if isinstance(data, dict) and isinstance(data.get("data"), dict) else {}

    def _legacy_get(self, path: str, *, params: Optional[list[tuple[str, str]]] = None, context: str):
        url = self.api_base + path
        if params:
            url += "?" + urllib.parse.urlencode(params)
        return self._request_json(url, authenticated=True, context=context)

    # ---- 检索 -------------------------------------------------------------- #
    @staticmethod
    def _filter_values(raw, limit: int = 30) -> list:
        if raw is None:
            return []
        if isinstance(raw, str):
            raw = [raw]
        values = []
        for value in raw:
            text = str(value).strip()
            if text and text not in values:
                values.append(text)
            if len(values) >= limit:
                break
        return values

    @staticmethod
    def _base_clauses(query: str, chinese_only: bool = False) -> list:
        clauses = [
            {"gameId": {"value": str(GAME_ID), "op": "EQUALS"}},
            {"adultContent": {"value": False, "op": "EQUALS"}},
        ]
        if query:
            clauses.append(
                {
                    "op": "OR",
                    "filter": [
                        {"nameStemmed": {"value": query, "op": "MATCHES"}},
                        {"description": {"value": query, "op": "MATCHES"}},
                    ],
                }
            )
        if chinese_only:
            clauses.append(
                {
                    "op": "OR",
                    "filter": [
                        {"description": {"value": term, "op": "MATCHES"}}
                        for term in CHINESE_DESCRIPTION_TERMS
                    ],
                }
            )
        return clauses

    @staticmethod
    def _append_any_filter(clauses: list, field: str, values: list) -> None:
        if len(values) == 1:
            clauses.append({field: {"value": values[0], "op": "EQUALS"}})
        elif values:
            clauses.append(
                {
                    "op": "OR",
                    "filter": [
                        {field: {"value": value, "op": "EQUALS"}}
                        for value in values
                    ],
                }
            )

    def search(
        self,
        query: str = "",
        *,
        sort: str = "createdAt",
        category: str = "",
        categories=None,
        languages=None,
        chinese_only: bool = False,
        page: int = 0,
        page_size: int = 20,
        seed: Optional[int] = None,
    ) -> dict:
        query = (query or "").strip()[:100]
        sort = str(sort or "createdAt").strip()
        sort = SORT_ALIASES.get(sort, sort)
        if sort not in SORT_FIELDS:
            sort = "createdAt"
        try:
            page = max(0, int(page))
            page_size = max(1, min(20, int(page_size)))
        except (TypeError, ValueError):
            page, page_size = 0, 20

        clauses = self._base_clauses(query, bool(chinese_only))
        category_values = self._filter_values(categories)
        single_category = str(category or "").strip()
        if single_category and single_category not in category_values:
            category_values.insert(0, single_category)
        category_values = category_values[:30]
        self._append_any_filter(clauses, "categoryName", category_values)
        self._append_any_filter(
            clauses, "languageName", self._filter_values(languages)
        )

        sort_variables = []
        sort_seed = None
        if sort == "random":
            try:
                sort_seed = int(seed) if seed is not None else None
            except (TypeError, ValueError):
                sort_seed = None
            if sort_seed is None or sort_seed <= 0:
                sort_seed = random.randint(1, 2147483647)
            sort_variables = [{"random": {"seed": sort_seed}}]
        else:
            field, direction = SORT_FIELDS[sort]
            if sort == "relevance" and not query:
                field, direction = "downloads", "DESC"
            sort_variables = [{field: {"direction": direction}}]

        variables = {
            "filter": {"op": "AND", "filter": clauses},
            "sort": sort_variables,
            "offset": page * page_size,
            "count": page_size,
        }
        data = self._graphql(_SEARCH_QUERY, variables)
        mods = data.get("mods") or {}
        nodes = mods.get("nodes") or []
        items = [self._normalize_search_node(n) for n in nodes if isinstance(n, dict)]
        result = {
            "items": items,
            "total": int(mods.get("totalCount") or 0),
            "page": page,
            "page_size": page_size,
        }
        if sort == "random":
            result["seed"] = sort_seed
        return result

    def filter_facets(self, query: str = "", *, chinese_only: bool = False) -> dict:
        """取当前搜索词（可选中文描述过滤）下分类和语言支持的数量。

        不应用分类/语言筛选，避免筛掉自己后其他选项数量归零。
        """
        query = (query or "").strip()[:100]
        data = self._graphql(
            _FILTER_FACETS_QUERY,
            {
                "filter": {
                    "op": "AND",
                    "filter": self._base_clauses(query, bool(chinese_only)),
                }
            },
        )
        mods = data.get("mods") or {}
        counts = {"categoryName": {}, "languageName": {}}
        for facet in mods.get("facets") or []:
            if not isinstance(facet, dict):
                continue
            facet_name = facet.get("facet")
            if facet_name not in counts:
                continue
            value = str(facet.get("value") or "")
            if not value:
                continue
            try:
                counts[facet_name][value] = max(0, int(facet.get("count") or 0))
            except (TypeError, ValueError):
                counts[facet_name][value] = 0
        for name, _label in CATEGORIES:
            counts["categoryName"].setdefault(name, 0)
        for name, _label in LANGUAGES:
            counts["languageName"].setdefault(name, 0)
        return {
            "categories": [
                {"value": value, "count": counts["categoryName"][value]}
                for value in sorted(counts["categoryName"])
            ],
            "languages": [
                {"value": value, "count": counts["languageName"][value]}
                for value in sorted(counts["languageName"])
            ],
        }

    def category_counts(self, query: str = "") -> list:
        return self.filter_facets(query)["categories"]

    @staticmethod
    def _normalize_search_node(node: dict) -> dict:
        mod_id = int(node.get("modId") or 0)
        updated = node.get("updatedAt") or ""
        category = node.get("category") or ""
        return {
            "mod_id": mod_id,
            "name": node.get("name") or "",
            "author": node.get("author") or "",
            "version": node.get("version") or "",
            "category": category,
            "category_label": CATEGORY_LABELS_ZH.get(category, category),
            "summary": plain_text(node.get("summary") or "", 600),
            "updated_at": updated,
            "updated_ts": iso_to_unix(updated),
            "created_at": node.get("createdAt") or "",
            "downloads": int(node.get("downloads") or 0),
            "endorsements": int(node.get("endorsements") or 0),
            "adult_content": bool(node.get("adultContent")),
            "status": node.get("status") or "",
            "thumbnail": node.get("thumbnailUrl") or "",
            "url": MOD_PAGE_URL.format(mod_id=mod_id),
        }

    # ---- 详情 + 文件列表 --------------------------------------------------- #
    def mod_detail(self, mod_id: int, *, refresh: bool = False) -> dict:
        try:
            mod_id = int(mod_id)
        except (TypeError, ValueError):
            raise NexusError("mod 编号无效。")
        if mod_id <= 0:
            raise NexusError("mod 编号无效。")
        now = time.monotonic()
        with self._cache_lock:
            cached = self._detail_cache.get(mod_id)
            if cached and not refresh and now - cached[0] < self._cache_ttl:
                return copy.deepcopy(cached[1])

        data = self._graphql(_DETAIL_QUERY, {"modId": str(mod_id), "gameId": str(GAME_ID)})
        mod = data.get("mod")
        if not isinstance(mod, dict):
            raise NexusError("N 网上找不到这个 Ready or Not 模组（可能已删除或隐藏）。", status=404)
        files_raw = data.get("modFiles") or []
        files = []
        for item in files_raw:
            if not isinstance(item, dict):
                continue
            category = str(item.get("category") or "")
            try:
                uploaded_at = int(item.get("date") or 0)
            except (TypeError, ValueError):
                uploaded_at = 0
            try:
                size_bytes = int(item.get("sizeInBytes") or 0)
            except (TypeError, ValueError):
                size_bytes = 0
            file_id = 0
            try:
                file_id = int(item.get("fileId") or 0)
            except (TypeError, ValueError):
                pass
            if file_id <= 0:
                continue
            files.append(
                {
                    "file_id": file_id,
                    "name": item.get("name") or "",
                    "version": item.get("version") or "",
                    "category": category,
                    "category_label": FILE_CATEGORY_LABELS.get(category, category or "文件"),
                    "category_id": int(item.get("categoryId") or 0),
                    "size": size_bytes,
                    "uploaded_at": uploaded_at,
                    "description": clean_bbcode(item.get("description") or "", 3000),
                    "uri": item.get("uri") or "",
                    "primary": bool(item.get("primary")),
                    "manager": bool(item.get("manager")),
                    "scanned": int(item.get("scanned") or 0),
                }
            )
        files.sort(
            key=lambda f: (
                _FILE_ORDER.get(f["category"], 9),
                -int(f["primary"]),
                -f["uploaded_at"],
            )
        )
        updated_at = mod.get("updatedAt") or ""
        detail = {
            "mod_id": mod_id,
            "name": mod.get("name") or "",
            "author": mod.get("author") or "",
            "version": mod.get("version") or "",
            "category": mod.get("category") or "",
            "category_label": CATEGORY_LABELS_ZH.get(mod.get("category") or "", mod.get("category") or ""),
            "summary": plain_text(mod.get("summary") or "", 2000),
            "description_text": clean_bbcode(mod.get("description") or ""),
            "created_at": mod.get("createdAt") or "",
            "updated_at": updated_at,
            "updated_ts": iso_to_unix(updated_at),
            "downloads": int(mod.get("downloads") or 0),
            "endorsements": int(mod.get("endorsements") or 0),
            "adult_content": bool(mod.get("adultContent")),
            "status": mod.get("status") or "",
            "thumbnail": mod.get("thumbnailUrl") or mod.get("pictureUrl") or "",
            "header_image": mod.get("pictureUrl") or "",
            "url": MOD_PAGE_URL.format(mod_id=mod_id),
            "files": files,
            "latest_file_ts": max((f["uploaded_at"] for f in files), default=0),
            "primary_file": None,
        }
        primary = pick_latest_file(files)
        if primary:
            detail["primary_file"] = primary
        with self._cache_lock:
            self._detail_cache[mod_id] = (time.monotonic(), copy.deepcopy(detail))
        return detail

    # ---- 账号 / 下载 ------------------------------------------------------- #
    def validate_key(self) -> dict:
        if not self.api_key():
            raise NexusError("还没有配置 Nexus API key。", code="no_api_key")
        try:
            data = self._legacy_get("/users/validate.json", context="账号验证")
        except NexusError as exc:
            if exc.status in (401, 403):
                raise NexusError(
                    "N 网 API key 无效或已过期。请在“设置”里重新粘贴有效的 Personal API Key。",
                    status=exc.status,
                    code="bad_key",
                ) from exc
            raise
        if not isinstance(data, dict):
            raise NexusError("N 网返回的账号信息无法解析。")
        name = data.get("name") or data.get("username") or ""
        if not name and isinstance(data.get("user"), dict):
            name = data["user"].get("name") or ""
        return {
            "user_id": data.get("user_id"),
            "name": str(name or "已连接"),
            "is_premium": bool(data.get("is_premium")),
            "is_supporter": bool(data.get("is_supporter")),
        }

    def get_download_link(
        self,
        mod_id: int,
        file_id: int,
        *,
        key: Optional[str] = None,
        expires: Optional[int] = None,
    ) -> dict:
        path = f"/games/{GAME_DOMAIN}/mods/{int(mod_id)}/files/{int(file_id)}/download_link.json"
        params: Optional[list[tuple[str, str]]] = None
        if key and expires:
            params = [("key", str(key)), ("expires", str(int(expires)))]
        data = self._legacy_get(path, params=params, context="下载链接")
        if isinstance(data, dict):
            data = [data]
        if not isinstance(data, list) or not data:
            raise NexusError(
                "N 网没有返回下载链接。可能是文件已删除、需要 Premium，或 nxm 链接已失效。"
            )
        first = data[0] if isinstance(data[0], dict) else {}
        link = first.get("uri") or first.get("url") or first.get("download_url")
        if not link:
            raise NexusError("N 网返回的下载链接格式无法识别。")
        return {
            "url": str(link),
            "name": str(first.get("name") or ""),
            "short_name": str(first.get("short_name") or ""),
        }

    def download_file(self, url: str, dest: Path, timeout: Optional[float] = None) -> int:
        """流式下载到 dest.part 后原子改名，返回字节数。"""
        dest = Path(dest)
        dest.parent.mkdir(parents=True, exist_ok=True)
        part = dest.with_name(dest.name + ".part")
        request = urllib.request.Request(
            url, headers={"User-Agent": f"RONModManager/{APP_VERSION}"}
        )
        total = 0
        try:
            with urllib.request.urlopen(request, timeout=timeout or max(120.0, self.timeout)) as resp:
                with part.open("wb") as fh:
                    while True:
                        chunk = resp.read(1024 * 1024)
                        if not chunk:
                            break
                        fh.write(chunk)
                        total += len(chunk)
            part.replace(dest)
            return total
        except urllib.error.HTTPError as exc:
            try:
                part.unlink()
            except OSError:
                pass
            raise NexusError(
                f"下载失败（HTTP {exc.code}）。下载链接可能已过期，请重新从 N 网获取。",
                status=exc.code,
            ) from exc
        except urllib.error.URLError as exc:
            try:
                part.unlink()
            except OSError:
                pass
            raise NexusError(f"下载失败：{exc.reason}", code="network") from exc
        except Exception:
            try:
                part.unlink()
            except OSError:
                pass
            raise

    # ---- 选项 -------------------------------------------------------------- #
    @staticmethod
    def options() -> dict:
        return {
            "categories": [
                {"value": name, "label": label, "label_en": name}
                for name, label in CATEGORIES
            ],
            "sorts": [
                {"value": name, "label": label, "label_en": label_en}
                for name, label, label_en in SORT_OPTIONS
            ],
            "languages": [
                {"value": name, "label": label, "label_en": name}
                for name, label in LANGUAGES
            ],
            "file_categories": FILE_CATEGORY_LABELS,
            "version": APP_VERSION,
        }
