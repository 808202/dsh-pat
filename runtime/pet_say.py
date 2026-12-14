"""旧版桌宠自动气泡通道，默认关闭。

现在默认由 DSH agent 决定说什么，并通过 dsh-pet 的 broadcast 接口发气泡；
这个脚本只保留给调试 / 无 DSH 时的应急用：
  1. 轮询 brief.json，seq 变了、且 brief.wake 为真，就挑一句；
  2. 通过 pet_bridge 调 dsh-pet 自己的 HTTP 接口（自动发现端口）；
  3. 写 bus\\pet.json 状态 + bus\\pet_heartbeat 心跳，供控制台/悬浮窗显示。

不点击游戏、不读血条、不改游戏状态。

用法：
  python pet_say.py --test "..."   # 只测通道，不受 enabled 限制
  python pet_say.py               # 应急常驻；默认 enabled=false，不会自动说
"""
from __future__ import annotations

import json
import random
import sys
import time
from datetime import datetime
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import pet_bridge  # noqa: E402

BUS = HERE / "bus"
BRIEF = BUS / "brief.json"
CONFIG = BUS / "pet-config.json"
STATUS = BUS / "pet.json"
HEARTBEAT = BUS / "pet_heartbeat"
LOG = HERE / "pet-say.log"

DEFAULTS = {
    "enabled": False,      # 默认交给 DSH；只有显式打开才自动说
    "speak": False,        # dsh-pet 默认 voiceEnabled:false，这里也只弹气泡
    "minGapSec": 6,        # 两条气泡至少隔这么久
    "maxPerMin": 10,
    "maxAgeSec": 90,       # 简报超过这么久就不追着说（避免启动时补播旧闻）
    "durationMs": 7000,
}

QUIET_KINDS = {"", "round", "rest", "view", "mutate", "dead"}


def now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def load_json(path: Path, fallback):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return fallback


def save_json(path: Path, value) -> None:
    try:
        path.write_text(json.dumps(value, ensure_ascii=False, indent=1), encoding="utf-8")
    except Exception:
        pass


def cfg() -> dict:
    c = dict(DEFAULTS)
    c.update(load_json(CONFIG, {}) or {})
    return c


def log(entry: dict) -> None:
    try:
        if LOG.exists() and LOG.stat().st_size > 256 * 1024:
            LOG.write_text("", encoding="utf-8")
        with open(LOG, "a", encoding="utf-8") as f:
            f.write(json.dumps({"at": now_iso(), **entry}, ensure_ascii=False) + "\n")
    except Exception:
        pass


def beat() -> None:
    try:
        HEARTBEAT.write_text(str(int(time.time() * 1000)), encoding="utf-8")
    except Exception:
        pass


def age_sec(brief: dict) -> float:
    try:
        return (datetime.now().astimezone() - datetime.fromisoformat(str(brief.get("at")))).total_seconds()
    except Exception:
        return 10 ** 9


def _core_names(brief: dict) -> str:
    core = ((brief.get("board") or {}).get("setup") or {}).get("core") or []
    names = [str(x) for x in core if x]
    return "、".join(names[:2])


def compose(brief: dict) -> str | None:
    """把简报压成一句开黑队友的话；说不清就返回 None（宁可不说话）。

    优先用 brief.py 已经按同一套口吻抽好的 replySample，保证桌宠和 DSH 看到的是
    同一种语气；样本缺失时才用下面的兜底句。
    """
    kind = str(brief.get("kind") or "")
    if not brief.get("wake") or kind in QUIET_KINDS:
        return None

    sample = brief.get("replySample") or {}
    text = str(sample.get("text") or "").strip()
    if text and "{" not in text:
        return text

    board = brief.get("board") or {}
    rnd = board.get("round")
    through = rnd or "?"
    setup = board.get("setup") or {}
    core = "、".join([str(x) for x in (setup.get("core") or []) if x][:2])
    doing = str((brief.get("player") or {}).get("doing") or "").strip()

    if kind == "setup":
        return ("这局%s？行，我跟你一起看。" % core) if core else "开局了，先看看这局给什么。"
    if kind == "battle":
        return ("第%s回合，来了，前排先顶住。" % rnd) if rnd else "来了，先看第一波。"
    if kind == "settle":
        return "这波漏了几个，问题不大，下波补回来。"
    if kind == "perfect":
        return "漂亮，这波一个没漏。"
    if kind == "covenant":
        return "这套开始成型了，稳住。"
    if kind == "game_over":
        return ("这局到%s，先回大厅。" % through) if rnd else "回大厅了，歇会儿再开？"
    if kind == "loss":
        return ("这局没了，%s。不怪你，发牌太歪。" % through) if rnd else "这局没了，再来。"
    if kind == "boss":
        return "BOSS 了，别留技能，集火。"
    if kind == "coop":
        return "进协防了，没漏的兜一下。"
    if kind == "hp_low":
        return "血见底了，稳一点，别再漏。"
    if kind == "drop":
        return "这波掉了点血，有点疼，下波注意。"
    if kind == "lobby":
        return "回大厅了，歇口气？"
    if doing:
        return doing + "。"
    return None


def send(text: str, c: dict) -> dict:
    duration = int(c.get("durationMs") or 7000)
    if len(text) >= 24:
        duration = max(duration, 9000)
    res = pet_bridge.broadcast(text, duration, speak=bool(c.get("speak")))
    save_json(STATUS, {
        "at": now_iso(),
        "base": pet_bridge.base_url(),
        "ok": bool(res.get("ok")),
        "text": text,
        "duration": duration,
        "error": res.get("error"),
    })
    log({"kind": "sent" if res.get("ok") else "send-failed", "text": text, "res": res})
    return res


def should_say(brief: dict, last_at: float, c: dict) -> bool:
    if not c.get("enabled", True):
        return False
    if not brief.get("wake"):
        return False
    if age_sec(brief) > float(c.get("maxAgeSec") or 90):
        return False
    if time.time() - last_at < float(c.get("minGapSec") or 6):
        return False
    return True


def selftest() -> int:
    now = datetime.now().astimezone().isoformat(timespec="seconds")
    def b(kind, **kw):
        d = {"at": now, "kind": kind, "wake": True, "seq": 1, "phase": "battle",
             "player": {"doing": "在看"}, "justNow": [], "board": {"round": 9, "setup": {"core": []}}}
        d.update(kw)
        return d
    cases = [
        ("setup", b("setup", board={"round": None, "setup": {"core": ["银灰", "史尔特尔"]}}), "这局银灰、史尔特尔？行，我跟你一起看。"),
        ("battle", b("battle"), "第9回合，来了，前排先顶住。"),
        ("settle", b("settle"), "这波漏了几个，问题不大，下波补回来。"),
        ("perfect", b("perfect"), "漂亮，这波一个没漏。"),
        ("covenant", b("covenant"), "这套开始成型了，稳住。"),
        ("game_over", b("game_over", player={"doing": "回大厅了"}), "这局到9，先回大厅。"),
        ("loss", b("loss"), "这局没了，9。不怪你，发牌太歪。"),
    ]
    bad = 0
    for name, brief, want in cases:
        got = compose(brief)
        if got != want:
            print("FAIL", name, "want", want, "got", got)
            bad += 1
    quiet = [b("round"), b("rest"), b("setup", wake=False)]
    for brief in quiet:
        if compose(brief) is not None:
            print("FAIL quiet", brief.get("kind"))
            bad += 1
    c = dict(DEFAULTS)
    c["enabled"] = True
    if not should_say(b("setup"), 0, c):
        print("FAIL should_say fresh")
        bad += 1
    if should_say(b("setup", at="2020-01-01T00:00:00+08:00"), 0, c):
        print("FAIL should_say stale")
        bad += 1
    if should_say(b("setup"), time.time(), c):
        print("FAIL should_say gap")
        bad += 1
    c2 = dict(c); c2["enabled"] = False
    if should_say(b("setup"), 0, c2):
        print("FAIL should_say disabled")
        bad += 1
    print(("selftest ok: %d cases" % (len(cases) + len(quiet) + 4)) if not bad else "selftest fail: %d" % bad)
    return 1 if bad else 0


def main() -> int:
    args = sys.argv[1:]
    c = cfg()
    if args and args[0] == "--selftest":
        return selftest()
    if args and args[0] == "--test":
        text = " ".join(args[1:]).strip() or "在呢。"
        print(json.dumps(send(text, c), ensure_ascii=False))
        return 0

    if args and args[0] == "--once":
        brief = load_json(BRIEF, {}) or {}
        text = compose(brief)
        if not text:
            print(json.dumps({"ok": False, "reason": "brief 没有可说的内容", "kind": brief.get("kind")}, ensure_ascii=False))
            return 1
        print(json.dumps(send(text, c), ensure_ascii=False))
        return 0

    last_seq = None
    primed = False
    last_at = 0.0
    recent: list[float] = []
    beat()
    log({"kind": "start"})
    # 先花几秒把端口找出来，别等第一条简报到了才卡住
    import threading
    threading.Thread(target=lambda: pet_bridge.base_url(), daemon=True).start()
    while True:
        beat()
        c = cfg()
        brief = load_json(BRIEF, {}) or {}
        seq = brief.get("seq")
        if seq is not None and not primed:
            # 启动时已经在场的那条简报只记账、不补播，免得一开就念旧闻
            last_seq, primed = seq, True
        elif seq is not None and seq != last_seq:
            recent = [t for t in recent if time.time() - t < 60]
            if should_say(brief, last_at, c) and len(recent) < int(c.get("maxPerMin") or 10):
                text = compose(brief)
                if text:
                    res = send(text, c)
                    if res.get("ok"):
                        last_at = time.time()
                        recent.append(last_at)
            # 无论说没说，这一条都算看过了：不追着补播旧闻
            last_seq = seq
        time.sleep(1.0)


if __name__ == "__main__":
    raise SystemExit(main())
