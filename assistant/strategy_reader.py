# -*- coding: utf-8 -*-
"""策略头像与策略页读数：移植自 高效雅雅 1.3.6 的 MatchStrategyReader.cs（Apache-2.0，见 ../NOTICE）。

头像做 32×32 圆内灰度相关；策略格按 UI90/UI100 两套网格取相关最好的一个。
"""

from __future__ import annotations

import json
from pathlib import Path

import cv2
import numpy as np

DATA = Path(__file__).resolve().parent / "data"
_ENGINE = None
_PORTRAITS = None


def _engine():
    global _ENGINE
    if _ENGINE is None:
        from shared_ocr import get_engine

        _ENGINE = get_engine()
    return _ENGINE


def _norm(values: np.ndarray) -> np.ndarray:
    values = values.astype(np.float32).ravel()
    values = values - values.mean()
    length = float(np.linalg.norm(values))
    return values / length if length else values


def _portraits():
    global _PORTRAITS
    if _PORTRAITS is None:
        raw = json.loads((DATA / "strategy_portraits.json").read_text(encoding="utf-8"))
        _PORTRAITS = {k: _norm(np.array(v, dtype=np.float32)) for k, v in raw.items()}
    return _PORTRAITS


def _names():
    raw = json.loads((DATA / "strategies.json").read_text(encoding="utf-8"))
    return {s["id"]: s["name"] for s in raw["strategies"]}


def _ocr(img: np.ndarray, x: int, y: int, w: int, h: int, s: float):
    x0, y0 = int(x * s), int(y * s)
    crop = img[max(0, y0):int((y + h) * s), max(0, x0):int((x + w) * s)]
    if crop.size == 0:
        return []
    res, _ = _engine()(crop)
    out = []
    for line in res or []:
        if isinstance(line, (list, tuple)) and len(line) >= 3:
            out.append((line[1], line[0]))
    return out


def _text(lines) -> str:
    return "".join(str(t).replace(" ", "") for t, _ in lines)


def _circle_sample(img: np.ndarray, cx: float, cy: float, r: float) -> np.ndarray | None:
    x0, y0 = int(round(cx - r)), int(round(cy - r))
    x1, y1 = int(round(cx + r)), int(round(cy + r))
    if x0 < 0 or y0 < 0 or x1 > img.shape[1] or y1 > img.shape[0]:
        return None
    crop = img[y0:y1, x0:x1]
    small = cv2.resize(crop, (32, 32), interpolation=cv2.INTER_CUBIC)
    gray = cv2.cvtColor(small, cv2.COLOR_BGR2GRAY).astype(np.float32)
    yy, xx = np.mgrid[0:32, 0:32]
    mask = (xx - 15.5) ** 2 + (yy - 15.5) ** 2 < 144
    return _norm(gray[mask])


def _portrait_at(img, cx, cy, r, grid=False, expected=None):
    sample = _circle_sample(img, cx, cy, r)
    if sample is None:
        return None, 0.0, 0.0
    scores = sorted(((float(np.dot(v, sample)), k) for k, v in _portraits().items()), reverse=True)
    top = scores[0]
    margin = scores[0][0] - scores[1][0]
    matched = top[0] >= (0.68 if grid else 0.65) and margin >= (0.10 if grid else 0.15)
    if grid and top[1] == expected and top[0] >= 0.58 and margin >= 0.15:
        matched = True
    return (top[1] if matched else None), top[0], margin


def read_portrait(img: np.ndarray, ui_scale: float = 1.0):
    h, w = img.shape[:2]
    base = min(w / 1920.0, h / 1080.0)
    best = (None, 0.0, 0.0)
    for k in dict.fromkeys((ui_scale, 1.0, 100 / 90)):
        s = base * k
        cx, cy, r = w - 68 * s, 315 * s, 56 * s
        cand = _portrait_at(img, cx, cy, r)
        if (cand[0] is not None, cand[1]) > (best[0] is not None, best[1]):
            best = cand
    return {"id": best[0], "score": round(best[1], 3), "margin": round(best[2], 3)}


def _visible_options(img, width, height, expanded, order, names):
    scale = min(width / 1920.0, height / 1080.0)
    best = []
    most = -1
    for zoom, columns in ((1.0, 5), (100 / 90, 4)):
        s = scale * zoom
        slots = []
        for row in range(5):
            for col in range(columns):
                x = (width - 1920 * scale) / 2 + ((610 if expanded else 966) + 189 * col) * s
                y = (height - 1080 * scale) / 2 + (332 + 189 * row) * s
                if y - 58 * s >= height or x >= width:
                    continue
                expected = order[row * columns + col] if row * columns + col < len(order) else None
                cands = []
                for r in (58, 68, 76, 84):
                    if y + r * s >= height:
                        continue
                    cand = _portrait_at(img, x, y, r * s, grid=True, expected=expected)
                    if cand[0]:
                        cands.append(cand)
                match = max(cands, key=lambda c: c[1]) if cands else (None, 0, 0)
                slots.append({"id": match[0], "name": names.get(match[0]) if match[0] else None,
                              "x": x / width, "y": min(y, height - 12 * s) / height})
        found = sum(1 for s in slots if s["id"])
        if found > most:
            most, best = found, slots
    if sum(1 for i, slot in enumerate(best[: len(order)]) if slot["id"] == order[i]) >= 2:
        group = _text(_ocr(img, width * 0.25, height * 0.12, width * 0.5, height * 0.12, 1.0))
        if "泛用型策略" in group:
            for i in range(min(len(order), len(best))):
                if best[i]["id"] is None:
                    best[i].update({"id": order[i], "name": names[order[i]]})
    return best


def read_options(img: np.ndarray, width: int | None = None, height: int | None = None):
    h, w = img.shape[:2]
    width, height = width or w, height or h
    s = min(width / 1920.0, height / 1080.0)
    title = _text(_ocr(img, 0, 0, width / s, 125, s))
    if "选择策略" not in title and "请选择策略" not in title:
        return None
    detail = _ocr(img, width * 0.75, height * 0.12, width * 0.25, height * 0.85, 1.0)
    expanded = "初始生命值" in _text(detail)
    names = _names()
    order = list(names.keys())
    return _visible_options(img, width, height, expanded, order, names)


def read_selection(img: np.ndarray, width: int | None = None, height: int | None = None):
    h, w = img.shape[:2]
    width, height = width or w, height or h
    s = min(width / 1920.0, height / 1080.0)
    text = _text(_ocr(img, 1100, 420, 720, 400, s))
    if "已选定策略" not in text:
        return None
    text += _text(_ocr(img, width * 0.75, height * 0.36, width * 0.25, height * 0.44, 1.0))
    matches = [cid for cid, name in _names().items() if name in text]
    return matches[0] if len(matches) == 1 else None


if __name__ == "__main__":
    import argparse

    ap = argparse.ArgumentParser()
    ap.add_argument("--file", required=True)
    ap.add_argument("--mode", choices=("auto", "portrait", "options", "selection"), default="auto")
    args = ap.parse_args()
    img = cv2.imdecode(np.fromfile(args.file, np.uint8), cv2.IMREAD_COLOR)
    if args.mode in ("auto", "portrait"):
        print("portrait", json.dumps(read_portrait(img), ensure_ascii=False))
    if args.mode in ("auto", "options"):
        print("options", json.dumps(read_options(img), ensure_ascii=False))
    if args.mode in ("auto", "selection"):
        print("selection", read_selection(img))
