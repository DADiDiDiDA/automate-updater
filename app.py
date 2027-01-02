# -*- coding: utf-8 -*-
"""主窗口与应用入口。"""

from __future__ import annotations

import ctypes
import html
import json
import math
import os
import re
import sys
import threading
import time
import traceback
import winreg

from PySide6.QtCore import QEvent, QPoint, QPointF, QRectF, QSize, Qt, QThread, QTimer, Signal
from PySide6.QtGui import (QColor, QFont, QGuiApplication, QIcon, QLinearGradient, QPainter,
                           QPainterPath, QPen, QPixmap)
from PySide6.QtNetwork import QLocalServer, QLocalSocket
from PySide6.QtWidgets import (QApplication, QFileDialog, QFrame, QHBoxLayout, QLabel,
                               QLineEdit, QListWidget, QListWidgetItem, QMessageBox,
                               QPushButton, QStackedWidget, QVBoxLayout, QWidget)

import core
import autostart
import diag
from backdrop import BACKDROP
from pages import (ChangelogDialog, HomePage, ItemListView, MirrorDialog, NodesDialog,
                   PreserveDialog, SettingsPage, StrategyDialog, StrategyPage, ThemedDialog,
                   VersionDialog, _label)
from theme import GLYPH, THEME, build_qss, glyph_font, qc, rgba, scoped, tint
from tray import TrayIcon
from widgets import NavButton, Toast

# 侧边栏顺序 = 页面栈索引顺序；导航、快捷键、开发截图都按这个定位
_NAV_ORDER = ["home", "programs", "strategy", "settings"]
_NAV_TITLES = {"home": "首页", "programs": "程序", "strategy": "更新策略", "settings": "设置"}

def mode_icon(to_dark: bool) -> QIcon:
    """自绘太阳 / 月亮图标：图标字体缺字时也不会变成怪字符。"""
    color = QColor(THEME.p.text_dim)
    pm = QPixmap(36, 36)
    pm.fill(Qt.transparent)
    p = QPainter(pm)
    p.setRenderHint(QPainter.Antialiasing)
    c = QPointF(18, 18)
    if to_dark:
        outer = QPainterPath()
        outer.addEllipse(QRectF(7, 7, 22, 22))
        cut = QPainterPath()
        cut.addEllipse(QRectF(14, 3, 21, 21))
        p.setPen(Qt.NoPen)
        p.setBrush(color)
        p.drawPath(outer.subtracted(cut))
    else:
        p.setPen(Qt.NoPen)
        p.setBrush(color)
        p.drawEllipse(c, 7.0, 7.0)
        p.setPen(QPen(color, 2.0, Qt.SolidLine, Qt.RoundCap))
        for i in range(8):
            a = i * math.pi / 4
            p.drawLine(QPointF(c.x() + math.cos(a) * 10, c.y() + math.sin(a) * 10),
                       QPointF(c.x() + math.cos(a) * 14, c.y() + math.sin(a) * 14))
    p.end()
    return QIcon(pm)


# ---------------------------------------------------------------- 亚克力模糊

class ACCENT_POLICY(ctypes.Structure):
    _fields_ = [("AccentState", ctypes.c_int), ("AccentFlags", ctypes.c_int),
                ("GradientColor", ctypes.c_uint), ("AnimationId", ctypes.c_int)]


class WINDOWCOMPOSITIONATTRIBDATA(ctypes.Structure):
    _fields_ = [("Attribute", ctypes.c_int), ("Data", ctypes.c_void_p),
                ("SizeOfData", ctypes.c_size_t)]


def _abgr(hex_color: str, alpha: int) -> int:
    c = QColor(hex_color)
    return (alpha << 24) | (c.blue() << 16) | (c.green() << 8) | c.red()


def apply_acrylic(hwnd: int, enabled: bool, tint: str = "#15171C", alpha: int = 0xB4) -> bool:
    """给窗口加亚克力模糊（Win10/11）。返回是否成功。"""
    if sys.platform != "win32":
        return False
    try:
        user32 = ctypes.windll.user32
        set_attr = user32.SetWindowCompositionAttribute
        set_attr.argtypes = [ctypes.c_void_p, ctypes.POINTER(WINDOWCOMPOSITIONATTRIBDATA)]
        policy = ACCENT_POLICY()
        policy.AccentState = 4 if enabled else 0        # 4 = ACRYLICBLURBEHIND
        policy.AccentFlags = 0
        policy.GradientColor = _abgr(tint, alpha if enabled else 0)
        policy.AnimationId = 0
        data = WINDOWCOMPOSITIONATTRIBDATA(19, ctypes.cast(ctypes.pointer(policy), ctypes.c_void_p),
                                          ctypes.sizeof(policy))  # 19 = WCA_ACCENT_POLICY
        set_attr(ctypes.c_void_p(hwnd), ctypes.byref(data))
        return True
    except Exception:
        return False


def set_rounded_corners(hwnd: int) -> None:
    try:
        dwm = ctypes.windll.dwmapi
        pref = ctypes.c_int(2)      # DWMWCP_ROUND
        dwm.DwmSetWindowAttribute(ctypes.c_void_p(hwnd), ctypes.c_int(33),
                                  ctypes.byref(pref), ctypes.sizeof(pref))
    except Exception:
        pass


# ---------------------------------------------------------------- 后台线程

class ScanWorker(QThread):
    item_ready = Signal(object)
    progress = Signal(int, int, str)
    stage = Signal(str)
    finished_all = Signal(list)

    def __init__(self, engine: core.Engine, items):
        super().__init__()
        self.engine = engine
        self.items = items

    def run(self):
        state = [0, len(self.items)]      # 已完成数 / 总数，供重试提示复用

        def on_progress(done, total, it):
            state[0], state[1] = done, total
            self.progress.emit(done, total, it.name)

        def on_retry(it, nth, total_retries):
            delays = core.SCAN_RETRY_DELAYS
            sec = delays[nth - 1] if 0 < nth <= len(delays) else 2.0
            # 复用进度行显示重试，不重置已完成计数
            self.progress.emit(state[0], state[1],
                               f"{it.name} 检查失败，{sec:.0f} 秒后重试（{nth}/{total_retries}）")

        try:
            # 每天一次的准备工作：内置加速地址测速 → 拉社区节点 → 全量测速。
            # 当天已经做过就立刻返回，不会每次开程序都重跑一遍。
            try:
                self.engine.daily_bootstrap(progress=lambda m: self.stage.emit(m))
            except Exception:
                pass
            self.engine.scan_all(
                self.items,
                on_item=lambda it: self.item_ready.emit(it),
                on_progress=on_progress,
                on_retry=on_retry,
            )
        except Exception as e:
            # v1.6.65：线程内未预期异常写入 crash.log，并把仍在「检查中」的条目标错，
            # 不让界面停在半途状态（finished_all 仍由 finally 发出让主窗口收尾）
            _write_crash_text("扫描线程异常：%s\n%s" % (e, traceback.format_exc()))
            for it in self.items:
                try:
                    if getattr(it, "scanning", False):
                        it.scanning = False
                        it.status = "error"
                        it.detail = "扫描异常：%s" % e
                except Exception:
                    pass
        finally:
            self.finished_all.emit(self.items)


class UpdateWorker(QThread):
    item_started = Signal(object)
    item_progress = Signal(object, float)
    item_done = Signal(object)
    finished_all = Signal(list)

    def __init__(self, engine: core.Engine, items):
        super().__init__()
        self.engine = engine
        self.items = items

    def run(self):
        last_emit = [0.0]
        peak = {}          # 每个程序已到达的最高进度：换源重下也不会让进度条往后退

        def on_prog(item, progress, msg=None):
            # 阶段/线路提示（解压中、下载中 · 当前线路）要立刻显示；
            # 纯进度刷新限流，避免每个 256KB 数据块都把两个列表重绘一遍
            key = getattr(item, "key", id(item))
            progress = max(progress, peak.get(key, 0.0))
            peak[key] = progress
            now = time.monotonic()
            if msg or progress >= 1.0 or now - last_emit[0] >= 0.12:
                last_emit[0] = now
                self.item_progress.emit(item, progress)

        done_ids = set()
        try:
            for it in self.items:
                if self.engine.cancel.is_set():
                    it.detail = "已取消"
                    break
                self.item_started.emit(it)
                res = self.engine.update_item(it, on_progress=on_prog)
                done_ids.add(getattr(res, "key", id(res)))
                self.item_done.emit(res)
        except Exception as e:
            # v1.6.65：更新线程异常写入 crash.log，未处理完的条目标错并通知界面
            _write_crash_text("更新线程异常：%s\n%s" % (e, traceback.format_exc()))
            for it in self.items:
                try:
                    if getattr(it, "key", id(it)) in done_ids:
                        continue
                    it.state = "failed"
                    it.status = "error"
                    it.detail = "更新异常：%s" % e
                    self.item_done.emit(it)
                except Exception:
                    pass
        finally:
            self.finished_all.emit(self.items)


class UndoWorker(QThread):
    """撤销上次更新：把最近一次备份还原回程序目录。"""

    done = Signal(object)

    def __init__(self, engine: core.Engine, item):
        super().__init__()
        self.engine = engine
        self.item = item

    def run(self):
        try:
            res = self.engine.undo_update(
                self.item, on_progress=lambda i, p, m=None: None)
        except Exception as e:
            self.item.state = "failed"
            self.item.status = "error"
            self.item.detail = f"撤销异常：{type(e).__name__}: {e}"
            res = self.item
        finally:
            self.done.emit(res)


class UndoAllWorker(QThread):
    """一键回滚上一版（v1.6.57）：逐个把有备份的程序还原到更新前状态。"""

    item_done = Signal(object)
    done = Signal(list)

    def __init__(self, engine: core.Engine, items):
        super().__init__()
        self.engine = engine
        self.items = items

    def run(self):
        try:
            results = self.engine.undo_many(
                self.items, on_item=lambda res: self.item_done.emit(res))
        except Exception as e:
            results = []
            for it in self.items:
                it.state = "failed"
                it.status = "error"
                it.detail = f"回滚异常：{type(e).__name__}: {e}"
                results.append(it)
        finally:
            self.done.emit(results)




class MirrorWorker(QThread):
    """并发测速所有镜像。"""

    done = Signal(list, str)

    def __init__(self, engine: core.Engine):
        super().__init__()
        self.engine = engine

    def run(self):
        try:
            ranked = self.engine.measure_mirrors()
            self.done.emit(ranked, "")
        except Exception as e:
            self.done.emit([], f"{type(e).__name__}: {e}")


class NodesSyncWorker(QThread):
    """后台抓取社区加速节点，别卡住界面。"""

    done = Signal(list, str)

    def __init__(self, engine: core.Engine, force: bool = True):
        super().__init__()
        self.engine = engine
        self.force = force

    def run(self):
        try:
            nodes, err, _ = self.engine.sync_nodes(force=self.force)
            self.done.emit(nodes, err)
        except Exception as e:
            self.done.emit([], f"{type(e).__name__}: {e}")


# ---------------------------------------------------------------- 窗口按钮

class WinBtn(QPushButton):
    """自绘的窗口按钮（最小化 / 最大化 / 还原 / 关闭）。

    不用图标字体，避免不同系统上字形错位或显示成方块。
    """

    def __init__(self, kind: str, tip: str, parent=None):
        super().__init__(parent)
        self.kind = kind
        self.setToolTip(tip)
        self.setCursor(Qt.PointingHandCursor)
        self.setFixedSize(38, 28)
        self.setFlat(True)
        self.setFocusPolicy(Qt.NoFocus)
        self._hover = False

    def set_kind(self, kind: str) -> None:
        if kind != self.kind:
            self.kind = kind
            self.update()

    def enterEvent(self, e):
        self._hover = True
        self.update()

    def leaveEvent(self, e):
        self._hover = False
        self.update()

    def paintEvent(self, e):
        p = THEME.p
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        r = QRectF(self.rect()).adjusted(1, 1, -1, -1)
        path = QPainterPath()
        path.addRoundedRect(r, 6, 6)
        if self._hover:
            if self.kind == "close":
                painter.fillPath(path, qc(p.danger, 0.92))
            else:
                painter.fillPath(path, qc("#FFFFFF" if p.dark else "#000000", 0.10))
        if self._hover and self.kind == "close":
            col = QColor("#FFFFFF")
        else:
            col = QColor(p.text if self._hover else p.text_dim)
        pen = QPen(col, 1.15)
        pen.setCapStyle(Qt.RoundCap)
        pen.setJoinStyle(Qt.RoundJoin)
        painter.setPen(pen)
        painter.setBrush(Qt.NoBrush)
        cx = r.center().x()
        cy = r.center().y()
        s = 4.2
        if self.kind == "min":
            painter.drawLine(QPointF(cx - s, cy + 0.6), QPointF(cx + s, cy + 0.6))
        elif self.kind == "max":
            painter.drawRect(QRectF(cx - s, cy - s, s * 2, s * 2))
        elif self.kind == "restore":
            painter.drawRect(QRectF(cx - s + 1.8, cy - s - 0.8, s * 2 - 1.8, s * 2 - 1.8))
            painter.drawRect(QRectF(cx - s - 0.8, cy - s + 1.8, s * 2 - 1.8, s * 2 - 1.8))
        elif self.kind == "close":
            painter.drawLine(QPointF(cx - s, cy - s), QPointF(cx + s, cy + s))
            painter.drawLine(QPointF(cx + s, cy - s), QPointF(cx - s, cy + s))
        painter.end()


# ---------------------------------------------------------------- 绑定仓库对话框

class BindDialog(ThemedDialog):
    def __init__(self, parent, name: str, current: str = ""):
        super().__init__(parent, "绑定 GitHub 仓库", 440)
        self.body.addWidget(_label(f"为「{name}」指定 GitHub 仓库", 13, "text", bold=True))
        self.body.addWidget(_label("格式：owner/repo，例如 MAA1999/M9A；之后会自动读取它的最新 Release",
                                   11, "text_muted", wrap=True))
        self.edit = QLineEdit(current)
        self.edit.setPlaceholderText("owner/repo")
        self.edit.setMinimumHeight(32)
        self.body.addWidget(self.edit)
        row = QHBoxLayout()
        row.addStretch(1)
        c = QPushButton("取消")
        c.setObjectName("ghost")
        c.setCursor(Qt.PointingHandCursor)
        c.setFixedHeight(32)
        c.clicked.connect(self.reject)
        ok = QPushButton("保存")
        ok.setObjectName("primary")
        ok.setCursor(Qt.PointingHandCursor)
        ok.setFixedHeight(32)
        ok.clicked.connect(self.accept)
        row.addWidget(c)
        row.addWidget(ok)
        self.body.addLayout(row)

    def value(self) -> str:
        return self.edit.text().strip().strip("/")


# ---------------------------------------------------------------- 下载文件筛选

def _fmt_size(n: int) -> str:
    n = int(n or 0)
    if n >= 1024 ** 3:
        return f"{n / 1024 ** 3:.2f} GB"
    if n >= 1024 ** 2:
        return f"{n / 1024 ** 2:.1f} MB"
    if n >= 1024:
        return f"{n / 1024:.0f} KB"
    return f"{n} B"


class AssetDialog(ThemedDialog):
    """指定从 Release 里下载哪一个文件：列表点选，或用正则长期筛选。

    优先级由 core.pick_asset 决定：**用户正则 > 列表选中的文件 > 自动规则**。
    同一个 release 同时提供 -full / -slim / -debug 时，光靠「体积最大」很容易猜错，
    所以扫描到多个候选会先把程序标成「待选择」，由这里让用户定。
    """

    def __init__(self, parent, name: str, options=None, pattern: str = "",
                 picked: str = ""):
        super().__init__(parent, "下载文件筛选", 600)
        p = THEME.p
        self.options = [o for o in (options or []) if o.get("name")]
        self.body.addWidget(_label(f"「{name}」要从 Release 里下载哪个文件？", 13, "text",
                                   bold=True))
        self.body.addWidget(_label(
            "填了正则就一定用正则（严格匹配，匹配不到会直接报错，不会乱选别的包）；"
            "正则留空则用下面列表中选中的文件；两者都没有时自动挑体积最大的 Windows 包。",
            11, "text_muted", wrap=True))

        self.lst = None
        if self.options:
            self.lst = QListWidget()
            # 固定高度：候选少时不留大片空白，多了就在列表内滚动
            self.lst.setFixedHeight(max(74, min(196, 36 * len(self.options) + 12)))
            for a in self.options:
                item = QListWidgetItem(f"{a['name']}    ·    {_fmt_size(a.get('size'))}")
                item.setData(Qt.UserRole, a["name"])
                self.lst.addItem(item)
                if picked and a["name"] == picked:
                    self.lst.setCurrentItem(item)
            if self.lst.currentItem() is None:
                self.lst.setCurrentRow(0)
            # QListWidget 的 viewport 默认仍用调色板底色（深色主题下会是一块白），
            # 只写 background:transparent 不够，必须连 viewport 一起透明
            self.lst.setFrameShape(QFrame.NoFrame)
            self.lst.viewport().setAutoFillBackground(False)
            scoped(self.lst, (
                f"QListWidget{{background:transparent;border:1px solid {rgba(p.text, 0.14)};"
                f"border-radius:{p.radius_btn}px;outline:none;padding:4px;}}"
                f"QListWidget QWidget{{background:transparent;}}"
                f"QListWidget::item{{color:{p.text};padding:7px 8px;border-radius:6px;}}"
                f"QListWidget::item:hover{{background:{rgba(p.text, 0.06)};}}"
                f"QListWidget::item:selected{{background:{rgba(p.accent, 0.28)};"
                f"color:{p.text};}}"))
            self.body.addWidget(self.lst)
        else:
            self.body.addWidget(_label("这次没拿到候选清单（可先点「重新检查」），"
                                       "也可以只填正则。", 11, "text_dim", wrap=True))

        cap = _label("下载文件筛选（正则）", 12, "text", bold=True)
        self.body.addWidget(cap)
        self.pattern_edit = QLineEdit(pattern)
        self.pattern_edit.setPlaceholderText(r"例如 MAA-v.*-win-x64\.zip$")
        self.pattern_edit.setMinimumHeight(32)
        self.body.addWidget(self.pattern_edit)
        self.hint = _label("", 11, "text_muted", wrap=True)
        self.body.addWidget(self.hint)
        self.pattern_edit.textChanged.connect(self._refresh_hint)
        self._refresh_hint()
        self.add_footer()

    def _refresh_hint(self) -> None:
        pat = self.pattern_edit.text().strip()
        if not pat:
            self.hint.setText("留空：使用上面选中的文件（未选则自动挑体积最大的 Windows 包）")
            return
        try:
            rx = re.compile(pat, re.I)
        except Exception as e:
            self.hint.setText(f"正则无效：{e}")
            return
        if not self.options:
            self.hint.setText("正则已填写，下次检查时生效")
            return
        hit = [a["name"] for a in self.options if rx.search(a["name"])]
        self.hint.setText(
            f"匹配到 {len(hit)} 个：{'、'.join(hit[:3])}{'…' if len(hit) > 3 else ''}"
            if hit else "没有文件匹配这个正则，更新时会直接报错")

    def values(self):
        """返回 (模式, 正则, 选中文件名)；正则非法时返回 None。"""
        pat = self.pattern_edit.text().strip()
        if pat:
            try:
                re.compile(pat)
            except Exception:
                return None
            return ("pattern", pat, "")
        if self.lst is not None and self.lst.currentItem() is not None:
            return ("pick", "", str(self.lst.currentItem().data(Qt.UserRole)))
        return ("auto", "", "")


# ---------------------------------------------------------------- 主窗口

class MainWindow(QWidget):
    def __init__(self, start_hidden: bool = False, cli: dict | None = None):
        super().__init__()
        self.cfg = core.load_config()
        # 命令行指令：--check / --update / --notify / --quit-after / --show。
        # 单实例转发来的指令统一进 _cli_queue，由 _submit_cli() 排队，不覆盖正在跑的那条。
        self._cli_queue: list[dict] = [dict(cli)] if cli else []
        self._cli_run: dict = {}
        self._cli_active = False
        self._cli_wait_update = False
        self._cli_summary: dict = {}
        self._cli_quit_pending = False
        THEME.set_preset(self.cfg.get("ui", {}).get("preset", "acrylic"))
        THEME.set_mode(self.cfg.get("ui", {}).get("theme", "auto"))
        THEME.set_blur(bool(self.cfg.get("ui", {}).get("blur", True)))

        self.engine = core.Engine(self.cfg)
        self.items: list[core.Item] = []
        self.scan_worker = None
        self.update_worker = None
        self.tray: TrayIcon | None = None
        self._silent_scan = start_hidden
        self._last_upd_sig = None   # 上次弹过通知的待更新名单，避免重复弹窗
        self._pending_updates: list = []   # 更新任务运行中点「更新」的待更新队列
        self._undo_worker = None
        self._undo_all_worker = None      # 一键回滚上一版（v1.6.57）
        self._background_update = start_hidden
        self._quitting = False
        self._dragging = False
        self._drag_pos = QPoint()
        self._bg = None
        self._bg_timer = QTimer(self)
        self._bg_timer.setSingleShot(True)
        self._bg_timer.timeout.connect(self._rebuild_backdrop)

        self.setWindowTitle(core.APP_NAME)
        self.setWindowFlags(Qt.FramelessWindowHint | Qt.Window | Qt.WindowMinMaxButtonsHint)
        if os.environ.get("AM_TOPMOST") == "1":
            self.setWindowFlag(Qt.WindowStaysOnTopHint, True)
        self.setAttribute(Qt.WA_TranslucentBackground, True)
        # 最小尺寸按屏幕可用区自适应：高分屏 150% 缩放时逻辑分辨率可能只有 910×490，
        # 写死 1120×690 会让窗口超出屏幕、按钮点不到
        screen = QGuiApplication.primaryScreen()
        avail = screen.availableGeometry() if screen else None
        min_w = min(1120, max(760, int(avail.width() * 0.92))) if avail else 1120
        min_h = min(690, max(520, int(avail.height() * 0.88))) if avail else 690
        self.setMinimumSize(min_w, min_h)
        geo = (self.cfg.get("ui") or {}).get("geometry") or []
        # 几何数组被写坏（含 null / 字符串）时裸 int() 抛异常会让窗口构建失败、
        # 程序打不开。取不到有效四元组就退回默认尺寸。
        xywh = None
        if isinstance(geo, (list, tuple)) and len(geo) == 4:
            try:
                xywh = tuple(int(v) for v in geo)
            except (TypeError, ValueError, OverflowError):
                xywh = None
        if xywh is not None:
            x, y, w, h = xywh
            if avail:
                # 拔掉副屏后旧坐标可能整个落在屏幕外，先夹回当前屏幕
                w = max(min_w, min(w, avail.width()))
                h = max(min_h, min(h, avail.height()))
                x = max(avail.left(), min(x, avail.right() - w + 1))
                y = max(avail.top(), min(y, avail.bottom() - h + 1))
            self.setGeometry(x, y, w, h)
        else:
            self.resize(1180, 790)

        self._build_ui()
        self._sync_system_theme()
        self._apply_theme()
        QGuiApplication.styleHints().colorSchemeChanged.connect(self._on_system_scheme)
        # 启动防闪烁（v1.6.67）：在窗口可见之前就预建原生窗口（winId）、
        # 应用圆角 / DWM 亚克力属性并渲染背景快照——show() 的第一帧直接是
        # 终态，不再出现「纯色底 → 切属性 → 再画背景」的多重闪变
        self._update_background()
        self._bg_ready = True

        self.toast = Toast(self)
        start_page = os.environ.get("AM_PAGE", "").strip()
        if start_page in _NAV_ORDER:
            self._on_nav(start_page)
        if os.environ.get("AM_EXPAND_NOTIFY") == "1":
            self.page_settings.notify_card.set_open(True)
        self._init_tray()
        self._init_scheduler()
        shot = os.environ.get("AM_SHOT", "").strip()
        if shot:
            QTimer.singleShot(2600, lambda: self._dev_shot(shot))
        first_cli = self._cli_queue[0] if self._cli_queue else {}
        if first_cli.get("check") or first_cli.get("update") or first_cli.get("notify"):
            # 带任务指令时不能再走「今天已检查就跳过」的启动流程：计划任务要的是
            # 每次都真的查一遍（--notify 单独使用则直接播报当前缓存的结论）。
            QTimer.singleShot(300, self._run_cli_action)
        elif not start_hidden:
            QTimer.singleShot(600, lambda: self._startup_check(silent=False))
        else:
            # 后台启动：稍等片刻再静默检查，避免和开机时的磁盘/网络高峰抢资源
            QTimer.singleShot(4000, lambda: self._startup_check(silent=True))

    # ---------- UI ----------
    def _build_ui(self) -> None:
        root = QHBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        # 侧边栏
        self.side = QWidget(self)
        self.side.setFixedWidth(226)
        sl = QVBoxLayout(self.side)
        sl.setContentsMargins(14, 14, 10, 14)
        sl.setSpacing(4)

        brand = QWidget()
        bl = QHBoxLayout(brand)
        bl.setContentsMargins(6, 6, 6, 10)
        bl.setSpacing(10)
        self.logo = QLabel()
        self.logo.setFixedSize(30, 30)
        bl.addWidget(self.logo)
        bcol = QVBoxLayout()
        bcol.setSpacing(0)
        self.brand_name = QLabel(core.APP_NAME)
        f = QFont("Microsoft YaHei UI")
        f.setPixelSize(13)
        f.setWeight(QFont.DemiBold)
        self.brand_name.setFont(f)
        self.brand_ver = QLabel(f"v{core.APP_VERSION}")
        f2 = QFont("Microsoft YaHei UI")
        f2.setPixelSize(11)
        self.brand_ver.setFont(f2)
        bcol.addWidget(self.brand_name)
        bcol.addWidget(self.brand_ver)
        bl.addLayout(bcol)
        bl.addStretch(1)
        sl.addWidget(brand)
        for w in [brand] + brand.findChildren(QWidget):
            w.installEventFilter(self)

        self.nav_group = []
        self.nav_home = NavButton("home", "home", "首页")
        self.nav_progs = NavButton("programs", "apps", "程序")
        self.nav_strategy = NavButton("strategy", "restore", "更新策略")
        self.nav_settings = NavButton("settings", "settings", "设置")
        # 侧边栏顺序 = 页面栈索引顺序，_on_nav 用 _NAV_ORDER 定位
        for btn in (self.nav_home, self.nav_progs, self.nav_strategy, self.nav_settings):
            btn.clicked.connect(self._on_nav)
            self.nav_group.append(btn)
            sl.addWidget(btn)

        sl.addStretch(1)

        self.side_status = QLabel("")
        fs = QFont("Microsoft YaHei UI")
        fs.setPixelSize(11)
        self.side_status.setFont(fs)
        self.side_status.setTextFormat(Qt.RichText)
        self.side_status.setWordWrap(True)
        self.side_status.setContentsMargins(10, 0, 6, 4)
        sl.addWidget(self.side_status)

        self.theme_btn = QPushButton("切换明暗")
        self.theme_btn.setObjectName("ghost")
        self.theme_btn.setCursor(Qt.PointingHandCursor)
        self.theme_btn.setIconSize(QSize(16, 16))
        self.theme_btn.setFixedHeight(32)
        self.theme_btn.clicked.connect(self._toggle_quick_theme)
        sl.addWidget(self.theme_btn)

        root.addWidget(self.side)

        # 右侧
        right = QWidget()
        rl = QVBoxLayout(right)
        rl.setContentsMargins(0, 0, 0, 0)
        rl.setSpacing(0)

        self.header = QWidget()
        self.header.setFixedHeight(46)
        self.header.setMouseTracking(True)
        hl = QHBoxLayout(self.header)
        hl.setContentsMargins(22, 6, 6, 0)      # 右侧只留 6px，按钮贴住右上角
        hl.setSpacing(2)
        self.page_title = QLabel("首页")
        fpt = QFont("Microsoft YaHei UI")
        fpt.setPixelSize(15)
        fpt.setWeight(QFont.DemiBold)
        self.page_title.setFont(fpt)
        hl.addWidget(self.page_title)
        hl.addStretch(1)

        self.btn_min = WinBtn("min", "最小化")
        self.btn_max = WinBtn("max", "最大化")
        self.btn_close = WinBtn("close", "关闭")
        for b in (self.btn_min, self.btn_max, self.btn_close):
            hl.addWidget(b, 0, Qt.AlignTop)
        self.btn_min.clicked.connect(self.showMinimized)
        self.btn_max.clicked.connect(self._toggle_max)
        self.btn_close.clicked.connect(self.close)
        rl.addWidget(self.header)
        for w in [self.header, self.page_title]:
            w.installEventFilter(self)

        self.stack = QStackedWidget()
        self.stack.setContentsMargins(0, 0, 0, 0)
        rl.addWidget(self.stack, 1)
        root.addWidget(right, 1)

        # 页面
        self.page_home = HomePage()
        self.page_home.scan_requested.connect(self.start_scan)
        self.page_home.cancel_requested.connect(self.cancel_tasks)
        self.page_home.update_all.connect(self.update_all)
        self.page_home.row_update.connect(self.update_one)
        self.page_home.row_redownload.connect(self.redownload_one)
        self.page_home.row_open.connect(self.open_item_folder)
        self.page_home.row_bind.connect(self.bind_repo)
        self.page_home.row_exclude.connect(self.exclude_item)
        self.page_home.row_repo.connect(self.open_item_repo)
        self.page_home.row_mark.connect(self.mark_version)
        self.page_home.row_undo.connect(self.undo_update)
        self.page_home.rollback_all.connect(self.rollback_all)
        self.page_home.set_rollback_provider(self._rollback_count)
        self.page_home.row_skip.connect(self.toggle_skip_version)
        self.page_home.row_preserve.connect(self.edit_preserve)
        self.page_home.row_asset.connect(self.edit_asset)
        self.page_home.row_strategy.connect(self.edit_strategy)

        self.page_progs = QWidget()
        pl = QVBoxLayout(self.page_progs)
        pl.setContentsMargins(22, 4, 22, 18)
        self.progs_header = _label("所有程序", 17, "text", bold=True)
        pl.addWidget(self.progs_header)
        pl.addWidget(_label("双击一行可打开所在文件夹；右键可绑定仓库、标记版本、下载文件筛选或排除", 12, "text_muted"))
        pl.addSpacing(8)
        self.progs_list = ItemListView()
        self.progs_list.row_update.connect(self.update_one)
        self.progs_list.row_redownload.connect(self.redownload_one)
        self.progs_list.row_open.connect(self.open_item_folder)
        self.progs_list.row_bind.connect(self.bind_repo)
        self.progs_list.row_exclude.connect(self.exclude_item)
        self.progs_list.row_repo.connect(self.open_item_repo)
        self.progs_list.row_mark.connect(self.mark_version)
        self.progs_list.row_undo.connect(self.undo_update)
        self.progs_list.row_skip.connect(self.toggle_skip_version)
        self.progs_list.row_preserve.connect(self.edit_preserve)
        self.progs_list.row_asset.connect(self.edit_asset)
        self.progs_list.row_strategy.connect(self.edit_strategy)
        pl.addWidget(self.progs_list, 1)

        ui = self.cfg.get("ui") or {}
        for lv in (self.page_home.list, self.progs_list):
            lv.set_prior(ui.get("prior", "update"))
            lv.set_sort(ui.get("sort", "name"))
            lv.sort_changed.connect(self._on_sort_changed)
            lv.prior_changed.connect(self._on_prior_changed)

        self.page_strategy = StrategyPage(self.cfg)
        self.page_strategy.config_changed.connect(self._save_cfg)
        self.page_strategy.config_changed.connect(self._sync_item_modes)
        self.page_strategy.goto_programs.connect(lambda: self._on_nav("programs"))
        self.page_strategy.set_items(getattr(self, "items", []) or [])

        self.page_settings = SettingsPage(self.cfg)
        self._wire_settings(self.page_settings)

        for page in (self.page_home, self.page_progs, self.page_strategy, self.page_settings):
            wrap = QWidget()
            wl = QVBoxLayout(wrap)
            wl.setContentsMargins(22, 4, 18, 18)
            wl.addWidget(page)
            self.stack.addWidget(wrap)
        self._page_wraps = [self.stack.widget(i) for i in range(self.stack.count())]

        self.nav_home.set_active(True)
        self._update_brand()

        # 键盘快捷键：Ctrl+1/2/3/4 切页，F5 重新检查
        from PySide6.QtGui import QKeySequence, QShortcut
        for key, seq in (("home", "Ctrl+1"), ("programs", "Ctrl+2"),
                         ("strategy", "Ctrl+3"), ("settings", "Ctrl+4")):
            sc = QShortcut(QKeySequence(seq), self)
            sc.activated.connect(lambda k=key: self._on_nav(k))
        QShortcut(QKeySequence("F5"), self).activated.connect(self.start_scan)

    def _wire_settings(self, page: SettingsPage) -> None:
        page.theme_changed.connect(self._apply_theme)
        page.roots_changed.connect(self._on_roots_changed)
        page.config_changed.connect(self._save_cfg)
        page.autostart_requested.connect(self._set_autostart)
        page.mirror_probe_requested.connect(self._probe_mirrors)
        page.mirror_manage_requested.connect(self._manage_mirrors)
        page.nodes_sync_requested.connect(lambda: self._sync_nodes(force=True))
        page.nodes_view_requested.connect(self._view_nodes)
        page.proxy_changed.connect(self._on_proxy_changed)
        page.mirrors_changed.connect(self._on_mirrors_changed)
        page.changelog_requested.connect(self._view_changelog)
        page.bindings_export_requested.connect(self._export_bindings)
        page.bindings_import_requested.connect(self._import_bindings)

    def _export_bindings(self) -> None:
        """设置 → 程序绑定 → 导出：把绑定关系保存为 JSON 文件。"""
        path, _ = QFileDialog.getSaveFileName(
            self, "导出程序绑定配置",
            os.path.join(os.path.expanduser("~"), "Desktop", "au_bindings.json"),
            "绑定配置 (*.json)")
        if not path:
            return
        if not path.lower().endswith(".json"):
            path += ".json"
        obj = core.export_bindings(self.cfg)
        try:
            with open(path, "w", encoding="utf-8") as f:
                json.dump(obj, f, ensure_ascii=False, indent=2)
        except OSError as e:
            QMessageBox.warning(self, "导出失败", f"无法写入文件：\n{e}")
            return
        n = len(obj["data"]["programs"])
        self.toast.show_text(f"已导出 {n} 个程序绑定 → {path}")

    def _import_bindings(self) -> None:
        """设置 → 程序绑定 → 导入：从 JSON 文件合并绑定关系。"""
        path, _ = QFileDialog.getOpenFileName(
            self, "导入程序绑定配置", "", "绑定配置 (*.json);;所有文件 (*)")
        if not path:
            return
        try:
            with open(path, "r", encoding="utf-8") as f:
                obj = json.load(f)
            counts = core.apply_bindings(self.cfg, obj)
        except (OSError, ValueError, json.JSONDecodeError) as e:
            QMessageBox.warning(self, "导入失败", str(e) if str(e) else "文件无法解析")
            return
        core.save_config(self.cfg)
        self._sync_item_modes()
        parts = [f"{counts['programs']} 个程序绑定"]
        if counts.get("manual_versions"):
            parts.append(f"{counts['manual_versions']} 个手动版本")
        if counts.get("install_mode_map"):
            parts.append(f"{counts['install_mode_map']} 个安装策略")
        if counts.get("preserve_map"):
            parts.append(f"{counts['preserve_map']} 个保留名单")
        if counts.get("delete_policy_map"):
            parts.append(f"{counts['delete_policy_map']} 个删除方式")
        if QMessageBox.question(
                self, "导入完成",
                "已合并：" + "、".join(parts) + "。\n\n"
                "新绑定会在下次扫描时生效，是否立即重新扫描？") == QMessageBox.Yes:
            self.start_scan()

    def _view_changelog(self) -> None:
        """设置 → 关于 → 版本日志：显示随程序打包的 update.md。"""
        text = ""
        for p in (resource_path("update.md"),
                  os.path.join(os.path.dirname(resource_path("app.py")), "update.md")):
            try:
                with open(p, "r", encoding="utf-8") as f:
                    text = f.read()
                break
            except Exception:
                continue
        ChangelogDialog(self, text).exec()

    def _on_mirrors_changed(self) -> None:
        # 镜像总开关/每日测速开关变了：清掉缓存镜像，下次检查按新设置重新走
        self.engine.mirror = None
        self._refresh_net_info()

    def _probe_mirrors(self) -> None:
        """设置页「立即测速」：后台线程并发测速所有镜像。"""
        if getattr(self, "_probe_worker", None) and self._probe_worker.isRunning():
            return
        self._probe_worker = MirrorWorker(self.engine)
        self._probe_worker.done.connect(self._on_mirror_probed)
        self._probe_worker.start()

    def _on_mirror_probed(self, ranked, error) -> None:
        self.toast.show_text(f"镜像测速完成，可用 {len(ranked)} 个" if ranked
                             else "所有镜像都没有响应", ok=bool(ranked))
        if hasattr(self, "page_settings"):
            self.page_settings.set_mirror_results(ranked, error)
            self.page_settings.set_network_info(self._net_text.replace("\n", "　|　"))
        if self.tray is not None:
            n_upd, n_prob = core.item_counts(self.items)
            self.tray.set_tooltip(self.engine.records.get("last_scan", ""),
                                  n_upd, n_prob)
        self._refresh_net_info()

    def _sync_nodes(self, force: bool = True) -> None:
        """立即同步社区加速节点（设置页按钮 / 镜像对话框）。"""
        if getattr(self, "_nodes_worker", None) and self._nodes_worker.isRunning():
            return
        self._nodes_worker = NodesSyncWorker(self.engine, force)
        self._nodes_worker.done.connect(self._on_nodes_synced)
        self._nodes_worker.start()

    def _on_nodes_synced(self, nodes, error) -> None:
        self._save_cfg()
        self.engine.mirror = None        # 候选变了，下次检查重新测速
        if hasattr(self, "page_settings"):
            self.page_settings.set_nodes_info()
        dlg = getattr(self, "_mirror_dlg", None)
        if dlg is not None:
            try:
                dlg.set_nodes_info()
            except RuntimeError:
                pass
        ndlg = getattr(self, "_nodes_dlg", None)
        if ndlg is not None:
            try:
                ndlg.set_nodes_info()
            except RuntimeError:
                pass
        if error:
            self.toast.show_text(f"节点同步失败：{error[:70]}", ok=False)
        else:
            self.toast.show_text(f"已同步 {len(nodes)} 个社区加速节点，下次测速生效")

    def _view_nodes(self) -> None:
        """设置页「社区加速节点 · 查看…」：列出全部节点与当天测速明细（只读）。"""
        dlg = NodesDialog(self, self.cfg)
        dlg.sync_requested.connect(lambda: self._sync_nodes(force=True))
        self._nodes_dlg = dlg
        try:
            dlg.exec()
        finally:
            self._nodes_dlg = None

    def _manage_mirrors(self) -> None:
        """设置页「镜像地址 · 管理」：按测速结果排序展示，可增删 / 同步节点。"""
        mcfg = self.cfg.setdefault("mirrors", {})
        dlg = MirrorDialog(self, [x for x in (mcfg.get("list") or [])
                                  if isinstance(x, str)], mcfg.get("chosen") or "",
                           ranking=mcfg.get("ranking") or [], cfg=self.cfg)
        dlg.sync_requested.connect(lambda: self._sync_nodes(force=True))
        self._mirror_dlg = dlg
        if not dlg.exec():
            self._mirror_dlg = None
            return
        self._mirror_dlg = None
        before = len(mcfg.get("list") or [])
        left = core.set_mirrors(self.cfg, dlg.values())
        mcfg["ranking_sig"] = ""             # 候选变了，下次检查重新测速
        self.engine.mirror = None
        self._save_cfg()
        if hasattr(self, "page_settings"):
            self.page_settings.refresh_mirror_row()
        self._refresh_net_info()
        added = len(left) - before
        tail = "；下次检查 / 测速时重新挑最快的" if added or len(left) != before else ""
        self.toast.show_text(f"镜像列表已保存（{len(left)} 个）{tail}")

    def _on_proxy_changed(self) -> None:
        """设置页改了代理方式 / 地址后立刻生效。"""
        proxy = self.engine.refresh_proxy()
        self._update_brand()
        if proxy:
            self.toast.show_text(f"代理已切换为 {core.mask_url(proxy)}")
        else:
            self.toast.show_text("当前不使用代理，走直连 / 镜像加速")

    # ---------- 主题 ----------
    def _sync_system_theme(self) -> None:
        try:
            hints = QGuiApplication.styleHints()
            dark = hints.colorScheme() == Qt.ColorScheme.Dark
        except Exception:
            dark = True
        THEME.set_system_dark(dark)

    def _on_system_scheme(self, scheme) -> None:
        THEME.set_system_dark(scheme == Qt.ColorScheme.Dark)
        if THEME.mode == "auto":
            self._apply_theme()

    def _toggle_quick_theme(self) -> None:
        # 三态循环，能回到「跟随系统」；并立即落盘
        nxt = {"auto": "light", "light": "dark", "dark": "auto"}.get(THEME.mode, "auto")
        THEME.set_mode(nxt)
        self.cfg.setdefault("ui", {})["theme"] = nxt
        core.save_config(self.cfg)
        self._apply_theme()

    def _apply_theme(self) -> None:
        p = THEME.p
        # 必须挂在 qApp 上：QToolTip 是原生弹层，挂在主窗口上它读不到，会退化成系统黑框
        QApplication.instance().setStyleSheet(build_qss(p))
        self.theme_btn.setText("主题：" + {"auto": "跟随系统", "light": "浅色",
                                      "dark": "深色"}.get(THEME.mode, "跟随系统"))
        self.theme_btn.setIcon(mode_icon(not THEME.is_dark))

        tint(self.brand_name, p.text)
        tint(self.brand_ver, p.text_muted)
        tint(self.page_title, p.text)
        tint(self.progs_header, p.text)
        tint(self.side_status, p.text_muted)
        for b in (self.btn_min, self.btn_max, self.btn_close):
            b.update()

        # 图标与自绘控件
        for nav in self.nav_group:
            nav.update()
        self._update_logo()
        self.page_home.refresh_theme()
        self.progs_list.refresh_theme()
        if hasattr(self, "page_strategy"):
            self.page_strategy.refresh_theme()
        # 只刷配色，不重建整页（重建会丢掉正在输入但未失焦的代理/Webhook）
        if hasattr(self, "page_settings"):
            self.page_settings.refresh_theme()
        self._update_background()
        self.update()


    def _update_logo(self) -> None:
        pm = QPixmap(60, 60)
        pm.setDevicePixelRatio(2.0)
        pm.fill(Qt.transparent)
        painter = QPainter(pm)
        painter.setRenderHint(QPainter.Antialiasing)
        rect = QRectF(0, 0, 30, 30)
        path = QPainterPath()
        path.addRoundedRect(rect, 9, 9)
        # 与 assets/icon.ico 同款蓝紫渐变（make_icon.py 采样值）
        g = QLinearGradient(rect.topLeft(), rect.bottomLeft())
        g.setColorAt(0, QColor(108, 139, 254))
        g.setColorAt(1, QColor(149, 110, 240))
        painter.fillPath(path, g)
        f = glyph_font(15)
        painter.setFont(f)
        painter.setPen(QPen(qc("#FFFFFF", 0.96)))
        painter.drawText(rect, Qt.AlignCenter, GLYPH["refresh"])
        painter.end()
        self.logo.setPixmap(pm)

    # ---------- 背景绘制 ----------
    def _update_background(self) -> None:
        p = THEME.p
        try:
            hwnd = int(self.winId())
            set_rounded_corners(hwnd)
            if os.environ.get("AM_DWM_ACRYLIC") == "1" and THEME.blur_active:
                apply_acrylic(hwnd, True, p.bg, 168 if p.dark else 120)
            else:
                apply_acrylic(hwnd, False)
        except Exception:
            pass
        self._rebuild_backdrop()

    def showEvent(self, e):
        super().showEvent(e)
        # 启动防闪烁：__init__ 里已经预建 winId、DWM 属性与背景快照
        # （_bg_ready=True），首帧就是终态，不再推迟 30ms 二次修改窗口属性。
        if not getattr(self, "_bg_ready", False):
            QTimer.singleShot(30, self._update_background)

    def paintEvent(self, e):
        p = THEME.p
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        rect = QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5)
        path = QPainterPath()
        path.addRoundedRect(rect, 16, 16)
        painter.setClipPath(path)

        if self._bg is not None:
            painter.drawPixmap(0, 0, self._bg)
        else:
            painter.fillPath(path, qc(p.bg))

        # 侧边栏淡色分层
        painter.fillRect(QRectF(0, 0, self.side.width(), self.height()),
                         qc(p.sidebar, 0.05 if p.dark else 0.5))

        painter.setClipping(False)
        painter.setPen(QPen(qc(p.border, 0.11 if p.dark else 0.08), 1))
        painter.drawPath(path)
        painter.end()

    def _rebuild_backdrop(self) -> None:
        try:
            pos = self.mapToGlobal(QPoint(0, 0))
            self._bg = BACKDROP.render(THEME.p, (self.width(), self.height()), pos,
                                      THEME.blur_active)
            self.update()
        except Exception:
            self._bg = None

    def moveEvent(self, e):
        super().moveEvent(e)
        self._bg_timer.start(140)

    # ---------- 窗口行为 ----------
    def _toggle_max(self) -> None:
        if self.isMaximized():
            self.showNormal()
            self.btn_max.set_kind("max")
        else:
            self.showMaximized()
            self.btn_max.set_kind("restore")

    def eventFilter(self, obj, ev):
        t = ev.type()
        if t == QEvent.MouseButtonPress and ev.button() == Qt.LeftButton:
            gp = ev.globalPosition().toPoint()
            if self.mapFromGlobal(gp).y() < 48:
                self._dragging = True
                self._drag_pos = gp - self.frameGeometry().topLeft()
        elif t == QEvent.MouseMove and self._dragging:
            if not self.isMaximized():
                self.move(ev.globalPosition().toPoint() - self._drag_pos)
        elif t == QEvent.MouseButtonRelease:
            self._dragging = False
        elif t == QEvent.MouseButtonDblClick:
            gp = ev.globalPosition().toPoint()
            if self.mapFromGlobal(gp).y() < 48:
                self._toggle_max()
                return True
        return super().eventFilter(obj, ev)

    def mousePressEvent(self, e):
        if e.button() == Qt.LeftButton and e.position().y() < 48:
            self._dragging = True
            self._drag_pos = e.globalPosition().toPoint() - self.frameGeometry().topLeft()
        super().mousePressEvent(e)

    def mouseMoveEvent(self, e):
        if self._dragging and not self.isMaximized():
            self.move(e.globalPosition().toPoint() - self._drag_pos)
        super().mouseMoveEvent(e)

    def mouseReleaseEvent(self, e):
        self._dragging = False
        super().mouseReleaseEvent(e)

    def mouseDoubleClickEvent(self, e):
        if e.position().y() < 48:
            self._toggle_max()
        super().mouseDoubleClickEvent(e)

    def resizeEvent(self, e):
        super().resizeEvent(e)
        if hasattr(self, "toast"):
            self.toast.move((self.width() - self.toast.width()) // 2,
                            self.height() - self.toast.height() - 26)
        if hasattr(self, "_bg_timer"):
            self._bg_timer.start(120)

    # ---------- 导航 ----------
    def _on_nav(self, key: str) -> None:
        if key not in _NAV_ORDER:
            return
        self.stack.setCurrentIndex(_NAV_ORDER.index(key))
        for nav in self.nav_group:
            nav.set_active(nav.key == key)
        self.page_title.setText(_NAV_TITLES.get(key, ""))
        # 切到「更新策略」时刷新程序清单（可能刚扫过 / 增删过程序）
        if key == "strategy" and hasattr(self, "page_strategy"):
            self.page_strategy.set_items(self.items)

    # ---------- 托盘 / 定时 ----------
    def _dev_shot(self, path: str) -> None:
        """开发用：把窗口自身渲染成 PNG（不受 DPI 缩放影响）。"""
        try:
            self.showNormal()
            off = os.environ.get("AM_SCROLL", "").strip()
            if off and self.stack.currentIndex() == _NAV_ORDER.index("settings"):
                bar = self.page_settings.stack.currentWidget().verticalScrollBar()
                bar.setValue(int(off))
            tab = os.environ.get("AM_TAB", "").strip()
            if tab and self.stack.currentIndex() == _NAV_ORDER.index("settings"):
                self.page_settings.switch_tab(int(tab))
            self.repaint()
            QApplication.processEvents()
            self.grab().save(path)
        except Exception:
            pass
        if os.environ.get("AM_SHOT_EXIT") == "1":
            QTimer.singleShot(200, self.quit_app)

    def _init_tray(self) -> None:
        icon_file = resource_path("assets/icon.ico")
        icon = QIcon(icon_file) if os.path.exists(icon_file) else QIcon()
        self.tray = TrayIcon(icon, self)
        self.tray.open_main.connect(self.show_main)
        self.tray.open_settings.connect(lambda: self.show_main("settings"))
        self.tray.check_now.connect(self._tray_check_now)
        self.tray.silent_update.connect(self.silent_update_all)
        self.tray.cancel_task.connect(self.cancel_tasks)
        self.tray.open_log_dir.connect(self._open_log_dir_from_tray)
        self.tray.autostart_toggled.connect(self._set_autostart)
        self.tray.quit_requested.connect(self.quit_app)
        self.tray.refresh_style()
        self.tray.set_autostart(autostart.is_enabled())
        self.tray.set_tooltip(self.engine.records.get("last_scan", ""), 0)
        self.tray.show()
        # v1.6.66：启动后延迟检测最近异常记录——更新器常驻后台，崩溃无人看见
        QTimer.singleShot(1500, self._startup_crash_hint)

    def _open_log_dir_from_tray(self) -> None:
        """托盘「打开日志目录」（v1.6.66）：打不开时给一个气泡提示。"""
        if not diag.open_log_dir():
            try:
                self.tray.notify("自动化更新器", "打不开日志目录：%s" % diag.log_dir())
            except Exception:
                pass

    def _startup_crash_hint(self) -> None:
        """启动后检测 crash.log 近期是否新增异常（v1.6.66），有才弹气泡。"""
        try:
            hint = diag.crash_recent()
            if hint and getattr(self, "tray", None) is not None:
                self.tray.notify("自动化更新器 · 检测到异常记录", hint)
        except Exception:
            pass

    def _init_scheduler(self) -> None:
        self.sched_timer = QTimer(self)
        self.sched_timer.timeout.connect(self._on_schedule_tick)
        # v1.6.56：每日固定时刻检查（低频 60s 轮询，到点才真正扫描）
        self.daily_timer = QTimer(self)
        self.daily_timer.timeout.connect(self._on_daily_tick)
        self._apply_schedule()

    def _apply_schedule(self) -> None:
        bg = self.cfg.setdefault("background", {})
        if not hasattr(self, "sched_timer"):
            return
        self.sched_timer.stop()
        if bg.get("check_enabled", True):
            try:
                minutes = max(5, min(1440, int(bg.get("interval_min") or 60)))
            except (TypeError, ValueError):
                minutes = 60
            # v1.6.10：「每天一次」只约束准备流程（拉节点 + 全量测速）。
            # 联网查版本由这个定时器按间隔反复执行；跨天时 daily_bootstrap 会
            # 自己按天闸门补跑准备流程，所以常驻跨天也不需要额外处理。
            self.sched_timer.start(minutes * 60_000)
        # 每日固定时刻：只看时刻是否设置（独立于间隔开关，关掉间隔检查
        # 也仍然保留每天一查）；时刻合法才开 60s 轮询，两个定时器互不影响
        if not hasattr(self, "daily_timer"):
            return
        self.daily_timer.stop()
        if core.norm_hhmm(bg.get("daily_check_time")):
            self.daily_timer.start(60_000)

    def _on_daily_tick(self) -> None:
        bg = self.cfg.get("background") or {}
        # v1.6.57：「已到设定时刻且今天还没查过」即执行（不再要求恰好那一分钟），
        # 启动晚了或那一分钟正忙错过，都会自动补跑一次
        if not core.daily_due(bg):
            return
        if (self.scan_worker and self.scan_worker.isRunning()) or \
                (self.update_worker and self.update_worker.isRunning()) or \
                (self._undo_worker and self._undo_worker.isRunning()) or \
                (self._undo_all_worker and self._undo_all_worker.isRunning()) or \
                self._cli_busy():
            return  # 忙碌中推迟到下一分钟再试
        bg["last_daily_check"] = core._today()
        core.save_config(self.cfg)
        self.start_scan(silent=True)

    def _on_schedule_tick(self) -> None:
        if (self.scan_worker and self.scan_worker.isRunning()) or \
                (self.update_worker and self.update_worker.isRunning()):
            return
        # 每次到点都真的联网查一次版本，不再被 scan_pending() 拦成「一天一次」；
        # 准备流程的按天闸门在 ScanWorker → daily_bootstrap 里自己把守。
        self.start_scan(silent=True)

    def show_main(self, page: str | None = None) -> None:
        self._silent_scan = False
        if page:
            self._on_nav(page)
        self.showNormal()
        self.raise_()
        self.activateWindow()

    def _notify(self, title: str, body: str) -> None:
        """按设置里的通知方式分发（系统通知 / 钉钉 / 弹出主界面）。"""
        methods = (self.cfg.get("background") or {}).get("notify_methods") or ["tray"]
        done = False
        if "tray" in methods and self.tray is not None:
            self.tray.notify(title, body)
            done = True
        if "dingtalk" in methods:
            self.engine.send_dingtalk(f"### {title}\n\n{body}")
            done = True
        if "window" in methods:
            self.show_main()
            self.toast.show_text(f"{title}：{body}")
            done = True
        if not done:
            self.tray and self.tray.notify(title, body)

    # ---------- 命令行指令（--check / --update / --notify / --quit-after） ----------
    def _submit_cli(self, cli: dict) -> None:
        """接收一条命令行指令（启动参数或单实例转发）：入队，空闲就立刻跑，忙则等收尾再接上。"""
        if not cli:
            return
        q = getattr(self, "_cli_queue", None)
        if q is None:
            q = self._cli_queue = []
        q.append(dict(cli))
        self._drain_cli_pending()

    def _cli_busy(self) -> bool:
        """当前是否有任务（普通扫描/更新/撤销，或正在执行的 CLI 指令）占着引擎。"""
        if getattr(self, "_cli_active", False):
            return True
        return bool((self.scan_worker and self.scan_worker.isRunning()) or
                    (self.update_worker and self.update_worker.isRunning()) or
                    (self._undo_worker and self._undo_worker.isRunning()) or
                    (self._undo_all_worker and self._undo_all_worker.isRunning()))

    def _run_cli_action(self) -> None:
        """执行队首的命令行任务；已有任务在跑就先留在队列里，不并发抢同一批 items。"""
        queue = getattr(self, "_cli_queue", None) or []
        if not queue:
            return
        if self._cli_busy():
            return
        cli = dict(queue.pop(0))
        if not (cli.get("check") or cli.get("update") or cli.get("notify")):
            # 空指令直接跳过，接着看下一条
            self._drain_cli_pending()
            return
        # 运行中的参数单独存一份：之后再来的转发只进队列，不会串掉这条的 notify/quit_after
        self._cli_run = cli
        self._cli_active = True
        self._cli_summary = {}
        self._cli_wait_update = bool(cli.get("update"))
        if cli.get("check") or cli.get("update"):
            self.start_scan(silent=True)
            if not (self.scan_worker and self.scan_worker.isRunning()):
                self._cli_summary = {"title": "检查未启动",
                                     "body": "没有找到可检查的程序，或当前有任务占用"}
                self._cli_finish()
        else:
            self._cli_notify_only()

    def _cli_notify_only(self) -> None:
        """--notify 单独使用：播报当前缓存的结论，不联网。"""
        if not self.items:
            self._load_cached_items()
        upd = [i for i in self.items
               if i.status == "update" or (i.status == "unknown" and i.scanned)]
        errs = [i for i in self.items if i.status == "error"]
        names = "、".join(i.name for i in upd[:6]) + ("…" if len(upd) > 6 else "")
        body = f"待更新 {len(upd)} 个" + (f"：{names}" if names else "")
        if errs:
            body += f"\n检查失败 {len(errs)} 个"
        self._cli_summary = {"title": "Automate 状态", "body": body}
        self._cli_finish()

    def _cli_on_scan_done(self, items) -> bool:
        """检查完成后的 CLI 分支；返回 True 表示已接管，不再走普通后台逻辑。"""
        if not self._cli_active:
            return False
        upd = [i for i in items
               if i.status == "update" or (i.status == "unknown" and i.scanned)]
        errs = [i for i in items if i.status == "error"]
        if self._cli_wait_update and upd:
            self._cli_wait_update = False
            self._cli_summary = {"title": "检查完成",
                                 "body": f"发现 {len(upd)} 个待更新，正在更新"}
            self._start_update(upd, background=True)
            return True
        self._cli_summary = {
            "title": "检查完成",
            "body": f"待更新 {len(upd)} 个" + (f"，检查失败 {len(errs)} 个" if errs else ""),
        }
        self._cli_finish()
        return True

    def _cli_finish(self) -> None:
        """收尾：按 --notify 通知一次；队列还有指令就先接上，全部跑完再按 --quit-after 退出。"""
        if not getattr(self, "_cli_active", False):
            return
        summary = self._cli_summary or {"title": "指令执行完成", "body": ""}
        run = getattr(self, "_cli_run", None) or {}
        want_notify = bool(run.get("notify"))
        # 二次实例转发的指令不带 quit_after，常驻实例不会被计划任务退掉
        if run.get("quit_after"):
            self._cli_quit_pending = True
        self._cli_active = False
        self._cli_wait_update = False
        if want_notify:
            try:
                self._notify(summary.get("title", "Automate 指令执行完成"),
                             summary.get("body", ""))
            except Exception:
                pass
        if self._cli_queue:
            # 后面还有排队的指令：先跑完它们，退出留给队列排空那一刻
            self._drain_cli_pending()
            return
        if self._cli_quit_pending:
            self._cli_quit_pending = False
            QTimer.singleShot(400, self._quit_after_cli)
        self._drain_cli_pending()

    def _quit_after_cli(self) -> None:
        """--quit-after 的延迟退出：这段时间若又来了新指令，就让它先跑完再退。"""
        if self._cli_queue or self._cli_active:
            # 400ms 宽限里来了新指令：把退出标志补回去，等这条跑完后
            # _cli_finish 会重新排一个 400ms 定时器，避免「既不退出也不再退」。
            self._cli_quit_pending = True
            return
        self.quit_app()

    def _drain_cli_pending(self) -> None:
        """任务收尾后把排队的指令接上（扫描/更新/撤销结束和 CLI 自己结束都会调）。"""
        if not getattr(self, "_cli_queue", None):
            return
        if self._cli_busy():
            return
        QTimer.singleShot(0, self._run_cli_action)

    def _set_autostart(self, on: bool) -> None:
        ok = autostart.set_enabled(bool(on), silent=True)
        self.cfg.setdefault("background", {})["run_at_startup"] = bool(on and ok)
        self._save_cfg()
        if self.tray is not None:
            self.tray.set_autostart(bool(on and ok))
        if hasattr(self, "page_settings"):
            self.page_settings.refresh_background()
        self.toast.show_text("已设置为开机后台启动" if (on and ok) else
                             ("已取消开机启动" if not on else "设置开机启动失败"))

    def _shutdown(self) -> None:
        """统一退出入口：取消并等待所有后台线程（扫描/更新/测速/撤销）后再退出。

        托盘「退出」以前完全绕过 closeEvent，更新器可能正在 rmtree/copy2，
        直接 quit 会留下半成品程序目录甚至崩溃。
        """
        if getattr(self, "_shutting_down", False):
            return
        self._shutting_down = True
        self._quitting = True
        self.engine.cancel.set()
        try:
            # 撤销不可取消，必须等它真正结束；其余线程请求取消后等待，超时也不静默放行
            for name in ("scan_worker", "update_worker",
                         "_probe_worker", "_undo_worker", "_undo_all_worker", "_nodes_worker"):
                w = getattr(self, name, None)
                if w is not None and hasattr(w, "isRunning") and w.isRunning():
                    if not w.wait(8000):
                        # 仍在线程里写文件就退出会留下半残目录；继续延长等待
                        w.wait(30000)
            # 设置页的钉钉测试、Token 检测线程也纳入统一等待：
            # 它们在网络请求中退出会触发 QThread 销毁警告
            ps = getattr(self, "page_settings", None)
            for name in ("_ding_test_worker", "_token_check_worker"):
                w = getattr(ps, name, None) if ps is not None else None
                if w is not None and hasattr(w, "isRunning") and w.isRunning():
                    # Token 检测有 12 秒总时限（见 core.check_github_token）；
                    # 15 秒等待确保线程自然结束后再退出，不再触发 QThread 销毁警告
                    if not w.wait(15000):
                        w.wait(15000)
        finally:
            # 保存失败不能阻断退出（否则下次退出因 _shutting_down 直接 return，再也退不掉）
            try:
                # 先把还在输入框里、没失焦的文本收进 cfg，再统一写盘
                for page in (getattr(self, "page_settings", None),
                             getattr(self, "page_strategy", None)):
                    fn = getattr(page, "flush_edits", None) if page is not None else None
                    if callable(fn):
                        fn()
                self._save_cfg()
            except Exception:
                pass
            if self.tray is not None:
                self.tray.hide()
            QApplication.quit()

    def quit_app(self) -> None:
        self._shutdown()

    # ---------- 数据与扫描 ----------
    def _update_brand(self) -> None:
        proxy = core.mask_url(self.engine.proxy) or "未检测到本地代理"
        self.side_status.setText(
            f'<p style="margin:0;line-height:160%">网络：{html.escape(proxy)}</p>'
            f'<p style="margin:4px 0 0 0;line-height:160%">扫描目录 {len(self.cfg.get("roots", []))} 个</p>')
        self._refresh_net_info()

    def _refresh_net_info(self) -> None:
        mode = (self.cfg.get("proxy") or {}).get("mode", "auto")
        tag = {"auto": "自动探测", "manual": "手动指定", "off": "不使用"}.get(mode, "自动探测")
        proxy = core.mask_url(self.engine.proxy) or "未检测到"
        mirror = self.engine.mirror
        mirror_txt = "检测中…" if mirror is None else (mirror or "无可用镜像")
        self._net_text = f"代理：{proxy}（{tag}）\n镜像：{mirror_txt}"
        if hasattr(self, "page_settings"):
            self.page_settings.set_network_info(self._net_text.replace("\n", "　|　"))

    def _tray_check_now(self) -> None:
        """托盘「立即检查」是用户主动动作，窗口隐藏时也要给一点反馈。"""
        self.start_scan(silent=False)
        if not self.isVisible() and self.tray is not None:
            self.tray.notify("正在检查", "正在检查程序更新，完成后托盘角标会更新")

    def _startup_check(self, silent: bool = False) -> None:
        """启动时：先把上次结果铺到界面，再判断今天是否还需要联网检查。

        启动首次检查是固定行为，不受「后台自动检查更新」开关影响：今天第一次
        打开就跑一遍「内置测速 → 拉社区节点 → 全量测速 → 查更新」，其中三个准备
        步骤分别由网络页那两个开关控制；当天已跑过就只展示上次的结论。
        """
        # v1.6.57：错过的每日定时检查在启动时补跑——如果接下来本来就要做启动检查，
        # 直接把它算作今天的定时检查（避免紧接着再单独查一遍）
        bg = self.cfg.setdefault("background", {})
        if core.daily_due(bg):
            bg["last_daily_check"] = core._today()
            try:
                core.save_config(self.cfg)
            except Exception:
                pass
        if not self.items:
            self._load_cached_items()
        last = self.engine.records.get("last_scan", "—") or "—"
        if self.engine.scan_pending():
            self.start_scan(silent=silent)
            return
        self.page_home.last_scan_time = last
        self.page_home.refresh_stats()
        self._update_brand()
        if not silent:
            self.toast.show_text(f"今天已检查过（{last}），需要时可点「立即检查」")

    def _load_cached_items(self) -> None:
        """离线铺列表：只读磁盘 + 上次检查快照，不发任何网络请求。"""
        try:
            items = self.engine.collect()
        except Exception:
            items = []
        if not items:
            return
        self.engine.apply_snapshot(items)
        self.items = items
        self.page_home.set_items(items)
        self.progs_list.set_items(items)
        self.page_strategy.set_items(items)
        self.page_home.last_scan_time = self.engine.records.get("last_scan", "—") or "—"
        self.page_home.refresh_stats()
        if self.tray is not None:
            n_upd, n_prob = core.item_counts(items)
            self.tray.set_tooltip(self.engine.records.get("last_scan", ""),
                                  n_upd, n_prob)
        self._update_brand()

    def start_scan(self, silent: bool = False) -> None:
        if self.scan_worker and self.scan_worker.isRunning():
            return
        if self.update_worker and self.update_worker.isRunning():
            # 扫描与更新共用 items，并发会互相覆盖状态
            if not silent:
                self.toast.show_text("正在更新程序，等更新结束后再检查", ok=False)
            return
        if (self._undo_worker and self._undo_worker.isRunning()) or \
                (self._undo_all_worker and self._undo_all_worker.isRunning()):
            if not silent:
                self.toast.show_text("正在撤销更新，等结束后再检查", ok=False)
            return
        self._silent_scan = silent
        self._scan_silent = silent        # 本次任务快照，打开窗口不会改变它的语义
        self.engine.cancel.clear()
        self.page_home.set_scan_state(True, 0, 0, "正在准备…")
        self.page_home.last_scan_time = self.engine.records.get("last_scan", "—") or "—"
        items = self.engine.collect()
        if not items:
            # 空结果也要清空旧列表/统计：删除全部根目录后，旧程序不能继续显示、更不能更新
            self.items = []
            self.page_home.set_items([])
            self.progs_list.set_items([])
            self.page_home.refresh_stats()
            self.page_home.set_scan_state(False)
            if self.tray is not None:
                self.tray.set_busy(False)
                self.tray.set_tooltip(self.engine.records.get("last_scan", ""), 0)
            if not silent:
                self.toast.show_text("没有找到可检查的程序，请先在设置里添加文件夹", ok=False)
            return
        self.items = items
        # 重启会自动触发一次检查：列表第一帧就要显示「检查中」，不能等 worker 启动
        for it in items:
            it.scanning = True
        self.page_home.set_items(items)
        self.progs_list.set_items(items)
        self.page_strategy.set_items(items)
        self.page_home.set_scan_state(True, 0, len(items), "正在连接 GitHub…")
        if self.tray is not None:
            self.tray.set_busy(True, "正在检查更新…")
        self._update_brand()

        self.scan_worker = ScanWorker(self.engine, items)
        self.scan_worker.item_ready.connect(self._on_item_scanned)
        self.scan_worker.progress.connect(self._on_scan_progress)
        self.scan_worker.stage.connect(self._on_scan_stage)
        self.scan_worker.finished_all.connect(self._on_scan_finished)
        # finished_all 在 run() 的 finally 里发出，此时线程可能还没真正退出；
        # 等线程真的结束再排空一次，避免排队的 CLI 指令因「仍显示在跑」再次滞留
        self.scan_worker.finished.connect(self._drain_cli_pending)
        self.scan_worker.start()

    def _on_scan_stage(self, msg: str) -> None:
        """每日准备阶段的提示（测速 / 拉取节点），复用检查进度条那一行文字。"""
        self.page_home.set_scan_state(True, 0, len(self.items), msg)

    def _on_item_scanned(self, item) -> None:
        self.page_home.update_item(item)
        self.progs_list.update_item(item)

    def _on_scan_progress(self, done: int, total: int, name: str) -> None:
        self.page_home.set_scan_state(True, done, total, name)

    def _on_scan_finished(self, items) -> None:
        try:
            self._handle_scan_finished(items)
        finally:
            # 普通扫描/更新/撤销任务结束时，把忙时排队的 CLI 指令接着跑掉。
            # 以前只在 _cli_finish 里排空，普通任务占住时排队的计划任务会一直等。
            self._drain_cli_pending()

    def _handle_scan_finished(self, items) -> None:
        self.page_home.set_scan_state(False)
        # 取消 / 异常时没有收到 item_ready 的行不会自己复位，统一清掉「检查中」并刷新
        for it in self.items:
            it.scanning = False
        for it in self.items:
            self.page_home.update_item(it)
            self.progs_list.update_item(it)
        last = self.engine.records.get("last_scan", "—") or "—"
        self.page_home.last_scan_time = last
        self.page_home.refresh_stats()
        self.page_strategy.set_items(self.items)
        upd = [i for i in items
               if i.status == "update" or (i.status == "unknown" and i.scanned)]
        # 「需要处理」与「有新版本」是两件事：未绑定仓库、本地有未提交改动、
        # 检查失败、待选择都不在 upd 里，但也不能说成「全部已是最新」。
        n_prob = core.item_counts(items)[1]
        cancelled = self.engine.cancel.is_set()
        # 完整跑完一轮才记为「今天已检查」：中途取消/失败的话，下次启动还会补一次
        if not cancelled:
            try:
                self.engine.save_snapshot(items)
                self.engine.mark_scan_done()
            except Exception:
                pass
        if self.tray is not None:
            self.tray.set_busy(False)
            self.tray.set_tooltip(self.engine.records.get("last_scan", ""),
                                  len(upd), n_prob)
        self._update_brand()
        # 命令行任务自行决定通知/更新/退出，不走下面的普通后台自动更新分支
        if self._cli_on_scan_done(items):
            return
        if not getattr(self, "_scan_silent", False):
            # 同一 release 里有多个安装包：先问清楚要哪一个，避免按体积猜错
            choose = [i for i in self.items if i.status == "choose"]
            if choose and not cancelled:
                self.toast.show_text(f"{len(choose)} 个程序有多个安装包，请选择要下载的文件")
                QTimer.singleShot(250, lambda: self._ask_assets(choose))
                return
            if cancelled:
                self.toast.show_text("已停止检查，结果不完整", ok=False)
            elif upd and n_prob:
                self.toast.show_text(
                    f"检查完成：{len(upd)} 个有新版本，{n_prob} 个需要处理")
            elif upd:
                self.toast.show_text(f"检查完成：{len(upd)} 个程序有新版本")
            elif n_prob:
                self.toast.show_text(f"检查完成：{n_prob} 个程序需要处理", ok=False)
            else:
                self.toast.show_text("检查完成：全部已是最新")
            return
        # ---- 后台检查：按设置决定通知 / 静默更新 ----
        if not upd:
            return
        bg = self.cfg.get("background", {})
        mode = bg.get("auto_mode", "off")
        names = "、".join(i.name for i in upd[:6]) + ("…" if len(upd) > 6 else "")
        # 去重签名必须纳入「策略」：off 只通知过一次，之后改成自动更新时，相同版本名单
        # 若被提前去重，自动更新永远不会执行。分开「通知去重」和「自动更新去重」。
        sig = tuple(sorted((i.name, i.remote or "") for i in upd))
        if mode == "off":
            # 用户选了「只通知不自动更新」：必须真的通知，否则这个选项名不副实
            if sig != self._last_upd_sig:
                self._last_upd_sig = sig
                self._notify(f"发现 {len(upd)} 个程序有新版本",
                             f"{names}\n右键托盘图标可以静默更新，或打开主界面查看详情。")
            return
        # 自动更新模式（silent / notify）：按「是否已处理过」去重，处理失败则允许下次重试
        if sig == getattr(self, "_last_auto_sig", None):
            return
        if mode == "notify":
            self._notify(f"发现 {len(upd)} 个新版本",
                         f"正在后台更新：{names}")
        self._last_auto_sig = sig
        self._start_update(upd, background=True)

    def cancel_tasks(self) -> None:
        self.engine.cancel.set()
        self.toast.show_text("已请求停止，等待当前任务结束…")

    def update_all(self) -> None:
        targets = [i for i in self.items
                   if i.status == "update" or (i.status == "unknown" and i.scanned)]
        if not targets:
            self.toast.show_text("没有需要更新的程序")
            return
        self._start_update(targets, from_user=True)

    def silent_update_all(self) -> None:
        """托盘「静默更新」：不弹主界面，直接后台更新。"""
        targets = [i for i in self.items
                   if i.status == "update" or (i.status == "unknown" and i.scanned)]
        if not targets:
            if not self.items:
                self.start_scan(silent=True)
                self.toast.show_text("还没有检查结果，正在后台检查…")
            else:
                self.toast.show_text("没有需要更新的程序")
            return
        self._start_update(targets, background=True, from_user=True)

    def edit_asset(self, key: str) -> None:
        """右键「下载文件筛选…」：指定这个程序要从 Release 里下哪个文件。"""
        it = next((i for i in self.items if i.key == key), None)
        if it is None:
            return
        if it.kind == "git":
            self.toast.show_text("Git 类程序按提交更新，不需要选择下载文件")
            return
        if self._ask_asset(it):
            self.toast.show_text("已保存，重新检查中…")
            QTimer.singleShot(200, self.start_scan)

    def _ask_asset(self, it, quiet: bool = False) -> bool:
        """弹一次选择框并落盘；返回是否真的存了东西。"""
        dlg = AssetDialog(self, it.name, it.asset_options, it.asset_regex, it.asset_pick)
        if not dlg.exec():
            return False
        vals = dlg.values()
        if vals is None:
            if not quiet:
                self.toast.show_text("正则写法无效，未保存", ok=False)
            return False
        mode, pat, picked = vals
        fields = {"asset_regex": pat if mode == "pattern" else "",
                  "asset_pick": picked if mode == "pick" else ""}
        if mode == "auto":
            fields["asset_regex"] = ""        # 回到自动规则：两个字段都清空
        self._set_program_fields(it, fields)
        it.asset_regex = fields["asset_regex"]
        it.asset_pick = fields["asset_pick"]
        return True

    def _set_program_fields(self, it, fields: dict) -> None:
        """把字段写进 cfg.programs 里对应的程序项（没有就补一条）。"""
        programs = self.cfg.setdefault("programs", [])
        for i, p in enumerate(programs):
            if (p.get("match") or p.get("name") or "").lower() == it.name.lower():
                programs[i] = {**p, **fields}
                break
        else:
            programs.append({"name": it.name, "match": it.name,
                             "repo": it.repo,
                             "anchor": it.anchor or core.guess_anchor(it.path),
                             "version": it.version_spec or core.guess_version_spec(it.path),
                             **fields})
        self._save_cfg()

    def _ask_assets(self, items) -> None:
        """扫描结束后处理「待选择」：逐个弹窗，最后统一重扫一次。"""
        changed = False
        for it in items:
            if it.status != "choose":
                continue
            if self._ask_asset(it, quiet=True):
                changed = True
        if changed:
            self.toast.show_text("下载文件已选定，重新检查中…")
            QTimer.singleShot(250, self.start_scan)

    def update_one(self, key: str) -> None:
        it = next((i for i in self.items if i.key == key), None)
        if it is None:
            return
        if it.status == "unbound":
            self.bind_repo(key)
            return
        if it.status == "choose":
            # 多个安装包还没选定：先让用户挑，不能拿「体积最大」硬猜
            self.edit_asset(key)
            return
        if it.status == "latest":
            self.toast.show_text(f"{it.name} 已是最新版；右键或点「重新下载」可强制重装")
            return
        self._start_update([it], from_user=True)

    def redownload_one(self, key: str) -> None:
        """手动重新下载最新版：清掉本程序缓存后强制重装（仍走备份与保留名单）。"""
        it = next((i for i in self.items if i.key == key), None)
        if it is None:
            return
        if it.kind == "git":
            self.toast.show_text("Git 仓库按提交拉取更新，不涉及下载包覆盖", ok=False)
            return
        if it.state == "running":
            self.toast.show_text(f"{it.name} 正在更新，请稍候", ok=False)
            return
        if it.status == "unbound" or not it.repo:
            self.bind_repo(key)
            return
        if it.status == "choose":
            self.edit_asset(key)
            return
        if not it.download_url:
            self.toast.show_text(f"{it.name} 暂无可下载地址，请先重新检查更新", ok=False)
            return
        n = self.engine.clear_download_cache(it)
        self.toast.show_text(
            (f"已清掉 {it.name} 的 {n} 个缓存文件，重新下载最新版…" if n
             else f"开始重新下载 {it.name} 最新版…"))
        self._start_update([it], from_user=True)

    def _start_update(self, targets, background: bool = False,
                      from_user: bool = False) -> None:
        if from_user and self.scan_worker and self.scan_worker.isRunning():
            # 用户手动点更新时别和扫描抢同一批 items；自动更新走另一条路径不受影响
            self.toast.show_text("正在检查新版本，等检查结束后再更新", ok=False)
            return
        if (self._undo_worker and self._undo_worker.isRunning()) or \
                (self._undo_all_worker and self._undo_all_worker.isRunning()):
            self.toast.show_text("正在撤销更新，等结束后再更新", ok=False)
            return
        if self.update_worker and self.update_worker.isRunning():
            # 已有任务在跑：不丢弃请求，加入待更新队列，本轮结束后自动继续
            run = {t.key for t in targets}
            run |= {t.key for t in getattr(self, "_running_targets", [])}
            queued = {t.key for t in self._pending_updates}
            fresh = [t for t in targets
                     if t.key not in queued and t.key not in run]
            if fresh:
                self._pending_updates.extend(fresh)
                self.toast.show_text(
                    f"更新任务进行中，已把 {len(fresh)} 个程序加入队列")
            else:
                self.toast.show_text("所选程序已在更新队列里")
            return
        self._launch_update(targets, background)

    def _launch_update(self, targets, background: bool = False,
                       keep_cancel: bool = False) -> None:
        self._running_targets = list(targets)
        self._background_update = background
        # 队列续跑不是用户新发起的任务，不能把「停止」请求清掉
        if not keep_cancel:
            self.engine.cancel.clear()
        if not background:
            self.toast.show_text(f"开始更新 {len(targets)} 个程序…")
        if self.tray is not None:
            self.tray.set_busy(True, f"正在更新 {len(targets)} 个程序…")
        self.update_worker = UpdateWorker(self.engine, targets)
        self.update_worker.item_started.connect(self._on_update_started)
        self.update_worker.item_progress.connect(self._on_update_progress)
        self.update_worker.item_done.connect(self._on_update_done)
        self.update_worker.finished_all.connect(self._on_update_all_done)
        self.update_worker.finished.connect(self._drain_cli_pending)
        self.update_worker.start()

    def _on_update_started(self, item) -> None:
        self.page_home.update_item(item)
        self.progs_list.update_item(item)

    def _on_update_progress(self, item, progress: float) -> None:
        for i, old in enumerate(self.items):
            if old.key == item.key:
                self.items[i] = item
        # 等待文件释放时两个页面都要能看到最新提示，不只是首页
        # page_home 是页面（内部才是 ItemListView），progs_list 本身就是列表
        for view in (self.page_home.list, self.progs_list):
            row = view.rows.get(item.key)
            if row is not None:
                row.refresh()

    def _on_update_done(self, item) -> None:
        for i, old in enumerate(self.items):
            if old.key == item.key:
                self.items[i] = item
        self.page_home.update_item(item)
        self.progs_list.update_item(item)

    def _on_update_all_done(self, items) -> None:
        try:
            self._handle_update_all_done(items)
        finally:
            self._drain_cli_pending()

    def _handle_update_all_done(self, items) -> None:
        ok = sum(1 for i in items if i.state == "done")
        bad = sum(1 for i in items if i.state == "failed")
        # 有失败项时清掉自动更新去重标记，下轮扫描会重试，避免「失败一次就再也不更新」
        if bad:
            self._last_auto_sig = None
        background = getattr(self, "_background_update", False)
        self._background_update = False
        if background:
            if self.tray is not None:
                self.tray.set_busy(False)
        else:
            self.toast.show_text(f"更新结束：成功 {ok} 个" + (f"，失败 {bad} 个" if bad else ""),
                                 ok=bad == 0)
        # 重新统计
        for it in items:
            if it.state == "done":
                it.status = "latest"
        self.page_home.refresh_stats()
        left = core.item_counts(self.items)[0]
        if self.tray is not None:
            self.tray.set_busy(False)
            # 只改了「可更新」，未绑定的程序并没有消失 → problems 沿用上次
            self.tray.set_tooltip(self.engine.records.get("last_scan", ""), left)
        # 队列：攒齐所有批次再统一发一次通知（以前每批弹一条，还会重跑时清掉「停止」）
        self._running_targets = []
        self._queue_results = (getattr(self, "_queue_results", None) or []) + list(items)
        # 直接由 finished_all 续跑下一批，不用 singleShot 延时：
        # 延时窗口内用户再点「全部更新」会启动第二个 worker，两个线程同时写同一目录
        if self._pending_updates:
            nxt = self._pending_updates[:]
            self._pending_updates = []
            self._launch_update(nxt, background, keep_cancel=True)
            return
        all_items = self._queue_results
        self._queue_results = []
        # 更新成功后的状态已写进 records.versions 并清了手动标记，但快照还停在更新前；
        # 这里把最新结果回写快照，否则下次重启又会把刚装好的新版显示成「待更新」。
        try:
            self.engine.save_snapshot(self.items)
        except Exception:
            pass
        ok = sum(1 for i in all_items if i.state == "done")
        bad = sum(1 for i in all_items if i.state == "failed")
        detail = "\n".join(f"- {i.name}：{i.detail}" for i in all_items[:20])
        body = f"成功 {ok} 个" + (f"，失败 {bad} 个" if bad else "") + "\n" + detail
        # 命令行任务由 _cli_finish 按 --notify 统一播报一次，不走下面的自动通知
        if self._cli_active:
            self._cli_summary = {"title": "Automate 更新完成", "body": body}
            self._cli_finish()
            return
        # 手动更新和后台更新统一走 _notify，遵守设置里的通知方式
        mode = self.cfg.get("background", {}).get("auto_mode", "off")
        if background:
            if mode == "notify":
                self._notify("后台更新完成", body)
            return
        self._notify("Automate 更新完成", body)

    # ---------- 其它交互 ----------
    def open_item_folder(self, key: str) -> None:
        it = next((i for i in self.items if i.key == key), None)
        if it:
            core.open_in_explorer(it.path)

    def open_item_repo(self, key: str) -> None:
        """右键菜单：在浏览器里打开该程序对应的 GitHub 仓库。"""
        it = next((i for i in self.items if i.key == key), None)
        if not it:
            return
        if not it.repo:
            self.toast.show_text(f"{it.name} 还没有绑定 GitHub 仓库", ok=False)
            return
        core.open_url(f"https://github.com/{it.repo}")
        self.toast.show_text(f"已在浏览器打开 {it.repo}")

    def mark_version(self, key: str) -> None:
        """右键「手动标记本地版本」：给读不到版本号的目录补一个版本，参与正常比对。"""
        it = next((i for i in self.items if i.key == key), None)
        if not it:
            return
        if it.kind == "git":
            self.toast.show_text("Git 仓库按提交号比对，不需要手动标记版本", ok=False)
            return
        # 预填以实际值优先：实读版本是事实，旧标记只是「读不到版本」时的补充声明；
        # 程序被外部更新后旧标记已过期（扫描时会自动清除），这里先展示真实版本。
        cur = it.local or self.engine.manual_version(it.name)
        dlg = VersionDialog(self, it.name, cur, it.remote)
        if not dlg.exec():
            return
        ver = dlg.value()
        self.engine.set_manual_version(it.name, ver)
        if ver:
            self.toast.show_text(f"已把「{it.name}」标记为 {ver}，重新检查…")
        else:
            self.toast.show_text(f"已清除「{it.name}」的版本标记，重新检查…")
        QTimer.singleShot(200, self.start_scan)

    def toggle_skip_version(self, key: str) -> None:
        """右键「跳过此版本 / 取消跳过此版本」：只跳过当前这一个远端版本。"""
        it = next((i for i in self.items if i.key == key), None)
        if not it:
            return
        if it.kind == "git":
            self.toast.show_text("Git 仓库按提交更新，不支持跳过版本", ok=False)
            return
        if it.state == "running":
            self.toast.show_text(f"{it.name} 正在更新，等结束后再操作", ok=False)
            return
        cur = self.engine.skipped_version(it)
        if cur:
            self.engine.unskip_version(it)
            self.toast.show_text(f"已取消跳过「{it.name}」的 {cur}，恢复提示该版本")
        else:
            ver = self.engine.skip_version(it)
            if not ver:
                self.toast.show_text(f"「{it.name}」没有可跳过的远端版本", ok=False)
                return
            self.toast.show_text(f"已跳过「{it.name}」{ver}，发布新版本后会再次提示")
        for view in (self.page_home, self.progs_list):
            view.update_item(it)
        self.page_home.refresh_stats()
        # 快照同步刷新：当天不再联网时重启也能保持「已跳过 / 已恢复」的显示
        try:
            self.engine.save_snapshot(self.items)
        except Exception:
            pass

    def undo_update(self, key: str) -> None:
        """右键「撤销上次更新」：把最近一次备份还原回程序目录。"""
        it = next((i for i in self.items if i.key == key), None)
        if not it:
            return
        if it.kind == "git":
            self.toast.show_text("Git 仓库按提交拉取，没有备份可还原", ok=False)
            return
        if it.state == "running":
            self.toast.show_text(f"{it.name} 正在更新，等结束后再撤销", ok=False)
            return
        if (self.update_worker and self.update_worker.isRunning()) or self._pending_updates:
            self.toast.show_text("有更新任务进行中，等结束后再撤销", ok=False)
            return
        if (self._undo_worker and self._undo_worker.isRunning()) or \
                (self._undo_all_worker and self._undo_all_worker.isRunning()):
            self.toast.show_text("已有撤销/回滚任务在进行中", ok=False)
            return
        self.toast.show_text(f"正在把 {it.name} 还原到更新前的备份…")
        it.state = "running"            # 立即在 GUI 线程置 running，禁用相关操作
        self.page_home.update_item(it)
        self.progs_list.update_item(it)
        self._undo_worker = UndoWorker(self.engine, it)
        self._undo_worker.done.connect(self._on_undo_done)
        self._undo_worker.finished.connect(self._drain_cli_pending)
        self._undo_worker.start()

    def _on_undo_done(self, it) -> None:
        try:
            self._handle_undo_done(it)
        finally:
            self._drain_cli_pending()

    def _handle_undo_done(self, it) -> None:
        ok = it.state != "failed"
        self.toast.show_text(f"{it.name}：{it.detail}", ok=ok)
        for i, old in enumerate(self.items):
            if old.key == it.key:
                self.items[i] = it
        self.page_home.update_item(it)
        self.progs_list.update_item(it)
        self.page_home.refresh_stats()
        if ok:
            # 撤销把本地版本退回去了，但快照里还是「已最新」——当天不会再联网，
            # 重启后 apply_snapshot 按旧快照显示，用户就再也收不到这一版的更新提示。
            try:
                self.engine.save_snapshot(self.items)
            except Exception:
                pass

    def _rollback_count(self) -> int:
        """当前可一键回滚的程序数量（有可用备份、且不在更新中的非 Git 程序）。"""
        try:
            return len(self.engine.undo_candidates(getattr(self, "items", []) or []))
        except Exception:
            return 0

    def rollback_all(self) -> None:
        """一键回滚上一版：把所有有备份的程序还原到更新前的状态（v1.6.57）。"""
        if (self.scan_worker and self.scan_worker.isRunning()) or \
                (self.update_worker and self.update_worker.isRunning()) or \
                self._pending_updates:
            self.toast.show_text("有检查或更新任务进行中，等结束后再回滚", ok=False)
            return
        if (self._undo_worker and self._undo_worker.isRunning()) or \
                (self._undo_all_worker and self._undo_all_worker.isRunning()):
            self.toast.show_text("已有撤销/回滚任务在进行中", ok=False)
            return
        cands = self.engine.undo_candidates(getattr(self, "items", []) or [])
        if not cands:
            self.toast.show_text("没有可回滚的程序（备份已关闭或从未更新过）", ok=False)
            return
        names = "、".join(it.name for it in cands[:6]) + ("…" if len(cands) > 6 else "")
        if QMessageBox.question(
                self, "回滚上次更新",
                f"将把以下 {len(cands)} 个程序恢复到更新前的备份版本：\n{names}\n\n"
                "回滚会用备份覆盖这些程序当前的文件，确定继续？",
                QMessageBox.Yes | QMessageBox.No, QMessageBox.No) != QMessageBox.Yes:
            return
        self.toast.show_text(f"正在回滚 {len(cands)} 个程序到更新前版本…")
        for it in cands:
            it.state = "running"
            self.page_home.update_item(it)
            self.progs_list.update_item(it)
        self.page_home.refresh_rollback()
        self._undo_all_worker = UndoAllWorker(self.engine, cands)
        self._undo_all_worker.item_done.connect(self._on_rollback_item)
        self._undo_all_worker.done.connect(self._on_rollback_done)
        self._undo_all_worker.finished.connect(self._drain_cli_pending)
        self._undo_all_worker.start()

    def _on_rollback_item(self, it) -> None:
        if getattr(self, "_quitting", False):
            return
        for i, old in enumerate(self.items):
            if old.key == it.key:
                self.items[i] = it
                break
        self.page_home.update_item(it)
        self.progs_list.update_item(it)

    def _on_rollback_done(self, results) -> None:
        results = list(results or [])
        if getattr(self, "_quitting", False):
            return
        for it in results:
            for i, old in enumerate(self.items):
                if old.key == it.key:
                    self.items[i] = it
                    break
            self.page_home.update_item(it)
            self.progs_list.update_item(it)
        self.page_home.refresh_stats()
        if not results:
            self.toast.show_text("没有可回滚的程序", ok=False)
            return
        ok = sum(1 for it in results if getattr(it, "state", "") != "failed")
        bad = len(results) - ok
        try:
            # 回滚改变了本地版本，刷新快照，避免重启后按旧快照显示「已最新」
            self.engine.save_snapshot(self.items)
        except Exception:
            pass
        if bad:
            self.toast.show_text(f"回滚完成：成功 {ok} 个，失败 {bad} 个（失败原因见程序行提示）",
                                 ok=False)
        else:
            self.toast.show_text(f"已回滚 {ok} 个程序到更新前的版本")

    def edit_preserve(self, key: str) -> None:
        """右键「更新时保留的文件夹」：按程序单独指定覆盖安装时保留的目录。"""
        it = next((i for i in self.items if i.key == key), None)
        if not it:
            return
        if it.kind == "git":
            self.toast.show_text("Git 仓库按提交拉取更新，不涉及文件覆盖", ok=False)
            return
        custom = (self.cfg.get("preserve_map") or {}).get(it.name.lower())
        dlg = PreserveDialog(self, it.name, it.path, list(it.preserve),
                             bool(custom and custom.get("custom")))
        if not dlg.exec():
            return
        self.engine.set_preserve_map(it.name, dlg.chosen)
        it.preserve = self.engine.preserve_for(it.name, {})
        for view in (self.page_home.list, self.progs_list):
            row = view.rows.get(it.key)
            if row is not None:
                row.refresh()
        if dlg.chosen is None:
            self.toast.show_text(f"「{it.name}」已改为跟随全局保留列表")
        else:
            self.toast.show_text(f"「{it.name}」将保留 {len(dlg.chosen)} 个文件夹")

    def edit_strategy(self, key: str) -> None:
        """策略徽章 / 右键「更新策略…」：给单个程序指定更新策略和旧文件删除方式。"""
        it = next((i for i in self.items if i.key == key), None)
        if not it:
            return
        if it.kind == "git":
            self.toast.show_text("Git 仓库按提交拉取更新，不涉及文件替换", ok=False)
            return
        override = (self.cfg.get("install_mode_map") or {}).get(it.name.lower(), "")
        if override not in core.INSTALL_MODES:
            override = ""
        g = (self.cfg.get("update") or {}).get("install_mode", core.DEFAULT_INSTALL_MODE)
        if g not in core.INSTALL_MODES:
            g = core.DEFAULT_INSTALL_MODE
        del_override = (self.cfg.get("delete_policy_map") or {}).get(it.name.lower(), "")
        if del_override not in core.DELETE_POLICIES:
            del_override = ""
        g_del = (self.cfg.get("update") or {}).get("delete_policy", core.DEFAULT_DELETE_POLICY)
        if g_del not in core.DELETE_POLICIES:
            g_del = core.DEFAULT_DELETE_POLICY
        dlg = StrategyDialog(self, it.name, override, g, del_override, g_del)
        if not dlg.exec():
            return
        self.engine.set_install_mode(it.name, dlg.value())
        self.engine.set_delete_policy(it.name, dlg.value_del())
        self._sync_item_modes()
        self.page_strategy.set_items(self.items)
        mode = self.engine.install_mode_for(it.name)
        if dlg.value():
            self.toast.show_text(
                f"「{it.name}」更新策略：{core.INSTALL_MODE_LABELS.get(mode, mode)}")
        else:
            self.toast.show_text(f"「{it.name}」已改为跟随全局策略")

    def _sync_item_modes(self) -> None:
        """把「实际生效的安装策略」同步到每个程序行（改全局 / 改单程序后调用）。"""
        overrides = self.cfg.get("install_mode_map") or {}
        changed = []
        for it in getattr(self, "items", []) or []:
            if getattr(it, "kind", "") != "release":
                continue
            mode = self.engine.install_mode_for(it.name)
            over = bool(overrides.get((it.name or "").lower()) in core.INSTALL_MODES)
            if mode != getattr(it, "mode", "") or over != getattr(it, "mode_over", False):
                it.mode = mode
                it.mode_over = over
                changed.append(it.key)
        if not changed:
            return
        for lv in (self.page_home.list, self.progs_list):
            for key in changed:
                row = lv.rows.get(key)
                if row is not None:
                    row.refresh()

    def bind_repo(self, key: str) -> None:
        it = next((i for i in self.items if i.key == key), None)
        if not it:
            return
        dlg = BindDialog(self, it.name, it.repo)
        if not dlg.exec():
            return
        repo = dlg.value()
        if not repo or "/" not in repo:
            self.toast.show_text("仓库格式应为 owner/repo", ok=False)
            return
        programs = self.cfg.setdefault("programs", [])
        entry = {"name": it.name, "match": it.name, "repo": repo,
                 "anchor": it.anchor or core.guess_anchor(it.path),
                 "version": it.version_spec or core.guess_version_spec(it.path)}
        for i, p in enumerate(programs):
            if (p.get("match") or "").lower() == it.name.lower():
                programs[i] = {**p, **entry}
                break
        else:
            programs.append(entry)
        self._save_cfg()
        self.toast.show_text(f"已绑定 {repo}，重新检查中…")
        QTimer.singleShot(200, self.start_scan)

    def _on_sort_changed(self, key: str) -> None:
        self.cfg.setdefault("ui", {})["sort"] = key
        for lv in (self.page_home.list, self.progs_list):
            if lv.sort_key != key:
                lv.set_sort(key)
        self._save_cfg()

    def _on_prior_changed(self, key: str) -> None:
        self.cfg.setdefault("ui", {})["prior"] = key
        for lv in (self.page_home.list, self.progs_list):
            if lv.prior != key:
                lv.set_prior(key)
        self._save_cfg()

    def _on_roots_changed(self) -> None:
        self._save_cfg()
        self.toast.show_text("检查文件夹已更新，重新扫描…")
        QTimer.singleShot(200, self.start_scan)

    def exclude_item(self, key: str) -> None:
        """右键「排除此文件夹」：写入所在根目录的排除列表，并从当前列表移除。"""
        it = next((i for i in self.items if i.key == key), None)
        if it is None:
            return
        ok, info = self.engine.exclude_path(it.path)
        if not ok:
            self.toast.show_text(info, ok=False)
            return
        # 排除一个文件夹 = 连同它的全部子文件夹一起排除。只删被点的那一行是不够的：
        # 兄弟仓库（Git-Maawork\\FGO / \\E7 …）还留在列表里，用户会以为排除没生效。
        # 用 Excludes.hit() 按路径前缀一次性过滤，再触发重扫让状态与配置一致。
        root = self.engine.owner_root(it.path) or {}
        ex = core.Excludes(root.get("path", ""), root.get("exclude", []))
        self.items = [i for i in self.items if not ex.hit(i.path)]
        self.page_home.set_items(self.items)
        self.progs_list.set_items(self.items)
        self.page_strategy.set_items(self.items)
        self._save_cfg()
        if hasattr(self, "page_settings"):
            self.page_settings.reload_roots()
        self.toast.show_text(f"已排除「{info}」及其子文件夹，重新扫描中…")
        QTimer.singleShot(200, self.start_scan)
        if self.tray is not None:
            n_upd, n_prob = core.item_counts(self.items)
            self.tray.set_tooltip(self.engine.records.get("last_scan", ""),
                                  n_upd, n_prob)

    def _save_cfg(self) -> None:
        self.cfg.setdefault("ui", {})["preset"] = THEME.preset
        g = self.normalGeometry()
        self.cfg["ui"]["geometry"] = [g.x(), g.y(), g.width(), g.height()]
        self.cfg["ui"]["theme"] = THEME.mode
        self.cfg["ui"]["blur"] = THEME.blur
        core.save_config(self.cfg)
        self._apply_schedule()

    def closeEvent(self, e):
        bg = self.cfg.get("background", {})
        if (not self._quitting and bg.get("close_to_tray", True)
                and self.tray is not None and self.tray.isVisible()):
            # 静默驻留托盘，不弹任何提示（托盘图标本身已说明程序在后台）
            e.ignore()
            self.hide()
            return
        self._shutdown()
        super().closeEvent(e)


# ---------------------------------------------------------------- 入口

def resource_path(name: str) -> str:
    base = getattr(sys, "_MEIPASS", os.path.dirname(os.path.abspath(__file__)))
    return os.path.join(base, name)


ELEVATE_RETRY_ARG = "--elevated-retry"   # v1.6.65：提权重启后带回的防循环标记（不对外公开）


def _show_error_box(text: str, title: str = "") -> None:
    """无主窗口时的系统错误弹框（测试可替换为 no-op）。"""
    try:
        ctypes.windll.user32.MessageBoxW(0, str(text), title or core.APP_NAME, 0x10)
    except Exception:
        pass


def _ensure_admin():
    """v1.6.65：程序必须管理员运行——未提权时自动请求以管理员身份重启自己。

    打包版由 exe 清单（spec 的 uac_admin=True）强制 UAC 提权，这里直接返回 None；
    源码方式用 ShellExecuteW("runas") 拉起管理员实例并让当前进程退出（返回 0）；
    用户拒绝 UAC 或提权失败返回 5。返回 None 表示已是管理员、继续启动。"""
    if os.name != "nt":
        return None
    argv = list(sys.argv[1:])
    if ELEVATE_RETRY_ARG in argv:
        sys.argv = [sys.argv[0]] + [a for a in argv if a != ELEVATE_RETRY_ARG]
    try:
        if diag.is_admin():
            return None
    except Exception:
        return None                      # 探针异常不阻塞（打包版清单已兜底）
    if ELEVATE_RETRY_ARG in argv:
        msg = ("本程序必须以管理员身份运行，但当前仍未取得管理员权限（UAC 被拒绝，"
               "或当前账户不是管理员）。请右键程序选择「以管理员身份运行」。")
        print(msg, file=sys.stderr)
        _show_error_box(msg)
        return 5
    try:
        ok, err = diag.relaunch_as_admin(argv + [ELEVATE_RETRY_ARG])
    except Exception as e:
        ok, err = False, str(e)
    if ok:
        return 0
    msg = ("本程序必须以管理员身份运行，自动请求管理员权限失败：%s。"
           "请右键程序选择「以管理员身份运行」。" % (err or "未知原因"))
    print(msg, file=sys.stderr)
    _show_error_box(msg)
    return 5


def _write_crash_text(text: str) -> None:
    """把已格式化的异常文本追加进 config/crash.log（512KB 轮转 + 600 行封顶）。"""
    try:
        log_path = os.path.join(core.config_dir(), "crash.log")
        core.rotate_crash_log(log_path)
        os.makedirs(os.path.dirname(log_path) or ".", exist_ok=True)
        with open(log_path, "a", encoding="utf-8") as f:
            f.write(f"\n===== {time.strftime('%Y-%m-%d %H:%M:%S')} =====\n{text}")
        with open(log_path, encoding="utf-8") as f:
            lines = f.readlines()
        if len(lines) > 600:
            with open(log_path, "w", encoding="utf-8") as f:
                f.writelines(lines[-600:])
    except Exception:
        pass


def main() -> int:
    # v1.6.65：必须管理员运行——未提权自动以管理员身份重启，当前进程退出
    admin_rc = _ensure_admin()
    if admin_rc is not None:
        return admin_rc
    args = [a.lower() for a in sys.argv[1:]]
    if "--help" in args or "-h" in args:
        print("用法: AutomateUpdater.exe [选项]\n"
              "说明: 本程序必须以管理员身份运行（启动时自动请求 UAC 提权，\n"
              "      源码方式 python app.py 会自动以管理员身份重启自己）。\n"
              "  --check       启动后立即检查一次版本（不受「当天已检查」限制）\n"
              "  --update      检查完自动更新全部待更新程序（已包含 --check）\n"
              "  --notify      完成后按设置的方式播报结果；单独使用则播报当前状态\n"
              "  --quit-after  任务完成后自动退出（配合计划任务；转发给常驻实例时忽略）\n"
              "  --hidden      后台静默启动，不显示窗口（别名 --tray / --silent / -t）\n"
              "  --show        把已运行实例的主窗口叫到前台（优先于 --hidden）\n"
              "  --help        显示本帮助\n"
              "示例: AutomateUpdater.exe --update --notify --quit-after --hidden\n"
              "      AutomateUpdater.exe --show")
        return 0
    # 便携自愈：能走到这里说明程序已经从当前路径启动；
    # 若 Run 键还指向旧路径（程序被移动过），马上改写成当前路径
    try:
        autostart.repair()
    except Exception:
        pass
    show = "--show" in args
    start_hidden = (any(a in ("--tray", "--silent", "--background", "--hidden", "-t")
                        for a in args) and not show)
    cli = {"check": "--check" in args,
           "update": "--update" in args,
           "notify": "--notify" in args,
           "quit_after": "--quit-after" in args,
           "show": show}

    QApplication.setHighDpiScaleFactorRoundingPolicy(
        Qt.HighDpiScaleFactorRoundingPolicy.PassThrough)
    app = QApplication(sys.argv)
    app.setApplicationName(core.APP_NAME)
    app.setApplicationDisplayName(core.APP_NAME)
    # 关窗后驻留托盘，由托盘菜单决定何时退出
    app.setQuitOnLastWindowClosed(False)
    f = QFont("Microsoft YaHei UI")
    f.setPixelSize(13)
    app.setFont(f)

    # Windows 通知需要显式的 AppUserModelID；同时在注册表里登记显示名，
    # 否则通知横幅标题直接显示 AUMID 字符串（之前是硬编码的 GitHub 用户名）
    try:
        aumid = f"{core.APP_ID}.Tray"
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(aumid)
        key = winreg.CreateKeyEx(
            winreg.HKEY_CURRENT_USER, rf"Software\Classes\AppUserModelId\{aumid}",
            0, winreg.KEY_SET_VALUE | winreg.KEY_WOW64_64KEY)
        winreg.SetValueEx(key, "DisplayName", 0, winreg.REG_SZ, core.APP_NAME)
        ico = resource_path("assets/icon.ico")
        if os.path.exists(ico):
            winreg.SetValueEx(key, "IconUri", 0, winreg.REG_SZ, os.path.abspath(ico))
        winreg.CloseKey(key)
    except Exception:
        pass

    icon_file = resource_path("assets/icon.ico")
    if os.path.exists(icon_file):
        app.setWindowIcon(QIcon(icon_file))

    # ---------- 单实例：已有进程就把它的窗口叫到前面，然后本进程退出 ----------
    ipc_key = core.APP_ID + ".single"
    probe = QLocalSocket()
    probe.connectToServer(ipc_key)
    if probe.waitForConnected(400):
        # 明确告诉常驻实例这次是「叫出窗口」还是「后台静默启动」，
        # 否则 --tray 二次启动反而把主窗口弹到前台
        try:
            probe.write(json.dumps({"show": not start_hidden,
                                    "hidden": start_hidden,
                                    "cli": cli}).encode("utf-8"))
            probe.flush()
            probe.waitForBytesWritten(400)
        except Exception:
            pass
        probe.disconnectFromServer()
        return 0

    # 后台清理下载缓存：解压失败/取消/占用超时这些分支不会删整包，
    # dlcache 里几百 MB 的 zip 和 .part 会一直堆着
    try:
        import threading
        threading.Thread(target=core.cleanup_dlcache, daemon=True).start()
    except Exception:
        pass
    # 运行期日志/残留文件：crash.log / config.save.log 已按行截断，
    # .corrupt 副本、logs/error.log、陈旧备份按「7 天没再写过」清一遍
    try:
        core.cleanup_runtime()
    except Exception:
        pass

    QLocalServer.removeServer(ipc_key)            # 清理上次异常退出留下的名字
    server = QLocalServer()
    if not server.listen(ipc_key):
        # 监听失败（另一个实例抢先 / 名字被占）：绝不能再建第二套完整实例
        print(f"无法建立单实例服务：{server.errorString()}", file=sys.stderr)
        return 0

    win = MainWindow(start_hidden=start_hidden, cli=cli)

    def _on_second_instance() -> None:
        while server.hasPendingConnections():
            conn = server.nextPendingConnection()
            state = {"buf": b"", "done": False}

            def _read(c=conn, st=state):
                st["buf"] += bytes(c.readAll())
                if st["done"]:
                    return
                try:
                    payload = json.loads(st["buf"].decode("utf-8"))
                except Exception:
                    return                  # 分包没收齐
                st["done"] = True
                if not isinstance(payload, dict):
                    return
                c = dict(payload.get("cli") or {})
                # 二次启动只是把任务交给常驻实例，不能让计划任务的 --quit-after
                # 把常驻托盘一起退掉（与日常检查器的转发语义一致）
                c.pop("quit_after", None)
                if c.get("check") or c.get("update") or c.get("notify"):
                    win._submit_cli(c)
                if payload.get("show") or not payload.get("hidden"):
                    win.show_main()

            def _try_parse(st):
                # 数据可能在 disconnected 之前就全部到达，但 readyRead 没再触发；
                # 断开前先尝试解析剩余缓冲，否则 JSON 负载会丢
                if st["done"]:
                    return
                try:
                    payload = json.loads(st["buf"].decode("utf-8"))
                except Exception:
                    return
                st["done"] = True
                if not isinstance(payload, dict):
                    return
                c = dict(payload.get("cli") or {})
                # 二次启动只是把任务交给常驻实例，不能让计划任务的 --quit-after
                # 把常驻托盘一起退掉（与日常检查器的转发语义一致）
                c.pop("quit_after", None)
                if c.get("check") or c.get("update") or c.get("notify"):
                    win._submit_cli(c)
                if payload.get("show") or not payload.get("hidden"):
                    win.show_main()

            def _on_disconnect(c=conn, st=state):
                _try_parse(st)
                # 兼容旧版只发 b"show" 的客户端
                if not st["done"] and st["buf"].strip() == b"show":
                    win.show_main()
                c.deleteLater()

            conn.readyRead.connect(_read)
            conn.disconnected.connect(_on_disconnect)
            # 连接后立即主动读一次：数据可能先于 readyRead 到达
            _read(conn, state)

    server.newConnection.connect(_on_second_instance)

    if not start_hidden:
        win.show()
    return app.exec()


_EXC_LOG = {"sig": "", "at": 0.0, "repeat": 0}


def _excepthook(exc_type, exc, tb):
    """Qt 事件循环里的异常不会冒到 main()，必须挂 excepthook 才能留下日志。

    同一个位置的异常 60 秒内只记一次，重复次数合并写入；否则槽函数里一个
    每数据块都抛的错，能在几分钟内把 crash.log 刷到几百 MB。
    """
    import traceback
    text = "".join(traceback.format_exception(exc_type, exc, tb))
    frames = traceback.extract_tb(tb)
    last_frame = frames[-1] if frames else None
    sig = (f"{exc_type.__name__}:{exc}|"
           f"{getattr(last_frame, 'filename', '')}:{getattr(last_frame, 'lineno', '')}")
    now = time.time()
    if sig == _EXC_LOG["sig"] and now - _EXC_LOG["at"] < 60:
        _EXC_LOG["repeat"] += 1
        sys.__excepthook__(exc_type, exc, tb)
        return
    try:
        if _EXC_LOG["repeat"]:
            text = ("[上一条同类异常在 60 秒内又出现 %d 次，已合并]\n" % _EXC_LOG["repeat"]) + text
    except Exception:
        pass
    _write_crash_text(text)
    _EXC_LOG.update(sig=sig, at=now, repeat=0)
    sys.__excepthook__(exc_type, exc, tb)


def _thread_excepthook(args) -> None:
    """v1.6.65：后台线程未捕获异常不再静默丢失，写入 crash.log。"""
    if getattr(args, "exc_type", None) is SystemExit:
        return
    try:
        name = getattr(getattr(args, "thread", None), "name", "") or "?"
        _write_crash_text("后台线程 %s 未捕获异常：\n%s" % (
            name, "".join(traceback.format_exception(
                args.exc_type, args.exc_value, args.exc_traceback))))
    except Exception:
        pass
    try:
        sys.__excepthook__(args.exc_type, args.exc_value, args.exc_traceback)
    except Exception:
        pass


def _unraisable_hook(unraisable) -> None:
    """v1.6.65：__del__ / 弱引用回调等无法抛出的异常（unraisable）也留痕。"""
    try:
        _write_crash_text("无法抛出的异常（unraisable，对象 %r）：\n%s" % (
            getattr(unraisable, "object", None),
            "".join(traceback.format_exception(
                unraisable.exc_type, unraisable.exc_value, unraisable.exc_traceback))))
    except Exception:
        pass


def install_crash_hooks() -> None:
    """安装全局异常钩子：主线程 / 后台线程 / unraisable 异常全部进 crash.log。"""
    sys.excepthook = _excepthook
    try:
        threading.excepthook = _thread_excepthook
    except Exception:
        pass
    try:
        sys.unraisablehook = _unraisable_hook
    except Exception:
        pass


if __name__ == "__main__":
    install_crash_hooks()
    try:
        sys.exit(main())
    except Exception as e:
        _write_crash_text(traceback.format_exc())
        try:
            _show_error_box("自动化更新器启动或运行失败：%s\n\n详细信息见 config/crash.log" % e)
        except Exception:
            pass
        sys.exit(1)
