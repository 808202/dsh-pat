# -*- coding: utf-8 -*-
"""路线预测的取数端：认棋盘 → 取本回合路线 → 按敌人名单过滤 → 写 bus\\routes.json。

陪玩主循环（ws_pipeline）和面板读屏（shop_live）都用这一份：
- shop_live 是主生产者（primary=True），每 3 秒一次；
- ws_pipeline 是替补（primary=False），只在 routes.json 超过 5 秒没人更新时接手，
  避免两个进程各认一次棋盘抢 CPU。
只读画面，不向游戏发任何输入。
"""

from __future__ import annotations

import json
import os
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
BUS = HERE.parent / "bus"
CONFIG = BUS / "assistant-config.json"
SNAPSHOT = BUS / "snapshot.json"
OUT = BUS / "routes.json"

import routes as route_mod  # noqa: E402

# 路线只在准备阶段有意义；战斗/结算时覆盖层也会自动收起。
SHOW_PHASES = ("rest", "mutate", "setup")

# 覆盖层/面板统一用的路线状态文案。状态码写进 routes.json，显示端不再自己猜。
STATE_TEXT = {
    "ok": "",
    "board_unconfirmed": "棋盘未确认，等待场上识别",
    "map_unknown": "地图未认出来",
    "mode_unknown": "模式未定",
    "level_unknown": "本回合关卡未找到",
    "boss_pending": "首领未确认",
    "no_route": "本回合没有出怪",
    "fly_hidden": "飞行路径已隐藏",
    "unavailable": "路线暂不可用",
}


def mark_state(payload: dict) -> dict:
    """给 routes.json 补 state / statusText；可用优先用 view 里已带的 state。"""
    state = str(payload.get("state") or "")
    if not state or state == "ok":
        if payload.get("available") is False:
            note = str(payload.get("note") or "")
            if "棋盘" in note:
                state = "board_unconfirmed"
            elif "首领" in note:
                state = "boss_pending"
            elif "地图" in note:
                state = "map_unknown"
            elif "模式" in note:
                state = "mode_unknown"
            elif "关卡" in note:
                state = "level_unknown"
            else:
                state = "unavailable"
        elif not (payload.get("routes") or []):
            state = "fly_hidden" if "fly" in (payload.get("hiddenMotions") or []) else "no_route"
        else:
            state = "ok"
    payload["state"] = state
    text = STATE_TEXT.get(state)
    if text:
        payload["statusText"] = text
    else:
        payload.pop("statusText", None)
    return payload


def _json(path: Path, default=None):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except Exception:
        return default


def _now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S")


class RoutePublisher:
    """按地图 + 回合取路线；节流、相位、主/替补都在这里收口。"""

    def __init__(self, out: Path | None = None, min_interval: float = 3.0, primary: bool = True, ocr=None):
        self.out = Path(out) if out else OUT
        self.min_interval = float(min_interval)
        self.primary = bool(primary)
        self.ocr = ocr
        self.board = None
        self.mode = None
        self.mode_at = 0.0
        self.last_at = 0.0
        self.last_write = 0.0

    def enabled(self) -> bool:
        cfg = _json(CONFIG, {}) or {}
        return bool((cfg.get("overlay") or {}).get("routes"))

    def _another_active(self, now: float) -> bool:
        if self.primary:
            return False
        try:
            mtime = self.out.stat().st_mtime
        except OSError:
            return False
        # 别人刚写过就让它写；自己刚写过的不算。
        return mtime > self.last_write + 0.5 and now - mtime < 5.0

    def _keep_recent(self, turn) -> bool:
        """棋盘暂时认不出时，别用 unavailable 覆盖 12 秒内的有效路线。

        覆盖层的有效期是 15 秒；只要上一份有效路线还是本回合的，就让它自然过期，
        避免休整期每 6 秒写一次 board_unconfirmed，把刚认出来的路线冲掉。
        """
        try:
            old = _json(self.out, {}) or {}
            if old.get("available") and old.get("round") == turn:
                return time.time() - self.out.stat().st_mtime < 12.0
        except Exception:
            pass
        return False

    def feed(self, img, enemy_names=None, turn=None, shop_open: bool = False):
        if not self.enabled():
            return None
        now = time.time()
        if now - self.last_at < self.min_interval:
            return None
        if self._another_active(now):
            return None
        self.last_at = now

        snap = _json(SNAPSHOT, {}) or {}
        snap_at = snap.get("at")
        snap_fresh = not isinstance(snap_at, (int, float)) or (time.time() * 1000 - float(snap_at) < 60_000)
        phase = snap.get("phase") if snap_fresh else None
        if phase is not None and phase not in SHOW_PHASES:
            return None
        if turn is None:
            turn = snap.get("turn")
        if not isinstance(turn, int) or turn <= 0:
            return None

        if now - self.mode_at > 30.0 or not self.mode:
            self.mode = (route_mod.read_mode(img, ocr=self.ocr) or {}).get("mode")
            self.mode_at = now
        boss_id = route_mod.boss_id_from_name((snap.get("setup") or {}).get("boss"))
        if self.board is None:
            from board_recognizer import BoardRecognizer

            self.board = BoardRecognizer()
        # 商店展开时棋盘换成 expanded 相机，且下半部会被卡面/遮罩压住：
        # 用 expanded 相机 + 20 分阈值（仍要求 gap≥5）。商店收起才用 collapsed/11 分。
        rec = self.board.recognize(
            img,
            collapsed=False if shop_open else True,
            max_score=20.0 if shop_open else 11.0,
        )
        if rec.get("rejection"):
            if self._keep_recent(turn):
                return None
            payload = {
                "at": _now(),
                "available": False,
                "state": "board_unconfirmed",
                "statusText": STATE_TEXT["board_unconfirmed"],
                "note": "棋盘未确认",
                "recognition": rec,
                "round": turn,
                "shopOpen": bool(shop_open),
            }
        else:
            solo = bool(self.mode and str(self.mode).startswith("mode_single"))
            view = route_mod.view(rec["mapId"], turn, solo=solo, boss_id=boss_id, mode=self.mode)
            view["at"] = _now()
            view["recognition"] = rec
            view["shopOpen"] = bool(shop_open)
            if enemy_names:
                view = route_mod.filter_motions(view, list(enemy_names))
                motions = view.get("motionFilter") or []
                # 只写“确认有/确认没有”；名单里全是没见过的名字时不写，覆盖层按未知处理。
                if motions:
                    view["flyDetected"] = "fly" in motions
            payload = mark_state(view)

        tmp = self.out.with_name(f"{self.out.name}.{os.getpid()}.tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, self.out)
        self.last_write = time.time()
        return payload
