# -*- coding: utf-8 -*-
"""生成敌人分类目录 assistant\\data\\enemy_catalog.json。

依据（全部是本地已有数据，不抓 PRTS）：
- enemies.json              卫戍协议敌人名单（313 条）
- enemy_database.json       游戏数据（applyWay / motion / rangeRadius，313 个 id 全覆盖）
- garrison_spawns.json      出怪表派生物（range>0 表示会远程，用来交叉核对）
- bounties.json             悬赏名单（enemyName）
- bosses.json               领袖名单

规则：
- 远程 = applyWay 为 RANGED 或 ALL（ALL 是既能近战也能远程）
- 飞行 = motion 为 FLY
- 高强 = 人工挑的 12 个，写在 HIGH_THREAT 里，改名单只改这一处
- 悬赏 = bounties.json 的 enemyName，运行时只用于“跳过提醒”，面板照常展示

用法：
    python build_enemy_catalog.py           # 生成
    python build_enemy_catalog.py --check    # 只打印统计，不写文件
"""
from __future__ import annotations

import argparse
import collections
import json
import time
from pathlib import Path

DATA = Path(__file__).resolve().parent
OUT = DATA / "enemy_catalog.json"

# 高强怪：报具体名字。挑的是“血厚 / 漏了会疼 / 出现就得看一眼”的，不塞领袖（领袖另有 bosses.json）。
# 判断依据：本地 enemies.json 的血量、db 的攻击方式、卫戍协议里成波出现的精英。
HIGH_THREAT = [
    ("“碎铳之簧”", "250 万血，远程，整局最硬的精英"),
    ("“破胄之锤”", "25 万血，飞行，冲后排"),
    ("“斩胄之剑”", "24 万血，飞行，和破胄之锤成对"),
    ("冲击之械", "12 万血，飞行"),
    ("愧悔魂灵圣杯", "10 万血，飞行"),
    ("假想敌：弦", "8.5 万血，远程"),
    ("“萨科塔昂首”", "8 万血，飞行"),
    ("神勇的帕拉杜利斯", "4.4 万血，近战精英"),
    ("重装五十夫长", "4 万血，近战精英"),
    ("威龙", "3 万血，飞行且远程"),
    ("“帝国的甲胄”", "3 万血，远近都能打"),
    ("粉碎攻坚组长", "2 万血，攻击范围 2.5"),
]

# OCR 常错的字，按“读到的 -> 正确的”写。只放真的会混的，不放同义。
ALIASES = {
    "暴鸽": "暴鸰",
    "暴鸽鸰": "暴鸰",
}


def load(path: Path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return default


def mv(value):
    """游戏数据里的字段都包了一层 {m_defined, m_value}。"""
    if isinstance(value, dict):
        return value.get("m_value")
    return value


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--check", action="store_true", help="只打印统计，不写文件")
    args = ap.parse_args()

    enemies = load(DATA / "enemies.json", [])
    db = load(DATA / "enemy_database.json", {})
    spawns = load(DATA / "garrison_spawns.json", {}).get("enemies") or {}
    bounties = load(DATA / "bounties.json", [])
    bosses = load(DATA / "bosses.json", {}).get("bosses") or []

    raw_db = {}
    for item in db.get("enemies") or []:
        key = str(item.get("Key") or "")
        first = (item.get("Value") or [{}])[0]
        raw_db[key] = first.get("enemyData") or {}

    ranged, flying, no_attack = set(), set(), set()
    missing_db = []
    for enemy in enemies:
        name = str(enemy.get("name") or "").strip()
        if not name:
            continue
        row = raw_db.get(str(enemy.get("id") or ""))
        if not row:
            missing_db.append(name)
            continue
        way = str(mv(row.get("applyWay")) or "").upper()
        motion = str(mv(row.get("motion")) or "").upper()
        radius = mv(row.get("rangeRadius"))
        if motion == "FLY":
            flying.add(name)
        if way in ("RANGED", "ALL"):
            ranged.add(name)
        elif way == "MELEE":
            continue
        else:
            # NONE：不主动攻击（自爆、装置、纯机制怪）。攻击范围大于 0 的也先不并进远程，
            # 免得把“自爆半径”当成“会远程打人”。
            no_attack.add(name)

    # 交叉核对：出怪表 range>0 但库判近战的，只记进 stats，用来发现口径漂移。
    disagree = []
    for info in spawns.values():
        name = str(info.get("name") or "").strip()
        if not name or name in ranged:
            continue
        if (info.get("range") or 0) > 0:
            disagree.append(name)

    bounty_names = {str(b.get("enemyName") or "").strip() for b in bounties if b.get("enemyName")}
    leader_names = set()
    for boss in bosses:
        if not isinstance(boss, dict):
            continue
        if boss.get("name"):
            leader_names.add(str(boss["name"]).strip())
        for alias in boss.get("aliases") or []:
            if str(alias).strip():
                leader_names.add(str(alias).strip())

    high = [{"name": n, "why": w} for n, w in HIGH_THREAT if n not in bounty_names]
    high_skipped = [n for n, _ in HIGH_THREAT if n in bounty_names]

    payload = {
        "_note": "自动生成，别手改；改名单改 build_enemy_catalog.py 里的 HIGH_THREAT / ALIASES。",
        "generatedAt": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "sources": [
            "enemies.json",
            "enemy_database.json",
            "garrison_spawns.json",
            "bounties.json",
            "bosses.json",
        ],
        "rules": {
            "ranged": "applyWay 为 RANGED 或 ALL",
            "flying": "motion 为 FLY",
            "highThreat": "人工名单，见 HIGH_THREAT",
            "bounty": "bounties.json 的 enemyName，只用于跳过提醒",
        },
        "highThreat": high,
        "ranged": sorted(ranged),
        "flying": sorted(flying),
        "bounty": sorted(bounty_names),
        "bountyOnly": sorted(bounty_names - {str(e.get('name') or '').strip() for e in enemies}),
        "leaders": sorted(leader_names),
        "aliases": ALIASES,
        "stats": {
            "enemies": len(enemies),
            "ranged": len(ranged),
            "flying": len(flying),
            "bounty": len(bounty_names),
            "bountyOnly": sorted(bounty_names - {str(e.get('name') or '').strip() for e in enemies}),
            "highThreat": len(high),
            "highThreatSkippedByBounty": high_skipped,
            "noAttack": sorted(no_attack),
            "missingInDatabase": missing_db,
            "spawnRangeDisagree": sorted(set(disagree)),
        },
    }

    print(f"敌人 {len(enemies)}｜远程 {len(ranged)}｜飞行 {len(flying)}｜悬赏 {len(bounty_names)}｜高强 {len(high)}")
    print(f"库缺失 {len(missing_db)}｜不攻击 {len(no_attack)}｜出怪表口径不一致 {len(set(disagree))}｜高强被悬赏挡掉 {high_skipped}")
    if args.check:
        print(json.dumps(payload["stats"], ensure_ascii=False, indent=2)[:3000])
        return 0

    OUT.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"写入 {OUT}（{OUT.stat().st_size} bytes）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
