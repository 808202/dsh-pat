"""A1 经济 / 商店只读识别。

设计口径：
- 只读一帧，不发鼠标键盘，不切窗口。
- 资金 / 商店 / 剩余部署都从画面 OCR 得到；读不到就是 None，不猜。
- 只依赖 RapidOCR，不引入模板匹配；认不出的卡名不硬填。
"""
from __future__ import annotations

import json
import re
import time
from pathlib import Path
from typing import Any

import cv2

BUS = Path(r"D:\AI-Backup\pat\bus")
ECONOMY_FILE = BUS / "assistant-economy.json"
DEFAULT_DATA_PATH = Path(r"D:\高效雅雅·卫戍协议助手 版本 1.3.6\StrongholdAssistant\data")

_INCOME_DEFAULT = {1: 4, 2: 5, 3: 6, 4: 7, 5: 8, 6: 9, 7: 10, 8: 11}
_INCOME_LATE = 11


def _ocr(engine, image) -> list[dict[str, Any]]:
    if image is None or image.size == 0:
        return []
    result, _ = engine(image)
    out = []
    for item in result or []:
        try:
            box = item[0]
            text = str(item[1] or "").strip()
            score = float(item[2] or 0)
        except Exception:
            continue
        if not text:
            continue
        xs = [float(p[0]) for p in box]
        ys = [float(p[1]) for p in box]
        out.append({
            "text": text,
            "score": score,
            "x": min(xs),
            "y": min(ys),
            "w": max(xs) - min(xs),
            "h": max(ys) - min(ys),
            "cx": (min(xs) + max(xs)) / 2,
            "cy": (min(ys) + max(ys)) / 2,
        })
    return out


def _number(text: str) -> int | None:
    clean = re.sub(r"[^0-9]", "", text or "")
    if not clean or len(clean) > 3:
        return None
    return int(clean)


def load_catalog(data_path: str | Path | None = None) -> list[str]:
    path = Path(data_path) if data_path else DEFAULT_DATA_PATH
    operators = path / "operators.json"
    try:
        raw = json.loads(operators.read_text(encoding="utf-8"))
        rows = raw.get("operators") if isinstance(raw, dict) else raw
        names = []
        for row in rows or []:
            if isinstance(row, dict):
                name = str(row.get("name") or "").strip()
                if name:
                    names.append(name)
        return sorted(set(names), key=len, reverse=True)
    except Exception:
        return []


def _load_income(data_path: str | Path | None = None) -> dict[int, int]:
    path = Path(data_path) if data_path else DEFAULT_DATA_PATH
    try:
        raw = json.loads((path / "round_income.json").read_text(encoding="utf-8"))
        default = raw.get("default") or {}
        return {int(k): int(v) for k, v in default.items() if str(k).isdigit()}
    except Exception:
        return {}


def next_income(round_value: int | None, data_path: str | Path | None = None) -> int | None:
    if not round_value or round_value < 1:
        return None
    table = _load_income(data_path)
    if table:
        return table.get(min(round_value, max(table)), table.get(round_value))
    return _INCOME_DEFAULT.get(round_value, _INCOME_LATE)


def _money(frame, engine, w: int, h: int) -> int | None:
    # 资金在顶部偏右的硬币图标旁；从硬币右侧开始切，避免把金币图标读成前导“1”，
    # 也避开右侧倒计时 / 敌人进度。0.61 在 720p / 1080p / 1440p 回放里都落得住。
    crop = frame[0: int(h * 0.09), int(w * 0.61): int(w * 0.68)]
    candidates = []
    for item in _ocr(engine, crop):
        value = _number(item["text"])
        if value is not None and item["score"] >= 0.5:
            candidates.append((value, item["cx"]))
    if not candidates:
        return None
    # 这一段里只有一个金额；多个候选时取最靠右的。
    return max(candidates, key=lambda pair: pair[1])[0]


def _remaining(frame, engine, w: int, h: int) -> int | None:
    # “剩余可放置角色：3”在商店右下角控制区，不在最底部名牌带。
    crop = frame[int(h * 0.55): int(h * 0.72), int(w * 0.68): w]
    for item in _ocr(engine, crop):
        text = item["text"].replace(" ", "")
        m = re.search(r"剩余可放置角色[：:]?(\d+)", text)
        if m:
            return int(m.group(1))
    return None


def _slot_center(slot: int, w: int, h: int) -> float:
    s = min(w / 1920.0, h / 1080.0)
    return w - 960 * s + (-599 + slot * 220 + 105) * s


# 底部名牌带里会混进来的 UI 文字，别当装置牌
_SHOP_UI_WORDS = {"收起", "展开", "冻结", "刷新", "交流", "查看", "升级", "剩余可放置角色"}


def _match_name(text: str, catalog: list[str]) -> str | None:
    """干员名匹配。

    单字干员（W、阿…）只认完全相同，否则底栏随便一个含 "W" 的 UI 字都会被认成 W。
    """
    clean = text.replace(" ", "").replace("傑", "杰").replace("奧", "奥")
    for name in catalog:
        if not name:
            continue
        if len(name) == 1:
            if clean == name:
                return name
            continue
        if name in clean:
            return name
    return None


def _shop(frame, engine, w: int, h: int, catalog: list[str]) -> tuple[bool, list[dict[str, Any]]]:
    """商店按「画面里读到的框」推卡位，不用固定像素坐标。

    实战教训（2026-12-03 实机）：联机商店是 5 格、起手位置比回放的 6 格靠右，
    还多一张装置牌和 FREE 刷新键；写死卡位中心会把卡名 / 价格全配对错。
    这里改成：名字（干员表匹配 + 4~8 字中文装置牌）和价格数字各自成一个点，
    按 x 聚成列；列内价格必须在该列名字上方，左右不超过半格。
    """
    y0, y1 = int(h * 0.68), int(h * 0.985)
    x0, x1 = int(w * 0.15), int(w * 0.89)
    band = frame[y0:y1, x0:x1]
    texts = _ocr(engine, band)
    if not texts:
        return False, []

    normalized = {i["text"].replace(" ", "") for i in texts}
    name_pts: list[tuple[float, float, str, float, str]] = []
    price_pts: list[tuple[float, float, int, float]] = []
    for item in texts:
        text = item["text"].replace(" ", "")
        cx = item["cx"] + x0
        cy = item["cy"] + y0
        if not text:
            continue
        if re.fullmatch(r"\d{1,2}", text):
            if cy < y0 + (y1 - y0) * 0.52:  # 价格牌在卡面上沿
                price_pts.append((cx, cy, int(text), item["score"]))
            continue
        if text in _SHOP_UI_WORDS or text.startswith("剩余可放置"):
            continue
        # 只看最下面那行名字。卡名上方还有一行阵营 / 职业标签（萨尔贡、莱塔尼亚、突袭…），
        # 4 个字的标签很容易被当成装置牌，必须按行剔掉。
        if cy < y0 + (y1 - y0) * 0.78:
            continue
        name = _match_name(text, catalog)
        if name:
            name_pts.append((cx, cy, name, item["score"], "operator"))
            continue
        # 装置牌（灵巧涡轮手套 / 不屈弹射器）：不是干员，但确实占一格
        if re.fullmatch(r"[\u4e00-\u9fff]{4,8}", text):
            name_pts.append((cx, cy, text, item["score"], "item"))

    # 开店判据必须硬：只认「收起」或真的读到干员名。
    # 装置牌单独不能证明商店开着——准备大厅底栏也有「不搜寻队友」「终极模拟」这种 4~5 字。
    strong = "收起" in normalized or any(p[4] == "operator" for p in name_pts)
    if not strong:
        return False, []

    # 名字去重：同一格偶尔读成「水莎草」「莎草」两条，按 x 近似合并取高分
    merged: list[dict[str, Any]] = []
    for cx, cy, name, score, kind in sorted(name_pts, key=lambda p: -p[3]):
        hit = next((m for m in merged if abs(m["cx"] - cx) < 90), None)
        if hit:
            continue
        merged.append({"cx": cx, "cy": cy, "name": name, "score": score, "kind": kind})

    # 价格去重：同一张卡的价格可能被读两次
    prices: list[dict[str, Any]] = []
    for cx, cy, value, score in sorted(price_pts, key=lambda p: -p[3]):
        hit = next((p for p in prices if abs(p["cx"] - cx) < 90), None)
        if hit:
            continue
        prices.append({"cx": cx, "cy": cy, "price": value, "score": score})

    # 以名字为主干建列；没有名字的卡（读不出字）只在有价格时补一列占位
    columns: list[dict[str, Any]] = [dict(m) for m in merged]
    for p in prices:
        if any(abs(c["cx"] - p["cx"]) < 150 for c in columns):
            continue
        columns.append({"cx": p["cx"] - 100, "cy": p["cy"], "name": None, "score": p["score"], "kind": "unknown"})

    columns.sort(key=lambda c: c["cx"])
    kept: list[dict[str, Any]] = []
    for col in columns:
        best = None
        for p in prices:
            if not (col["cy"] - 340 <= p["cy"] <= col["cy"] - 90):
                continue
            distance = abs(p["cx"] - col["cx"])
            if distance > 150:
                continue
            if best is None or distance < best[0]:
                best = (distance, p)
        col["price"] = best[1]["price"] if best else None
        if col["name"] is None and col["price"] is None:
            continue
        kept.append(col)

    out = [
        {
            "slot": index,
            "name": col["name"] or "未读清",
            "kind": col["kind"],
            "price": col["price"],
            "score": round(float(col["score"]), 3),
        }
        for index, col in enumerate(kept, start=1)
    ]
    # 开店信号强（收起 / 干员名）就算开着；只是没读到格子时给出空列表。
    return True, out


def _level(frame, engine, w: int, h: int) -> tuple[int | None, int | None]:
    # 左下角调度中心：LEVEL 标签 + 等级 + 升级按钮。等级数字是艺术字，
    # 先找到 LEVEL 标签，再把它上方的小块放大单独 OCR，避免整块区域读不出来。
    crop = frame[int(h * 0.55): h, 0: int(w * 0.32)]
    texts = _ocr(engine, crop)
    label_text = "".join(item["text"] for item in texts)
    if "LEVEL" not in label_text.upper() and "升级" not in label_text:
        return None, None
    level_label = next((item for item in texts if "LEVEL" in item["text"].upper()), None)
    if level_label is not None:
        x1 = max(0, int(level_label["x"] - 40))
        x2 = min(crop.shape[1], int(level_label["x"] + level_label["w"] + 40))
        y1 = max(0, int(level_label["y"] - 100))
        y2 = max(y1 + 1, int(level_label["y"] - 20))
        small = crop[y1:y2, x1:x2]
        if small.size:
            small = cv2.resize(small, None, fx=3, fy=3, interpolation=cv2.INTER_CUBIC)
            for item in _ocr(engine, small):
                text = item["text"].strip()
                if re.fullmatch(r"[1-9][0-9]?", text):
                    value = int(text)
                    if 1 <= value <= 99:
                        return value, None
    return None, None


def read_economy(
    frame,
    engine,
    *,
    round_value: int | None = None,
    data_path: str | Path | None = None,
    catalog: list[str] | None = None,
) -> dict[str, Any]:
    h, w = frame.shape[:2]
    names = catalog if catalog is not None else load_catalog(data_path)
    money = _money(frame, engine, w, h)
    remaining = _remaining(frame, engine, w, h)
    shop_open, cards = _shop(frame, engine, w, h, names)
    level, upgrade_cost = _level(frame, engine, w, h)
    income = next_income(round_value, data_path)
    return {
        "at": int(time.time() * 1000),
        "available": True,
        "round": round_value,
        "gold": money,
        "incomeNext": income,
        "nextGold": (money + income) if money is not None and income is not None else None,
        "level": level,
        "upgradeCost": upgrade_cost,
        "remainingDeploy": remaining,
        "shopOpen": shop_open,
        "shop": cards,
        "source": "ws_economy",
        "note": "只读商店画面；读不到的数字保持 null。",
    }


def enabled() -> bool:
    """助手总开关 + 经济特性都开时才让读屏进程顺带跑 OCR。"""
    try:
        cfg = json.loads((BUS / "assistant-config.json").read_text(encoding="utf-8"))
        return bool(cfg.get("enabled")) and bool((cfg.get("features") or {}).get("economy"))
    except Exception:
        return False


def data_path() -> Path:
    try:
        cfg = json.loads((BUS / "assistant-config.json").read_text(encoding="utf-8"))
        value = cfg.get("dataPath")
        return Path(value) if value else DEFAULT_DATA_PATH
    except Exception:
        return DEFAULT_DATA_PATH


def write_economy(state: dict[str, Any]) -> None:
    ECONOMY_FILE.parent.mkdir(parents=True, exist_ok=True)
    tmp = ECONOMY_FILE.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(ECONOMY_FILE)


def main() -> int:
    import argparse
    import sys

    sys.path.insert(0, r"D:\AI-Backup\pat")
    import ws_pipeline as W

    ap = argparse.ArgumentParser(description="A1 商店 / 资金只读识别")
    ap.add_argument("--frame", required=True, help="PNG/JPG 帧路径")
    ap.add_argument("--round", type=int, default=None)
    ap.add_argument("--data", default=None)
    ap.add_argument("--out", default=None)
    args = ap.parse_args()
    frame = cv2.imread(args.frame)
    if frame is None:
        print("读不到帧")
        return 1
    engine = W.Feed().sw.ENGINE
    state = read_economy(frame, engine, round_value=args.round, data_path=args.data or DEFAULT_DATA_PATH)
    print(json.dumps(state, ensure_ascii=False, indent=2))
    if args.out:
        Path(args.out).write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
