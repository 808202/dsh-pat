# -*- coding: utf-8 -*-
"""把 shop.json 的阵容标记画到截图上，肉眼核对用（不参与运行）。"""

import json
import sys
from pathlib import Path

import cv2
import numpy as np

BUS = Path(r"D:\AI-Backup\pat\bus")


def main():
    shot = sys.argv[1] if sys.argv[1:] else str(BUS / "live-r9-shop.png")
    data = json.loads((BUS / "shop.json").read_text(encoding="utf-8"))
    img = cv2.imdecode(np.fromfile(shot, np.uint8), cv2.IMREAD_COLOR)
    h, w = img.shape[:2]
    scale = min(w / 1920.0, h / 1080.0)
    for c in data["cards"]:
        slot = int(c["slot"])
        left = int(w - 960 * scale + (-599 + slot * 220) * scale)
        top = int(h - (1080 - 815) * scale)
        right = left + int(210 * scale)
        bottom = int(h - 20 * scale)
        if c.get("key"):
            color, tag = (60, 80, 245), "KEY"
        elif c.get("need"):
            color, tag = (0, 200, 255), "NEED"
        elif c.get("secondary"):
            color, tag = (235, 190, 120), "CAND"
        else:
            color, tag = (110, 110, 110), ""
        cv2.rectangle(img, (left, top), (right, bottom), color, 3)
        if tag:
            cv2.putText(img, tag, (left + 8, bottom - 14), cv2.FONT_HERSHEY_SIMPLEX, 0.7, color, 2)
    out = BUS / "shop-track-demo.jpg"
    cv2.imencode(".jpg", img, [cv2.IMWRITE_JPEG_QUALITY, 88])[1].tofile(str(out))
    print(out)


if __name__ == "__main__":
    main()
