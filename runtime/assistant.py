"""A1 助手模式：把 snapshot / events / 商店 OCR 派生给面板看的 assistant.json。

这个文件不截屏、不 OCR、不调用模型，也不向游戏发任何输入。
它是“陪玩主线”旁边的只读支线：面板读它，DSH 不自动读它。

用法：
    python assistant.py --once
    python assistant.py --watch --interval 2
    python assistant.py --status
"""
from __future__ import annotations

import argparse
import json
import os
import time
from datetime import datetime
from pathlib import Path
from typing import Any


HERE = Path(__file__).resolve().parent
BUS = HERE / "bus"
SNAPSHOT = BUS / "snapshot.json"
EVENTS_JSONL = BUS / "events.jsonl"
EVENTS_JSON = BUS / "events.json"
ROLLUPS = BUS / "rollups.jsonl"
STATE = BUS / "assistant.json"
ECONOMY = BUS / "assistant-economy.json"
ECONOMY_LIVE = BUS / "economy.json"
LINEUP = BUS / "lineup.json"
SHOP = BUS / "shop.json"
ENEMY = BUS / "enemy.json"
ROUTES = BUS / "routes.json"
COVENANT = BUS / "covenant.json"
CUSTOM_PICKS = BUS / "custom_picks.json"
STRATEGY = BUS / "strategy.json"
BANNED = BUS / "banned.json"
ROSTER = BUS / "roster.json"
VITALS = BUS / "vitals.json"
RESULT = BUS / "result.json"
FIELD = BUS / "field.json"
CONFIG = BUS / "assistant-config.json"
PID_FILE = BUS / "assistant.pid"

DEFAULT_CONFIG: dict[str, Any] = {
    "enabled": False,
    "panel": False,
    "overlay": {
        "shop": False,
        "routes": False,
        "placement": False,
        "unknown": False,
    },
    "features": {
        "setup": True,
        "covenant": True,
        "economy": True,
        "field": False,
        "enemies": False,
        "placement": False,
        "lineup": True,
        "history": True,
    },
    "port": 8765,
    "dataPath": r"D:\高效雅雅·卫戍协议助手 版本 1.3.6\StrongholdAssistant\data",
}

PHASE_LABELS = {
    "setup": "开局",
    "rest": "休整",
    "mutate": "机变",
    "battle": "战斗",
    "settle": "结算",
    "boss": "BOSS",
    "coop": "协防",
    "unknown": "未知",
}

BATTLE_PHASES = {"battle", "boss", "settle", "coop"}
REST_PHASES = {"rest", "mutate", "setup"}


def _read_json(path: Path, fallback: Any, retries: int = 3) -> Any:
    """读一个可能正在被原子替换的文件；读不到就退回 fallback。"""
    for attempt in range(retries):
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            if attempt < retries - 1:
                time.sleep(0.02)
    return fallback


def _merge_config(raw: dict[str, Any] | None) -> dict[str, Any]:
    cfg = json.loads(json.dumps(DEFAULT_CONFIG, ensure_ascii=False))
    if not isinstance(raw, dict):
        return cfg
    cfg.update({k: v for k, v in raw.items() if k not in ("overlay", "features")})
    for key in ("overlay", "features"):
        if isinstance(raw.get(key), dict):
            cfg[key].update(raw[key])
    cfg["enabled"] = bool(cfg.get("enabled"))
    cfg["panel"] = bool(cfg.get("panel"))
    try:
        cfg["port"] = int(cfg.get("port") or 8765)
    except Exception:
        cfg["port"] = 8765
    return cfg


def load_config() -> dict[str, Any]:
    return _merge_config(_read_json(CONFIG, {}, retries=2))


def _tail_jsonl(path: Path, limit: int, max_bytes: int = 64 * 1024) -> list[dict]:
    if not path.exists() or limit <= 0:
        return []
    try:
        size = path.stat().st_size
        if size <= 0:
            return []
        start = max(0, size - max_bytes)
        with path.open("rb") as fh:
            fh.seek(start)
            raw = fh.read().decode("utf-8", "replace")
        lines = raw.splitlines()
        if start > 0 and lines:
            lines = lines[1:]  # 第一行可能被截断
        out: list[dict] = []
        for line in lines[-limit:]:
            line = line.strip()
            if not line:
                continue
            try:
                item = json.loads(line)
                if isinstance(item, dict):
                    out.append(item)
            except Exception:
                continue
        return out
    except Exception:
        return []


def _event_view(ev: dict) -> dict[str, Any]:
    data = ev.get("data") if isinstance(ev.get("data"), dict) else {}
    raw_round = ev.get("round", data.get("round"))
    safe_round = _safe_round(raw_round)
    text = ev.get("text") or ""
    if ev.get("type") == "round" and safe_round is None:
        text = "回合未知"
    return {
        "at": ev.get("at") or ev.get("t"),
        "round": safe_round,
        "phase": ev.get("phase"),
        "type": ev.get("type"),
        "text": text,
        "importance": ev.get("importance"),
    }


def _recent_events(limit: int = 10) -> list[dict]:
    events = _tail_jsonl(EVENTS_JSONL, limit)
    if events:
        return [_event_view(e) for e in events]
    # 有些旧版本只写 events.json；作为兜底，不让面板空着。
    mirror = _read_json(EVENTS_JSON, [], retries=2)
    if isinstance(mirror, list):
        return [_event_view(e) for e in mirror[-limit:] if isinstance(e, dict)]
    return []


def _safe_round(value: Any) -> int | None:
    try:
        n = int(value)
    except Exception:
        return None
    return n if 1 <= n <= 40 else None


def _phase(snapshot: dict) -> str:
    raw = str(snapshot.get("phase") or "unknown").strip().lower()
    return raw if raw in PHASE_LABELS else "unknown"


def _confidence(phase: str, turn: int | None) -> str:
    if turn is None:
        return "unknown"
    if phase in BATTLE_PHASES:
        return "held"
    if phase in REST_PHASES:
        return "confirmed"
    return "unknown"


def _setup(raw: Any) -> dict[str, Any] | None:
    if not isinstance(raw, dict) or not raw:
        return None
    def names(key: str) -> list[str]:
        value = raw.get(key)
        if isinstance(value, str):
            values = [value]
        elif isinstance(value, list):
            values = value
        else:
            values = []
        out = []
        for item in values:
            name = str(item).strip()
            if name and name not in ("无", "none", "null", "None"):
                out.append(name)
        return out
    def value(key: str) -> str | None:
        raw_value = str(raw.get(key) or "").strip()
        if raw_value in ("", "无", "none", "null", "None"):
            return None
        return raw_value
    return {
        "core": names("core"),
        "extra": names("extra"),
        "boss": value("boss"),
        "training": names("training"),
        "solo": bool(raw.get("solo")) if raw.get("solo") is not None else None,
    }


def _covenants(raw: Any) -> list[dict[str, Any]]:
    if not isinstance(raw, list):
        return []
    out = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or "").strip()
        if not name:
            continue
        try:
            level = int(item.get("level") or 0)
        except Exception:
            level = 0
        try:
            need = int(item["need"]) if item.get("need") is not None else None
        except Exception:
            need = None
        out.append({
            "name": name,
            "level": max(0, level),
            "need": need,
            "active": level > 0,
            "effect": str(item.get("effect") or "").strip(),
        })
    return out


def _covenant_live(now_ms: int, max_age: float = 15.0) -> list[dict[str, Any]]:
    """读 covenant_reader 的 bus\\covenant.json；只在休整页读，过期就不用。"""
    try:
        raw = json.loads(COVENANT.read_text(encoding="utf-8"))
        at = datetime.fromisoformat(str(raw.get("at") or "")).timestamp() * 1000
    except Exception:
        return []
    if now_ms - at > max_age * 1000 or raw.get("skipped"):
        return []
    items = raw.get("items")
    if not isinstance(items, list) or not items:
        return []
    out = []
    for item in items:
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or "").strip()
        if not name:
            continue
        try:
            level = int(item.get("level") or 0)
        except Exception:
            level = 0
        try:
            layers = int(item["layers"]) if item.get("layers") is not None else None
        except Exception:
            layers = None
        out.append({
            "id": str(item.get("id") or ""),
            "name": name,
            "level": max(0, level),
            "layers": layers,
            "need": None,
            "active": level > 0 or bool(layers),
            "effect": "",
            "source": "covenant_reader（雅雅 CovenantBarReader 移植）",
        })
    return out


def _custom_picks(now_ms: int, max_age: float = 600.0) -> dict[str, list[str]] | None:
    try:
        raw = json.loads(CUSTOM_PICKS.read_text(encoding="utf-8"))
        at = datetime.fromisoformat(str(raw.get("at") or "")).timestamp() * 1000
    except Exception:
        return None
    if now_ms - at > max_age * 1000 or not raw.get("isFinal"):
        return None
    out: dict[str, list[str]] = {"5": [], "6": []}
    for card in raw.get("cards") or []:
        if not isinstance(card, dict) or not card.get("name"):
            continue
        tier = str(card.get("tier"))
        if tier in out:
            out[tier].append(str(card["name"]))
    return out


def _roster(now_ms: int, max_age: float = 60.0) -> dict[str, Any] | None:
    try:
        raw = json.loads(ROSTER.read_text(encoding="utf-8"))
        at = datetime.fromisoformat(str(raw.get("at") or "")).timestamp() * 1000
    except Exception:
        return None
    if now_ms - at > max_age * 1000 or not raw.get("cards"):
        return None
    return {"cards": [c.get("name") for c in raw["cards"] if c.get("name")],
            "count": raw.get("count")}


def _bans(now_ms: int, max_age: float = 1800.0) -> dict[str, Any] | None:
    try:
        raw = json.loads(BANNED.read_text(encoding="utf-8"))
        at = datetime.fromisoformat(str(raw.get("at") or "")).timestamp() * 1000
    except Exception:
        return None
    if now_ms - at > max_age * 1000:
        return None
    core, add = raw.get("coreBanned") or [], raw.get("additionalBanned") or []
    if not core and not add:
        return None
    return {"core": core, "additional": add}


def _strategy(now_ms: int, max_age: float = 600.0) -> dict[str, Any] | None:
    try:
        raw = json.loads(STRATEGY.read_text(encoding="utf-8"))
        at = datetime.fromisoformat(str(raw.get("at") or "")).timestamp() * 1000
    except Exception:
        return None
    if now_ms - at > max_age * 1000 or not raw.get("id"):
        return None
    return {"id": raw["id"], "name": raw.get("name"), "score": raw.get("score"),
            "margin": raw.get("margin"), "source": raw.get("source")}


def _last_battle(events: list[dict]) -> dict[str, Any] | None:
    """上一波的开打事件；A1 拿它当“敌人”的临时占位，不冒充本回合情报。"""
    for ev in reversed(events):
        if ev.get("type") != "battle":
            continue
        data = ev.get("data") if isinstance(ev.get("data"), dict) else {}
        hint = data.get("spawn_hint") if isinstance(data.get("spawn_hint"), dict) else {}
        groups = hint.get("groups") if isinstance(hint.get("groups"), list) else []
        return {
            "round": ev.get("round"),
            "sentence": str(hint.get("sentence") or "").strip(),
            "groups": groups[:4],
            "source": "last-battle-event",
        }
    return None


def _history(limit: int = 6) -> list[dict[str, Any]]:
    rows = _tail_jsonl(ROLLUPS, limit)
    out = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        out.append({
            "round": row.get("round"),
            "durationSec": row.get("durationSec"),
            "summary": str(row.get("summary") or "").strip(),
            "perfect": bool(row.get("perfect")),
            "dead": row.get("dead") if isinstance(row.get("dead"), list) else [],
        })
    return out


def _vitals(now_ms: int, max_age: int = 10) -> dict[str, Any]:
    """HUD 生命塔读数；只接受 10 秒内的心跳。"""
    data = _read_json(VITALS, None, retries=2)
    if not isinstance(data, dict):
        return {"available": False, "health": None, "note": "还没有 vitals.json。"}
    try:
        at = time.mktime(time.strptime(str(data.get("at"))[:19], "%Y-%m-%dT%H:%M:%S"))
        age = max(0.0, now_ms / 1000 - at)
    except Exception:
        age = None
    fresh = age is not None and age <= max_age
    return {
        "available": fresh and data.get("health") is not None,
        "health": data.get("health") if fresh else None,
        "ageSec": round(age, 1) if age is not None else None,
        "note": "读自顶栏生命塔；漏怪扣 1。",
    }


def _result(now_ms: int, max_age: int = 900) -> dict[str, Any] | None:
    """结算页读数；15 分钟内有效。"""
    data = _read_json(RESULT, None, retries=2)
    if not isinstance(data, dict):
        return None
    try:
        at = time.mktime(time.strptime(str(data.get("at"))[:19], "%Y-%m-%dT%H:%M:%S"))
        age = max(0.0, now_ms / 1000 - at)
    except Exception:
        age = None
    if age is not None and age > max_age:
        return None
    data = dict(data)
    data["ageSec"] = round(age, 1) if age is not None else None
    return data


def _field(now_ms: int, max_age: int = 10, enabled: bool = True) -> dict[str, Any]:
    """场上认人：只接受 10 秒内的 field.json；没有读数就明确说没有。"""
    if not enabled:
        return {
            "available": False,
            "board": None,
            "operators": [],
            "unknown": 0,
            "count": 0,
            "note": "「场上认人」已停用；面板不再显示小棋盘。",
        }
    data = _read_json(FIELD, None, retries=2)
    if not isinstance(data, dict):
        return {
            "available": False,
            "board": None,
            "operators": [],
            "unknown": 0,
            "note": "还没有 field.json；主画面每 5 秒读一次。",
        }
    try:
        at = time.mktime(time.strptime(str(data.get("at"))[:19], "%Y-%m-%dT%H:%M:%S"))
        age = max(0.0, now_ms / 1000 - at)
    except Exception:
        age = None
    fresh = age is not None and age <= max_age
    cells = data.get("cells") if isinstance(data.get("cells"), list) else []
    operators = []
    for c in cells:
        if not isinstance(c, dict):
            continue
        operators.append({
            "col": c.get("col"),
            "row": c.get("row"),
            "tier": c.get("tier"),
            "name": c.get("name"),
            "score": c.get("score"),
            "source": c.get("source"),
        })
    unknown = sum(1 for c in operators if not c.get("name"))
    return {
        "available": bool(fresh),
        "board": {"mapId": data.get("mapId"), "camera": data.get("camera"),
                  "score": data.get("score"), "gap": data.get("gap")} if fresh else None,
        "operators": operators if fresh else [],
        "unknown": unknown if fresh else 0,
        "count": len(operators) if fresh else 0,
        "ageSec": round(age, 1) if age is not None else None,
        "note": "读自当前棋盘；只报格子/阶级/名字，不判断该不该上。" if fresh else "场上读数超过 10 秒，已不显示。",
    }


def _economy(cfg: dict[str, Any], now_ms: int) -> dict[str, Any]:
    """A1：读 ws_economy 的独立产物，不把 OCR 字段塞进 snapshot。"""
    features = cfg.get("features") or {}
    if not features.get("economy"):
        return {
            "available": False,
            "gold": None,
            "incomeNext": None,
            "nextGold": None,
            "remainingDeploy": None,
            "level": None,
            "upgradeCost": None,
            "shopOpen": False,
            "shop": [],
            "note": "「资金 / 商店」特性未开启。",
        }
    data = _read_json(ECONOMY, None, retries=3)
    if not isinstance(data, dict):
        return {
            "available": False,
            "gold": None,
            "incomeNext": None,
            "nextGold": None,
            "remainingDeploy": None,
            "level": None,
            "upgradeCost": None,
            "shopOpen": False,
            "shop": [],
            "note": "还没有 assistant-economy.json；进商店 / 休整后才会生成。",
        }
    data = dict(data)
    data["available"] = True
    data["source"] = data.get("source") or "ws_economy"
    try:
        data["ageSec"] = round(max(0.0, (now_ms - int(data.get("at"))) / 1000), 1)
    except Exception:
        data["ageSec"] = None
    data.setdefault("shop", [])
    data.setdefault("shopOpen", False)
    data.setdefault("note", "只读商店画面；读不到的数字保持 null。")

    live = _read_json(ECONOMY_LIVE, None, retries=2)
    if isinstance(live, dict):
        try:
            at = time.mktime(time.strptime(str(live.get("at"))[:19], "%Y-%m-%dT%H:%M:%S"))
            fresh = (now_ms / 1000 - at) <= 10
        except Exception:
            fresh = False
        if fresh and live.get("money") is not None:
            old_round = data.get("round")
            live_round = live.get("round")
            if old_round != live_round:
                data["incomeNext"] = None
                data["nextGold"] = None
                data["remainingDeploy"] = None
                data["shop"] = []
            data["gold"] = live.get("money")
            data["level"] = live.get("level")
            data["upgradeCost"] = live.get("upgradeCost")
            data["round"] = live_round or old_round
            data["shopOpen"] = True
            data["source"] = "economy_reader（雅雅 EconomyReader 移植）"
            data["ageSec"] = round(max(0.0, now_ms / 1000 - time.mktime(
                time.strptime(str(live.get("at"))[:19], "%Y-%m-%dT%H:%M:%S"))), 1)
    return data


def _enemies(cfg: dict[str, Any], turn: int | None, now_ms: int) -> dict[str, Any]:
    """本回合敌人名单（enemy.json）+ 路线（routes.json）；两条都只读 15 秒内的新鲜读数。"""
    features = cfg.get("features") or {}
    overlay = cfg.get("overlay") or {}
    out: dict[str, Any] = {
        "available": False,
        "round": turn,
        "groups": [],
        "routes": [],
        "routeMap": None,
        "lastBattle": None,
        "note": "本回合敌人名单还没有读数。",
    }

    def age_ok(payload: dict[str, Any]) -> float | None:
        try:
            at = time.mktime(time.strptime(str(payload.get("at"))[:19], "%Y-%m-%dT%H:%M:%S"))
            return max(0.0, now_ms / 1000 - at)
        except Exception:
            return None

    enemy = _read_json(ENEMY, None, retries=2)
    if isinstance(enemy, dict):
        age = age_ok(enemy)
        if enemy.get("visible") and (age is None or age <= 15):
            out["groups"] = enemy.get("enemies") or []
            out["available"] = bool(out["groups"])
            out["note"] = "读自本回合“敌人”面板；名单没变时沿用上一帧。"

    route = _read_json(ROUTES, None, retries=2)
    if isinstance(route, dict) and overlay.get("routes"):
        age = age_ok(route)
        if age is None or age <= 15:
            out["routeMap"] = route
            if route.get("available"):
                out["routes"] = [
                    {"motion": r.get("motion"), "boss": bool(r.get("boss")), "count": r.get("count"),
                     "segments": r.get("segments") or []}
                    for r in (route.get("routes") or [])
                ]
                out["available"] = True
                out["note"] = route.get("note") or "路线来自 garrison_routes.json。"
            else:
                out["note"] = route.get("note") or "路线数据不可用。"
    return out


def _lineup(cfg: dict[str, Any], economy: dict[str, Any]) -> dict[str, Any]:
    features = cfg.get("features") or {}
    if not features.get("lineup", True):
        return {"available": False, "target": None, "stages": [], "tracked": [], "note": "「阵容追踪」特性未开启。"}
    data = _read_json(LINEUP, None, retries=3)
    if not isinstance(data, dict):
        return {
            "available": False,
            "target": None,
            "stages": [],
            "tracked": [],
            "needsFound": [],
            "note": "还没有 lineup.json；可以写入目标和想抓的干员名。",
        }
    tracked = [str(x) for x in (data.get("tracked") or []) if str(x).strip()]
    stages = data.get("stages") if isinstance(data.get("stages"), list) else []
    shop = economy.get("shop") if isinstance(economy.get("shop"), list) else []
    # 新读屏链路（移植高效雅雅 ShopReader）写出的卡优先；带 key / secondary 标记。
    scan = _read_json(SHOP, None, retries=2)
    scan_cards = scan.get("cards") if isinstance(scan, dict) else None
    if isinstance(scan_cards, list) and scan_cards:
        try:
            scan_at = time.mktime(time.strptime(str(scan.get("at"))[:19], "%Y-%m-%dT%H:%M:%S"))
            scan_age = max(0.0, time.time() - scan_at)
        except Exception:
            scan_age = None
        if scan_age is None or scan_age <= 15:
            shop = scan_cards
            if scan.get("count"):
                economy["shopOpen"] = True
    plan = None
    try:
        import sys

        adir = str(HERE / "assistant")
        if adir not in sys.path:
            sys.path.insert(0, adir)
        import track as _track

        plan = _track.compute(data)
        shop = _track.annotate(shop, plan)
    except Exception:  # 目录/数据缺失时退回纯名字匹配
        for card in shop:
            if isinstance(card, dict):
                card["need"] = bool(card.get("name") and card.get("name") in tracked)
    needs = [card for card in shop if isinstance(card, dict) and card.get("need")]
    economy["shop"] = shop
    if needs:
        economy["shopOpen"] = True
    return {
        "available": True,
        "target": data.get("target"),
        "tracked": tracked,
        "stages": stages,
        "secondary": (plan or {}).get("secondary") or [],
        "needsFound": needs,
        "note": data.get("note") or "本地球队追踪；不改游戏内阵容。",
    }


def build_state(cfg: dict[str, Any] | None = None, now_ms: int | None = None) -> dict[str, Any]:
    cfg = cfg or load_config()
    now_ms = int(now_ms or time.time() * 1000)
    snap = _read_json(SNAPSHOT, {}, retries=3)
    if not isinstance(snap, dict):
        snap = {}

    turn = _safe_round(snap.get("turn"))
    phase = _phase(snap)
    confidence = str(snap.get("turnConfidence") or _confidence(phase, turn))
    snap_at = snap.get("at")
    try:
        age_sec = max(0.0, (now_ms - int(snap_at)) / 1000) if snap_at else None
    except Exception:
        age_sec = None
    live = age_sec is not None and age_sec <= 30

    events = _recent_events(10)
    last_battle = _last_battle(events)

    setup = _setup(snap.get("setup"))
    covenants = _covenants(snap.get("traits"))
    bar = _covenant_live(now_ms)
    if bar:
        covenants = bar
    economy = _economy(cfg, now_ms)
    # 战斗 / 结算期不展示上一帧商店；面板宁可显示“未展开”，也不要把开打前的卡名当成现在还能买。
    if phase in ("battle", "settle", "loss", "result") and economy.get("shopOpen"):
        economy["shopOpen"] = False
        economy["shop"] = []
        economy["note"] = "战斗 / 结算期不展示商店；回整备用最新一帧。"
    # OCR 产物超过 15 秒就标旧；旧数据仍保留资金参考，但不再把卡位当成当前商店。
    if economy.get("ageSec") is not None and economy["ageSec"] > 15:
        economy["stale"] = True
        if economy.get("shopOpen"):
            economy["shopOpen"] = False
            economy["shop"] = []
            economy["note"] = "商店 OCR 已超过 15 秒；旧卡位不再展示，资金仅供参考。"
    lineup = _lineup(cfg, economy)
    custom_picks = _custom_picks(now_ms)
    strategy = _strategy(now_ms)
    banned = _bans(now_ms)
    roster = _roster(now_ms)
    vitals = _vitals(now_ms)
    economy["health"] = vitals.get("health")
    result_info = _result(now_ms)
    # 只在结算/失败/大厅显示上一局结果；新一局开局后不再把旧结算挂在面板上。
    economy["result"] = result_info if phase in ("settle", "result", "loss", "lobby") else None

    if not cfg.get("enabled"):
        status = "off"
    elif not snap:
        status = "no-data"
    elif live:
        status = "live"
    else:
        status = "stale"

    notes: list[str] = []
    if status == "off":
        notes.append("助手模式总开关关闭；这个文件只在开启时更新。")
    elif status == "stale":
        notes.append("快照超过 30 秒没有更新；面板显示的是最后一次读数。")
    elif status == "no-data":
        notes.append("还没有收到 snapshot；先启动读屏 / 进一局。")

    field = _field(now_ms, enabled=bool((cfg.get("features") or {}).get("field")))
    enemies = _enemies(cfg, turn, now_ms)
    enemies["lastBattle"] = last_battle

    return {
        "version": "A1",
        "at": now_ms,
        "generatedAt": datetime.now().astimezone().isoformat(timespec="seconds"),
        "enabled": bool(cfg.get("enabled")),
        "panel": bool(cfg.get("panel")),
        "config": {
            "enabled": bool(cfg.get("enabled")),
            "panel": bool(cfg.get("panel")),
            "overlay": cfg.get("overlay") or {},
            "features": cfg.get("features") or {},
            "port": cfg.get("port"),
            "dataPath": cfg.get("dataPath"),
        },
        "status": status,
        "match": {
            "phase": phase,
            "phaseLabel": PHASE_LABELS.get(phase, "未知"),
            "round": turn,
            "roundConfidence": confidence,
            "live": live,
            "snapshotAt": snap_at,
            "snapshotAgeSec": round(age_sec, 1) if age_sec is not None else None,
            "setup": setup,
            "covenants": covenants,
            "customPicks": custom_picks,
            "strategy": strategy,
            "bannedCovenants": banned,
            "roster": roster,
            "deployCost": snap.get("deployCost"),
            "field": field,
        },
        "economy": economy,
        "vitals": vitals,
        "result": result_info,
        "field": field,
        "enemies": enemies,
        "lineup": lineup,
        "history": _history(6),
        "events": events,
        "source": {
            "snapshot": str(SNAPSHOT),
            "events": str(EVENTS_JSONL),
            "writer": "assistant.py",
            "mode": "A1-readonly",
        },
        "notes": notes,
    }


def write_state(state: dict[str, Any]) -> None:
    BUS.mkdir(parents=True, exist_ok=True)
    tmp = STATE.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, STATE)


def main() -> int:
    ap = argparse.ArgumentParser(description="A1 助手面板派生器（只读，不调模型）")
    ap.add_argument("--once", action="store_true", help="生成一次 assistant.json 后退出")
    ap.add_argument("--watch", action="store_true", help="常驻，按间隔刷新 assistant.json")
    ap.add_argument("--interval", type=float, default=2.0, help="刷新间隔秒，默认 2")
    ap.add_argument("--status", action="store_true", help="打印当前配置 / 状态后退出")
    args = ap.parse_args()

    cfg = load_config()
    if args.status:
        print(json.dumps({
            "config": cfg,
            "state": _read_json(STATE, None, retries=1),
        }, ensure_ascii=False, indent=2))
        return 0

    if args.once:
        state = build_state(cfg)
        if cfg.get("enabled"):
            write_state(state)
            print(f"[assistant] wrote {STATE}")
        else:
            print(json.dumps(state, ensure_ascii=False, indent=2))
        return 0

    if not args.watch:
        ap.print_help()
        return 1

    interval = max(1.0, min(10.0, float(args.interval)))
    print(f"[assistant] watch every {interval:g}s; enabled={cfg.get('enabled')}", flush=True)
    try:
        PID_FILE.write_text(str(os.getpid()), encoding="utf-8")
    except Exception:
        pass
    last_enabled: bool | None = None
    try:
        while True:
            cfg = load_config()
            enabled = bool(cfg.get("enabled"))
            if enabled:
                try:
                    write_state(build_state(cfg))
                except Exception as error:
                    print(f"[assistant] write failed: {type(error).__name__}: {error}", flush=True)
            elif last_enabled is not False:
                print("[assistant] disabled; 不写 assistant.json", flush=True)
            last_enabled = enabled
            time.sleep(interval)
    finally:
        try:
            PID_FILE.unlink(missing_ok=True)
        except Exception:
            pass


if __name__ == "__main__":
    raise SystemExit(main())
