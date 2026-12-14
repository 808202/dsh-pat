#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""现场简报（brief）：把 snapshot + events 翻成"玩家在干什么 / 刚才发生了什么 / 可以怎么回"。

纯函数式：只读总线文件，不截屏、不 OCR、不调用任何模型。
输出 bus\\brief.json（给插件/面板）和 bus\\brief.md（给人/DSH 看）。

用法：
    python brief.py --once        # 立刻生成一份（插件唤醒时用这个）
    python brief.py --watch       # 常驻，盯着 events.jsonl，遇到值得叫醒的节点才写
    python brief.py --status      # 看最近一份简报的时间/种类
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
import time
from datetime import datetime, timezone, timedelta

HERE = os.path.dirname(os.path.abspath(__file__))
BUS = os.environ.get("PAT_BUS") or os.path.join(HERE, "bus")
SNAPSHOT = os.path.join(BUS, "snapshot.json")
EVENTS = os.path.join(BUS, "events.jsonl")
ECONOMY = os.path.join(BUS, "assistant-economy.json")
SAMPLES = os.path.join(HERE, "samples.json")
MANUAL = os.path.join(HERE, "manual.md")
BRIEF_JSON = os.path.join(BUS, "brief.json")
BRIEF_MD = os.path.join(BUS, "brief.md")

TZ = timezone(timedelta(hours=8))

# 值得叫醒的类型；round / rest / view / dead / hp_low 一律不叫醒
KIND_BY_TYPE = {
    "game_start": "setup",
    "setup": "setup",
    "battle": "battle",
    "settle": "settle",
    "game_over": "game_over",
    "loss": "loss",
}

PHASE_CN = {
    "rest": "休整",
    "mutate": "整备",
    "setup": "开局",
    "battle": "战斗",
    "settle": "结算",
    "lobby": "大厅",
    "unknown": "看不清",
}

SAMPLE_NOTE = "可选参考，不是台词；要不要说、怎么说，按你原本的设定。"


def _read_json(path, fallback=None):
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return fallback


def _write_json(path, value):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(value, f, ensure_ascii=False, indent=2)
    os.replace(tmp, path)


def _tail_jsonl(path, limit=400):
    try:
        with open(path, "rb") as f:
            f.seek(0, os.SEEK_END)
            size = f.tell()
            block = min(size, 512 * 1024)
            f.seek(size - block)
            data = f.read().decode("utf-8", "ignore")
    except Exception:
        return []
    lines = [ln for ln in data.splitlines() if ln.strip().startswith("{")]
    out = []
    for ln in lines[-limit:]:
        try:
            out.append(json.loads(ln))
        except Exception:
            continue
    return out


def _parse_t(value):
    if isinstance(value, (int, float)):
        return datetime.fromtimestamp(value / 1000.0, TZ)
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        return dt if dt.tzinfo else dt.replace(tzinfo=TZ)
    except Exception:
        return None


def _age_sec(ev, now):
    dt = _parse_t(ev.get("t"))
    if not dt:
        return 1e9
    delta = (now - dt).total_seconds()
    if delta < -5:
        # 未来的事件（回放/时钟偏差）不算"刚发生"
        return 1e9
    return max(0.0, delta)


def _snapshot_fresh(snap, now, max_age=60):
    try:
        dt = _parse_t(snap.get("at"))
        if not dt:
            return False
        return abs((now - dt).total_seconds()) <= max_age
    except Exception:
        return False


# ---------------- 值得叫醒的判定 ----------------

COVENANT_RULE_MULTIPLIER = 10


def _covenant_gate(round_no):
    """前 3 回合不看羁绊；第 4 回合起，只有 羁绊值 > 10×回合数 才值得看。

    返回门槛（int）；返回 None 表示这段回合里根本不该看羁绊。
    """
    if round_no is None or round_no < 4:
        return None
    return COVENANT_RULE_MULTIPLIER * round_no


def _covenant_milestones(events, milestones, round_hint=None):
    """按时间顺序回放 covenant 事件，找出跨过里程碑的最近一次。

    返回 (ev, name, level, milestone) 或 None。level 用真实层数（72），
    milestone 只用来判断"这一下值不值得说话"；另外按用户口径过滤：
    round>=4 且 level > 10×round 才算数。
    """
    levels = {}
    last_hit = None
    for ev in events:
        if ev.get("type") != "covenant":
            continue
        data = ev.get("data") or {}
        ev_round = ev.get("round")
        if ev_round is None:
            ev_round = data.get("round")
        try:
            ev_round = int(ev_round)
        except Exception:
            ev_round = round_hint
        gate = _covenant_gate(ev_round)
        bonds = data.get("bonds") or []
        for pair in bonds:
            try:
                name, level = str(pair[0]), int(pair[1])
            except Exception:
                continue
            prev = levels.get(name, 0)
            if prev <= 0:
                # 第一次看到这个盟约：只记基线，不算跨坎（避免一局刚开始就误报 20 层）
                levels[name] = level
                continue
            if level <= prev:
                levels[name] = max(prev, level)
                continue
            hit = None
            for m in milestones:
                if prev < m <= level:
                    hit = m
            levels[name] = level
            if hit is not None and gate is not None and level > gate:
                last_hit = (ev, name, level, hit)
    return last_hit


def _pick_kind(events, milestones, now, window_sec=180, round_hint=None):
    """挑出这次该不该叫醒、叫什么。返回 (kind, ev, extra) 或 (None, None, None)。

    以"最近发生的那件事"为准：不接受一个更早的结算盖住刚发生的新开局。
    """
    indexed = list(enumerate(events))
    recent = [(i, e) for i, e in indexed if _age_sec(e, now) <= window_sec]
    if not recent:
        return None, None, None

    cands = []
    for i, ev in recent:
        t = ev.get("type")
        data = ev.get("data") or {}
        if t == "game_over":
            if data.get("kind") == "lose":
                kind = "loss"
            elif data.get("kind") == "lobby":
                kind = "lobby"
            else:
                kind = "game_over"
            through = data.get("passedRound") or data.get("round") or ev.get("round")
            cands.append((i, kind, ev, {"through": through}))
        elif t == "loss":
            # 注意：ws_pipeline 的 loss 是"这一波掉了多少血"，不是整局结束。
            # 整局结束是 game_over + data.kind=lose，上面已经处理。
            if data.get("dropped") is not None:
                cands.append((i, "drop", ev, {"dropped": data.get("dropped")}))
            else:
                through = data.get("passedRound") or data.get("round") or ev.get("round")
                cands.append((i, "loss", ev, {"through": through}))
        elif t == "settle":
            perfect = bool(data.get("perfect")) or ("完美" in str(data.get("banner") or ""))
            cands.append((i, "perfect" if perfect else "settle", ev, {}))
        elif t == "battle":
            cands.append((i, "battle", ev, {}))
        elif t == "boss":
            cands.append((i, "boss", ev, {"boss": data.get("enemyPct")}))
        elif t == "coop":
            cands.append((i, "coop", ev, {}))
        elif t == "hp_low":
            hp = [v for v in (data.get("hp") or []) if isinstance(v, int)]
            cands.append((i, "hp_low", ev, {"min": min(hp) if hp else None}))
        elif t == "dead":
            cands.append((i, "dead", ev, {"seat": data.get("seat")}))
        elif t in ("game_start", "setup"):
            cands.append((i, "setup", ev, {}))

    # 盟约里程碑（只认跨坎，不认 +1），且必须是最近这一批里最新的事件才有资格
    recent_ids = {id(e) for _, e in recent}
    hit = _covenant_milestones(events, milestones, round_hint)
    if hit and id(hit[0]) in recent_ids:
        ev, name, level, _milestone = hit
        idx = next((i for i, e in recent if e is ev), None)
        if idx is not None:
            cands.append((idx, "covenant", ev, {"covenant": name, "level": level}))

    if not cands:
        return None, None, None
    _, kind, ev, extra = max(cands, key=lambda c: c[0])
    return kind, ev, extra


# ---------------- 局面 ----------------

def _setup_board(snap):
    setup = snap.get("setup") or {}
    core = [str(x) for x in (setup.get("core") or []) if x]
    extra = [str(x) for x in (setup.get("extra") or []) if x]
    core_count = setup.get("coreCount")
    if core_count is None:
        core_count = len(core) + len(extra)
    return {
        "core": core,
        "coreCount": int(core_count or 0),
        "boss": setup.get("boss") or None,
    }


def _traits(snap, limit=4):
    out = []
    for t in snap.get("traits") or []:
        try:
            lvl = int(t.get("level") or 0)
        except Exception:
            lvl = 0
        name = str(t.get("name") or "").strip()
        if name and lvl > 0:
            out.append({"name": name, "level": lvl})
    out.sort(key=lambda x: -x["level"])
    return out[:limit]


def _visible_traits(snap, round_no, limit=4):
    """按用户口径筛盟约：前 3 回合一律不给看；第 4 回合起只给 >10×回合数的。"""
    gate = _covenant_gate(round_no)
    if gate is None:
        return []
    out = []
    for t in snap.get("traits") or []:
        try:
            lvl = int(t.get("level") or 0)
        except Exception:
            lvl = 0
        name = str(t.get("name") or "").strip()
        if name and lvl > gate:
            out.append({"name": name, "level": lvl})
    out.sort(key=lambda x: -x["level"])
    return out[:limit]


def _doing(snap, eco, kind):
    phase = str(snap.get("phase") or "unknown")
    if kind in ("game_over", "lobby") or phase == "lobby":
        return "回大厅了", "confirmed", ["大厅画面"]
    if kind == "loss":
        return "在看结算（这局中断了）", "confirmed", ["结算页：通过回合"]
    if phase in ("settle",):
        return "在看结算", "confirmed", ["结算画面"]
    if phase == "battle":
        round_no = snap.get("turn")
        return ("在打第%s回合" % round_no if round_no else "在战斗"), "confirmed", ["战斗 HUD"]
    if phase in ("rest", "mutate"):
        fresh = False
        try:
            age = (datetime.now(TZ) - _parse_t(eco.get("at"))).total_seconds()
            fresh = age <= 20
        except Exception:
            fresh = False
        shop = (eco or {}).get("shop") or []
        if fresh and (eco or {}).get("shopOpen") and shop:
            ev = ["商店已展开", "卡位 %d 张" % len(shop)]
            return "在商店挑牌", "likely", ev
        traits = _traits(snap, 99)
        if traits:
            return "在休整界面，可能在看盟约", "likely", ["盟约层数可见"]
        return "在休整界面（具体看不清）", "confirmed", ["只有休整界面特征"]
    if phase == "setup":
        return "在开局界面", "confirmed", ["开局/确认本局信息页"]
    return "看不清，先不说", "unknown", []


def _short(ev):
    """把事件压成一句人话，别把"候选怪组 57 个…"整段搬进简报。"""
    t = ev.get("type")
    data = ev.get("data") or {}
    rnd = ev.get("round")
    if t == "battle":
        return ("第%s回合，来了" % rnd) if rnd else "开打了"
    if t == "settle":
        if data.get("perfect") or "完美" in str(data.get("banner") or ""):
            return ("第%s回合完美，一个没漏" % rnd) if rnd else "完美收尾"
        return ("第%s回合过了，没完美" % rnd) if rnd else "这波收尾了"
    if t == "covenant":
        up = data.get("up")
        if up:
            lvl = None
            for pair in data.get("bonds") or []:
                if str(pair[0]) == str(up):
                    lvl = pair[1]
                    break
            return ("%s%s了" % (up, lvl if lvl is not None else ""))
        return str(ev.get("text") or "").strip() or "盟约变了"
    if t == "loss":
        dropped = data.get("dropped")
        if dropped is not None:
            return "这波掉了%s点血" % dropped
        return str(ev.get("text") or "").strip()
    if t == "game_over":
        return str(ev.get("text") or "").strip()
    if t in ("game_start", "setup"):
        return "又开一局"
    if t == "boss":
        pct = data.get("enemyPct")
        return ("BOSS 了，对面 %s%%" % pct) if pct is not None else "BOSS 了"
    if t == "enemy-alert":
        names = data.get("names") or []
        cats = data.get("categories") or []
        parts = [str(n) for n in names if str(n).strip()] + [str(c) for c in cats if str(c).strip()]
        return "对面出现：%s" % ("、".join(parts) or "关注的敌人")
    if t == "coop":
        return "进协防了"
    if t == "hp_low":
        return "血见底了"
    if t == "dead":
        seat = data.get("seat")
        return ("%s号位没了" % seat) if seat else "有人倒了"
    if t == "alive":
        seat = data.get("seat")
        return ("%s号位又读到了" % seat) if seat else "血量又读到了"
    return str(ev.get("text") or "").strip()


def _just_now(events, now, limit=3, window_sec=90):
    out = []
    recent = [e for e in events if _age_sec(e, now) <= window_sec]
    for ev in reversed(recent):
        t = ev.get("type")
        if t in ("round", "view", "alive", "dead", "hp_low", "note", "rest"):
            continue
        text = _short(ev)
        if not text:
            continue
        if text not in out:
            out.append(text)
        if len(out) >= limit:
            break
    return list(reversed(out))


def _fill(template, ctx):
    def sub(m):
        key = m.group(1)
        val = ctx.get(key)
        return str(val) if val not in (None, "") else ""
    text = re.sub(r"\{(\w+)\}", sub, template)
    text = re.sub(r"\s+", " ", text).strip()
    return text


def _sample(kind, ctx, seed, samples):
    bank = (samples.get("kinds") or {}).get(kind) or []
    if not bank:
        return None
    idx = (seed * 7 + len(bank)) % len(bank)
    text = _fill(str(bank[idx]), ctx).strip()
    if not text or "{" in text or re.search(r"第\s*回合", text) or "  " in text:
        # 占位符没填上（回合没读到等）就换一条不带占位符的
        plain = [s for s in bank if "{" not in str(s)]
        if not plain:
            return None
        text = _fill(str(plain[seed % len(plain)]), ctx)
    return {"text": text, "note": SAMPLE_NOTE}


# ---------------- 组装 ----------------

def build(now=None):
    now = now or datetime.now(TZ)
    snap = _read_json(SNAPSHOT, {}) or {}
    eco = _read_json(ECONOMY, {}) or {}
    samples = _read_json(SAMPLES, {}) or {}
    milestones = samples.get("milestones") or [5, 10, 20, 30, 50, 70, 100]
    events = _tail_jsonl(EVENTS)

    snap_fresh = _snapshot_fresh(snap, now)
    round_hint = None
    if snap_fresh:
        try:
            round_hint = int(snap.get("turn"))
        except Exception:
            round_hint = None
    kind, ev, extra = _pick_kind(events, milestones, now, round_hint=round_hint)
    wake = kind is not None

    ev_phase = str(ev.get("phase") or "") if ev else ""

    round_no = snap.get("turn") if snap_fresh else None
    if round_no is None and ev is not None:
        round_no = ev.get("round")
    try:
        round_no = int(round_no) if round_no is not None else None
    except Exception:
        round_no = None
    if round_no is not None and not (1 <= round_no <= 40):
        round_no = None

    if snap_fresh:
        conf = str(snap.get("turnConfidence") or "unknown")
    elif ev_phase in ("rest", "mutate", "settle", "lobby"):
        conf = "confirmed"
    elif ev_phase == "battle":
        conf = "held"
    else:
        conf = "unknown"
    if conf not in ("confirmed", "held", "unknown"):
        conf = "unknown"

    phase = str(snap.get("phase") or "") if snap_fresh else ""
    if phase in ("", "unknown"):
        phase = ev_phase or (str(snap.get("phase") or "") if snap_fresh else "") or "unknown"
    doing, doing_conf, evidence = _doing(snap if snap_fresh else {"phase": phase, "turn": round_no}, eco, kind)

    gate = _covenant_gate(round_no)
    board = {
        "round": round_no,
        "roundConfidence": conf,
        "roundResult": ("perfect" if kind == "perfect" else "settled" if kind == "settle" else "unknown"),
        "battleProgress": None,
        "bossPct": None,
        "covenant": _visible_traits(snap, round_no),
        "covenantGate": {"round": round_no, "threshold": gate, "visible": gate is not None},
        "setup": _setup_board(snap if snap_fresh else {}),
    }

    ctx = {
        "round": round_no,
        "core": "、".join(board["setup"]["core"][:2]) or "这套",
        "covenant": (extra or {}).get("covenant") or "",
        "level": (extra or {}).get("level") or "",
        "through": (extra or {}).get("through") or round_no or "",
        "boss": (extra or {}).get("boss") or "",
        "min": (extra or {}).get("min") or "",
        "seat": (extra or {}).get("seat") or "",
        "dropped": (extra or {}).get("dropped") or "",
        "label": (extra or {}).get("label") or "",
    }
    sample_kind = kind or ("lobby" if phase == "lobby" else None)
    seed = int(round_no or 0) + (int(ev.get("seq") or 0) if ev else 0)
    reply = _sample(sample_kind, ctx, seed, samples) if sample_kind else None

    brief = {
        "at": now.isoformat(timespec="seconds"),
        "kind": kind,
        "wake": wake,
        "seq": (ev or {}).get("seq"),
        "phase": phase,
        "player": {"doing": doing, "confidence": doing_conf, "evidence": evidence},
        "justNow": _just_now(events, now),
        "board": board,
        "replySample": reply if wake else None,
        "channels": ["pet", "voice"],
        "silenceOk": True,
        "urgency": "normal" if kind in ("setup", "settle", "perfect", "game_over", "lobby", "loss", "boss", "coop", "hp_low", "dead", "drop") else "low",
        "film": None,
        "shot": next(
            (
                p for p in (
                    os.path.join(BUS, "live.jpg"),
                    os.path.join(BUS, "latest.jpg"),
                    os.path.join(BUS, "latest.png"),
                )
                if os.path.exists(p)
            ),
            None,
        ),
    }
    return brief


def render(brief):
    board = brief.get("board") or {}
    rnd = board.get("round")
    conf = {"confirmed": "已确认", "held": "沿用上一回合", "unknown": "没读到"}.get(board.get("roundConfidence"), "没读到")
    phase_cn = PHASE_CN.get(brief.get("phase"), brief.get("phase") or "看不清")
    head = "【陪玩画面"
    if rnd:
        head += " · 第%d回合" % rnd
    head += " · %s】" % phase_cn

    lines = [head, ""]

    player = brief.get("player") or {}
    lines.append("你那边：")
    ev = player.get("evidence") or []
    tail = ("（推测；证据：%s）" % "、".join(ev)) if ev and player.get("confidence") == "likely" else ""
    lines.append("  " + str(player.get("doing") or "看不清") + tail)

    just = brief.get("justNow") or []
    if just:
        lines += ["", "刚发生："] + ["  · " + str(x) for x in just]

    setup = board.get("setup") or {}
    bits = ["阶段 " + phase_cn]
    if rnd:
        bits.append("回合 %d（%s）" % (rnd, conf))
    if setup.get("boss"):
        bits.append("敌方领袖 %s" % setup["boss"])
    cov = board.get("covenant") or []
    if cov:
        bits.append("核心盟约 " + "、".join(str(x.get("name")) for x in cov[:3]))
    lines += ["", "现在：", "  " + "｜".join(bits)]

    sample = brief.get("replySample")
    if sample:
        lines += [
            "",
            "【可选参考 · 不是台词】",
            "  “%s”" % sample.get("text"),
            "",
            "  （只是参考，不是台词；要不要说、怎么说，按你原本的设定。）",
        ]

    return "\n".join(lines).rstrip() + "\n"


def write(brief):
    _write_json(BRIEF_JSON, brief)
    with open(BRIEF_MD, "w", encoding="utf-8", newline="\n") as f:
        f.write(render(brief))
    return brief


def cmd_once(args):
    now = None
    if getattr(args, "at", None):
        now = _parse_t(args.at)
        if now is None:
            print("[brief] --at 解析失败：%s" % args.at, file=sys.stderr)
            return 2
    brief = write(build(now=now))
    if brief.get("wake"):
        print("[brief] %s -> %s" % (brief.get("kind"), brief.get("replySample", {}).get("text") if brief.get("replySample") else ""))
    else:
        print("[brief] 没有值得叫醒的节点（%s）" % brief.get("phase"))
    return 0


def cmd_watch(args):
    print("[brief] watch 启动，interval=%ss" % args.interval)
    last_seq = None
    # 启动时先补一份现状，避免一开始什么都没有
    write(build())
    while True:
        try:
            events = _tail_jsonl(EVENTS)
            if events:
                seq = events[-1].get("seq")
                if seq != last_seq:
                    last_seq = seq
                    brief = build()
                    if brief.get("wake"):
                        write(brief)
                        print("[brief] %s %s" % (brief.get("kind"), brief.get("replySample", {}).get("text") if brief.get("replySample") else ""))
        except KeyboardInterrupt:
            return 0
        except Exception as exc:  # 不让单次异常带崩常驻
            print("[brief] tick 出错：%r" % (exc,), file=sys.stderr)
        time.sleep(max(1.0, float(args.interval)))


def cmd_status(_args):
    brief = _read_json(BRIEF_JSON, None)
    if not brief:
        print("[brief] 还没有简报")
        return 1
    print("[brief] at=%s kind=%s wake=%s round=%s phase=%s" % (
        brief.get("at"), brief.get("kind"), brief.get("wake"),
        (brief.get("board") or {}).get("round"), brief.get("phase")))
    print(render(brief))
    return 0


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--once", action="store_true")
    ap.add_argument("--watch", action="store_true")
    ap.add_argument("--status", action="store_true")
    ap.add_argument("--interval", type=float, default=2.0)
    ap.add_argument("--at", type=str, default=None, help="按指定时间生成（回放/测试用），ISO 格式")
    args = ap.parse_args()
    if args.watch:
        return cmd_watch(args)
    if args.status:
        return cmd_status(args)
    return cmd_once(args)


if __name__ == "__main__":
    sys.exit(main())
