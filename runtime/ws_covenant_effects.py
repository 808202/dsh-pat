"""盟约攻略（抄自「高效雅雅·卫戍协议助手」的 covenant_effects.json，它手工维护自游戏内盟约报告）。

对外只暴露两个函数：
  lookup(name)      -> {"activateCount": 3, "effects": ["【坚守】...", ...]} 或 None
  describe(names)   -> 一段可塞进面板/提示的纯文本（只给事实，不写台词）
"""
from __future__ import annotations

import json
from pathlib import Path

DATA_DIRS = [
    Path(r"D:\高效雅雅·卫戍协议助手 版本 1.3.6\StrongholdAssistant\data"),
    Path(r"D:\AI-Backup\pat\sa-src\StrongholdAssistant-main\data"),
]

_effects: dict[str, dict] | None = None
_meta: dict[str, dict] | None = None


def _load() -> None:
    global _effects, _meta
    if _effects is not None:
        return
    _effects, _meta = {}, {}
    for folder in DATA_DIRS:
        eff = folder / "covenant_effects.json"
        cov = folder / "covenants.json"
        try:
            if eff.exists() and not _effects:
                raw = json.loads(eff.read_text(encoding="utf-8"))
                for name, items in (raw.get("covenants") or {}).items():
                    _effects[name] = {"effects": items}
            if cov.exists() and not _meta:
                raw = json.loads(cov.read_text(encoding="utf-8"))
                for item in raw.get("covenants") or []:
                    _meta[item["name"]] = item
        except Exception:
            continue
        if _effects:
            break


def lookup(name: str) -> dict | None:
    _load()
    assert _effects is not None
    key = next((k for k in _effects if k == name or k in name or name in k), None)
    if key is None:
        return None
    data = dict(_effects[key])
    assert _meta is not None
    data["activateCount"] = (_meta.get(key) or {}).get("activateCount")
    data["name"] = key
    lines = []
    for item in data.get("effects") or []:
        cond = (item.get("condition") or "").strip()
        text = (item.get("text") or "").strip()
        if not text:
            continue
        lines.append(f"<{cond}> {text}" if cond else text)
    data["lines"] = lines
    return data


def describe(names: list[str]) -> str:
    """把本局盟约的名字列表变成几行"事实"（每行一个：名字 + 激活数 + 效果原文第一条）。"""
    out = []
    for name in names:
        info = lookup(name)
        if not info:
            continue
        need = info.get("activateCount")
        head = f"{name}（{need} 名激活）" if need else name
        body = info["lines"][0] if info["lines"] else ""
        out.append(f"{head}：{body}" if body else head)
    return "\n".join(out)


if __name__ == "__main__":
    import sys

    sys.stdout.reconfigure(encoding="utf-8")
    for n in ("坚守", "不屈", "聚合", "炎", "乌萨斯"):
        info = lookup(n)
        print(f"== {n}: {'没有' if not info else str(info.get('activateCount')) + ' 名激活'}")
        for line in (info or {}).get("lines", [])[:3]:
            print("   ", line[:110])
