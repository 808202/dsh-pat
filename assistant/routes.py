# -*- coding: utf-8 -*-
"""出怪路线：移植自 高效雅雅 1.3.6 的 BoardRouteStore.cs / HostApi.BoardRoutes.cs（Apache-2.0）。

数据都在 data/garrison_routes.json：
- battles：模式 → 回合 → [{bossId, level}]，普通回合只有一个关卡；首领回合按 bossId 选。
- maps：地图 id → {walkable, bossWalkable, levels}；levels[关卡] → {routes, bossSpots}。
- routes[].motion 是 walk/fly，segments 是 0.5 步进的格点折线，count 是这一波的数量。

这里做的是“面板版”：只给格坐标和可行走格，不投到游戏屏幕（投影留给覆盖层）。
按本回合敌人名单过滤 motion；飞行路线带 enemies 时再精确到具体路线：
名单里有飞行怪就留对应 fly、有地面怪就留 walk，首领路线始终保留。
"""

from __future__ import annotations

import json
from pathlib import Path

DATA = Path(__file__).resolve().parent / "data"
ROUTES_PATH = DATA / "garrison_routes.json"
SPAWNS_PATH = DATA / "garrison_spawns.json"
ROUTE_ENEMIES_PATH = DATA / "garrison_route_enemies.json"

_CACHE = {}


def _routes_data():
    if "routes" not in _CACHE:
        _CACHE["routes"] = json.loads(ROUTES_PATH.read_text(encoding="utf-8"))
    return _CACHE["routes"]


def _spawns_data():
    if "spawns" not in _CACHE:
        _CACHE["spawns"] = json.loads(SPAWNS_PATH.read_text(encoding="utf-8"))
    return _CACHE["spawns"]


def _route_enemies_data():
    """关卡 -> 飞行路线 -> 出怪动作；由官方关卡原始数据生成，见 garrison_route_enemies.json。"""
    if "route_enemies" not in _CACHE:
        try:
            _CACHE["route_enemies"] = json.loads(ROUTE_ENEMIES_PATH.read_text(encoding="utf-8"))
        except Exception:
            _CACHE["route_enemies"] = {"levels": {}}
    return _CACHE["route_enemies"]


def _segments_key(route: dict):
    out = []
    for seg in route.get("segments") or []:
        out.append(tuple((round(float(p.get("col") or 0), 3), round(float(p.get("row") or 0), 3)) for p in seg))
    return tuple(out)


def _merge_enemies(entries: list[dict]) -> list[dict]:
    """同一条几何路线上的多个出怪动作按名字合并数量，保留首次出现顺序。"""
    merged: dict[str, dict] = {}
    for entry in entries:
        for enemy in entry.get("enemies") or []:
            name = str(enemy.get("name") or enemy.get("id") or "")
            if not name:
                continue
            item = merged.setdefault(name, {"id": enemy.get("id"), "name": name, "count": 0})
            item["count"] += int(enemy.get("count") or 0)
    return list(merged.values())


def _attach_route_enemies(view_obj: dict) -> dict:
    """给飞行路线补上“这条路线实际会走哪些怪”，供覆盖层按路线标注。"""
    entries = (_route_enemies_data().get("levels") or {}).get(str(view_obj.get("level") or "")) or []
    if not entries:
        return view_obj
    routes = []
    for route in view_obj.get("routes") or []:
        item = dict(route)
        if item.get("motion") == "fly" and not item.get("boss"):
            key = _segments_key(item)
            found = [e for e in entries if tuple(tuple(tuple(p) for p in seg) for seg in e.get("segments") or []) == key]
            if not found:
                # APPEAR/DISAPPEAR 拆分时，用第一条完整段兜底。
                found = [e for e in entries if (e.get("segments") or []) and key and
                         tuple(tuple(p) for p in e["segments"][0]) == key[0]]
            if found:
                item["enemies"] = _merge_enemies(found)
                item["enemyNames"] = [e["name"] for e in item["enemies"]]
                item["flyRouteIndices"] = [i for e in found for i in (e.get("indices") or [])]
        routes.append(item)
    out = dict(view_obj)
    out["routes"] = routes
    return out


def enemy_motion(name: str) -> str | None:
    """按敌人显示名判断 walk / fly；查不到返回 None。"""
    spawns = _spawns_data()
    hit = spawns.get("enemies", {}).get(name)
    if isinstance(hit, dict) and "flying" in hit:
        return "fly" if hit["flying"] else "walk"
    for key, item in spawns.get("enemies", {}).items():
        if isinstance(item, dict) and str(item.get("name") or "") == name:
            return "fly" if item.get("flying") else "walk"
    return None


def mode_names() -> dict[str, str]:
    """中文模式名 → 模式 id，例如 终极模拟 → mode_multi_abyss。"""
    return {str(k): str(v) for k, v in (_spawns_data().get("modes") or {}).items()}


_ENGINE = None


def _ocr_engine():
    global _ENGINE
    if _ENGINE is None:
        from shared_ocr import get_engine

        _ENGINE = get_engine()
    return _ENGINE


def read_mode(img_bgr, ocr=None) -> dict:
    """读左上角的模式名（如“终极模拟”），返回 {"cn","mode"}；读不到为 None。

    雅雅用 GameMode 识别同一块标题；这里只做名字匹配，宁缺勿错。
    ocr 可传 MaaEngine / MAA 形状的调用方，陪玩主循环里就不用再加载 RapidOCR。
    """
    import cv2
    import numpy as np

    h, w = img_bgr.shape[:2]
    s = min(w / 1920.0, h / 1080.0)
    crop = img_bgr[int(36 * s) : int(120 * s), int(80 * s) : int(620 * s)]
    gray = cv2.cvtColor(crop, cv2.COLOR_BGR2GRAY)
    gray = cv2.resize(gray, None, fx=2, fy=2, interpolation=cv2.INTER_CUBIC)
    engine = ocr or _ocr_engine()
    res, _ = engine(np.stack([gray] * 3, axis=-1))
    text = "".join(str(line[1]) for line in (res or []) if len(line) >= 3)
    text = "".join(text.split())
    names = mode_names()
    for cn, mode in names.items():
        if cn and cn in text:
            return {"cn": cn, "mode": mode}
    return {"cn": None, "mode": None, "raw": text}


def boss_id_from_name(name: str | None) -> str | None:
    """首领显示名 / 别名 → 路线数据里的 bossId（如 矩兽 → boss_17）。"""
    if not name:
        return None
    bosses = json.loads((DATA / "bosses.json").read_text(encoding="utf-8")).get("bosses") or []
    enemy_id = None
    for b in bosses:
        if b.get("name") == name or name in (b.get("aliases") or []):
            enemy_id = b.get("enemyId")
            break
    if not enemy_id:
        return None
    for boss_id, eid in _routes_data().get("bossIds", {}).items():
        if eid == enemy_id:
            return boss_id
    return None


def is_boss_round(round_no: int, solo: bool, mode: str | None = None) -> bool:
    data = _routes_data()
    key = mode or ("mode_single_20" if solo else "mode_multi_normal")
    battles = data["battles"].get(key, {}).get(str(round_no))
    return bool(battles) and any(b.get("bossId") for b in battles)


def view(map_id: str, round_no: int, solo: bool = True, boss_id: str | None = None, mode: str | None = None):
    """对应 BoardRouteStore.View：给地图 + 回合，返回可画的小棋盘与路线。"""
    data = _routes_data()
    key = mode or ("mode_single_20" if solo else "mode_multi_normal")
    map_data = data["maps"].get(map_id)
    if not map_data:
        return {"available": False, "state": "map_unknown", "note": "地图未认出来", "mapId": map_id, "round": round_no}

    battles = data["battles"].get(key)
    if not battles:
        return {"available": False, "state": "mode_unknown", "note": "模式未定", "mapId": map_id, "round": round_no, "mode": key}
    rows = battles.get(str(round_no))
    if not rows:
        return {"available": False, "state": "level_unknown", "note": "本回合关卡未找到", "mapId": map_id, "round": round_no, "mode": key}

    boss = any(b.get("bossId") for b in rows)
    level = None
    if boss:
        if boss_id is None:
            return {"available": False, "state": "boss_pending", "note": "首领未确认", "mapId": map_id, "round": round_no,
                    "mode": key, "boss": True}
        # 先在全部模式里按 bossId 找；优先同 solo 后缀（_s），找不到再退一步。
        fallback = None
        for mode_rows in data["battles"].values():
            for b in mode_rows.get(str(round_no)) or []:
                if not b.get("bossId") or data["bossIds"].get(b["bossId"]) != boss_id:
                    continue
                if b["level"].endswith("_s") == solo:
                    level = b["level"]
                    break
                fallback = fallback or b["level"]
            if level:
                break
        level = level or fallback
    else:
        level = rows[0]["level"]

    if not level:
        return {"available": False, "state": "level_unknown", "note": "本回合关卡未找到", "mapId": map_id, "round": round_no, "mode": key, "boss": boss}

    entry = (map_data.get("levels") or {}).get(level)
    if not entry:
        return {"available": False, "state": "level_unknown", "note": "本回合关卡未找到", "mapId": map_id, "round": round_no, "mode": key, "boss": boss}

    return _attach_route_enemies({
        "available": True,
        "state": "ok",
        "mapId": map_id,
        "round": round_no,
        "solo": solo,
        "mode": key,
        "level": level,
        "boss": boss,
        "walkable": map_data.get("walkable") or [],
        "bossWalkable": map_data.get("bossWalkable") or [],
        "routes": entry.get("routes") or [],
        "bossSpots": entry.get("bossSpots") or [],
        "note": "只给格坐标；投影到游戏画面属于覆盖层，另做。",
    })


def filter_motions(view_obj: dict, enemy_names: list[str]) -> dict:
    """按本回合敌人名单过滤 walk/fly，并尽量精确到飞行路线的出怪种类。

    飞行路线数据带 enemies 时，只保留“名单里至少有一种怪会走”的路线；
    名单不认识或一条都对不上时退回按 motion 过滤，避免误把整类飞行路线藏掉。
    """
    routes = view_obj.get("routes") or []
    motions = {enemy_motion(n) for n in enemy_names if enemy_motion(n)}
    if not motions:
        return view_obj
    names = {str(n).strip() for n in enemy_names if str(n).strip()}
    kept = []
    removed = []
    hidden_fly_routes = []
    fly_routes = [r for r in routes if not r.get("boss") and r.get("motion") == "fly"]
    fly_with_enemies = [r for r in fly_routes if r.get("enemies")]
    for r in routes:
        if r.get("boss"):
            kept.append(r)
            continue
        if r.get("motion") == "fly" and r.get("enemies") and fly_with_enemies:
            matched = [e for e in (r.get("enemies") or []) if str(e.get("name") or "") in names]
            if matched:
                item = dict(r)
                item["matchedEnemies"] = matched
                kept.append(item)
            else:
                removed.append(r)
                hidden_fly_routes.append(r)
            continue
        if r.get("motion") in motions:
            kept.append(r)
        else:
            removed.append(r)
    # 名单里的飞行怪一个都对不上时，退回按 motion 保留整类，避免 OCR 别名导致路线全空。
    if fly_with_enemies and "fly" in motions and not any(
        r.get("motion") == "fly" and not r.get("boss") for r in kept
    ):
        kept = [r for r in routes if r.get("boss") or r.get("motion") in motions]
        removed = [r for r in routes if not (r.get("boss") or r.get("motion") in motions)]
        hidden_fly_routes = []
    out = dict(view_obj)
    out["routes"] = kept
    out["motionFilter"] = sorted(motions)
    if removed:
        hidden = {str(r.get("motion")) for r in removed if r.get("motion")}
        if any(r.get("motion") == "fly" and not r.get("boss") for r in kept):
            hidden.discard("fly")
        if hidden:
            out["hiddenMotions"] = sorted(hidden)
    if hidden_fly_routes:
        out["hiddenFlyRoutes"] = len(hidden_fly_routes)
        out["hiddenFlyEnemies"] = sorted({str(e.get("name") or "") for r in hidden_fly_routes for e in (r.get("enemies") or [])} - {""})
    out["note"] = "路线已按本回合敌人名单过滤（飞行路线精确到出怪种类；boss 路线始终保留）。"
    return out


def render_png(view_obj: dict, out_path: str | Path, cell: int = 40):
    """把格坐标路线画成小图，供验收与简报使用（面板用 SVG，不依赖它）。"""
    import cv2
    import numpy as np

    walkable = view_obj.get("walkable") or []
    if not walkable:
        raise ValueError("没有 walkable")
    rows, cols = len(walkable), len(walkable[0])
    img = np.full((rows * cell + 20, cols * cell + 20, 3), (24, 26, 30), np.uint8)
    for r in range(rows):
        for c in range(cols):
            x0, y0 = 10 + c * cell, 10 + r * cell
            color = (58, 63, 70) if walkable[r][c] else (32, 34, 38)
            cv2.rectangle(img, (x0, y0), (x0 + cell - 2, y0 + cell - 2), color, -1)
    colors = {"walk": (80, 180, 255), "fly": (255, 210, 120)}
    for route in view_obj.get("routes") or []:
        color = (90, 90, 240) if route.get("boss") else colors.get(route.get("motion"), (200, 200, 200))
        for seg in route.get("segments") or []:
            pts = [(int(10 + (p["col"] + 2) * cell + cell / 2), int(10 + (p["row"] + 0) * cell + cell / 2)) for p in seg]
            for a, b in zip(pts, pts[1:]):
                cv2.line(img, a, b, color, 3 if route.get("boss") else 2)
        if route.get("count"):
            seg = (route.get("segments") or [[]])[0]
            if seg:
                p = seg[0]
                cv2.putText(img, str(route["count"]), (int(10 + (p["col"] + 2) * cell + 4), int(10 + p["row"] * cell + 14)),
                            cv2.FONT_HERSHEY_SIMPLEX, 0.4, color, 1, cv2.LINE_AA)
    for spot in view_obj.get("bossSpots") or []:
        cv2.circle(img, (int(10 + (spot["col"] + 2) * cell + cell / 2), int(10 + spot["row"] * cell + cell / 2)),
                   6, (60, 60, 220), 2)
    cv2.putText(img, f"{view_obj.get('mapId')} R{view_obj.get('round')}", (10, rows * cell + 16),
                cv2.FONT_HERSHEY_SIMPLEX, 0.5, (180, 180, 180), 1, cv2.LINE_AA)
    Path(out_path).write_bytes(cv2.imencode(".png", img)[1].tobytes())
    return out_path


if __name__ == "__main__":
    import argparse

    ap = argparse.ArgumentParser()
    ap.add_argument("--map", required=True)
    ap.add_argument("--round", type=int, required=True)
    ap.add_argument("--solo", action="store_true")
    ap.add_argument("--mode")
    ap.add_argument("--boss")
    ap.add_argument("--enemies", nargs="*", default=[])
    ap.add_argument("--png")
    args = ap.parse_args()

    v = view(args.map, args.round, solo=args.solo, boss_id=args.boss, mode=args.mode)
    if args.enemies:
        v = filter_motions(v, args.enemies)
    print(json.dumps({k: v[k] for k in v if k not in ("walkable", "bossWalkable")}, ensure_ascii=False, indent=2))
    if args.png and v.get("available"):
        print("写出", render_png(v, args.png))
