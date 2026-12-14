# -*- coding: utf-8 -*-
"""本局禁用盟约：移植自 高效雅雅 1.3.6 的 BanIconGrid.cs / BanCovenantReader 核心思路。

按像素找图标行与列，按绿色占比判“禁用”；左侧竖条 OCR 出盟约名并绑到列。
不读干员头像（那属于另一页），也不操作游戏。
"""

from __future__ import annotations

import json
import time
from pathlib import Path

import cv2
import numpy as np

DATA = Path(__file__).resolve().parent / "data"
BANNED_THRESHOLD = .10
_ENGINE = None


def _engine():
    global _ENGINE
    if _ENGINE is None:
        from shared_ocr import get_engine

        _ENGINE = get_engine()
    return _ENGINE


def _luma(img):
    return (img[:, :, 2].astype(np.int32) * 299 + img[:, :, 1].astype(np.int32) * 587 +
            img[:, :, 0].astype(np.int32) * 114) // 1000


def _panel_bounds(img, gray_mask, top, bottom, base):
    h, w = img.shape[:2]
    max_gap = max(1, int(12 * base))
    left = right = 0
    for y in range(top, bottom):
        xs = np.flatnonzero(gray_mask[y])
        if not xs.size:
            continue
        # 允许纹理短缺口：按 x 顺序切段，段内缺口 <= max_gap
        starts = [int(xs[0])]
        ends = []
        for a, b in zip(xs, xs[1:]):
            if b - a > max_gap:
                ends.append(int(a) + 1)
                starts.append(int(b))
        ends.append(int(xs[-1]) + 1)
        for s, e in zip(starts, ends):
            if e - s > right - left:
                left, right = s, e
    return (left, right) if right - left >= w * .3 else (0, 0)


def _detect_columns(luma, scan_left, scan_right, top, bottom, width, thresh):
    min_span = max(10, int(.012 * width))
    col = luma[top:bottom, :].astype(np.int32)
    light = (col > thresh).sum(axis=0) > 3
    spans = []
    run = -1
    for x in range(scan_left, scan_right + 1):
        on = light[x] if x < scan_right else False
        if on and run < 0:
            run = x
        elif not on and run >= 0:
            if x - run > min_span:
                spans.append((run, x))
            run = -1
    if len(spans) < 4:
        return []
    widths = [b - a for a, b in spans]
    icon_w = float(np.median(widths))
    centers = [(a + b) / 2.0 for a, b in spans]
    clean = [(a + b) / 2.0 for a, b in spans if icon_w * .75 <= b - a <= icon_w * 1.25]
    if len(clean) < 4:
        return []
    fits = []
    for i in range(len(clean)):
        for j in range(i + 1, len(clean)):
            for step in range(1, 4):
                p = (clean[j] - clean[i]) / step
                if p < max(.04 * width, icon_w * 1.03) or p > width * .09:
                    continue
                errs = [abs(c - clean[i] - round((c - clean[i]) / p) * p) for c in clean]
                fits.append((sum(e <= p * .12 for e in errs), sum(min(e, p * .12) for e in errs), p, clean[i]))
    if not fits:
        return []
    _, _, pitch, anchor = sorted(fits, key=lambda f: (-f[0], f[1]))[0]
    aligned = [c for c in clean if abs(c - anchor - round((c - anchor) / pitch) * pitch) <= pitch * .12]
    if len(aligned) < 4 or len(aligned) < len(centers) - 2:
        return []
    origin = float(np.median([c - round((c - anchor) / pitch) * pitch for c in aligned]))
    first = int(np.ceil((spans[0][0] + icon_w * .25 - origin) / pitch))
    last = int(np.floor((spans[-1][1] - icon_w * .25 - origin) / pitch))
    grid = [origin + i * pitch for i in range(first, last + 1)]
    return grid if len(grid) <= len(centers) + 2 else []


def detect_slots(img, min_y=.0, max_y=1.0):
    h, w = img.shape[:2]
    base = min(w / 1920.0, h / 1080.0)
    band_top, band_bottom = max(0, int(min_y * h)), min(h, int(max_y * h))
    grouped = (w / h < 1.7) and min_y < .2 < .5 < max_y < .65
    thresh = 110 if grouped else 60
    gray = ((img[:, :, 2] >= 50) & (img[:, :, 2] <= 80) & (np.abs(img[:, :, 2].astype(np.int16) - img[:, :, 1]) < 5) &
            (np.abs(img[:, :, 2].astype(np.int16) - img[:, :, 0]) < 5))
    probe_top = band_bottom if grouped else band_top
    probe_bottom = min(h, band_bottom + int(80 * base)) if grouped else band_bottom
    left, right = _panel_bounds(img, gray, probe_top, probe_bottom, base)
    if right - left < 100:
        return []
    lum = _luma(img)
    min_light = int(max(20, w * .66 * .05))
    min_h, max_h = int(.05 * h), int(.13 * h)
    rows = []
    start = -1
    for y in range(band_top, band_bottom + 1):
        count = int((lum[y, left:right] > thresh).sum()) if y < band_bottom else 0
        on = count > min_light
        if on and start < 0:
            start = y
        elif not on and start >= 0:
            if min_h <= y - start <= max_h:
                rows.append((start, y))
            start = -1
    slots = []
    for row, (top, bottom) in enumerate(rows):
        centers = _detect_columns(lum, left, right, top, bottom, w, thresh)
        if len(centers) < 4:
            continue
        pitch = float(np.median(np.diff(centers)))
        if pitch <= 0:
            continue
        half = max(12, int(pitch * .30))
        for cx in centers:
            x0, x1 = max(0, int(cx) - half), min(w, int(cx) + half)
            sub = img[top:bottom, x0:x1]
            b, g, r = sub[:, :, 0].astype(np.int32), sub[:, :, 1].astype(np.int32), sub[:, :, 2].astype(np.int32)
            blue_ratio = 11 if w / h < 1.7 else 13
            green = float(((g > 90) & (g * 10 > r * 13) & (g * 10 > b * blue_ratio)).mean()) if sub.size else 0
            slots.append({"row": row, "centerX": round(cx, 1), "centerY": round((top + bottom) / 2, 1),
                          "top": top, "bottom": bottom, "green": round(green, 3),
                          "banned": green < BANNED_THRESHOLD})
    return slots


def _ocr(img, x, y, w, h):
    crop = img[max(0, y):y + h, max(0, x):x + w]
    if not crop.size:
        return []
    res, _ = _engine()(crop)
    out = []
    for line in res or []:
        if isinstance(line, (list, tuple)) and len(line) >= 3:
            xs = [p[0] for p in line[0]]
            ys = [p[1] for p in line[0]]
            out.append({"text": str(line[1]), "cx": (min(xs) + max(xs)) / 2 + x,
                        "x0": min(xs) + x, "x1": max(xs) + x, "y": min(ys) + y})
    return out


def _assign_names(slots, texts, all_names):
    out = [None] * len(slots)
    for t in texts:
        found = []
        for n in sorted(all_names, key=len, reverse=True):
            pos = t["text"].find(n)
            if pos >= 0:
                found.append((pos, n))
        found.sort()
        inside = [i for i, s in enumerate(slots)
                  if s["centerX"] >= t["x0"] - 50 and s["centerX"] <= t["x1"] + 50
                  and abs(s["bottom"] - t["y"]) < 120]
        if len(found) == 1 and inside:
            i = min(inside, key=lambda k: abs(slots[k]["centerX"] - t["cx"]))
            if out[i] is None:
                out[i] = found[0][1]
        elif len(found) > 1 and inside:
            for (_, n), i in zip(found, sorted(inside, key=lambda k: slots[k]["centerX"])):
                if out[i] is None:
                    out[i] = n
    return out


def _pick_name(names, slot):
    cand = [t for t in names if slot["bottom"] - 15 <= t["y"] <= slot["bottom"] + 135
            and abs(t["cx"] - slot["centerX"]) < 70]
    if not cand:
        return None
    best = min(cand, key=lambda t: abs(t["cx"] - slot["centerX"]))
    return best


def read(img):
    h, w = img.shape[:2]
    t0 = time.time()
    core_slots = detect_slots(img, .16, .40)
    add_slots = detect_slots(img, .43, .85)
    if len(core_slots) < 8:
        return {"core": [], "additional": [], "coreBanned": [], "additionalBanned": [],
                "ms": round((time.time() - t0) * 1000, 1), "width": w, "height": h}
    core_names = _ocr(img, int(w * .03), int(h * .33), int(w * .67), int(h * .09))
    add_names = _ocr(img, int(w * .03), int(h * .58), int(w * .70), int(h * .30))
    cov = json.loads((DATA / "covenants.json").read_text(encoding="utf-8"))["covenants"]
    names = [c["name"] for c in cov if c.get("name")]
    core_resolved = _assign_names(core_slots, core_names, names)
    add_resolved = _assign_names(add_slots, add_names, names)
    core_list = []
    for s, nm in zip(core_slots, core_resolved):
        core_list.append({"name": nm, "banned": s["banned"], "x": s["centerX"]})
    add_list = []
    for s, nm in zip(add_slots, add_resolved):
        add_list.append({"name": nm, "banned": s["banned"], "x": s["centerX"], "row": s["row"]})
    return {"core": core_list, "additional": add_list, "coreBanned": [c["name"] for c in core_list if c["banned"] and c["name"]],
            "additionalBanned": [c["name"] for c in add_list if c["banned"] and c["name"]],
            "ms": round((time.time() - t0) * 1000, 1), "width": w, "height": h}


def quick_title(img):
    """本局禁用页标题的轻量判断，避免每帧跑整页 OCR。"""
    h, w = img.shape[:2]
    crop = img[int(h * .13):int(h * .21), int(w * .03):int(w * .30)]
    if not crop.size:
        return False
    gray = cv2.cvtColor(crop, cv2.COLOR_BGR2GRAY)
    gray = cv2.resize(gray, None, fx=2, fy=2, interpolation=cv2.INTER_CUBIC)
    bgr = cv2.cvtColor(gray, cv2.COLOR_GRAY2BGR)
    res, _ = _engine()(bgr, use_det=False, use_cls=False, use_rec=True)
    text = "".join(str(line[0]) for line in (res or []) if isinstance(line, (list, tuple)) and line)
    return "禁用" in text or "本局" in text


def publish(img, out: Path):
    r = read(img)
    payload = {"at": time.strftime("%Y-%m-%dT%H:%M:%S"), "source": "ban_covenant_reader"}
    payload.update(r)
    out.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    return payload


if __name__ == "__main__":
    import argparse

    ap = argparse.ArgumentParser()
    ap.add_argument("--file", required=True)
    ap.add_argument("--slots", action="store_true")
    args = ap.parse_args()
    im = cv2.imdecode(np.fromfile(args.file, np.uint8), cv2.IMREAD_COLOR)
    r = read(im)
    print(json.dumps({k: r[k] for k in ("coreBanned", "additionalBanned", "ms")}, ensure_ascii=False))
    if args.slots:
        print("core", r["core"])
        print("additional", r["additional"])
