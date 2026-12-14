# -*- coding: utf-8 -*-
"""HUD 生命值与回合牌：移植自 高效雅雅 1.3.6 的 CollectionHudReader.cs（Apache-2.0，见 ../NOTICE）。

只读画面，不向游戏发任何输入。坐标以 1280×720 录屏为基准，按 min(w/1280, h/720) 缩放。
"""

from __future__ import annotations

import json
import re
from pathlib import Path

import cv2
import numpy as np

BUS = Path(__file__).resolve().parent.parent / "bus"
_ENGINE = None

HEALTH_REGION = (748, 16, 58, 28)
ROUND_REGION = (465, 12, 91, 34)
_LAST_HEALTH_THUMB = None
_LAST_HEALTH_VALUE = None


def _engine():
    global _ENGINE
    if _ENGINE is None:
        from shared_ocr import get_engine

        _ENGINE = get_engine()
    return _ENGINE


def _region(width: int, height: int, x: int, y: int, w: int, h: int):
    s = min(width / 1280.0, height / 720.0)
    return (
        int((width - 1280 * s) / 2 + x * s),
        int(y * s),
        max(1, int(w * s)),
        max(1, int(h * s)),
    )


def _read_number(bgr: np.ndarray, limit: int = 999) -> int | None:
    if bgr is None or bgr.size == 0:
        return None
    gray = cv2.cvtColor(bgr, cv2.COLOR_BGR2GRAY)
    gray = cv2.normalize(gray, None, 0, 255, cv2.NORM_MINMAX)
    gray = cv2.resize(gray, None, fx=3, fy=3, interpolation=cv2.INTER_CUBIC)
    rgb = cv2.cvtColor(gray, cv2.COLOR_GRAY2BGR)
    res, _ = _engine()(rgb, use_det=False, use_cls=False, use_rec=True)
    if not res:
        return None
    text = "".join(str(line[0]) for line in res)
    text = re.sub(r"[^0-9]", "", text)
    if not text:
        return None
    n = int(text)
    return n if 0 <= n <= limit else None


def read_health(img_bgr: np.ndarray, dimmed: bool = False) -> int | None:
    """读回合牌右侧的生命塔数字；找不到塔或读不出返回 None。"""
    global _LAST_HEALTH_THUMB, _LAST_HEALTH_VALUE
    h, w = img_bgr.shape[:2]
    x, y, rw, rh = _region(w, h, *HEALTH_REGION)
    strip = img_bgr[y : y + rh, x : x + rw]
    if strip.size == 0:
        return None
    hsv = cv2.cvtColor(strip, cv2.COLOR_BGR2HSV)
    green = cv2.inRange(hsv, (80, 125, 125 if not dimmed else 22), (103, 255, 255))
    # 活窗口的休整页是冰蓝白塔，不是绿塔；补一条高亮掩膜，两个主题共用。
    bright = cv2.inRange(cv2.cvtColor(strip, cv2.COLOR_BGR2GRAY), 90 if dimmed else 165, 255)
    mask = cv2.bitwise_or(green, bright)
    s = rh / 28.0
    kernel = cv2.getStructuringElement(cv2.MORPH_RECT, (3, max(3, int(np.ceil(7 * s)))))
    mask = cv2.morphologyEx(mask, cv2.MORPH_CLOSE, kernel)
    contours, _ = cv2.findContours(mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    towers = []
    for c in contours:
        bx, by, bw, bh = cv2.boundingRect(c)
        if 5 * s <= bw <= 17 * s and 10 * s <= bh <= 23 * s:
            towers.append((bh, bx, by, bw, bh))
    if not towers:
        return None
    towers.sort(reverse=True)
    _, bx, by, bw, bh = towers[0]
    dx = bx + bw
    dy = max(0, by - int(2 * s))
    dw = int(38 * s)
    dh = int(24 * s)
    # 数字可能超出 58s 的生命小裁切，必须回到整帧按绝对坐标裁。
    ax = x + dx
    ay = y + dy
    digits = img_bgr[ay : ay + dh, ax : ax + dw]
    if digits.size == 0:
        return None
    thumb = cv2.resize(cv2.cvtColor(digits, cv2.COLOR_BGR2GRAY), (32, 16), interpolation=cv2.INTER_AREA)
    if _LAST_HEALTH_THUMB is not None and _LAST_HEALTH_VALUE is not None and not dimmed:
        if float(np.abs(thumb.astype(np.int16) - _LAST_HEALTH_THUMB.astype(np.int16)).mean()) < 2.0:
            return _LAST_HEALTH_VALUE
    value = _read_number(digits, 999)
    if value is not None:
        if not dimmed:
            _LAST_HEALTH_THUMB = thumb.copy()
            _LAST_HEALTH_VALUE = value
        return value
    # 有些主题数字在塔右侧偏下，退一步放宽裁切再试。
    value = _read_number(img_bgr[max(0, ay - int(4 * s)) : ay + bh + int(8 * s), ax : ax + dw], 999)
    if value is not None and not dimmed:
        _LAST_HEALTH_THUMB = thumb.copy()
        _LAST_HEALTH_VALUE = value
    return value


def read_round_badge(img_bgr: np.ndarray) -> int | None:
    """读顶栏回合牌数字（浅色牌面 + 深色数字）。经济模块已读回合时可不跑。"""
    h, w = img_bgr.shape[:2]
    x, y, rw, rh = _region(w, h, *ROUND_REGION)
    strip = img_bgr[y : y + rh, x : x + rw]
    if strip.size == 0:
        return None
    gray = cv2.cvtColor(strip, cv2.COLOR_BGR2GRAY)
    mask = cv2.inRange(gray, 140, 255)
    contours, _ = cv2.findContours(mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    s = rw / 91.0
    boxes = []
    for c in contours:
        bx, by, bw, bh = cv2.boundingRect(c)
        if 20 * s <= bw <= 39 * s and 13 * s <= bh <= 25 * s:
            boxes.append((bw * bh, bx, by, bw, bh))
    if not boxes:
        return None
    boxes.sort(reverse=True)
    _, bx, by, bw, bh = boxes[0]
    return _read_number(strip[by : by + bh, bx : bx + bw], 20)


def read_vitals(img_bgr: np.ndarray) -> dict:
    return {
        "at": None,
        "source": "vitals_reader",
        "health": read_health(img_bgr),
        "roundBadge": read_round_badge(img_bgr),
    }


def publish(data: dict) -> None:
    BUS.mkdir(parents=True, exist_ok=True)
    tmp = BUS / "vitals.json.tmp"
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(BUS / "vitals.json")


def _main() -> None:
    import argparse
    import time

    parser = argparse.ArgumentParser()
    parser.add_argument("file", nargs="?")
    args = parser.parse_args()
    if not args.file:
        parser.error("需要图片路径")
    img = cv2.imdecode(np.fromfile(args.file, dtype=np.uint8), cv2.IMREAD_COLOR)
    if img is None:
        raise SystemExit(f"读不到图片：{args.file}")
    t0 = time.time()
    out = read_vitals(img)
    out["at"] = time.strftime("%Y-%m-%dT%H:%M:%S")
    out["ms"] = round((time.time() - t0) * 1000, 1)
    print(json.dumps(out, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    _main()
