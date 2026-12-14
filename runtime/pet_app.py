"""假装鲨鱼 · 陪玩桌宠（电视机版）

形态：一台小电视，她从屏幕里探出上半身。
功能：
  · 4 张动作帧（AI 通过 bus\\state.json 的 pose 决定用哪张）
  · 单击展开/收起信息面板；拖动移动；托盘改大小
  · 我推消息 → 气泡（bus\\msg.json）
  · 情绪 → 贴图旋转切入，3 秒后转回去（bus\\state.json 的 emotion）

启动：
  D:\\AI-Backup\\pat\\.venv\\Scripts\\python.exe D:\\AI-Backup\\pat\\pet_app.py
"""
from __future__ import annotations

import json
import math
import sys
import time
from pathlib import Path

from PySide6.QtCore import Qt, QTimer, QPoint, QPropertyAnimation, QRect, QEasingCurve, QSize
from PySide6.QtGui import QAction, QColor, QFont, QIcon, QPixmap, QPainter, QPainterPath, QTransform
from PySide6.QtWidgets import (
    QApplication, QFrame, QLabel, QMenu, QPushButton, QScrollArea, QSystemTrayIcon, QVBoxLayout, QWidget,
)

from healthy_pet.paths import ICON_PATH
from healthy_pet.pet.native_window import apply_native_window_tweaks, maintain_topmost
from healthy_pet.notifications.bubble import BubbleWindow

PAT = Path(r"D:\AI-Backup\pat")
TV = PAT / "tv"
BUS = PAT / "bus"
BUS.mkdir(parents=True, exist_ok=True)
CONFIG = BUS / "config.json"
MSG = BUS / "msg.json"
ST = Path(r"D:\AI-Backup\arknights\strategy")
STICKERS = Path(r"D:\AI-Backup\pat\assets\open\stickers")
STATE = BUS / "state.json"
HEARTBEAT = BUS / "pet_heartbeat"


def write_heartbeat() -> None:
    try:
        HEARTBEAT.write_text(str(int(time.time() * 1000)), encoding="utf-8")
    except Exception:
        pass

ACCENT = "#8fd0ff"


def load_config() -> dict:
    default = {"scale": 0.55, "pose": 1, "x": None, "y": None}
    try:
        if CONFIG.exists():
            default.update(json.loads(CONFIG.read_text(encoding="utf-8")))
    except Exception:
        pass
    return default


def save_config(cfg: dict) -> None:
    try:
        CONFIG.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
    except Exception:
        pass


class StickerPopup(QWidget):
    """戳她的时候弹一张表情包（gif），1.8 秒自己消失"""

    def __init__(self):
        super().__init__(None, Qt.FramelessWindowHint | Qt.Tool | Qt.WindowStaysOnTopHint)
        self.setAttribute(Qt.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WA_ShowWithoutActivating, True)
        self.label = QLabel(self)
        self.label.setStyleSheet("background: transparent;")
        self.movie = None
        self.setVisible(False)

    def show_gif(self, path: Path, anchor: QPoint) -> None:
        try:
            from PySide6.QtGui import QMovie
            if self.movie is not None:
                self.movie.stop()
            self.movie = QMovie(str(path))
            self.movie.setScaledSize(QSize(160, 160))
            self.label.setMovie(self.movie)
            self.label.setFixedSize(160, 160)
            self.setFixedSize(160, 160)
            self.move(anchor.x() - 200, anchor.y() - 120)
            self.movie.start()
            self.show()
            self.raise_()
            from PySide6.QtCore import QTimer as _T
            _T.singleShot(1800, self.hide)
        except Exception:
            pass


class Panel(QWidget):
    """展开的信息面板：在打哪条、该配什么、关键卡、思路。不显示数值。"""

    FIELDS = [
        ("mode", "状态"),
        ("main", "在打"),
        ("subs", "已开"),
        ("target", "成型"),
        ("thought", "思路"),
    ]

    def __init__(self) -> None:
        super().__init__(None, Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint | Qt.Tool)
        self.setAttribute(Qt.WA_TranslucentBackground, True)
        self.setFixedWidth(420)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 14, 16, 14)
        layout.setSpacing(7)

        self.title = QLabel("假装鲨鱼")
        f = QFont(); f.setPointSize(11); f.setBold(True)
        self.title.setFont(f)
        self.title.setStyleSheet(f"color: {ACCENT};")
        layout.addWidget(self.title)

        self.rows = {}
        for key, label in self.FIELDS:
            box = QLabel("")
            box.setWordWrap(True)
            box.setStyleSheet("color: #dbe9f8; font-size: 12px;")
            box.setVisible(False)
            self.rows[key] = (box, label)
            layout.addWidget(box)

        self.note = QLabel("")
        self.note.setWordWrap(True)
        self.note.setStyleSheet("color: #f0c674; font-size: 11px;")
        self.note.setVisible(False)
        layout.addWidget(self.note)

        self.cards_title = QLabel("关键干员")
        self.cards_title.setStyleSheet("color: #9fb6cc; font-size: 11px; padding-top: 4px;")
        self.cards_title.setVisible(False)
        layout.addWidget(self.cards_title)

        self.cards = QLabel("")
        self.cards.setWordWrap(True)
        self.cards.setStyleSheet("color: #ffffff; font-size: 12px; line-height: 150%;")
        self.cards.setVisible(False)
        layout.addWidget(self.cards)

        # 局内（自动跟着读屏走，不用等我）
        self.live_box = QLabel("")
        self.live_box.setWordWrap(True)
        self.live_box.setStyleSheet("color: #9fe0c0; font-size: 12px; background: transparent;")
        self.live_box.setVisible(False)
        layout.addWidget(self.live_box)

        # 攻略原文（可滚动）
        self.guide_title = QLabel("攻略原文")
        self.guide_title.setStyleSheet("color: #9fb6cc; font-size: 11px; padding-top: 6px;")
        self.guide_title.setVisible(False)
        layout.addWidget(self.guide_title)

        self.guide_scroll = QScrollArea(self)
        self.guide_scroll.setWidgetResizable(True)
        self.guide_scroll.setFrameShape(QFrame.NoFrame)
        self.guide_scroll.setMaximumHeight(420)
        self.guide_scroll.setStyleSheet(
            "QScrollArea{background:transparent;border:none;}"
            "QScrollArea > QWidget > QWidget{background:transparent;}"
            "QScrollBar:vertical{background:rgba(255,255,255,0.06);width:6px;border-radius:3px;}"
            "QScrollBar::handle:vertical{background:rgba(143,208,255,0.45);border-radius:3px;}"
        )
        self.guide_label = QLabel("")
        self.guide_label.setWordWrap(True)
        self.guide_label.setTextInteractionFlags(Qt.TextSelectableByMouse)
        self.guide_label.setStyleSheet("color: #e6f0fb; font-size: 12px; background: transparent;")
        self.guide_label.setAlignment(Qt.AlignTop | Qt.AlignLeft)
        self.guide_scroll.setWidget(self.guide_label)
        self.guide_scroll.setVisible(False)
        layout.addWidget(self.guide_scroll)

        # 同一阵营有几篇攻略时，点这个换下一篇（不出声、不叫醒 agent）
        self.next_btn = QPushButton("换一个")
        self.next_btn.setStyleSheet(
            "QPushButton{color:#cfe6ff;background:rgba(143,208,255,0.10);"
            "border:1px solid rgba(143,208,255,0.35);border-radius:8px;padding:4px 10px;font-size:12px;}"
            "QPushButton:hover{background:rgba(143,208,255,0.20);}"
        )
        self.next_btn.clicked.connect(self.next_guide)
        self.next_btn.setVisible(False)
        layout.addWidget(self.next_btn)

    def apply_snapshot(self, snap: dict) -> None:
        """读屏的快照直接贴上来：回合 + 盟约 + 商店（不经过 agent）"""
        parts = []
        turn = snap.get("turn")
        if turn:
            parts.append(f"第 {turn} 回合")
        traits = [t for t in (snap.get("traits") or []) if t.get("name")]
        if traits:
            shown = " · ".join(
                f"{t['name']}{(' ' + str(t['level'])) if t.get('level') else ''}" for t in traits[:8]
            )
            parts.append(shown)
        shop = [x for x in (snap.get("shop") or []) if x][:6]
        if shop:
            parts.append("店：" + "、".join(shop))
        text = "\n".join(parts)
        self.live_box.setText(text)
        self.live_box.setVisible(bool(text))

    def next_guide(self) -> None:
        self._guide_idx = int(getattr(self, "_guide_idx", 0)) + 1
        self._guide_dirty = True
        try:
            st = json.loads(STATE.read_text(encoding="utf-8"))
        except Exception:
            st = {}
        self.apply_state(st)
        self._guide_dirty = False

    def apply_manual_faction(self, main: str) -> None:
        """右键选了「这局玩什么」：立刻切攻略，只留一条记录，不唤醒 agent"""
        log = BUS / "manual-choice.log"
        def _w(msg: str) -> None:
            try:
                with open(log, "a", encoding="utf-8") as f:
                    f.write(f"{int(time.time()*1000)} {msg}\n")
            except Exception:
                pass
        _w(f"收到手选: {main!r}")
        try:
            self.panel._manual_faction = main or None
            _w(f"panel 上的 _manual_faction = {getattr(self.panel, '_manual_faction', None)!r}")
        except Exception as e:
            _w(f"设置失败: {e}")
        try:
            st = json.loads(STATE.read_text(encoding="utf-8"))
        except Exception as e:
            st = {}
            _w(f"读 state 失败: {e}")
        try:
            self.panel.apply_state(st)
            _w(f"重画完成，攻略头部: {self.panel.guide_label.text()[:30]!r}")
        except Exception as e:
            _w(f"重画失败: {type(e).__name__}: {e}")

    def auto_guide(self) -> str:
        """读屏认出的本局阵营 → 直接载入该阵营字数最多的那篇（不经过 agent）"""
        try:
            info = json.loads((BUS / "guide_auto.json").read_text(encoding="utf-8"))
        except Exception:
            return ""
        manual = getattr(self, "_manual_faction", None)
        faction = str(manual or info.get("faction") or "").strip()
        if not faction:
            return ""
        if faction == getattr(self, "_auto_faction", None) and not getattr(self, "_guide_dirty", False):
            return getattr(self, "_auto_text", "")
        try:
            index = json.loads((ST / "_index.json").read_text(encoding="utf-8"))
        except Exception:
            return ""
        rows = [r for r in index if r.get("faction") == faction]
        if not rows:
            return ""
        rows = sorted(rows, key=lambda r: -(r.get("words") or 0))
        idx = int(getattr(self, "_guide_idx", 0)) % len(rows)
        best = rows[idx]
        self._guide_rows = rows
        try:
            text = (Path(r"D:\AI-Backup\arknights") / best["file"]).read_text(encoding="utf-8")
        except Exception:
            return ""
        self._auto_faction = faction
        self._auto_text = text
        return text

    def apply_state(self, st: dict) -> None:
        # ta 2026-11-17：左键面板只要攻略，状态/在打/思路/提示这些全部不显示
        for key, (box, label) in self.rows.items():
            box.setVisible(False)
        for widget in ("note", "cards_title", "cards", "live_box", "target_box", "subs_box"):
            w = getattr(self, widget, None)
            if w is not None:
                w.setVisible(False)
        guide = self.auto_guide() or str(st.get("guide") or "")

        # 本局阵营自动那份优先（它才是"现在这一局"），没有才用 agent 给的
        self.guide_title.setVisible(bool(guide))
        self.guide_scroll.setVisible(bool(guide))
        try:
            self.next_btn.setVisible(bool(guide) and len(getattr(self, "_guide_rows", [])) > 1)
        except Exception:
            pass
        if guide:
            import re as _re
            clean = []
            for line in guide.splitlines():
                t = line.rstrip()
                if t.strip() in ("---", ""):
                    clean.append("")
                    continue
                t = _re.sub(r"^#{1,6}\s*", "", t)
                t = _re.sub(r"^>\s*", "", t)
                clean.append(t)
            guide = "\n".join(clean).strip()
            self.guide_label.setText(guide)
            self.guide_label.setFixedWidth(self.width() - 44 if self.width() > 60 else 360)
            self.guide_label.adjustSize()
            self.adjustSize()
            # 排版完成后再回到顶部（否则停在底部）
            from PySide6.QtCore import QTimer
            QTimer.singleShot(0, lambda: self.guide_scroll.verticalScrollBar().setValue(0))
            QTimer.singleShot(120, lambda: self.guide_scroll.verticalScrollBar().setValue(0))

        cards = st.get("cards") or []
        self.cards_title.setVisible(bool(cards))
        self.cards.setVisible(bool(cards))
        if cards:
            self.cards.setText("\n".join("· " + c for c in cards))

    def paintEvent(self, event) -> None:  # noqa: N802
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing, True)
        path = QPainterPath()
        path.addRoundedRect(self.rect().adjusted(0, 0, -1, -1), 14, 14)
        p.fillPath(path, QColor(14, 20, 32, 240))
        p.setPen(QColor(143, 208, 255, 170))
        p.drawPath(path)
        p.end()


class SmokeOverlay(QWidget):
    """切换姿态时在窗口外围飘一层烟。"""

    def __init__(self) -> None:
        super().__init__(None, Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint | Qt.Tool
                         | Qt.WindowTransparentForInput)
        self.setAttribute(Qt.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WA_ShowWithoutActivating, True)
        self.label = QLabel(self)
        self.label.setAttribute(Qt.WA_TranslucentBackground, True)
        self.frames = sorted((PAT / "smoke").glob("s*.png"))
        self.timer = QTimer(self)
        self.timer.timeout.connect(self._next)
        self.i = 0

    def play(self, center: QPoint) -> None:
        if not self.frames:
            return
        pm = QPixmap(str(self.frames[0]))
        self.setFixedSize(pm.size())
        self.label.setFixedSize(pm.size())
        self.move(center.x() - pm.width() // 2, center.y() - pm.height() // 2)
        self.i = 0
        self.show()
        self.raise_()
        self.timer.start(38)

    def _next(self) -> None:
        if self.i >= len(self.frames):
            self.timer.stop()
            self.hide()
            return
        pm = QPixmap(str(self.frames[self.i]))
        if not pm.isNull():
            self.label.setPixmap(pm)
        self.i += 1


class Pet(QWidget):
    def __init__(self, cfg: dict) -> None:
        super().__init__(None, Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint | Qt.Tool)
        self.setAttribute(Qt.WA_TranslucentBackground, True)
        self.cfg = cfg
        self.scale = float(cfg.get("scale") or 0.55)
        self.pose = int(cfg.get("pose") or 1)
        self._press: QPoint | None = None
        self._drag_offset: QPoint | None = None
        self._bob = 0.0
        self._base_pos: QPoint | None = None

        self.label = QLabel(self)
        self.label.setAttribute(Qt.WA_TranslucentBackground, True)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.addWidget(self.label)

        self.bubble = BubbleWindow()
        self.bubble.setWindowFlag(Qt.WindowStaysOnTopHint, True)

        self.setContextMenuPolicy(Qt.CustomContextMenu)
        self.customContextMenuRequested.connect(self._show_menu)
        self.setContextMenuPolicy(Qt.CustomContextMenu)
        self.customContextMenuRequested.connect(self._show_menu)
        self.smoke = SmokeOverlay()
        self.sticker = StickerPopup()
        self.panel = Panel()
        self.load_pose(self.pose)

        self.top_timer = QTimer(self)
        self.top_timer.timeout.connect(lambda: maintain_topmost(self, True))
        self.top_timer.start(4000)
        self.bob_timer = QTimer(self)
        self.bob_timer.timeout.connect(self._tick_bob)
        self.bob_timer.start(60)
        # 心跳：让读屏那边知道桌宠还活着（它负责看门狗）
        self.beat_timer = QTimer(self)
        self.beat_timer.timeout.connect(write_heartbeat)
        self.beat_timer.start(15000)
        write_heartbeat()
        self.snap_timer = QTimer(self)
        self.snap_timer.timeout.connect(self.pull_snapshot)
        self.snap_timer.start(2000)
        self.pull_snapshot()

        self._place()
        self.show()
        self.raise_()
        self.winId()
        apply_native_window_tweaks(self, True)

    # ---------- 帧 ----------
    def frame_path(self, pose: int) -> Path:
        return TV / f"pose{pose}.png"

    def load_pose(self, pose: int) -> None:
        p = self.frame_path(pose)
        if not p.exists():
            pose = 1
            p = self.frame_path(1)
        pm = QPixmap(str(p))
        if pm.isNull():
            return
        self.pose = pose
        self.pixmap_raw = pm
        self._apply_scale()
        self.cfg["pose"] = pose
        save_config(self.cfg)

    def _apply_scale(self) -> None:
        pm = self.pixmap_raw.scaled(
            int(self.pixmap_raw.width() * self.scale),
            int(self.pixmap_raw.height() * self.scale),
            Qt.KeepAspectRatio, Qt.SmoothTransformation,
        )
        self.label.setPixmap(pm)
        self.label.setFixedSize(pm.size())
        self.setFixedSize(pm.size())
        if self.bubble.isVisible():
            self.bubble.move_to_anchor(self.anchor_point())

    def set_scale(self, scale: float) -> None:
        self.scale = scale
        self.cfg["scale"] = scale
        save_config(self.cfg)
        self._apply_scale()

    def _scaled(self, pm: QPixmap) -> QPixmap:
        return pm.scaled(
            int(pm.width() * self.scale), int(pm.height() * self.scale),
            Qt.KeepAspectRatio, Qt.SmoothTransformation,
        )

    def _scaled(self, pm: QPixmap) -> QPixmap:
        return pm.scaled(
            int(pm.width() * self.scale), int(pm.height() * self.scale),
            Qt.KeepAspectRatio, Qt.SmoothTransformation,
        )

    def transition_to_pose(self, pose: int) -> None:
        """0.5 秒转三圈的卡片翻转 + 只有切换时出烟雾。"""
        if pose == self.pose:
            return
        target_raw = QPixmap(str(self.frame_path(pose)))
        if target_raw.isNull():
            return
        cur = self._scaled(self.pixmap_raw)
        tgt = self._scaled(target_raw)

        TURNS = 3
        TOTAL_MS = 500
        steps = 24
        interval = max(8, TOTAL_MS // steps)

        try:
            self.smoke.play(self.geometry().center())
        except Exception:
            pass

        def step(i: int) -> None:
            if i > steps:
                self.load_pose(pose)
                self.raise_()
                return
            phase = i / steps
            # 三圈 = 累计 3*2π，透视压缩随每一圈循环
            ang = phase * TURNS * 2 * math.pi
            squeeze = abs(math.cos(ang))
            base = tgt if phase >= 0.5 else cur
            w = max(2, int(base.width() * squeeze))
            h = max(2, int(base.height() * (1 - 0.04 * abs(math.sin(ang)))))
            frame = base.scaled(w, h, Qt.IgnoreAspectRatio, Qt.SmoothTransformation)
            canvas = QPixmap(base.width(), base.height())
            canvas.fill(Qt.transparent)
            painter = QPainter(canvas)
            painter.drawPixmap((canvas.width() - w) // 2, (canvas.height() - h) // 2, frame)
            painter.end()
            self.label.setPixmap(canvas)
            QTimer.singleShot(interval, lambda: step(i + 1))

        step(0)

    # ---------- 位置 / 动画 ----------
    def _place(self) -> None:
        screen = QApplication.primaryScreen().availableGeometry()
        x = self.cfg.get("x")
        y = self.cfg.get("y")
        if x is None or y is None:
            x = screen.right() - self.width() - 40
            y = screen.bottom() - self.height() - 20
        self.move(int(x), int(y))
        self._base_pos = QPoint(int(x), int(y))

    def pull_snapshot(self) -> None:
        try:
            snap = json.loads((BUS / "snapshot.json").read_text(encoding="utf-8"))
        except Exception:
            return
        at = snap.get("at")
        if at == getattr(self, "_snap_at", None):
            return
        self._snap_at = at
        try:
            self.panel.apply_snapshot(snap)
        except Exception:
            pass
        # 阵营变了就重画整块（否则攻略永远停在第一次那份）
        try:
            auto = json.loads((BUS / "guide_auto.json").read_text(encoding="utf-8"))
            fac = str(auto.get("faction") or "")
        except Exception:
            fac = ""
        if fac and fac != getattr(self, "_shown_faction", None):
            self._shown_faction = fac
            try:
                st = json.loads(STATE.read_text(encoding="utf-8"))
            except Exception:
                st = {}
            try:
                self.panel.apply_state(st)
            except Exception:
                pass

    def _tick_bob(self) -> None:
        self._bob += 0.12
        dy = int(round(1.6 * math.sin(self._bob)))
        if self._base_pos is None:
            self._base_pos = self.pos()
        self.move(self._base_pos.x(), self._base_pos.y() + dy)
        if self.bubble.isVisible():
            self.bubble.move_to_anchor(self.anchor_point())

    def _show_menu(self, pos: QPoint) -> None:
        menu = build_menu(self, self)
        menu.exec(self.mapToGlobal(pos))

    def anchor_point(self) -> QPoint:
        geo = self.frameGeometry()
        return QPoint(geo.x() + geo.width() // 2, geo.y() - 6)

    # ---------- 交互 ----------
    def mousePressEvent(self, e) -> None:  # noqa: N802
        if e.button() == Qt.LeftButton:
            self._press = e.globalPosition().toPoint()
            self._press_at = time.time()
            self._drag_offset = self._press - self.pos()

    def mouseMoveEvent(self, e) -> None:  # noqa: N802
        if self._press is None or self._drag_offset is None:
            return
        self._base_pos = e.globalPosition().toPoint() - self._drag_offset
        self.move(self._base_pos)
        if self.bubble.isVisible():
            self.bubble.move_to_anchor(self.anchor_point())

    def mouseReleaseEvent(self, e) -> None:  # noqa: N802
        if e.button() != Qt.LeftButton or self._press is None:
            return
        moved = (e.globalPosition().toPoint() - self._press).manhattanLength()
        self._press = None
        if self._base_pos is not None:
            self.cfg["x"] = self._base_pos.x()
            self.cfg["y"] = self._base_pos.y()
            save_config(self.cfg)
        if moved > 6:
            return
        held = time.time() - getattr(self, "_press_at", 0)
        if held >= 0.45:
            self.toggle_panel()   # 长按：看攻略
        else:
            self.poke()           # 单击：戳她

    def poke(self) -> None:
        """单击戳一下：换姿态 + 跳一下；短时间连戳会闹脾气跑开"""
        now = time.time()
        span = getattr(self, "_poke_span", [])
        span = [t for t in span if now - t < 1.6]
        span.append(now)
        self._poke_span = span

        if len(span) >= 4:
            # 被戳烦了：跑到屏幕另一个角
            self._poke_span = []
            try:
                screen = self.screen().availableGeometry()
                import random
                nx = random.randint(screen.left() + 40, screen.right() - self.width() - 40)
                ny = random.randint(screen.top() + 60, screen.bottom() - self.height() - 60)
                self.move(nx, ny)
                self.cfg["x"], self.cfg["y"] = nx, ny
                save_config(self.cfg)
                self.smoke.play(self.geometry().center())
            except Exception:
                pass
            return

        # 普通戳：先弹一张表情包
        try:
            import random
            gifs = sorted(STICKERS.glob("*.gif")) if STICKERS.exists() else []
            if gifs:
                self.sticker.show_gif(random.choice(gifs), self.geometry().center())
        except Exception:
            pass

        # 再换成下一个姿态，轻微跳一下
        try:
            next_pose = (self.pose % 4) + 1
            self.transition_to_pose(next_pose)
        except Exception:
            pass
        try:
            target = self.pos() + QPoint(0, -8)
            anim = QPropertyAnimation(self, b"pos", self)
            anim.setDuration(140)
            anim.setStartValue(self.pos())
            anim.setEndValue(target)
            anim.setEasingCurve(QEasingCurve.OutQuad)
            anim.finished.connect(lambda: self._poke_back())
            self._poke_anim = anim
            anim.start()
        except Exception:
            pass

    def _poke_back(self) -> None:
        try:
            anim = QPropertyAnimation(self, b"pos", self)
            anim.setDuration(160)
            anim.setStartValue(self.pos())
            anim.setEndValue(self.pos() + QPoint(0, 8))
            anim.setEasingCurve(QEasingCurve.OutBounce)
            self._poke_anim = anim
            anim.start()
        except Exception:
            pass

    def toggle_panel(self) -> None:
        if self.panel.isVisible():
            self.panel.hide()
            return
        geo = self.frameGeometry()
        screen = self.screen().availableGeometry()
        x = geo.x() - self.panel.width() - 10
        if x < screen.left() + 4:
            x = geo.x() + geo.width() + 10
        y = max(screen.top() + 8, min(geo.y() - 40, screen.bottom() - self.panel.height() - 8))
        self.panel.move(x, y)
        self.panel.show()
        self.panel.raise_()

    def say(self, text: str, ttl: float = 8.0) -> None:
        self.bubble.show_message(text, self.anchor_point())
        QTimer.singleShot(int(ttl * 1000), self.bubble.clear)


class Watcher(QTimer):
    def __init__(self, pet: Pet) -> None:
        super().__init__()
        self.pet = pet
        self.last_id = None
        self.last_mtime = 0.0
        self.mood_until = 0.0
        self.mood_pose = None
        self.timeout.connect(self.poll)
        self.start(400)

    def poll(self) -> None:
        flag = BUS / "open_panel"
        if flag.exists():
            try:
                flag.unlink()
                self.pet.toggle_panel()
            except Exception:
                pass
        try:
            if MSG.exists():
                data = json.loads(MSG.read_text(encoding="utf-8"))
                if data.get("id") != self.last_id:
                    self.last_id = data.get("id")
                    text = str(data.get("text") or "").strip()
                    if text:
                        self.pet.say(text, float(data.get("ttl") or 8))
        except Exception:
            pass

        try:
            if STATE.exists():
                mt = STATE.stat().st_mtime
                if mt != self.last_mtime:
                    self.last_mtime = mt
                    st = json.loads(STATE.read_text(encoding="utf-8"))
                    self.pet.panel.apply_state(st)
                    pose = st.get("pose")
                    if pose and int(pose) != self.pet.pose:
                        self.pet.transition_to_pose(int(pose))
        except Exception:
            pass

        # 情绪结束：3 秒后转回常规姿态
        if self.mood_until and time.time() > self.mood_until:
            self.mood_until = 0.0
            if self.mood_pose:
                self.pet.transition_to_pose(self.mood_pose)
                self.mood_pose = None


CHOICE = BUS / "choice.json"
REFRESH = BUS / "refresh"


def set_choice(main: str, pet=None) -> None:
    """玩家自己指定这局玩什么；空字符串 = 取消，恢复自动判断。"""
    try:
        CHOICE.write_text(json.dumps({"main": main}, ensure_ascii=False), encoding="utf-8")
    except Exception:
        pass
    try:
        import time as _t
        with open(BUS / "choice-log.jsonl", "a", encoding="utf-8") as f:
            f.write(json.dumps({"at": int(_t.time() * 1000), "main": main}, ensure_ascii=False) + "\n")
    except Exception:
        pass
    # 直接把"手选阵营"钉到面板上，并立刻重画（不唤醒 agent）
    try:
        panel = getattr(pet, "panel", None) if pet is not None else None
        if panel is not None:
            panel._manual_faction = main or None
            try:
                st = json.loads(STATE.read_text(encoding="utf-8"))
            except Exception:
                st = {}
            panel.apply_state(st)
            with open(BUS / "manual-choice.log", "a", encoding="utf-8") as f:
                f.write(f"{int(time.time()*1000)} ok main={main!r} head={panel.guide_label.text()[:24]!r}\n")
        else:
            with open(BUS / "manual-choice.log", "a", encoding="utf-8") as f:
                f.write(f"{int(time.time()*1000)} 没有 panel 对象\n")
    except Exception as e:
        try:
            with open(BUS / "manual-choice.log", "a", encoding="utf-8") as f:
                f.write(f"{int(time.time()*1000)} 失败 {type(e).__name__}: {e}\n")
        except Exception:
            pass


def request_refresh() -> None:
    try:
        REFRESH.write_text("1", encoding="utf-8")
    except Exception:
        pass


def build_menu(pet: "Pet", parent) -> QMenu:
    """大小 / 姿态 / 退出，托盘和右键共用。"""
    menu = QMenu(None)
    size_menu = menu.addMenu("大小")
    for label, val in (("很小", 0.35), ("小", 0.45), ("中", 0.55), ("大", 0.7), ("很大", 0.9), ("巨大", 1.1)):
        act = QAction(label, pet)
        act.triggered.connect(lambda _=False, v=val: pet.set_scale(v))
        size_menu.addAction(act)
    play_menu = menu.addMenu("这局玩")
    # 菜单跟着 lineups.json 走，不再写死六个
    try:
        table = json.loads((PAT / "lineups.json").read_text(encoding="utf-8"))
    except Exception:
        table = {}
    try:
        known = {d.name for d in ST.iterdir() if d.is_dir()}
    except Exception:
        known = set()
    for faction, info in table.items():
        if faction.startswith("_") or not isinstance(info, dict):
            continue
        if known and faction not in known:
            continue
        subs = [x for x in (info.get("subs") or []) if x]
        label = f"{faction}（{'/'.join(subs[:3])}）" if subs else faction
        act = QAction(label, pet)
        act.triggered.connect(lambda _=False, k=faction: set_choice(k, pet))
        play_menu.addAction(act)
    play_menu.addSeparator()
    auto_act = QAction("不指定（按画面自动判断）", pet)
    auto_act.triggered.connect(lambda _=False: set_choice("", pet))
    play_menu.addAction(auto_act)

    refresh_act = QAction("看看屏幕", pet)
    refresh_act.triggered.connect(request_refresh)
    menu.addAction(refresh_act)

    pose_menu = menu.addMenu("姿态")
    for i, label in enumerate(("托腮", "打招呼", "看册子", "回头"), start=1):
        act = QAction(f"{i}. {label}", parent)
        act.triggered.connect(lambda _=False, v=i: pet.transition_to_pose(v))
        pose_menu.addAction(act)
    menu.addSeparator()
    quit_act = QAction("退出", pet)
    quit_act.triggered.connect(lambda: (pet.close(), QApplication.instance().quit()))
    menu.addAction(quit_act)
    return menu


def main() -> int:
    app = QApplication(sys.argv)
    app.setQuitOnLastWindowClosed(False)

    print("[dbg] main 开始", flush=True)
    cfg = load_config()
    print("[dbg] cfg", cfg, flush=True)
    pet = Pet(cfg)
    print("[dbg] pet 建好", pet.size(), pet.isVisible(), flush=True)
    watcher = Watcher(pet)  # noqa: F841

    tray = QSystemTrayIcon(QIcon(str(ICON_PATH)), app)
    tray.setToolTip("假装鲨鱼 · 陪玩")
    tray.setContextMenu(build_menu(pet, None))
    tray.show()

    print("[dbg] 进入事件循环", flush=True)
    return app.exec()


if __name__ == "__main__":
    raise SystemExit(main())
