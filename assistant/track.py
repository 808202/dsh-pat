# -*- coding: utf-8 -*-
"""阵容卡跟踪：把 lineup.json 的目标 / 想抓 / 阶段关键卡，对到商店卡上。

口径参考 高效雅雅 1.3.6 的 HostApi.Shop.cs（RecomputeTracking / UpdateShopTracking）：
- tracked：方案里想抓的人，商店里出现就标“要买”
- key：阶段里标了关键的卡（或 priority 装备），标“关键”
- secondary：目标盟约的候选干员（没上场、没被 ban），标“候选”
这里只摆事实，不判断该不该买。
"""

import json
import time
from pathlib import Path

ROOT = Path(r"D:\AI-Backup\pat")
DATA = ROOT / "assistant" / "data"
BUS = ROOT / "bus"


def _load_json(path: Path, default=None):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return default


def load_catalog():
    ops = _load_json(DATA / "operators.json", {}) or {}
    covs = _load_json(DATA / "covenants.json", {}) or {}
    equipment = _load_json(DATA / "equipment.json", {}) or {}
    return ops.get("operators") or [], covs, equipment


def core_names(covenants_data) -> set[str]:
    """SEASON 盟约（核心）名。"""
    names = set()
    for c in covenants_data.get("covenants") or []:
        if str(c.get("bondType") or "").upper() == "SEASON":
            names.add(str(c.get("name") or "").strip())
    return names


def _split_target(target) -> list[str]:
    if not target:
        return []
    if isinstance(target, list):
        raw = [str(x) for x in target]
    else:
        raw = str(target).replace("/", "、").replace("·", "、").split("、")
    return [x.strip() for x in raw if x.strip()]


def compute(lineup: dict, owned: set[str] | None = None, banned: set[str] | None = None) -> dict:
    ops, covs, equipment = load_catalog()
    owned = owned or set()
    banned = banned or set()
    targets = _split_target((lineup or {}).get("target"))

    tracked = [str(x).strip() for x in (lineup or {}).get("tracked") or [] if str(x).strip()]
    stage_keys: list[str] = []
    for stage in (lineup or {}).get("stages") or []:
        if not isinstance(stage, dict):
            continue
        for m in stage.get("members") or []:
            if isinstance(m, dict) and m.get("key") and m.get("name"):
                stage_keys.append(str(m["name"]))
            elif isinstance(m, str):
                stage_keys.append(m)
    key_names = list(dict.fromkeys(stage_keys))

    secondary = []
    if targets:
        want = set(targets)
        for op in ops:
            name = str(op.get("name") or "")
            if not name or name in key_names or name in owned:
                continue
            bonds = set(map(str, (op.get("coreCovenants") or []) + (op.get("additionalCovenants") or [])))
            usable = (bonds & want) - banned
            if usable:
                secondary.append(name)

    equip_keys = []
    for stage in (lineup or {}).get("stages") or []:
        if not isinstance(stage, dict):
            continue
        for e in stage.get("equipment") or []:
            if isinstance(e, dict) and e.get("priority") and e.get("name"):
                equip_keys.append(str(e["name"]))

    return {
        "targets": targets,
        "tracked": tracked,
        "keyNames": list(dict.fromkeys(key_names + equip_keys)),
        "trackedAll": list(dict.fromkeys(tracked + key_names + equip_keys)),
        "secondary": secondary,
    }


def annotate(cards: list[dict], plan: dict) -> list[dict]:
    keys = set(plan["keyNames"])
    need = set(plan["trackedAll"])
    sec = set(plan["secondary"])
    out = []
    for card in cards or []:
        name = str(card.get("name") or "")
        c = dict(card)
        c["key"] = name in keys
        c["need"] = name in need
        c["secondary"] = name in sec and not c["need"]
        out.append(c)
    return out


def refresh_shop(shop_path: Path | None = None, lineup_path: Path | None = None, out_path: Path | None = None) -> dict:
    """读已有 shop.json / lineup.json，打好标记后写回。供面板和陪玩文案共用。"""
    shop_path = shop_path or BUS / "shop.json"
    lineup_path = lineup_path or BUS / "lineup.json"
    out_path = out_path or shop_path
    shop = _load_json(shop_path, {}) or {}
    lineup = _load_json(lineup_path, {}) or {}
    banned_raw = _load_json(BUS / "banned.json", {}) or {}
    banned = set(banned_raw.get("coreBanned") or []) | set(banned_raw.get("additionalBanned") or [])
    plan = compute(lineup, banned=banned)
    cards = annotate(shop.get("cards") or [], plan)
    payload = dict(shop) | {"cards": cards, "tracking": plan, "markedAt": time.strftime("%Y-%m-%dT%H:%M:%S")}
    out_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    return payload


if __name__ == "__main__":
    p = refresh_shop()
    hit = [f"{c['slot']}:{c['name']}" for c in p["cards"] if c.get("need")]
    print("目标:", p["tracking"]["targets"])
    print("商店命中:", hit or "无")
