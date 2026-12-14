# -*- coding: utf-8 -*-
"""经济/等级读数：移植自 高效雅雅 1.3.6 的 EconomyReader.cs（Apache-2.0，见 ../NOTICE）。

只读截图，不发输入：
- 顶部 32%~57% 宽、0~9% 高读“回合 N”与“休息/休整”；运行时可传入已有回合，省这一次 OCR；
- 右下角资金牌读金币（识别模型直读，约 0.03 秒）；
- 底部找 LEVEL 锚点，读等级罗马数字与升级价；锚点按商店会话缓存，只在首次或读失败时重扫。
Terminal 主题已验；Closure 主题未做。
"""

from __future__ import annotations

import json
import re
import time
from pathlib import Path

import cv2
import numpy as np

from shop_reader import _engine

HERE = Path(__file__).resolve().parent
BUS = HERE.parent / "bus"

_ROMAN = {"I": 1, "Ⅰ": 1, "II": 2, "Ⅱ": 2, "III": 3, "Ⅲ": 3,
          "IV": 4, "Ⅳ": 4, "V": 5, "Ⅴ": 5, "VI": 6, "Ⅵ": 6}
_CIRCLED = {"⓪": "0", "①": "1", "②": "2", "③": "3", "④": "4",
            "⑤": "5", "⑥": "6", "⑦": "7", "⑧": "8", "⑨": "9"}


def _clean(text: str) -> str:
    for k, v in _CIRCLED.items():
        text = text.replace(k, v)
    return text


def _ocr(img_bgr: np.ndarray, box, fx: float = 2.0):
    """裁一块送 RapidOCR（带检测），返回 [(text, (x0,y0,x1,y1))]，坐标还原到截图。"""
    h, w = img_bgr.shape[:2]
    x, y, cw, ch = [int(v) for v in box]
    x0, y0 = max(0, x), max(0, y)
    x1, y1 = min(w, x + cw), min(h, y + ch)
    if x1 - x0 < 4 or y1 - y0 < 4:
        return []
    crop = img_bgr[y0:y1, x0:x1]
    gray = cv2.cvtColor(crop, cv2.COLOR_BGR2GRAY)
    gray = cv2.resize(gray, None, fx=fx, fy=fx, interpolation=cv2.INTER_CUBIC)
    res, _ = _engine()(np.stack([gray] * 3, axis=-1))
    out = []
    for line in res or []:
        pts, text, _score = line
        xs = [p[0] / fx for p in pts]
        ys = [p[1] / fx for p in pts]
        out.append((_clean(str(text)).strip(),
                    (x0 + min(xs), y0 + min(ys), x0 + max(xs), y0 + max(ys))))
    out.sort(key=lambda t: (t[1][0], t[1][1]))
    return out


def _ocr_rec(img_bgr: np.ndarray, box, fx: float = 3.0, pad: int = 8) -> str:
    """单行数字：跳过检测模型，只跑识别，约 0.03 秒。"""
    h, w = img_bgr.shape[:2]
    x, y, cw, ch = [int(v) for v in box]
    x0, y0 = max(0, x - pad), max(0, y - pad)
    x1, y1 = min(w, x + cw + pad), min(h, y + ch + pad)
    crop = img_bgr[y0:y1, x0:x1]
    gray = cv2.cvtColor(crop, cv2.COLOR_BGR2GRAY)
    gray = cv2.resize(gray, None, fx=fx, fy=fx, interpolation=cv2.INTER_CUBIC)
    gray = cv2.copyMakeBorder(gray, 24, 24, 24, 24, cv2.BORDER_REPLICATE)
    res = _engine()(np.stack([gray] * 3, axis=-1), use_det=False, use_cls=False, use_rec=True)
    lines = res[0] if isinstance(res, tuple) else res
    text = ""
    for line in lines or []:
        text += str(line[0]) if isinstance(line, (list, tuple)) else str(line)
    return _clean(text).strip()


def _digits(text: str) -> int | None:
    text = text.strip().replace("O", "0").replace("o", "0")
    if re.fullmatch(r"\d{1,3}", text):
        return int(text)
    return None


_LABEL: dict = {}   # key=(w,h,scale) -> (cx, label_bottom)


def _find_label(img: np.ndarray, key) -> tuple[int, float] | None:
    """找 LEVEL/已满级 锚点；成功一次就记住，商品动画不再重复扫整条。"""
    if key in _LABEL:
        return _LABEL[key]
    h, w = img.shape[:2]
    panel = _ocr(img, (0, int(h * .72), int(w * .48), int(h * .83)), fx=1.5)
    label = next(((t, b) for t, b in panel if "LEVEL" in t.upper() or t.upper() == "LEUEL"), None)
    if label is None:
        label = next(((t, b) for t, b in panel if t in ("已满级", "升级")), None)
    if label is None:
        return None
    b = label[1]
    anchor = (int((b[0] + b[2]) / 2), float(b[3]))
    _LABEL[key] = anchor
    return anchor


def read_economy(img_bgr: np.ndarray, ui_scale: float | None = None,
                 read_upgrade: bool = True, round_hint: int | None = None) -> dict:
    h, w = img_bgr.shape[:2]
    s = min(w / 1920.0, h / 1080.0) * (ui_scale or 1.0)
    key = (w, h, round(s, 2))

    rnd = round_hint
    is_rest = False
    is_final = False
    if rnd is None:
        top = _ocr(img_bgr, (int(w * .32), 0, int(w * .25), int(h * .09)), fx=2.0)
        heading = "".join(t for t, _ in top)
        round_label = next((b for t, b in top if t.strip() == "回合"), None)
        round_text = ""
        for t, b in top:
            m = re.match(r"^回合\s*([\d?？﹖\s]+)$", t)
            if m:
                round_text = m.group(1)
                break
        if not round_text and round_label:
            round_text = _ocr_rec(img_bgr, (int(round_label[2] + 5), int(round_label[1]),
                                            int(52 * s), int(round_label[3] - round_label[1])), fx=3.0)
        if not round_text:
            m = re.search(r"回合\s*(\d{1,2})", heading)
            round_text = m.group(1) if m else ""
        rnd = _digits(round_text)
        if rnd is not None and not (1 <= rnd <= 20):
            rnd = None
        is_rest = ("休息" in heading) or ("休整" in heading)
        is_final = is_rest and bool(re.fullmatch(r"[?？﹖]\s*[?？﹖]?", round_text.strip()))

    money = None
    if read_upgrade:
        money = _digits(_ocr_rec(img_bgr, (int(w - 160 * s), int(h - 273 * s),
                                            int(110 * s), int(38 * s)), fx=3.0))

    level = cost = progress = None
    if read_upgrade and rnd is not None:
        anchor = _find_label(img_bgr, key)
        if anchor:
            cx, bottom = anchor
            # 等级字形 + 升级价同框读，少一次检测
            rows = _ocr(img_bgr, (cx - int(60 * s), int(h - 273 * s),
                                  int(120 * s), int((bottom - (h - 273 * s)) + 80 * s)), fx=3.0)
            lvl_text = "".join(t for t, b in rows if b[1] > bottom - 2 and b[3] < bottom + 120 * s)
            level = _ROMAN.get(lvl_text.strip().upper()) or _ROMAN.get(lvl_text.strip().upper()[:1])
            if level is None:
                lvl_text = "".join(t for t, b in rows if not re.fullmatch(r"\d{1,3}", t))
                level = _ROMAN.get(lvl_text.strip().upper()) or _ROMAN.get(lvl_text.strip().upper()[:1])
            if level is None:
                _LABEL.pop(key, None)  # 锚点失效，下一帧重找
            cost = None if level in (None, 6) else _digits(
                "".join(t for t, b in rows if re.fullmatch(r"\d{1,3}", t) and b[1] < bottom - 2))
            if level == 6:
                cost = None

    return {
        "round": rnd, "money": money, "level": level, "upgradeCost": cost,
        "isRest": is_rest, "isFinalRound": is_final, "upgradeProgress": progress,
        "remainingDeploy": None, "refreshCost": None, "frozen": None,
    }


def publish(reading: dict, out_path: str | Path = BUS / "economy.json", source: str = "") -> dict:
    doc = {"at": time.strftime("%Y-%m-%dT%H:%M:%S"), "source": source, **reading}
    Path(out_path).parent.mkdir(parents=True, exist_ok=True)
    Path(out_path).write_text(json.dumps(doc, ensure_ascii=False, indent=2), encoding="utf-8")
    return doc


def read_file(path: str | Path) -> dict:
    img = cv2.imdecode(np.fromfile(str(path), np.uint8), cv2.IMREAD_COLOR)
    return read_economy(img)


if __name__ == "__main__":
    import sys

    p = sys.argv[1] if len(sys.argv) > 1 else str(BUS / "live-r9-shop.png")
    t0 = time.time()
    print(json.dumps(read_file(p), ensure_ascii=False, indent=2))
    print(f"耗时 {time.time() - t0:.2f}s")
