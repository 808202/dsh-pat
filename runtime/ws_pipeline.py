r"""卫戍协议 · 事件流管线（读屏 → 观察 → 状态机 → events.jsonl）

一次 OCR 全屏，把所有文字按框的位置分配给各个区域（比逐块 OCR 快很多）：
  回合 / 倒计时 / 四个玩家血量 / 剩余可放置 / 视角标签 / 中间横幅 / 敌人百分比

用法：
  python ws_pipeline.py --video "录屏.mp4" --step 2      # 重放录屏验证
  python ws_pipeline.py --live --interval 2             # 实时读游戏窗口

产出：
  D:\AI-Backup\pat\bus\events.jsonl     每行一个事件（含一句人话 text）
  D:\AI-Backup\pat\bus\rollups.jsonl    每回合一条汇总
"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

sys.stdout.reconfigure(encoding="utf-8")

import cv2
import numpy as np
from maa.controller import Win32Controller
from maa.define import MaaWin32ScreencapMethodEnum as M
from maa.pipeline import JOCR, JRecognitionType
from maa.resource import Resource
from maa.tasker import Tasker
from maa.toolkit import Toolkit

BUS = Path(r"D:\AI-Backup\pat\bus")
BUS.mkdir(parents=True, exist_ok=True)
EVENTS = BUS / "events.jsonl"
ROLLUPS = BUS / "rollups.jsonl"
CAPTURE_REQUEST = BUS / "capture-request.json"
CAPTURE_REPLY = BUS / "capture-reply.json"
LIVE_SHOT = BUS / "live.jpg"


def _take_capture_request():
    """取走一次性的抓帧请求；没有就返回 None。"""
    try:
        if not CAPTURE_REQUEST.exists():
            return None
        req = json.loads(CAPTURE_REQUEST.read_text(encoding="utf-8"))
        CAPTURE_REQUEST.unlink(missing_ok=True)
        return req if isinstance(req, dict) else None
    except Exception:
        try:
            CAPTURE_REQUEST.unlink(missing_ok=True)
        except Exception:
            pass
        return None


def _write_capture_reply(req, ok, **extra):
    """把抓帧结果写给 pat_screen；原子写，避免读到半截 JSON。"""
    data = {
        "id": (req or {}).get("id"),
        "ok": bool(ok),
        "at": datetime.now().astimezone().isoformat(timespec="seconds"),
    }
    data.update(extra)
    tmp = CAPTURE_REPLY.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, CAPTURE_REPLY)

RES = Path(r"D:\AI-Backup\pat\maa_app\resource")
FF = r"D:\Tools\ffmpeg\bin\ffmpeg.exe"


def _enable_dpi_awareness() -> None:
    """必须先做：不声明 DPI 感知时，2560×1440 / 200% 缩放会被系统当成 1280×720，
    抓到的窗口矩形和像素都是缩放过的，OCR 全落空。"""
    import ctypes

    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)  # PER_MONITOR_AWARE
        return
    except Exception:
        pass
    try:
        ctypes.windll.user32.SetProcessDPIAware()
    except Exception:
        pass


_enable_dpi_awareness()


def _system_idle_sec() -> float:
    """Windows 系统空闲秒数（最后一次键鼠输入到现在）。

    dsh-pat 的空档闲聊要求 lean.idleSec >= 20；以前这里固定写 0.1，导致
    冷笑话/冷知识永远不会触发。GetLastInputInfo 只读系统输入时间，不碰游戏。
    """
    import ctypes
    from ctypes import wintypes

    class LASTINPUTINFO(ctypes.Structure):
        _fields_ = [("cbSize", wintypes.UINT), ("dwTime", wintypes.DWORD)]

    try:
        info = LASTINPUTINFO()
        info.cbSize = ctypes.sizeof(info)
        if not ctypes.windll.user32.GetLastInputInfo(ctypes.byref(info)):
            return 0.0
        kernel32 = ctypes.windll.kernel32
        kernel32.GetTickCount64.restype = ctypes.c_ulonglong
        now = int(kernel32.GetTickCount64())
        # dwTime 是 32 位，GetTickCount64 取低 32 位再算差值，兼容 49.7 天回绕。
        elapsed = (now & 0xFFFFFFFF) - int(info.dwTime)
        if elapsed < 0:
            elapsed += 1 << 32
        return max(0.0, elapsed / 1000.0)
    except Exception:
        return 0.0


# 血条先不读：四分位血条容易看错，读不到还会被判成"出局"（ta 2026-12-02 的决定）
READ_HP = False
# 区域改用锚定式（ws_anchors），旧的绝对像素 ROI 只留作回滚
ANCHOR_ONLY = True
# 文字区的二值化阈值。结算页是深底红字，默认 140 会把红字整段吃掉（只剩"模拟中断"）
TEXT_TH = {"result": 90, "round": 120}

# 基准 2560×1440 的 ROI（x, y, w, h）
BASE_W, BASE_H = 2560, 1440
ROIS = {
    "round": (960, 10, 260, 70),
    "countdown": (2310, 60, 185, 100),
    "hp1": (112, 405, 66, 50),
    "hp2": (112, 545, 66, 50),
    "hp3": (112, 698, 66, 50),
    "hp4": (112, 848, 66, 50),
    "slot": (2425, 790, 115, 60),
    "view": (1230, 1210, 220, 80),
    "hint": (1120, 0, 520, 110),
    # 单人局：生命（顶部城堡图标右侧）、资金（右下菱形）、盟约层数（顶部那排）
    "hp_solo": (1490, 18, 112, 62),
    "deploy_cost": (2340, 1150, 220, 140),
    "bonds": (1050, 150, 470, 190),
}
CENTER = (int(BASE_W * 0.15), int(BASE_H * 0.28), int(BASE_W * 0.70), int(BASE_H * 0.44))
ENEMY = (int(BASE_W * 0.78), int(BASE_H * 0.02), int(BASE_W * 0.22), int(BASE_H * 0.16))

ROI_FILE = BUS / "ws-rois.json"


def load_hp_layouts() -> dict[str, dict]:
    """血量坐标按"人数"存多套：3 人局和 4 人局位置不同。

    文件格式（ws-rois.json）：
      {"hp_layouts": {"4": {"hp1": [x,y,w,h], ...}, "3": {...}}, "countdown": [...], ...}
    兼容老格式：顶层直接写 hp1~hp4 时，当作 4 人局那套。
    """
    layouts: dict[str, dict] = {}
    if ROI_FILE.exists():
        try:
            data = json.loads(ROI_FILE.read_text(encoding="utf-8"))
            raw = data.get("hp_layouts")
            if isinstance(raw, dict):
                for k, v in raw.items():
                    if isinstance(v, dict):
                        layouts[str(k)] = {kk: tuple(int(x) for x in vv) for kk, vv in v.items()
                                           if isinstance(vv, (list, tuple)) and len(vv) == 4}
            legacy = {kk: tuple(int(x) for x in data[kk]) for kk in ("hp1", "hp2", "hp3", "hp4")
                      if kk in data and isinstance(data[kk], (list, tuple)) and len(data[kk]) == 4}
            if legacy:
                layouts.setdefault("4", legacy)
        except Exception as error:
            print("读 hp 布局失败:", error)
    if "4" not in layouts:
        layouts["4"] = {k: ROIS[k] for k in ("hp1", "hp2", "hp3", "hp4")}
    return layouts


def read_hp_digits(img, box) -> int | None:
    """血量数字：头像右下角那两位数，白字带描边，很小。

    先按亮度抠出白字块 → 只留高够的连通域 → 并成一个框 → 放大 8 倍 → det+rec。
    读不到返回 None（不返回 0，0 会被当成已死）。
    """
    x, y, w, h = box
    crop = img[max(0, y):y + h, max(0, x):x + w]
    if crop.size == 0:
        return None
    hsv = cv2.cvtColor(crop, cv2.COLOR_BGR2HSV)
    mask = ((hsv[:, :, 2] > 185) & (hsv[:, :, 1] < 100)).astype(np.uint8) * 255
    if mask.sum() == 0:
        return None
    num, _labels, stats, _ = cv2.connectedComponentsWithStats(mask, 8)
    xs, ys, xe, ye = [], [], [], []
    for i in range(1, num):
        cw, ch = stats[i][2], stats[i][3]
        area = stats[i][4]
        if ch < 9 or area < 18:
            continue
        xs.append(stats[i][0]); ys.append(stats[i][1])
        xe.append(stats[i][0] + cw); ye.append(stats[i][1] + ch)
    if not xs:
        return None
    x0, y0 = max(0, min(xs) - 3), max(0, min(ys) - 3)
    x1, y1 = min(crop.shape[1], max(xe) + 3), min(crop.shape[0], max(ye) + 3)
    sub = 255 - mask[y0:y1, x0:x1]
    big = cv2.resize(sub, None, fx=8, fy=8, interpolation=cv2.INTER_LANCZOS4)
    big = cv2.copyMakeBorder(big, 40, 40, 40, 40, cv2.BORDER_CONSTANT, value=255)
    res, _ = _hp_engine()(cv2.cvtColor(big, cv2.COLOR_GRAY2BGR))
    first = ""
    if res:
        first = re.sub(r"\D", "", "".join(str(r[1]) for r in res))

    # 第二意见：整块放大 4 倍、灰度、直接 rec（不抠字）
    second = ""
    try:
        alt = cv2.resize(crop, None, fx=4, fy=4, interpolation=cv2.INTER_CUBIC)
        alt = cv2.cvtColor(alt, cv2.COLOR_BGR2GRAY)
        alt = cv2.copyMakeBorder(alt, 24, 24, 24, 24, cv2.BORDER_CONSTANT, value=255)
        res2, _ = _hp_engine()(cv2.cvtColor(alt, cv2.COLOR_GRAY2BGR),
                               use_det=False, use_cls=False, use_rec=True)
        if res2:
            second = re.sub(r"\D", "", str(res2[0][0]))
    except Exception:
        second = ""

    # 只有两种读法一致（或其中一种读不出、另一种是合理 1~2 位数）才采信
    def ok(v: str) -> bool:
        return v.isdigit() and 1 <= len(v) <= 2 and int(v) <= 99

    if ok(first) and ok(second):
        return int(first) if first == second else None
    if ok(first) and not second:
        return int(first)
    if ok(second) and not first:
        return int(second)
    return None


_hp_engine_instance = None


def _hp_engine():
    global _hp_engine_instance
    if _hp_engine_instance is None:
        import os
        from rapidocr_onnxruntime import RapidOCR
        _hp_engine_instance = RapidOCR(
            intra_op_num_threads=max(1, int(os.environ.get("PAT_OCR_THREADS") or 1)),
            inter_op_num_threads=1,
        )
    return _hp_engine_instance


def read_hp(img, feed, layouts: dict[str, dict]) -> tuple[list[int | None], str]:
    """试每一套人数布局，选"读出数字最多"的那套。返回 (血量列表, 用的布局名)。"""
    best: tuple[list[int | None], str] = ([None] * 4, "")
    best_hits = -1
    for name, boxes in layouts.items():
        values: list[int | None] = []
        hits = 0
        for key in ("hp1", "hp2", "hp3", "hp4"):
            box = boxes.get(key)
            if not box:
                values.append(None)
                continue
            got = feed.ocr_regions(img, {key: box}).get(key, "")
            digits_only = re.sub(r"\D", "", got or "")
            if digits_only:
                values.append(int(digits_only[0]))
                hits += 1
            else:
                # 读不到 ≠ 已死：交给上层"连续 3 帧"判定，别在这里下结论
                values.append(None)
        if hits > best_hits:
            best, best_hits = (values, name), hits
    return best


def load_rois() -> dict:
    """ROI 放配置文件，改坐标不用动代码。

    注意：配置文件里可能只有一部分键（比如只标了血量），
    其余的要沿用默认值，不能整个替换掉。
    """
    rois = dict(ROIS)
    if ROI_FILE.exists():
        try:
            data = json.loads(ROI_FILE.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                for key, val in data.items():
                    if isinstance(val, (list, tuple)) and len(val) == 4:
                        rois[key] = tuple(int(v) for v in val)
        except Exception as error:
            print("ROI 文件读不了，用默认:", error)
    return rois


def save_rois(rois: dict) -> None:
    ROI_FILE.write_text(json.dumps({k: list(v) for k, v in rois.items()}, ensure_ascii=False, indent=1),
                        encoding="utf-8")


def dump_crops(img, rois: dict, outdir: Path) -> None:
    """把每个 ROI 里裁到的东西存成图，用来检查框准不准。"""
    outdir.mkdir(parents=True, exist_ok=True)
    h, w = img.shape[:2]
    for key, roi in rois.items():
        x, y, bw, bh = scale(roi, w, h)
        crop = img[max(0, y): y + bh, max(0, x): x + bw]
        if crop.size:
            big = cv2.resize(crop, None, fx=3, fy=3, interpolation=cv2.INTER_CUBIC)
            cv2.imwrite(str(outdir / f"roi-{key}.png"), big)
    print("裁剪图已存:", outdir)

BANNERS = {
    "作战结束": ("settle", 0.8, "这波收尾了，看看漏没漏"),
    "完美作战": ("perfect", 1.0, "漂亮，这波一个没漏"),
    "协防阶段": ("coop", 0.9, "进协防了，没漏的兜一下"),
}


def scale(box, w, h):
    x, y, bw, bh = box
    return (int(x * w / BASE_W), int(y * h / BASE_H), int(bw * w / BASE_W), int(bh * h / BASE_H))



PAT_EVENTS = Path(r"D:\AI-Backup\pat\bus\events.json")
# 新事件类型 → dsh-pat 认的类型（叫不叫醒由 dsh-pat 的 wake tier 决定）
_MIRROR_TYPE = {
    # 是不是叫她起来，交给 dsh-pat 按「档位」决定；这里只把类型翻成它认识的
    "game_start": "game-start",
    "game_over": "game-over",
    "perfect": "perfect",
    "coop": "coop",
    "boss": "boss",
    "round": "round",
    "battle": "turn",
    "loss": "loss",
    "hp_low": "hp-low",
    "view_self": "view-self",
    "dead": "dead",
    "alive": "alive",
    "settle": "settle",
    "rest": "note",
    "mutate": "note",
    "view": "note",
    "round_end": "note",
    "leak": "note",
    "friend_join": "note",
    "covenant": "covenant",   # 盟约层数变化：只有跨里程碑时 brief 才叫醒
    "setup": "note",      # 开局信息：同上
}
_MIRROR_KEEP = 200


def _mirror_event(ev: dict) -> None:
    """把一条事件追加进 dsh-pat 读的 events.json（保留最近 200 条）。失败不影响主流程。"""
    try:
        try:
            data = json.loads(PAT_EVENTS.read_text(encoding="utf-8"))
            if not isinstance(data, list):
                data = []
        except Exception:
            data = []
        at = int(datetime.now().timestamp() * 1000)
        payload = dict(ev.get("data") or {})
        payload["round"] = ev.get("round")
        payload["phase"] = ev.get("phase")
        payload["text"] = ev.get("text")
        payload["seq"] = ev.get("seq")
        data.append(
            {
                "at": at,
                "type": _MIRROR_TYPE.get(ev.get("type"), "round"),
                "source": ev.get("type"),
                "data": payload,
            }
        )
        del data[:-_MIRROR_KEEP]
        tmp = PAT_EVENTS.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, PAT_EVENTS)
    except Exception as error:
        print(f"  （镜像事件失败：{error}）")


import ws_covenant_effects

SNAPSHOT_FILE = Path(r"D:\AI-Backup\pat\bus\snapshot.json")
LEAN_FILE = Path(r"D:\AI-Backup\pat\bus\lean.json")


def _covenant_traits(bonds: list[dict]) -> list[dict]:
    """盟约 → 面板条目：名字、层数、激活所需人数、效果原文（抄自助手数据）。"""
    out = []
    for item in bonds:
        name = str(item.get("name") or "").strip()
        if not name:
            continue
        info = ws_covenant_effects.lookup(name)
        entry = {"name": name, "level": item.get("level")}
        if info:
            entry["need"] = info.get("activateCount")
            entry["effect"] = (info.get("lines") or [""])[0][:180]
        out.append(entry)
    return out


def _round_confidence(stream) -> str:
    """给面板一个“这个回合数可不可信”的标记，不改变 OCR 结果本身。"""
    phase = getattr(stream, "phase", "unknown")
    rnd = getattr(stream, "round", 0)
    if not rnd:
        return "unknown"
    if phase in ("battle", "boss", "settle", "coop"):
        return "held"
    if phase in ("rest", "mutate", "setup"):
        return "confirmed"
    return "unknown"


def _write_compat(obs: dict, stream) -> None:
    """给 dsh-pat 的老功能写兼容文件（面板 / 血量见底唱歌）。失败不影响主流程。"""
    try:
        snap = {
            "at": int(datetime.now().timestamp() * 1000),
            "turn": stream.round if getattr(stream, "round", 0) > 0 else None,
            "turnConfidence": _round_confidence(stream),
            "traits": _covenant_traits(obs.get("bonds") or []),
            "deployCost": obs.get("deploy_cost"),
            "topLevel": None,
            "shop": [],
            "spectating": bool(obs.get("view") and obs.get("view") != "自己"),
            "hp": list(obs.get("hp") or []),
            "phase": stream.phase,
            "source": "ws_pipeline",
            "setup": getattr(stream, "setup", None),
        }
        tmp = SNAPSHOT_FILE.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(snap, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, SNAPSHOT_FILE)

        lives = [v for v in (obs.get("hp") or []) if isinstance(v, int) and v > 0]
        lean = {
            "at": snap["at"],
            "turn": snap["turn"],
            "lives": lives,
            "own": 0,
            "ownHp": lives[0] if lives else None,
            "rest": stream.phase == "rest",
            "idleSec": round(_system_idle_sec(), 1),
            "source": "ws_pipeline",
        }
        tmp2 = LEAN_FILE.with_suffix(".json.tmp")
        tmp2.write_text(json.dumps(lean, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp2, LEAN_FILE)
    except Exception as error:
        print(f"  （兼容文件写入失败：{error}）")


def _setup_text(info: dict) -> str:
    import ws_setup

    return ws_setup.describe(info)


def _spawn_hint(rnd: int) -> dict:
    """拿助手的出怪数据算"这回合要防什么"。数据缺了就安静返回空。"""
    try:
        from ws_spawns import describe_round, load
        info = describe_round(load(), rnd)
        return {
            "sentence": info.get("sentence", ""),
            "groups": [
                {
                    "name": g.get("name"),
                    "type": g.get("type"),
                    "prob": g.get("prob"),
                    "segments": g.get("segments"),
                    "count": g.get("count"),
                    "main": g.get("mainEnemies"),
                }
                for g in (info.get("groups") or [])[:4]
            ],
        }
    except Exception as error:
        print(f"  （出怪数据不可用：{error}）")
        return {}


class MaaOCR:
    """MaaFramework 全屏 OCR，一次拿回所有文字框，再按 ROI 分配。

    高效雅雅那套识别就是 MaaFramework；同一张 2560×1440 实拍帧：
    MAA 0.25~0.9s / 约 1 核，RapidOCR 2.4~4.0s / 1 核。
    识别结果按文字框中心点落进哪个 ROI 来分；不裁剪、不拼图，少一次推理开销。
    """

    def __init__(self) -> None:
        self.resource = None
        self.tasker = None
        self.controller = None
        self.error = ""
        self.retry_at = 0.0

    def _init(self) -> bool:
        if self.tasker is not None:
            return True
        if self.error and time.time() < self.retry_at:
            return False
        try:
            resource = Resource()
            if not resource.post_bundle(str(RES)).wait().succeeded:
                raise RuntimeError("资源包加载失败")
            wins = Toolkit.find_desktop_windows()
            title = os.environ.get("PAT_WINDOW_TITLE") or "明日方舟"
            named = [w for w in wins if str(getattr(w, "window_name", "") or "").strip()]
            win = next((w for w in named if getattr(w, "window_name", "") == title), None)
            if win is None:
                win = next((w for w in named if "dsh-pet" in str(w.window_name)), None)
            if win is None:
                win = next(iter(named), None)
            if win is None:
                raise RuntimeError("没有可绑定的桌面窗口")
            # 只用 Null 截图方式：OCR 的图是我们自己传进去的，不需要控制器再截屏。
            # GDI 对最小化/不渲染的窗口会 BitBlt 失败，Null 不受影响。
            ctrl = Win32Controller(win.hwnd, screencap_method=M.Null)
            if not ctrl.post_connection().wait().succeeded:
                raise RuntimeError("控制器连接失败")
            tasker = Tasker()
            if not tasker.bind(resource, ctrl):
                raise RuntimeError("Tasker 绑定失败")
            self.resource, self.controller, self.tasker = resource, ctrl, tasker
            self.error = ""
            return True
        except Exception as error:
            self.error = f"{type(error).__name__}: {error}"
            self.retry_at = time.time() + 30.0
            return False

    def results(self, img):
        """原样返回 MAA 的 OCRResult 列表；失败返回 None。"""
        if not self._init():
            return None
        h, w = img.shape[:2]
        try:
            job = self.tasker.post_recognition(
                JRecognitionType.OCR, JOCR(roi=(0, 0, w, h)), img
            ).wait()
            if not job.succeeded:
                return None
            detail = job.get()
            if detail is None:
                return None
            results = []
            for node in detail.nodes:
                reco = node.recognition
                if reco is not None and reco.all_results:
                    results.extend(reco.all_results)
            return results or None
        except Exception as error:
            # 这一帧失败就回退 RapidOCR；30 秒后再试一次 MAA，不把整晚的读屏带崩。
            self.error = f"{type(error).__name__}: {error}"
            self.retry_at = time.time() + 30.0
            self.tasker = None
            return None

    def ocr(self, img, rois: dict) -> dict | None:
        results = self.results(img)
        if results is None:
            return None
        buckets: dict[str, list[tuple[float, float, str]]] = {k: [] for k in rois}
        for item in results:
            text = str(getattr(item, "text", "") or "").strip()
            score = float(getattr(item, "score", 0) or 0)
            if not text or score < 0.5:
                continue
            box = getattr(item, "box", None)
            if not box or len(box) != 4:
                continue
            x, y, bw, bh = [float(v) for v in box]
            cx, cy = x + bw / 2.0, y + bh / 2.0
            hits = [
                key for key, (rx, ry, rw, rh) in rois.items()
                if rx <= cx <= rx + rw and ry <= cy <= ry + rh
            ]
            if not hits:
                continue
            # 读屏 ROI 有重叠：开局页的「确认本局信息」也落在「回合」框里，
            # 光按字典顺序会被回合抢走；先按文字内容认领，再按面积最小兜底。
            key = None
            if "确认本局信息" in text and "setup" in hits:
                key = "setup"
            elif "回合" in text and "round" in hits:
                key = "round"
            if key is None:
                key = min(hits, key=lambda k: rois[k][2] * rois[k][3])
            buckets[key].append((cy, cx, text))
        return {k: " ".join(t for _, _, t in sorted(v)) for k, v in buckets.items()}


class MaaEngine:
    """把 MAA OCR 包装成 RapidOCR 的调用形状，给 ws_economy 用。

    RapidOCR: engine(image) -> ([(box, text, score), ...], None)
    MAA:      engine(image) -> 同样的形状；失败时回退 RapidOCR。
    """

    def __init__(self, maa: MaaOCR, fallback=None) -> None:
        self.maa = maa
        self.fallback = fallback

    def __call__(self, img, **kwargs):
        if getattr(img, "ndim", 3) == 2:
            img = cv2.cvtColor(img, cv2.COLOR_GRAY2BGR)
        results = self.maa.results(img)
        if results is None:
            if self.fallback is not None:
                return self.fallback(img, **kwargs)
            return [], None
        out = []
        for item in results:
            box = getattr(item, "box", None)
            if not box or len(box) != 4:
                continue
            x, y, bw, bh = [float(v) for v in box]
            points = [[x, y], [x + bw, y], [x + bw, y + bh], [x, y + bh]]
            out.append((points, str(getattr(item, "text", "") or ""), float(getattr(item, "score", 0) or 0)))
        return out, None


class Feed:
    """复用同一套 OCR：把各个 ROI 裁出来放大、竖着拼一张图，只跑一次推理。

    为什么不用整帧 OCR：小字（血条数字、倒计时）在整帧里会被缩掉，读不出来。
    """

    def __init__(self) -> None:
        sys.path.insert(0, r"D:\AI-Backup\pat")
        import sensor_worker as sw

        self.sw = sw
        engine = (os.environ.get("PAT_OCR_ENGINE") or "").strip().lower()
        if not engine:
            try:
                cfg = json.loads((BUS / "assistant-config.json").read_text(encoding="utf-8"))
                engine = str(cfg.get("ocrEngine") or "maa").strip().lower()
            except Exception:
                engine = "maa"
        self.maa = MaaOCR() if engine != "rapidocr" else None
        self._maa_warned = False
        self._ocr_engine = MaaEngine(self.maa, sw.ENGINE) if self.maa is not None else sw.ENGINE

    def economy_engine(self):
        """经济/商店优先走 MAA；MAA 失败时 MaaEngine 内部回退 RapidOCR。"""
        return self._ocr_engine

    NUMERIC = ("hp1", "hp2", "hp3", "hp4")

    def read_round_badge(self, img) -> int | None:
        """只读顶栏回合牌（浅色牌 + 深色数字），rec-only，不跑检测。

        `round` 文字区同时框进了左边的盟约图标；二阶羁绊的「II」被 OCR 读成 11，
        是 12 月 10 日连续误判换局的根因。这里按雅雅 CollectionHudReader 的
        ROUND_REGION 单独裁回合牌（x=465..556, y=12..46 @1280×720），
        rec-only 拿到的 "回合 3" 去数字，既不会带进 II，也不会把牌面网格读成 1。
        """
        import cv2
        import re

        h, w = img.shape[:2]
        s = min(w / 1280.0, h / 720.0)
        x = int((w - 1280 * s) / 2 + 465 * s)
        y = int(12 * s)
        rw, rh = max(1, int(91 * s)), max(1, int(34 * s))
        crop = img[max(0, y): y + rh, max(0, x): x + rw]
        if crop.size == 0:
            return None
        gray = cv2.cvtColor(crop, cv2.COLOR_BGR2GRAY)
        gray = cv2.normalize(gray, None, 0, 255, cv2.NORM_MINMAX)
        gray = cv2.resize(gray, None, fx=3, fy=3, interpolation=cv2.INTER_CUBIC)
        res, _ = self._ocr_engine(cv2.cvtColor(gray, cv2.COLOR_GRAY2BGR),
                                  use_det=False, use_cls=False, use_rec=True)
        text = "".join(str(line[1] if len(line) > 1 else line[0]) for line in (res or []))
        text = re.sub(r"[^0-9]", "", text)
        if not text:
            return None
        n = int(text)
        return n if 1 <= n <= 40 else None

    def auto_hp(self, img, strip: tuple[int, int, int, int], max_n: int = 4) -> list[int | None]:
        """在左侧竖条里自动找血量数字（2/3/4 人局位置不同，所以不能写死坐标）。

        做法：找高亮的连通小块当候选 → 每个候选单独 rec-only → 认出数字的留下 → 按 y 排序。
        """
        x, y, bw, bh = strip
        crop = img[max(0, y): y + bh, max(0, x): x + bw]
        if crop.size == 0:
            return []
        gray = cv2.cvtColor(crop, cv2.COLOR_BGR2GRAY)
        _, mask = cv2.threshold(gray, 190, 255, cv2.THRESH_BINARY)
        n, labels, stats, cents = cv2.connectedComponentsWithStats(mask, 8)

        eng = self.sw.ENGINE
        found: list[tuple[int, int]] = []
        for i in range(1, n):
            cx, cy, cw, ch, area = stats[i]
            if not (60 <= area <= 6000):
                continue
            if not (6 <= cw <= 90 and 10 <= ch <= 90):
                continue
            if ch < cw * 0.6:  # 数字偏高瘦
                continue
            patch = crop[max(0, cy - 8): cy + ch + 8, max(0, cx - 8): cx + cw + 8]
            if patch.size == 0:
                continue
            pad = cv2.copyMakeBorder(patch, 20, 20, 20, 20, cv2.BORDER_CONSTANT, value=(255, 255, 255))
            pad = cv2.resize(pad, None, fx=2, fy=2, interpolation=cv2.INTER_CUBIC)
            res, _ = eng(pad, use_det=False, use_cls=False, use_rec=True)
            if not res:
                continue
            text, score = res[0][0], float(res[0][1])
            digits_only = re.sub(r"\D", "", text or "")
            if score >= 0.6 and 1 <= len(digits_only) <= 2:
                found.append((cy + ch // 2, int(digits_only)))

        found.sort()
        return [v for _, v in found[:max_n]]

    def _cache(self) -> dict:
        if not hasattr(self, "_c"):
            self._c = {}
        return self._c

    def _covenant_pass(self, crop, k: int, name_floor: float = 0.40, mode: str = "gray"):
        """放大跑一次 OCR，返回（名字, 数字）两组 (cx, cy, value)。

        只喂"数字+名字"那一条带子（不要整块图标）——实测整块时图标圆环
        会把数字的检测框搅乱，77/58/46 这种两位数经常整颗读丢；裁成
        0.50~0.92 高度、放大 4~6 倍后，数字和名字都能干净读出来。

        mode="th" 是补刀档：HUD 亮的时候数字比名字更白，二值化后个位数
        （"2"）反而比灰度图好读；但暗场景（层数叠加已禁用那种）会全丢，
        所以只当第二遍用，不当主档。
        """
        ch = crop.shape[0]
        gray = cv2.cvtColor(crop, cv2.COLOR_BGR2GRAY) if crop.shape[2] == 3 else crop
        if mode == "th":
            gray = cv2.threshold(gray, 150, 255, cv2.THRESH_BINARY)[1]
        big = cv2.resize(gray, None, fx=k, fy=k, interpolation=cv2.INTER_CUBIC)
        res, _ = self._ocr_engine(big, use_cls=False)
        names, nums = [], []
        for box_, text, score in (res or []):
            t = (text or "").strip()
            if not t:
                continue
            xs = [p[0] / k for p in box_]
            ys = [p[1] / k for p in box_]
            cx, cy = sum(xs) / 4, sum(ys) / 4
            if re.fullmatch(r"\d{1,2}", t) and float(score) >= 0.45:
                nums.append((cx, cy, int(t)))
            elif (
                re.fullmatch(r"[\u4e00-\u9fff]{2,6}", t)
                and float(score) >= 0.85
                and cy > ch * name_floor   # 名字在数字下面，别把上面飘过的字当成盟约
            ):
                names.append((cx, cy, t))
        return names, nums

    def _maa_covenant_levels(self, crop, names, offset: int) -> list[tuple[float, float, int]]:
        """MAA 读名字很稳，但盟约层数的小数字在整块里容易被漏掉。

        名字上方紧贴着一枚层数徽章；按名字中心裁一条窄带（约 0.30~0.08 个
        盟约条高度）放大 10 倍单独送 MAA，数字的识别率比整块高很多。
        读不到就按 0 层处理；每个名字都补一次，成本只有几次小图 OCR。
        """
        ch, cw = crop.shape[:2]
        out: list[tuple[float, float, int]] = []
        for cx, cy, _name in names:
            full_y = int(cy + offset)
            y0 = max(0, full_y - int(ch * 0.30))
            y1 = min(ch, full_y - int(ch * 0.08))
            half = max(10, int(ch * 0.10))
            x0 = max(0, int(cx) - half)
            x1 = min(cw, int(cx) + half)
            patch = crop[y0:y1, x0:x1]
            if patch.size == 0:
                continue
            big = cv2.resize(
                cv2.cvtColor(patch, cv2.COLOR_BGR2GRAY), None,
                fx=10, fy=10, interpolation=cv2.INTER_CUBIC,
            )
            best = 0
            best_score = 0.0
            for item in (self.maa.results(big) or []):
                text = str(getattr(item, "text", "") or "").strip()
                score = float(getattr(item, "score", 0) or 0)
                if re.fullmatch(r"\d{1,2}", text) and score >= 0.55 and score > best_score:
                    best, best_score = int(text), score
            out.append((float(cx), float(cy), best))
        return out

    def read_covenant(self, img, box) -> list[dict]:
        """盟约条：图标下面一行是名字，名字正上方是层数徽章。

        不做模板匹配——实拍里名字和层数都是清晰白字，带框 OCR 后按 x 配对就够，
        而且能直接读到名字（层数模板只认数字，不认是哪个盟约）。

        主档只读名字+数字那一条带子（0.50~0.92 高，4x）；读不到名字时
        退到整块老路子（720p 用 6x/5x）兜底。
        """
        x, y, bw, bh = box
        crop = img[max(0, y): y + bh, max(0, x): x + bw]
        if crop.size == 0:
            return []
        band = crop[int(bh * 0.50): int(bh * 0.92), :]
        names, nums = ([], [])
        name_offset = int(bh * 0.50)
        band_k = 4 if bh >= 120 else 6
        if band.size:
            names, nums = self._covenant_pass(band, band_k)
            # 只有"名字读到了、一个数字都没读到"才补刀。盟约本来就允许 0 层
            # （没徽章），按"数字少于名字"去补会每帧都跑两遍 OCR，白烧一倍时间。
            if names and not nums:
                if band_k == 4:
                    # 1080p：上二值化补一刀（亮帧里个位数"2"灰度会漏）
                    extra_names, extra_nums = self._covenant_pass(band, band_k, mode="th")
                else:
                    # 720p 战斗帧：数字紧贴带子上沿，会被裁掉半截；
                    # 改走整块 6x（老路子，名字+数字都在）
                    extra_names, extra_nums = self._covenant_pass(crop, band_k, name_floor=0.55)
                    # 整块坐标要换算回带子坐标系，否则配对时 y 差一个带子偏移
                    extra_nums = [(nx, ny - bh * 0.50, v) for nx, ny, v in extra_nums]
                seen = [n[0] for n in nums]
                for nx, ny, v in extra_nums:
                    if all(abs(nx - sx) > 15 for sx in seen):
                        nums.append((nx, ny, v))
                        seen.append(nx)
        if not names:
            main_k = 6 if bh < 110 else (3 if bh < 200 else 2)
            names, nums = self._covenant_pass(crop, main_k, name_floor=0.55)
            name_offset = 0
            if not nums and main_k > 3:
                retry_names, retry_nums = self._covenant_pass(crop, main_k - 1, name_floor=0.55)
                if retry_nums:
                    names, nums = retry_names, retry_nums
        if not names:
            return []
        if self.maa is not None:
            # MAA 认名字稳，但小数字容易漏；按名字位置逐枚补读层数。
            nums = self._maa_covenant_levels(crop, names, name_offset)
        names.sort(key=lambda n: n[0])
        gaps = [b[0] - a[0] for a, b in zip(names, names[1:])]
        spacing = sorted(gaps)[len(gaps) // 2] if gaps else 108
        tol = spacing * 0.38   # 只认"就在这个图标正下方"的徽章，别抢隔壁的
        items = []
        nums_left = list(nums)   # 一个数字只能用一次，防止同一个 68 配给两个盟约
        for cx, cy, name in names:
            best = None
            for idx, (nx, ny, v) in enumerate(nums_left):
                if abs(nx - cx) <= tol and -70 <= (ny - cy) <= 0:
                    d = abs(nx - cx)
                    if best is None or d < best[0]:
                        best = (d, idx, v)
            if best:
                nums_left.pop(best[1])
                level = best[2]
            else:
                level = 0
            items.append({"name": name, "level": level, "x": int(cx)})
        return items

    def read_setup(self, img) -> dict | None:
        """开局页整页 OCR（贵，所以 1.5s 内只做一次；不是开局页直接 None）。"""
        import ws_setup

        now = time.time()
        if getattr(self, "_setup_at", 0) and now - self._setup_at < 1.5:
            return getattr(self, "_setup_cache", None)
        self._setup_at = now
        self._setup_cache = ws_setup.read(img, self._ocr_engine, scale=1 if self.maa is not None else 2)
        return self._setup_cache

    def _ocr_group(self, img, boxes: dict, th: int) -> dict:
        """把一堆框各自按「字够大」放大、二值化、竖着拼成一张图，一次推理。

        放大倍数按框高自适应（目标 ~200px 高）：1080p 的回合框 51px → 4x，
        720p 只有 34px → 6x；写死倍数会在 720p 上把「回合」两个字读丢。
        拼之前也别让某一块太宽（宽横幅会把整张画布拉宽、检测一降采样小字就没了）。
        """
        parts, keys = [], []
        MAXW = 1000
        for key, box in boxes.items():
            x1, y1, x2, y2 = [int(v) for v in box]
            patch = img[max(0, y1):y2, max(0, x1):x2]
            if patch.size == 0:
                continue
            gray = cv2.cvtColor(patch, cv2.COLOR_BGR2GRAY)
            h0 = max(1, gray.shape[0])
            k = max(2, min(6, int(round(200 / h0))))
            gray = cv2.resize(gray, None, fx=k, fy=k, interpolation=cv2.INTER_CUBIC)
            if gray.shape[1] > MAXW:
                ratio = MAXW / gray.shape[1]
                gray = cv2.resize(gray, (MAXW, max(1, round(gray.shape[0] * ratio))),
                                  interpolation=cv2.INTER_AREA)
            gray = np.where(gray > th, 255, 0).astype("uint8")
            parts.append(gray)
            keys.append(key)
        if not parts:
            return {}
        canvas_w = max(p.shape[1] for p in parts)
        pad = 24
        canvas_h = sum(p.shape[0] for p in parts) + pad * len(parts)
        canvas = np.zeros((canvas_h, canvas_w), dtype="uint8")
        spans = []
        y = 0
        for key, part in zip(keys, parts):
            canvas[y:y + part.shape[0], :part.shape[1]] = part
            spans.append((key, y, y + part.shape[0]))
            y += part.shape[0] + pad
        results, _ = self.sw.ENGINE(canvas, use_cls=False)
        out: dict[str, list[str]] = {k: [] for k in keys}
        for box, text, score in (results or []):
            if float(score) < 0.5:
                continue
            ys = [pt[1] for pt in box]
            cy = (min(ys) + max(ys)) / 2.0
            for key, start, end in spans:
                if start <= cy < end:
                    out[key].append((text or "").strip())
                    break
        return {k: " ".join(v) for k, v in out.items()}

    def ocr_regions(self, img, rois: dict) -> dict:
        """一次推理读所有文本区：同阈值的框拼成一张图（单框 1~2s 的固定开销太贵）。

        数字格（血条）走"跳过检测、直接识别"，只有真需要时才单独跑。
        每个区域带指纹缓存：画面没变就复用上次结果。
        """
        if self.maa is not None:
            maa_out = self.maa.ocr(img, rois)
            if maa_out is not None:
                return maa_out
            if not self._maa_warned and self.maa.error:
                print(f"  （MAA OCR 不可用，回退 RapidOCR：{self.maa.error}）")
                self._maa_warned = True
        out = {}
        eng = self.sw.ENGINE
        cache = self._cache()
        if len(cache) > 400:   # 跑一整晚也别让指纹缓存无限涨
            cache.clear()
        groups: dict[int, dict] = {}   # 阈值 -> {key: [x1,y1,x2,y2]}
        pending: dict[str, tuple] = {}
        for key, (x, y, bw, bh) in rois.items():
            crop = img[max(0, y): y + bh, max(0, x): x + bw]
            if crop.size == 0:
                out[key] = ""
                continue
            fp = (key, hash(crop.tobytes()))
            if fp in cache:
                out[key] = cache[fp]
                continue
            if key in self.NUMERIC:
                pad = cv2.copyMakeBorder(crop, 20, 20, 20, 20, cv2.BORDER_CONSTANT, value=(255, 255, 255))
                pad = cv2.resize(pad, None, fx=2, fy=2, interpolation=cv2.INTER_CUBIC)
                res, _ = eng(pad, use_det=False, use_cls=False, use_rec=True)
                text = (res[0][0] if res else "") or ""
                score = float(res[0][1]) if res else 0.0
                text = score >= 0.5 and text.strip() or ""
                # 只留数字；多读出来的（比如 "21" 其实是 "2" 加了噪声）取前一位
                digits_only = re.sub(r"\D", "", text)
                if len(digits_only) > 2:
                    digits_only = digits_only[:2]
                out[key] = digits_only
                cache[fp] = digits_only
            else:
                groups.setdefault(TEXT_TH.get(key, 140), {})[key] = [x, y, x + bw, y + bh]
                pending[key] = fp
        for th, boxes in groups.items():
            fresh = self._ocr_group(img, boxes, th)
            for key in boxes:
                text = fresh.get(key, "")
                out[key] = text
                cache[pending[key]] = text
        return out


def inside(item, roi) -> bool:
    x, y, w, h = roi
    bx, by, bw, bh = item["box"]
    cx, cy = bx + bw / 2, by + bh / 2
    return x <= cx <= x + w and y <= cy <= y + h


def digits(text: str) -> list[str]:
    return re.findall(r"\d+", text)


def add_round_badge(feed, img, got: dict) -> None:
    """`round` 文字区只用来确认“这是回合牌”；数值另走 rec-only 的回合牌读取。"""
    round_text = got.get("round") or ""
    if "回" not in round_text and "合" not in round_text:
        return
    badge = feed.read_round_badge(img)
    if badge is not None:
        got["round_badge"] = str(badge)


def observe(texts: dict, w: int, h: int) -> dict:
    """各区域文本 → 观察（结构化读屏结果）。"""
    obs = {"round": None, "countdown": None, "hp": [], "slot": None, "view": None,
           "result_lose": False, "result_win": False, "passed_round": None,
           "banner": None, "enemyPct": None, "raw": list(texts.values()), "lobby": False,
           "hint": texts.get("hint") or "", "center": texts.get("center") or "",
           "covenant": None, "setup": None}

    def num(key):
        d = digits(texts.get(key) or "")
        return int(d[0]) if d else None

    round_text = texts.get("round") or ""
    round_badge_text = texts.get("round_badge") or ""
    # 720p 上「回合」两个字常被读成「同合」「回台」，只要带"回"或"合"就当是那个徽章；
    # 单人局那格是 0/89、82 之类，一个"回/合"都不会有，还会被 1..40 挡掉。
    # 数值优先用 add_round_badge 的独立回合牌读数；没有时只接受「回合 12」这种
    # 数字在“回合”后面的严格格式，绝不从 "11 回合" 里取第一段数字：
    # 二阶羁绊图标常驻时，OCR 会把「II + 回合」读成 11，直接造成换局误判。
    if round_badge_text:
        d = digits(round_badge_text)
        obs["round"] = int(d[0]) if d else None
    elif "回" in round_text or "合" in round_text:
        m = re.search(r"回合\s*(\d{1,2})", round_text)
        obs["round"] = int(m.group(1)) if m else None
    # 单人「终极模拟」顶栏没有回合徽章（那是 0/89 之类的东西），会读出 89、789 这种
    # 明显越界的数——一律当没读到，宁可安静也不说错
    if obs["round"] is not None and not (1 <= obs["round"] <= 40):
        obs["round"] = None
    obs["countdown"] = num("countdown")
    obs["slot"] = num("slot")
    for key in ("hp1", "hp2", "hp3", "hp4"):
        obs["hp"].append(num(key))

    # 单人局：生命（顶部城堡图标）、部署费用（右下 C 图标）
    solo_hp = num("hp_solo")
    if solo_hp is not None:
        obs["hp"] = [solo_hp, None, None, None]
        obs["solo"] = True
    obs["deploy_cost"] = num("deploy_cost")

    # 盟约层数：OCR 顺序常常是「数字… 名字…」，按位置对应，多出来的名字当 0 层
    nums = []
    names = []
    for line in (texts.get("bonds") or "").splitlines():
        line = line.strip()
        if not line:
            continue
        dstr = re.sub(r"[^0-9]", "", line)
        if line.replace("_", "").isdigit() or (len(dstr) <= 2 and len(line) <= 4 and dstr):
            nums.append(int(dstr))
        else:
            # 一行里可能并了好几个名字（"坚守 不屈 乌萨斯"），按空白拆开
            for token in line.split():
                token = token.strip()
                if not token:
                    continue
                tdigits = re.sub(r"[^0-9]", "", token)
                has_cjk = bool(re.search(r"[\u4e00-\u9fff]", token))
                if tdigits and not has_cjk and len(tdigits) <= 2:
                    nums.append(int(tdigits))
                else:
                    names.append(token)
    bonds = []
    for i, name in enumerate(names):
        level = nums[i] if i < len(nums) else 0
        bonds.append({"name": name, "level": level})
    obs["bonds"] = bonds
    view_text = (texts.get("view") or "").strip()
    obs["view"] = view_text or None

    # 横幅两种位置都看：中间（老标定）和底部居中（终极模拟这类局实测在底部）
    center_text = (texts.get("center") or "") + (texts.get("banner_bottom") or "")
    for word, (kind, imp, human) in BANNERS.items():
        if word in center_text:
            obs["banner"] = {"kind": kind, "word": word, "importance": imp, "text": human}
            break

    # 结算画面：两种结局都带"通过回合"，输的那张多一个"中断"（赢的文案未知，靠结构判）
    result_text = (texts.get("result") or "").replace("\u200b", "")
    is_result = ("通过回合" in result_text) or ("模拟中断" in result_text)
    obs["result_lose"] = is_result and ("中断" in result_text)
    obs["result_win"] = is_result and ("中断" not in result_text)
    m_rounds = re.search(r"通过回合\D{0,6}(\d{1,3})", result_text)
    obs["passed_round"] = int(m_rounds.group(1)) if m_rounds else None

    m = re.search(r"(\d{1,3})\s*%", texts.get("enemy") or "")
    if m:
        obs["enemyPct"] = int(m.group(1))

    # 回到大厅：联机局打完没有"通过回合"那种结算页，直接回大厅，
    # 底部会有「搜寻队友 / 不搜寻队友」，拿它当收尾信号
    # 回到大厅：联机局打完没有"通过回合"那种结算页，直接回大厅，
    # 大厅左上角有「XX 后同盟将自动销毁」，拿它当收尾信号
    obs["lobby"] = "自动销毁" in (texts.get("lobby") or "")
    return obs


_ROIS_CACHE: dict | None = None


def region_rois(w: int, h: int) -> dict:
    """按截图尺寸取区域框。

    ANCHOR_ONLY（默认）：走 ws_anchors —— 比例锚定，出界/没标的一律不给，
    下游读不到就是 None，不许猜。
    否则回落到旧的 bus\ws-rois.json 绝对像素 + 等比缩放（只用于回滚对比）。
    """
    global _ROIS_CACHE
    if ANCHOR_ONLY:
        import ws_anchors

        return ws_anchors.resolve(w, h, ws_anchors.load_overrides())
    if _ROIS_CACHE is None:
        _ROIS_CACHE = load_rois()
    rois = {k: scale(v, w, h) for k, v in _ROIS_CACHE.items()}
    rois["center"] = scale(CENTER, w, h)
    rois["enemy"] = scale(ENEMY, w, h)
    return rois


def rois_for_phase(rois: dict, phase: str) -> dict:
    """按当前阶段只读需要的区域。

    以前每帧都把 result / covenant / lobby / setup 全 OCR 一遍；
    result 那块 627×352，单次就要一两秒，和游戏抢 CPU 的元凶之一。
    """
    if phase in ("rest", "mutate"):
        keys = ("round", "hint", "covenant", "lobby", "setup")
    elif phase == "battle":
        keys = ("round", "hint", "banner_bottom")
    elif phase == "settle":
        keys = ("round", "hint", "banner_bottom", "result", "lobby")
    elif phase == "setup":
        keys = ("round", "hint", "setup")
    elif phase == "lobby":
        keys = ("round", "hint", "lobby", "result", "banner_bottom", "setup")
    else:
        keys = tuple(rois.keys())
    return {k: rois[k] for k in keys if k in rois}


class Stream:
    """状态机 + 事件落盘。"""

    def __init__(self, path: Path = EVENTS) -> None:
        self.path = path
        self.seq = 0
        self.round = 0
        self.phase = "unknown"
        self.boss = False
        self.hp: list = [None] * 4
        self.miss: list = [0] * 4
        self.no_rest = 0
        self.hp_stale = False
        self.reported_end = False  # 本局的结算/中断事件是否已发过
        self.battle_hp = None      # 开打那一刻的血量快照（算掉血用）
        self.last_battle_round = None  # 上一波开打时的回合，用来防同一波重复报"开打"
        self.settle_cool = 0           # 横幅挂完之后静几帧再认开打
        self.rest_seen = False         # 这波休整见过没有（只有从休整进去才认开打）
        self.game_over_round = None    # 已经报过收尾的回合，避免"中断"后面再补一条"打完了"
        self.covenant: dict[str, int] = {}  # 已确认的盟约层数（名字→层数，只升不降）
        self.pending: dict[str, tuple[int, int]] = {}  # 待确认的层数（值, 连续读到几帧）
        self.setup_key = None        # 上次报过的开局信息（核心+领袖），防同一页重复报
        self.setup = None            # 最近一次读到的开局信息，写进 snapshot 给面板用
        self.hp_low_fired = False  # 这局是否已经报过"血见底"
        self.last_view_self = True
        self.all_miss = 0          # 连续"四个人都读不到"的帧数
        self.reader_warned = False  # 这次失灵只提醒一次
        self.dead: set[int] = set()
        self.last_banner = None
        self.banner_round = None   # 已经报过结算横幅的回合（横幅会闪，一回合只报一次）
        self.jump_pending = None   # 回合"大跳"的待确认值（值, 连续看到几帧）
        self.last_view = None
        self.round_start = time.time()
        self.round_facts: dict = {}
        self.events: list[dict] = []

    def emit(self, kind: str, text: str, data: dict | None = None, importance: float = 0.4) -> dict:
        self.seq += 1
        ev = {
            "seq": self.seq,
            "t": datetime.now().astimezone().isoformat(timespec="seconds"),
            "round": self.round,
            "phase": self.phase,
            "type": kind,
            "data": data or {},
            "importance": importance,
            "text": text,
        }
        self.events.append(ev)
        with self.path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(ev, ensure_ascii=False) + "\n")
        _mirror_event(ev)
        print(f"  [{ev['t'][11:19]}] R{self.round:<2} {kind:8s} {text}")
        return ev

    def _reset_match(self, round_value: int = 0, keep_setup: bool = False) -> None:
        """新局边界：把“这一局”的状态清干净，不把上一局的回合/盟约带进新局。"""
        self.round = round_value
        self.phase = "setup" if round_value <= 0 else "unknown"
        self.hp = [None] * 4
        self.dead.clear()
        self.miss = [0, 0, 0, 0]
        self.boss = False
        self.all_miss = 0
        self.reader_warned = False
        self.covenant = {}
        self.pending = {}
        self.banner_round = None
        self.settle_cool = 0
        self.rest_seen = False
        self.last_battle_round = None
        self.reported_end = False
        self.game_over_round = None
        self.last_banner = None
        self.last_view = None
        self.last_view_self = True
        self.hp_low_fired = False
        self.battle_hp = None
        self.no_rest = 0
        self.hp_stale = False
        self.jump_pending = None
        self.round_facts = {}
        self.round_start = time.time()
        if not keep_setup:
            self.setup = None
            self.setup_key = None

    # ---------- 一帧 ----------
    def feed(self, obs: dict) -> None:
        if self.settle_cool > 0:
            self.settle_cool -= 1
        # ⓪ 开局信息页：核心盟约/附加盟约/敌方领袖/特训，一局只报一次
        info = obs.get("setup")
        if info:
            key = (tuple(info.get("core") or []), tuple(info.get("extra") or []), info.get("boss"))
            if key != self.setup_key:
                # 上一局已经有回合了，又出现“确认本局信息”页 → 这是新一局的主边界。
                # 比等回合数掉回 1/2 更可靠；漏了这页时，下面的回合跳变还会兜底。
                if self.round > 0:
                    prev_round = self.round
                    self.emit(
                        "game_start",
                        "又开一局了",
                        {"prevRound": prev_round, "round": 0},
                        0.9,
                    )
                    self._reset_match(0)
                self.setup = info
                self.setup_key = key
                if self.round <= 0:
                    self.phase = "setup"
                self.emit("setup", _setup_text(info), {"setup": info}, 0.6)
            else:
                self.setup = info
        # ① 回合数对齐（并识别"换了一局"）
        prev_round = self.round
        # 徽章会把"1"读成"11"（偶尔还读成 12/13），一步跳 +3 以上一律当漏读丢掉；
        # 但要是这个"大跳"连着三帧都一样，那就是真跳了（比如窗口被最小化漏看几波），认它。
        if obs["round"] and self.round > 0 and obs["round"] > self.round + 3:
            pending = self.jump_pending
            count = pending[1] + 1 if pending and pending[0] == obs["round"] else 1
            if count >= 3:
                self.jump_pending = None
            else:
                self.jump_pending = (obs["round"], count)
                obs["round"] = None
        else:
            self.jump_pending = None
        if obs["round"] and obs["round"] != self.round:
            new_match = (
                self.round > 2 and obs["round"] <= 2 and len(self.dead) > 0
            ) or (self.round >= 5 and obs["round"] <= self.round - 4)
            if new_match:
                self.emit(
                    "game_start",
                    "又开一局了",
                    {"prevRound": self.round, "round": obs["round"]},
                    0.9,
                )
                self._reset_match(obs["round"])
            else:
                self.round = max(self.round, obs["round"])
        # 只有真的变了才发（录屏里回头看到旧画面时不再刷重复事件）
        if self.round != prev_round:
            self.round_start = time.time()
            self.round_facts = {}
            self.emit("round", f"第{self.round}回合", {"round": self.round}, 0.5)

        # ①-b 盟约层数：OCR 会在「2 层」和「这帧没读出」之间闪，所以
        #   ① 层数只升不降（一局里盟约不会掉层）② 同一个新层数连续两帧读到了才认。
        cov = obs.get("covenant") or []
        for item in cov:
            name, level = item["name"], item["level"]
            if level <= self.covenant.get(name, 0):
                self.pending.pop(name, None)
                continue
            pending = self.pending.get(name)
            count = pending[1] + 1 if pending and pending[0] == level else 1
            self.pending[name] = (level, count)
            # 一位数连读两帧就认；两位数（十位以上）要连读三帧——两位数更容易读飞（2 读成 10）
            if count < (3 if level >= 10 else 2):
                continue
            self.covenant[name] = level
            self.pending.pop(name, None)
            lit = {k: v for k, v in self.covenant.items() if v > 0}
            others = [f"{k}{v}" for k, v in lit.items() if k != name]
            text = f"{name}{level}了" if others else f"{name}{level}，先记着"
            self.emit("covenant", text, {"bonds": list(lit.items()), "up": name}, 0.3)

        # ② BOSS 判定：有敌人百分比且没有个人血量
        boss_now = obs["enemyPct"] is not None
        if boss_now and not self.boss:
            self.boss = True
            self.phase = "boss"
            self.emit("boss", f"BOSS 了，对面还有 {obs['enemyPct']}%，集火",
                      {"enemyPct": obs["enemyPct"], "countdown": obs["countdown"]}, 0.9)

        # ③ 血量：READ_HP 关掉时整段跳过（读不到不再判"出局"）
        if READ_HP and not self.boss:
            hps = obs["hp"]
            all_none = len(hps) > 0 and all(v is None for v in hps)
            if all_none:
                # 四个人同时读不到 → 更可能是血量框位置不对，不是四个人一起死
                self.all_miss += 1
                if self.all_miss == 3 and not self.reader_warned:
                    self.emit(
                        "note",
                        "血量一个都读不到，可能框偏了，不是四个人都没了",
                        {"seats": 4},
                        0.5,
                    )
                    self.reader_warned = True
                for i in range(len(self.miss)):
                    self.miss[i] = 0   # 别拿这段去撞"连续 3 帧"的死亡判定
                hps = [None] * len(hps)
            else:
                if self.all_miss >= 3:
                    self.emit("note", "血量又能读到了", {}, 0.3)
                self.all_miss = 0
                self.reader_warned = False

            for i, v in enumerate(hps):
                if v is None:
                    # 读不到数字 = 死亡（死亡头像没数字）。
                    # 但要连续 3 帧都读不到才算，避免 OCR 偶发漏读把人判死。
                    self.miss[i] = self.miss[i] + 1
                    if self.miss[i] >= 3 and i not in self.dead:
                        self.emit("dead", f"{i + 1}号位没了，剩下的人顶住", {"seat": i + 1}, 0.9)
                        self.hp[i] = 0
                        self.dead.add(i)
                    continue
                self.miss[i] = 0
                if i in self.dead:
                    # 又能读到数字了 → 之前是误判，纠正回来
                    self.dead.discard(i)
                    self.emit("alive", f"{i + 1}号位又读到了，刚才看错了", {"seat": i + 1}, 0.6)
                if self.hp[i] != v:
                    self.hp[i] = v
                    self.round_facts["hp"] = list(self.hp)
        elif READ_HP and any(obs["hp"]):
            self.hp_stale = True

        # ③.5 一局收尾（一局只发一次）：结算页（有"通过回合"）或直接回大厅（联机局常见）
        ended = bool(
            obs.get("result_lose")
            or obs.get("result_win")
            or (obs.get("lobby") and self.round > 0 and self.round != self.game_over_round)
        )
        if ended and not self.reported_end:
            self.reported_end = True
            self.game_over_round = self.round
            passed = obs.get("passed_round")
            if obs.get("result_lose"):
                done = passed if passed else self.round
                human = f"哎，断了，打到{done}。没事，再来一把"
                self.emit("game_over", human, {"kind": "lose", "passedRound": passed}, 0.9)
            elif obs.get("result_win"):
                done = passed if passed else self.round
                human = f"过了过了，打到{done}，收工"
                self.emit("game_over", human, {"kind": "win", "passedRound": passed}, 0.95)
            else:
                self.emit("game_over", "回大厅了",
                          {"kind": "lobby", "round": self.round}, 0.85)
        elif not ended:
            self.reported_end = False

        # ④ 中间横幅
        banner = obs["banner"]
        if banner:
            if banner["word"] != self.last_banner:
                self.last_banner = banner["word"]
                self.phase = "settle" if banner["kind"] in ("settle", "perfect") else "coop"
                loud = banner["kind"] in ("settle", "perfect")
                # 横幅会闪（OCR 漏一帧就"消失"再出现），同一个回合只报一次
                if not (loud and self.banner_round == self.round):
                    if loud:
                        self.banner_round = self.round
                    self.emit(banner["kind"], banner["text"], {"banner": banner["word"]}, banner["importance"])
                if loud:
                    if banner["kind"] == "perfect":
                        self.round_facts["perfect"] = True
                    self.settle_cool = 2  # 横幅还在的这几帧别把"开打"喊出来
        elif self.last_banner is not None:
            self.last_banner = None

        # ⑤ 休整 / 机变 / 开打（靠"休息一下"文字是否出现）
        hint = obs.get("hint") or ""
        resting = "休息" in hint
        ready = "准备就绪" in hint
        mutate = any(k in ((obs.get("center") or "") + hint) for k in ("道具补给", "悬赏", "战术决策", "机密商店"))

        if resting and self.phase not in ("rest", "mutate"):
            # 打完回来：算这波掉了多少血（每漏 1 只扣 1 点，超时另算）
            if self.battle_hp is not None and self.round_facts.get("hp"):
                before = sum(v for v in self.battle_hp if isinstance(v, int))
                after = sum(v for v in self.hp if isinstance(v, int))
                delta = before - after
                if 0 < delta <= 15:
                    self.emit(
                        "loss",
                        f"这波掉了{delta}点血，有点疼",
                        {"dropped": delta, "round": self.round},
                        0.7,
                    )
                self.battle_hp = None
            # 血见底：一局只报一次
            if not self.hp_low_fired:
                lows = [v for v in self.hp if isinstance(v, int)]
                if lows and min(lows) <= 10:
                    self.hp_low_fired = True
                    self.emit("hp_low", "血见底了，稳一点，别再漏", {"hp": list(self.hp)}, 0.8)
            self.phase = "rest"
            self.rest_seen = True
            if self.boss:
                self.boss = False  # BOSS 结束，回休整
            self.emit("rest", (f"第{self.round}回合休整，看看牌" if self.round > 0 else "休整了，看看牌"), {"ready": ready}, 0.4)
        if mutate and self.phase == "rest":
            self.phase = "mutate"
            self.emit("mutate", "机变了，挑个好东西", {}, 0.5)
        # 战斗中顶栏会显示敌人进度「N/M」；战斗 HUD 没有“回合”两个字，
        # 所以这里不再要求 obs["round"] 有值，沿用状态机里最后一次整备读到的回合。
        # 要求回合跟上一波不同，这样结算横幅挂着的「6/6」不会把开打再喊一遍。
        in_battle = bool(re.search(r"\d+\s*/\s*\d+", hint))
        if (
            self.phase in ("rest", "mutate", "settle")
            and in_battle
            and not resting
            and self.round > 0
            and self.round != self.last_battle_round
            and obs["banner"] is None
            and self.settle_cool <= 0
            and (self.rest_seen or self.last_battle_round is None)
        ):
            self.no_rest += 1
            if self.no_rest >= 2:  # 连续两帧都是 0/M，才认定开打
                self.phase = "battle"
                self.no_rest = 0
                self.rest_seen = False
                self.last_battle_round = self.round
                self.battle_hp = [v for v in self.hp]
                spawn = _spawn_hint(self.round)
                battle_text = f"第{self.round}回合，来了，前排先顶住"
                self.emit(
                    "battle",
                    battle_text,
                    {"countdown": obs["countdown"], "spawn_hint": spawn},
                    0.75 if spawn else 0.6,
                )
        else:
            self.no_rest = 0

        # ⑥ 视角（只有变化时才发事件，别每帧都喊）
        if obs["view"]:
            spectating = obs["view"] not in ("自己",)
            if not spectating and not self.last_view_self:
                self.emit("view_self", "切回自己了", {}, 0.5)
            self.last_view_self = not spectating
            if spectating and obs["view"] != self.last_view:
                self.last_view = obs["view"]
                self.emit("view", f"看看{obs['view']}那边", {"label": obs["view"]}, 0.3)
        else:
            self.last_view = None

    def rollup(self) -> dict | None:
        if self.round <= 0:
            return None
        row = {
            "round": self.round,
            "durationSec": int(time.time() - self.round_start),
            "hp": self.hp,
            "dead": sorted(i + 1 for i in self.dead),
            "boss": self.boss,
            "perfect": bool(self.round_facts.get("perfect")),
            "summary": "",
        }
        dead = "、".join(f"{i}号位" for i in row["dead"]) or "没人出局"
        if row["perfect"]:
            result = "完美过关"
        elif self.round_facts.get("settled"):
            result = "有漏怪"
        else:
            result = "结果没读到"
        kind = "BOSS 战" if row["boss"] else "普通回合"
        row["summary"] = f"第{self.round}回合：{kind}，{result}，{dead}"
        with ROLLUPS.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(row, ensure_ascii=False) + "\n")
        print(f"  ═ 回合汇总 R{row['round']}：{row['summary']}")
        return row


def _desktop_grab(hwnd=None):
    """用桌面截图兜底：GDI 对 DirectX 全屏常常只能抓到黑屏。

    hwnd 给了就按窗口矩形裁切；抓不到返回 None。
    """
    try:
        from PIL import ImageGrab
    except Exception:
        return None
    try:
        box = None
        if hwnd:
            import ctypes
            from ctypes import wintypes

            rect = wintypes.RECT()
            ctypes.windll.user32.GetClientRect(hwnd, ctypes.byref(rect))
            pt = wintypes.POINT(0, 0)
            ctypes.windll.user32.ClientToScreen(hwnd, ctypes.byref(pt))
            w = rect.right - rect.left
            h = rect.bottom - rect.top
            if w > 200 and h > 200:
                box = (pt.x, pt.y, pt.x + w, pt.y + h)
        shot = ImageGrab.grab(bbox=box, all_screens=True)
        img = cv2.cvtColor(np.array(shot), cv2.COLOR_RGB2BGR)
        if img is None or img.size == 0:
            return None
        return img
    except Exception as error:
        print(f"  （桌面截图失败：{error}）")
        return None


_GRAB_STATE = {"same": 0, "last": None}


def _foreground_hwnd() -> int:
    try:
        import ctypes

        return int(ctypes.windll.user32.GetForegroundWindow())
    except Exception:
        return 0


def grab_game(window_title: str | None = None) -> np.ndarray | None:
    """抓游戏画面。

    实战经验（2026-12-03 实机）：MAA 的 GDI 抓屏对 DX 全屏只返回一张静止旧图，
    而且不带 DPI 感知时窗口矩形会缩成 1280×720。所以：
      1) 游戏在前台 → 直接截桌面（物理像素、一定是最新的一帧）；
      2) 游戏在后台 → 退回 GDI，但连续 8 帧一模一样就当作“没在渲染”，返回 None，
         免得把冻结的旧画面一直喂给状态机。
    """
    title = window_title or os.environ.get("PAT_WINDOW_TITLE") or "明日方舟"
    win = next((w for w in Toolkit.find_desktop_windows() if getattr(w, "window_name", "") == title), None)
    if win is None:
        _GRAB_STATE.update(same=0, last=None)
        return None

    if _foreground_hwnd() == int(win.hwnd):
        img = _desktop_grab(win.hwnd)
        if img is not None and img.size and float(img.mean()) > 8:
            _GRAB_STATE.update(same=0, last=None, source="desktop")
            return img

    try:
        ctrl = Win32Controller(win.hwnd, screencap_method=M.GDI)
        if ctrl.post_connection().wait().succeeded and ctrl.post_screencap().wait().succeeded:
            img = ctrl.cached_image
            if img is not None and float(img.mean()) > 8:
                digest = hash(np.ascontiguousarray(img).tobytes())
                same = _GRAB_STATE["same"] + 1 if digest == _GRAB_STATE["last"] else 0
                _GRAB_STATE.update(same=same, last=digest)
                if same < 8:
                    _GRAB_STATE["source"] = "gdi"
                    return img
    except Exception:
        pass
    return None


def replay(video: Path, step: float) -> None:
    probe = subprocess.run(
        [r"D:\Tools\ffmpeg\bin\ffprobe.exe", "-v", "error", "-show_entries", "format=duration",
         "-of", "default=noprint_wrappers=1:nokey=1", str(video)],
        capture_output=True, text=True,
    )
    dur = float((probe.stdout or "0").strip() or 0)
    print(f"重放 {video.name}（{dur:.0f}s，每 {step:g}s 一帧）")
    feed = Feed()
    stream = Stream()
    tmp = BUS / "replay-frame.png"
    t = 0.0
    while t < dur:
        # 按原生分辨率取帧（缩小会让血条/倒计时这种小字读不出来）
        subprocess.run([FF, "-hide_banner", "-v", "error", "-y", "-ss", str(t), "-i", str(video),
                        "-frames:v", "1", str(tmp)], check=False)
        img = cv2.imread(str(tmp))
        if img is None:
            t += step
            continue
        h, w = img.shape[:2]
        rois = region_rois(w, h)
        got = feed.ocr_regions(img, rois)
        add_round_badge(feed, img, got)
        for key in ("hp1", "hp2", "hp3", "hp4"):
            if key in rois:
                value = read_hp_digits(img, rois[key])
                if value is not None:
                    got[key] = str(value)
        obs = observe(got, w, h)
        if "covenant" in rois:
            cov = feed.read_covenant(img, rois["covenant"])
            if cov:
                obs["covenant"] = cov
                obs["bonds"] = [{"name": i["name"], "level": i["level"]} for i in cov]
        if "确认本局信息" in (got.get("setup") or ""):
            obs["setup"] = feed.read_setup(img)
        print(f"[{t:6.1f}s] round={obs['round']} cd={obs['countdown']} hp={obs['hp']} "
              f"slot={obs['slot']} banner={(obs['banner'] or {}).get('word')} enemy={obs['enemyPct']}"
              f" view={obs['view']} cov={obs['covenant']}")
        stream.feed(obs)
        t += step
    stream.rollup()


def selfcheck_capture(window_title: str | None = None) -> int:
    """抓屏自检：DPI / 窗口 / 是否活帧 / 能不能读到字。

    这次实机踩的坑全是没有报错的静默失败：不声明 DPI 感知 → 1280×720；
    GDI 抓 DX 全屏 → 一张冻结的旧图（亮度还很高，旧的 mean>20 判断完全拦不住）。
    所以这里把「亮」换成「在变」，并且把窗口尺寸和屏幕物理尺寸对一遍。
    """
    import ctypes
    from ctypes import wintypes

    title = window_title or os.environ.get("PAT_WINDOW_TITLE") or "明日方舟"
    ok = True

    screen = (ctypes.windll.user32.GetSystemMetrics(0), ctypes.windll.user32.GetSystemMetrics(1))
    print(f"[1] 屏幕物理像素 {screen[0]}×{screen[1]}")

    win = next((w for w in Toolkit.find_desktop_windows() if getattr(w, "window_name", "") == title), None)
    if win is None:
        print(f"[2] FAIL 找不到窗口「{title}」")
        return 1
    rect = wintypes.RECT()
    ctypes.windll.user32.GetClientRect(int(win.hwnd), ctypes.byref(rect))
    size = (rect.right - rect.left, rect.bottom - rect.top)
    print(f"[2] 窗口「{title}」客户区 {size[0]}×{size[1]}  hwnd={win.hwnd}")

    foreground = _foreground_hwnd() == int(win.hwnd)
    print(f"[3] 是否在前台 {'是' if foreground else '否（后台只能靠 GDI，可能拿到冻结帧）'}")

    first = grab_game(title)
    if first is None:
        print("[4] FAIL 抓不到画面")
        return 1
    time.sleep(2.5)
    second = grab_game(title)
    if second is None:
        print("[4] FAIL 第二帧抓不到")
        return 1
    diff = int(cv2.absdiff(first, second).max()) if first.shape == second.shape else 255
    print(f"[4] 画面 {second.shape[1]}×{second.shape[0]} 亮度 {float(second.mean()):.0f} 两帧最大差 {diff}")
    if diff == 0:
        print("    FAIL 两帧完全一样：抓到的可能是冻结帧")
        ok = False

    h, w = second.shape[:2]
    if size[0] and abs(w - size[0]) > 4 and foreground:
        print(f"    WARN 画面宽 {w} 与客户区宽 {size[0]} 不一致（DPI 缩放没生效？）")
        ok = False

    rois = region_rois(w, h)
    got = Feed().ocr_regions(second, rois)
    hit = {k: v for k, v in got.items() if v}
    print(f"[5] 区域 OCR 命中 {len(hit)}/{len(rois)}：{ {k: str(v)[:24] for k, v in hit.items()} }")
    if not hit:
        print("    FAIL 一个字都没读到")
        ok = False
    print("结论：" + ("PASS" if ok else "FAIL"))
    return 0 if ok else 1


def live(interval: float) -> None:
    import ws_economy

    # 敌人识别在 assistant\ 下（面板与提醒共用一套 reader），主循环按需把它加进路径。
    assistant_dir = str(Path(__file__).resolve().parent / "assistant")
    if assistant_dir not in sys.path:
        sys.path.insert(0, assistant_dir)
    import enemy_reader as enemy_panel
    import enemy_alert as enemy_alerts
    import route_live as route_feed
    import shop_reader as shop_mod

    feed = Feed()
    stream = Stream()
    alert_pub = enemy_alerts.EnemyAlertPublisher()
    route_pub = route_feed.RoutePublisher(min_interval=6.0, primary=False, ocr=feed.economy_engine())
    enemy_names_cache = []
    enemy_names_round = None
    last_enemy_pub = None
    economy_tick = 0
    print(f"实时读取（每 {interval:g}s 一次，Ctrl+C 退出）")
    last_wait = 0.0
    last_round = 0
    idle_since = time.time()
    booted = False
    try:
        while True:
            frame_started = time.time()
            capture_req = _take_capture_request()
            img = grab_game()
            if img is None:
                if capture_req is not None:
                    _write_capture_reply(capture_req, False, reason="no-frame")
                # 一分钟报一次就够了，别把日志刷成一片"等待"
                now = time.time()
                if now - last_wait > 60:
                    last_wait = now
                    print("  （画面没更新：游戏不在前台，或窗口没在渲染，等待）")
                time.sleep(interval)
                continue
            if capture_req is not None:
                try:
                    cv2.imwrite(str(LIVE_SHOT), img, [int(cv2.IMWRITE_JPEG_QUALITY), 88])
                    _write_capture_reply(
                        capture_req,
                        True,
                        path=str(LIVE_SHOT),
                        width=int(img.shape[1]),
                        height=int(img.shape[0]),
                        source=_GRAB_STATE.get("source"),
                    )
                except Exception as error:
                    _write_capture_reply(capture_req, False, reason=f"save-failed:{type(error).__name__}: {error}")
            if not booted:
                booted = True
                source = _GRAB_STATE.get("source")
                print(f"  抓到画面 {img.shape[1]}×{img.shape[0]}（{source}），亮度 {float(img.mean()):.0f}")
                if source == "desktop" and img.shape[1] < 1600:
                    print("  !! 桌面截图比 1600 窄：DPI 感知没生效，读到的坐标会整体偏小")
                elif source == "gdi":
                    print("  （游戏在后台，先走 GDI；回到游戏前台会自动切桌面截图）")
            got = {}
            try:
                h, w = img.shape[:2]
                rois = rois_for_phase(region_rois(w, h), stream.phase)
                got = feed.ocr_regions(img, rois)
                add_round_badge(feed, img, got)
                obs = observe(got, w, h)
                if "covenant" in rois:
                    cov = feed.read_covenant(img, rois["covenant"])
                    if cov:
                        obs["covenant"] = cov
                        obs["bonds"] = [{"name": i["name"], "level": i["level"]} for i in cov]
                if "确认本局信息" in (got.get("setup") or ""):
                    obs["setup"] = feed.read_setup(img)
                stream.feed(obs)
                _write_compat(obs, stream)
                # 敌人面板：一份 OCR 同时喂提醒和路线过滤。
                # 提醒只写 enemy-alert.json；路线只写 routes.json。panel 的 enemy.json 仍归 shop_live。
                try:
                    want_alert = alert_pub.watch()
                    want_route = route_pub.enabled()
                    enemy_res = None
                    if want_alert or want_route:
                        enemy_res = enemy_panel.read_enemies(img)
                        enemy_res["round"] = stream.round
                        if enemy_res.get("visible") and enemy_res.get("names"):
                            enemy_names_cache = list(enemy_res["names"])
                            enemy_names_round = stream.round
                        if enemy_names_round != stream.round:
                            enemy_names_cache = []
                            enemy_names_round = stream.round
                        if want_alert:
                            alert_pub.feed(enemy_res)
                    if want_route:
                        try:
                            shop_open = shop_mod.has_cards(img)
                        except Exception:
                            shop_open = False
                        route_pub.feed(img, enemy_names_cache, turn=stream.round, shop_open=shop_open)
                    # 面板的敌人卡也从这里喂：shop_live 被单读屏停掉后，assistant.json 仍能显示本回合敌人。
                    if enemy_names_cache:
                        pub_key = (stream.round, tuple(enemy_names_cache))
                        if pub_key != last_enemy_pub:
                            enemy_panel.publish(
                                {"visible": True, "names": list(enemy_names_cache)},
                                BUS / "enemy.json",
                                source="ws_pipeline",
                                round_no=stream.round,
                            )
                            last_enemy_pub = pub_key
                except Exception as enemy_error:
                    print(f"  （敌人/路线这帧没读成：{type(enemy_error).__name__}: {enemy_error}）")
                # A1：休整 / 机变时顺带读一次资金 / 商店；只在助手开启时跑，避免空转 OCR。
                economy_tick += 1
                if (
                    economy_tick % 4 == 0
                    and stream.phase in ("rest", "mutate")
                    and ws_economy.enabled()
                ):
                    try:
                        economic = ws_economy.read_economy(
                            img,
                            feed.economy_engine(),
                            round_value=stream.round,
                            data_path=ws_economy.data_path(),
                        )
                        ws_economy.write_economy(economic)
                    except Exception as error:
                        print(f"  （商店读数挂了：{type(error).__name__}: {error}）")
            except Exception as error:
                # 单帧读挂了不许带崩整个循环——夜里没人看着，挂了就再也读不到
                print(f"  （这帧读挂了：{type(error).__name__}: {error}）")
            # 看门狗：回合变了就重置；四分钟还没读到回合就把抓到的原始文字打出来喊一声。
            if stream.round != last_round:
                last_round = stream.round
                idle_since = time.time()
            elif stream.round == 0 and time.time() - idle_since > 240:
                idle_since = time.time()
                sample = " | ".join(str(v)[:40] for v in got.values() if v) or "（一个字都没读到）"
                print(f"  !! 已 4 分钟没读到回合。当前文字：{sample}")
            # 间隔从这一帧开始算，不是 OCR 完再睡满：OCR 2~4 秒时仍保持约 4 秒一轮。
            time.sleep(max(0.0, interval - (time.time() - frame_started)))
    except KeyboardInterrupt:
        stream.rollup()


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--video", default=None)
    ap.add_argument("--step", type=float, default=2.0)
    ap.add_argument("--live", action="store_true")
    ap.add_argument("--interval", type=float, default=4.0)
    ap.add_argument("--selftest-capture", action="store_true", help="自检：DPI / 活帧 / 区域 OCR")
    a = ap.parse_args()
    if a.selftest_capture:
        return selfcheck_capture()
    if a.video:
        replay(Path(a.video), a.step)
    elif a.live:
        live(a.interval)
    else:
        print("给 --video 或 --live")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
