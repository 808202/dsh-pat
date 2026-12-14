# -*- coding: utf-8 -*-
"""敌人名单：移植自 高效雅雅 1.3.6 的 RoundEnemyReader.cs（Apache-2.0，见 ../NOTICE）。

做法与它一致：
- 用内嵌资源 EnemyPanelTitle.png（“敌人”标题+图标的灰度模板）在屏幕右上角条带里做模板匹配，
  在 90~100 档 UI 缩放之间以步长 2 逐个试，取 CCoeffNormed 最高分（阈值 0.78）来定位面板；
- 名单区 = 模板左上角 + (122*s, 50*s)，宽 409*s、高最多 700*s；
- 用绿通道做“行间增量”（下移 2*s 相减、阈值 28）找面板底框那条横贯亮线，截断名单高度；
- 把名单缩成 80×40 灰度缩略图，与上一帧平均差 < 2 就认为没变，不重复 OCR；
- 名字：整块 InRange(185~255) 取白字，OCR 后只要 左边界 < 25*s、字高 14*s~40*s 的项，
  按 y 排序、去重。

与雅雅不同：不依赖它的 MaaFramework，OCR 用本地 RapidOCR；额外提供 --dump 画定位框。
只读画面，不向游戏发任何输入。
"""

from __future__ import annotations

import json
import time
from pathlib import Path

import cv2
import numpy as np

DATA = Path(__file__).resolve().parent / "data"
TEMPLATE_PATH = DATA / "EnemyPanelTitle.png"
BUS = Path(__file__).resolve().parent.parent / "bus"

# 标题条带 / 面板区域：以屏幕水平中心为基准，1080p 坐标
STRIP = (1090, 87, 220, 105)
AREA = (1090, 80, 700, 890)
MATCH_MIN = 0.78

_TEMPLATE = None
_LAST_THUMB = None
_ENGINE = None


def _template() -> np.ndarray:
    global _TEMPLATE
    if _TEMPLATE is None:
        im = cv2.imdecode(np.fromfile(str(TEMPLATE_PATH), dtype=np.uint8), cv2.IMREAD_GRAYSCALE)
        if im is None:
            raise FileNotFoundError(TEMPLATE_PATH)
        _TEMPLATE = im
    return _TEMPLATE


def _engine():
    global _ENGINE
    if _ENGINE is None:
        from shared_ocr import get_engine

        _ENGINE = get_engine()
    return _ENGINE


def _region(width: int, height: int, x: int, y: int, w: int, h: int):
    s = min(width / 1920.0, height / 1080.0)
    return (
        int(width / 2.0 + (x - 960) * s),
        int(y * s),
        int(w * s),
        int(h * s),
    )


def panel_strip(width: int, height: int):
    return _region(width, height, *STRIP)


def panel_area(width: int, height: int):
    return _region(width, height, *AREA)


def locate(gray_strip: np.ndarray, screen_scale: float):
    """在标题条带里找“敌人”标题，返回 (origin_x, origin_y, scale) 或 None。"""
    best = MATCH_MIN
    result = None
    tpl = _template()
    for setting in range(90, 101, 2):
        scale = screen_scale * setting / 90.0
        w = int(round(tpl.shape[1] * scale))
        h = int(round(tpl.shape[0] * scale))
        if w < 1 or h < 1 or w > gray_strip.shape[1] or h > gray_strip.shape[0]:
            continue
        resized = cv2.resize(tpl, (w, h), interpolation=cv2.INTER_LINEAR)
        scores = cv2.matchTemplate(gray_strip, resized, cv2.TM_CCOEFF_NORMED)
        _, score, _, loc = cv2.minMaxLoc(scores)
        if score <= best:
            continue
        best = score
        result = (int(loc[0]), int(loc[1]), scale)
    return result


def panel_visible(img_bgr: np.ndarray) -> bool:
    h, w = img_bgr.shape[:2]
    sx, sy, sw, sh = panel_strip(w, h)
    if sw <= 0 or sh <= 0:
        return False
    strip = img_bgr[sy : sy + sh, sx : sx + sw]
    gray = cv2.cvtColor(strip, cv2.COLOR_BGR2GRAY)
    return locate(gray, min(w / 1920.0, h / 1080.0)) is not None


def _ocr_mask(mask: np.ndarray):
    engine = _engine()
    res, _ = engine(np.stack([mask] * 3, axis=-1))
    return res or []


def reset():
    global _LAST_THUMB
    _LAST_THUMB = None


def read_enemies(img_bgr: np.ndarray, detect_change: bool = True) -> dict:
    """读一帧里的敌人面板。

    返回 {"visible": bool, "changed": bool, "names": [...]}；
    visible=False 表示没找到“敌人”标题；changed=False 表示名单没变（names 为空）。
    """
    global _LAST_THUMB
    h, w = img_bgr.shape[:2]
    s_screen = min(w / 1920.0, h / 1080.0)
    sx, sy, sw, sh = panel_strip(w, h)
    if sw <= 0 or sh <= 0:
        return {"visible": False, "changed": False, "names": []}

    strip = img_bgr[sy : sy + sh, sx : sx + sw]
    gray = cv2.cvtColor(strip, cv2.COLOR_BGR2GRAY)
    title = locate(gray, s_screen)
    if title is None:
        reset()
        return {"visible": False, "changed": False, "names": []}

    ox, oy, s = title
    left = sx + ox + int(122 * s)
    top = sy + oy + int(50 * s)
    width = min(int(409 * s), w - left)
    height = min(int(700 * s), h - top)
    if width <= 4 or height <= 4:
        return {"visible": True, "changed": False, "names": []}

    area = img_bgr[top : top + height, left : left + width]
    green = area[:, :, 1]

    # 面板底框：横贯面板的细亮线，用行间增量找，避免半透明面板内的亮背景提前截断
    gap = max(1, int(round(2 * s)))
    upper = green[: height - gap, :].astype(np.int16)
    lower = green[gap:, :].astype(np.int16)
    diff = np.clip(lower - upper, 0, 255).astype(np.uint8)
    edge = (diff > 28).astype(np.uint8) * 255
    rows = edge.mean(axis=1)
    for y in range(int(5 * s), len(rows)):
        if rows[y] > 255 * 0.83:
            height = y + gap
            break

    list_bgr = area[:height, :width]
    list_green = green[:height, :width]
    if list_green.shape[0] < 2 or list_green.shape[1] < 2:
        return {"visible": True, "changed": False, "names": []}

    thumb = cv2.resize(list_green, (80, 40), interpolation=cv2.INTER_AREA)
    changed = True
    if detect_change and _LAST_THUMB is not None:
        changed = float(np.abs(thumb.astype(np.int16) - _LAST_THUMB.astype(np.int16)).mean()) >= 2.0
    if not changed:
        return {"visible": True, "changed": False, "names": []}

    _LAST_THUMB = thumb.copy()

    names_mask = cv2.inRange(list_bgr, (185, 185, 185), (255, 255, 255))
    texts = _ocr_mask(names_mask)
    out = []
    seen = set()
    items = []
    for box, text, _score in texts:
        xs = [p[0] for p in box]
        ys = [p[1] for p in box]
        bh = max(ys) - min(ys)
        if min(xs) >= 25 * s or bh < 14 * s or bh > 40 * s:
            continue
        items.append((min(ys), str(text).strip()))
    for _, text in sorted(items, key=lambda t: t[0]):
        if text and text not in seen:
            seen.add(text)
            out.append(text)

    return {"visible": True, "changed": changed, "names": out}


def read_enemies_file(path: str | Path) -> dict:
    img = cv2.imdecode(np.fromfile(str(path), dtype=np.uint8), cv2.IMREAD_COLOR)
    if img is None:
        raise FileNotFoundError(path)
    return read_enemies(img, detect_change=False)


def publish(result: dict, out_path: str | Path, source: str = "", round_no: int | None = None) -> dict:
    payload = {
        "at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "source": source,
        "round": round_no,
        "visible": bool(result.get("visible")),
        "count": len(result.get("names") or []),
        "enemies": [{"name": n, "source": "read"} for n in (result.get("names") or [])],
    }
    Path(out_path).write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    return payload


if __name__ == "__main__":
    import sys

    if not sys.argv[1:]:
        print("用法: python enemy_reader.py <截图> [输出json] [--dump 输出图]")
        raise SystemExit(2)
    src = sys.argv[1]
    out = sys.argv[2] if len(sys.argv) > 2 and not sys.argv[2].startswith("--") else str(BUS / "enemy.json")
    res = read_enemies_file(src)
    print(json.dumps(res, ensure_ascii=False, indent=2))
    print(json.dumps(publish(res, out, source=Path(src).name), ensure_ascii=False, indent=2))
