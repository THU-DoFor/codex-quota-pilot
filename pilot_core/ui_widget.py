"""PyQt5 desktop companion and 2x offscreen renderer; both use the same widgets."""

import os
import sys
import threading
import time
import webbrowser
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from functools import wraps
from pathlib import Path
from typing import NamedTuple

from PyQt5.QtCore import (QLineF, QObject, QPoint, QRect, QRectF, QSize,
                          Qt, QTimer, pyqtSignal, pyqtSlot)
from PyQt5.QtGui import (QColor, QFont, QFontDatabase, QIcon,
                         QImage, QLinearGradient, QPainter, QPainterPath, QPen, QPixmap)
from PyQt5.QtWidgets import (QApplication, QCheckBox, QDialog, QFileDialog, QFrame, QHBoxLayout, QInputDialog,
                             QLabel, QMenu, QPushButton, QScrollArea, QSizePolicy,
                             QSystemTrayIcon, QVBoxLayout, QWidget)

from . import paths, win_dock
from .accounts_vault import masked_email


TEXT = "#F1F5F9"
MUTED = "#A1B0C2"
MINT = "#76E4BC"
LAVENDER = "#B5A1FD"
GOLD = "#F2CA89"
PANEL = "#0F141C"
CARD = "#171F2C"
EDGE = "#283447"
SCROLL_STYLE = """
    QScrollArea, QScrollArea > QWidget > QWidget { background: transparent; border: none; }
    QScrollBar:vertical { background: transparent; width: 7px; margin: 2px 0; }
    QScrollBar::handle:vertical { background: #485A6A; border-radius: 3px; min-height: 16px; }
    QScrollBar::sub-line:vertical, QScrollBar::add-line:vertical { height: 0; }
    QScrollBar::add-page:vertical, QScrollBar::sub-page:vertical { background: transparent; }
"""
CHROME = Qt.Tool | Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint
LOGIN_TITLE = "等待官方登录…"
REFRESH_TITLE = "正在刷新全部账号额度…"
DUPLICATE_LOGIN_NOTICE = "已更新现有账号凭据；若需添加第2个账号，请点登录并在浏览器无痕窗口粘贴链接"


class QuotaColours(NamedTuple):
    start: str
    end: str
    foreground: str


CRITICAL = QuotaColours("#EF4444", "#F87171", "#F87171")
WARNING = QuotaColours("#F59E0B", "#FBBF24", "#FBBF24")
WEEKLY = QuotaColours("#61C9A5", "#A6F2CA", MINT)
SHORT = QuotaColours("#8F7AED", "#C9B5FC", LAVENDER)
UNKNOWN = QuotaColours(EDGE, EDGE, MUTED)


def quota_colours(remaining, weekly, ordinary_usage_allowed=None):
    if ordinary_usage_allowed is False:
        return CRITICAL
    if remaining is None:
        return UNKNOWN
    if remaining < 20:
        return CRITICAL
    if remaining < 50:
        return WARNING
    return WEEKLY if weekly else SHORT


def font(px, weight=QFont.Normal, numeric=False):
    f = QFont("Segoe UI" if numeric else "Microsoft YaHei UI")
    f.setPixelSize(px)
    f.setWeight(weight)
    return f


def application():
    app = QApplication.instance()
    if app is None:
        QApplication.setAttribute(Qt.AA_EnableHighDpiScaling)
        QApplication.setAttribute(Qt.AA_UseHighDpiPixmaps)
        if os.name == "nt" and os.environ.get("QT_QPA_PLATFORM", "windows").startswith("windows"):
            QApplication.setHighDpiScaleFactorRoundingPolicy(Qt.HighDpiScaleFactorRoundingPolicy.PassThrough)
        app = QApplication([sys.argv[0]])
        app.setStyle("Fusion")
        # The Windows offscreen QPA plugin starts with an empty font database.
        if os.name == "nt" and app.platformName() == "offscreen":
            folder = Path(os.environ.get("WINDIR", "C:/Windows")) / "Fonts"
            for file in ("msyh.ttc", "msyhbd.ttc", "segoeui.ttf", "seguisb.ttf", "segoeuib.ttf", "seguisym.ttf"):
                if (folder / file).is_file():
                    QFontDatabase.addApplicationFont(str(folder / file))
        app.setFont(font(13))
        app.setApplicationName("Codex Quota Pilot")
    return app


def line(p, x1, y1, x2, y2):
    p.drawLine(QLineF(x1, y1, x2, y2))


def draw_icon(p, kind, rect, colour):
    """Icons share a 20-unit grid so badges, controls and system tray scale together."""
    p.save()
    p.translate(rect.x(), rect.y())
    p.scale(rect.width() / 20, rect.height() / 20)
    p.setRenderHint(QPainter.Antialiasing)
    p.setPen(QPen(QColor(colour), 1.65, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
    p.setBrush(Qt.NoBrush)
    path = QPainterPath()
    if kind == "pilot":
        for x, y, h in [(3, 11, 5), (9, 6, 10), (15, 2, 14)]:
            line(p, x, y, x, y + h)
    elif kind == "refresh":
        p.drawArc(QRectF(3.5, 3.5, 13, 13), 52 * 16, 278 * 16)
        path.moveTo(15.7, 2.4)
        path.lineTo(15.9, 7.0)
        path.lineTo(11.3, 6.6)
    elif kind == "bolt":
        path.moveTo(11.8, 1.8)
        for x, y in [(4.5, 11), (9.4, 11), (8.2, 18), (16, 8.5), (11, 8.5)]:
            path.lineTo(x, y)
        path.closeSubpath()
    elif kind == "switch":
        line(p, 3, 6, 16, 6)
        line(p, 13, 3, 16, 6)
        line(p, 4, 14, 17, 14)
        line(p, 4, 14, 7, 17)
    elif kind == "ticket":
        path.moveTo(2.5, 4.8)
        path.lineTo(17.5, 4.8)
        path.lineTo(17.5, 8)
        path.cubicTo(14.8, 8.3, 14.8, 11.7, 17.5, 12)
        path.lineTo(17.5, 15.2)
        path.lineTo(2.5, 15.2)
        path.lineTo(2.5, 12)
        path.cubicTo(5.2, 11.7, 5.2, 8.3, 2.5, 8)
        path.closeSubpath()
        line(p, 12, 7.4, 12, 8.5)
        line(p, 12, 11.4, 12, 12.5)
    elif kind == "plus":
        line(p, 4, 10, 16, 10)
        line(p, 10, 4, 10, 16)
    elif kind == "import":
        line(p, 10, 2, 10, 12)
        line(p, 6, 8, 10, 12)
        line(p, 10, 12, 14, 8)
        path.moveTo(3, 13)
        path.lineTo(3, 16.5)
        path.lineTo(17, 16.5)
        path.lineTo(17, 13)
    elif kind == "model":
        p.drawRoundedRect(QRectF(5, 5, 10, 10), 2, 2)
        for i in (8, 12):
            line(p, i, 2.5, i, 5)
            line(p, i, 15, i, 17.5)
            line(p, 2.5, i, 5, i)
            line(p, 15, i, 17.5, i)
    if not path.isEmpty():
        p.drawPath(path)
    p.restore()


def icon(kind, colour=MUTED):
    pix = QPixmap(48, 48)
    pix.setDevicePixelRatio(2)
    pix.fill(Qt.transparent)
    p = QPainter(pix)
    draw_icon(p, kind, QRectF(2, 2, 20, 20), colour)
    p.end()
    return QIcon(pix)


def text_label(value, px=13, colour=TEXT, weight=QFont.Normal, numeric=False):
    label = QLabel(str(value))
    label.setTextFormat(Qt.PlainText)
    label.setFont(font(px, weight, numeric))
    label.setStyleSheet(f"color: {colour}; background: transparent; border: none;")
    return label


def button(label, glyph=None, primary=False, compact=False):
    b = QPushButton(label)
    b.setCursor(Qt.PointingHandCursor)
    b.setFont(font(12, QFont.DemiBold))
    bg, border, fg = ("#94EBC8", "#A0F0D2", "#102820") if primary else ("#1C2634", "#344357", TEXT)
    hover = "#BCF7DF" if primary else "#2B3B4D"
    b.setStyleSheet(f"""
        QPushButton {{ background: {bg}; border: 1px solid {border}; color: {fg};
                      padding: 3px {8 if compact else 12}px; border-radius: 8px; }}
        QPushButton:hover {{ background: {hover}; }}
        QPushButton:focus {{ border-color: #CAD7FF; }}
        QPushButton:pressed {{ border-color: #849CBA; }}
        QPushButton:disabled {{ color: #758499; background: #1C2530; border-color: #2D3948; }}
    """)
    b.setMinimumHeight(26 if compact else 32)
    if glyph:
        b.setIcon(icon(glyph, fg))
        b.setIconSize(QSize(16, 16))
    return b


def symbol_button(symbol, name):
    control = QPushButton(symbol)
    symbol_font = QFont("Segoe UI Symbol")
    symbol_font.setPixelSize(15)
    control.setFont(symbol_font)
    control.setFixedSize(24, 24)
    control.setCursor(Qt.PointingHandCursor)
    control.setAccessibleName(name)
    control.setToolTip(name)
    control.setStyleSheet(f"""
        QPushButton {{ color: {MUTED}; background: transparent; border: none; border-radius: 5px; }}
        QPushButton:hover, QPushButton:focus {{ color: {MINT}; background: #24342F; }}
    """)
    return control


def layout(widget, horizontal=False, margins=(0, 0, 0, 0), spacing=0):
    box = (QHBoxLayout if horizontal else QVBoxLayout)(widget)
    box.setContentsMargins(*margins)
    box.setSpacing(spacing)
    return box


def row(parent_layout, spacing=6):
    r = QHBoxLayout()
    r.setSpacing(spacing)
    parent_layout.addLayout(r)
    return r


def scroll_area():
    scroll = QScrollArea()
    scroll.setWidgetResizable(True)
    scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
    scroll.setFrameShape(QFrame.NoFrame)
    scroll.setStyleSheet(SCROLL_STYLE)
    return scroll


def painted_card(name, bg=CARD, border=EDGE, radius=12):
    card = QFrame()
    card.setObjectName(name)
    card.setStyleSheet(f"QFrame#{name} {{ background: {bg}; border: 1px solid {border}; border-radius: {radius}px; }}")
    return card


def account_name(account):
    label = account.get("label") or ""
    if label and "@" not in label:
        return label
    return masked_email(account.get("email") or label) or "账号 " + str(account.get("index", ""))


def quota_windows(snap):
    values = [snap.get("window_5h"), snap.get("window_7d"), *(snap.get("window_other") or [])]
    return [window for window in values if window]


def snapshot(account):
    return account.get("last_quota_snapshot") or {}


def main_remaining(account):
    windows = quota_windows(snapshot(account))
    return windows[0]["remaining_percent"] if windows else None


def plan(account):
    return str(snapshot(account).get("plan_type") or account.get("plan_type") or "未知").upper()


class PlanBadge(QWidget):
    def __init__(self, value):
        super().__init__()
        self.value = value
        self.setFont(font(11, QFont.Bold, numeric=True))
        self.setFixedSize(self.fontMetrics().horizontalAdvance(value) + 17, 21)
        self.setAccessibleName(value + " 套餐")

    def paintEvent(self, event):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        colours = {"PRO": ("#CEB5FF", "#EFCC9F"), "PLUS": ("#96C2FF", "#86E8DA"),
                   "TEAM": ("#A0B8FF", "#C1BBFF")}
        first, last = colours.get(self.value, ("#B6C7D9", "#D2DBE8"))
        g = QLinearGradient(0, 0, self.width(), self.height())
        g.setColorAt(0, QColor(first))
        g.setColorAt(1, QColor(last))
        p.setBrush(g)
        p.setPen(Qt.NoPen)
        p.drawRoundedRect(QRectF(self.rect()), 6, 6)
        p.setPen(QColor("#161826"))
        p.setFont(self.font())
        p.drawText(self.rect(), Qt.AlignCenter, self.value)


class Meter(QWidget):
    def __init__(self, amount, weekly=True, small=False, *, ordinary_usage_allowed=None):
        super().__init__()
        self.amount = amount
        self.colours = quota_colours(amount, weekly, ordinary_usage_allowed)
        self.setFixedHeight(3 if small else 6)
        self.setAccessibleName(f"剩余 {amount}%")

    def paintEvent(self, event):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        p.setPen(Qt.NoPen)
        whole = QRectF(self.rect())
        radius = whole.height() / 2
        p.setBrush(QColor("#303E50"))
        p.drawRoundedRect(whole, radius, radius)
        width = whole.width() * min(100, max(0, self.amount)) / 100
        if width:
            g = QLinearGradient(0, 0, whole.width(), 0)
            g.setColorAt(0, QColor(self.colours.start))
            g.setColorAt(1, QColor(self.colours.end))
            p.setBrush(g)
            p.drawRoundedRect(QRectF(0, 0, width, whole.height()), min(width/2, radius), radius)


class QuotaPillWindow(QWidget):
    clicked = pyqtSignal()
    dragged = pyqtSignal(QPoint)

    def __init__(self, account=None):
        super().__init__(None, CHROME | Qt.WindowDoesNotAcceptFocus)
        self.setAttribute(Qt.WA_TranslucentBackground)
        self.setAttribute(Qt.WA_ShowWithoutActivating)
        self.setWindowTitle("Codex Quota Pilot")
        self.setFixedHeight(32)
        self.setCursor(Qt.PointingHandCursor)
        self._press = None
        self._moved = False
        self.box = layout(self, True, (8, 3, 9, 3), 7)
        self.set_account(account)

    def set_account(self, account):
        while self.box.count():
            w = self.box.takeAt(0).widget()
            if w:
                w.hide()
                w.deleteLater()
        a = account or {}
        snap = snapshot(a)
        windows = quota_windows(snap)
        allowed = snap.get("ordinary_usage_allowed")
        name = account_name(a) if account else "未登录"
        self.box.addWidget(PlanBadge(plan(a)))
        title = text_label(name, 12, TEXT, QFont.DemiBold)
        self.box.addWidget(title, 1)
        self.setToolTip(name + "  ·  单击展开驾驶舱，拖动调整位置")
        self.setAccessibleName("展开多账号额度驾驶舱")
        fixed = 17 + self.box.itemAt(0).widget().width() + 7 + 18
        for w in windows[:2]:
            item = QWidget()
            v = layout(item, spacing=1)
            title_text = f"{w['label']} {'余量 ' if len(windows) == 1 else ''}{w['remaining_percent']}%"
            meter = Meter(w["remaining_percent"], w["label"] != "5h", True, ordinary_usage_allowed=allowed)
            v.addWidget(text_label(title_text, 11, meter.colours.foreground, QFont.DemiBold))
            v.addWidget(meter)
            self.box.addWidget(item)
            fixed += item.sizeHint().width() + 7
        if not windows:
            label = text_label("触发限流" if allowed is False else "待同步额度", 11,
                               quota_colours(None, True, allowed).foreground)
            self.box.addWidget(label)
            fixed += label.sizeHint().width() + 7
        count = snap.get("reset_credits_available", 0)
        if count:
            badge = QWidget()
            b = layout(badge, True, spacing=2)
            ticket = QLabel()
            ticket.setPixmap(icon("ticket", GOLD).pixmap(15, 15))
            b.addWidget(ticket)
            b.addWidget(text_label(f"×{count}", 11, GOLD, QFont.DemiBold))
            self.box.addWidget(badge)
            fixed += badge.sizeHint().width() + 7
        arrow = QLabel()
        arrow.setPixmap(icon("switch", MUTED).pixmap(17, 17))
        self.box.addWidget(arrow)
        self.setFixedWidth(max(290, min(360, fixed + title.sizeHint().width() + 13)))
        title.setText(title.fontMetrics().elidedText(name, Qt.ElideMiddle, max(24, self.width() - fixed - 7)))
        title.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        for child in self.findChildren(QWidget):
            child.setAttribute(Qt.WA_TransparentForMouseEvents)

    def paintEvent(self, event):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        p.setBrush(QColor("#1C2633"))
        p.setPen(QPen(QColor("#3F5062"), 1))
        p.drawRoundedRect(QRectF(self.rect()).adjusted(.5, .5, -.5, -.5), 15.5, 15.5)

    def mousePressEvent(self, e):
        if e.button() == Qt.LeftButton:
            self._press = self._last = e.globalPos()
            self._moved = False

    def mouseMoveEvent(self, e):
        if self._press is not None:
            if (e.globalPos() - self._press).manhattanLength() >= QApplication.startDragDistance():
                self._moved = True
            if self._moved:
                self.dragged.emit(e.globalPos() - self._last)
                self._last = e.globalPos()

    def mouseReleaseEvent(self, e):
        if e.button() == Qt.LeftButton and self._press is not None:
            if not self._moved:
                self.clicked.emit()
            self._press = None


def reset_text(window):
    stamp = window.get("resets_at")
    if not stamp:
        return window.get("resets_in_human") or "重置时间未知"
    seconds = max(0, int(stamp - datetime.now().timestamp()))
    if seconds < 60:
        return "即将重置"
    minutes = seconds // 60
    hours, minute = divmod(minutes, 60)
    days, hour = divmod(hours, 24)
    if days:
        duration = f"{days}天{hour}小时"
    elif hours:
        duration = f"{hours}小时{minute}分"
    else:
        duration = f"{minute}分"
    return duration + "后重置"


def format_time(timestamp):
    if isinstance(timestamp, (float, int)):
        try:
            dt = datetime.fromtimestamp(timestamp)
        except (OverflowError, OSError, ValueError):
            return ""
        return dt.strftime("%H:%M" if dt.date() == datetime.now().date() else "%m-%d %H:%M")
    return ""


def removal_button(label):
    control = button(label, compact=True)
    control.setStyleSheet(f"""
        QPushButton {{ color: {MUTED}; background: transparent; border: 1px solid {EDGE};
                      border-radius: 7px; padding: 2px 6px; }}
        QPushButton:hover, QPushButton:focus {{ color: #F87171; border-color: #F87171; }}
    """)
    return control


class RemoveAccountDialog(QDialog):
    def __init__(self, name, parent):
        super().__init__(parent, Qt.Dialog | Qt.WindowTitleHint | Qt.WindowCloseButtonHint)
        self.setWindowTitle("移除账号")
        self.setFixedWidth(360)
        self.setStyleSheet(f"QDialog {{ background: {PANEL}; }}")
        content = layout(self, margins=(18, 16, 18, 14), spacing=16)
        prompt = text_label(f"确定从本地保险箱移除账号「{name}」吗？（不会影响远端 OpenAI 账号）")
        prompt.setWordWrap(True)
        content.addWidget(prompt)
        actions = row(content, 8)
        actions.addStretch()
        cancel = button("取消", compact=True)
        confirm = removal_button("确认移除")
        actions.addWidget(cancel)
        actions.addWidget(confirm)
        cancel.setDefault(True)
        cancel.setFocus()
        confirm.setAutoDefault(False)
        cancel.clicked.connect(self.reject)
        confirm.clicked.connect(self.accept)


def account_card(account, on_switch, on_rename=None, on_remove=None):
    active = account.get("is_current", False)
    snap = snapshot(account)
    windows = quota_windows(snap)
    allowed = snap.get("ordinary_usage_allowed")
    lowest = min((w["remaining_percent"] for w in windows), default=None)
    card = painted_card("account", border="#375147" if active else EDGE)
    content = layout(card, margins=(15, 13, 15, 14), spacing=9)
    head = row(content, 5)
    head.addWidget(PlanBadge(plan(account)), 0, Qt.AlignTop)
    name = text_label(account_name(account), 14, weight=QFont.DemiBold)
    name.setWordWrap(True)
    name.setMinimumWidth(0)
    head.addWidget(name)
    if on_rename is not None:
        edit = symbol_button("✎", "修改备注")
        edit.clicked.connect(lambda: on_rename(account["account_key"]))
        head.addWidget(edit, 0, Qt.AlignTop)
    head.addStretch()
    if active:
        status_colour = quota_colours(lowest, True, allowed).foreground
        head.addWidget(text_label("●  当前使用", 11, status_colour, QFont.DemiBold), 0, Qt.AlignTop)
    else:
        if on_remove is not None:
            remove = removal_button("移除")
            remove.setToolTip("从本地保险箱移除此账号快照")
            remove.clicked.connect(lambda: on_remove(account["account_key"]))
            head.addWidget(remove, 0, Qt.AlignTop)
        switch = button("一键切换", compact=True)
        switch.clicked.connect(lambda: on_switch(account["account_key"]))
        head.addWidget(switch, 0, Qt.AlignTop)
    email = masked_email(account.get("email"))
    details = [email] if email and email != name.text() else []
    if account.get("workspace_name"):
        details.append(account["workspace_name"])
    if details:
        subtitle = text_label(" · ".join(details), 11, MUTED)
        subtitle.setWordWrap(True)
        content.addWidget(subtitle)

    if not windows:
        waiting = text_label("额度暂不可用" if snap.get("stale") else "等待额度同步", 16,
                             quota_colours(None, True, allowed).foreground)
        content.addWidget(waiting)
    for window in windows:
        kind = window["label"]
        meter = Meter(window["remaining_percent"], kind != "5h", ordinary_usage_allowed=allowed)
        tint = meter.colours.foreground
        names = {"7d": "周额度", "5h": "滚动额度", "30d": "月额度"}
        metric = row(content, 5)
        pct = text_label(f"{window['remaining_percent']}%", 30, tint, QFont.DemiBold, True)
        metric.addWidget(pct, 0, Qt.AlignBottom)
        metric.addWidget(text_label(f"{kind} {names.get(kind, '额度')}剩余", 11, MUTED),
                         0, Qt.AlignVCenter)
        metric.addStretch(1)
        timing = text_label(reset_text(window), 11, tint)
        metric.addWidget(timing, 0, Qt.AlignVCenter)
        content.addWidget(meter)
    count = snap.get("reset_credits_available", 0)
    if count:
        coupon = row(content, 4)
        ticket = QLabel()
        ticket.setPixmap(icon("ticket", GOLD).pixmap(17, 17))
        coupon.addWidget(ticket)
        coupon.addWidget(text_label(f"可用重置券  × {count}", 11, GOLD, QFont.DemiBold))
        coupon.addStretch()
    if allowed is False:
        content.addWidget(text_label("触发限流", 12, CRITICAL.foreground, QFont.DemiBold))
    if snap.get("stale"):
        origin = "本机会话快照" if snap.get("source") == "session_log" else "上次额度"
        when = format_time(snap.get("fetched_at"))
        status = f"实时查询未成功  ·  {origin} {when}".strip() if windows else "实时查询未成功，暂无可用快照"
        cached = text_label(status, 11, GOLD)
        cached.setWordWrap(True)
        cached.setToolTip(snap.get("error") or status)
        content.addWidget(cached)
    return card


class ActivityChart(QWidget):
    def __init__(self, counts):
        super().__init__()
        self.counts = (list(counts or []) + [0] * 7)[:7]
        self.setFixedSize(87, 32)
        today = datetime.now().date()
        summary = "\n".join(f"{today - timedelta(days=6-i)}　{v} 个会话" for i, v in enumerate(self.counts))
        self.setToolTip(summary)
        self.setAccessibleName(summary)

    def paintEvent(self, event):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        peak = max(1, *self.counts)
        p.setPen(Qt.NoPen)
        for i, value in enumerate(self.counts):
            h = 2 if not value else max(4, int(28 * value / peak))
            p.setBrush(QColor(("#84E2BA" if i == 6 else "#73A798") if value else "#364555"))
            p.drawRoundedRect(QRectF(1 + i * 12, 30 - h, 7.5, h), 2, 2)


def compact_number(value):
    for divisor, unit in [(1e12, "T"), (1e9, "B"), (1e6, "M"), (1e3, "K")]:
        if value >= divisor:
            return f"{value / divisor:.2f}".rstrip("0").rstrip(".") + unit
    return str(value)


def telemetry_card(data):
    card = painted_card("telemetry")
    v = layout(card, margins=(15, 11, 15, 11), spacing=8)
    stats = row(v, 10)
    available = data.get("available", bool(data))
    for heading, key in [("今日活跃会话", "today_active_sessions"), ("累计 Token", "tokens_used")]:
        column = QVBoxLayout()
        column.setSpacing(1)
        column.addWidget(text_label(heading, 11, MUTED))
        value = data.get(key, 0)
        val = text_label(compact_number(value) if available else "—", 23, TEXT, QFont.DemiBold, True)
        val.setToolTip(f"{value:,}" if available else "本地会话数据不可用")
        column.addWidget(val)
        stats.addLayout(column, 1)
    chart = QVBoxLayout()
    chart.setSpacing(0)
    chart.addWidget(text_label("近 7 日活跃", 11, MUTED))
    chart.addWidget(ActivityChart(data.get("daily_counts_7d")))
    stats.addLayout(chart)
    rule = QFrame()
    rule.setFixedHeight(1)
    rule.setStyleSheet("background: #2B3543; border: none;")
    v.addWidget(rule)
    model = row(v, 6)
    chip_icon = QLabel()
    chip_icon.setPixmap(icon("model", MUTED).pixmap(16, 16))
    model.addWidget(chip_icon)
    model.addWidget(text_label("主力模型", 11, MUTED))
    name = " · ".join(str(x) for x in [data.get("model"), data.get("reasoning_effort")] if x)
    value_label = text_label(name or "暂无记录", 12, TEXT, QFont.DemiBold)
    value_label.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
    value_label.setWordWrap(True)
    model.addWidget(value_label, 1)
    return card


class QuotaCockpitPopup(QWidget):
    refresh = pyqtSignal()
    switch = pyqtSignal(str)
    rename_requested = pyqtSignal(str)
    remove_requested = pyqtSignal(str)
    login = pyqtSignal()
    import_requested = pyqtSignal()

    def __init__(self, accounts, telemetry, docked=False):
        super().__init__(None, CHROME)
        self.setWindowTitle("Codex 多账号与额度驾驶舱")
        self.setAttribute(Qt.WA_TranslucentBackground)
        self.setAttribute(Qt.WA_ShowWithoutActivating)
        self.setFixedWidth(440)
        self.setStyleSheet(f"""
            QInputDialog, QInputDialog QLabel {{ background: {PANEL}; color: {TEXT}; }}
            QInputDialog QLineEdit, QInputDialog QPushButton {{
                background: {CARD}; color: {TEXT}; border: 1px solid {EDGE};
                border-radius: 5px; padding: 5px 8px;
            }}
            QInputDialog QLineEdit:focus, QInputDialog QPushButton:focus {{ border-color: {MINT}; }}
        """)
        self._max_cards = 378
        self._body_limit = None
        self.box = layout(self, margins=(19, 17, 19, 15), spacing=10)
        self.header = header = row(self.box, 9)
        mark = QLabel()
        mark.setAlignment(Qt.AlignCenter)
        mark.setFixedSize(28, 28)
        mark.setStyleSheet("background: #203D35; border: 1px solid #35594B; border-radius: 8px;")
        mark.setPixmap(icon("pilot", MINT).pixmap(18, 18))
        header.addWidget(mark)
        header.addWidget(text_label("Codex 多账号与额度驾驶舱", 17, TEXT, QFont.DemiBold))
        header.addStretch()
        self.mode = text_label("", 10, MINT)
        self.mode.setStyleSheet("background: #1C2C29; border: 1px solid #334842; border-radius: 6px; color: #A6DCC6; padding: 3px 6px;")
        header.addWidget(self.mode)
        self.collapse_button = symbol_button("✕", "收起额度面板")
        self.collapse_button.setToolTip("收起面板（Esc）")
        self.collapse_button.clicked.connect(self.hide)
        header.addWidget(self.collapse_button)
        self.set_docked(docked)
        # Usually only the account cards scroll. On a very short work area the
        # controls can also scroll under the fixed header and collapse button.
        self.body_scroll = scroll_area()
        self.box.addWidget(self.body_scroll)
        body = QWidget()
        self.body_box = layout(body, spacing=10)
        self.body_scroll.setWidget(body)
        actions = row(self.body_box, 8)
        self.refresh_button = button("刷新全部", "refresh")
        self.best_button = button("智能切最优号", "bolt", primary=True)
        self.refresh_button.clicked.connect(self.refresh)
        self.best_button.clicked.connect(lambda: self.switch.emit("best"))
        actions.addWidget(self.refresh_button, 1)
        actions.addWidget(self.best_button, 1)
        section = row(self.body_box)
        self.accounts_title = text_label("", 12, MUTED, QFont.DemiBold)
        section.addWidget(self.accounts_title)
        section.addStretch()
        self.timestamp = text_label("", 11, MUTED)
        section.addWidget(self.timestamp)
        self.scroll = scroll_area()
        self.body_box.addWidget(self.scroll)
        self.body_box.addWidget(text_label("本地会话", 12, MUTED, QFont.DemiBold))
        self.telemetry_box = QVBoxLayout()
        self.body_box.addLayout(self.telemetry_box)
        footer = row(self.body_box, 8)
        self.login_button = button("官方登录新号", "plus")
        self.login_icon = self.login_button.icon()
        self.login_button.clicked.connect(self.login)
        self.import_button = button("导入 auth.json", "import")
        self.import_button.clicked.connect(self.import_requested)
        footer.addWidget(self.login_button, 1)
        footer.addWidget(self.import_button, 1)
        self.restart = QCheckBox("切号后自动重启 Codex 界面生效")
        self.restart.setChecked(True)
        self.restart.setCursor(Qt.PointingHandCursor)
        self.restart.setFont(font(12))
        self.restart.setStyleSheet("QCheckBox { spacing: 7px; color: #C1CDD9; }")
        self.body_box.addWidget(self.restart)
        self.feedback = text_label("", 11, GOLD)
        self.feedback.setWordWrap(True)
        self.feedback.hide()
        self.body_box.addWidget(self.feedback)
        self.set_data(accounts, telemetry)

    def set_docked(self, docked):
        self.mode.setText("已内嵌 Codex 顶栏" if docked else "桌面悬浮模式")

    def set_data(self, accounts, telemetry):
        self._accounts = accounts
        self.accounts_title.setText(f"已保存账号  ·  {len(accounts)}")
        dates = [snapshot(a).get("fetched_at") for a in accounts if not snapshot(a).get("stale")]
        dates = [n for n in dates if isinstance(n, (float, int))]
        self.timestamp.setText("同步于 " + format_time(max(dates)) if dates else "")
        previous = self.scroll.verticalScrollBar().value()
        content = QWidget()
        content.setStyleSheet("background: transparent;")
        cards = layout(content, spacing=8)
        ordered = sorted(accounts, key=lambda a: not a.get("is_current", False))
        for a in ordered:
            cards.addWidget(account_card(a, self.switch.emit, self.rename_requested.emit,
                                        self.remove_requested.emit))
        if not accounts:
            empty = painted_card("empty")
            v = layout(empty, margins=(16, 20, 16, 20), spacing=6)
            v.addWidget(text_label("尚未添加账号", 16, TEXT, QFont.DemiBold))
            v.addWidget(text_label("使用官方登录，或从下方导入 auth.json。", 12, MUTED))
            cards.addWidget(empty)
        self.scroll.setWidget(content)
        self.scroll.setFocusPolicy(Qt.StrongFocus)
        self.best_button.setEnabled(bool(accounts))
        old = self.telemetry_box.takeAt(0) if self.telemetry_box.count() else None
        if old:
            old.widget().hide()
            old.widget().deleteLater()
        details = telemetry_card(telemetry)
        self.telemetry_box.addWidget(details)
        details.show()
        self.fit_cards()
        self.scroll.verticalScrollBar().setValue(previous)

    def fit_cards(self, budget=None):
        if budget is not None:
            self._max_cards = budget
        content = self.scroll.widget()
        content.ensurePolished()
        width = self._body_width()
        lay = content.layout()
        h = max(lay.minimumSize().height(), lay.totalHeightForWidth(width))
        if h > self._max_cards:
            h = max(h, lay.totalHeightForWidth(width - 8))
        content.setMinimumHeight(h)
        self.scroll.setFixedHeight(min(h, self._max_cards))
        self._resize_to_contents()

    def _body_width(self):
        margins = self.box.contentsMargins()
        return self.width() - margins.left() - margins.right() - (7 if self._body_limit is not None else 0)

    def _body_height(self, width):
        height = self.body_box.totalHeightForWidth(width)
        return height if height >= 0 else self.body_box.sizeHint().height()

    def _resize_to_contents(self):
        height = self._body_height(self._body_width())
        self.body_scroll.widget().setMinimumHeight(height)
        self.body_scroll.setFixedHeight(height if self._body_limit is None else min(height, self._body_limit))
        self.box.activate()
        self.adjustSize()

    def fit_available_height(self, available):
        margins = self.box.contentsMargins()
        body_space = max(1, available - margins.top() - margins.bottom()
                         - self.header.sizeHint().height() - self.box.spacing())
        full_width = self.width() - margins.left() - margins.right()
        controls = self._body_height(full_width) - self.scroll.height()
        budget = max(60, min(378, body_space - controls))
        limit = body_space if body_space < controls + 60 else None
        if budget != self._max_cards or limit != self._body_limit:
            self._body_limit = limit
            self.fit_cards(budget)

    def set_busy(self, busy, message="", *, login_pending=False):
        for b in (self.refresh_button, self.import_button, self.scroll):
            b.setEnabled(not busy)
        self.best_button.setEnabled(not busy and bool(self._accounts))
        self.login_button.setText("✕ 取消等待登录" if login_pending else "官方登录新号")
        self.login_button.setIcon(QIcon() if login_pending else self.login_icon)
        self.login_button.setEnabled(login_pending or not busy)
        self.set_feedback(message)

    def set_feedback(self, message):
        self.feedback.setText(message)
        self.feedback.setVisible(bool(message))
        self._resize_to_contents()

    def keyPressEvent(self, e):
        if e.key() == Qt.Key_Escape:
            self.hide()
        else:
            super().keyPressEvent(e)

    def paintEvent(self, event):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        p.setBrush(QColor(PANEL))
        p.setPen(QPen(QColor("#394658"), 1))
        p.drawRoundedRect(QRectF(self.rect()).adjusted(.5, .5, -.5, -.5), 17, 17)


def render_preview(output_png, accounts, telemetry):
    """Compose actual controls with a schematic desktop title bar, without opening a vault."""
    os.environ["QT_QPA_PLATFORM"] = "offscreen"
    app = application()
    current = next((a for a in accounts if a.get("is_current")), None)
    pill = QuotaPillWindow(current)
    popup = QuotaCockpitPopup(accounts, telemetry, docked=True)
    popup.ensurePolished()
    popup.fit_cards(700)
    app.processEvents()
    width = 760
    left = (width - popup.width()) // 2
    top = 77
    height = top + popup.height() + 29
    image = QImage(width * 2, height * 2, QImage.Format_ARGB32_Premultiplied)
    image.setDevicePixelRatio(2)
    image.setDotsPerMeterX(round(192 / .0254))
    image.setDotsPerMeterY(round(192 / .0254))
    image.fill(QColor("#121922"))
    p = QPainter(image)
    try:
        p.setRenderHint(QPainter.Antialiasing)
        g = QLinearGradient(0, 0, width, height)
        g.setColorAt(0, QColor("#263531"))
        g.setColorAt(.48, QColor("#202A33"))
        g.setColorAt(1, QColor("#232536"))
        p.fillRect(QRectF(0, 0, width, height), g)
        # Draw a subdued workspace grid behind the popup for separation on dark displays.
        p.setPen(QPen(QColor(180, 204, 217, 20), 1))
        for x in range(12, width, 16):
            for y in range(80, height, 16):
                p.drawPoint(x, y)
        p.setPen(QPen(QColor("#35404C"), 1))
        p.setBrush(QColor("#151C24"))
        p.drawRoundedRect(QRectF(14.5, 12.5, width-29, 46), 10, 10)
        p.setPen(QPen(QColor("#BDC8D4"), 1.8, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
        line(p, 31, 30, 36, 35)
        line(p, 36, 35, 31, 40)
        line(p, 38, 40, 44, 40)
        p.setFont(font(14, QFont.DemiBold, True))
        p.drawText(QRectF(54, 18, 95, 34), Qt.AlignVCenter, "Codex")
        p.setPen(QPen(QColor("#8795A7"), 1))
        for x in (width-115, width-78, width-41):
            if x == width-115:
                line(p, x-4, 35, x+4, 35)
            elif x == width-78:
                p.setBrush(Qt.NoBrush)
                p.drawRect(QRectF(x-4, 31, 8, 8))
            else:
                line(p, x-4, 31, x+4, 39)
                line(p, x-4, 39, x+4, 31)
        for radius in range(11, 0, -1):
            p.setPen(Qt.NoPen)
            p.setBrush(QColor(0, 0, 0, 4))
            p.drawRoundedRect(QRectF(left - radius, top + 3 - radius,
                                     popup.width() + 2*radius, popup.height() + 2*radius), 17+radius, 17+radius)
        pill.render(p, QPoint(left + popup.width() - pill.width(), 20))
        popup.render(p, QPoint(left, top))
    finally:
        p.end()
    path = Path(output_png)
    path.parent.mkdir(parents=True, exist_ok=True)
    if not image.save(str(path), "PNG"):
        raise OSError("无法保存 PNG 预览图")
    return path


def _tray_icon(account):
    remaining = main_remaining(account or {})
    value = str(remaining) if remaining is not None else "—"
    pix = QPixmap(64, 64)
    pix.fill(Qt.transparent)
    p = QPainter(pix)
    p.setRenderHint(QPainter.Antialiasing)
    p.setPen(Qt.NoPen)
    p.setBrush(QColor("#19392D"))
    p.drawRoundedRect(QRectF(1, 1, 62, 62), 13, 13)
    p.setPen(QColor("#C2FFDA"))
    p.setFont(font(29 if len(value) > 2 else 39, QFont.Bold, True))
    p.drawText(pix.rect(), Qt.AlignCenter, value)
    p.end()
    return QIcon(pix)


def _dock_screen(screens, target):
    monitor = target.monitor_bounds
    native_monitor = QRect(monitor.left, monitor.top, monitor.right - monitor.left,
                           monitor.bottom - monitor.top)
    for screen in screens:
        if target.monitor_name and screen.name().casefold() == target.monitor_name.casefold():
            return screen

    def match(screen):
        # On Windows Qt preserves each screen's native origin and scales its size.
        geometry = screen.geometry()
        native = QRect(geometry.topLeft(), geometry.size() * screen.devicePixelRatio())
        overlap = native.intersected(native_monitor)
        return (overlap.width() * overlap.height(),
                -(native.center() - native_monitor.center()).manhattanLength())

    return max(screens, key=match, default=None)


class _DockCoordinates:
    def __init__(self, screen, target):
        self.origin = screen.geometry().topLeft()
        self.native_origin = (QPoint(target.monitor_bounds.left, target.monitor_bounds.top)
                              if target else self.origin)
        self.scale = screen.devicePixelRatio()

    def logical_rect(self, rect):
        start = (QPoint(rect.left, rect.top) - self.native_origin) / self.scale
        end = (QPoint(rect.right, rect.bottom) - self.native_origin) / self.scale
        return QRect(self.origin + start, QSize(end.x() - start.x(), end.y() - start.y()))

    def native_rect(self, rect):
        start = self.native_origin + (rect.topLeft() - self.origin) * self.scale
        size = rect.size() * self.scale
        return win_dock.Rect(start.x(), start.y(), start.x() + size.width(), start.y() + size.height())


def _place_window(widget, screen, pos, visible, *, native_rect=None, target_hwnd=None, force=False):
    if not visible:
        if widget.isVisible():
            widget.hide()
        return
    size = widget.size()
    handle = widget.windowHandle()
    screen_changed = handle is not None and handle.screen() != screen
    if handle is not None and (screen_changed or force):
        handle.setScreen(screen)
    if force or screen_changed or widget.pos() != pos:
        widget.move(pos)
    was_hidden = not widget.isVisible()
    if was_hidden:
        widget.show()
    # Qt 5 may apply WM_DPICHANGED to the old native size during a cross-screen
    # move. Reapply the intended logical size once the HWND is on its new screen.
    if force or screen_changed or was_hidden:
        widget.windowHandle().resize(size)
    if native_rect is not None:
        if win_dock.check_and_heal_window(int(widget.winId()), target_hwnd, native_rect, force=force):
            handle = widget.windowHandle()
            handle.setScreen(screen)
            widget.move(pos)
            handle.resize(size)
    elif force:
        widget.raise_()


def _guarded_slot(method):
    @wraps(method)
    def guarded(self, *args, **kwargs):
        try:
            return method(self, *args, **kwargs)
        except Exception as exc:
            # Exceptions escaping a PyQt slot can terminate pythonw's event loop.
            self._log_health(method.__name__, type(exc).__name__)
    return guarded


class LiveController(QObject):
    completed = pyqtSignal(object, object, str, int)
    auth_url_ready = pyqtSignal(str)

    def __init__(self, app, floating, should_stop, should_summon=None):
        super().__init__(app)
        from . import accounts_vault, appserver_client, telemetry
        self.vault, self.client, self.telemetry = accounts_vault, appserver_client, telemetry
        self.app = app
        self.floating = floating
        self.should_stop = should_stop
        self.should_summon = should_summon
        self._force_dock = False
        self._summoned = False
        self._last_health = {}
        self.executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="quota-ui")
        self.busy = False
        self.busy_since = None
        self._job_generation = 0
        self.in_dialog = False
        self.resume_popup = False
        self.login_pending = False
        self.cancel_login = threading.Event()
        self.last_notice = ""
        self.closing = False
        self.offset = QPoint(0, 0)
        self.accounts = []
        self.telemetry_data = {}
        self.pill = QuotaPillWindow()
        self.popup = QuotaCockpitPopup([], {})
        self.tray = QSystemTrayIcon(app)
        self.menu = QMenu()
        self.tray.setContextMenu(self.menu)
        self.pill.clicked.connect(self.toggle_popup)
        self.pill.dragged.connect(self.drag)
        self.popup.refresh.connect(self.refresh)
        self.popup.login.connect(self.login)
        self.popup.import_requested.connect(self.import_account)
        self.popup.switch.connect(self.switch)
        self.popup.rename_requested.connect(self.rename_account)
        self.popup.remove_requested.connect(self.remove_account)
        self.tray.activated.connect(self.tray_activated)
        self.completed.connect(self.finish, Qt.QueuedConnection)
        self.auth_url_ready.connect(self.open_login_url, Qt.QueuedConnection)
        self.dock_timer = QTimer(self)
        self.dock_timer.timeout.connect(self.position)
        self.dock_timer.start(50)
        self.redock_timer = QTimer(self)
        self.redock_timer.setSingleShot(True)
        self.redock_timer.timeout.connect(self.position)
        for changed in (app.screenAdded, app.screenRemoved, app.primaryScreenChanged):
            changed.connect(self.screen_changed)
        self.refresh_timer = QTimer(self)
        self.refresh_timer.timeout.connect(self.refresh)
        self.refresh_timer.start(60000)
        self._docked = None
        self.render_tray()
        self.tray.show()
        self.position()
        self.run("正在读取本地账号…", self.load_accounts)

    def _log_health(self, slot, kind):
        key = (slot, kind)
        now = time.monotonic()
        if now - self._last_health.get(key, float("-inf")) < 5:
            return
        self._last_health[key] = now
        stamp = datetime.now().astimezone().isoformat(timespec="seconds")
        # Only internal operation names and exception types enter this file.
        line = f"{stamp} {slot} {kind}\n".encode("ascii", "replace")
        try:
            path = paths.state_dir() / "runtime-health.log"
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("a+b") as log:
                if log.tell() + len(line) > 65536:
                    log.seek(-32768, os.SEEK_END)
                    recent = log.read().partition(b"\n")[2]
                    log.truncate(0)
                    log.write(recent)
                log.write(line)
        except (OSError, RuntimeError):
            pass  # An unavailable state directory must not take down Qt either.

    @pyqtSlot()
    @_guarded_slot
    def screen_changed(self):
        if not self.closing:
            self._force_dock = True
            self._docked = None
            # Reacquire QScreen objects after Qt finishes changing the topology.
            self.redock_timer.start(0)

    def _recover_stalled_job(self):
        if (not self.busy or self.busy_since is None or self.login_pending or self.in_dialog
                or time.monotonic() - self.busy_since <= 45):
            return
        self._job_generation += 1
        retired = self.executor
        self.executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="quota-ui")
        retired.shutdown(wait=False, cancel_futures=True)
        self.busy = False
        self.busy_since = None
        self._log_health("worker", "TimeoutError")
        self.popup.set_busy(False, "后台操作超时，可重新刷新额度。")

    def load_accounts(self):
        self.vault.sync_current_auth()
        return self.vault.list_accounts(), self.telemetry.read_telemetry()

    def refreshed_accounts(self):
        return self.client.refresh_quotas(all_accounts=True), self.telemetry.read_telemetry()

    @_guarded_slot
    def run(self, title, operation):
        if self.busy or self.closing or self.in_dialog:
            return
        self.busy = True
        self.busy_since = time.monotonic()
        self._job_generation += 1
        generation = self._job_generation
        if title != REFRESH_TITLE:
            self.last_notice = ""
        try:
            self.popup.set_busy(True, self.last_notice or title, login_pending=self.login_pending)
            job = self.executor.submit(operation)
        except Exception as exc:
            self.busy = self.login_pending = False
            self.busy_since = None
            self._log_health("run", type(exc).__name__)
            self.popup.set_busy(False, "后台任务启动失败，请重试。")
            return

        def result(job):
            try:
                data = job.result()
            except Exception as exc:
                # Subprocess text and arbitrary exceptions may include credential material.
                detail = str(exc) if isinstance(exc, self.vault.VaultError) else "操作失败，请检查账号或服务连接"
                data = None
            else:
                detail = None
            try:
                self.completed.emit(data, detail, title, generation)
            except RuntimeError:
                pass  # A retired worker can finish after the QObject is destroyed.

        job.add_done_callback(result)

    @_guarded_slot
    def finish(self, data, error, title, generation=None):
        if generation is not None and generation != self._job_generation:
            return
        self.busy = False
        self.busy_since = None
        if title == LOGIN_TITLE:
            self.login_pending = False
            if data is not None:
                data, already_existed = data
                self.last_notice = DUPLICATE_LOGIN_NOTICE if already_existed else "已添加新账号。"
            elif error:
                self.last_notice = str(error)
        if self.closing:
            self.app.quit()
            return
        message = self.last_notice
        if error and str(error) != message:
            message = "\n".join(part for part in (self.last_notice, str(error)) if part)
        self.popup.set_busy(False, message)
        if data is not None:
            self.accounts, self.telemetry_data = data
            current = next((a for a in self.accounts if a.get("is_current")), None)
            self.pill.set_account(current)
            self.popup.set_data(self.accounts, self.telemetry_data)
            self.render_tray()
            self.position()
            if title in {"正在读取本地账号…", "正在导入账号…", LOGIN_TITLE}:
                self.refresh()
        elif self.tray.isVisible():
            self.tray.showMessage("Codex Quota Pilot", str(error), QSystemTrayIcon.Warning, 4500)

    @pyqtSlot()
    @_guarded_slot
    def refresh(self):
        self._recover_stalled_job()
        self.run(REFRESH_TITLE, self.refreshed_accounts)

    def rename_account(self, key):
        if self.busy or self.closing or self.in_dialog:
            return
        account = next((a for a in self.accounts if a["account_key"] == key), None)
        if account is None:
            return
        current_label = account.get("label") or ""
        self.in_dialog = True
        try:
            label, accepted = QInputDialog.getText(self.popup, "修改账号备注", "账号备注", text=current_label)
        finally:
            self.in_dialog = False
        label = label.strip()
        if self.closing or not accepted or label == current_label:
            return

        def save():
            self.vault.set_account_label(key, label)
            return self.vault.list_accounts(), self.telemetry_data

        self.run("正在保存备注…", save)

    def remove_account(self, key):
        if self.busy or self.closing or self.in_dialog:
            return
        account = next((a for a in self.accounts if a["account_key"] == key), None)
        if account is None or account.get("is_current"):
            return

        dialog = RemoveAccountDialog(account_name(account), self.popup)
        self.in_dialog = True
        try:
            confirmed = dialog.exec_() == QDialog.Accepted
        finally:
            self.in_dialog = False
            dialog.deleteLater()
            if not self.closing and self.popup.isVisible():
                self.popup.raise_()
                self.popup.activateWindow()
        if not confirmed or self.closing:
            return

        def remove():
            self.vault.remove_account(key)
            return self.load_accounts()

        self.run("正在移除账号…", remove)

    def login(self):
        if self.login_pending:
            self.cancel_login.set()
            self.popup.login_button.setEnabled(False)
            self.popup.set_feedback("正在取消官方登录…")
            return
        if self.busy or self.closing or self.in_dialog:
            return
        self.cancel_login.clear()
        self.login_pending = True

        def action():
            account = self.vault.isolated_oauth_login(cancel_event=self.cancel_login,
                                                     on_auth_url=self.auth_url_ready.emit)
            return self.load_accounts(), account["already_existed"]

        self.run(LOGIN_TITLE, action)

    def open_login_url(self, url):
        if self.closing or not self.login_pending or self.cancel_login.is_set():
            return
        clipboard = self.app.clipboard()
        try:
            clipboard.setText(url)
            copied = clipboard.text() == url
        except (AttributeError, RuntimeError, OSError):
            copied = False
        try:
            opened = webbrowser.open(url)
        except (webbrowser.Error, OSError):
            opened = False
        if opened and copied:
            message = "已打开浏览器并复制登录链接（可在无痕窗口粘贴登录新号）…"
        elif copied:
            message = "已复制登录链接，请在浏览器无痕窗口粘贴并继续登录。"
        elif opened:
            message = "已打开浏览器，剪贴板暂不可用。可在浏览器中选择要登录的账号。"
        else:
            message = "打开浏览器和复制链接均失败，请取消等待后重试。"
        self.popup.set_feedback(message)

    def import_account(self):
        if self.busy or self.closing or self.in_dialog:
            return
        self.in_dialog = True
        try:
            path, _ = QFileDialog.getOpenFileName(self.popup, "导入 Codex 账号", "", "JSON 文件 (*.json)")
        except (OSError, RuntimeError):
            self.popup.set_feedback("无法打开文件选择窗口，请重试。")
            return
        finally:
            self.in_dialog = False
            if not self.closing and self.popup.isVisible():
                self.popup.raise_()
                self.popup.activateWindow()
        if path and not self.closing:
            def action():
                self.vault.import_auth_file(path)
                return self.load_accounts()
            self.run("正在导入账号…", action)

    def switch(self, key):
        restart = self.popup.restart.isChecked()
        generation = self._job_generation + 1

        def action():
            if key == "best":
                self.client.refresh_quotas(all_accounts=True)
                # The watchdog may have retired this slower lookup. Do not
                # switch credentials after the user has regained control.
                if generation != self._job_generation:
                    return
            self.vault.switch_account(key, restart_desktop=restart)
            return self.load_accounts()
        self.run("正在切换账号…", action)

    def toggle_mode(self):
        self.floating = not self.floating
        self.offset = QPoint()
        self.position()
        self.render_tray()

    @pyqtSlot()
    @_guarded_slot
    def render_tray(self):
        current = next((a for a in self.accounts if a.get("is_current")), None)
        self.tray.setIcon(_tray_icon(current))
        pct = main_remaining(current or {})
        hint = f" · 剩余 {pct}%" if pct is not None else ""
        self.tray.setToolTip("Codex Quota Pilot" + hint)
        self.menu.clear()
        self.menu.addAction("打开额度驾驶舱", self.toggle_popup)
        for a in self.accounts:
            remaining = main_remaining(a)
            text = f"{account_name(a)}  ·  {remaining}%" if remaining is not None else account_name(a) + "  ·  待同步"
            action = self.menu.addAction(text)
            action.setCheckable(True)
            action.setChecked(a.get("is_current", False))
            action.setEnabled(not a.get("is_current", False))
            action.triggered.connect(lambda _, key=a["account_key"]: self.switch(key))
        self.menu.addSeparator()
        self.menu.addAction("刷新全部额度", self.refresh)
        self.menu.addAction("重置顶栏位置", self.reset_position)
        self.menu.addAction("停靠到 Codex 顶栏" if self.floating else "切换为桌面悬浮", self.toggle_mode)
        self.menu.addSeparator()
        self.menu.addAction("退出", self.quit)

    def tray_activated(self, reason):
        if reason == QSystemTrayIcon.Trigger:
            self.toggle_popup()

    def toggle_popup(self):
        if self.popup.isVisible() or self.resume_popup:
            self.resume_popup = False
            self.popup.hide()
        else:
            self.resume_popup = True
            self.position()
            if self.popup.isVisible():
                self.popup.raise_()
                self.popup.activateWindow()

    def drag(self, delta):
        self.offset += delta
        self.position()

    def reset_position(self):
        self.offset = QPoint()
        self._force_dock = True
        self.position()

    @pyqtSlot()
    @_guarded_slot
    def position(self):
        self._recover_stalled_job()
        if self.closing:
            if not self.busy:
                self.app.quit()
            return
        if self.should_stop and self.should_stop():
            self.quit()
            return
        if self.in_dialog:
            return
        if self.should_summon and self.should_summon():
            self.offset = QPoint()
            self.resume_popup = self._summoned = self._force_dock = True
        target = None if self.floating else win_dock.find_codex_window()
        screen = _dock_screen(self.app.screens(), target) if target else self.app.primaryScreen()
        if screen is None:
            return
        safe = screen.availableGeometry()
        width, height = self.pill.width(), self.pill.height()
        coordinates = _DockCoordinates(screen, target)
        if target:
            if target.work:
                safe = coordinates.logical_rect(target.work)
            window = coordinates.logical_rect(target.bounds)
            # Insets track Codex's DPI. Widget sizes are in the companion's Qt units.
            factor = (target.dpi / 96 if target.dpi else coordinates.scale) / coordinates.scale
            right = min(safe.right(), window.right()) + 1 - width
            left = max(safe.left(), min(window.left() + round(245 * factor), right))
            x = max(left, min(window.right() + 1 - width - round(235 * factor) + self.offset.x(), right))
            y = window.top() + round(6 * factor)
        else:
            right = safe.right() + 1 - width
            x = max(safe.left(), min(right - 40 + self.offset.x(), right))
            y = safe.y() + 12
        y = max(safe.top(), min(y + self.offset.y(), safe.bottom() + 1 - height))
        pill_rect = QRect(x, y, width, height)
        if self._docked != bool(target):
            self.popup.set_docked(bool(target))
            self._docked = bool(target)
        below = y <= safe.center().y()
        anchor = y + height + 6 if below else y - 6
        available = safe.bottom() + 1 - anchor - 12 if below else anchor - safe.top() - 12
        self.popup.fit_available_height(available)
        px = max(safe.left(), min(x + width - self.popup.width(), safe.right() + 1 - self.popup.width()))
        popup_rect = QRect(QPoint(px, anchor if below else anchor - self.popup.height()), self.popup.size())

        def obstructed(rect):
            if not target or not target.occluders:
                return False
            native = coordinates.native_rect(rect)
            return any(native.intersects(occ) for occ in target.occluders)

        popup_open = self.popup.isVisible() or self.resume_popup
        # A launcher click explicitly requests the panel even over Explorer.
        # Dismissing it restores the normal title-bar occlusion rules.
        self._summoned = self._summoned and popup_open
        pill_visible = self._summoned or not obstructed(pill_rect)
        popup_visible = popup_open and pill_visible and (self._summoned or not obstructed(popup_rect))
        native = self.app.platformName() == "windows"
        for widget, rect, visible in ((self.pill, pill_rect, pill_visible), (self.popup, popup_rect, popup_visible)):
            _place_window(widget, screen, rect.topLeft(), visible,
                          native_rect=coordinates.native_rect(rect) if native else None,
                          target_hwnd=target.hwnd if target else None, force=self._force_dock)
        self.resume_popup = popup_open and not popup_visible
        self._force_dock = False

    def quit(self):
        self.closing = True
        self.cancel_login.set()
        self.refresh_timer.stop()
        self.redock_timer.stop()
        if not self.busy:
            self.dock_timer.stop()
        self.tray.hide()
        self.popup.hide()
        self.pill.hide()
        if not self.busy:
            self.app.quit()


def run_live(floating=False, should_stop=None, should_summon=None):
    app = application()
    app.setQuitOnLastWindowClosed(False)
    controller = LiveController(app, floating, should_stop, should_summon)
    try:
        return app.exec_()
    finally:
        controller.executor.shutdown(wait=True)
        controller.tray.hide()
