"""从「卫戍协议助手」的出怪数据里查某回合可能来什么（按怪组 + 数量汇总）。

数据：<助手安装目录>\\data\\garrison_spawns.json
上游：路标档案馆出怪预览 + Kengxxiao/ArknightsGameData

用法：
  python ws_spawns.py                    # 1~13 回合概览
  python ws_spawns.py --round 13         # 第 13 回合明细
  python ws_spawns.py --round 13 --json  # 给程序用的结构化结果
"""
from __future__ import annotations

import argparse
import collections
import io
import json
import sys
from pathlib import Path

sys.stdout.reconfigure(encoding="utf-8")

SPAWNS = Path(
    r"D:\高效雅雅·卫戍协议助手 版本 1.3.6\StrongholdAssistant\data\garrison_spawns.json"
)
DEFAULT_MODE = "标准模拟"


def load(path: Path = SPAWNS) -> dict:
    if not path.exists():
        raise FileNotFoundError(f"找不到出怪数据：{path}")
    return json.load(io.open(path, encoding="utf-8"))


def enemy_names(data: dict) -> dict[str, str]:
    out = {}
    for key, value in (data.get("enemies") or {}).items():
        if isinstance(value, dict):
            out[key] = value.get("name") or key
    return out


def name_of(names: dict[str, str], key: str) -> str:
    if key in names:
        return names[key]
    for known, label in names.items():
        if known.endswith(key) or key.endswith(known):
            return label
    return key.replace("enemy_", "")


def groups_of_round(data: dict, rnd: int) -> list[dict]:
    return (data.get("rounds") or {}).get(str(rnd), []) or []


def describe_round(data: dict, rnd: int, top: int = 4) -> dict:
    """汇总这一回合的候选怪组：类型、概率、段数、总只数、主要敌人。"""
    names = enemy_names(data)
    groups = groups_of_round(data, rnd)
    rows = []
    totals = collections.Counter()
    for g in groups:
        acts = g.get("acts") or []
        total = sum(int(a.get("count") or 0) for a in acts)
        enemies = collections.Counter(
            name_of(names, a.get("enemy") or "") for a in acts if a.get("enemy")
        )
        totals.update(enemies)
        rows.append(
            {
                "name": g.get("name"),
                "type": g.get("type"),
                "flying": bool(g.get("flying")),
                "prob": g.get("prob"),
                "segments": len(acts),
                "count": total,
                "mainEnemies": [f"{n}×{c}" for n, c in enemies.most_common(4)],
            }
        )
    rows.sort(key=lambda r: (r["prob"] or 0, r["count"]), reverse=True)

    fly = [r for r in rows if r["flying"]]
    land = [r for r in rows if not r["flying"]]
    parts = [f"第{rnd}回合"]
    if rows:
        parts.append(f"候选怪组 {len(rows)} 个（飞行 {len(fly)} / 地面 {len(land)}）")
        if fly:
            parts.append("飞行核心：" + "、".join(r["name"] for r in fly[:3]))
        if land:
            parts.append("地面核心：" + "、".join(r["name"] for r in land[:3]))
        heavy = rows[0]
        parts.append(f"最大一波约 {heavy['count']} 只")
    else:
        parts.append("数据里没有这一回合")

    return {
        "round": rnd,
        "sentence": "，".join(parts),
        "groups": rows,
        "enemyTotals": [f"{n}×{c}" for n, c in totals.most_common(8)],
    }


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--round", type=int, default=0)
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--top", type=int, default=4)
    ap.add_argument("--path", default=str(SPAWNS))
    args = ap.parse_args()

    data = load(Path(args.path))
    rounds = sorted(int(k) for k in (data.get("rounds") or {}).keys())

    if args.round:
        info = describe_round(data, args.round)
        if args.json:
            print(json.dumps(info, ensure_ascii=False, indent=2))
            return 0
        print(info["sentence"])
        for row in info["groups"][: args.top]:
            prob = row["prob"]
            prob_s = f"{prob*100:.0f}%" if isinstance(prob, (int, float)) else "?"
            print(f"  · [{row['type']:<6}] {row['name']:<14} 概率{prob_s:<5} "
                  f"{row['segments']}段/{row['count']}只  主要：{'、'.join(row['mainEnemies'])}")
        if info["enemyTotals"]:
            print("  合计出现最多：" + "、".join(info["enemyTotals"]))
        return 0

    for rnd in rounds:
        print(describe_round(data, rnd)["sentence"])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
