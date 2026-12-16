#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Windows 的 nxm:// 协议注册与转发（只影响当前用户 HKCU）。"""
from __future__ import annotations

import json
import logging
import os
import sys
import time
import urllib.parse
import urllib.request
from pathlib import Path

from ron_mod_manager import default_data_dir

try:
    import winreg
except ImportError:  # pragma: no cover - 非 Windows
    winreg = None

NXM_KEY = r"Software\Classes\nxm"
NXM_COMMAND_KEY = NXM_KEY + r"\shell\open\command"
SCRIPT_PATH = Path(__file__).resolve().with_name("ron_mod_web.py")
FROZEN = bool(getattr(sys, "frozen", False))


def _pythonw_executable() -> Path:
    exe = Path(sys.executable)
    candidate = exe.with_name("pythonw.exe")
    if candidate.is_file():
        return candidate
    return exe


def nxm_command() -> str:
    if FROZEN:
        target = f'"{Path(sys.executable)}"'
    else:
        target = f'"{_pythonw_executable()}" "{SCRIPT_PATH}"'
    return f'{target} --nxm "%1" --ronmm'


def current_command() -> str:
    if winreg is None:
        return ""
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, NXM_COMMAND_KEY) as key:
            value, _ = winreg.QueryValueEx(key, "")
            return str(value or "")
    except OSError:
        return ""


def is_ours(command: str) -> bool:
    text = (command or "").casefold()
    return "--nxm" in text and ("--ronmm" in text or "ron_mod_web.py" in text)


def nxm_status() -> dict:
    if os.name != "nt" or winreg is None:
        return {"supported": False, "registered": False, "ours": False, "by_other": False}
    command = current_command()
    ours = is_ours(command)
    return {
        "supported": True,
        "registered": bool(command),
        "ours": ours,
        "by_other": bool(command) and not ours,
    }


def _delete_tree(full_path: str) -> None:
    if winreg is None:
        return
    children: list[str] = []
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, full_path, 0, winreg.KEY_READ) as key:
            while True:
                try:
                    children.append(winreg.EnumKey(key, 0))
                    # EnumKey 的索引在删除后会变化，这里一次列出全部
                    idx = len(children)
                    while True:
                        try:
                            children.append(winreg.EnumKey(key, idx))
                            idx += 1
                        except OSError:
                            break
                    break
                except OSError:
                    break
    except OSError:
        pass
    for child in children:
        _delete_tree(full_path + "\\" + child)
    try:
        winreg.DeleteKey(winreg.HKEY_CURRENT_USER, full_path)
    except OSError:
        pass


def set_nxm_handler(enabled: bool) -> dict:
    """开启时把 nxm:// 指给本工具；关闭时仅在本工具是当前处理器时移除。"""
    if not enabled:
        if winreg is not None and is_ours(current_command()):
            _delete_tree(NXM_KEY)
        return nxm_status()
    if os.name != "nt" or winreg is None:
        raise RuntimeError("nxm:// 注册只支持 Windows。")
    with winreg.CreateKey(winreg.HKEY_CURRENT_USER, NXM_KEY) as key:
        winreg.SetValueEx(key, "", 0, winreg.REG_SZ, "URL:NXM Protocol")
        winreg.SetValueEx(key, "URL Protocol", 0, winreg.REG_SZ, "")
    with winreg.CreateKey(winreg.HKEY_CURRENT_USER, NXM_COMMAND_KEY) as key:
        winreg.SetValueEx(key, "", 0, winreg.REG_SZ, nxm_command())
    return nxm_status()


def forward_nxm(url: str, data_dir=None, *, attempts: int = 3, timeout: float = 3.0) -> bool:
    """把 nxm 链接交给已运行的本工具；找不到就返回 False。"""
    base_dir = Path(data_dir) if data_dir else default_data_dir()
    last_url_file = base_dir / "last_url.txt"
    for attempt in range(max(1, attempts)):
        try:
            last_url = last_url_file.read_text(encoding="utf-8").strip()
        except OSError:
            last_url = ""
        if last_url:
            try:
                parts = urllib.parse.urlsplit(last_url)
                token = (urllib.parse.parse_qs(parts.query).get("token") or [""])[0]
                if token and parts.hostname in ("127.0.0.1", "localhost"):
                    endpoint = f"{parts.scheme}://{parts.netloc}/api/nexus/push-nxm"
                    body = json.dumps({"url": url}).encode("utf-8")
                    request = urllib.request.Request(
                        endpoint,
                        data=body,
                        method="POST",
                        headers={
                            "Content-Type": "application/json",
                            "X-Ronmm-Token": token,
                        },
                    )
                    with urllib.request.urlopen(request, timeout=timeout) as response:
                        data = json.loads(response.read().decode("utf-8"))
                    if data.get("ok"):
                        return True
            except Exception:  # noqa: BLE001
                logging.info("nxm 转发失败（第 %d 次）", attempt + 1)
        if attempt + 1 < attempts:
            time.sleep(0.7)
    return False
