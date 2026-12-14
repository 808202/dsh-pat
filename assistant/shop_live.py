# -*- coding: utf-8 -*-
"""读屏常驻入口：截“明日方舟”窗口 → 认商店卡 / 读敌人名单 → 写 bus\\shop.json、bus\\enemy.json。

用法：
    python shop_live.py --file <截图>            # 离线验一张
    python shop_live.py --watch --interval 0.4   # 常驻
只读画面，不向游戏发任何输入。

两条链路各自带闸门，避免空转吃 CPU：
- 商店：先用 ShopLayout.HasCards 的等价判定（卡身左右长直边的明暗差）确认商店开着，再跑 OCR；
- 敌人：先用“敌人”标题模板匹配（~10ms）确认面板在，名单没变就不 OCR。
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

import cv2
import numpy as np

HERE = Path(__file__).resolve().parent
BUS = HERE.parent / "bus"
sys.path.insert(0, str(HERE))

from shop_reader import has_cards, load_catalog, read_shop  # noqa: E402
import covenant_reader as cov  # noqa: E402
import custom_pick_reader as picks  # noqa: E402
import strategy_reader as strategy  # noqa: E402
import ban_covenant_reader as bans  # noqa: E402
import roster_reader as roster  # noqa: E402
import enemy_reader as er  # noqa: E402
import economy_reader as eco  # noqa: E402
import vitals_reader as vitals  # noqa: E402
import result_reader as result  # noqa: E402
import field_reader as field  # noqa: E402
from route_live import RoutePublisher  # noqa: E402
import track  # noqa: E402

_CONFIG = BUS / "assistant-config.json"
_SNAPSHOT = BUS / "snapshot.json"


def _now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S")


def capture_window():
    from maa.controller import Win32Controller
    from maa.define import MaaWin32ScreencapMethodEnum as M
    from maa.toolkit import Toolkit

    win = next((w for w in Toolkit.find_desktop_windows() if getattr(w, "window_name", "") == "明日方舟"), None)
    if win is None:
        return None
    ctrl = Win32Controller(win.hwnd, screencap_method=M.GDI)
    if not ctrl.post_connection().wait().succeeded:
        return None
    if not ctrl.post_screencap().wait().succeeded:
        return None
    return ctrl.cached_image


def scan_shop(img, catalog=None, do_track=True):
    cards = read_shop(img, catalog=catalog)
    payload = {
        "at": _now(),
        "source": "shop_live",
        "count": len(cards),
        "cards": [c.as_dict() for c in cards],
    }
    if do_track:
        lineup = track._load_json(BUS / "lineup.json", {}) or {}
        banned_raw = track._load_json(BUS / "banned.json", {}) or {}
        banned = set(banned_raw.get("coreBanned") or []) | set(banned_raw.get("additionalBanned") or [])
        plan = track.compute(lineup, banned=banned)
        payload["cards"] = track.annotate(payload["cards"], plan)
        payload["tracking"] = plan
    (BUS / "shop.json").write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    return payload


class EnemyPublisher:
    """只在名单变化（或面板消失）时写 bus\\enemy.json，避免每帧刷文件。"""

    def __init__(self, out: Path):
        self.out = out
        self.last = None
        self.visible = False

    def feed(self, img) -> dict:
        res = er.read_enemies(img)
        if res["visible"] != self.visible:
            self.visible = res["visible"]
            self.last = None
        if res["visible"] and res["changed"]:
            self.last = tuple(res["names"])
            er.publish(res, self.out, source="shop_live")
        elif not res["visible"] and self.last is not None:
            self.last = None
            er.publish({"visible": False, "changed": False, "names": []}, self.out, source="shop_live")
        return res


class EconomyPublisher:
    """商店开着时最多每 2 秒读一次金币/等级/升级价；数字没变就不刷文件。"""

    def __init__(self, out: Path):
        self.out = out
        self.last_at = 0.0
        self.last = None

    def feed(self, img, turn):
        now = time.time()
        if now - self.last_at < 2.0:
            return None
        self.last_at = now
        reading = eco.read_economy(img, round_hint=turn)
        sig = tuple(reading.get(k) for k in ("round", "money", "level", "upgradeCost"))
        if sig != self.last:
            self.last = sig
            eco.publish(reading, self.out, source="shop_live")
        return reading


class VitalsPublisher:
    """HUD 生命值；每 2 秒看一次，塔/数字没变不跑 OCR、不刷文件。"""

    def __init__(self, out: Path):
        self.out = out
        self.last_at = 0.0
        self.last_write = 0.0
        self.last = None

    def feed(self, img):
        now = time.time()
        if now - self.last_at < 2.0:
            return None
        self.last_at = now
        health = vitals.read_health(img)
        if health is None:
            return None
        if health == self.last and now - self.last_write < 5.0:
            return health
        self.last = health
        self.last_write = now
        vitals.publish({"at": _now(), "source": "vitals_reader", "health": health})
        return health


class ResultPublisher:
    """结算页：非商店画面每 5 秒试一次；不是结算页时两次裁切就退出。"""

    def __init__(self, out: Path):
        self.out = out
        self.last_at = 0.0
        self.last = None

    def feed(self, img):
        now = time.time()
        if now - self.last_at < 5.0:
            return None
        self.last_at = now
        r = result.read_result(img)
        if not r:
            return None
        key = tuple(sorted((k, v) for k, v in r.items() if k != "kind"))
        if key == self.last:
            return r
        self.last = key
        r["at"] = _now()
        r["source"] = "result_reader"
        result.publish(r, self.out)
        return r


class CovenantPublisher:
    """休整页读盟约顶栏；商店开着时最多每 5 秒一次，内容没变不刷文件。"""

    def __init__(self, out: Path):
        self.out = out
        self.last_at = 0.0
        self.last = None

    def feed(self, img):
        now = time.time()
        if now - self.last_at < 5.0:
            return None
        self.last_at = now
        reading = cov.read_covenant_bar(img)
        sig = tuple((i.id, i.level, i.layers) for i in reading.items)
        if sig != self.last:
            self.last = sig
            cov.publish(reading, self.out)
        return reading


class StrategyPublisher:
    """休整页头像认策略；非休整页顺带看选择页。写 bus\\strategy.json。"""

    def __init__(self, out: Path):
        self.out = out
        self.last_at = 0.0
        self.last_sel_at = 0.0
        self.last = None
        self.names = strategy._names()

    def feed(self, img, shop_open: bool):
        now = time.time()
        if shop_open:
            if now - self.last_at < 5.0:
                return None
            self.last_at = now
            reading = strategy.read_portrait(img)
            if not reading.get("id") or reading["id"] == self.last:
                return reading
            self.last = reading["id"]
            payload = {"at": _now(), "source": "strategy_reader", "kind": "portrait"}
            payload.update(reading)
            payload["name"] = self.names.get(reading["id"])
            self.out.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
            return reading
        if now - self.last_sel_at < 20.0:
            return None
        self.last_sel_at = now
        sid = strategy.read_selection(img)
        if sid and sid != self.last:
            self.last = sid
            payload = {"at": _now(), "source": "strategy_reader", "kind": "selection",
                       "id": sid, "name": self.names.get(sid)}
            self.out.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        return sid


class RosterPublisher:
    """编队页只读卡名；非商店画面每 25 秒试一次。写 bus\\roster.json。"""

    def __init__(self, out: Path):
        self.out = out
        self.last_at = 0.0
        self.last = None

    def feed(self, img):
        now = time.time()
        if now - self.last_at < 25.0:
            return None
        self.last_at = now
        r = roster.read(img)
        if not r or not r.get("cards"):
            return None
        key = tuple(c["name"] for c in r["cards"])
        if key == self.last:
            return r
        self.last = key
        payload = {"at": _now(), "source": "roster_reader"}
        payload.update(r)
        self.out.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        return r


class BanPublisher:
    """本局禁用页：非商店画面每 10 秒试一次，非该页 0.1 秒内退出。写 bus\\banned.json。"""

    def __init__(self, out: Path):
        self.out = out
        self.last_at = 0.0
        self.last = None

    def feed(self, img):
        now = time.time()
        if now - self.last_at < 10.0:
            return None
        self.last_at = now
        r = bans.read(img)
        if not r.get("coreBanned") and not r.get("additionalBanned"):
            return None
        key = (tuple(r["coreBanned"]), tuple(r["additionalBanned"]))
        if key == self.last:
            return r
        self.last = key
        payload = {"at": _now(), "source": "ban_covenant_reader"}
        payload.update(r)
        self.out.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        return r


class CustomPickPublisher:
    """自选编队页扫一次；只在非商店画面跑，20 秒最多一次。"""

    def __init__(self, out: Path):
        self.out = out
        self.last_at = 0.0
        self.reader = picks.CustomPickReader()

    def feed(self, img):
        now = time.time()
        if now - self.last_at < 20.0:
            return None
        self.last_at = now
        reading = self.reader.read(img)
        if not reading or not reading.get("isFinal"):
            return reading
        payload = {"at": _now(), "source": "custom_pick_reader"}
        payload.update(reading)
        self.out.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        return reading


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--file")
    ap.add_argument("--watch", action="store_true")
    ap.add_argument("--interval", type=float, default=0.4)
    args = ap.parse_args()

    catalog = load_catalog()
    if args.file:
        img = cv2.imdecode(np.fromfile(args.file, np.uint8), cv2.IMREAD_COLOR)
        open_ = has_cards(img)
        p = scan_shop(img, catalog) if open_ else {"cards": [], "shop_open": False}
        print(json.dumps(p, ensure_ascii=False, indent=2))
        print(json.dumps(eco.read_economy(img), ensure_ascii=False, indent=2))
        print(json.dumps({"health": vitals.read_health(img)}, ensure_ascii=False, indent=2))
        print(json.dumps({"result": result.read_result(img)}, ensure_ascii=False, indent=2))
        print(json.dumps(cov.read_covenant_bar(img).as_dict(), ensure_ascii=False, indent=2))
        print(json.dumps(er.read_enemies(img, detect_change=False), ensure_ascii=False, indent=2))
        print(json.dumps(field.read_field(img, shop_visible=True), ensure_ascii=False, indent=2))
        return

    if not args.watch:
        ap.error("要么 --file，要么 --watch")
    last_shop = None
    last_shop_at = 0.0
    enemy = EnemyPublisher(BUS / "enemy.json")
    route = RoutePublisher(BUS / "routes.json")
    economy = EconomyPublisher(BUS / "economy.json")
    vitals_pub = VitalsPublisher(BUS / "vitals.json")
    covenant = CovenantPublisher(BUS / "covenant.json")
    custom = CustomPickPublisher(BUS / "custom_picks.json")
    strategy_pub = StrategyPublisher(BUS / "strategy.json")
    ban_pub = BanPublisher(BUS / "banned.json")
    roster_pub = RosterPublisher(BUS / "roster.json")
    result_pub = ResultPublisher(BUS / "result.json")
    # 敌人提醒已经搬到 ws_pipeline（陪玩主循环）里，这里只负责 enemy.json 给面板用。
    # 两个进程都写 alert 会各叫一次，所以这里不再实例化 EnemyAlertPublisher。
    while True:
        img = capture_window()
        if img is None:
            time.sleep(2)
            continue
        enemy_res = enemy.feed(img)
        vitals_pub.feed(img)
        open_ = has_cards(img)
        route.feed(img, enemy.last or [], shop_open=open_)
        strategy_pub.feed(img, open_)
        if open_:
            now = time.time()
            if now - last_shop_at >= 1.0:
                last_shop_at = now
                p = scan_shop(img, catalog)
                try:
                    turn = json.loads(_SNAPSHOT.read_text(encoding="utf-8")).get("turn")
                except Exception:
                    turn = None
                economy.feed(img, turn)
                covenant.feed(img)
                names = [f"{c['slot']}:{c['name']}" for c in p["cards"]]
                if names != last_shop:
                    print(_now(), " | ".join(names) if names else "（无卡）", flush=True)
                    last_shop = names
        else:
            last_shop = None
            custom.feed(img)
            ban_pub.feed(img)
            roster_pub.feed(img)
            result_pub.feed(img)
        time.sleep(args.interval)


if __name__ == "__main__":
    main()
