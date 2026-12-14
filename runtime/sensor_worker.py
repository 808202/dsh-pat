"""传感器 worker：自己截屏、自己识别，主进程只发坐标、收结果。

为什么这样：之前是"主进程截整屏 → 存 PNG → 子进程读"，每次几 MB 的磁盘 IO，
还叠加 Qt 全屏重绘，所以卡。现在截图和 OCR 都在同一个常驻进程里，用 mss
只截需要的几块（单次约 5ms），结果走 stdout 一行 JSON。

协议（stdin 一行一个 JSON）：
  请求 {"boxes": {"round": [x1,y1,x2,y2], ...},
        "templates": {"eyes": {"box": [..], "path": "xxx.png", "thresh": 0.8}}}
  返回 {"ok": true,
        "texts": {"round": "3", ...},
        "matches": {"eyes": {"score": 0.93, "hit": true, "box": [x,y,w,h]}, ...},
        "ms": {"capture": 12, "ocr": 210, "match": 6}}
"""
import json
import os
import re
import sys
import time
from pathlib import Path

sys.path.insert(0, r"D:\AI-Backup\pat")
sys.stdout.reconfigure(encoding="utf-8")
sys.stdin.reconfigure(encoding="utf-8")

import cv2
import mss
import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent / "assistant"))
from shared_ocr import get_engine  # noqa: E402

# OCR 默认只用 1 个线程：RapidOCR 默认会吃满所有核（实测 12 核 876%），
# 和游戏抢 CPU 会明显卡顿。需要更快可以设 PAT_OCR_THREADS=2。
OCR_THREADS = max(1, int(os.environ.get("PAT_OCR_THREADS") or 1))


class _LazyEngine:
    """延迟到真正 OCR 时才加载 RapidOCR。

    ws_pipeline 默认走 MAA；MAA 正常时不应为了“兜底”先把 RapidOCR 模型
    加载进内存。只有 MAA 失败、或明确 PAT_OCR_ENGINE=rapidocr 时才加载。
    """

    def __call__(self, *args, **kwargs):
        return get_engine()(*args, **kwargs)


ENGINE = _LazyEngine()
SCT = mss.mss()
_TEMPLATES: dict[str, np.ndarray] = {}
_LAST_HASH: dict[str, bytes] = {}
_LAST_TEXT: dict[str, str] = {}


def fingerprint(patch) -> bytes:
    """把一块画面缩成 40x40 灰度当指纹。"""
    g = cv2.cvtColor(patch, cv2.COLOR_BGR2GRAY)
    g = cv2.resize(g, (40, 40), interpolation=cv2.INTER_AREA)
    return g.tobytes()


def grab(box):
    x1, y1, x2, y2 = [int(v) for v in box]
    w, h = max(1, x2 - x1), max(1, y2 - y1)
    raw = SCT.grab({"left": x1, "top": y1, "width": w, "height": h})
    frame = np.frombuffer(raw.rgb, dtype="uint8").reshape(raw.height, raw.width, 3)
    return cv2.cvtColor(frame, cv2.COLOR_RGB2BGR)


def ocr_boxes(img_bgr, boxes: dict, scale: int = 3, th: int = 140):
    """把几块竖着拼成一张灰度图，一次推理。"""
    parts, keys = [], []
    for key, box in boxes.items():
        patch = img_bgr[
            max(0, int(box[1])): int(box[3]),
            max(0, int(box[0])): int(box[2]),
        ]
        if patch.size == 0:
            continue
        gray = cv2.cvtColor(patch, cv2.COLOR_BGR2GRAY)
        k = scale if gray.shape[0] < 120 else max(2, scale - 1)
        gray = cv2.resize(gray, (gray.shape[1] * k, gray.shape[0] * k), interpolation=cv2.INTER_CUBIC)
        gray = np.where(gray > th, 255, 0).astype("uint8")
        parts.append(gray)
        keys.append(key)
    if not parts:
        return {}

    w = max(p.shape[1] for p in parts)
    pad = 24
    h = sum(p.shape[0] for p in parts) + pad * len(parts)
    canvas = np.zeros((h, w), dtype="uint8")
    y = 0
    spans = []  # (key, start, end)
    for key, p in zip(keys, parts):
        canvas[y: y + p.shape[0], : p.shape[1]] = p
        spans.append((key, y, y + p.shape[0]))
        y += p.shape[0] + pad

    results, _ = ENGINE(canvas, use_cls=False)
    out: dict[str, list[str]] = {k: [] for k in keys}
    for box, text, score in (results or []):
        if score < 0.5:
            continue
        ys = [pt[1] for pt in box]
        cy = (min(ys) + max(ys)) / 2.0  # 用中心点，不用 top
        owner = None
        for key, start, end in spans:
            if start <= cy < end:
                owner = key
                break
        if owner is None:
            continue  # 落在 padding 里，丢掉而不是塞给上一块
        out[owner].append(text.strip())
    return {k: " ".join(v) for k, v in out.items()}


def match_template(img_bgr, spec: dict):
    path = spec.get("path")
    if not path:
        return None
    tpl = _TEMPLATES.get(path)
    if tpl is None:
        tpl = cv2.imread(path, cv2.IMREAD_COLOR)
        if tpl is None:
            return {"score": 0.0, "hit": False, "error": "模板读不到"}
        _TEMPLATES[path] = tpl

    box = spec.get("box")
    patch = img_bgr[
        max(0, int(box[1])): int(box[3]),
        max(0, int(box[0])): int(box[2]),
    ]
    if patch.size == 0 or patch.shape[0] < tpl.shape[0] or patch.shape[1] < tpl.shape[1]:
        return {"score": 0.0, "hit": False, "error": "区域比模板小"}

    res = cv2.matchTemplate(patch, tpl, cv2.TM_CCOEFF_NORMED)
    _, max_val, _, max_loc = cv2.minMaxLoc(res)
    thresh = float(spec.get("thresh") or 0.8)
    return {
        "score": round(float(max_val), 3),
        "hit": bool(max_val >= thresh),
        "box": [int(box[0]) + max_loc[0], int(box[1]) + max_loc[1], tpl.shape[1], tpl.shape[0]],
        "thresh": thresh,
    }


def handle(req: dict) -> dict:
    boxes = req.get("boxes") or {}
    tpls = req.get("templates") or {}
    scale = int(req.get("scale") or 3)
    th = int(req.get("threshold") or 140)

    t0 = time.time()
    # 一次截一整块外包住所有区域，减少 grab 次数
    all_boxes = list(boxes.values())
    for spec in tpls.values():
        if spec.get("box"):
            all_boxes.append(spec["box"])
    if all_boxes:
        x1 = min(int(b[0]) for b in all_boxes)
        y1 = min(int(b[1]) for b in all_boxes)
        x2 = max(int(b[2]) for b in all_boxes)
        y2 = max(int(b[3]) for b in all_boxes)
        frame = grab([x1, y1, x2, y2])
        off = (x1, y1)
    else:
        return {"ok": False, "error": "没有区域"}

    capture_ms = int((time.time() - t0) * 1000)

    t1 = time.time()
    local = {}
    for key, box in boxes.items():
        local[key] = [box[0] - off[0], box[1] - off[1], box[2] - off[0], box[3] - off[1]]

    # 只对"画面变了"的区域跑 OCR，其余复用上一次结果
    changed = {}
    texts = {}
    for key, lb in local.items():
        patch = frame[max(0, lb[1]): lb[3], max(0, lb[0]): lb[2]]
        if patch.size == 0:
            continue
        fp = fingerprint(patch)
        if _LAST_HASH.get(key) == fp and key in _LAST_TEXT:
            texts[key] = _LAST_TEXT[key]
        else:
            _LAST_HASH[key] = fp
            changed[key] = lb

    if changed:
        fresh = ocr_boxes(frame, changed, scale, th)
        for key, val in fresh.items():
            texts[key] = val
            _LAST_TEXT[key] = val
    ocr_ms = int((time.time() - t1) * 1000)

    t2 = time.time()
    matches = {}
    for name, spec in tpls.items():
        b = spec.get("box") or [0, 0, frame.shape[1], frame.shape[0]]
        spec2 = dict(spec)
        spec2["box"] = [b[0] - off[0], b[1] - off[1], b[2] - off[0], b[3] - off[1]]
        m = match_template(frame, spec2)
        if m and m.get("box"):
            m["box"][0] += off[0]
            m["box"][1] += off[1]
        matches[name] = m
    match_ms = int((time.time() - t2) * 1000)

    return {
        "ok": True,
        "texts": texts,
        "matches": matches,
        "ms": {"capture": capture_ms, "ocr": ocr_ms, "match": match_ms},
    }


def main() -> int:
    """作为独立进程跑时走 stdin 协议；被 import 只取 ENGINE，不要读 stdin。"""
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            out = handle(json.loads(line))
        except Exception as error:
            out = {"ok": False, "error": f"{type(error).__name__}: {error}"}
        sys.stdout.write(json.dumps(out, ensure_ascii=False) + "\n")
        sys.stdout.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
