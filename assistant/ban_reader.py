# -*- coding: utf-8 -*-
"""禁用头像识别：移植自 高效雅雅 1.3.6 的 BanAvatarRecognizer.cs（Apache-2.0，见 ../NOTICE）。

红色禁用角标定位头像框，等阶角标限制候选，头像小图相关性认人；盟约标题由左侧竖条 OCR 给出。
只读画面，不操作游戏。
"""

from __future__ import annotations

import json
import time
from pathlib import Path

import cv2
import numpy as np

DATA = Path(__file__).resolve().parent / "data"
_ENGINE = None
_OPERATORS = None
_TEMPLATES = None


def _engine():
    global _ENGINE
    if _ENGINE is None:
        from shared_ocr import get_engine

        _ENGINE = get_engine()
    return _ENGINE


def _operators():
    global _OPERATORS
    if _OPERATORS is None:
        raw = json.loads((DATA / "operators.json").read_text(encoding="utf-8"))["operators"]
        _OPERATORS = [o for o in raw if not o.get("obtain") and not o.get("diy")]
    return _OPERATORS


def _vector_from_128(img: np.ndarray) -> np.ndarray:
    small = cv2.resize(img, (32, 32), interpolation=cv2.INTER_LINEAR)
    values = []
    for y in range(2, 31):
        for x in range(2, 31):
            if (x >= 22 and y < 12) or (x < 12 and y >= 22):
                continue
            b, g, r = small[y, x]
            values.extend((float(r), float(g), float(b)))
    values = np.array(values, dtype=np.float32)
    values -= values.mean()
    norm = float(np.linalg.norm(values))
    return values / norm if norm else values


def _template_vector(path: Path) -> np.ndarray:
    img = cv2.imdecode(np.fromfile(str(path), np.uint8), cv2.IMREAD_COLOR)
    img = cv2.resize(img, (128, 128), interpolation=cv2.INTER_LINEAR)
    m = np.array([[0.94, 0, 64 - 0.94 * 64], [0, 0.94, 64 - 0.94 * 64]], np.float32)
    img = cv2.warpAffine(img, m, (128, 128), flags=cv2.INTER_LINEAR, borderValue=(255, 255, 255))
    return _vector_from_128(img)


def _templates():
    global _TEMPLATES
    if _TEMPLATES is None:
        out = {}
        root = DATA / "operator_avatars"
        for op in _operators():
            name = op["name"]
            paths = [root / f"{name}.png"]
            d = root / name
            if d.is_dir():
                paths += sorted(d.glob("*.png"))
            vs = [_template_vector(p) for p in paths if p.exists()]
            if vs:
                out[name] = np.stack(vs)
        _TEMPLATES = out
    return _TEMPLATES


def information_scale(img: np.ndarray, base: float | None = None) -> float:
    h, w = img.shape[:2]
    base = base or min(w / 1920.0, h / 1080.0)
    b, g, r = img[:, :, 0].astype(np.int16), img[:, :, 1].astype(np.int16), img[:, :, 2].astype(np.int16)
    gray = (r >= 50) & (r <= 80) & (np.abs(r - g) < 5) & (np.abs(r - b) < 5)
    lefts = []
    for y in range(int(145 * base), int(260 * base)):
        count = int(gray[y, int(w * .4):int(w * .5):3].sum())
        if count <= w * .1 / 3 * .85:
            continue
        run = 0
        for x in range(int(w * .15)):
            run = run + 1 if gray[y, x] else 0
            if run >= 20 * base:
                lefts.append(x - run + 1)
                break
    if not lefts:
        return 1.0
    lefts.sort()
    return float(np.clip((w / 2.0 - lefts[len(lefts) // 2]) / (852 * base), 1.0, 100 / 90))


def _portrait_vector(img: np.ndarray, box) -> np.ndarray:
    x, y, w, h = box
    crop = img[y:y + h, x:x + w]
    small = cv2.resize(crop, (32, 32), interpolation=cv2.INTER_LINEAR)
    values = []
    for yy in range(2, 31):
        for xx in range(2, 31):
            if (xx >= 22 and yy < 12) or (xx < 12 and yy >= 22):
                continue
            b, g, r = small[yy, xx]
            values.extend((float(r), float(g), float(b)))
    values = np.array(values, dtype=np.float32)
    values -= values.mean()
    norm = float(np.linalg.norm(values))
    return values / norm if norm else values


def _read_tier(img: np.ndarray, box, scale: float) -> int:
    x, y, w, h = box
    counts = [0] * 7
    y0, y1 = y + h - int(34 * scale), y + h
    x0, x1 = x, x + int(32 * scale)
    hsv = cv2.cvtColor(img[max(0, y0):y1, max(0, x0):x1], cv2.COLOR_BGR2HSV)
    if hsv.size:
        hh = hsv[:, :, 0].astype(np.float32) * 2
        ss = hsv[:, :, 1].astype(np.float32) / 255
        vv = hsv[:, :, 2].astype(np.float32) / 255
        ok = (ss >= .45) & (vv >= .3)
        tier = np.zeros_like(hh, dtype=np.int32)
        tier[(hh >= 15) & (hh < 40)] = 6
        tier[(hh >= 40) & (hh < 65)] = 5
        tier[(hh >= 175) & (hh < 200)] = 4
        tier[(hh >= 125) & (hh < 175)] = 3
        for t in (3, 4, 5, 6):
            counts[t] = int(((tier == t) & ok).sum())
    best = max(range(3, 7), key=lambda t: counts[t])
    if counts[best] > 40 * scale * scale:
        return best
    white = 0
    wcrop = img[max(0, y + h - int(24 * scale)):y + h - int(5 * scale), x + int(5 * scale):x + int(25 * scale)]
    if wcrop.size:
        white = int((wcrop.min(axis=2) > 200).sum())
    return 2 if white > 35 * scale * scale else 1


def _locate(img: np.ndarray, scale: float, offset_x: float, base: float):
    h, w = img.shape[:2]
    left = max(0, int(offset_x + 320 * scale))
    right = min(w, int(offset_x + 1295 * scale))
    top = int(155 * scale)
    bottom = int(h - 95 * base)
    b, g, r = img[:, :, 0].astype(np.int16), img[:, :, 1].astype(np.int16), img[:, :, 2].astype(np.int16)
    red = (r > 70) & (r > g * 1.45) & (r > b * 1.25)
    red[:top, :] = False
    red[bottom:, :] = False
    red[:, :left] = False
    red[:, right:] = False
    n, labels, stats, _ = cv2.connectedComponentsWithStats(red.astype(np.uint8), 4)
    boxes = []
    for i in range(1, n):
        x, y, bw, bh, area = stats[i]
        if area < 180 * scale * scale or not (25 * scale <= bw <= 48 * scale) or not (25 * scale <= bh <= 48 * scale):
            continue
        edge = max(1, int(6 * scale))
        top_edge = max(int(red[yy, x:x + bw].sum()) for yy in range(y, y + edge))
        right_edge = max(int(red[y:y + bh, xx].sum()) for xx in range(x + bw - edge, x + bw))
        if top_edge < bw * .65 or right_edge < bh * .65:
            continue
        size = int(round(117 * scale))
        bx = x + bw - size
        box = (int(bx), int(y), size, size)
        if box[0] >= left and box[1] > top and box[1] + size <= bottom:
            boxes.append(box)
    if not boxes:
        return []
    first_row = min(b[1] for b in boxes)
    return sorted(boxes, key=lambda b: (round((b[1] - first_row) / (172 * scale)), b[0]))


def _ocr_titles(img: np.ndarray, x: int, y: int, w: int, h: int):
    crop = img[max(0, y):y + h, max(0, x):x + w]
    if crop.size == 0:
        return []
    res, _ = _engine()(crop)
    out = []
    for line in res or []:
        if isinstance(line, (list, tuple)) and len(line) >= 3:
            ys = [p[1] for p in line[0]]
            out.append((str(line[1]), min(ys) + y))
    return out


def recognize(img: np.ndarray):
    h, w = img.shape[:2]
    t0 = time.time()
    base = min(w / 1920.0, h / 1080.0)
    k = information_scale(img, base)
    scale = base * k
    offset_x = w / 2.0 * (1 - k)
    boxes = _locate(img, scale, offset_x, base)
    locate_ms = (time.time() - t0) * 1000

    t1 = time.time()
    titles = []
    if boxes:
        top = min(b[1] for b in boxes)
        titles = _ocr_titles(img, max(0, int(offset_x + 150 * scale)), top, int(135 * scale),
                             int(h - 95 * base) - top)
    ocr_ms = (time.time() - t1) * 1000

    t2 = time.time()
    ops = _operators()
    templates = _templates()
    covenant_names = sorted({c for o in ops for c in (o.get("coreCovenants") or []) + (o.get("additionalCovenants") or [])},
                            key=len, reverse=True)
    labels = []
    for text, ty in titles:
        name = next((n for n in covenant_names if n in text), None)
        if name:
            labels.append((name, ty))
    matches = []
    for box in boxes:
        group = None
        for name, ty in sorted(labels, key=lambda l: -l[1]):
            if ty - 130 * scale <= box[1]:
                group = name
                break
        vec = _portrait_vector(img, box)
        tier = _read_tier(img, box, scale)
        cands = [o["name"] for o in ops if o["tier"] == tier and
                 (group is None or group in (o.get("coreCovenants") or []) or group in (o.get("additionalCovenants") or []))]
        scores = []
        for name in cands:
            t = templates.get(name)
            if t is not None:
                scores.append((float(np.max(t @ vec)), name))
        scores.sort(reverse=True)
        score = scores[0][0] if scores else 0.0
        margin = score if len(scores) < 2 else score - scores[1][0]
        threshold = .50 if len(scores) == 1 else .58
        matched = scores[0][1] if scores and score >= threshold and margin >= .08 else None
        slot = None
        if group is not None:
            slot = round((box[1] - next(ty for n, ty in labels if n == group) + 120 * scale) / (172 * scale)) * 7 + \
                   round((box[0] - offset_x - 332 * scale) / (136.5 * scale))
        matches.append({"box": box, "name": matched, "covenant": group,
                        "candidate": scores[0][1] if scores else "", "score": round(score, 3),
                        "margin": round(margin, 3), "tier": tier, "slotIndex": slot})
    for group in {m["covenant"] for m in matches}:
        gl = [m for m in matches if m["covenant"] == group]
        last = gl[-1]
        column = round((last["box"][0] - offset_x - 332 * scale) / (136.5 * scale))
        next_y = last["box"][1] + (172 * scale if column == 6 else 0)
        if next_y > 155 * scale and next_y + last["box"][3] <= h - 95 * base:
            last["endsGroup"] = True
    compare_ms = (time.time() - t2) * 1000
    names = list(dict.fromkeys(m["name"] for m in matches if m["name"]))
    return {"slots": matches, "names": names, "width": w, "height": h,
            "k": round(k, 5), "locateMs": round(locate_ms, 1), "ocrMs": round(ocr_ms, 1),
            "compareMs": round(compare_ms, 1), "isScrolledList": any(m["box"][1] < h * .43 for m in matches)}


if __name__ == "__main__":
    import argparse

    ap = argparse.ArgumentParser()
    ap.add_argument("--file", required=True)
    ap.add_argument("--slots", action="store_true")
    args = ap.parse_args()
    img = cv2.imdecode(np.fromfile(args.file, np.uint8), cv2.IMREAD_COLOR)
    r = recognize(img)
    print(json.dumps({k: r[k] for k in ("names", "k", "locateMs", "ocrMs", "compareMs", "isScrolledList")}, ensure_ascii=False))
    if args.slots:
        for s in r["slots"]:
            print(s)
