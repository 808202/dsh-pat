# -*- coding: utf-8 -*-
"""盟约顶栏读数：移植自 高效雅雅 1.3.6 的 CovenantBarReader.cs（Apache-2.0，见 ../NOTICE）。

外圈蓝边定位每一格，名字 OCR，档位按罗马竖线计数，层数按 24×32 字形模板比对。
不依赖 MaaFramework，OCR 用本地 RapidOCR。

用法：
    python covenant_reader.py --file <截图> [--json]
"""

from __future__ import annotations

import argparse
import json
from dataclasses import dataclass, asdict
from pathlib import Path

import cv2
import numpy as np

DATA = Path(__file__).resolve().parent / "data"


@dataclass
class CovenantItem:
    id: str
    name: str
    level: int | None
    layers: int | None

    def as_dict(self):
        return asdict(self)


@dataclass
class CovenantResult:
    skipped: bool
    items: list[CovenantItem]
    notice: str = ""
    scale: float = 0.0

    def as_dict(self):
        return {
            "skipped": self.skipped,
            "items": [i.as_dict() for i in self.items],
            "notice": self.notice,
            "scale": round(self.scale, 4),
        }


_ENGINE = None
_DIGITS = None
_NAMES = None


def _engine():
    global _ENGINE
    if _ENGINE is None:
        from shared_ocr import get_engine

        _ENGINE = get_engine()
    return _ENGINE


def _digits():
    global _DIGITS
    if _DIGITS is None:
        raw = json.loads((DATA / "covenant_bar_digits.json").read_text(encoding="utf-8"))
        _DIGITS = [(int(d["digit"]), d["pixels"]) for d in raw]
    return _DIGITS


def _names():
    global _NAMES
    if _NAMES is None:
        ids = json.loads((DATA / "covenant_ids.json").read_text(encoding="utf-8"))
        _NAMES = {name: cid for name, cid in ids.items()}
    return _NAMES


def _blue(img: np.ndarray) -> np.ndarray:
    b = img[:, :, 0].astype(np.int16)
    g = img[:, :, 1].astype(np.int16)
    r = img[:, :, 2].astype(np.int16)
    return (b > 100) & (b > r * 1.4) & (b > g * 1.05)


def _ring_mask(img: np.ndarray) -> np.ndarray:
    """蓝边圈与休整页的白边圈都算。

    雅雅的样本是蓝圈；活窗口休整页外圈是白/灰的，蓝阈值一个点都过不了，
    所以额外并上一圈低饱和高亮像素。
    """
    lo = img.min(axis=2).astype(np.int16)
    hi = img.max(axis=2).astype(np.int16)
    white = (lo >= 150) & ((hi - lo) < 50)
    return _blue(img) | white


def _runs(positions: list[int], gap: int) -> list[list[int]]:
    runs: list[list[int]] = []
    for x in positions:
        if not runs or x - runs[-1][-1] > gap:
            runs.append([])
        runs[-1].append(x)
    return runs


def _bar_scale(img: np.ndarray, shop_scale: float) -> float:
    h, w = img.shape[:2]
    unit = h / 1080.0
    best = 0.0
    result = unit * shop_scale
    blue = _blue(img)
    angles = [((174 + i * 8) * np.pi / 180) for i in range(10)]
    angles = [(np.cos(a), np.sin(a)) for a in angles]
    scales: list[float] = []
    for s in [1.0, 100 / 90.0, shop_scale] + [(90 + 2 * i) / 90.0 for i in range(1, 5)]:
        if s not in scales:
            scales.append(s)
    for scale in scales:
        s = unit * scale
        y = int(round(119 * s))
        if y < 0 or y >= h:
            continue
        half = min(w // 2 - int(np.ceil(42 * s)), int(380 * s))
        step = max(1, int(s))
        for x in range(w // 2 - half, w // 2 + half + 1, step):
            def at(dx: float, dy: float):
                xx = x + int(round(dx))
                yy = y + int(round(dy))
                return 0 <= xx < w and 0 <= yy < h and bool(blue[yy, xx])

            if not at(-32 * s, 0):
                continue
            hits = 0
            for ax, ay in angles:
                if at(39 * s * ax, 39 * s * ay) or not at(32 * s * ax, 32 * s * ay):
                    continue
                hits += 1 + (1 if at(31 * s * ax, 31 * s * ay) else 0) + (
                    1 if at(34 * s * ax, 34 * s * ay) else 0
                )
            if hits == 30:
                return s
            if hits >= 24 and hits > best:
                best = hits
                result = s
    return result


def _read_text(bar: np.ndarray, x: int, y: int, w: int, h: int) -> str:
    crop = bar[y : y + h, x : x + w]
    if crop.size == 0:
        return ""
    big = cv2.resize(crop, (crop.shape[1] * 3, crop.shape[0] * 3), interpolation=cv2.INTER_NEAREST)
    engine = _engine()
    try:
        res = engine(big, use_det=False, use_cls=False, use_rec=True)
    except TypeError:
        res = engine(big)
    if isinstance(res, tuple):
        res = res[0]
    text = ""
    for line in res or []:
        if isinstance(line, (list, tuple)):
            if len(line) >= 2 and isinstance(line[1], str):
                text += line[1]
            elif line and isinstance(line[0], str):
                text += line[0]
        elif isinstance(line, str):
            text += line
    return text.replace(" ", "")


def _white(bar: np.ndarray, x: int, y: int, w: int, h: int) -> np.ndarray:
    crop = bar[y : y + h, x : x + w]
    lo = crop.min(axis=2)
    hi = crop.max(axis=2)
    return (lo >= 145) & ((hi - lo) < 80)


def _components(mask: np.ndarray, min_height: int = 8) -> list[tuple[int, int, int, int]]:
    n, labels, stats, _ = cv2.connectedComponentsWithStats(mask.astype(np.uint8), 8)
    boxes = []
    for i in range(1, n):
        x, y, w, h, area = stats[i]
        if h >= min_height and area >= 15 and 4 <= w <= 17:
            boxes.append((int(x), int(y), int(w), int(h)))
        elif h >= min_height and area >= 15 and 18 <= w <= 34:
            # 两位层数（如 38）在最近邻缩放下可能粘成一个连通域，按列空隙劈开。
            x, y, w, h = int(x), int(y), int(w), int(h)
            part = mask[y : y + h, x : x + w]
            col = part.sum(axis=0)
            lo, hi = max(4, w // 3), min(w - 4, 2 * w // 3)
            cut = lo + int(np.argmin(col[lo:hi])) if hi > lo else w // 2
            left, right = cut, w - cut
            if 4 <= left <= 17 and 4 <= right <= 17:
                boxes.append((x, y, left, h))
                boxes.append((x + cut, y, right, h))
    boxes.sort(key=lambda b: b[0])
    return boxes


def _vector(mask: np.ndarray, box: tuple[int, int, int, int]) -> str:
    x, y, w, h = box
    width = int(round(w * 24.0 / h))
    off = (32 - width) // 2
    pixels = ["0"] * 896
    for yy in range(24):
        sy = y + min(h - 1, int((yy + 0.5) * h / 24))
        for xx in range(width):
            sx = x + min(w - 1, int((xx + 0.5) * w / width))
            if mask[sy, sx]:
                pixels[(yy + 2) * 32 + xx + off] = "1"
    return "".join(pixels)


def read_bar(bar: np.ndarray) -> CovenantResult:
    columns = []
    ring = _ring_mask(bar)
    for x in range(860):
        if int(ring[22:61, x].sum()) >= 5:
            columns.append(x)
    runs = [r for r in _runs(columns, 15) if r[-1] - r[0] >= 12]
    if not runs:
        return CovenantResult(False, [])
    # 窄run是蓝圈的一小段左弧，中心在起点+34；白圈run是整圆，取中点。
    wide_ring = any(r[-1] - r[0] >= 30 for r in runs)
    centers = [
        r[0] + 34 if r[-1] - r[0] < 30 else (r[0] + r[-1]) // 2
        for r in runs
        if 51 <= (r[0] + 34 if r[-1] - r[0] < 30 else (r[0] + r[-1]) // 2) <= 768
    ]
    if not centers:
        return CovenantResult(False, [])
    notice = _read_text(bar, 335, 33, 220, 34)
    if "叠加" in notice or "禁用" in notice:
        return CovenantResult(True, [], notice=notice)

    names = _names()
    digits = _digits()
    grouped: dict[int, list[str]] = {}
    for d, p in digits:
        grouped.setdefault(d, []).append(p)

    items: list[CovenantItem] = []
    for c in centers[:8]:
        if c - 51 < 0 or c + 52 > 820:
            continue
        text = _read_text(bar, c - 51, 90, 103, 27)
        matches = [(name, cid) for name, cid in names.items() if name in text]
        if len(matches) != 1:
            tight = _read_text(bar, c - 47, 90, 95, 18)
            matches = [(name, cid) for name, cid in names.items() if name in tight]
        if len(matches) != 1:
            continue

        tier = _white(bar, c - 12, 10, 25, 18)
        lines = _runs([x for x in range(25) if int(tier[0:12, x].sum()) >= 9], 1)
        if any(len(l) > 6 for l in lines) or len(lines) > 3:
            continue
        level = None if not lines else len(lines)

        mask = _white(bar, c - 28, 64, 57, 20)
        boxes = _components(mask, min_height=12 if wide_ring else 8)
        layers = None
        rejected = False
        max_diff = 0.22 if wide_ring else 0.20
        min_margin = 0.010 if wide_ring else 0.025
        for box in boxes:
            px = _vector(mask, box)
            scores = []
            for digit, patterns in grouped.items():
                best = min(sum(a != b for a, b in zip(px, p)) / 896.0 for p in patterns)
                scores.append((best, digit))
            scores.sort()
            if scores[0][0] > max_diff or scores[1][0] - scores[0][0] < min_margin:
                rejected = True
            layers = (layers or 0) * 10 + scores[0][1]
        if rejected:
            # 白圈休整页字体和雅雅样本不同，层数偶发对不上模板；
            # 名字已确认时保留这一格，只把不确定的层数留空，别整格丢掉。
            if wide_ring:
                layers = None
            else:
                continue
        items.append(CovenantItem(matches[0][1], matches[0][0], level, layers))
    return CovenantResult(False, items, notice=notice)


def read_covenant_bar(img_bgr: np.ndarray, ui_scale: float = 1.0) -> CovenantResult:
    h, w = img_bgr.shape[:2]
    if 120 <= h <= 126 and w == 860:
        return read_bar(img_bgr)
    s = _bar_scale(img_bgr, ui_scale)
    x0 = int(round(w / 2.0 - 420 * s))
    y0 = int(round(70 * s))
    x1 = int(round(x0 + 860 * s))
    y1 = int(round(y0 + 125 * s))
    if x0 < 0 or x1 > w or y1 > h:
        return CovenantResult(False, [], scale=s)
    # 源矩形宽 860*s、高 125*s，和 C# 的 RectangleF 一致；
    # 之前按 ±420s 裁只有 840*s 宽，图标间距被压成 111，固定 108 步进会一路漂。
    crop = img_bgr[y0:y1, x0:x1]
    bar = cv2.resize(crop, (860, 125), interpolation=cv2.INTER_NEAREST)
    result = read_bar(bar)
    result.scale = s
    return result


def read_file(path: str | Path, ui_scale: float = 1.0):
    img = cv2.imread(str(path), cv2.IMREAD_COLOR)
    if img is None:
        raise SystemExit(f"读不到图片：{path}")
    return read_covenant_bar(img, ui_scale)


def publish(result: CovenantResult, target: Path | None = None):
    from datetime import datetime

    target = target or (Path(__file__).resolve().parent.parent / "bus" / "covenant.json")
    payload = {"at": datetime.now().isoformat(timespec="seconds"), "source": "covenant_reader"}
    payload.update(result.as_dict())
    target.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    return target


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--file")
    ap.add_argument("--scale", type=float, default=1.0)
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args()
    if not args.file:
        raise SystemExit("需要 --file")
    r = read_file(args.file, args.scale)
    print(json.dumps(r.as_dict(), ensure_ascii=False, indent=2))
