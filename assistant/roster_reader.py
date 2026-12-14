# -*- coding: utf-8 -*-
"""干员编队页的轻量读取：只读卡名与 12 格计数。

完整移植 RosterReader 还要皮肤/技能/模组/潜能模板；这里先提供面板需要的“我方阵容”。
坐标按 1920×1080 基准，支持 16:9 缩放；卡名带用一次检测 OCR。
"""

from __future__ import annotations

import json
import time
from pathlib import Path

import cv2
import numpy as np

DATA = Path(__file__).resolve().parent / "data"
_ENGINE = None
_NAMES = None


def _engine():
    global _ENGINE
    if _ENGINE is None:
        from shared_ocr import get_engine

        _ENGINE = get_engine()
    return _ENGINE


def _names():
    global _NAMES
    if _NAMES is None:
        ops = json.loads((DATA / "codex_extra.json").read_text(encoding="utf-8"))["operators"]
        raw = json.loads((DATA / "operators.json").read_text(encoding="utf-8"))["operators"]
        _NAMES = set(ops) | {o["name"] for o in raw}
    return _NAMES


def _ocr_region(img, x, y, w, h):
    res, _ = _engine()(img[max(0, y):y + h, max(0, x):x + w])
    out = []
    for line in res or []:
        if isinstance(line, (list, tuple)) and len(line) >= 3:
            xs = [p[0] for p in line[0]]
            out.append({"text": str(line[1]).replace(" ", ""), "cx": (min(xs) + max(xs)) / 2 + x})
    return out


def read(img):
    h, w = img.shape[:2]
    t0 = time.time()
    base = min(w / 1920.0, h / 1080.0)
    header = "".join(t["text"] for t in _ocr_region(img, int(250 * base), int(10 * base), int(485 * base), int(90 * base)))
    if "自选编队" not in header or ("选配助战" not in header and "物资调配" not in header):
        return None
    count = 12 if "12/12" in header else None
    if count is None:
        import re
        m = re.search(r"(\d+)/12", header)
        if m:
            count = int(m.group(1))
    pitch, first_center = 316 * base, 340 * base
    columns = [first_center + i * pitch for i in range(6)]
    rows = [(int(450 * base), int(520 * base)), (int(800 * base), int(875 * base))]
    cards = []
    for row, (y0, y1) in enumerate(rows):
        texts = _ocr_region(img, int(150 * base), y0, int(1770 * base), y1 - y0)
        for t in texts:
            if t["text"] not in _names():
                continue
            col = min(range(len(columns)), key=lambda i: abs(columns[i] - t["cx"]))
            if abs(columns[col] - t["cx"]) > 150 * base:
                continue
            if any(c["col"] == col and c["row"] == row for c in cards):
                continue
            x0 = (250 + col * 316) / 1920
            if x0 + 316 / 1920 > 1.0:
                continue
            cards.append({"name": t["text"], "col": col, "row": row,
                          "x": round(x0, 4), "y": round((215 + row * 355) / 1080, 4)})
    cards.sort(key=lambda c: (c["col"], c["row"]))
    return {"cards": cards, "count": count, "ms": round((time.time() - t0) * 1000, 1),
            "width": w, "height": h}


if __name__ == "__main__":
    import argparse

    ap = argparse.ArgumentParser()
    ap.add_argument("--file", required=True)
    args = ap.parse_args()
    im = cv2.imdecode(np.fromfile(args.file, np.uint8), cv2.IMREAD_COLOR)
    print(json.dumps(read(im), ensure_ascii=False))
