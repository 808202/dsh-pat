# -*- coding: utf-8 -*-
"""在真实商店截图上验收 shop_reader：逐张打印识别结果，并画标注图。"""

import sys
from pathlib import Path

import cv2
import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent))
from shop_reader import load_catalog, read_shop  # noqa: E402

BUS = Path(r"D:\AI-Backup\pat\bus")
FILES = [
    "live-r4-shop.png",
    "live-r6-shop.png",
    "live-r7-shop.png",
    "live-r9-shop.png",
    "live-shop-r5.png",
    "live-shop-test.png",
]


def main():
    catalog = load_catalog()
    for name in FILES:
        p = BUS / name
        if not p.exists():
            print(f"{name}: 缺失")
            continue
        img = cv2.imdecode(np.fromfile(str(p), np.uint8), cv2.IMREAD_COLOR)
        cards = read_shop(img, catalog=catalog)
        line = " / ".join(
            f"{c.slot}:{c.name}({c.kind[0]},{c.price if c.price is not None else '?'}费)" for c in cards
        ) or "（没读到）"
        print(f"{name}: {line}")

        for c in cards:
            h, w = img.shape[:2]
            scale = min(w / 1920.0, h / 1080.0)
            left = int(w - 960 * scale + (-599 + c.slot * 220) * scale)
            top = int(h - (1080 - 815) * scale)
            cv2.rectangle(img, (left, top), (left + int(210 * scale), int(h - 20 * scale)), (0, 255, 0), 2)
            cv2.putText(img, c.name, (left + 6, top + 28), cv2.FONT_HERSHEY_SIMPLEX, 0.8, (0, 255, 0), 2)
            if c.price is not None:
                cv2.putText(img, f"{c.price}F", (left + int(150 * scale), top + 60),
                            cv2.FONT_HERSHEY_SIMPLEX, 1.0, (0, 255, 255), 2)
        out = BUS / f"shop-annot-{p.stem}.jpg"
        cv2.imencode(".jpg", img, [cv2.IMWRITE_JPEG_QUALITY, 85])[1].tofile(str(out))
        print(f"  标注图 → {out}")


if __name__ == "__main__":
    main()
