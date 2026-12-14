# -*- coding: utf-8 -*-
"""商店认人：移植自 高效雅雅 1.3.6 的 ShopReader.cs（Apache-2.0，见 ../NOTICE）。

与它一致的做法：不认卡面颜色，只读卡片底部那条「名字带」。
- 名字带在 1080 基准的 y=1000~1048，按 min(w/1920, h/1080) 缩放；
- 灰度 4 倍放大后整条送 OCR，按文字框的 x 归到 6 个卡位；
- 识别结果只做「查表匹配」，匹配不到就不写（宁缺勿错）。

不依赖它的 MaaFramework：OCR 用本地 RapidOCR。
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, asdict
from difflib import SequenceMatcher
from pathlib import Path

import cv2
import numpy as np

DATA = Path(__file__).resolve().parent / "data"

# 1080p 基准：卡身左右 210、间距 220、右对齐到 960
CARD_TOP, CARD_BOTTOM = 815, 1065
NAME_TOP, NAME_BOTTOM = 1000, 1048

# 价格徽标：卡顶右侧的八角形，中心在卡左 +151（卡宽 210），纵向 y≈821
PRICE_CX_RATIO = 151 / 210.0
PRICE_TOP, PRICE_BOTTOM = 804, 848
PRICE_HALF_W = 24


@dataclass
class ShopCard:
    slot: int
    name: str
    kind: str  # operator / equipment
    tier: int
    raw: str
    score: float
    price: int | None = None

    def as_dict(self):
        return asdict(self)


def _norm(s: str) -> str:
    return re.sub(r"[^\w\u4e00-\u9fff（）()]+", "", s or "")


def load_catalog(data_dir: Path | str = DATA):
    """返回 [(名字, 类型, 阶数)]，按名字长度倒序（长名优先匹配）。"""
    data_dir = Path(data_dir)
    out: list[tuple[str, str, int]] = []

    ops = json.loads((data_dir / "operators.json").read_text(encoding="utf-8"))["operators"]
    for op in ops:
        out.append((op["name"], "operator", int(op.get("tier") or 0)))

    eq = json.loads((data_dir / "equipment.json").read_text(encoding="utf-8"))
    for item in eq.get("equipment", []):
        out.append((item["name"], "equipment", int(item.get("tier") or 0)))
    for name in eq.get("manualJobChangeEquipments", []):
        out.append((name, "equipment", 0))

    out.sort(key=lambda x: -len(x[0]))
    return out


def _match(text: str, catalog) -> tuple[str, str, int, float] | None:
    """把一个 OCR 片段落到目录里的某一个名字上；落不到返回 None。"""
    t = _norm(text)
    if not t:
        return None

    for name, kind, tier in catalog:
        n = _norm(name)
        if t == n:
            return name, kind, tier, 1.0

    best = None
    for name, kind, tier in catalog:
        n = _norm(name)
        if len(n) < 2:
            continue
        if n in t or (len(t) >= 2 and t in n):
            score = min(len(n), len(t)) / max(len(n), len(t))
            if best is None or score > best[3]:
                best = (name, kind, tier, score)

    if best:
        return best

    for name, kind, tier in catalog:
        n = _norm(name)
        if len(n) < 2:
            continue
        r = SequenceMatcher(None, t, n).ratio()
        if r >= 0.72 and len(t) >= 2 and abs(len(t) - len(n)) <= 2:
            if best is None or r > best[3]:
                best = (name, kind, tier, r)
    return best


def _card_geometry(width: int, height: int, k: float = 1.0):
    scale = min(width / 1920.0, height / 1080.0)
    anchor = (k - 1.0) * scale
    lefts = [
        (width - 960 * scale * k + (-599 + slot * 220) * scale * k - 72 * anchor)
        for slot in range(6)
    ]
    return scale, lefts


def has_cards(img_bgr: np.ndarray, k: float = 1.0) -> bool:
    """商店是否开着：移植自 ShopLayout.HasCard（Apache-2.0）。

    只看卡身左右两条长直边的明暗差，不跑 OCR——这是“只在商店界面读屏”的便宜闸门。
    """
    h, w = img_bgr.shape[:2]
    scale = min(w / 1920.0, h / 1080.0) * k
    anchor = (k - 1.0) * min(w / 1920.0, h / 1080.0)
    lefts = [
        (w - 960 * scale + (-599 + slot * 220) * scale - 72 * anchor)
        for slot in range(6)
    ]
    top = h - (1080 - 815) * scale - 36 * anchor
    height = (1065 - 815) * scale + 36 * anchor
    delta = max(2, int(round(3 * scale)))
    if height < 20:
        return False

    for left in lefts:
        ok = True
        for edge_x in (left, left + 210 * scale):
            cx = int(round(edge_x))
            if cx - delta < 0 or cx + delta >= w:
                ok = False
                break
            hits = 0
            for n in range(20):
                y = int(top + height * (0.2 + n * 0.025))
                if y < 0 or y >= h:
                    continue
                a = img_bgr[y, cx - delta]
                b = img_bgr[y, cx + delta]
                if int(abs(int(a[0]) - int(b[0])) + abs(int(a[1]) - int(b[1])) + abs(int(a[2]) - int(b[2]))) > 24:
                    hits += 1
            if hits < 14:
                ok = False
                break
        if ok:
            return True
    return False


_ENGINE = None


def _engine():
    global _ENGINE
    if _ENGINE is None:
        from shared_ocr import get_engine

        _ENGINE = get_engine()
    return _ENGINE


_CIRCLED_DIGITS = {
    "⓪": 0, "①": 1, "②": 2, "③": 3, "④": 4,
    "⑤": 5, "⑥": 6, "⑦": 7, "⑧": 8, "⑨": 9,
}


def _read_prices(img_bgr: np.ndarray, lefts, slots, scale: float, k: float = 1.0):
    """读价格徽标：卡顶右侧八角形里的数字。

    只有一位数，所以直接走识别模型、跳过检测模型（快 10 倍）：一帧 6 张卡约 0.14 秒。
    读不出或不在 1~99 的卡不写（与雅雅一致）。
    """
    h, w = img_bgr.shape[:2]
    cw = 210 * scale * k
    half = int(PRICE_HALF_W * scale * k)
    row_h = int((PRICE_BOTTOM - PRICE_TOP) * scale * k)
    y0 = int(h - (1080 - PRICE_TOP) * scale * k)
    if row_h < 8 or half < 4 or y0 < 0 or y0 + row_h > h:
        return {}

    engine = _engine()
    out = {}
    for slot in slots:
        cx = int(lefts[slot] + PRICE_CX_RATIO * cw)
        crop = img_bgr[y0 : y0 + row_h, max(0, cx - half) : cx + half]
        if crop.shape[:2] != (row_h, half * 2):
            continue
        gray = cv2.cvtColor(crop, cv2.COLOR_BGR2GRAY)
        gray = cv2.resize(gray, None, fx=8, fy=8, interpolation=cv2.INTER_CUBIC)
        gray = np.stack([gray] * 3, axis=-1)
        try:
            res = engine(gray, use_det=False, use_cls=False, use_rec=True)
        except TypeError:
            res = engine(gray)
        if isinstance(res, tuple) and len(res) == 2 and not isinstance(res[1], list):
            lines = res[0] or []
        else:
            lines = res[0] or []
        text = ""
        for line in lines:
            if isinstance(line, (list, tuple)):
                if len(line) >= 3:
                    text += str(line[1])
                elif len(line) == 2:
                    text += str(line[0])
        amount = None
        for ch in text:
            if ch in _CIRCLED_DIGITS:
                amount = _CIRCLED_DIGITS[ch]
            elif ch.isdigit():
                amount = int(ch)
        if amount and 0 < amount < 100:
            out[slot] = amount
    return out


def _ocr_band(img_bgr: np.ndarray):
    h, w = img_bgr.shape[:2]
    scale = min(w / 1920.0, h / 1080.0)
    y0 = int(h - (1080 - NAME_TOP) * scale)
    y1 = int(h - (1080 - NAME_BOTTOM) * scale)
    band = img_bgr[y0:y1, :]
    gray = cv2.cvtColor(band, cv2.COLOR_BGR2GRAY)
    gray = cv2.resize(gray, None, fx=4, fy=4, interpolation=cv2.INTER_CUBIC)

    engine = _engine()
    res, _ = engine(np.stack([gray] * 3, axis=-1))
    return res or [], scale, y0


def read_shop(img_bgr: np.ndarray, catalog=None, k: float = 1.0) -> list[ShopCard]:
    catalog = catalog or load_catalog()
    h, w = img_bgr.shape[:2]
    texts, scale, band_y = _ocr_band(img_bgr)
    _, lefts = _card_geometry(w, h, k)

    cards: list[ShopCard] = []
    for box, text, score in texts:
        xs = [p[0] for p in box]
        ys = [p[1] for p in box]
        cx = (min(xs) + max(xs)) / 2 / 4  # 4x 放大的坐标还原
        hit = _match(text, catalog)
        if not hit:
            continue
        name, kind, tier, mscore = hit
        slot = min(range(6), key=lambda s: abs(cx - (lefts[s] + 105 * scale)))
        if abs(cx - (lefts[slot] + 105 * scale)) > 130 * scale:
            continue
        cards.append(ShopCard(slot, name, kind, tier, text, round(mscore, 3)))

    cards.sort(key=lambda c: c.slot)

    if cards:
        prices = _read_prices(img_bgr, lefts, [c.slot for c in cards], scale, k)
        for c in cards:
            c.price = prices.get(c.slot)

    return cards


def read_shop_file(path: str | Path, catalog=None, k: float = 1.0) -> list[ShopCard]:
    img = cv2.imdecode(np.fromfile(str(path), dtype=np.uint8), cv2.IMREAD_COLOR)
    if img is None:
        raise FileNotFoundError(path)
    return read_shop(img, catalog=catalog, k=k)


def publish(cards: list[ShopCard], out_path: str | Path, source: str = "") -> dict:
    """把一帧的识别结果写进总线，供插件按需读取。"""
    import time

    payload = {
        "at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "source": source,
        "count": len(cards),
        "cards": [c.as_dict() for c in cards],
    }
    Path(out_path).write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    return payload


if __name__ == "__main__":
    import sys

    if not sys.argv[1:]:
        print("用法: python shop_reader.py <截图> [输出json]")
        raise SystemExit(2)
    src = sys.argv[1]
    out = sys.argv[2] if len(sys.argv) > 2 else r"D:\AI-Backup\pat\bus\shop.json"
    cards = read_shop_file(src)
    for c in cards:
        print(f"{c.slot}: {c.name} ({c.kind}, tier={c.tier}, price={c.price}) raw={c.raw} score={c.score}")
    print(json.dumps(publish(cards, out, source=Path(src).name), ensure_ascii=False, indent=2))
