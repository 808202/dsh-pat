"""桥接 dsh-pet：不改进程，只调它自己开的 HTTP 接口。

接口前缀：/dsh-pet-7340 （在 DSH 的 Web 端口上）

常用：
  state()                 拿它的状态（含位置、显示模式）
  broadcast(text, ms)     让她在气泡里说一句指定的话（推荐：台词由 agent 现编）
  whisper()               让"她自己"生成一句（概率话术，不受我们控制）
  pose(n)                 换姿态
  anim(name)              播一个动画
  bubble_clear()          清掉气泡
  menu_register(owner, items)   往她右键菜单里注册条目
  menu_poll(owner, wait_ms)     长轮询菜单点击事件
"""
from __future__ import annotations

import json
import os
import urllib.parse
import urllib.request

try:
    import pet_discover
except Exception:  # 单独拷走也能用
    pet_discover = None

DEFAULT_BASE = os.environ.get("DSH_WEB_BASE", "")

# GUI 端口每次重启都会变，优先让 pet_discover 扫一遍；扫不到再用旧候选
PORT_CANDIDATES = [f"http://127.0.0.1:{p}" for p in (60701, 50750, 58910, 61497, 51955, 60000, 61000)]
_cached_base = ""


def base_url() -> str:
    """优先用环境变量；否则自动扫 DSH 端口并缓存。"""
    global _cached_base
    if DEFAULT_BASE:
        return DEFAULT_BASE.rstrip("/")
    if _cached_base:
        return _cached_base
    if pet_discover is not None:
        try:
            found = pet_discover.find_base()
            if found:
                _cached_base = found
                return found
        except Exception:
            pass
    for candidate in PORT_CANDIDATES:
        try:
            urllib.request.urlopen(candidate + "/dsh-pet-7340/state", timeout=1.2)
            _cached_base = candidate
            return candidate
        except Exception:
            continue
    return PORT_CANDIDATES[0]


PREFIX = "/dsh-pet-7340"
DEFAULT_PET = os.environ.get("DSH_PET_ID", "main")
DEFAULT_SURFACE = os.environ.get("DSH_PET_SURFACE", "desktop")


def _call(path: str, method: str = "GET", body: dict | None = None, timeout: float = 10.0):
    url = base_url() + PREFIX + path
    data = None
    headers = {}
    if body is not None:
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        headers["content-type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as res:
            raw = res.read().decode("utf-8", "replace")
        return json.loads(raw) if raw.strip().startswith(("{", "[")) else {"raw": raw}
    except Exception as error:
        # 端口可能随 DSH 重启变了：清掉缓存，下次重新发现
        global _cached_base
        _cached_base = ""
        return {"ok": False, "error": f"{type(error).__name__}: {error}"}


def state() -> dict:
    return _call("/state")


def broadcast(text: str, duration_ms: int = 6000, anim: str | None = None,
              pet: str | None = None, speak: bool = False) -> dict:
    body = {"text": str(text), "duration": int(duration_ms)}
    if anim:
        body["anim"] = anim
    if speak:
        body["speak"] = True
    q = urllib.parse.urlencode({"pet": pet or DEFAULT_PET, "surface": DEFAULT_SURFACE})
    return _call("/broadcast?" + q, "POST", body)


def whisper() -> dict:
    return _call("/whisper", "POST", {})


def pose(index: int, pet: str | None = None) -> dict:
    q = urllib.parse.urlencode({"pet": pet or DEFAULT_PET, "surface": DEFAULT_SURFACE})
    return _call("/pose/report?" + q, "POST", {"pose": int(index)})


def anim(name: str, pet: str | None = None) -> dict:
    q = urllib.parse.urlencode({"pet": pet or DEFAULT_PET, "surface": DEFAULT_SURFACE})
    return _call("/anim?" + q, "POST", {"name": str(name)})


def bubble_clear(pet: str | None = None) -> dict:
    q = urllib.parse.urlencode({"pet": pet or DEFAULT_PET, "surface": DEFAULT_SURFACE})
    return _call("/bubble/clear?" + q, "POST", {})


def menu_register(owner: str, labels: list[str], target: str = "both") -> dict:
    """注册右键菜单项。0.4.x 的接口是整体覆盖：{ owner, labels: [文字...], target }"""
    return _call("/menu/item", "POST", {"owner": owner, "labels": list(labels), "target": target})


def menu_events(owner: str, wait_ms: int = 0) -> dict:
    q = urllib.parse.urlencode({"owner": owner, "wait": int(wait_ms)})
    return _call("/menu/events?" + q)


if __name__ == "__main__":
    import sys

    cmd = sys.argv[1] if len(sys.argv) > 1 else "state"
    if cmd == "state":
        print(json.dumps(state(), ensure_ascii=False)[:600])
    elif cmd == "broadcast":
        print(broadcast(" ".join(sys.argv[2:]) or "在呢。"))
    else:
        print(json.dumps({"hint": "用法：python pet_bridge.py state | broadcast 文字"}, ensure_ascii=False))
