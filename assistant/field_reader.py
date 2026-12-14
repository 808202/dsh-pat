# -*- coding: utf-8 -*-
"""场上认人：移植自 高效雅雅 1.3.6 的 FieldReader.ReadCells（Apache-2.0，见 ../NOTICE）。

只做“当前画面有哪些干员、在哪一格、几阶、叫什么”，不做跨帧身份跟踪、站位推荐、
召唤物/装备细分。角标模板来自雅雅 data/field/tier-1..6.png；身份来自 sprite-model.onnx。

坐标约定：
- 输入可以是任意分辨率，先按 `normalize_board_viewport` 变成 1920×1080 的棋盘画面；
- 棋盘格用 `BoardRecognizer` 的 4 角单应投影，格心 (col+.5,row+.5)；
- 角标中心 = 格心 + 偏移；脚点 = 角标 + (35,112)；
- 模型裁块 180×204，脚点距裁块上边 180、下边 24。
"""

from __future__ import annotations

import json
from pathlib import Path

import cv2
import numpy as np

from board_recognizer import BoardRecognizer, Projection

DATA = Path(__file__).resolve().parent / "data"
_CACHE = {}


def _load():
    if "ready" in _CACHE:
        return _CACHE
    classes = json.loads((DATA / "sprite-model-classes.json").read_text(encoding="utf-8"))
    operators = json.loads((DATA / "operators.json").read_text(encoding="utf-8"))["operators"]
    tier_of = {o["name"]: int(o.get("tier", 0)) for o in operators}
    # 雅雅对 IV/VI 的暗框做了还原：复用 III 的亮框，把原字形缩到 30×30 贴回。
    tiers = {}
    raw = {}
    for t in range(1, 7):
        raw[t] = cv2.imdecode(np.fromfile(str(DATA / "field" / f"tier-{t}.png"), dtype=np.uint8), cv2.IMREAD_GRAYSCALE)
    for t in range(1, 7):
        im = raw[t]
        if t in (4, 6):
            glyph = cv2.resize(raw[t], (30, 30), interpolation=cv2.INTER_AREA)
            border = cv2.resize(raw[3], (40, 40), interpolation=cv2.INTER_AREA)
            canvas = border.copy()
            canvas[5:35, 5:35] = glyph
            im = canvas
        tiers[t] = im
    _CACHE.update(ready=True, classes=classes, tier_of=tier_of, tiers=tiers,
                  model=cv2.dnn.readNetFromONNX(str(DATA / "sprite-model.onnx")))
    return _CACHE


def normalize_board_viewport(img_bgr):
    """按 1920×1080 处理；16:9 直接缩放，非 16:9 按短边等比居中裁。"""
    h, w = img_bgr.shape[:2]
    if w * 9 == h * 16:
        if w == 1920 and h == 1080:
            return img_bgr, (0.0, 0.0, 1.0, 1.0)
        return cv2.resize(img_bgr, (1920, 1080), interpolation=cv2.INTER_AREA), (0.0, 0.0, 1.0, 1.0)
    scale = max(1920.0 / w, 1080.0 / h)
    sw, sh = int(round(w * scale)), int(round(h * scale))
    scaled = cv2.resize(img_bgr, (sw, sh), interpolation=cv2.INTER_LINEAR)
    left, top = (sw - 1920) // 2, (sh - 1080) // 2
    return scaled[top : top + 1080, left : left + 1920], (
        left / sw, top / sh, 1920.0 / sw, 1080.0 / sh
    )


def _projection(recognizer, result):
    cam = result["camera"]
    s, dx, dy = result["fit"]["scale"], result["fit"]["dx"], result["fit"]["dy"]
    pts = [((gc, gr), ((sx - 0.5) * s + 0.5 + dx, (sy - 0.5) * s + 0.5 + dy))
           for (gc, gr), (sx, sy) in recognizer.corners[cam]]
    return Projection(pts), cam


def _anchors(img, projection, camera):
    """与 FieldReader.ReadCells 同口径的格心/脚点锚点。"""
    h, w = img.shape[:2]
    out = {}
    expanded = camera == "expanded"
    for row in range(4):
        for col in range(7):
            p = projection.project(col + 0.5, row + 0.5)
            p2 = projection.project(col + 1.5, row + 0.5)
            tile = abs(p2[0] - p[0]) * w
            # 没有 PlayerSide 时按雅雅 default 分支：expanded -tile*.4，collapsed -tile*.35。
            offx = -tile * 0.4 if expanded else -tile * 0.35
            offy = 110 if expanded else 116 - row * 2
            out[(col, row)] = (p[0] * w + offx, p[1] * h - offy * w / 1920)
    return out


def _scan_badges(gray):
    """全屏角标检测：6 个阶 × 3 个尺寸，NCC 阈值 .72，25px 内去重。"""
    c = _load()
    found = []
    for size in (34, 40, 44):
        for tier, glyph in c["tiers"].items():
            templ = cv2.resize(glyph, (size, size), interpolation=cv2.INTER_AREA)
            res = cv2.matchTemplate(gray, templ, cv2.TM_CCOEFF_NORMED)
            ys, xs = np.where(res >= 0.72)
            for y, x in zip(ys, xs):
                found.append((float(res[y, x]), int(x + size // 2), int(y + size // 2), int(tier), int(size)))
    found.sort(reverse=True)
    keep = []
    for b in found:
        if any(abs(b[1] - k[1]) < 25 and abs(b[2] - k[2]) < 25 for k in keep):
            continue
        keep.append(b)
    return keep


def _model(crop):
    """返回 (name, score)。模型内部已做归一化；这里只做 BGR/255、swapRB、160×192。"""
    c = _load()
    if crop.shape[:2] != (204, 180):
        return None, 0.0
    blob = cv2.dnn.blobFromImage(crop, 1 / 255.0, (160, 192), swapRB=True, crop=False)
    c["model"].setInput(blob)
    logits = c["model"].forward().reshape(-1)
    e = np.exp(logits - logits.max())
    p = e / e.sum()
    i = int(np.argmax(p))
    return c["classes"][i], float(p[i])


def _crop_for_foot(img, fx, fy):
    x0 = int(round(fx)) - 90
    y0 = int(round(fy)) + 24 - 180
    if x0 < 0 or y0 < 0 or x0 + 180 > img.shape[1] or y0 + 204 > img.shape[0]:
        return None
    return img[y0 : y0 + 204, x0 : x0 + 180]


def _top_model(frame, ax, ay):
    """首排角标被盟约栏挡住时，在脚点附近小范围搜索，取模型最高分。"""
    best = (None, 0.0)
    for dy in (-20, -15, -10, -5, 0, 5):
        for dx in (0, -10, 10, -20, 20):
            crop = _crop_for_foot(frame, ax + 35 + dx, ay + 112 + dy)
            if crop is None:
                continue
            name, score = _model(crop)
            if score > best[1]:
                best = (name, score)
    return best


def _lower_badge(gray, cx, cy):
    """首排只露角标下半部：拿 10×20 下半模板在锚点附近找，返回 (score, tier)。"""
    c = _load()
    best = (-1.0, 0)
    for size in (34, 40, 44):
        for tier, glyph in c["tiers"].items():
            templ = cv2.resize(glyph, (size, size), interpolation=cv2.INTER_AREA)[size // 2 :, :]
            x0, y0 = max(0, int(cx) - 70), max(0, int(cy) - 70)
            x1, y1 = min(gray.shape[1], int(cx) + 70), min(gray.shape[0], int(cy) + 70)
            if x1 <= x0 or y1 <= y0:
                continue
            res = cv2.matchTemplate(gray[y0:y1, x0:x1], templ, cv2.TM_CCOEFF_NORMED)
            _, mx, _, _ = cv2.minMaxLoc(res)
            if mx > best[0]:
                best = (float(mx), int(tier))
    return best


def _edges(gray, x, y):
    n = 0
    for row in range(55, 75, 2):
        for col in range(18, 65, 2):
            xx, yy = int(x) + col, int(y) + row
            if yy < gray.shape[0] and xx + 2 < gray.shape[1] and abs(int(gray[yy, xx]) - int(gray[yy, xx + 2])) > 32:
                n += 1
    return n


def read_field(img_bgr, shop_visible=True, known_map=None):
    """读场上干员。返回 dict：mapId/camera/cells/notice/scale/viewport。

    shop_visible 与雅雅 ReadAsync 的入参同义：商店展开时棋盘用 expanded 默认投影。
    """
    c = _load()
    frame, viewport = normalize_board_viewport(img_bgr)
    br = BoardRecognizer()
    result = br.recognize(frame, None)
    # 雅雅：棋盘认不出时，商店展开用 expanded 默认投影，收起用 collapsed；不阻断认人。
    if result["rejection"] is None:
        projection, camera = _projection(br, result)
    else:
        camera = "expanded" if shop_visible else "collapsed"
        projection = Projection(br.corners[camera])
    anchors = _anchors(frame, projection, camera)
    gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
    badges = _scan_badges(gray)

    cells = []
    for (col, row), (ax, ay) in anchors.items():
        best = None
        for b in badges:
            d = ((b[1] - ax) ** 2 + (b[2] - ay) ** 2) ** 0.5
            if d <= 34 and (best is None or d < best[0]):
                best = (d, b)
        if best is not None:
            b = best[1]
            if _edges(gray, b[1], b[2]) < 18:
                best = None
        if best is not None:
            b = best[1]
            foot = (b[1] + 35, b[2] + 112)
            crop = _crop_for_foot(frame, *foot)
            name, score = _model(crop) if crop is not None else (None, 0.0)
            cells.append(dict(col=col, row=row, tier=b[3], name=name, score=round(score, 3),
                              badge=round(b[0], 3), source="badge"))
        else:
            # 只有首排可能被盟约栏挡住角标；雅雅用身体模型反推阶级后再找角标。
            # 这里先用模型拿名字/阶级，只信高置信首排，且稍后去掉与下一格同名的重影。
            if row != 0:
                continue
            name, score = _top_model(frame, ax, ay)
            tier = c["tier_of"].get(name, 0)
            low, low_tier = _lower_badge(gray, ax, ay)
            # 模型定名/阶级，下半角标做证据：档位一致看 .55；模型极强时允许角标档位被遮挡。
            if score >= 0.75 and tier > 0 and ((low_tier == tier and low >= 0.55) or (score >= 0.90 and low >= 0.57)):
                cells.append(dict(col=col, row=row, tier=tier, name=name, score=round(score, 3),
                                  badge=round(low, 3), source="model+badge"))

    # 首排模型裁块会压到下一格人物的头部，产生“同名重影”；下一格有角标时删掉首排的重复。
    by_cell = {(x["col"], x["row"]): x for x in cells}
    for x in list(cells):
        if x["row"] == 0 and x["source"] in ("model", "model+badge"):
            below = by_cell.get((x["col"], 1))
            if below is not None and below["source"] == "badge" and below["name"] == x["name"]:
                cells.remove(x)
                by_cell.pop((x["col"], x["row"]), None)

    cells.sort(key=lambda p: (p["row"], p["col"]))
    return dict(mapId=result["mapId"], camera=camera, score=result["score"], gap=result["gap"],
                rejection=result["rejection"], cells=cells, count=len(cells),
                scale=round(float(frame.shape[1] / img_bgr.shape[1]), 4),
                viewport=[round(v, 4) for v in viewport],
                notice="角标/模型都没有读数" if not cells else "")


def read_file(path, shop_visible=True, known_map=None):
    img = cv2.imdecode(np.fromfile(str(path), dtype=np.uint8), cv2.IMREAD_COLOR)
    if img is None:
        raise FileNotFoundError(path)
    return read_field(img, shop_visible, known_map)


if __name__ == "__main__":
    import sys, time
    if not sys.argv[1:]:
        print("用法: python field_reader.py <场上截图> [shopVisible 0/1]")
        raise SystemExit(2)
    shop = True if len(sys.argv) < 3 else sys.argv[2] != "0"
    t = time.perf_counter()
    out = read_file(sys.argv[1], shop)
    print(json.dumps(out, ensure_ascii=False, indent=2), f"{(time.perf_counter()-t)*1000:.0f}ms")
