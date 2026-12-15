#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""极简 AI 客户端：支持 DeepSeek / OpenAI 的 Chat Completions（OpenAI 兼容）格式。

只使用标准库。密钥只放在请求头里，不写日志。
"""
from __future__ import annotations

import json
import re
import urllib.error
import urllib.request

from nexus_client import APP_VERSION

AI_PROVIDERS = ("deepseek", "openai")

AI_PRESETS = {
    "deepseek": {
        "label": "DeepSeek",
        "base_url": "https://api.deepseek.com",
        "model": "deepseek-chat",
        "env": "DEEPSEEK_API_KEY",
    },
    "openai": {
        "label": "OpenAI",
        "base_url": "https://api.openai.com/v1",
        "model": "gpt-4o-mini",
        "env": "OPENAI_API_KEY",
    },
}


class AIError(Exception):
    def __init__(self, message: str, status: int | None = None, code: str = ""):
        super().__init__(message)
        self.status = status
        self.code = code


def chat_endpoint(base_url: str) -> str:
    url = str(base_url or "").strip().rstrip("/")
    if not re.match(r"^https?://", url, re.IGNORECASE):
        raise AIError("AI Base URL 需要以 http:// 或 https:// 开头。", code="config")
    if url.casefold().endswith("/chat/completions"):
        return url
    return url + "/chat/completions"


def extract_json(text: str):
    """从 AI 回复中找出第一个能解析的 JSON 对象/数组。"""
    source = str(text or "")
    for match in re.finditer(r"[\[{]", source):
        start = match.start()
        try:
            obj, _ = json.JSONDecoder().raw_decode(source[start:])
        except ValueError:
            continue
        if isinstance(obj, (dict, list)):
            return obj
    return None


def split_text_chunks(text: str, limit: int = 6000) -> list[str]:
    """把长描述按段落/行切成适合单次翻译的块。"""
    text = str(text or "").replace("\r\n", "\n").replace("\r", "\n").strip()
    if not text:
        return []
    if len(text) <= limit:
        return [text]
    chunks: list[str] = []
    buf = ""
    for raw_line in text.split("\n"):
        line = raw_line
        candidate = line if not buf else buf + "\n" + line
        if len(candidate) <= limit:
            buf = candidate
            continue
        if buf:
            chunks.append(buf)
            buf = ""
        while len(line) > limit:
            cut = line.rfind(" ", 0, limit)
            if cut < int(limit * 0.5):
                cut = limit
            piece = line[:cut].strip()
            if piece:
                chunks.append(piece)
            line = line[cut:].lstrip()
        buf = line
    if buf.strip():
        chunks.append(buf)
    return [chunk for chunk in chunks if chunk.strip()]


class AIClient:
    def __init__(self, provider: str, base_url: str, model: str, api_key: str, *, timeout: float = 180.0):
        self.provider = provider
        self.base_url = str(base_url or "").strip()
        self.model = str(model or "").strip()
        self.api_key = str(api_key or "").strip()
        self.timeout = timeout
        self.endpoint = chat_endpoint(self.base_url)
        if not self.model:
            raise AIError("还没有设置 AI 模型名称。", code="config")
        if not self.api_key:
            raise AIError("还没有配置 AI API Key。", code="no_api_key")

    @staticmethod
    def _error_detail(raw: bytes) -> str:
        text = (raw or b"").decode("utf-8", errors="replace").strip()
        if not text:
            return ""
        try:
            data = json.loads(text)
        except ValueError:
            return re.sub(r"\s+", " ", text)[:300]
        if isinstance(data, dict):
            error = data.get("error")
            if isinstance(error, dict) and error.get("message"):
                return str(error["message"])[:300]
            if isinstance(error, str):
                return error[:300]
            if data.get("message"):
                return str(data["message"])[:300]
        return text[:300]

    def chat(
        self,
        messages: list[dict],
        *,
        temperature: float | None = 0.2,
        max_tokens: int | None = None,
        timeout: float | None = None,
    ) -> str:
        body: dict = {
            "model": self.model,
            "messages": messages,
            "stream": False,
        }
        if temperature is not None:
            body["temperature"] = float(temperature)
        if max_tokens:
            body["max_tokens"] = int(max_tokens)

        request = urllib.request.Request(
            self.endpoint,
            data=json.dumps(body).encode("utf-8"),
            method="POST",
            headers={
                "Content-Type": "application/json",
                "Accept": "application/json",
                "Authorization": f"Bearer {self.api_key}",
                "User-Agent": f"RONModManager/{APP_VERSION}",
            },
        )
        try:
            with urllib.request.urlopen(request, timeout=timeout or self.timeout) as response:
                raw = response.read()
        except urllib.error.HTTPError as exc:
            try:
                raw = exc.read()
            except Exception:
                raw = b""
            detail = self._error_detail(raw)
            status = exc.code
            if status in (401, 403):
                raise AIError(
                    "AI API Key 无效或没有权限（HTTP %s）。请检查 Key 是否属于当前选择的提供方。" % status,
                    status=status,
                    code="auth",
                ) from exc
            if status == 402:
                raise AIError(
                    "AI 账户余额不足或该接口需要付费（HTTP 402）。" + (f" {detail}" if detail else ""),
                    status=status,
                    code="billing",
                ) from exc
            if status == 429:
                raise AIError(
                    "AI 请求过于频繁（HTTP 429），请稍后再试。" + (f" {detail}" if detail else ""),
                    status=status,
                    code="rate_limited",
                ) from exc
            raise AIError(
                f"AI 请求失败（HTTP {status}）。" + (f" {detail}" if detail else ""),
                status=status,
            ) from exc
        except urllib.error.URLError as exc:
            raise AIError(f"无法连接 AI 服务：{exc.reason}", code="network") from exc
        except TimeoutError as exc:
            raise AIError("AI 请求超时，请检查网络或换一个更快的模型。", code="timeout") from exc

        try:
            data = json.loads(raw.decode("utf-8", errors="replace"))
        except ValueError as exc:
            raise AIError("AI 服务返回了无法解析的响应。", code="bad_response") from exc
        choices = data.get("choices") if isinstance(data, dict) else None
        if not isinstance(choices, list) or not choices:
            raise AIError("AI 响应里没有 choices。", code="bad_response")
        message = choices[0].get("message") if isinstance(choices[0], dict) else None
        content = message.get("content") if isinstance(message, dict) else None
        if isinstance(content, list):
            content = "".join(
                str(part.get("text") or "")
                for part in content
                if isinstance(part, dict)
            )
        if not isinstance(content, str) or not content.strip():
            raise AIError("AI 返回了空内容。", code="empty")
        return content

    def chat_json(
        self,
        messages: list[dict],
        *,
        temperature: float | None = 0.2,
        max_tokens: int | None = None,
        timeout: float | None = None,
    ):
        text = self.chat(
            messages, temperature=temperature, max_tokens=max_tokens, timeout=timeout
        )
        obj = extract_json(text)
        if obj is None:
            raise AIError("AI 没有返回有效的 JSON，请重试或换一个模型。", code="bad_json")
        return obj
