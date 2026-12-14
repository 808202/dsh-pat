# -*- coding: utf-8 -*-
"""敌人名单读取的自测：负样本（无面板）+ 合成正样本（贴模板与白字）。"""

from __future__ import annotations

import sys
import time
from pathlib import Path

import cv2
import numpy as np
from PIL import Image, ImageDraw, ImageFont

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import enemy_reader as er  # noqa: E402

BUS = HERE.parent / "bus"
OUT = BUS / "enemy-selftest.png"


def build_frame(width=2560, height=1440, setting=96, names=("源石虫", "猎狗", "暴鸰")):
    s = min(width / 1920.0, height / 1080.0)
    frame = np.full((height, width, 3), (38, 32, 28), np.uint8)
    sx, sy, sw, sh = er.panel_strip(width, height)

    scale = s * setting / 90.0
    tpl = er._template()
    tpl = cv2.resize(tpl, (int(round(tpl.shape[1] * scale)), int(round(tpl.shape[0] * scale))))
    ox, oy = 8, 6
    frame[sy + oy : sy + oy + tpl.shape[0], sx + ox : sx + ox + tpl.shape[1]] = cv2.cvtColor(tpl, cv2.COLOR_GRAY2BGR)

    left = sx + ox + int(122 * scale)
    top = sy + oy + int(50 * scale)
    right = left + int(409 * scale)
    bottom = top + int(700 * scale)
    overlay = frame.copy()
    cv2.rectangle(overlay, (left - 6, top - 6), (right, bottom), (46, 40, 36), -1)
    frame = cv2.addWeighted(overlay, 0.75, frame, 0.25, 0)
    # 面板底框的横贯亮线
    cv2.line(frame, (left - 6, top + int(380 * scale)), (right, top + int(380 * scale)), (168, 168, 168), 3)

    pil = Image.fromarray(cv2.cvtColor(frame, cv2.COLOR_BGR2RGB))
    draw = ImageDraw.Draw(pil)
    font_path = r"C:\Windows\Fonts\msyh.ttc"
    font = ImageFont.truetype(font_path, int(30 * scale))
    y = top + int(24 * scale)
    for name in names:
        draw.text((left + int(6 * scale), y), name, font=font, fill=(255, 255, 255))
        y += int(52 * scale)
    return cv2.cvtColor(np.array(pil), cv2.COLOR_RGB2BGR), (left, top, scale)


def main():
    print("=== 负样本：现有实拍 ===")
    for p in sorted(BUS.glob("*.png")) + sorted(BUS.glob("*.jpg")):
        if p.name.startswith("enemy-selftest"):
            continue
        img = cv2.imdecode(np.fromfile(str(p), np.uint8), cv2.IMREAD_COLOR)
        if img is None:
            continue
        t0 = time.perf_counter()
        res = er.read_enemies(img, detect_change=False)
        dt = time.perf_counter() - t0
        print(f"{p.name:24s} {img.shape[1]}x{img.shape[0]} visible={res['visible']} names={res['names']} {dt*1000:.0f}ms")

    print("\n=== 正样本：合成帧 ===")
    for setting in (90, 96, 100):
        frame, geom = build_frame(setting=setting)
        er.reset()
        t0 = time.perf_counter()
        res = er.read_enemies(frame, detect_change=False)
        dt = time.perf_counter() - t0
        print(f"setting={setting} geom={geom} -> {res} {dt*1000:.0f}ms")
        if setting == 96:
            cv2.imencode(".png", frame)[1].tofile(str(OUT))
            print("写出", OUT)


if __name__ == "__main__":
    main()
