"""锚定式区域（对齐高效雅雅 CovenantBarReader / ScanHudPixels 的做法）。

两条硬规矩：
  1. 用「画面比例 + 以 1080 高度为单位的偏移」，不用绝对像素；窗口大小、界面缩放变了
     只影响单位换算，不影响落点。
  2. 框只要出界（或本来就没标），就当这个元素不存在——返回里干脆没有这个键，
     下游读不到就是 None，不许"猜一个值"出来。

标定状态（2026-12-02，实拍帧 1280x720 量过）：
  center     横幅（作战结束 / 完美作战）
  result     结算页（通过回合 / 模拟中断）
  countdown  顶栏右侧倒计时（战斗中可见）
  round      未标 → enabled=false
  hint       未标（休整期的「休息一下」在哪个位置还没实拍）→ enabled=false

要改标定：直接写 bus\\ws-anchors.json，键名与下面一致，字段同级覆盖。
"""
from __future__ import annotations

import json
from pathlib import Path

BUS = Path(r"D:\AI-Backup\pat\bus")
OVERRIDES = BUS / "ws-anchors.json"

# percent 形式：[x, y, w, h]，全部是画面比例（0~1），最省事也最不容易偏。
# offset 形式：anchor=(ax, ay) 比例锚点，dx/dy/w/h 都以「1080 高度 = 1 个单位」计。
# 下面的比例来自 2026-11-22 的 1920x1080 实拍（三人/四人局 · 终极模拟）。
ELEMENTS: dict[str, dict] = {
    # 顶栏「回合 N」：框里必须出现"回合"两个字才算（单人局那块是 0/89，没有"回合"）
    "round": {"enabled": True, "percent": [0.345, 0.018, 0.075, 0.048]},
    # 休整期的「休息一下」；战斗中这块变成敌人进度「6/6」，读出来的东西不匹配就不理
    "hint": {"enabled": True, "percent": [0.440, 0.016, 0.130, 0.048]},
    # 顶栏右边的倒计时：实测框会和「准备就绪」按钮重叠、读出来是「各就绪」，先不读
    "countdown": {"enabled": False, "percent": [0.936, 0.030, 0.064, 0.132]},
    # 「作战结束，等待队友完成作战」这类横幅在**底部居中**，不在画面中间
    "banner_bottom": {"enabled": True, "percent": [0.290, 0.895, 0.420, 0.075]},
    # 结算页：单人局的「模拟中断 + 通过回合 N」在画面**左侧**（不是中间）
    "result": {"enabled": True, "percent": [0.075, 0.285, 0.245, 0.245]},
    # 大厅左上角的「XX 后同盟将自动销毁」→ 这局打完了（联机局没有结算文案页）
    "lobby": {"enabled": True, "percent": [0.088, 0.017, 0.281, 0.065]},
    # 顶栏下面的盟约条（图标 + 层数 + 名字），联机局每局 3~4 个
    "covenant": {"enabled": True, "percent": [0.340, 0.050, 0.300, 0.135]},
    # 开局「1/3 确认本局信息」那一行字，只用来判断"现在是开局页"
    "setup": {"enabled": True, "percent": [0.280, 0.012, 0.220, 0.052]},
    # 中间不用来读横幅了（实测横幅不在中间），留着占位备查
    "center": {"enabled": False, "percent": [0.20, 0.32, 0.60, 0.36]},
}


def load_overrides(path: Path = OVERRIDES) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def in_bounds(box, w: int, h: int) -> bool:
    x, y, bw, bh = box
    return x >= 0 and y >= 0 and bw > 0 and bh > 0 and x + bw <= w and y + bh <= h


def _box(spec: dict, w: int, h: int):
    if "percent" in spec:
        x, y, pw, ph = spec["percent"]
        box = (int(x * w), int(y * h), int(pw * w), int(ph * h))
    else:
        u = h / 1080.0
        ax, ay = spec.get("anchor", (0.5, 0.5))
        bw, bh = spec["w"] * u, spec["h"] * u
        box = (
            int(ax * w + spec.get("dx", 0) * u - bw / 2),
            int(ay * h + spec.get("dy", 0) * u - bh / 2),
            int(bw),
            int(bh),
        )
    return box


def resolve(w: int, h: int, overrides: dict | None = None) -> dict[str, tuple]:
    """返回可用的区域框；出界或没标的一律不出现在结果里。"""
    merged = {}
    for key, spec in ELEMENTS.items():
        item = dict(spec)
        item.update((overrides or {}).get(key) or {})
        merged[key] = item

    rois: dict[str, tuple] = {}
    for key, spec in merged.items():
        if not spec.get("enabled", True):
            continue
        box = _box(spec, w, h)
        if in_bounds(box, w, h):
            rois[key] = box
    return rois


if __name__ == "__main__":
    import sys

    sys.stdout.reconfigure(encoding="utf-8")
    for size in ((1280, 720), (1920, 1080), (2560, 1440)):
        print(size, resolve(*size))
