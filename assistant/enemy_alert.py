# -*- coding: utf-8 -*-
"""敌人提醒：把“对面出现了什么”压成一条事实，不判断威胁、不建议打法。

分类规则来自 enemy_catalog.json（自动生成）：
- 领袖      → 报名字（保留原来的 bosses.json 口径）
- 高强怪    → 报名字（12 个人工挑的）
- 飞行单位  → 报类别
- 远程单位  → 报类别
- 悬赏怪    → 不提醒（面板照常展示）
- 自定义    → 报名字（config.names，优先级最高，不受悬赏过滤）

同一只怪命中多类时只报一次（领袖 > 高强 > 飞行 > 远程）；
同一回合里同一类只报一次；名单没变时靠冷却挡住，避免唤醒循环反复叫。

输出 bus\\enemy-alert.json，字段：
    at / atMs / source / categories / names / all / hits / round
dsh-pat 的唤醒循环读 atMs 与 watermark，brief.py 读 categories 与 names。
"""
from __future__ import annotations

import json
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent
BUS = ROOT.parent / "bus"
DATA = ROOT / "data"
CONFIG = BUS / "enemy-alert-config.json"
OUT = BUS / "enemy-alert.json"
CATALOG = DATA / "enemy_catalog.json"

LEADER = "领袖"
HIGH = "高强怪"
FLYING = "飞行单位"
RANGED = "远程单位"
CUSTOM = "关注"

PRIORITY = {LEADER: 4, HIGH: 3, FLYING: 2, RANGED: 1, CUSTOM: 5}

_QUOTES = "“”\"'「」『』‘’" + "《》"


def _load(path: Path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return default


def _norm(name: str) -> str:
    """去掉空白和引号，只用来配对，不拿来显示。"""
    text = str(name or "")
    for ch in _QUOTES:
        text = text.replace(ch, "")
    text = text.replace("：", ":").replace("　", " ")
    return "".join(text.split()).lower()


def _display(name: str) -> str:
    text = str(name or "").strip()
    for ch in _QUOTES:
        text = text.replace(ch, "")
    return "".join(text.split())


def _read_catalog(path: Path) -> dict:
    data = _load(path, {})
    return data if isinstance(data, dict) else {}


class EnemyAlertPublisher:
    """名单命中 + 冷却；同一回合同类只报一次。"""

    def __init__(self, config_path: Path = CONFIG, out_path: Path = OUT, catalog_path: Path = CATALOG):
        self.config_path = config_path
        self.out_path = out_path
        self.catalog_path = catalog_path
        self.last_key = None
        self.last_at = 0.0
        self.round = None
        self.seen: set[tuple[str, str]] = set()
        self._catalog_mtime = None
        self._catalog: dict = {}

    # ---------- 数据 ----------

    def catalog(self) -> dict:
        try:
            mtime = self.catalog_path.stat().st_mtime
        except OSError:
            self._catalog = {}
            self._catalog_mtime = None
            return {}
        if mtime != self._catalog_mtime:
            self._catalog = _read_catalog(self.catalog_path)
            self._catalog_mtime = mtime
        return self._catalog

    def watch(self) -> dict[str, tuple[str, str]]:
        """返回 {归一化名字: (显示名, 类别)}。空 dict 表示全关。"""
        cfg = _load(self.config_path, {})
        if not cfg.get("enabled", True):
            return {}
        cat = self.catalog()
        out: dict[str, tuple[str, str]] = {}

        def add(name: str, kind: str) -> None:
            key = _norm(name)
            if not key:
                return
            old = out.get(key)
            if old and PRIORITY.get(old[1], -1) >= PRIORITY.get(kind, -1):
                return
            out[key] = (_display(name), kind)

        if cfg.get("bosses", True) and cat.get("leaders"):
            for name in cat["leaders"]:
                add(name, LEADER)
        if cfg.get("highThreat", True) and cat.get("highThreat"):
            for item in cat["highThreat"]:
                add((item or {}).get("name") if isinstance(item, dict) else item, HIGH)
        if cfg.get("flying", True) and cat.get("flying"):
            for name in cat["flying"]:
                add(name, FLYING)
        if cfg.get("ranged", True) and cat.get("ranged"):
            for name in cat["ranged"]:
                add(name, RANGED)
        for name in cfg.get("names") or []:
            add(name, CUSTOM)
        return out

    def _bounty(self, mode: str = "only") -> set[str]:
        """only = 只排“悬赏专属名”（现在为空）；all = 按 bounties 全名单排（会静音 116/305，不推荐）。"""
        cat = self.catalog()
        names = cat.get("bountyOnly") if mode == "only" else cat.get("bounty")
        return {_norm(n) for n in (names or [])}

    def _aliases(self) -> dict[str, str]:
        cat = self.catalog()
        return {_norm(k): str(v) for k, v in (cat.get("aliases") or {}).items()}

    # ---------- 主流程 ----------

    def feed(self, result: dict, now: float | None = None, round_value: int | None = None) -> dict | None:
        if not result or not result.get("visible"):
            return None
        watch = self.watch()
        if not watch:
            return None
        cfg = _load(self.config_path, {})
        aliases = self._aliases()
        skip_bounty = bool(cfg.get("skipBounty", False))
        bounty = self._bounty(str(cfg.get("skipBountyMode") or "only")) if skip_bounty else set()

        names = [str(n).strip() for n in (result.get("names") or []) if str(n).strip()]
        if not names:
            return None
        # 归一化；OCR 错字先按别名纠正，再配对
        all_display: list[str] = []
        hits: list[tuple[str, str]] = []  # (显示名, 类别)
        for raw in names:
            key = _norm(raw)
            fixed = aliases.get(key)
            if fixed:
                key = _norm(fixed)
                raw = fixed
            row = watch.get(key)
            display = row[0] if row else _display(raw)
            all_display.append(display)
            if not row:
                continue
            kind = row[1]
            if kind != CUSTOM and key in bounty:
                continue
            hits.append((display, kind))

        if not hits:
            return None

        # 同一只怪只留最高优先级那一类
        by_name: dict[str, str] = {}
        for display, kind in hits:
            old = by_name.get(display)
            if old and PRIORITY.get(old, -1) >= PRIORITY.get(kind, -1):
                continue
            by_name[display] = kind

        # 同一回合同类只报一次（远程/飞行按类别去重，领袖/高强/自定义按名字去重）
        round_no = result.get("round") if result.get("round") is not None else round_value
        try:
            round_key = int(round_no) if round_no not in (None, "") else None
        except (TypeError, ValueError):
            round_key = None
        if round_key is not None and round_key != self.round:
            self.round = round_key
            self.seen = set()

        name_hits, cat_hits = [], []
        fresh: list[tuple[str, str]] = []
        for display, kind in by_name.items():
            token = ("n", display) if kind in (LEADER, HIGH, CUSTOM) else ("c", kind)
            if token in self.seen:
                continue
            self.seen.add(token)
            fresh.append((display, kind))
            if token[0] == "n":
                name_hits.append(display)
            else:
                cat_hits.append(kind)

        if not fresh:
            return None

        # 冷却：和上一条完全一样就别重复叫
        now = time.time() if now is None else now
        cooldown = max(5.0, float(cfg.get("cooldownSec") or 120))
        key = (round_key, tuple(sorted(name_hits)), tuple(sorted(cat_hits)))
        if key == self.last_key and now - self.last_at < cooldown:
            return None

        payload = {
            "at": time.strftime("%Y-%m-%dT%H:%M:%S"),
            "atMs": int(now * 1000),
            "source": "enemy_alert",
            "categories": sorted({k for _, k in fresh if k not in (LEADER, HIGH, CUSTOM)}),
            "names": sorted(name_hits),
            "hits": [{"name": d, "category": k} for d, k in fresh],
            "all": all_display,
            "round": round_key,
        }
        tmp = self.out_path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(self.out_path)
        self.last_key = key
        self.last_at = now
        return payload


if __name__ == "__main__":
    import sys

    arg = Path(sys.argv[1]) if sys.argv[1:] else None
    if not arg:
        print("用法: python enemy_alert.py <enemy.json>   # 拿一份读屏结果试投")
        raise SystemExit(1)
    data = _load(arg, {})
    pub = EnemyAlertPublisher()
    print(json.dumps(pub.feed(data), ensure_ascii=False, indent=2))
