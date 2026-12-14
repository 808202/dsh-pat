# -*- coding: utf-8 -*-
"""棋盘识别：移植自 高效雅雅 1.3.6 的 BoardRecognizer.cs（Apache-2.0，见 ../NOTICE）。

原理：棋盘是固定地图。用 4 个格点角 → 屏幕归一化点的单应投影，在 400 宽的缩图上
按 90 个格点采样 RGB，与该地图 `garrison_board_refs.json` 里的颜色样本比距离：
- 相机分 expanded（商店展开）/ collapsed（商店收起），各一套角点；
- 普通回合搜索 缩放 .92/1.00/1.08/1.16 与 ±2.5%/3% 平移，再细调 .02/.005；
- 每张图的总分 = 全部样本距离（单点截断 45）均值；trimmed = 最小的 70% 均值；
- 取 trimmed 最小者为候选，trimmed ≤ max_score（默认 11）且与第二名的 gap（full 差）≥ 5 才算认对；
- 认不出时允许整体偏色补偿（RGB 中位差，向量长度 ≤ 20）再复核一次。

这里只做普通回合（首领回合需要左右侧与首领模板，暂未移植）。
"""

from __future__ import annotations

import json
from pathlib import Path

import cv2
import numpy as np

DATA = Path(__file__).resolve().parent / "data"
REFS_PATH = DATA / "garrison_board_refs.json"

_CACHE = None


def _load():
    global _CACHE
    if _CACHE is None:
        doc = json.loads(REFS_PATH.read_text(encoding="utf-8"))
        corners = {
            cam: [(tuple(map(float, p[0])), tuple(map(float, p[1]))) for p in pts]
            for cam, pts in doc["cameras"].items()
        }
        references = {
            m: {cam: [[int(v) for v in sample] for sample in arr] for cam, arr in cams.items()}
            for m, cams in doc["maps"].items()
        }
        _CACHE = (corners, references)
    return _CACHE


class Projection:
    """格坐标 (col,row) → 归一化屏幕坐标的单应投影。"""

    def __init__(self, corners):
        a = []
        b = []
        for (col, row), (x, y) in corners:
            a.append([col, row, 1, 0, 0, 0, -x * col, -x * row])
            b.append(x)
            a.append([0, 0, 0, col, row, 1, -y * col, -y * row])
            b.append(y)
        h = np.linalg.solve(np.array(a, dtype=float), np.array(b, dtype=float))
        self._h = np.append(h, 1.0).reshape(3, 3)

    def project(self, col, row):
        v = self._h @ np.array([col, row, 1.0])
        return float(v[0] / v[2]), float(v[1] / v[2])


class BoardRecognizer:
    def __init__(self, data_dir: Path | None = None):
        if data_dir is not None:
            global REFS_PATH
            REFS_PATH = Path(data_dir) / "garrison_board_refs.json"
            globals()["_CACHE"] = None
        self.corners, self.references = _load()

    # 400 宽标准图，与上游颜色样本同一采样面积
    @staticmethod
    def _pixels(img_bgr):
        h = int(round(img_bgr.shape[0] * 400.0 / img_bgr.shape[1]))
        small = cv2.resize(img_bgr, (400, h), interpolation=cv2.INTER_AREA)
        return small, h

    @staticmethod
    def _mean(integral, x, y, radius, width, height):
        x0, x1 = max(0, x - radius), min(width - 1, x + radius)
        y0, y1 = max(0, y - radius), min(height - 1, y + radius)
        s = integral[y1 + 1, x1 + 1] - integral[y0, x1 + 1] - integral[y1 + 1, x0] + integral[y0, x0]
        n = (x1 - x0 + 1) * (y1 - y0 + 1)
        return (s / n).astype(float) if n else np.zeros(3, float)

    def _sample(self, integral, width, height, projection):
        out = []
        for r in range(5):
            for c in range(-1, 8):
                for sx, sy in ((0.32, 0.72), (0.72, 0.32)):
                    x, y = projection.project(c + sx, r + sy)
                    x2, _ = projection.project(c + sx + 0.1, r + sy)
                    radius = max(2, int(abs(x2 - x) * width))
                    out.append(self._mean(integral, int(x * width), int(y * height), radius, width, height))
        return np.array(out, dtype=float)

    @staticmethod
    def _distance(samples, reference):
        d = np.linalg.norm(samples - reference, axis=1)
        d = np.minimum(45.0, d)
        full = float(d.mean())
        trimmed = float(np.sort(d)[: int(len(d) * 0.7)].mean())
        return full, trimmed

    def recognize(self, img_bgr, collapsed: bool | None = None, max_score: float = 11.0):
        """返回 {"mapId", "camera", "score", "gap", "rejection"}。collapsed=None 时两套都试。

        max_score 默认沿用上游的 11；商店展开时棋盘下半部被卡片/遮罩压住，
        颜色采样天然偏高，route_live 会传 20 并仍然要求 gap≥5。
        """
        small, height = self._pixels(img_bgr)
        bgr = small.astype(np.float32)
        rgb = bgr[:, :, ::-1]
        integral = cv2.integral(rgb)
        width = 400

        cams = [c for c in ("collapsed", "expanded") if collapsed is None or c == ("collapsed" if collapsed else "expanded")]
        candidates = []
        best_by_cam = {}
        for cam in cams:
            corners = self.corners[cam]

            def evaluate(scale, dx, dy, cam=cam, corners=corners):
                pts = [((gc, gr), ((sx - 0.5) * scale + 0.5 + dx, (sy - 0.5) * scale + 0.5 + dy))
                       for (gc, gr), (sx, sy) in corners]
                projection = Projection(pts)
                samples = self._sample(integral, width, height, projection)
                for map_id, refs in self.references.items():
                    reference = np.array(refs.get(cam) or next(iter(refs.values())), dtype=float)
                    full, trimmed = self._distance(samples, reference)
                    fit = dict(mapId=map_id, camera=cam, projection=projection, full=full,
                               trimmed=trimmed, samples=samples, reference=reference,
                               scale=scale, dx=dx, dy=dy)
                    candidates.append(fit)
                    best = best_by_cam.get(cam)
                    if best is None or fit["trimmed"] < best["trimmed"]:
                        best_by_cam[cam] = fit

            for s in (-1, 0, 1, 2):
                for x in (-1, 0, 1):
                    for y in (-1, 0, 1):
                        evaluate(1 + s * 0.08, x * 0.025, y * 0.03)
            for step in (0.02, 0.005):
                center = best_by_cam[cam]
                for s in (-1, 0, 1):
                    for x in (-1, 0, 1):
                        for y in (-1, 0, 1):
                            evaluate(center["scale"] + s * step,
                                     center["dx"] + x * step / 3,
                                     center["dy"] + y * step / 3)

        winner = min(candidates, key=lambda c: c["trimmed"])
        gap = None
        others = [c["full"] for c in candidates if c["mapId"] != winner["mapId"]]
        if others:
            gap = min(others) - winner["full"]

        color_match = winner["trimmed"] <= max_score
        if not color_match and (gap is None or gap >= 5):
            samples, reference = winner["samples"], winner["reference"]
            offset = np.median(samples - reference, axis=0)
            if float(offset @ offset) <= 400:
                trimmed = float(np.sort(np.minimum(45.0, np.linalg.norm(samples - reference - offset, axis=1)))[: int(len(samples) * 0.7)].mean())
                color_match = trimmed <= max_score

        rejection = None
        if not color_match:
            rejection = f"score>{max_score:g}"
        elif gap is not None and gap < 5:
            rejection = "gap<5"

        return {
            "mapId": winner["mapId"],
            "camera": winner["camera"],
            "score": round(winner["trimmed"], 2),
            "gap": round(gap, 2) if gap is not None else None,
            "rejection": rejection,
            "fit": {"scale": winner["scale"], "dx": winner["dx"], "dy": winner["dy"]},
        }


if __name__ == "__main__":
    import sys
    import time

    if not sys.argv[1:]:
        print("用法: python board_recognizer.py <棋盘截图> [collapsed|expanded]")
        raise SystemExit(2)
    img = cv2.imdecode(np.fromfile(sys.argv[1], dtype=np.uint8), cv2.IMREAD_COLOR)
    collapsed = None if len(sys.argv) < 3 else sys.argv[2] == "collapsed"
    t0 = time.perf_counter()
    print(json.dumps(BoardRecognizer().recognize(img, collapsed), ensure_ascii=False), f"{(time.perf_counter()-t0)*1000:.0f}ms")
