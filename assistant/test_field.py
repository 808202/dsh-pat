# -*- coding: utf-8 -*-
"""场上认人回归：4 张雅雅 FieldReaderTests 样本，断言格位+阶级；另测 2560/1280/3840 缩放。"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import cv2  # noqa: E402
import numpy as np  # noqa: E402
import field_reader  # noqa: E402

ROOT = Path(r"D:\AI-Backup\pat\sa-src\StrongholdAssistant-main\src\StrongholdAssistant.Tests\TestData")
CASES = {
    "field-368-63.png": {(2, 1): 1, (4, 1): 3, (5, 1): 1, (2, 2): 1, (3, 3): 2, (4, 3): 2, (5, 3): 2},
    "field-368-64.png": {(2, 0): 1, (3, 0): 3, (4, 0): 1, (5, 0): 1, (1, 1): 1, (5, 2): 2},
    "field-368-71.png": {(4, 0): 1, (5, 0): 1, (2, 2): 2, (3, 2): 3, (5, 2): 2, (4, 3): 1, (5, 3): 1},
    "field-368-73.png": {(2, 0): 3, (1, 1): 1, (2, 1): 1, (4, 1): 1, (5, 1): 1, (0, 2): 1, (1, 2): 1, (2, 2): 1},
}


def check_resolutions():
    img = cv2.imdecode(np.fromfile(str(ROOT / "field-368-63.png"), dtype=np.uint8), cv2.IMREAD_COLOR)
    expected = CASES["field-368-63.png"]
    bad = 0
    for w, h in ((2560, 1440), (1280, 720), (3840, 2160)):
        out = field_reader.read_field(cv2.resize(img, (w, h)), shop_visible=True)
        got = {(c["col"], c["row"]): c["tier"] for c in out["cells"]}
        ok = got == expected
        print(f"{'PASS' if ok else 'FAIL'} {w}x{h} count={out['count']} map={out['mapId']}")
        if not ok:
            bad += 1
            print(f"  got={got}")
    return bad


def main():
    bad = check_resolutions()
    for name, expected in CASES.items():
        out = field_reader.read_file(ROOT / name, shop_visible=True)
        got = {(c["col"], c["row"]): c["tier"] for c in out["cells"]}
        extra = sorted(set(got) - set(expected))
        missing = sorted(set(expected) - set(got))
        wrong = sorted(k for k in set(got) & set(expected) if got[k] != expected[k])
        ok = not extra and not missing and not wrong
        print(f"{'PASS' if ok else 'FAIL'} {name} count={out['count']} map={out['mapId']} camera={out['camera']}")
        if not ok:
            bad += 1
            print(f"  extra={extra} missing={missing} wrong={[(k, got[k], expected[k]) for k in wrong]}")
        for c in out["cells"]:
            print(f"  {c['col']},{c['row']} T{c['tier']} {c.get('name')} ({c.get('source')})")
    print(f"\n{'ALL PASS' if bad == 0 else f'{bad} FAILED'}")
    raise SystemExit(0 if bad == 0 else 1)


if __name__ == "__main__":
    main()
