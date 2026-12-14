# -*- coding: utf-8 -*-
"""结算页读数：移植自 高效雅雅 1.3.6 的 CollectionHudReader.ReadResult（Apache-2.0，见 ../NOTICE）。

只读画面，不向游戏发任何输入。坐标以 1280×720 录屏为基准。
"""

from __future__ import annotations

import json
import re
import time
from pathlib import Path

import cv2
import numpy as np

BUS = Path(__file__).resolve().parent.parent / "bus"
_ENGINE = None

TITLE = (143, 207, 215, 61)
ROUNDS = (36, 280, 97, 27)
REACHED = (36, 307, 99, 70)
TROPHY_LABEL = (228, 484, 76, 23)
TROPHY_VALUE = (211, 506, 32, 35)
STATS = (30, 270, 710, 290)
VICTORY = (523, 419, 235, 41)
NEXT = (1020, 638, 224, 55)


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


def _line(bgr: np.ndarray) -> str:
    if bgr is None or bgr.size == 0:
        return ""
    gray = cv2.cvtColor(bgr, cv2.COLOR_BGR2GRAY)
    gray = cv2.normalize(gray, None, 0, 255, cv2.NORM_MINMAX)
    gray = cv2.resize(gray, None, fx=2, fy=2, interpolation=cv2.INTER_CUBIC)
    res, _ = _engine()(cv2.cvtColor(gray, cv2.COLOR_GRAY2BGR), use_det=False, use_cls=False, use_rec=True)
    if not res:
        return ""
    return "".join(str(line[0]) for line in res).replace(" ", "").strip()


def _number(text: str, limit: int = 999) -> int | None:
    text = re.sub(r"[^0-9]", "", text)
    if not text:
        return None
    n = int(text)
    return n if 0 <= n <= limit else None


def _colored(bgr: np.ndarray, orange: bool) -> bool:
    if bgr is None or bgr.size == 0:
        return False
    hsv = cv2.cvtColor(bgr, cv2.COLOR_BGR2HSV)
    lo = (0, 95, 95) if orange else (70, 95, 95)
    hi = (28, 255, 255) if orange else (100, 255, 255)
    mask = cv2.inRange(hsv, lo, hi)
    return cv2.countNonZero(mask) > bgr.shape[0] * bgr.shape[1] * 0.09


def _read_stats(bgr: np.ndarray) -> dict:
    res, _ = _engine()(bgr)
    out: dict[str, int | None] = {}
    for line in res or []:
        text = str(line[1]).replace(" ", "")
        for name, key in (("评分", "score"), ("名次", "rank"), ("排名", "rank"),
                          ("本回合漏怪数", "roundLeaks"), ("本回合漏怪数量", "roundLeaks"),
                          ("漏怪数", "roundLeaks")):
            m = re.match(rf"^(?:本局)?{name}[：:]?([0-9]+)$", text)
            if m:
                out[key] = int(m.group(1))
    return out


def read_result(img_bgr: np.ndarray, dimmed_health: bool = True) -> dict | None:
    """返回 {reachedRound, cleared, health, trophies, score, rank, roundLeaks} 或 None。"""
    h, w = img_bgr.shape[:2]
    title = img_bgr[_region(w, h, *TITLE)[1] : _region(w, h, *TITLE)[1] + _region(w, h, *TITLE)[3],
                    _region(w, h, *TITLE)[0] : _region(w, h, *TITLE)[0] + _region(w, h, *TITLE)[2]]
    rounds = img_bgr[_region(w, h, *ROUNDS)[1] : _region(w, h, *ROUNDS)[1] + _region(w, h, *ROUNDS)[3],
                     _region(w, h, *ROUNDS)[0] : _region(w, h, *ROUNDS)[0] + _region(w, h, *ROUNDS)[2]]
    if _colored(title, False) or _colored(title, True):
        label = _line(title)
        if label in ("模拟完成", "模拟失败", "模拟结束") and "回合" in _line(rounds):
            reached = None
            if _colored(img_bgr[_region(w, h, *NEXT)[1] : _region(w, h, *NEXT)[1] + _region(w, h, *NEXT)[3],
                                 _region(w, h, *NEXT)[0] : _region(w, h, *NEXT)[0] + _region(w, h, *NEXT)[2]], False):
                reached = _number(_line(img_bgr[_region(w, h, *REACHED)[1] : _region(w, h, *REACHED)[1] + _region(w, h, *REACHED)[3],
                                               _region(w, h, *REACHED)[0] : _region(w, h, *REACHED)[0] + _region(w, h, *REACHED)[2]]), 20)
            trophies = None
            trophy_label = _line(img_bgr[_region(w, h, *TROPHY_LABEL)[1] : _region(w, h, *TROPHY_LABEL)[1] + _region(w, h, *TROPHY_LABEL)[3],
                                      _region(w, h, *TROPHY_LABEL)[0] : _region(w, h, *TROPHY_LABEL)[0] + _region(w, h, *TROPHY_LABEL)[2]])
            if "奖杯" in trophy_label:
                trophies = _number(_line(img_bgr[_region(w, h, *TROPHY_VALUE)[1] : _region(w, h, *TROPHY_VALUE)[1] + _region(w, h, *TROPHY_VALUE)[3],
                                               _region(w, h, *TROPHY_VALUE)[0] : _region(w, h, *TROPHY_VALUE)[0] + _region(w, h, *TROPHY_VALUE)[2]]))
            x, y, rw, rh = _region(w, h, *STATS)
            stats = _read_stats(img_bgr[y : y + rh, x : x + rw])
            return {
                "reachedRound": reached,
                "cleared": False if label == "模拟失败" else None,
                "health": None,
                "trophies": trophies,
                "score": stats.get("score"),
                "rank": stats.get("rank"),
                "roundLeaks": stats.get("roundLeaks"),
                "kind": "summary",
            }
    x, y, rw, rh = _region(w, h, *VICTORY)
    victory = img_bgr[y : y + rh, x : x + rw]
    if _colored(victory, True):
        label = _line(victory)
        if any(s in label for s in ("全部领袖", "卫戍完成", "卫戍失败")):
            health = None
            if dimmed_health:
                import vitals_reader

                health = vitals_reader.read_health(img_bgr, dimmed=True)
            return {
                "reachedRound": None,
                "cleared": "失败" not in label,
                "health": health,
                "trophies": None,
                "score": None,
                "rank": None,
                "roundLeaks": None,
                "kind": "victory",
            }
    return None


def publish(data: dict, out: Path | None = None) -> None:
    path = out or (BUS / "result.json")
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)


def _main() -> None:
    import argparse

    parser = argparse.ArgumentParser()
    parser.add_argument("file")
    args = parser.parse_args()
    img = cv2.imdecode(np.fromfile(args.file, np.uint8), cv2.IMREAD_COLOR)
    if img is None:
        raise SystemExit(f"读不到图片：{args.file}")
    t0 = time.time()
    result = read_result(img)
    print(json.dumps({"result": result, "ms": round((time.time() - t0) * 1000, 1)}, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    _main()
