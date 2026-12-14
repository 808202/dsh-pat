# -*- coding: utf-8 -*-
"""自选编队读数：移植自 高效雅雅 1.3.6 的 CustomPickReader.cs（Apache-2.0，见 ../NOTICE）。

只读画面，不点界面。标题必须是「确定自选编队」才认；最终结果页与选择页分开处理。
"""

from __future__ import annotations

import json
import re
import time
from pathlib import Path

import cv2
import numpy as np

DATA = Path(__file__).resolve().parent / "data"
_ENGINE = None


def _engine():
    global _ENGINE
    if _ENGINE is None:
        from shared_ocr import get_engine

        _ENGINE = get_engine()
    return _ENGINE


def _clean(s: str) -> str:
    return (s or "").replace(" ", "")


def _ocr_lines(img: np.ndarray, x: int, y: int, w: int, h: int, s: float):
    """裁一块图送 OCR，返回 [(x1,y1,x2,y2,text)]，坐标是整帧基准。"""
    x0, y0 = int(x * s), int(y * s)
    x1, y1 = int((x + w) * s), int((y + h) * s)
    crop = img[max(0, y0):y1, max(0, x0):x1]
    if crop.size == 0:
        return []
    res, _ = _engine()(crop)
    out = []
    for line in res or []:
        if not isinstance(line, (list, tuple)) or len(line) < 3:
            continue
        box, text = line[0], str(line[1])
        xs = [p[0] for p in box]
        ys = [p[1] for p in box]
        out.append((min(xs) + x0, min(ys) + y0, max(xs) + x0, max(ys) + y0, text))
    out.sort(key=lambda b: (b[1], b[0]))
    return out


def _text(lines) -> str:
    return "".join(_clean(l[4]) for l in lines)


def load_diy_names(data_dir: Path | str = DATA) -> list[str]:
    raw = json.loads((Path(data_dir) / "operators.json").read_text(encoding="utf-8"))
    return [o["name"] for o in raw["operators"] if o.get("diy")]


class CustomPickReader:
    def __init__(self, names: list[str] | None = None, data_dir: Path | str = DATA):
        self.names = names if names is not None else load_diy_names(data_dir)

    def read(self, img: np.ndarray, width: int | None = None, height: int | None = None):
        h, w = img.shape[:2]
        width = width or w
        height = height or h
        s = min(width / 1920.0, height / 1080.0)

        title = _ocr_lines(img, 660, 15, 590, 100, s)
        if "确定自选编队" not in _text(title):
            return None
        zoom = 100 / 90.0 if any("编队" in l[4] and l[2] > 1100 * s for l in title) else 1.0

        status = _text(_ocr_lines(img, 950, 575, 350, 70, s))
        if "未选择自选编队" in status:
            empty5 = "NONE" in _text(_ocr_lines(img, 1580, 265, 180, 60, s)).upper()
            empty6 = "NONE" in _text(_ocr_lines(img, 1580, 665, 180, 60, s)).upper()
            return {"cards": [], "isFinal": bool(empty5 and empty6), "none": True, "cardsMs": 0.0, "zoom": zoom}

        def lx(x):
            return 1920 - (1920 - x) * zoom

        def ly(y, tier):
            return y * zoom - (tier - 5) * (zoom - 1) * 540

        def count(tier):
            offset = (tier - 5) * 400
            if zoom == 1:
                lines = _ocr_lines(img, 1832, 300 + offset, 60, 38, s)
            else:
                lines = _ocr_lines(img, 1770, ly(282 + offset, tier), 150, 70, s)
            text = _text(lines)
            if text.endswith("/2") and not text[:1].isdigit():
                text = "0" + text
            return "0/2" if text == "O/2" else text

        timer = time.time()
        cards = []
        if "已选择" in status:
            complete = True
            for tier in (5, 6):
                offset = (tier - 5) * 400
                labels = sorted(_ocr_lines(img, 1500, 375 + offset, 365, 40, s), key=lambda l: l[0])
                if not labels:
                    complete &= "NONE" in _text(_ocr_lines(img, 1580, 265 + offset, 180, 60, s)).upper()
                    continue
                complete &= len(labels) <= 2
                for label in labels:
                    text = _clean(label[4])
                    name = next((n for n in self.names if n == text), None)
                    complete &= name is not None
                    cards.append({"tier": tier, "slot": int((label[0] / s - 1500) / 177),
                                  "name": name, "state": "selected"})
            return {"cards": cards, "isFinal": bool(complete and cards), "none": False,
                    "cardsMs": round((time.time() - timer) * 1000, 1), "zoom": zoom}

        for tier in (5, 6):
            offset = (tier - 5) * 400
            lines = _ocr_lines(img, lx(735), ly(360 + offset, tier), 1060 * zoom, 95 * zoom, s)
            none_selected = count(tier) == "0/2"
            for slot in range(6):
                left = lx(735 + 177 * slot) * s
                label = [l for l in lines if left <= l[0] < left + 177 * s * zoom]
                banned = "本局禁用" in _text(label)
                top, bottom = ly(375 + offset, tier) * s, ly(407 + offset, tier) * s
                fragments = [_clean(l[4]) for l in label if top <= l[1] < bottom]
                if banned:
                    candidates = [n for n in self.names if any(n.endswith(f) for f in fragments)]
                else:
                    candidates = [n for n in self.names if any(n == f for f in fragments)]
                name = candidates[0] if len(candidates) == 1 else None
                if name is not None or banned:
                    cards.append({"tier": tier, "slot": slot, "name": name,
                                  "state": "banned" if banned else ("unselected" if none_selected else "unknown")})
        return {"cards": cards, "isFinal": False, "none": False,
                "cardsMs": round((time.time() - timer) * 1000, 1), "zoom": zoom}


def read_file(path: str | Path, names=None):
    img = cv2.imdecode(np.fromfile(str(path), np.uint8), cv2.IMREAD_COLOR)
    if img is None:
        raise SystemExit(f"读不到图片：{path}")
    return CustomPickReader(names).read(img)


if __name__ == "__main__":
    import argparse

    ap = argparse.ArgumentParser()
    ap.add_argument("--file", required=True)
    args = ap.parse_args()
    print(json.dumps(read_file(args.file), ensure_ascii=False, indent=2))
