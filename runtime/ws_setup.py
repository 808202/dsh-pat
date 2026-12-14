"""开局信息读取 —— 「确认本局信息」页的核心盟约 / 附加盟约 / 敌方领袖 / 特训。

为什么不用模板匹配：这页是可读文字（盟约名、领袖名都印在图标下面），
带框 OCR 一次就全拿到；雅雅那套图标模板是给战斗中（没有文字）的盟约条用的。

哲学照抄雅雅：**名字必须能在数据里查到才认**，查不到的一律当噪声丢掉，
宁可少报也不报错名字。
"""
from __future__ import annotations

import json
from pathlib import Path

DATA = Path(r"D:\高效雅雅·卫戍协议助手 版本 1.3.6\StrongholdAssistant\data")
TRIGGER = "确认本局信息"

_BANDS = {
    # 名字区（相对整帧的比例）：y0,y1,x0,x1
    "core": (0.30, 0.42, 0.00, 0.66),
    "extra": (0.54, 0.90, 0.00, 0.66),
    "boss": (0.42, 0.52, 0.70, 1.00),
    "training": (0.52, 0.74, 0.62, 0.92),
}


def _load() -> tuple[set[str], set[str], set[str]]:
    season, regular, bosses = set(), set(), set()
    try:
        cov = json.loads((DATA / "covenants.json").read_text(encoding="utf-8"))["covenants"]
        for item in cov:
            name = (item.get("name") or "").strip()
            if not name:
                continue
            (season if item.get("bondType") == "SEASON" else regular).add(name)
    except Exception:
        pass
    try:
        raw = json.loads((DATA / "bosses.json").read_text(encoding="utf-8"))
        rows = raw if isinstance(raw, list) else (raw.get("bosses") or [])
        for item in rows:
            name = (item.get("name") if isinstance(item, dict) else item) or ""
            name = name.strip().strip("“”\"' ")
            if name:
                bosses.add(name)
    except Exception:
        pass
    return season, regular, bosses


SEASON, REGULAR, BOSSES = _load()
ALL = SEASON | REGULAR


def _clean(text: str) -> str:
    return text.strip().strip("“”\"'·:： ").replace(" ", "")


def split_known(token: str) -> list[str]:
    """把 OCR 粘在一起的名字拆开（「卡西米尔莱塔尼亚」→ 两个）。"""
    token = _clean(token)
    if token in ALL:
        return [token]
    for i in range(2, len(token) - 1):
        head, tail = token[:i], token[i:]
        if head in ALL and tail in ALL:
            return [head, tail]
    return []


def read(img, ocr_engine, scale: int = 2) -> dict | None:
    """整页 OCR，按 y/x 分带取名字。返回 None 表示这帧不像开局信息页。

    scale=2 是 RapidOCR 的老路子（小字放大更好读）；MAA 在 2x 全页上反而
    会把小字漏掉，传 1 用原图识别，坐标仍按原图比例分带。
    """
    import cv2

    h, w = img.shape[:2]
    big = img if scale == 1 else cv2.resize(
        img, None, fx=scale, fy=scale, interpolation=cv2.INTER_CUBIC
    )
    res, _ = ocr_engine(big, use_cls=False)
    if not res:
        return None

    rows = []
    hit_trigger = False
    for box, text, score in res:
        t = (text or "").strip()
        if not t:
            continue
        ys = [p[1] / scale for p in box]
        xs = [p[0] / scale for p in box]
        y0, x0 = min(ys), min(xs)
        ry, rx = y0 / h, x0 / w
        if TRIGGER in t:
            hit_trigger = True
        rows.append((ry, rx, t))
    if not hit_trigger:
        return None

    def in_band(ry, rx, band) -> bool:
        y0, y1, x0, x1 = band
        return y0 <= ry <= y1 and x0 <= rx <= x1

    core, extra, training = [], [], []
    boss = None
    for ry, rx, text in rows:
        if in_band(ry, rx, _BANDS["core"]):
            for name in split_known(text):
                if name in SEASON and name not in core:
                    core.append(name)
        if in_band(ry, rx, _BANDS["extra"]):
            for name in split_known(text):
                if name in REGULAR and name not in extra:
                    extra.append(name)
        if in_band(ry, rx, _BANDS["boss"]) and boss is None:
            clean = _clean(text)
            if clean in BOSSES:
                boss = clean
        if in_band(ry, rx, _BANDS["training"]) and "特训" in text:
            name = _clean(text)
            if name and name not in training:
                training.append(name)

    if not core and not extra:
        return None
    return {
        "core": core,
        "extra": extra,
        "boss": boss,
        "training": training,
        "solo": any("终极模拟" in t for _, _, t in rows),
    }


def describe(info: dict) -> str:
    def names(value) -> list[str]:
        if isinstance(value, str):
            values = [value]
        elif isinstance(value, list):
            values = value
        else:
            values = []
        return [str(v).strip() for v in values if str(v).strip() not in ("无", "none", "null", "None")]

    parts = []
    core = names(info.get("core"))[:2]
    extra = names(info.get("extra"))[:2]
    boss = str(info.get("boss") or "").strip()
    if core:
        parts.append("核心" + "、".join(core))
    elif extra:
        parts.append("附带" + "、".join(extra))
    if boss and boss not in ("无", "none", "null", "None"):
        parts.append(f"对面{boss}")
    if not parts:
        return "开局了，先看看这局给什么。"
    return "开局了，" + "，".join(parts) + "。"
