# -*- coding: utf-8 -*-
"""出怪路线覆盖层：把 bus\\routes.json 的格坐标折线投到游戏窗口上。

对照雅雅 1.4.0 的“优化路线状态、前台截屏提示与低分辨率覆盖高度”：
- 明确区分 路线已关闭 / 已按 Alt+R 隐藏 / 棋盘未确认 / 数据过期 / 面板挡住棋盘；
- 状态用左上角小胶囊提示，不再“什么都不显示，让人猜”；
- 矮窗口（720×480 等）标签与提示都夹在客户区内，不排出画面；
- 前台截屏被助手面板挡住时提示“先收起侧栏”。

窗口是透明、置顶、鼠标穿透的 Tk 窗口；位置跟随“明日方舟”客户区。
显示策略：
- 只在休整 / 机变 / 开局页显示；进战斗、Boss、结算自动收起；
- 回合标签贴右上（第 N 回合路线 · 地面 X · 飞行 Y · 首领）；
- 路线从红门沿折线逐段划到蓝门，2 秒划完、停 3 秒、循环；
- 飞行路线按关卡真实出怪路线分别画，线色区分，标签写出该路线的怪种/数量；
- 确认没有飞行单位时（flyDetected=false）不画非 boss 的飞行路线；
- 线宽随该路线数量增加；
- Alt+R 临时隐藏 / 再显示（全局低级键盘钩子，不抢焦点、不吞键）；
- 数据超过 15 秒自动收起并提示过期；
- 单实例：bus\\route-overlay.pid 里活着就不许再开第二个。

用法：
    python route_overlay.py --preview <截图> [--out <输出图>] [--routes <json>] [--status <文案>]
    python route_overlay.py --watch                            # 常驻覆盖层（Alt+R 临时显隐）
只读总线文件；键盘钩子只观察 Alt+R，不向游戏发任何输入。
调试：set ROUTE_OVERLAY_DEBUG=1 后启动 --watch，会打印 tick/draw 并写 bus\\route-overlay-debug.json。
"""

from __future__ import annotations

import argparse
import atexit
import ctypes
import ctypes.wintypes as wt
import json
import math
import os
import sys
import time
import tkinter as tk
import tkinter.font as tkfont
from pathlib import Path

import cv2
import numpy as np

HERE = Path(__file__).resolve().parent
BUS = HERE.parent / "bus"
ROUTES_JSON = BUS / "routes.json"
SNAPSHOT = BUS / "snapshot.json"
CONFIG = BUS / "assistant-config.json"
PID_PATH = BUS / "route-overlay.pid"
DEBUG = os.environ.get("ROUTE_OVERLAY_DEBUG") == "1"
DATA = HERE / "data"

sys.path.insert(0, str(HERE))

TRANSPARENT = "#ff00ff"
GAME_TITLE = "明日方舟"

# 战斗/结算阶段收起路线；休整、机变、开局页显示。
HIDE_PHASES = {"battle", "boss", "settle", "coop", "lobby"}

# 覆盖层提示的三种语气：warn 需要处理，muted 只是状态。
CHIP_TONES = {
    "warn": ("#e6c57e", "#221d12", "#6b5a2e"),
    "muted": ("#9aa6b2", "#14181d", "#3a444f"),
}

user32 = ctypes.windll.user32
kernel32 = ctypes.windll.kernel32
user32.FindWindowW.restype = wt.HWND
user32.FindWindowW.argtypes = [wt.LPCWSTR, wt.LPCWSTR]
user32.GetForegroundWindow.restype = wt.HWND
user32.GetParent.restype = wt.HWND
user32.GetWindowTextLengthW.argtypes = [wt.HWND]
user32.GetWindowTextW.argtypes = [wt.HWND, wt.LPWSTR, ctypes.c_int]
user32.GetWindowRect.argtypes = [wt.HWND, ctypes.POINTER(wt.RECT)]
user32.GetClientRect.argtypes = [wt.HWND, ctypes.POINTER(wt.RECT)]
user32.ClientToScreen.argtypes = [wt.HWND, ctypes.POINTER(wt.POINT)]
user32.GetWindowLongW.restype = ctypes.c_long
kernel32.OpenProcess.restype = wt.HANDLE
kernel32.OpenProcess.argtypes = [wt.DWORD, wt.BOOL, wt.DWORD]
kernel32.CloseHandle.argtypes = [wt.HANDLE]
kernel32.CloseHandle.restype = wt.BOOL
kernel32.WaitForSingleObject.argtypes = [wt.HANDLE, wt.DWORD]
kernel32.WaitForSingleObject.restype = wt.DWORD

# 全局 Alt+R：GetAsyncKeyState 在别的进程占前台时会返回 0，改成低级键盘钩子。
WH_KEYBOARD_LL = 13
WM_KEYDOWN, WM_KEYUP = 0x0100, 0x0101
WM_SYSKEYDOWN, WM_SYSKEYUP = 0x0104, 0x0105
VK_MENU, VK_LMENU, VK_RMENU, VK_R = 0x12, 0xA4, 0xA5, 0x52


class KBDLLHOOKSTRUCT(ctypes.Structure):
    _fields_ = [
        ("vkCode", wt.DWORD),
        ("scanCode", wt.DWORD),
        ("flags", wt.DWORD),
        ("time", wt.DWORD),
        ("dwExtraInfo", ctypes.c_size_t),
    ]


HOOKPROC = ctypes.WINFUNCTYPE(ctypes.c_ssize_t, ctypes.c_int, wt.WPARAM, wt.LPARAM)
user32.SetWindowsHookExW.argtypes = [ctypes.c_int, HOOKPROC, wt.HINSTANCE, wt.DWORD]
user32.SetWindowsHookExW.restype = wt.HHOOK
user32.CallNextHookEx.argtypes = [wt.HHOOK, ctypes.c_int, wt.WPARAM, wt.LPARAM]
user32.CallNextHookEx.restype = ctypes.c_ssize_t
user32.UnhookWindowsHookEx.argtypes = [wt.HHOOK]

COLORS = {
    "walk": "#67d9e5",
    "fly": "#e6c57e",
    "fly2": "#b69cff",
    "fly3": "#6fe3b0",
    "fly4": "#ff9fc4",
    "fly5": "#ffa45e",
    "boss": "#e07c7c",
}
FLY_COLORS = ("fly", "fly2", "fly3", "fly4", "fly5")
BGR_PREVIEW = {
    "walk": (229, 217, 103),
    "fly": (126, 197, 230),
    "fly2": (255, 156, 182),
    "fly3": (176, 227, 111),
    "fly4": (196, 159, 255),
    "fly5": (94, 164, 255),
    "boss": (124, 124, 224),
}


def _load(path: Path, default=None):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return default


def _age_ok(payload: dict, limit: float = 15.0) -> bool:
    try:
        at = time.mktime(time.strptime(str(payload.get("at"))[:19], "%Y-%m-%dT%H:%M:%S"))
        return time.time() - at <= limit
    except Exception:
        return True


def _phase() -> str | None:
    """读 snapshot 的 phase；快照超过 120 秒就当不知道，按显示处理。"""
    snap = _load(SNAPSHOT, {}) or {}
    at = snap.get("at")
    if isinstance(at, (int, float)) and time.time() * 1000 - float(at) > 120_000:
        return None
    return snap.get("phase")


def _summary(payload: dict) -> tuple[int, int, bool]:
    routes = payload.get("routes") or []
    walk = sum(int(r.get("count") or 0) for r in routes if not r.get("boss") and r.get("motion") == "walk")
    fly = sum(int(r.get("count") or 0) for r in routes if not r.get("boss") and r.get("motion") == "fly")
    boss = any(r.get("boss") for r in routes) or bool(payload.get("bossSpots"))
    return walk, fly, boss


def _projection(rec: dict):
    """用识别时的相机 + fit，重建格坐标 → 归一化屏幕坐标的投影。"""
    from board_recognizer import Projection, _load as load_refs

    corners_doc, _ = load_refs()
    corners = corners_doc[rec.get("camera") or "collapsed"]
    fit = rec.get("fit") or {}
    scale = float(fit.get("scale") or 1.0)
    dx = float(fit.get("dx") or 0.0)
    dy = float(fit.get("dy") or 0.0)
    pts = [
        ((gc, gr), ((sx - 0.5) * scale + 0.5 + dx, (sy - 0.5) * scale + 0.5 + dy))
        for (gc, gr), (sx, sy) in corners
    ]
    return Projection(pts)


def _path_len(pts) -> float:
    return sum(math.hypot(b[0] - a[0], b[1] - a[1]) for a, b in zip(pts, pts[1:]))


def _cut_path(pts, length: float):
    """从起点沿折线取 length 像素，返回新的折线；length<=0 返回空。"""
    if length <= 0 or len(pts) < 2:
        return []
    out = [pts[0]]
    acc = 0.0
    for a, b in zip(pts, pts[1:]):
        seg = math.hypot(b[0] - a[0], b[1] - a[1])
        if seg <= 0:
            continue
        if acc + seg <= length:
            out.append(b)
            acc += seg
            continue
        t = max(0.0, min(1.0, (length - acc) / seg))
        out.append((a[0] + (b[0] - a[0]) * t, a[1] + (b[1] - a[1]) * t))
        break
    return out if len(out) >= 2 else []


def _fly_label(route: dict) -> str:
    """飞行路线标签：这条路线实际会走的怪种与数量；被名单过滤时只写命中的怪。"""
    enemies = route.get("matchedEnemies") or route.get("enemies") or []
    parts = []
    for enemy in enemies:
        name = str(enemy.get("name") or enemy.get("id") or "").strip()
        if not name:
            continue
        count = int(enemy.get("count") or 0)
        parts.append(f"{name}{count}" if count else name)
    if len(parts) > 3:
        parts = parts[:2] + [f"等{len(parts)}种"]
    if parts:
        return " ".join(parts)
    count = int(route.get("count") or 0)
    return f"飞行{count}" if count else "飞行"


def _route_paths(payload: dict, width: int, height: int):
    """把每条路线投成若干条像素折线，保留 color / count / label，供静态图和逐帧动画共用。"""
    rec = payload.get("recognition") or {}
    if not rec:
        return []
    try:
        projection = _projection(rec)
    except Exception:
        return []
    out = []
    fly_index = 0
    for route in payload.get("routes") or []:
        color = "boss" if route.get("boss") else (route.get("motion") or "walk")
        label = None
        slot = 0
        if color == "fly":
            slot = fly_index
            color = FLY_COLORS[fly_index % len(FLY_COLORS)]
            fly_index += 1
            label = _fly_label(route)
        paths = []
        for seg in route.get("segments") or []:
            pts = []
            for p in seg:
                x, y = projection.project(float(p["col"]), float(p["row"]))
                # 夹在客户区内：矮窗口/偏一点也不能画到画面外。
                pts.append((min(max(0.0, x * width), float(width)),
                            min(max(0.0, y * height), float(height))))
            if len(pts) >= 2:
                paths.append(pts)
        if paths:
            out.append({"color": color, "count": route.get("count"), "label": label, "slot": slot, "paths": paths})
    return out


def _route_signature(payload: dict):
    """路线几何签名；用来区分“数据真变了”和“只是 at 刷新了”。"""
    out = []
    for route in payload.get("routes") or []:
        segs = []
        for seg in route.get("segments") or []:
            segs.append(tuple((round(float(p.get("col") or 0), 3), round(float(p.get("row") or 0), 3)) for p in seg))
        enemies = tuple((str(e.get("name") or ""), int(e.get("count") or 0))
                        for e in (route.get("matchedEnemies") or route.get("enemies") or []))
        out.append((route.get("motion"), bool(route.get("boss")), route.get("count"), tuple(segs), enemies))
    return tuple(out)


def _content_key(payload: dict):
    """不含时间戳的内容指纹；at 每 3 秒刷新时不应该把动画打回起点。"""
    rec = payload.get("recognition") or {}
    fit = rec.get("fit") or {}
    return (
        payload.get("available"),
        payload.get("state"),
        payload.get("round"),
        payload.get("mapId"),
        payload.get("level"),
        payload.get("mode"),
        bool(payload.get("boss")),
        payload.get("flyDetected"),
        tuple(payload.get("hiddenMotions") or []),
        bool(payload.get("flyHidden")),
        payload.get("flyMode"),
        payload.get("flyTotal"),
        _route_signature(payload),
        rec.get("camera"),
        round(float(fit.get("scale") or 1.0), 2),
        round(float(fit.get("dx") or 0.0), 3),
        round(float(fit.get("dy") or 0.0), 3),
        len(payload.get("bossSpots") or []),
    )


def _route_state_key(payload: dict):
    """只描述“路线本身变没变”；投影微调、chip 出现不该把动画打回起点。"""
    return (
        payload.get("available"),
        payload.get("round"),
        payload.get("mapId"),
        payload.get("level"),
        payload.get("flyDetected"),
        tuple(payload.get("hiddenMotions") or []),
        bool(payload.get("flyHidden")),
        payload.get("flyMode"),
        payload.get("flyTotal"),
        _route_signature(payload),
    )


def _line_width(color: str, count, scale: float = 1.0) -> float:
    if color == "boss":
        return 7.5 * scale
    try:
        n = int(count or 0)
    except Exception:
        n = 0
    return float(max(4, min(9, round(3.2 + n * 0.4))) * scale)


def _tag_rect(payload: dict, width: int, height: int):
    """回合标签的位置与内容；投影失败返回 None。"""
    rec = payload.get("recognition") or {}
    if not rec:
        return None
    try:
        x, y = _projection(rec).project(7.2, -0.35)
    except Exception:
        return None
    k = max(0.55, min(1.6, width / 1920.0))
    title_px = max(11, int(16 * k))
    sub_px = max(10, int(13 * k))
    wk = min(210 * k, max(110.0, width - 8.0))
    hk = min(max(50 * k, 48.0), max(30.0, height - 8.0))
    x0 = min(max(4.0, x * width), max(4.0, width - wk - 4))
    y0 = min(max(4.0, y * height - hk), max(4.0, height - hk - 4))
    walk, fly, boss = _summary(payload)
    fly_total = int(payload.get("flyTotal") or 0)
    fly_routes = [r for r in payload.get("routes") or [] if not r.get("boss") and r.get("motion") == "fly"]
    fly_text = ""
    if fly_total or fly:
        total = fly_total or fly
        tail = ""
        if payload.get("flyMode") == "main":
            tail = "（主路）"
        elif len(fly_routes) > 1:
            tail = f"（{len(fly_routes)}条）"
        fly_text = f"飞行 {total}{tail}"
    sub = " · ".join([p for p in (walk and f"地面 {walk}", fly_text, "首领" if boss else "") if p])
    if not sub and (payload.get("flyHidden") or "fly" in (payload.get("hiddenMotions") or [])):
        sub = "飞行路径已隐藏"
    sub_y = 6 + int(title_px * 1.45)
    return x0, y0, wk, hk, k, f"第 {payload.get('round') or '?'} 回合路线", sub, title_px, sub_px, sub_y


def _fly_flag(payload: dict):
    """True=有飞行；False=确认没有；None=没检测到/旧数据，不做隐藏。"""
    flag = payload.get("flyDetected")
    if isinstance(flag, bool):
        return flag
    motions = payload.get("motionFilter")
    if isinstance(motions, list):
        return "fly" in motions
    return None


FLY_MODES = {"all", "main", "off"}
_FLY_MODE_ALIASES = {
    "全部": "all",
    "合并": "all",
    "主路": "main",
    "最多": "main",
    "只显示最多的一条": "main",
    "关闭": "off",
    "不显示": "off",
}


def _fly_mode(cfg: dict) -> str:
    raw = str(((cfg or {}).get("overlay") or {}).get("flyMode") or "all").strip().lower()
    raw = _FLY_MODE_ALIASES.get(raw, raw)
    return raw if raw in FLY_MODES else "all"


def _apply_fly_mode(payload: dict, mode: str) -> dict:
    """飞行路线显示方式：all=全部（默认，按实际路线分色标注）；main=只留数量最多的一条；off=不显示。"""
    if not payload:
        return payload
    if mode == "all":
        out = dict(payload)
        out["flyMode"] = "all"
        out["flyTotal"] = sum(int(r.get("count") or 0) for r in payload.get("routes") or []
                              if not r.get("boss") and r.get("motion") == "fly")
        return out
    routes = payload.get("routes") or []
    fly = [r for r in routes if not r.get("boss") and r.get("motion") == "fly"]
    if not fly:
        out = dict(payload)
        out["flyMode"] = mode
        out["flyTotal"] = 0
        return out
    out = dict(payload)
    if mode == "off":
        out["routes"] = [r for r in routes if r.get("boss") or r.get("motion") != "fly"]
        out["flyHidden"] = True
        out["flyMode"] = "off"
        out["flyTotal"] = 0
        return out
    main = max(fly, key=lambda r: int(r.get("count") or 0))
    out["routes"] = [r for r in routes if r.get("boss") or r.get("motion") != "fly" or r is main]
    out["flyTotal"] = sum(int(r.get("count") or 0) for r in fly)
    out["flyMode"] = "main"
    return out


def _visible_payload(payload: dict) -> dict:
    """显示层兜底：确认没有飞行单位时，把 fly 路线摘掉（boss 路线始终保留）。"""
    if not payload or _fly_flag(payload) is not False:
        return payload
    routes = payload.get("routes") or []
    fly_routes = [r for r in routes if not r.get("boss") and r.get("motion") == "fly"]
    hidden = "fly" in (payload.get("hiddenMotions") or [])
    if not fly_routes and not hidden:
        return payload
    out = dict(payload)
    if fly_routes:
        out["routes"] = [r for r in routes if r.get("boss") or r.get("motion") != "fly"]
    out["flyHidden"] = True
    return out


def _state_text(payload: dict) -> str:
    text = str(payload.get("statusText") or "").strip()
    if text:
        return text
    state = str(payload.get("state") or "").strip()
    return {
        "board_unconfirmed": "棋盘未确认，等待场上识别",
        "map_unknown": "地图未认出来",
        "mode_unknown": "模式未定",
        "level_unknown": "本回合关卡未找到",
        "boss_pending": "首领未确认",
        "no_route": "本回合没有出怪",
        "fly_hidden": "飞行路径已隐藏",
        "unavailable": "路线暂不可用",
    }.get(state, "棋盘未确认")


def _chip_for(routes_on: bool, payload: dict, phase: str | None, hidden: bool, overlap: float):
    """返回 (文案, 语气)；None 表示不需要提示。"""
    if phase in HIDE_PHASES:
        return None
    if not routes_on:
        return ("路线已关闭 · 右键「卫戍协议启动」开启", "muted")
    if hidden:
        return ("路线已隐藏 · Alt+R 显示", "muted")
    if not payload:
        return ("等待路线数据…", "muted")
    if not _age_ok(payload):
        return ("路线数据过期 · 等待本回合重新识别", "warn")
    if payload.get("available") is False:
        return (_state_text(payload), "warn")
    if overlap >= 0.05:
        return ("面板挡住棋盘 · 先收起侧栏", "warn")
    return None


def _window_title(hwnd) -> str:
    n = user32.GetWindowTextLengthW(hwnd)
    if n <= 0:
        return ""
    buf = ctypes.create_unicode_buffer(n + 1)
    user32.GetWindowTextW(hwnd, buf, n + 1)
    return buf.value


def _foreground_panel_overlap(game_rect) -> float:
    """前台窗口是助手面板、且压住游戏客户区时，返回压住的面积占比。

    游戏在前台时面板不可能挡在它前面，直接返回 0，避免误报。
    """
    hwnd = user32.GetForegroundWindow()
    if not hwnd:
        return 0.0
    game = user32.FindWindowW(None, GAME_TITLE)
    if not game or hwnd == game:
        return 0.0
    if "助手面板" not in _window_title(hwnd):
        return 0.0
    rect = wt.RECT()
    if not user32.GetWindowRect(hwnd, ctypes.byref(rect)):
        return 0.0
    gx, gy, gw, gh = game_rect
    if gw <= 0 or gh <= 0:
        return 0.0
    ix = max(0, min(rect.right, gx + gw) - max(rect.left, gx))
    iy = max(0, min(rect.bottom, gy + gh) - max(rect.top, gy))
    return (ix * iy) / float(gw * gh)


def _font(size: int):
    """预览图里画中文用；Tk 画布不需要。"""
    from PIL import ImageFont

    for name in ("msyh.ttc", "msyhbd.ttc", "simhei.ttf"):
        path = Path("C:/Windows/Fonts") / name
        if path.exists():
            try:
                return ImageFont.truetype(str(path), size)
            except Exception:
                continue
    return ImageFont.load_default()


def _draw_text_pil(img, xy, text: str, size: int, color_bgr, stroke: int = 0):
    """OpenCV 的 Hershey 字体不支持中文，预览里的中文走 Pillow。"""
    from PIL import Image, ImageDraw

    pil = Image.fromarray(cv2.cvtColor(img, cv2.COLOR_BGR2RGB))
    draw = ImageDraw.Draw(pil)
    font = _font(size)
    fill = (color_bgr[2], color_bgr[1], color_bgr[0])
    if stroke:
        draw.text(xy, text, font=font, fill=fill, stroke_width=stroke, stroke_fill=(18, 20, 24))
    else:
        draw.text(xy, text, font=font, fill=fill)
    img[:] = cv2.cvtColor(np.array(pil), cv2.COLOR_RGB2BGR)


def _draw_chip_cv(img, text: str, tone: str = "warn"):
    from PIL import Image, ImageDraw

    h, w = img.shape[:2]
    k = max(0.55, min(1.4, w / 1920.0))
    size = max(10, int(13 * k))
    font = _font(size)
    pil = Image.fromarray(cv2.cvtColor(img, cv2.COLOR_BGR2RGB))
    draw = ImageDraw.Draw(pil, "RGBA")
    bbox = draw.textbbox((0, 0), text, font=font)
    tw, th = bbox[2] - bbox[0], bbox[3] - bbox[1]
    x0, y0 = 10, 10
    x1, y1 = min(w - 6, x0 + tw + 20), min(h - 6, y0 + th + 16)
    fg, bg, outline = CHIP_TONES.get(tone, CHIP_TONES["muted"])
    draw.rectangle([x0, y0, x1, y1], fill=(20, 24, 29, 235), outline=_rgb(outline), width=1)
    draw.text((x0 + 10, y0 + 7 - bbox[1]), text, font=font, fill=_rgb(fg))
    img[:] = cv2.cvtColor(np.array(pil), cv2.COLOR_RGB2BGR)


def _rgb(hex_color: str):
    value = hex_color.lstrip("#")
    return tuple(int(value[i : i + 2], 16) for i in (0, 2, 4))


def draw_on_image(img, payload: dict, width: int | None = None, height: int | None = None):
    h, w = img.shape[:2]
    scale = max(1.0, min(1.6, h / 1080.0))
    for route in _route_paths(payload, width or w, height or h):
        color = route["color"]
        bgr = BGR_PREVIEW[color]
        thickness = int(round(_line_width(color, route["count"], scale)))
        for pts in route["paths"]:
            for a, b in zip(pts, pts[1:]):
                cv2.line(img, (int(a[0]), int(a[1])), (int(b[0]), int(b[1])), bgr, thickness, cv2.LINE_AA)
        if route["paths"]:
            p = route["paths"][0][0]
            label = route.get("label")
            if label:
                size = max(10, int(14 * scale))
                text_w = int(sum(2 if ord(ch) > 127 else 1 for ch in label) * size * 0.58)
                lx = int(min(max(4, p[0] + 6), max(4, w - 8 - text_w)))
                ly = int(min(max(4, p[1] + 6 + route.get("slot", 0) * (size + 3)), max(4, h - size - 8)))
                _draw_text_pil(img, (lx, ly), label, size, bgr, stroke=2)
            elif route["count"]:
                cv2.putText(img, str(route["count"]), (int(p[0]) + 4, int(p[1]) - 4),
                            cv2.FONT_HERSHEY_SIMPLEX, 0.55, bgr, 1, cv2.LINE_AA)
    tag = _tag_rect(payload, w, h)
    if tag:
        x0, y0, wk, hk, k, title, sub, tpx, spx, sy = tag
        x1, y1 = int(x0 + wk), int(y0 + hk)
        shade = img.copy()
        cv2.rectangle(shade, (int(x0), int(y0)), (x1, y1), (16, 18, 21), -1)
        img[:] = cv2.addWeighted(shade, 0.82, img, 0.18, 0)
        cv2.rectangle(img, (int(x0), int(y0)), (x1, y1), (78, 90, 255), 1, cv2.LINE_AA)
        _draw_text_pil(img, (int(x0 + 10 * k), int(y0 + 6)), title, tpx, (242, 244, 246))
        _draw_text_pil(img, (int(x0 + 10 * k), int(y0 + sy)), sub or "没有出怪", spx, (174, 182, 192))
    return img


def preview(src: str, out: str | None, routes_path: str | None = None, status: str | None = None,
            fly_mode: str | None = None):
    img = cv2.imdecode(np.fromfile(src, np.uint8), cv2.IMREAD_COLOR)
    payload = _load(Path(routes_path) if routes_path else ROUTES_JSON, {}) or {}
    payload = _visible_payload(payload)
    if fly_mode:
        payload = _apply_fly_mode(payload, fly_mode)
    fresh = _age_ok(payload) if payload else False
    if payload.get("available") and fresh:
        draw_on_image(img, payload)
    chip = str(status or "").strip()
    if not chip and payload and not fresh:
        chip = "路线数据过期 · 等待本回合重新识别"
    if not chip and payload and not payload.get("available"):
        chip = _state_text(payload)
    if chip:
        _draw_chip_cv(img, chip, "warn")
    out = out or str(BUS / "route-overlay-preview.png")
    Path(out).write_bytes(cv2.imencode(".png", img)[1].tobytes())
    print("写出", out)
    return out


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    # PROCESS_QUERY_LIMITED_INFORMATION | SYNCHRONIZE：WaitForSingleObject 需要 SYNCHRONIZE。
    handle = kernel32.OpenProcess(0x1000 | 0x00100000, False, pid)
    if not handle:
        return False
    try:
        # 进程退出后，只要还有句柄没关，PID 仍在进程表里，OpenProcess 也会成功；
        # 必须再看内核对象是否已 signaled，否则被强杀后单实例锁会误判“还活着”。
        return kernel32.WaitForSingleObject(handle, 0) == 258  # WAIT_TIMEOUT
    finally:
        kernel32.CloseHandle(handle)


def _release_pid():
    try:
        if int(PID_PATH.read_text(encoding="utf-8").strip()) == os.getpid():
            PID_PATH.unlink()
    except Exception:
        pass


def _acquire_single() -> bool:
    try:
        pid = int(PID_PATH.read_text(encoding="utf-8").strip())
    except Exception:
        pid = 0
    if pid and pid != os.getpid() and _pid_alive(pid):
        return False
    PID_PATH.write_text(str(os.getpid()), encoding="utf-8")
    atexit.register(_release_pid)
    return True


class Overlay:
    def __init__(self):
        self.root = tk.Tk()
        self.root.overrideredirect(True)
        self.root.attributes("-topmost", True)
        self.root.configure(bg=TRANSPARENT)
        self.root.attributes("-transparentcolor", TRANSPARENT)
        self.canvas = tk.Canvas(self.root, bg=TRANSPARENT, highlightthickness=0, bd=0)
        self.canvas.pack(fill="both", expand=True)
        self.root.update_idletasks()
        self.hwnd = user32.GetParent(self.root.winfo_id())
        ex = user32.GetWindowLongW(self.hwnd, -20)
        user32.SetWindowLongW(self.hwnd, -20, ex | 0x00000020 | 0x00080000 | 0x08000000)
        self.hidden = False
        self.key_down = False
        self.last_key = None
        self.last_anim_key = None
        self.last_rect = None
        self.routes = []
        self.anim_start = 0.0
        self.last_progress = -1.0
        self.anim_active = False
        self._alt_down = False
        self._r_down = False
        self._hook_cb = None
        self._hook = None
        self._install_hook()
        self.root.after(40, self._anim_loop)

    def _install_hook(self):
        """低级键盘钩子：不抢焦点、不吞按键，只在 Alt+R 按下时切显隐。"""
        def proc(nCode, wParam, lParam):
            try:
                if nCode == 0:
                    kb = ctypes.cast(lParam, ctypes.POINTER(KBDLLHOOKSTRUCT)).contents
                    if wParam in (WM_KEYDOWN, WM_SYSKEYDOWN):
                        self._on_key(kb.vkCode, True)
                    elif wParam in (WM_KEYUP, WM_SYSKEYUP):
                        self._on_key(kb.vkCode, False)
            except Exception:
                pass
            return user32.CallNextHookEx(None, nCode, wParam, lParam)

        self._hook_cb = HOOKPROC(proc)
        self._hook = user32.SetWindowsHookExW(WH_KEYBOARD_LL, self._hook_cb, None, 0)
        if DEBUG:
            print("hook installed", bool(self._hook), flush=True)

    def _on_key(self, vk: int, down: bool):
        if vk in (VK_MENU, VK_LMENU, VK_RMENU):
            self._alt_down = down
            return
        if vk == VK_R:
            if down and not self._r_down and self._alt_down:
                self.hidden = not self.hidden
                self.last_key = None
            self._r_down = down

    def game_rect(self):
        hwnd = user32.FindWindowW(None, GAME_TITLE)
        if not hwnd:
            return None
        rect = wt.RECT()
        if not user32.GetClientRect(hwnd, ctypes.byref(rect)):
            return None
        point = wt.POINT(0, 0)
        user32.ClientToScreen(hwnd, ctypes.byref(point))
        return point.x, point.y, rect.right, rect.bottom

    def tick(self):
        cfg = _load(CONFIG, {}) or {}
        routes_on = bool((cfg.get("overlay") or {}).get("routes"))
        payload = _load(ROUTES_JSON, {}) or {}
        payload = _visible_payload(payload)
        fly_mode = _fly_mode(cfg)
        payload = _apply_fly_mode(payload, fly_mode)
        phase = _phase()
        rect = self.game_rect()
        # 钩子没装上才退回轮询；钩子在时以钩子为准，避免双重切换。
        if not self._hook:
            self.check_hotkey()

        if rect is None:
            self.anim_active = False
            self.last_key = None
            self.withdraw()
            self.root.after(500, self.tick)
            return
        x, y, w, h = rect
        if w < 160 or h < 120 or phase in HIDE_PHASES:
            self.anim_active = False
            self.last_key = None
            self.withdraw()
            self.root.after(500, self.tick)
            return

        overlap = _foreground_panel_overlap(rect)
        chip = _chip_for(routes_on, payload, phase, self.hidden, overlap)
        if DEBUG:
            print("tick", {"rect": rect, "phase": phase, "hidden": self.hidden, "routes_on": routes_on,
                           "has": bool(payload), "fresh": _age_ok(payload) if payload else None,
                           "chip": chip}, flush=True)
        draw_routes = (
            routes_on
            and not self.hidden
            and bool(payload.get("available"))
            and _age_ok(payload)
        )
        if not draw_routes and chip is None:
            self.anim_active = False
            self.last_key = None
            self.withdraw()
            self.root.after(500, self.tick)
            return

        if (x, y, w, h) != self.last_rect:
            self.root.geometry(f"{w}x{h}+{x}+{y}")
            self.canvas.configure(width=w, height=h)
            self.last_rect = (x, y, w, h)
            self.last_key = None

        key = (
            draw_routes,
            _content_key(payload),
            chip[0] if chip else "",
            w,
            h,
        )
        new_anim_key = _route_state_key(payload)
        same_routes = bool(draw_routes and self.anim_active and self.last_anim_key == new_anim_key)
        if key != self.last_key:
            self.last_key = key
            self.canvas.delete("all")
            self.routes = _route_paths(payload, w, h) if draw_routes else []
            if same_routes:
                # 只是投影微调 / chip 变化：保留当前进度，不从红门重划。
                if draw_routes:
                    self.draw_static(payload, w, h)
                    self.draw_routes_at(max(0.0, self.last_progress))
            else:
                self.anim_start = time.monotonic()
                self.last_progress = -1.0
                self.anim_active = bool(draw_routes and self.routes)
                if draw_routes:
                    self.draw_static(payload, w, h)
                    self.draw_routes_at(0.0)
            self.last_anim_key = new_anim_key
            if chip:
                self.draw_chip(chip[0], chip[1], w, h)
            if DEBUG:
                print("draw", {"draw_routes": draw_routes, "chip": bool(chip),
                               "same_routes": same_routes, "items": len(self.canvas.find_all())}, flush=True)
        self.root.deiconify()
        self.root.lift()
        if DEBUG:
            try:
                (BUS / "route-overlay-debug.json").write_text(json.dumps({
                    "at": time.strftime("%Y-%m-%dT%H:%M:%S"),
                    "rect": [x, y, w, h],
                    "phase": phase,
                    "hidden": self.hidden,
                    "draw_routes": draw_routes,
                    "chip": chip[0] if chip else None,
                    "items": len(self.canvas.find_all()),
                    "routes_at": payload.get("at"),
                }, ensure_ascii=False), encoding="utf-8")
            except Exception:
                pass
        self.root.after(500, self.tick)

    def withdraw(self):
        self.root.withdraw()

    def draw_static(self, payload: dict, w: int, h: int):
        self.canvas.delete("tag")
        tag = _tag_rect(payload, w, h)
        if not tag:
            return
        x0, y0, wk, hk, k, title, sub, tpx, spx, sy = tag
        self.canvas.create_rectangle(x0, y0, x0 + wk, y0 + hk, fill="#101215", outline="#4e5aff",
                                     width=1, stipple="gray75", tags="tag")
        self.canvas.create_text(x0 + 10 * k + 1, y0 + 7, anchor="nw", text=title,
                                fill="#101215", font=("Microsoft YaHei", max(10, round(tpx * 0.9)), "bold"),
                                tags="tag")
        self.canvas.create_text(x0 + 10 * k, y0 + 6, anchor="nw", text=title,
                                fill="#f2f4f6", font=("Microsoft YaHei", max(10, round(tpx * 0.9)), "bold"),
                                tags="tag")
        self.canvas.create_text(x0 + 10 * k + 1, y0 + sy + 1, anchor="nw", text=sub or "没有出怪",
                                fill="#101215", font=("Microsoft YaHei", max(9, round(spx))),
                                tags="tag")
        self.canvas.create_text(x0 + 10 * k, y0 + sy, anchor="nw", text=sub or "没有出怪",
                                fill="#aeb6c0", font=("Microsoft YaHei", max(9, round(spx))),
                                tags="tag")

    def draw_routes_at(self, progress: float):
        """按进度画折线：0=红门刚出发，1=到蓝门。只动 route 层，不碰 tag/chip。"""
        self.canvas.delete("route")
        if progress <= 0:
            return
        scale = max(1.0, min(1.6, (self.last_rect[3] if self.last_rect else 720) / 1080.0))
        for route in self.routes:
            color = route["color"]
            fill = COLORS.get(color, COLORS["walk"])
            width = _line_width(color, route["count"], scale)
            total = sum(_path_len(p) for p in route["paths"])
            budget = total * min(1.0, progress)
            if budget <= 0:
                continue
            for pts in route["paths"]:
                if budget <= 0:
                    break
                plen = _path_len(pts)
                if plen <= 0:
                    continue
                draw_pts = pts if budget >= plen else _cut_path(pts, budget)
                for a, b in zip(draw_pts, draw_pts[1:]):
                    self.canvas.create_line(a[0], a[1], b[0], b[1], fill=fill, width=width,
                                            dash=(4, 3) if color.startswith("fly") else None,
                                            capstyle="round", tags="route")
                budget -= plen
            if route["paths"]:
                p = route["paths"][0][0]
                label = route.get("label")
                if label:
                    size = max(10, int(12 * scale))
                    font = tkfont.Font(family="Microsoft YaHei", size=size)
                    tw = font.measure(label)
                    lx = min(p[0] + 6, max(4, (self.last_rect[2] if self.last_rect else 1280) - 8 - tw))
                    ly = p[1] + 6 + route.get("slot", 0) * (size + 3)
                    self.canvas.create_text(lx + 1, ly + 1, anchor="nw", text=label, fill="#101215",
                                            font=font, tags="route")
                    self.canvas.create_text(lx, ly, anchor="nw", text=label, fill=fill,
                                            font=font, tags="route")
                elif route["count"]:
                    self.canvas.create_text(p[0] + 6, p[1] - 8, text=str(route["count"]), fill=fill,
                                            font=("Microsoft YaHei", 10), tags="route")
        self.canvas.tag_raise("tag")

    def _anim_loop(self):
        """2 秒划完，停 3 秒，再从头划。只重画 route 层。"""
        if self.anim_active and self.routes:
            elapsed = time.monotonic() - self.anim_start
            if elapsed >= 5.0:
                self.anim_start = time.monotonic()
                elapsed = 0.0
            progress = 1.0 if elapsed >= 2.0 else elapsed / 2.0
            if progress != self.last_progress:
                self.last_progress = progress
                self.draw_routes_at(progress)
        self.root.after(40, self._anim_loop)

    def draw_chip(self, text: str, tone: str, w: int, h: int):
        fg, bg, outline = CHIP_TONES.get(tone, CHIP_TONES["muted"])
        k = max(0.55, min(1.4, w / 1920.0))
        size = max(9, int(12 * k))
        font = tkfont.Font(family="Microsoft YaHei", size=size)
        tw, th = font.measure(text), font.metrics("linespace")
        max_w = max(80, w - 20)
        if tw + 20 > max_w:
            size = max(8, int(size * (max_w - 20) / max(tw, 1)))
            font = tkfont.Font(family="Microsoft YaHei", size=size)
            tw, th = font.measure(text), font.metrics("linespace")
        x0, y0 = 10, 10
        x1, y1 = min(w - 6, x0 + tw + 20), min(h - 6, y0 + th + 12)
        self.canvas.create_rectangle(x0, y0, x1, y1, fill=bg, outline=outline, width=1, tags="chip")
        self.canvas.create_text(x0 + 10, y0 + 6, anchor="nw", text=text, fill=fg, font=font, tags="chip")

    def check_hotkey(self):
        alt = user32.GetAsyncKeyState(0x12)
        r = user32.GetAsyncKeyState(0x52)
        held = bool((alt & 0x8000) and (r & 0x8000))
        # 低字节 bit0 = “上次查询后按下过”。500ms 轮询很容易错过 100ms 的按键，
        # 用这个标志兜住“按下又松开”的情况。
        since = bool((alt & 0x0001) and (r & 0x0001))
        if since or (held and not self.key_down):
            self.hidden = not self.hidden
            self.last_key = None
        self.key_down = held


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--preview")
    ap.add_argument("--out")
    ap.add_argument("--routes")
    ap.add_argument("--status")
    ap.add_argument("--fly-mode", choices=["all", "main", "off"])
    ap.add_argument("--watch", action="store_true")
    args = ap.parse_args()
    if args.preview:
        preview(args.preview, args.out, args.routes, args.status, args.fly_mode)
        return
    if args.watch:
        if not _acquire_single():
            print("已经有路线覆盖层在跑，跳过", flush=True)
            return
        overlay = Overlay()
        overlay.root.after(500, overlay.tick)
        overlay.root.mainloop()
        return
    ap.print_help()


if __name__ == "__main__":
    main()
