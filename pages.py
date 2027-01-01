# -*- coding: utf-8 -*-
"""页面：首页概览、程序列表、更新策略、设置与各类弹窗。"""

from __future__ import annotations

import os
import re

from PySide6.QtCore import QPoint, QRect, QRectF, QSize, Qt, QThread, QTimer, Signal
from PySide6.QtGui import QColor, QFont, QPainter, QPen
from PySide6.QtWidgets import (QDialog, QFileDialog,
                               QFrame, QGraphicsDropShadowEffect, QGraphicsOpacityEffect,
                               QHBoxLayout, QLabel, QLayout, QLineEdit, QMessageBox,
                               QPlainTextEdit, QPushButton, QScrollArea, QSizePolicy,
                               QStackedWidget, QVBoxLayout, QWidget)

from backdrop import BACKDROP, paint_glass
from theme import (GLYPH, PRESET_HINTS, PRESET_LABELS, PRESET_ORDER, THEME, compact_btn, flat,
                   glyph_font, qc, rgba, scoped, tint)
from widgets import (Card, Chip, ExpandSetting, Glyph, NumberStepper, ProgramRow, ProgressLine,
                     SearchBox, SegmentedControl, SettingGroup, SettingRow, StatTile, TabButton,
                     ThemedCombo, ToggleSwitch, WrapLabel)


def _date_ord(s: str) -> int:
    """日期字符串 → YYYYMMDD 整数；空 / 非法值返回 0。

    Git 用 `git log --date=short`（YYYY-MM-DD），Release 用 `published_at[:10]`，
    上次更新时间是 `YYYY-MM-DD HH:MM:SS`。统一成数字比较，避免字符串字典序
    在「2024-3-5」「2024-11-05」这类非补零格式上出错。
    """
    m = re.match(r"^(\d{4})-(\d{1,2})-(\d{1,2})", (s or "").strip())
    if not m:
        return 0
    return int(m.group(1)) * 10000 + int(m.group(2)) * 100 + int(m.group(3))


def _time_ord(s: str) -> int:
    """`YYYY-MM-DD HH:MM:SS` 的时分秒部分 → HHMMSS 整数。"""
    m = re.match(r"^\d{4}-\d{1,2}-\d{1,2}[ T](\d{1,2}):(\d{2}):(\d{2})", (s or "").strip())
    if not m:
        return 0
    return int(m.group(1)) * 10000 + int(m.group(2)) * 100 + int(m.group(3))


class _DingTestWorker(QThread):
    """「发送测试」放到后台线程，避免 urlopen 卡住整个界面。"""
    done = Signal(bool, str)

    def __init__(self, cfg: dict, text: str):
        super().__init__()
        self.cfg, self.text = cfg, text

    def run(self):
        try:
            ok = core.send_dingtalk_raw(self.cfg, self.text)
            self.done.emit(bool(ok), "" if ok else "检查 Webhook 与加签密钥")
        except Exception as e:
            self.done.emit(False, str(e))

import autostart
import core
import diag


class _TokenCheckWorker(QThread):
    """后台检测 GitHub Token，避免网络等待卡住界面。"""

    done = Signal(dict)

    def __init__(self, cfg: dict):
        super().__init__()
        self.cfg = cfg

    def run(self):
        try:
            token = str((self.cfg or {}).get("github_token") or "").strip()
            proxy = core.cfg_proxy(self.cfg)
            res = core.check_github_token(token, proxy)
            if not isinstance(res, dict):
                res = {"state": "network", "ok": False, "message": "检测结果格式异常"}
        except Exception as e:
            res = {"state": "network", "ok": False,
                   "message": f"检测失败：{type(e).__name__}: {str(e)[:100]}"}
        self.done.emit(res)


def _label(text: str, size: int = 13, color_key: str = "text", bold: bool = False,
           wrap: bool = False) -> QLabel:
    p = THEME.p
    # 需要换行的用 WrapLabel：布局会按实际宽度把高度撑开，避免折行处被裁掉
    lbl = WrapLabel(text) if wrap else QLabel(text)
    f = QFont("Microsoft YaHei UI")
    f.setPixelSize(size)
    if bold:
        f.setWeight(QFont.DemiBold)
    lbl.setFont(f)
    if not wrap:
        lbl.setWordWrap(False)
    # 记下用的是哪个调色板键，主题切换时 refresh_theme 会据此重刷文字色
    lbl.setProperty("_fg_key", color_key)
    tint(lbl, getattr(p, color_key))
    return lbl


class SecretEdit(QWidget):
    """密码式输入框 + 「显示/隐藏」切换按钮。

    Webhook 的 access_token 与加签密钥都是敏感凭证，默认打码；点「显示」临时明文。
    控件对外暴露 ``edit``（内部 QLineEdit），并转发 editingFinished / text / setText。
    """

    def __init__(self, text: str = "", placeholder: str = "", width: int = 330, parent=None):
        super().__init__(parent)
        lay = QHBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(6)
        self.edit = QLineEdit(text)
        self.edit.setPlaceholderText(placeholder)
        self.edit.setEchoMode(QLineEdit.Password)
        self.edit.setMinimumWidth(width)
        lay.addWidget(self.edit, 1)
        self._btn = QPushButton("显示")
        self._btn.setObjectName("link")
        self._btn.setCursor(Qt.PointingHandCursor)
        compact_btn(self._btn, 28)
        self._btn.clicked.connect(self._toggle)
        lay.addWidget(self._btn, 0, Qt.AlignVCenter)

    def _toggle(self) -> None:
        show = self.edit.echoMode() == QLineEdit.Password
        self.edit.setEchoMode(QLineEdit.Normal if show else QLineEdit.Password)
        self._btn.setText("隐藏" if show else "显示")

    # 转发常用接口，调用方无需直接访问 .edit
    @property
    def editingFinished(self):
        return self.edit.editingFinished

    def text(self) -> str:
        return self.edit.text()

    def setText(self, text: str) -> None:
        self.edit.setText(text)


class ItemListView(QWidget):
    """可筛选的程序列表。"""

    row_update = Signal(str)
    row_redownload = Signal(str)
    row_open = Signal(str)
    row_bind = Signal(str)
    row_exclude = Signal(str)
    row_repo = Signal(str)
    row_mark = Signal(str)
    row_undo = Signal(str)
    row_skip = Signal(str)
    row_preserve = Signal(str)
    row_asset = Signal(str)
    row_strategy = Signal(str)
    sort_changed = Signal(str)
    prior_changed = Signal(str)

    FILTERS = [("all", "全部"), ("update", "有更新"), ("git", "Git"), ("release", "Release"),
               ("problem", "失败")]

    # 基础排序（决定整体顺序）
    BASES = [("name", "名称 A→Z"), ("name_desc", "名称 Z→A"),
             ("size_desc", "体积 大→小"), ("size_asc", "体积 小→大"),
             ("recent", "最近发布"), ("old", "最早发布"),
             ("updated_desc", "最近更新"), ("updated_asc", "最早更新")]
    # 特殊规则（在基础顺序上把一类项提到最前）
    PRIORS = [("update", "有更新最先"), ("none", "不额外排序"),
              ("git", "Git 优先"), ("release", "Release 优先")]

    @staticmethod
    def is_update(it) -> bool:
        return (it.state == "running" or it.status == "update"
                or (it.status == "unknown" and it.scanned))

    def __init__(self, parent=None, show_problem: bool = True):
        super().__init__(parent)
        self.items = []
        self.rows: dict[str, ProgramRow] = {}
        self.filter = "all"
        self.sort_key = "name"
        self.prior = "update"
        self.keyword = ""
        self.filters = [f for f in self.FILTERS if show_problem or f[0] != "problem"]

        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(10)

        bar = QHBoxLayout()
        bar.setSpacing(8)
        self.chips: dict[str, Chip] = {}
        for key, text in self.filters:
            chip = Chip(text, 0)
            chip.setCursor(Qt.PointingHandCursor)
            chip.clicked.connect(lambda _=False, k=key: self.set_filter(k))
            self.chips[key] = chip
            bar.addWidget(chip)
        bar.addStretch(1)
        self.search = SearchBox()
        self.search.setFixedWidth(184)
        self.search.textChanged.connect(self._on_search)
        bar.addWidget(self.search)
        self.base_combo = ThemedCombo(self.BASES, self.sort_key, 122)
        self.base_combo.setToolTip("基础排序：名称 / 体积 / 发布时间 / 上次更新时间")
        self.base_combo.changed.connect(self._on_sort)
        bar.addWidget(self.base_combo)

        self.prior_combo = ThemedCombo(self.PRIORS, self.prior, 128)
        self.prior_combo.setToolTip("特殊规则：把某一类程序提到列表最前")
        self.prior_combo.changed.connect(self._on_prior)
        bar.addWidget(self.prior_combo)
        outer.addLayout(bar)

        self.scroll = QScrollArea()
        self.scroll.setWidgetResizable(True)
        self.scroll.setFrameShape(QFrame.NoFrame)
        self.scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        holder = QWidget()
        self.list_lay = QVBoxLayout(holder)
        self.list_lay.setContentsMargins(0, 0, 6, 4)
        self.list_lay.setSpacing(8)
        self.list_lay.addStretch(1)
        self.scroll.setWidget(holder)
        outer.addWidget(self.scroll, 1)

        self.empty = QLabel("还没有检查结果，点右上角「重新检查」开始")
        self.empty.setAlignment(Qt.AlignCenter)
        tint(self.empty, THEME.p.text_muted)
        self.empty.setVisible(False)
        outer.addWidget(self.empty)

        self.set_filter("all")

    # ---------- 数据 ----------
    def set_items(self, items) -> None:
        self.items = list(items)
        for row in self.rows.values():
            # 只 hide + 延后销毁，保持父子关系：可见控件一旦脱离父级会立刻
            # 变成一个独立顶层小窗，每次重建列表都闪一批
            row.hide()
            self.list_lay.removeWidget(row)
            row.deleteLater()
        self.rows.clear()
        order = self.sorted_items()
        for it in order:
            row = ProgramRow(it)
            row.update_requested.connect(self.row_update)
            row.redownload_requested.connect(self.row_redownload)
            row.open_requested.connect(self.row_open)
            row.bind_requested.connect(self.row_bind)
            row.exclude_requested.connect(self.row_exclude)
            row.repo_requested.connect(self.row_repo)
            row.mark_requested.connect(self.row_mark)
            row.undo_requested.connect(self.row_undo)
            row.skip_requested.connect(self.row_skip)
            row.preserve_requested.connect(self.row_preserve)
            row.asset_requested.connect(self.row_asset)
            row.strategy_requested.connect(self.row_strategy)
            self.rows[it.key] = row
            self.list_lay.insertWidget(self.list_lay.count() - 1, row)
        self._update_counts()
        self.apply_filter()

    def _prior_rank(self, i) -> int:
        """特殊规则的优先级（0 提到前面）。"""
        pri = self.prior
        if pri == "update":
            return 0 if self.is_update(i) else 1
        if pri == "git":
            return 0 if i.kind == "git" else 1
        if pri == "release":
            return 0 if i.kind == "release" else 1
        return 0

    def sorted_items(self) -> list:
        """两级排序：基础规则决定整体顺序，特殊规则把某一类提到最前。

        时间类排序（发布 / 更新时间）必须保持**全局时间顺序**：以前先按时间排、
        再被「有更新最先」整体分组，选了「最近发布」看起来却不是按时间排的。
        现在这类排序把特殊规则降级为「同一天之内」的次要键；没有时间的永远垫底。
        """
        k = self.sort_key
        pr = self._prior_rank
        if k == "recent":
            return sorted(self.items, key=lambda i: (
                0 if _date_ord(i.published) else 1,
                -_date_ord(i.published), pr(i), i.name.lower()))
        if k == "old":
            return sorted(self.items, key=lambda i: (
                0 if _date_ord(i.published) else 1,
                _date_ord(i.published), pr(i), i.name.lower()))
        if k == "updated_desc":
            return sorted(self.items, key=lambda i: (
                0 if _date_ord(i.updated_at) else 1,
                -_date_ord(i.updated_at), -_time_ord(i.updated_at),
                pr(i), i.name.lower()))
        if k == "updated_asc":
            return sorted(self.items, key=lambda i: (
                0 if _date_ord(i.updated_at) else 1,
                _date_ord(i.updated_at), _time_ord(i.updated_at),
                pr(i), i.name.lower()))

        # 名称 / 体积：特殊规则仍在整体上把某一类提到最前（保持原有行为）
        if k == "name_desc":
            items = sorted(self.items, key=lambda i: i.name.lower(), reverse=True)
        elif k == "size_desc":
            items = sorted(self.items, key=lambda i: (-(i.local_size or 0), i.name.lower()))
        elif k == "size_asc":
            items = sorted(self.items, key=lambda i: (i.local_size or 0, i.name.lower()))
        else:
            items = sorted(self.items, key=lambda i: i.name.lower())
        if self.prior != "none":
            items = sorted(items, key=pr)
        return items

    def _on_sort(self, key: str = "") -> None:
        self.sort_key = key or "name"
        self._rebuild_order()
        self.sort_changed.emit(self.sort_key)

    def _on_prior(self, key: str = "") -> None:
        self.prior = key or "update"
        self._rebuild_order()
        self.prior_changed.emit(self.prior)

    def set_sort(self, key: str) -> None:
        self.sort_key = key or "name"
        self.base_combo.set_value(self.sort_key)
        self._rebuild_order()

    def set_prior(self, key: str) -> None:
        self.prior = key or "update"
        self.prior_combo.set_value(self.prior)
        self._rebuild_order()

    def _rebuild_order(self) -> None:
        """只调整行顺序，不重建控件（扫描过程中调用也很轻）。"""
        order = [it.key for it in self.sorted_items() if it.key in self.rows]
        cur = [self.list_lay.itemAt(i).widget().item.key
               for i in range(self.list_lay.count() - 1)]
        if order == cur:
            return
        for idx, key in enumerate(order):
            w = self.rows.get(key)
            if w is None:
                continue
            self.list_lay.removeWidget(w)
            self.list_lay.insertWidget(idx, w)
        self.apply_filter()

    def update_item(self, item) -> None:
        for i, old in enumerate(self.items):
            if old.key == item.key:
                self.items[i] = item
                break
        row = self.rows.get(item.key)
        if row:
            row.set_item(item)
        self._update_counts()
        self._rebuild_order()      # 扫描过程中状态变化后立刻重排，否则「有更新最先」不生效
        self.apply_filter()

    def _update_counts(self) -> None:
        counts = {
            "all": len(self.items),
            "update": sum(1 for i in self.items
                          if i.status == "update" or (i.status == "unknown" and i.scanned)),
            "git": sum(1 for i in self.items if i.kind == "git"),
            "release": sum(1 for i in self.items if i.kind == "release"),
            "problem": sum(1 for i in self.items if i.status in ("error", "skip", "unbound")),
        }
        for k, chip in self.chips.items():
            chip.set_count(counts.get(k, 0))

    def _on_search(self, text: str) -> None:
        self.keyword = text.strip().lower()
        self.apply_filter()

    def set_filter(self, key: str) -> None:
        self.filter = key
        for k, chip in self.chips.items():
            chip.set_active(k == key)
        self.apply_filter()

    def apply_filter(self) -> None:
        visible = 0
        for it in self.items:
            row = self.rows.get(it.key)
            if not row:
                continue
            ok = True
            if self.filter == "update":
                # 与 chip 计数同一判定：unknown 只有扫描过的才算「有更新」，
                # 否则数字显示 0、点进去却列出一堆待确认的程序
                ok = self.is_update(it)
            elif self.filter == "git":
                ok = it.kind == "git"
            elif self.filter == "release":
                ok = it.kind == "release"
            elif self.filter == "problem":
                ok = it.status in ("error", "skip", "unbound")
            if ok and self.keyword:
                ok = self.keyword in it.name.lower() or self.keyword in (it.repo or "").lower()
            row.setVisible(ok)
            visible += 1 if ok else 0
        self.empty.setVisible(visible == 0 and bool(self.items))
        if visible == 0 and self.items:
            self.empty.setText("没有符合条件的程序")
        self.scroll.setVisible(visible > 0 or not self.items)

    def refresh_theme(self) -> None:
        for row in self.rows.values():
            row.refresh()
        for chip in self.chips.values():
            chip.set_active(chip is self.chips.get(self.filter))
            chip._apply()
        self.search.refresh_theme()
        self.base_combo._restyle()
        self.prior_combo._restyle()
        tint(self.empty, THEME.p.text_muted)


class HomePage(QWidget):
    scan_requested = Signal()
    cancel_requested = Signal()
    update_all = Signal()
    rollback_all = Signal()
    row_update = Signal(str)
    row_redownload = Signal(str)
    row_open = Signal(str)
    row_bind = Signal(str)
    row_exclude = Signal(str)
    row_repo = Signal(str)
    row_mark = Signal(str)
    row_undo = Signal(str)
    row_skip = Signal(str)
    row_preserve = Signal(str)
    row_asset = Signal(str)
    row_strategy = Signal(str)
    sort_changed = Signal(str)
    prior_changed = Signal(str)

    def __init__(self, parent=None):
        super().__init__(parent)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(12)

        # ---------- 顶部总览 ----------
        self.hero = Card(padding=20)
        h = QVBoxLayout()
        h.setSpacing(12)

        top = QHBoxLayout()
        top.setSpacing(10)
        left = QVBoxLayout()
        left.setSpacing(3)
        self.title = _label("准备就绪", 20, "text", bold=True)
        self.subtitle = _label("点「重新检查」扫描所有程序的最新版本", 12, "text_muted")
        left.addWidget(self.title)
        left.addWidget(self.subtitle)
        top.addLayout(left, 1)

        self.scan_btn = QPushButton("重新检查")
        self.scan_btn.setObjectName("tonal")
        self.scan_btn.setCursor(Qt.PointingHandCursor)
        self.scan_btn.setFixedHeight(34)
        self.scan_btn.setMinimumWidth(96)
        self.scan_btn.clicked.connect(self._on_scan_clicked)

        self.update_btn = QPushButton("全部更新")
        self.update_btn.setObjectName("primary")
        self.update_btn.setCursor(Qt.PointingHandCursor)
        self.update_btn.setFixedHeight(34)
        self.update_btn.setMinimumWidth(104)
        self.update_btn.clicked.connect(self.update_all.emit)
        self.update_btn.setEnabled(False)

        # 一键回滚上一版（v1.6.57）：把有备份的程序全部还原到更新前状态
        self.undo_btn = QPushButton("回滚上次更新")
        self.undo_btn.setObjectName("ghost")
        self.undo_btn.setCursor(Qt.PointingHandCursor)
        self.undo_btn.setFixedHeight(34)
        self.undo_btn.setMinimumWidth(116)
        self.undo_btn.setToolTip(
            "一键把所有能还原的程序恢复到更新前的备份\n（相当于逐个右键「撤销上次更新」，无备份的程序自动跳过）")
        self.undo_btn.clicked.connect(self.rollback_all.emit)
        self.undo_btn.setEnabled(False)

        top.addWidget(self.scan_btn)
        top.addWidget(self.undo_btn)
        top.addWidget(self.update_btn)
        h.addLayout(top)

        self.progress = ProgressLine()
        self.progress.setVisible(False)
        h.addWidget(self.progress)

        self.scan_hint = _label("", 11, "text_muted")
        self.scan_hint.setVisible(False)
        h.addWidget(self.scan_hint)

        stats = QHBoxLayout()
        stats.setSpacing(12)
        self.tile_update = StatTile("—", "可更新", "accent", tint_bg=True)
        self.tile_latest = StatTile("—", "已是最新", "success", tint_bg=True)
        self.tile_problem = StatTile("—", "需要处理", "warning", tint_bg=True)
        # 时间是 19 个字符，和单个数字同样字号会喧宾夺主
        self.tile_time = StatTile("—", "上次检查", "text_dim",
                                  value_size=18)
        for t in (self.tile_update, self.tile_latest, self.tile_problem, self.tile_time):
            t.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
            stats.addWidget(t)
        h.addLayout(stats)
        self.hero.lay.addLayout(h)
        lay.addWidget(self.hero)

        # ---------- 列表 ----------
        self.list = ItemListView()
        self.list.row_update.connect(self.row_update)
        self.list.row_redownload.connect(self.row_redownload)
        self.list.row_open.connect(self.row_open)
        self.list.row_bind.connect(self.row_bind)
        self.list.row_exclude.connect(self.row_exclude)
        self.list.row_repo.connect(self.row_repo)
        self.list.row_mark.connect(self.row_mark)
        self.list.row_undo.connect(self.row_undo)
        self.list.row_skip.connect(self.row_skip)
        self.list.row_preserve.connect(self.row_preserve)
        self.list.row_asset.connect(self.row_asset)
        self.list.row_strategy.connect(self.row_strategy)
        self.list.sort_changed.connect(self.sort_changed)
        self.list.prior_changed.connect(self.prior_changed)
        lay.addWidget(self.list, 1)

        self._running = False
        self._rollback_provider = None
        self._rollback_count = 0

    def set_rollback_provider(self, fn) -> None:
        """注册「可回滚程序数量」的查询函数：每次刷新统计时自动更新回滚按钮。"""
        self._rollback_provider = fn
        self.refresh_rollback()

    def refresh_rollback(self) -> None:
        """更新「回滚上次更新」按钮的文字与可用状态。"""
        n = 0
        if callable(self._rollback_provider):
            try:
                n = int(self._rollback_provider() or 0)
            except Exception:
                n = 0
        self._rollback_count = max(0, n)
        self.undo_btn.setText(
            f"回滚上次更新（{self._rollback_count}）" if self._rollback_count else "回滚上次更新")
        self.undo_btn.setEnabled(self._rollback_count > 0 and not self._running)

    # ---------- 交互 ----------
    def _on_scan_clicked(self) -> None:
        if self._running:
            self.cancel_requested.emit()
        else:
            self.scan_requested.emit()

    def set_scan_state(self, running: bool, done: int = 0, total: int = 0, current: str = "") -> None:
        self._running = running
        self.progress.setVisible(running)
        self.scan_hint.setVisible(running)
        self.scan_btn.setText("停止检查" if running else "重新检查")
        self.scan_btn.setObjectName("danger" if running else "ghost")
        self.scan_btn.style().unpolish(self.scan_btn)
        self.scan_btn.style().polish(self.scan_btn)
        if running:
            self.progress.set_indeterminate(total == 0)
            if total:
                self.progress.set_value(done / max(1, total))
            self.scan_hint.setText(f"正在检查 {done}/{total}　{current}")
            self.title.setText("正在检查更新…")
            self.subtitle.setText("正在读取各程序的最新版本信息")
        else:
            self.progress.set_indeterminate(False)
            self.scan_hint.setVisible(False)
        self.refresh_rollback()

    def set_items(self, items) -> None:
        self.list.set_items(items)
        self.refresh_stats()

    def set_sort(self, key: str) -> None:
        self.list.set_sort(key)

    def set_prior(self, key: str) -> None:
        self.list.set_prior(key)

    def update_item(self, item) -> None:
        self.list.update_item(item)
        self.refresh_stats()

    def refresh_stats(self) -> None:
        items = self.list.items
        # 口径与托盘 / 完成提示共用 core.item_counts，避免三处各自统计
        upd, prob = core.item_counts(items)
        latest = sum(1 for i in items if i.status == "latest")
        self.tile_update.set_values(str(upd))
        self.tile_latest.set_values(str(latest))
        self.tile_problem.set_values(str(prob))
        self.tile_time.set_values(self.last_scan_time or "—")
        self.update_btn.setText(f"全部更新（{upd}）" if upd else "全部更新")
        self.update_btn.setEnabled(upd > 0 and not self._running)
        self.refresh_rollback()
        if self._running:
            return
        if not items:
            # 删光扫描目录后不能继续显示上一轮的标题（「3 个程序有新版本」）
            self.title.setText("还没有可检查的程序")
            self.subtitle.setText("到「设置 → 扫描目录」添加程序存放的文件夹")
            return
        if upd and prob:
            self.title.setText(f"{upd} 个程序有新版本，{prob} 个需要处理")
            self.subtitle.setText("「待选择」的行请右键指定下载文件；失败的可重新检查")
        elif upd:
            self.title.setText(f"{upd} 个程序有新版本")
            self.subtitle.setText("展开「日志」可查看每个程序的更新内容")
        elif prob:
            self.title.setText(f"{prob} 个程序需要处理")
            self.subtitle.setText("「待选择」的行请右键指定下载文件；失败的可重新检查")
        else:
            self.title.setText("全部已是最新")
            self.subtitle.setText(f"共检查 {len(items)} 个程序")

    last_scan_time = ""

    def refresh_theme(self) -> None:
        self.list.refresh_theme()
        tint(self.title, THEME.p.text)
        tint(self.subtitle, THEME.p.text_muted)
        tint(self.scan_hint, THEME.p.text_muted)
        for t in (self.tile_update, self.tile_latest, self.tile_problem, self.tile_time):
            t.refresh()
        self.hero.update()


class _DialogPanel(QFrame):
    """对话框的圆角底板（玻璃质感，跟随主题）。"""

    def paintEvent(self, e):
        p = THEME.p
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        rect = QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5)
        radius = max(10, min(p.radius_card, 20))       # 跟随皮肤圆角
        path = paint_glass(painter, rect, radius, self.mapToGlobal(QPoint(0, 0)), p,
                           THEME.blur_active, 0.18 if p.dark else 0.24)
        painter.setPen(QPen(qc(p.border, 0.16), 1))
        painter.drawPath(path)
        painter.end()


class ThemedDialog(QDialog):
    """无边框 + 跟随皮肤 + 可拖动的对话框，替代系统白底弹窗。"""

    def __init__(self, parent=None, title: str = "", width: int = 470):
        super().__init__(parent)
        self.setWindowFlags(Qt.Dialog | Qt.FramelessWindowHint)
        self.setAttribute(Qt.WA_TranslucentBackground, True)
        # 每次 exec() 创建新对话框：不带删除属性的话，关闭后 C++ 对象仍挂在
        # 父窗口 children 下（Python 引用已消失），常驻托盘反复打开会累积 widget
        self.setAttribute(Qt.WA_DeleteOnClose, True)
        self.setModal(True)
        self.setMinimumWidth(width)
        self._drag_pos = None

        outer = QVBoxLayout(self)
        outer.setContentsMargins(14, 14, 14, 14)      # 给投影留白
        self.panel = _DialogPanel(self)
        outer.addWidget(self.panel)
        shadow = QGraphicsDropShadowEffect(self.panel)
        shadow.setBlurRadius(30)
        shadow.setOffset(0, 8)
        shadow.setColor(QColor(0, 0, 0, 110))
        self.panel.setGraphicsEffect(shadow)

        self.body = QVBoxLayout(self.panel)
        self.body.setContentsMargins(20, 16, 20, 18)
        self.body.setSpacing(12)

        head = QHBoxLayout()
        head.setSpacing(8)
        self.title_lbl = _label(title, 14, "text", bold=True)
        head.addWidget(self.title_lbl, 1)
        close = QPushButton()
        close.setFixedSize(24, 24)
        close.setCursor(Qt.PointingHandCursor)
        close.setText(GLYPH["close"])
        f = glyph_font(10)
        close.setFont(f)
        tp = THEME.p
        close.setStyleSheet(
            f"QPushButton{{background:transparent;border:none;border-radius:6px;"
            f"color:{tp.text_muted};}}"
            f"QPushButton:hover{{background:{rgba(tp.danger, 0.85)};color:#FFFFFF;}}")
        close.clicked.connect(self.reject)
        head.addWidget(close)
        self.body.addLayout(head)

    def exec(self) -> int:
        # 弹出前截屏：对话框底板的毛玻璃要模糊「背后的真实窗口」
        BACKDROP.snapshot(self.screen())
        return super().exec()

    def mousePressEvent(self, e):
        if e.button() == Qt.LeftButton:
            self._drag_pos = e.globalPosition().toPoint() - self.frameGeometry().topLeft()
        super().mousePressEvent(e)

    def mouseMoveEvent(self, e):
        if self._drag_pos is not None and e.buttons() & Qt.LeftButton:
            self.move(e.globalPosition().toPoint() - self._drag_pos)
        super().mouseMoveEvent(e)

    def mouseReleaseEvent(self, e):
        self._drag_pos = None
        super().mouseReleaseEvent(e)

    def add_widget(self, w) -> None:
        self.body.addWidget(w)

    # ---------- 通用底部按钮 ----------
    def add_footer(self, extra: QPushButton | None = None, ok_text: str = "保存") -> QPushButton:
        """底部操作行：左侧可选的附加按钮 + 右侧「取消 / 保存」。"""
        row = QHBoxLayout()
        row.setSpacing(8)
        if extra is not None:
            extra.setCursor(Qt.PointingHandCursor)
            extra.setFixedHeight(32)
            row.addWidget(extra)
        row.addStretch(1)
        cancel = QPushButton("取消")
        cancel.setObjectName("ghost")
        cancel.setCursor(Qt.PointingHandCursor)
        cancel.setFixedHeight(32)
        cancel.clicked.connect(self.reject)
        ok = QPushButton(ok_text)
        ok.setObjectName("primary")
        ok.setCursor(Qt.PointingHandCursor)
        ok.setFixedHeight(32)
        ok.setDefault(True)
        ok.clicked.connect(self.accept)
        row.addWidget(cancel)
        row.addWidget(ok)
        self.body.addLayout(row)
        return ok


class ExcludeDialog(ThemedDialog):
    """编辑某个检查文件夹的排除项与扫描深度。"""

    def __init__(self, parent, path: str, excludes: list[str], depth: int = 4):
        super().__init__(parent, "排除文件夹", 500)
        self.path = path
        self.depth = max(1, min(8, int(depth or 4)))
        self.body.addWidget(_label(
            "每行填一个相对这个目录的文件夹路径（每行一个，不区分大小写）："
            "写 Cache 只跳过根目录下的 Cache，写 MAA\\Cache 才跳过更深处的同名目录；"
            "只匹配指定位置，但排除一个文件夹会连同它的全部子文件夹一起排除。",
            11, "text_muted", wrap=True))
        self.body.addWidget(_label(path, 11, "text_dim", wrap=True))
        self.body.addWidget(_label(
            "排除只影响「检查」：更新时哪些文件夹要保留，请到「更新策略」页的保留名单，"
            "或在程序行右键 →「更新时保留的文件夹」。",
            11, "text_muted", wrap=True))
        tp = THEME.p
        self.edit = QPlainTextEdit("\n".join(excludes))
        self.edit.setPlaceholderText("Cache\nBetterGI\\Repos\nMy-maawork")
        self.edit.setFixedHeight(146)
        self.edit.setStyleSheet(
            f"QPlainTextEdit{{background:{rgba(tp.text, 0.05 if tp.dark else 0.04)};"
            f"border:1px solid {rgba(tp.border, 0.14)};border-radius:10px;color:{tp.text};"
            f"font-family:'Consolas','Microsoft YaHei UI';font-size:12px;padding:8px 10px;}}"
            f"QPlainTextEdit:focus{{border:1px solid {rgba(tp.accent, 0.55)};}}")
        self.body.addWidget(self.edit)

        self.check_lbl = _label("", 11, "text_muted", wrap=True)
        self.body.addWidget(self.check_lbl)

        row = QWidget()
        flat(row)
        rl = QHBoxLayout(row)
        rl.setContentsMargins(0, 2, 0, 0)
        rl.setSpacing(10)
        self.depth_spin = NumberStepper(self.depth, 1, 8, 1, " 层", 96)
        self.depth_spin.valueChanged.connect(self._on_depth)
        rl.addStretch(1)
        rl.addWidget(_label("Git 仓库最多往下找几层", 11, "text_muted"))
        rl.addWidget(self.depth_spin)
        self.body.addWidget(row)
        self.add_footer()

        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.setInterval(500)
        self._timer.timeout.connect(self._validate)
        self.edit.textChanged.connect(lambda: self._timer.start())
        self._validate()

    def _on_depth(self, v) -> None:
        try:
            self.depth = max(1, min(8, int(v)))
        except Exception:
            self.depth = 4

    def _validate(self) -> None:
        """实时校验：哪些排除项在这台机器上根本没匹配到文件夹。"""
        entries = self.values()
        if not entries:
            self.check_lbl.setText("没有排除项：这个目录下的文件夹都会参与检查")
            return
        try:
            hit, miss = core.excluded_hits(self.path, entries)
        except Exception:
            self.check_lbl.setText("")
            return
        if not miss:
            self.check_lbl.setText(f"{len(hit)} 项全部匹配到文件夹，本次扫描即生效")
        else:
            self.check_lbl.setText(
                f"{len(hit)} 项已匹配 · {len(miss)} 项在这台机器上没找到："
                + "、".join(miss[:5]) + ("…" if len(miss) > 5 else ""))

    def values(self) -> list[str]:
        return [l.strip() for l in self.edit.toPlainText().splitlines() if l.strip()]


class MirrorDialog(ThemedDialog):
    """管理 GitHub 镜像 / 代理地址：按当天测速结果排序，可增删、可同步社区节点。"""

    sync_requested = Signal()

    def __init__(self, parent, mirrors: list[str], chosen: str = "",
                 ranking=None, cfg: dict | None = None):
        super().__init__(parent, "GitHub 镜像地址", 620)
        self.cfg = cfg if isinstance(cfg, dict) else {}
        self.ranking = {}
        for row in (ranking or []):
            try:
                self.ranking[str(row[1]).rstrip("/")] = int(row[0])
            except Exception:
                continue
        self.items = self._sorted([m for m in (mirrors or []) if m])
        self.chosen = chosen or ""
        self._rows: list[QWidget] = []

        self.body.addWidget(_label(
            "下载时按「镜像地址 + 原始 GitHub 地址」转发；每天自动测速一次，"
            "列表按测速结果从快到慢排列，失败的排最后。填域名或完整地址都行。",
            11, "text_muted", wrap=True))

        self.scroll = QScrollArea()
        self.scroll.setWidgetResizable(True)
        self.scroll.setFrameShape(QFrame.NoFrame)
        self.scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.scroll.setFixedHeight(204)
        self.scroll.viewport().setStyleSheet(
            "QScrollArea > QWidget { background: transparent; }")
        holder = QWidget()
        flat(holder)
        self.rows_lay = QVBoxLayout(holder)
        self.rows_lay.setContentsMargins(0, 0, 4, 0)
        self.rows_lay.setSpacing(6)
        self.scroll.setWidget(holder)
        self.body.addWidget(self.scroll)

        add_line = QHBoxLayout()
        add_line.setSpacing(8)
        self.edit = QLineEdit()
        self.edit.setPlaceholderText("https://你的代理地址/   或   gh-proxy.com")
        self.edit.setMinimumHeight(34)
        self.edit.returnPressed.connect(self._add)
        self.add_btn = QPushButton("添加")
        self.add_btn.setObjectName("soft")
        self.add_btn.setCursor(Qt.PointingHandCursor)
        self.add_btn.setFixedHeight(34)
        self.add_btn.clicked.connect(self._add)
        add_line.addWidget(self.edit, 1)
        add_line.addWidget(self.add_btn)
        self.body.addLayout(add_line)

        self.hint = _label("", 11, "text_muted")
        self.hint.setVisible(False)
        self.body.addWidget(self.hint)

        # 社区加速节点：单独存放，不混进上面可手动增删的列表
        mcfg = self.cfg.get("mirrors") or {}
        node_bar = QWidget()
        flat(node_bar)
        nl = QHBoxLayout(node_bar)
        nl.setContentsMargins(0, 6, 0, 0)
        nl.setSpacing(8)
        self.node_toggle = ToggleSwitch(bool(mcfg.get("auto_nodes", True)))
        self.node_toggle.setToolTip("每天从 hubporg/ghproxy-next 自动抓取一次公共加速节点")
        self.node_toggle.toggled.connect(self._on_auto_nodes)
        self.node_btn = QPushButton("立即同步")
        self.node_btn.setObjectName("soft")
        self.node_btn.setCursor(Qt.PointingHandCursor)
        self.node_btn.setFixedHeight(30)
        self.node_btn.clicked.connect(self._on_sync_clicked)
        nl.addWidget(self.node_toggle)
        nl.addWidget(_label("社区节点", 11, "text"))
        nl.addStretch(1)
        nl.addWidget(self.node_btn)
        self.body.addWidget(node_bar)
        self.node_lbl = _label(self._nodes_desc(), 11, "text_muted", wrap=True)
        self.body.addWidget(self.node_lbl)

        restore = QPushButton("恢复内置")
        restore.setObjectName("ghost")
        restore.setCursor(Qt.PointingHandCursor)
        restore.setFixedHeight(32)
        restore.setToolTip("把列表恢复成内置的公共镜像")
        restore.clicked.connect(self._restore)
        self.add_footer(restore)
        self._rebuild()

    # ---------- 社区节点 ----------
    def _nodes_desc(self) -> str:
        m = self.cfg.get("mirrors") or {}
        n = len(m.get("nodes") or [])
        when = str(m.get("nodes_fetched") or "")[:16]
        err = str(m.get("nodes_error") or "")
        if not self.node_toggle.isChecked():
            return "自动同步已关闭，只使用上面手动维护的地址"
        if err:
            return f"社区节点 {n} 个 · 上次同步失败：{err[-70:]}"
        if when:
            return f"已同步 {n} 个社区节点 · 上次 {when} · 每天自动更新一次并参与测速"
        return "尚未同步社区加速节点，点「立即同步」或等下次自动检查（不需要开本地加速）"

    def _on_auto_nodes(self, *_):
        self.cfg.setdefault("mirrors", {})["auto_nodes"] = self.node_toggle.isChecked()
        self.node_lbl.setText(self._nodes_desc())

    def _on_sync_clicked(self):
        self.node_btn.setEnabled(False)
        self.node_btn.setText("同步中…")
        self.sync_requested.emit()

    def set_nodes_info(self):
        """后台同步完成后由主窗口调用。"""
        self.node_btn.setEnabled(True)
        self.node_btn.setText("立即同步")
        self.node_lbl.setText(self._nodes_desc())

    # ---------- 列表 ----------
    def _order_key(self, u):
        ms = self.ranking.get(str(u).rstrip("/"))
        if ms is None:
            return (2, 0, str(u).lower())
        if ms < 0:
            return (1, 0, str(u).lower())
        return (0, ms, str(u).lower())

    def _sorted(self, urls):
        return sorted([u for u in urls if u], key=self._order_key)

    def _clear(self) -> None:
        while self.rows_lay.count():
            item = self.rows_lay.takeAt(0)
            w = item.widget()
            if w is not None:
                w.hide()
                w.deleteLater()
        self._rows.clear()

    def _tag(self, text: str, color: str) -> QLabel:
        b = QLabel(text)
        f = QFont("Microsoft YaHei UI")
        f.setPixelSize(10)
        f.setWeight(QFont.DemiBold)
        b.setFont(f)
        scoped(b, f"background: {rgba(color, 0.16)}; color: {color};"
                  f"border-radius: 8px; padding: 2px 8px;")
        return b

    def _rebuild(self) -> None:
        self._clear()
        tp = THEME.p
        if not self.items:
            self.rows_lay.addWidget(_label("列表是空的，在下面填一个地址试试", 12, "text_muted"))
        for url in self.items:
            row = QFrame()
            row.setFixedHeight(38)
            scoped(row, f"background: {rgba(tp.text, 0.05)}; border: none;"
                        f"border-radius: 10px;")
            h = QHBoxLayout(row)
            h.setContentsMargins(12, 0, 8, 0)
            h.setSpacing(8)
            lbl = _label(url, 12, "text")
            lbl.setToolTip(url)
            h.addWidget(lbl, 1)
            ms = self.ranking.get(url.rstrip("/"))
            if ms is not None:
                h.addWidget(self._tag("未响应" if ms < 0 else f"{ms} ms",
                                      tp.text_dim if ms < 0 else tp.accent))
            if url.rstrip("/") in {x.rstrip("/") for x in core.DEFAULT_MIRRORS}:
                h.addWidget(self._tag("内置", tp.text_dim))
            if self.chosen and self.chosen.rstrip("/") == url.rstrip("/"):
                h.addWidget(self._tag("当前使用", tp.accent))
            b = QPushButton("删除")
            b.setObjectName("ghost")
            b.setCursor(Qt.PointingHandCursor)
            compact_btn(b, 26)
            b.clicked.connect(lambda _=False, u=url: self._remove(u))
            h.addWidget(b)
            self.rows_lay.addWidget(row)
            self._rows.append(row)
        self.rows_lay.addStretch(1)

    def _remove(self, url: str) -> None:
        self.items = [x for x in self.items if x.rstrip("/") != url.rstrip("/")]
        if self.chosen.rstrip("/") == url.rstrip("/"):
            self.chosen = ""
        self._note(f"已从列表删掉 {url}，点保存生效")
        self._rebuild()

    def _add(self) -> None:
        u = core.normalize_mirror(self.edit.text())
        if not u:
            self._note("这个地址用不了：检查一下域名；官方 github.com 本身不用加", bad=True)
            return
        if u.rstrip("/") in {x.rstrip("/") for x in self.items}:
            self._note("列表里已经有这个地址了")
            self.edit.clear()
            return
        self.items.append(u)
        self.edit.clear()
        self._note(f"已添加 {u}，下次测速后按速度排到对应位置")
        self._rebuild()
        bar = self.scroll.verticalScrollBar()
        bar.setValue(bar.maximum())

    def _restore(self) -> None:
        self.items = self._sorted(core.DEFAULT_MIRRORS)
        self.chosen = ""
        self._note("已恢复成内置镜像列表，点保存生效")
        self._rebuild()

    def _note(self, text: str, bad: bool = False) -> None:
        self.hint.setText(text)
        self.hint.setVisible(True)
        tint(self.hint, THEME.p.danger if bad else THEME.p.text_muted)

    def values(self) -> list[str]:
        return list(self.items)


class NodesDialog(ThemedDialog):
    """社区加速节点详情：只读列表 + 当天测速明细，可立即重新同步。

    观感和「镜像地址」的管理窗口一致；节点是自动抓取的，不提供增删，
    想手动维护地址请用「镜像地址 · 管理…」。
    """

    sync_requested = Signal()

    def __init__(self, parent, cfg: dict | None = None):
        super().__init__(parent, "社区加速节点", 620)
        self.cfg = cfg if isinstance(cfg, dict) else {}
        self._rows: list[QWidget] = []

        self.body.addWidget(_label(
            "来自 hubporg/ghproxy-next 的公共加速节点，每天自动同步一次。"
            "抓取不依赖你开着本地 GitHub 加速：直连不通就用已缓存的最快线路转发。",
            11, "text_muted", wrap=True))
        self.summary = _label("", 11, "text_dim", wrap=True)
        self.body.addWidget(self.summary)

        self.scroll = QScrollArea()
        self.scroll.setWidgetResizable(True)
        self.scroll.setFrameShape(QFrame.NoFrame)
        self.scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        # 7 行 × 38px + 6 个间距 × 6px = 302，正好显示整数行，不留半截
        self.scroll.setFixedHeight(302)
        # 深色主题下 viewport 默认会填一块白底，配浅字就看不清了
        self.scroll.viewport().setStyleSheet(
            "QScrollArea > QWidget { background: transparent; }")
        holder = QWidget()
        flat(holder)
        self.rows_lay = QVBoxLayout(holder)
        self.rows_lay.setContentsMargins(0, 0, 4, 0)
        self.rows_lay.setSpacing(6)
        self.scroll.setWidget(holder)
        self.body.addWidget(self.scroll)

        foot = QHBoxLayout()
        foot.setSpacing(8)
        self.sync_btn = QPushButton("立即同步")
        self.sync_btn.setObjectName("soft")
        self.sync_btn.setCursor(Qt.PointingHandCursor)
        self.sync_btn.setFixedHeight(32)
        self.sync_btn.clicked.connect(self._on_sync)
        foot.addWidget(self.sync_btn)
        foot.addStretch(1)
        close = QPushButton("关闭")
        close.setObjectName("primary")
        close.setCursor(Qt.PointingHandCursor)
        close.setFixedHeight(32)
        close.clicked.connect(self.accept)
        foot.addWidget(close)
        self.body.addLayout(foot)
        self._rebuild()

    def _tag(self, text: str, color: str) -> QLabel:
        b = QLabel(text)
        f = QFont("Microsoft YaHei UI")
        f.setPixelSize(10)
        f.setWeight(QFont.DemiBold)
        b.setFont(f)
        scoped(b, f"background: {rgba(color, 0.16)}; color: {color};"
                  f"border-radius: 8px; padding: 2px 8px;")
        return b

    def _rebuild(self) -> None:
        while self.rows_lay.count():
            item = self.rows_lay.takeAt(0)
            w = item.widget()
            if w is not None:
                w.hide()
                w.deleteLater()
        self._rows.clear()
        m = self.cfg.get("mirrors") or {}
        nodes = [u for u in (m.get("nodes") or []) if isinstance(u, str) and u]
        nodes = core.sort_by_ranking(self.cfg, nodes)
        rank = core.mirror_ranking(self.cfg)
        chosen = str(m.get("chosen") or "").rstrip("/")
        tp = THEME.p
        if not nodes:
            self.rows_lay.addWidget(_label(
                "还没有同步到节点，点「立即同步」或等下次自动检查", 12, "text_muted"))
        for url in nodes:
            row = QFrame()
            row.setFixedHeight(38)
            scoped(row, f"background: {rgba(tp.text, 0.05)}; border: none;"
                        f"border-radius: 10px;")
            h = QHBoxLayout(row)
            h.setContentsMargins(12, 0, 10, 0)
            h.setSpacing(8)
            host = str(url).replace("https://", "").replace("http://", "").rstrip("/")
            lbl = _label(host, 12, "text")
            lbl.setToolTip(url)
            h.addWidget(lbl, 1)
            key = str(url).rstrip("/")
            ms = rank.get(key)
            if ms is None:
                h.addWidget(self._tag("未测速", tp.text_dim))
            elif ms < 0:
                h.addWidget(self._tag("未响应", tp.text_dim))
            else:
                h.addWidget(self._tag(f"{ms} ms", tp.accent))
            if chosen and chosen == key:
                h.addWidget(self._tag("当前使用", tp.accent))
            self.rows_lay.addWidget(row)
            self._rows.append(row)
        self.rows_lay.addStretch(1)
        ok = 0
        for u in nodes:
            v = rank.get(str(u).rstrip("/"))
            if v is not None and v >= 0:
                ok += 1
        when = str(m.get("nodes_fetched") or "")[:16] or "尚未同步"
        err = str(m.get("nodes_error") or "")
        self.summary.setText(
            f"共 {len(nodes)} 个节点 · 测速可用 {ok} 个 · 上次同步 {when}"
            + (f" · 上次失败：{err[-50:]}" if err else ""))

    def _on_sync(self) -> None:
        self.sync_btn.setEnabled(False)
        self.sync_btn.setText("同步中…")
        self.sync_requested.emit()

    def set_nodes_info(self) -> None:
        """后台同步完成后由主窗口调用。"""
        self.sync_btn.setEnabled(True)
        self.sync_btn.setText("立即同步")
        self._rebuild()


class ChangelogDialog(ThemedDialog):
    """版本日志：把打包进去的 update.md 原样显示出来，可滚动、可全选复制。"""

    def __init__(self, parent, text: str = "", path: str = ""):
        super().__init__(parent, "版本日志", 760)
        self.body.addWidget(_label(
            "从新到旧记录每个版本的改动；这里显示的是随程序打包的快照，"
            "仓库里的最新版请见 GitHub 上的 update.md。",
            11, "text_muted", wrap=True))
        if not text and path:
            try:
                with open(path, "r", encoding="utf-8") as f:
                    text = f.read()
            except Exception as e:
                text = f"（读取版本日志失败：{e}）"
        tp = THEME.p
        self.view = QPlainTextEdit(text or "（暂无版本日志）")
        self.view.setReadOnly(True)
        self.view.setMinimumHeight(460)
        f = QFont("Consolas")
        f.setPixelSize(12)
        self.view.setFont(f)
        self.view.setStyleSheet(
            f"QPlainTextEdit{{background:{rgba(tp.text, 0.05 if tp.dark else 0.04)};"
            f"border:1px solid {rgba(tp.border, 0.18)};border-radius:10px;"
            f"color:{tp.text};padding:10px;}}")
        self.body.addWidget(self.view, 1)
        row = QHBoxLayout()
        row.addStretch(1)
        close = QPushButton("关闭")
        close.setObjectName("ghost")
        close.setCursor(Qt.PointingHandCursor)
        close.setFixedHeight(32)
        close.clicked.connect(self.accept)
        row.addWidget(close)
        self.body.addLayout(row)


class VersionDialog(ThemedDialog):
    """手动标记本地版本：程序目录里读不到版本号时用它兜底比对。"""

    def __init__(self, parent, name: str, current: str = "", remote: str = ""):
        super().__init__(parent, "手动标记本地版本", 460)
        self.cleared = False
        self.body.addWidget(_label(f"「{name}」当前安装的是哪个版本？", 13, "text", bold=True))
        self.body.addWidget(_label("填好后会和仓库最新版比对，并作为可更新候选参与排序与批量更新。",
                                   11, "text_muted", wrap=True))
        if remote:
            self.body.addWidget(_label(f"仓库最新版本：{remote}", 11, "text_dim"))
        self.edit = QLineEdit(current)
        self.edit.setPlaceholderText("例如 1.2.3 或 v2.0.0")
        self.edit.setMinimumHeight(32)
        self.edit.returnPressed.connect(self.accept)
        self.body.addWidget(self.edit)
        extra = None
        if current:
            extra = QPushButton("清除标记")
            extra.setObjectName("danger")
            extra.clicked.connect(self._clear)
        self.add_footer(extra)

    def _clear(self) -> None:
        self.cleared = True
        self.accept()

    def value(self) -> str:
        return "" if self.cleared else self.edit.text().strip()


class ChipFlow(QLayout):
    """流式 Chip 布局：一行放不下就换行，长目录名不会被裁掉。"""

    def __init__(self, parent=None, spacing: int = 7):
        super().__init__(parent)
        self.setContentsMargins(0, 0, 0, 0)
        self.setSpacing(spacing)
        self._items: list = []

    def __del__(self):
        while self.count():
            self.takeAt(0)

    def addItem(self, item) -> None:
        self._items.append(item)

    def count(self) -> int:
        return len(self._items)

    def itemAt(self, i: int):
        return self._items[i] if 0 <= i < len(self._items) else None

    def takeAt(self, i: int):
        return self._items.pop(i) if 0 <= i < len(self._items) else None

    def expandingDirections(self):
        return Qt.Orientations(Qt.Horizontal)

    def hasHeightForWidth(self) -> bool:
        return True

    def _lines(self, avail_w: int) -> list:
        lines, cur, cur_w = [], [], 0
        sp = self.spacing()
        for item in self._items:
            w = item.sizeHint().width()
            add = w + (sp if cur else 0)
            if cur and cur_w + add > avail_w:
                lines.append(cur)
                cur, cur_w = [item], w
            else:
                cur.append(item)
                cur_w += add
        if cur:
            lines.append(cur)
        return lines

    def heightForWidth(self, w: int) -> int:
        m = self.contentsMargins()
        rows = len(self._lines(max(0, w - m.left() - m.right())))
        return rows * 32 + max(0, rows - 1) * self.spacing() + m.top() + m.bottom()

    def setGeometry(self, rect: QRect) -> None:
        super().setGeometry(rect)
        m = self.contentsMargins()
        eff = rect.adjusted(m.left(), m.top(), -m.right(), -m.bottom())
        sp = self.spacing()
        y = eff.y()
        for line in self._lines(max(0, eff.width())):
            h = max(it.sizeHint().height() for it in line)
            x = eff.x()
            for it in line:
                w = it.sizeHint().width()
                it.setGeometry(QRect(x, y, w, h))
                x += w + sp
            y += h + sp

    def sizeHint(self) -> QSize:
        w = self.geometry().width() or 460
        return QSize(w, self.heightForWidth(w))

    def clear(self) -> None:
        while self.count():
            it = self.takeAt(0)
            w = it.widget()
            if w is not None:
                w.deleteLater()


class PreserveDialog(ThemedDialog):
    """单个程序：按实际生效语义展示并编辑更新时保留的文件夹关键词。

    v1.6.61：候选只列程序目录里真实存在的一级子文件夹，按「名字包含关键词」的
    实际匹配规则点亮；已配置但未命中任何目录的关键词单独列在下方，不再混入目录
    清单被默认勾选。点击目录会同步增删对应的保留关键词。
    """

    def __init__(self, parent, name: str, path: str, current: list[str], custom: bool):
        super().__init__(parent, "更新时保留的文件夹", 580)
        self.chosen: list[str] | None = None      # None 表示跟随全局设置
        self._follow = False
        self._custom = custom
        self._keywords = core.preserve_keywords(current)
        self._dirs = self._candidates(path)
        self._dirty = False

        self.body.addWidget(_label(f"「{name}」", 13, "text", bold=True))
        self.body.addWidget(_label(
            "按实际生效规则展示：目标目录第一层里，名字包含任一保留关键词的文件夹"
            "原样保留（不删除、也不被新版覆盖）；点亮或取消会同步调整关键词。",
            11, "text_muted", wrap=True))

        self.chips: dict[str, Chip] = {}
        box = QWidget()
        flat(box)
        self.dir_flow = ChipFlow(box, spacing=7)
        for nm in self._dirs:
            c = Chip(nm)
            c.clicked.connect(lambda _=False, n=nm: self._toggle_dir(n))
            self.chips[nm] = c
            self.dir_flow.addWidget(c)

        self.scroll = None
        if self._dirs:
            scroll = QScrollArea()
            self.scroll = scroll
            scroll.setWidgetResizable(True)
            scroll.setFrameShape(QFrame.NoFrame)
            scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
            flat(scroll)
            flat(scroll.viewport())
            scroll.setWidget(box)
            scroll.setFixedHeight(230)
            self.body.addWidget(scroll)
            QTimer.singleShot(0, self._fit_scroll)
        else:
            self.body.addWidget(_label("这个程序目录里还没有子文件夹。", 11, "text_muted"))

        # 配置里有、但当前目录中没有匹配文件夹的关键词：单独展示，避免伪装成目录
        self.orphan_lbl = _label("", 11, "text_muted", wrap=True)
        self.body.addWidget(self.orphan_lbl)
        self.orphan_box = QWidget()
        flat(self.orphan_box)
        self.orphan_lay = ChipFlow(self.orphan_box, spacing=7)
        self.body.addWidget(self.orphan_box)

        self.extra = QLineEdit("")
        self.extra.setPlaceholderText("还可以补充关键词，用逗号分隔（如 mods, plugins）")
        self.extra.setMinimumHeight(32)
        self.body.addWidget(self.extra)

        self.hint = _label("", 11, "text_muted", wrap=True)
        self.body.addWidget(self.hint)
        self._sync()

        extra_btn = QPushButton("跟随全局")
        extra_btn.setObjectName("ghost")
        extra_btn.setToolTip("清除本程序的单独设置，改回设置页里的全局保留列表")
        extra_btn.clicked.connect(self._follow_global)
        self.add_footer(extra_btn)

    # ---------- 数据 ----------
    @staticmethod
    def _candidates(path: str) -> list[str]:
        found = []
        try:
            for nm in os.listdir(path):
                full = os.path.join(path, nm)
                if not os.path.isdir(full) or nm.startswith("."):
                    continue
                if nm.lower() in ("cache", "_backup", "_updater", "__pycache__"):
                    continue
                found.append(nm)
        except Exception:
            pass
        return sorted(found, key=lambda s: (s.lower(), s))

    def _hits(self, nm: str) -> list[str]:
        low = nm.lower()
        return [k for k in self._keywords if k in low]

    def _sync(self) -> None:
        for nm, c in self.chips.items():
            hits = self._hits(nm)
            c.set_active(bool(hits))
            c.setToolTip(("保留中（命中关键词：%s）" % "、".join(hits)) if hits
                         else "点击把「%s」加入保留关键词" % nm)

        orphans = [k for k in self._keywords if not any(k in nm.lower() for nm in self._dirs)]
        self.orphan_lay.clear()
        self.orphan_lbl.setText(
            "已配置关键词（当前目录没有匹配的文件夹，点击可移除）：" if orphans else "")
        self.orphan_lbl.setVisible(bool(orphans))
        self.orphan_box.setVisible(bool(orphans))
        for k in orphans:
            c = Chip(k)
            c.set_active(True)
            c.setToolTip("当前目录未命中；点击移除此关键词")
            c.clicked.connect(lambda _=False, key=k: self._remove_keyword(key))
            self.orphan_lay.addWidget(c)

    def _fit_scroll(self) -> None:
        if self.scroll is None:
            return
        w = self.scroll.viewport().width()
        h = self.dir_flow.heightForWidth(w)
        self.scroll.setFixedHeight(min(230, max(39, h + 6)))

        if self._dirty:
            self.hint.setText("已修改：保存后仅对当前程序生效，其余程序不受影响。")
        elif self._custom:
            self.hint.setText("当前使用本程序单独的保留列表；点「跟随全局」可恢复。")
        else:
            self.hint.setText("当前沿用「设置 → 更新策略」里的全局保留列表。")
        self.hint.setVisible(True)

    def _toggle_dir(self, nm: str) -> None:
        hits = self._hits(nm)
        if hits:
            for k in hits:
                self._keywords.remove(k)
        elif nm.lower() not in [k.lower() for k in self._keywords]:
            self._keywords.append(nm)
        self._dirty = True
        self._sync()

    def _remove_keyword(self, key: str) -> None:
        if key in self._keywords:
            self._keywords.remove(key)
            self._dirty = True
            self._sync()

    def values(self) -> list[str]:
        out = list(self._keywords)
        for raw in self.extra.text().replace("，", ",").split(","):
            raw = raw.strip()
            if raw and all(raw.lower() != v.lower() for v in out):
                out.append(raw)
        return out

    def _follow_global(self) -> None:
        self._follow = True
        self.accept()

    def accept(self) -> None:
        if not self._follow:
            self.chosen = self.values()
        super().accept()


class RootRow(QWidget):
    changed = Signal()
    removed = Signal(str)

    def __init__(self, cfg_root: dict, parent=None):
        super().__init__(parent)
        self.root = cfg_root
        self.setFixedHeight(56)
        lay = QHBoxLayout(self)
        lay.setContentsMargins(12, 8, 10, 8)
        lay.setSpacing(10)

        self.icon = Glyph("folder", 16, THEME.p.accent)
        lay.addWidget(self.icon)

        col = QVBoxLayout()
        col.setSpacing(2)
        self.path_lbl = QLabel(cfg_root.get("path", ""))
        f = QFont("Microsoft YaHei UI")
        f.setPixelSize(13)
        self.path_lbl.setFont(f)
        tint(self.path_lbl, THEME.p.text)
        self.sub_lbl = QLabel()
        f2 = QFont("Microsoft YaHei UI")
        f2.setPixelSize(11)
        self.sub_lbl.setFont(f2)
        tint(self.sub_lbl, THEME.p.text_muted)
        col.addWidget(self.path_lbl)
        col.addWidget(self.sub_lbl)
        lay.addLayout(col, 1)

        self.toggle = ToggleSwitch(bool(cfg_root.get("enabled", True)))
        self.toggle.toggled.connect(self._on_toggle)
        lay.addWidget(self.toggle)

        self.ex_btn = QPushButton("排除…")
        self.ex_btn.setObjectName("ghost")
        compact_btn(self.ex_btn, 28)
        self.ex_btn.setCursor(Qt.PointingHandCursor)
        self.ex_btn.clicked.connect(self._edit_excludes)
        lay.addWidget(self.ex_btn)

        self.del_btn = QPushButton("移除")
        self.del_btn.setObjectName("danger")
        compact_btn(self.del_btn, 28)
        self.del_btn.setCursor(Qt.PointingHandCursor)
        self.del_btn.clicked.connect(lambda: self.removed.emit(self.root.get("path", "")))
        lay.addWidget(self.del_btn)

        self._refresh_sub()

    def _refresh_sub(self) -> None:
        ex = self.root.get("exclude", [])
        depth = self.root.get("depth", 4)
        self.sub_lbl.setText(f"排除 {len(ex)} 项（含子文件夹） · 扫描深度 {depth}" if ex
                             else f"未设置排除 · 扫描深度 {depth}")
        if ex:
            self.sub_lbl.setToolTip("排除项（只匹配填写的位置）：\n" + "\n".join(f"· {e}" for e in ex)
                                    + "\n\n被排除的文件夹连同其全部子文件夹都不参与检查")
        else:
            self.sub_lbl.setToolTip("还没有排除任何文件夹")

    def _on_toggle(self, on: bool) -> None:
        self.root["enabled"] = on
        self.changed.emit()

    def _edit_excludes(self) -> None:
        dlg = ExcludeDialog(self.window(), self.root.get("path", ""),
                            self.root.get("exclude", []), self.root.get("depth", 4))
        if dlg.exec():
            self.root["exclude"] = dlg.values()
            self.root["depth"] = dlg.depth
            self._refresh_sub()
            self.changed.emit()

    def paintEvent(self, e):
        from PySide6.QtCore import QRectF
        from PySide6.QtGui import QPainter, QPainterPath, QPen
        from theme import qc
        p = THEME.p
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        path = QPainterPath()
        rect = QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5)
        path.addRoundedRect(rect, max(9, p.radius_btn), max(9, p.radius_btn))
        painter.fillPath(path, qc(p.text, 0.045))
        painter.setPen(QPen(qc(p.border, p.border_alpha * 0.9), 1))
        painter.drawPath(path)
        painter.end()


class SettingsPage(QWidget):
    """设置页：顶部分页 + 「分组标题 / 设置行」列表。"""

    PROXY_DESC = "自动探测（端口见下方）或手动指定，也可以完全不用"

    theme_changed = Signal()
    roots_changed = Signal()
    config_changed = Signal()
    mirrors_changed = Signal()
    mirror_probe_requested = Signal()
    mirror_manage_requested = Signal()
    nodes_sync_requested = Signal()
    nodes_view_requested = Signal()
    autostart_requested = Signal(bool)
    proxy_changed = Signal()
    changelog_requested = Signal()
    bindings_export_requested = Signal()
    bindings_import_requested = Signal()

    def __init__(self, cfg: dict, parent=None):
        super().__init__(parent)
        self.cfg = cfg
        self._seg_controls: list = []

        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(8)

        bar = QHBoxLayout()
        bar.setContentsMargins(2, 0, 0, 0)
        bar.setSpacing(20)
        self.tab_general = TabButton("一般设置")
        self.tab_about = TabButton("关于")
        self.tab_general.clicked.connect(lambda: self.switch_tab(0))
        self.tab_about.clicked.connect(lambda: self.switch_tab(1))
        bar.addWidget(self.tab_general)
        bar.addWidget(self.tab_about)
        bar.addStretch(1)
        outer.addLayout(bar)

        self.stack = QStackedWidget()
        outer.addWidget(self.stack, 1)
        self.page_general = self._scroll_page()
        self.page_about = self._scroll_page()
        self.stack.addWidget(self.page_general)
        self.stack.addWidget(self.page_about)

        g = self.page_general.lay
        self._build_appearance(g)
        self._build_background(g)
        self._build_roots(g)
        self._build_network(g)
        g.addStretch(1)

        a = self.page_about.lay
        self._build_about(a)
        a.addStretch(1)

        try:
            idx = int((self.cfg.get("ui") or {}).get("settings_tab", 0))
        except Exception:
            idx = 0
        self.switch_tab(idx if idx in (0, 1) else 0)

    # ---------- 结构 ----------
    def _scroll_page(self) -> QScrollArea:
        sc = QScrollArea()
        sc.setWidgetResizable(True)
        sc.setFrameShape(QFrame.NoFrame)
        sc.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        holder = QWidget()
        lay = QVBoxLayout(holder)
        lay.setContentsMargins(0, 4, 10, 22)
        lay.setSpacing(8)
        sc.setWidget(holder)
        sc.lay = lay
        return sc

    def switch_tab(self, idx: int) -> None:
        self.stack.setCurrentIndex(idx)
        self.tab_general.set_checked(idx == 0)
        self.tab_about.set_checked(idx == 1)
        self.cfg.setdefault("ui", {})["settings_tab"] = idx

    def _group(self, lay: QVBoxLayout, text: str) -> None:
        lay.addWidget(SettingGroup(text))

    def _row(self, lay: QVBoxLayout, icon: str, title: str, desc: str = "",
             control=None, content=None) -> SettingRow:
        row = SettingRow(icon, title, desc, control, content)
        lay.addWidget(row)
        return row

    def _sub_line(self, title: str, desc: str, control=None) -> QWidget:
        """展开卡片内部的一行：左标题说明 + 右侧控件。"""
        box = QWidget()
        flat(box)
        lay = QHBoxLayout(box)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(14)
        col = QVBoxLayout()
        col.setSpacing(2)
        col.addWidget(_label(title, 12, "text_dim"))
        if desc:
            col.addWidget(_label(desc, 11, "text_muted", wrap=True))
        lay.addLayout(col, 1)
        if control is not None:
            lay.addWidget(control, 0, Qt.AlignVCenter)
        return box

    def _segmented(self, items, current: str, on_pick) -> SegmentedControl:
        ctl = SegmentedControl(items, current)
        ctl.changed.connect(on_pick)
        self._seg_controls.append(ctl)
        return ctl

    def _style_segmented(self) -> None:
        for ctl in self._seg_controls:
            ctl.restyle()

    # ---------- 外观 ----------
    def _build_appearance(self, lay: QVBoxLayout) -> None:
        self._group(lay, "用户界面")
        skin = self._segmented([(k, PRESET_LABELS[k]) for k in PRESET_ORDER],
                               THEME.preset, self._on_preset)
        for key in PRESET_ORDER:
            skin.set_tooltip(key, PRESET_HINTS[key])
        self._row(lay, "settings", "皮肤样式", "亚克力玻璃 / 莫奈 Material You / Miuix 澎湃 OS", skin)

        mode = self._segmented([("auto", "跟随系统"), ("light", "浅色"), ("dark", "深色")],
                               THEME.mode, self._on_mode)
        self._row(lay, "bright", "明暗模式", "默认跟随系统，也可手动切换", mode)

        self.blur_toggle = ToggleSwitch(bool(self.cfg.get("ui", {}).get("blur", True)))
        self.blur_toggle.toggled.connect(self._on_blur)
        self.blur_row = self._row(lay, "funnel", "毛玻璃模糊",
                                  "关闭后背景不再模糊，低配机器更流畅", self.blur_toggle)
        self._sync_blur_control()
        self._style_segmented()

    def _sync_blur_control(self) -> None:
        """Miuix 之类不使用毛玻璃的皮肤，把开关禁用并说明，别让用户白点。"""
        if not hasattr(self, "blur_toggle"):
            return
        ok = bool(getattr(THEME.p, "support_blur", True))
        self.blur_toggle.setEnabled(ok)
        if hasattr(self, "blur_row"):
            self.blur_row.set_desc("关闭后背景不再模糊，低配机器更流畅" if ok
                                   else "当前皮肤不使用毛玻璃，此开关无效")

    def _on_preset(self, key: str) -> None:
        THEME.set_preset(key)
        self.cfg.setdefault("ui", {})["preset"] = key
        self._sync_blur_control()
        self.config_changed.emit()
        self.theme_changed.emit()

    def _on_mode(self, key: str) -> None:
        THEME.set_mode(key)
        self.cfg.setdefault("ui", {})["theme"] = key
        self.config_changed.emit()
        self.theme_changed.emit()

    def _on_blur(self, on: bool) -> None:
        THEME.set_blur(on)
        self.cfg.setdefault("ui", {})["blur"] = on
        self.config_changed.emit()
        self.theme_changed.emit()

    # ---------- 后台运行与自动更新 ----------
    def _build_background(self, lay: QVBoxLayout) -> None:
        bg = self.cfg.setdefault("background", {})
        self._group(lay, "后台与自动更新")

        self.tray_toggle = ToggleSwitch(bool(bg.get("close_to_tray", True)))
        self.tray_toggle.toggled.connect(self._save_background)
        self._row(lay, "apps", "关闭窗口时最小化到托盘",
                  "关闭后继续后台运行，托盘右键「退出」才结束", self.tray_toggle)

        self.startup_toggle = ToggleSwitch(autostart.is_enabled())
        self.startup_toggle.toggled.connect(lambda on: self.autostart_requested.emit(on))
        self._row(lay, "rocket", "开机自动启动",
                  "开机后台静默运行；移动文件夹后重新开启一次",
                  self.startup_toggle)

        # v1.6.10：这个开关只管「常驻时按间隔查版本」，不再决定启动首次检查。
        # 启动今天第一次打开固定跑完整流程，准备步骤由网络页那两个开关控制。
        self.sched_toggle = ToggleSwitch(bool(bg.get("check_enabled", True)))
        self.sched_toggle.toggled.connect(self._save_background)
        self.sched_row = self._row(
            lay, "clock", "后台自动检查更新", "", self.sched_toggle)

        self.interval_spin = NumberStepper(
            int(bg.get("interval_min") or 60), 5, 1440, 5, " 分钟", 108)
        self.interval_spin.valueChanged.connect(self._save_background)
        self._row(lay, "timer", "后台检查间隔",
                  "程序运行时每隔这么久查一次版本；测速与节点仍每天只做一次", self.interval_spin)

        # v1.6.56：每日固定时刻检查（HH:MM，留空关闭）
        self.daily_edit = QLineEdit(str(bg.get("daily_check_time") or ""), self)
        self.daily_edit.setPlaceholderText("HH:MM，留空关闭")
        self.daily_edit.setFixedWidth(150)
        self.daily_edit.editingFinished.connect(self._save_daily_time)
        self.daily_row = self._row(
            lay, "clock", "每日固定时刻检查",
            "到点自动查一次版本（当天只查一次）；与按间隔检查互不影响", self.daily_edit)

        self.auto_combo = ThemedCombo(
            [("off", "只通知，不自动更新"), ("notify", "静默更新，完成后提示"),
             ("silent", "完全静默更新（不打扰）")],
            bg.get("auto_mode", "off"), 196)
        self.auto_combo.changed.connect(self._save_background)
        self._row(lay, "download", "发现新版本时",
                  "静默更新会在后台直接替换文件，覆盖前先备份", self.auto_combo)

        # v1.6.56：程序绑定配置导出 / 导入（仓库绑定、手动版本、安装策略、保留名单、删除方式）
        bind_row = QWidget()
        flat(bind_row)
        brl = QHBoxLayout(bind_row)
        brl.setContentsMargins(0, 0, 0, 0)
        brl.setSpacing(10)
        btn_exp = QPushButton("导出绑定")
        btn_exp.setObjectName("soft")
        btn_exp.setCursor(Qt.PointingHandCursor)
        btn_exp.setFixedHeight(30)
        btn_exp.clicked.connect(self.bindings_export_requested.emit)
        btn_imp = QPushButton("导入绑定")
        btn_imp.setObjectName("soft")
        btn_imp.setCursor(Qt.PointingHandCursor)
        btn_imp.setFixedHeight(30)
        btn_imp.clicked.connect(self.bindings_import_requested.emit)
        brl.addWidget(btn_exp)
        brl.addWidget(btn_imp)
        brl.addStretch(1)
        self._row(lay, "link", "程序绑定配置",
                  "把程序仓库绑定 / 手动版本 / 安装策略 / 保留名单 / 删除方式导出为 JSON，"
                  "便于备份或迁移到其它机器", bind_row)

        # ---- 通知方式：一个可展开的设置项，里面放全部通知相关设置 ----
        body = QWidget()
        flat(body)
        bl2 = QVBoxLayout(body)
        bl2.setContentsMargins(0, 0, 0, 0)
        bl2.setSpacing(14)

        chips_box = QWidget()
        flat(chips_box)
        il = QHBoxLayout(chips_box)
        il.setContentsMargins(0, 0, 0, 0)
        il.setSpacing(7)
        self.notify_chips: dict[str, Chip] = {}
        self._notify_state: dict[str, bool] = {}
        chosen = set(bg.get("notify_methods") or ["tray"])
        for key, text in (("tray", "系统通知"), ("dingtalk", "钉钉机器人"), ("window", "弹出主界面")):
            on = key in chosen
            c = Chip(text)
            c.set_active(on)
            c.clicked.connect(lambda _=False, k=key, cc=c: self._toggle_notify(k, cc))
            self.notify_chips[key] = c
            self._notify_state[key] = on
            il.addWidget(c)
        bl2.addWidget(self._sub_line("推送渠道", "可多选；都不选时只用系统通知", chips_box))


        self.webhook_edit = SecretEdit(self.cfg.get("dingtalk", {}).get("webhook", ""),
                                       "https://oapi.dingtalk.com/robot/send?access_token=…")
        self.webhook_edit.edit.editingFinished.connect(self._save_ding)
        self.secret_edit = SecretEdit(self.cfg.get("dingtalk", {}).get("secret", ""),
                                      "SEC…（加签密钥）")
        self.secret_edit.edit.editingFinished.connect(self._save_ding)

        ding_box = QWidget()
        flat(ding_box)
        dl = QVBoxLayout(ding_box)
        dl.setContentsMargins(0, 0, 0, 0)
        dl.setSpacing(14)
        dl.addWidget(self._sub_line("Webhook 端点",
                                    "在钉钉群机器人设置里获取 access_token 链接",
                                    self.webhook_edit))
        dl.addWidget(self._sub_line("加签密钥",
                                    "安全设置里选择「加签」后得到的 SEC 开头字符串",
                                    self.secret_edit))
        test_row = QWidget()
        flat(test_row)
        tl = QHBoxLayout(test_row)
        tl.setContentsMargins(0, 0, 0, 0)
        tl.setSpacing(12)
        self.ding_test_lbl = _label("", 11, "text_muted", wrap=True)
        tl.addWidget(self.ding_test_lbl, 1)
        self.test_btn = QPushButton("发送测试")
        self.test_btn.setObjectName("soft")
        self.test_btn.setCursor(Qt.PointingHandCursor)
        self.test_btn.setFixedHeight(30)
        self.test_btn.clicked.connect(self._test_ding)
        tl.addWidget(self.test_btn)
        dl.addWidget(test_row)
        bl2.addWidget(ding_box)
        self.ding_box = ding_box

        self.notify_card = ExpandSetting("notify", "通知方式", "", body=body)
        lay.addWidget(self.notify_card)

        self._refresh_bg_hint()
        self._sync_ding_visibility()

    def _refresh_bg_hint(self) -> None:
        if not hasattr(self, "sched_row"):
            return
        bg = self.cfg.get("background", {})
        try:
            mins = max(5, min(1440, int(bg.get("interval_min") or 60)))
        except (TypeError, ValueError):
            mins = 60
        if not bg.get("check_enabled", True):
            self.sched_row.set_desc(
                "已关闭后台定时检查；今天首次打开仍会检查一次")
            return
        self.sched_row.set_desc(
            f"每 {mins} 分钟检查一次；今天首次打开会先测速 / 拉节点再检查")

    def _toggle_notify(self, key: str, chip) -> None:
        on = not self._notify_state.get(key, False)
        self._notify_state[key] = on
        chip.set_active(on)
        self._save_background()
        self._sync_ding_visibility()

    def _notify_summary(self) -> str:
        names = {"tray": "系统通知", "dingtalk": "钉钉机器人", "window": "弹出主界面"}
        picked = [names[k] for k in ("tray", "dingtalk", "window")
                  if self._notify_state.get(k)]
        return " · ".join(picked) if picked else "未选择（默认只用系统通知）"

    def _sync_ding_visibility(self) -> None:
        """勾选钉钉时才显示 Webhook / 加签密钥。"""
        on = bool(self._notify_state.get("dingtalk", False))
        if hasattr(self, "ding_box"):
            self.ding_box.setVisible(on)
            if self.notify_card.is_open():
                QTimer.singleShot(0, lambda: self.notify_card.set_open(True))
        if hasattr(self, "notify_card"):
            self.notify_card.set_summary(self._notify_summary())
        self.cfg.setdefault("dingtalk", {})["enabled"] = on

    def _test_ding(self) -> None:
        # 输入框可能还没失焦（editingFinished 未发），先把当前文本落进 cfg 再测
        self._save_ding()
        cfg = self.cfg.get("dingtalk", {})
        if not (cfg.get("webhook") or "").strip():
            self.ding_test_lbl.setText("先填写 Webhook 端点再测试")
            return
        w = getattr(self, "_ding_test_worker", None)
        if w is not None and w.isRunning():
            # 先判断再改文字：以前先把标签改成"正在发送"再 return，
            # 这一轮的 done 信号不会再来，标签就永久卡在"正在发送"
            self.ding_test_lbl.setText("上一条测试消息还在发送中…")
            return
        self.ding_test_lbl.setText("正在发送测试消息…")
        w = _DingTestWorker(cfg, "### 测试消息\n\n如果你看到这条，说明通知配置是通的。")
        w.done.connect(self._on_ding_test_done)
        self._ding_test_worker = w
        w.start()

    def _on_ding_test_done(self, ok: bool, info: str) -> None:
        self.ding_test_lbl.setText("测试消息已发送，去群里看看" if ok
                                   else "发送失败：" + (info or "检查 Webhook 与加签密钥"))

    def _save_daily_time(self) -> None:
        """每日固定时刻输入完成：校验 HH:MM，非法恢复原值并提示。"""
        raw = self.daily_edit.text().strip()
        v = core.norm_hhmm(raw)
        if raw and not v:
            old = self.cfg.get("background", {}).get("daily_check_time", "") or ""
            self.daily_edit.setText(old)
            self.daily_row.set_desc("时刻格式不正确（应为 HH:MM），已恢复原值；留空关闭")
            return
        self.daily_edit.setText(v)
        self.cfg.setdefault("background", {})["daily_check_time"] = v
        self.daily_row.set_desc(
            f"每天 {v} 自动查一次版本（当天只查一次）；与按间隔检查互不影响"
            if v else "到点自动查一次版本（当天只查一次）；与按间隔检查互不影响")
        self.config_changed.emit()   # 走 app._save_cfg：落盘 + 重设定时器

    def _save_background(self, *_):
        bg = self.cfg.setdefault("background", {})
        bg["close_to_tray"] = self.tray_toggle.isChecked()
        if hasattr(self, "sched_toggle"):
            bg["check_enabled"] = self.sched_toggle.isChecked()
        if hasattr(self, "interval_spin"):
            bg["interval_min"] = int(self.interval_spin.value())
        if hasattr(self, "auto_combo"):
            bg["auto_mode"] = self.auto_combo.value() or "off"
        if hasattr(self, "_notify_state"):
            bg["notify_methods"] = [k for k, on in self._notify_state.items()
                                    if on] or ["tray"]
        self._refresh_bg_hint()
        self.config_changed.emit()

    def refresh_background(self) -> None:
        self.startup_toggle.blockSignals(True)
        self.startup_toggle.setChecked(autostart.is_enabled())
        self.startup_toggle.blockSignals(False)
        if hasattr(self, "daily_edit"):
            self.daily_edit.setText(
                str(self.cfg.get("background", {}).get("daily_check_time") or ""))

    # ---------- 检查文件夹 ----------
    def _build_roots(self, lay: QVBoxLayout) -> None:
        self._group(lay, "检查文件夹")
        holder = Card(padding=12)
        self.roots_box = QVBoxLayout()
        self.roots_box.setSpacing(6)
        holder.lay.addLayout(self.roots_box)
        add = QPushButton("+  添加文件夹")
        add.setObjectName("soft")
        add.setCursor(Qt.PointingHandCursor)
        add.setFixedHeight(34)
        add.clicked.connect(self._add_root)
        holder.lay.addWidget(add)
        lay.addWidget(holder)
        self._render_roots()

    def _render_roots(self) -> None:
        while self.roots_box.count():
            w = self.roots_box.takeAt(0).widget()
            if w:
                w.hide()            # 先隐藏再销毁，脱离父级会变成顶层小窗闪一下
                w.deleteLater()
        for r in self.cfg.get("roots", []):
            row = RootRow(r)
            row.changed.connect(self._roots_dirty)
            row.removed.connect(self._remove_root)
            self.roots_box.addWidget(row)

    def reload_roots(self) -> None:
        """外部（右键排除）改了排除列表后刷新显示。"""
        self._render_roots()

    def _roots_dirty(self) -> None:
        self.roots_changed.emit()

    def _add_root(self) -> None:
        path = QFileDialog.getExistingDirectory(self, "选择要检查的文件夹")
        if not path:
            return
        path = os.path.normpath(path)
        for r in self.cfg.get("roots", []):
            if os.path.normpath(r.get("path", "")).lower() == path.lower():
                QMessageBox.information(self, "已存在", "这个文件夹已经在列表里了")
                return
        self.cfg.setdefault("roots", []).append(
            {"path": path, "exclude": ["Cache", ".git", "node_modules"], "depth": 4, "enabled": True})
        self._render_roots()
        self.roots_changed.emit()

    def _remove_root(self, path: str) -> None:
        self.cfg["roots"] = [r for r in self.cfg.get("roots", [])
                             if os.path.normpath(r.get("path", "")) != os.path.normpath(path)]
        self._render_roots()
        self.roots_changed.emit()

    # ---------- 网络 ----------
    def _mirror_summary(self) -> str:
        m = self.cfg.get("mirrors", {})
        n = len(core.all_mirror_candidates(self.cfg))
        chosen = (m.get("chosen") or "").strip()
        if not m.get("enabled", True):
            return f"镜像加速已关闭，全部走直连 / 本地代理（{n} 个候选已停用）"
        if not chosen:
            return f"共 {n} 个候选镜像，尚未测速（下次检查时自动挑最快的）"
        return f"当前使用 {chosen}　候选 {n} 个"

    def _mirror_addr_desc(self) -> str:
        m = self.cfg.get("mirrors", {})
        lst = [x for x in (m.get("list") or []) if isinstance(x, str)]
        builtin = {x.rstrip("/") for x in core.DEFAULT_MIRRORS}
        n_custom = sum(1 for x in lst if x.rstrip("/") not in builtin)
        head = f"共 {len(lst)} 个（内置 {len(lst) - n_custom} · 自定义 {n_custom}）"
        nodes = len(m.get("nodes") or []) if m.get("auto_nodes", True) else 0
        return (head + f" · 社区节点 {nodes} 个"
                + "；每天按测速结果排序，可以手动添加自己的代理地址")

    def _nodes_desc(self) -> str:
        m = self.cfg.get("mirrors") or {}
        n = len(m.get("nodes") or [])
        when = str(m.get("nodes_fetched") or "")[:16]
        err = str(m.get("nodes_error") or "")
        if not self.node_toggle.isChecked():
            return "自动同步已关闭，只使用手动维护的镜像地址"
        if err:
            return f"社区节点 {n} 个 · 上次同步失败：{err[-70:]}"
        if when:
            return f"已同步 {n} 个社区节点 · 上次 {when} · 每天自动更新一次"
        return "尚未同步社区加速节点，点「立即同步」或等下次自动检查"

    def set_nodes_info(self):
        """后台同步结束后由主窗口调用。"""
        self.node_btn.setEnabled(True)
        self.node_btn.setText("立即同步")
        self.node_lbl.setText(self._nodes_desc())
        self.refresh_mirror_row()

    def refresh_mirror_row(self) -> None:
        self.mirror_row.set_desc(self._mirror_addr_desc())
        self.mirror_lbl.setText(self._mirror_summary())
        if hasattr(self, "node_lbl"):
            self.node_lbl.setText(self._nodes_desc())

    def _build_network(self, lay: QVBoxLayout) -> None:
        self._group(lay, "网络")
        mcfg = self.cfg.setdefault("mirrors", {})

        # ---- 每天自动测速一次：网络分组第一项，和社区节点开关一起决定启动准备流程 ----
        box = QWidget()
        flat(box)
        bl = QHBoxLayout(box)
        bl.setContentsMargins(0, 0, 0, 0)
        bl.setSpacing(10)
        self.daily_toggle = ToggleSwitch(bool(mcfg.get("daily_check", True)))
        self.daily_toggle.toggled.connect(self._save_mirrors)
        self.probe_btn = QPushButton("立即测速")
        self.probe_btn.setObjectName("soft")
        self.probe_btn.setCursor(Qt.PointingHandCursor)
        self.probe_btn.setFixedHeight(30)
        self.probe_btn.clicked.connect(self._on_probe_mirrors)
        bl.addWidget(self.daily_toggle)
        bl.addWidget(self.probe_btn)
        self.mirror_lbl = _label(self._mirror_summary(), 11, "text_muted", wrap=True)
        self._row(lay, "refresh", "每天自动测速一次",
                  "每天测速加速地址与全部线路，下载时按速度择优；关闭则跳过测速", box, self.mirror_lbl)

        self.probe_toggle = ToggleSwitch(bool(mcfg.get("probe_before", True)))
        self.probe_toggle.setToolTip("下载前若当天还没测速就补测一次，之后按速度顺序尝试线路")
        self.probe_toggle.toggled.connect(self._save_mirrors)
        self._row(lay, "download", "下载前补测速",
                  "当天还没测速时下载前补测一次；关闭则用上次缓存结果，断流仍会续传", self.probe_toggle)

        # ---- 代理：自动探测 / 手动指定 / 不使用 ----
        pcfg = self.cfg.setdefault("proxy", {})
        mode = pcfg.get("mode", "auto")
        self.proxy_mode = ThemedCombo(
            [("auto", "自动探测"), ("manual", "手动指定"), ("off", "不使用代理")],
            mode if mode in ("auto", "manual", "off") else "auto", 128)
        self.proxy_mode.changed.connect(self._save_proxy)

        self.net_lbl = None
        self.proxy_row = self._row(
            lay, "link", "本地代理", self.PROXY_DESC,
            self.proxy_mode)

        # 自动探测的端口表：以前只在 config.json 里，界面完全看不到
        # 顶层 proxy_ports 才是 resolve_proxy()/detect_proxy() 读的那份；
        # 曾误读 proxy 子字典，导致界面显示默认值、退出 flush_edits 把用户自定义端口写回默认。
        self.ports_edit = QLineEdit(
            ", ".join(str(p) for p in (self.cfg.get("proxy_ports") or core.DEFAULT_PROXY_PORTS)))
        # 光标停在开头：否则 QLineEdit 显示文本尾部，打开设置时第一个端口被遮住
        self.ports_edit.setCursorPosition(0)
        self.ports_edit.setPlaceholderText("7890, 1080, 10809")
        self.ports_edit.setMinimumHeight(32)
        self.ports_edit.setMinimumWidth(300)
        self.ports_edit.editingFinished.connect(self._save_proxy)
        self.ports_row = self._row(
            lay, "settings", "自动探测端口",
            "自动探测本地代理时尝试这些本机端口，逗号分隔；留空不探测", self.ports_edit)
        self.ports_row.setVisible(mode == "auto")

        self.proxy_edit = QLineEdit((pcfg.get("url") or ""))
        self.proxy_edit.setPlaceholderText("http://127.0.0.1:7890")
        self.proxy_edit.setMinimumHeight(32)
        self.proxy_edit.setMinimumWidth(320)
        self.proxy_edit.editingFinished.connect(self._save_proxy)
        self.proxy_addr_row = self._row(
            lay, "settings", "代理地址",
            "仅支持 http://；带密码写成 http://用户名:密码@主机:端口",
            self.proxy_edit)
        self.proxy_addr_row.setVisible(mode == "manual")

        self.mirror_toggle = ToggleSwitch(bool(mcfg.get("enabled", True)))
        self.mirror_toggle.toggled.connect(self._save_mirrors)
        self._row(lay, "download", "GitHub 镜像加速",
                  f"内置 {len(mcfg.get('list') or [])} 个公共镜像，默认开启；关闭后只走直连与代理",
                  self.mirror_toggle)

        self.mirror_btn = self._small_btn("管理…", self.mirror_manage_requested.emit)
        self.mirror_btn.setToolTip("增删镜像地址：可以加自己的 GitHub 代理 / 反代")
        self.mirror_row = self._row(lay, "link", "镜像地址", self._mirror_addr_desc(),
                                    self.mirror_btn)

        # ---- GitHub Token：匿名 API 限额 60 次/小时，多程序一起查很容易触发 403/429 ----
        self.token_edit = SecretEdit(str(self.cfg.get("github_token") or ""),
                                     "ghp_… / github_pat_…（留空 = 匿名访问）", 330)
        self.token_edit.editingFinished.connect(self._save_token)
        self.token_edit.edit.textChanged.connect(self._on_token_edited)
        token_box = QWidget()
        flat(token_box)
        tbl = QHBoxLayout(token_box)
        tbl.setContentsMargins(0, 0, 0, 0)
        tbl.setSpacing(8)
        tbl.addWidget(self.token_edit, 1)
        self.token_check_btn = QPushButton("检测有效性")
        self.token_check_btn.setObjectName("soft")
        self.token_check_btn.setCursor(Qt.PointingHandCursor)
        self.token_check_btn.setFixedHeight(30)
        self.token_check_btn.setToolTip("向 GitHub 官方接口验证 Token 是否有效、剩余限额多少；不会消耗限额")
        self.token_check_btn.clicked.connect(self._check_token)
        tbl.addWidget(self.token_check_btn, 0, Qt.AlignVCenter)
        self.token_result_lbl = _label("填写后可点「检测有效性」确认 Token 是否生效", 11, "text_muted", wrap=True)
        token_foot = QWidget()
        flat(token_foot)
        tfl = QHBoxLayout(token_foot)
        tfl.setContentsMargins(0, 0, 0, 0)
        tfl.setSpacing(10)
        tfl.addWidget(self.token_result_lbl, 1)
        self.token_gen_btn = QPushButton("生成 Token →")
        self.token_gen_btn.setObjectName("link")
        self.token_gen_btn.setCursor(Qt.PointingHandCursor)
        compact_btn(self.token_gen_btn, 28)
        self.token_gen_btn.setToolTip(
            "用默认浏览器打开 github.com/settings/tokens 生成 Token（无需勾选任何权限）")
        self.token_gen_btn.clicked.connect(lambda: core.open_url(core.TOKEN_CREATE_URL))
        tfl.addWidget(self.token_gen_btn, 0, Qt.AlignVCenter)
        self.token_row = self._row(
            lay, "key", "GitHub Token",
            "检查更新走 GitHub API，匿名每小时仅 60 次；填 Token 可提到 5000 次/小时，"
            "点「生成 Token →」获取，只发送给 GitHub 官方",
            token_box, token_foot)

        # 社区节点：每天自动同步一次，和手动列表一起参与测速；「查看…」看全部节点明细
        nbox = QWidget()
        flat(nbox)
        nbl = QHBoxLayout(nbox)
        nbl.setContentsMargins(0, 0, 0, 0)
        nbl.setSpacing(8)
        self.node_toggle = ToggleSwitch(bool(mcfg.get("auto_nodes", True)))
        self.node_toggle.toggled.connect(self._save_mirrors)
        self.node_view_btn = self._small_btn("查看…", self.nodes_view_requested.emit)
        self.node_view_btn.setToolTip("查看全部社区节点与当天测速结果")
        self.node_btn = QPushButton("立即同步")
        self.node_btn.setObjectName("soft")
        self.node_btn.setCursor(Qt.PointingHandCursor)
        self.node_btn.setFixedHeight(30)
        self.node_btn.clicked.connect(self._on_sync_nodes)
        nbl.addWidget(self.node_toggle)
        nbl.addWidget(self.node_view_btn)
        nbl.addWidget(self.node_btn)
        self.node_lbl = _label(self._nodes_desc(), 11, "text_muted", wrap=True)
        self._row(lay, "download", "社区加速节点",
                  "每天抓取一次社区节点；直连不通时用已缓存的最快线路转发", nbox, self.node_lbl)

        # 断流续传：不按速度判断，也不做成开关（以前那个阈值反而更容易来回切源）
        self._row(lay, "link", "断流自动续传",
                  "连续 20 秒无数据才判断流：先断点续传 3 次，再换下一个加速地址")

    def _on_sync_nodes(self):
        self.node_btn.setEnabled(False)
        self.node_btn.setText("同步中…")
        self.nodes_sync_requested.emit()

    def _commit_ding(self) -> None:
        """把钉钉设置从控件写进 cfg（不发信号）。"""
        self.cfg.setdefault("dingtalk", {})
        self.cfg["dingtalk"]["enabled"] = bool(self._notify_state.get("dingtalk", False))
        self.cfg["dingtalk"]["webhook"] = self.webhook_edit.text().strip()
        self.cfg["dingtalk"]["secret"] = self.secret_edit.text().strip()

    def _save_ding(self, *_):
        self._commit_ding()
        self.config_changed.emit()

    def _save_mirrors(self, *_):
        m = self.cfg.setdefault("mirrors", {})
        before_probe = bool(m.get("daily_check", True))
        before_nodes = bool(m.get("auto_nodes", True))
        # 控件是逐个创建的，构造期间若开关信号提前触发，后面的控件可能还不存在
        if hasattr(self, "mirror_toggle"):
            m["enabled"] = self.mirror_toggle.isChecked()
        if hasattr(self, "daily_toggle"):
            m["daily_check"] = self.daily_toggle.isChecked()
        if hasattr(self, "node_toggle"):
            m["auto_nodes"] = self.node_toggle.isChecked()
        if hasattr(self, "probe_toggle"):
            m["probe_before"] = self.probe_toggle.isChecked()
        # 准备流程按天记完成；开关变了要清掉对应标记，让下次检查立刻按新设置补跑，
        # 否则「关掉时跳过」留下的完成标记会让重新打开后整天都不生效。
        daily = m.get("daily")
        if isinstance(daily, dict):
            if bool(m.get("daily_check", True)) != before_probe:
                daily.pop("builtin", None)
                daily.pop("ranked", None)
            if bool(m.get("auto_nodes", True)) != before_nodes:
                daily.pop("nodes", None)
        m["ranking_sig"] = ""          # 候选/开关变了，下次检查重新测速
        if hasattr(self, "mirror_lbl"):
            self.mirror_lbl.setText(self._mirror_summary())
        self.config_changed.emit()
        self.mirrors_changed.emit()

    def _commit_proxy(self) -> str:
        """把代理设置从控件写进 cfg，返回代理地址（供调用方判断提示文案）。"""
        pc = self.cfg.setdefault("proxy", {})
        pc["mode"] = self.proxy_mode.value() or "auto"
        # 控件是逐个创建的，构造期若信号提前触发，后面的控件还不存在
        if not hasattr(self, "proxy_edit") or not hasattr(self, "ports_edit"):
            return ""
        url = self.proxy_edit.text().strip()
        pc["url"] = url
        ports, seen = [], set()
        for chunk in self.ports_edit.text().replace("，", ",").split(","):
            try:
                p = int(chunk.strip())
            except (TypeError, ValueError):
                continue
            if 1 <= p <= 65535 and p not in seen:
                seen.add(p)
                ports.append(p)
        # 顶层 proxy_ports 才是 resolve_proxy()/detect_proxy() 读的那份；
        # 写进 proxy 子字典看着像存了，实际完全不生效。
        self.cfg["proxy_ports"] = ports
        return url

    def _save_proxy(self, *_):
        mode = self.proxy_mode.value() or "auto"
        url = self._commit_proxy()
        if not hasattr(self, "proxy_edit") or not hasattr(self, "ports_edit"):
            return
        self.ports_edit.setText(", ".join(str(p) for p in (self.cfg.get("proxy_ports") or [])))
        self.ports_row.setVisible(mode == "auto")
        self.proxy_addr_row.setVisible(mode == "manual")
        if url.lower().startswith("socks"):
            # urllib 的 ProxyHandler 不支持 SOCKS，填了也会静默失效，必须说清楚
            self.proxy_addr_row.set_desc(
                "SOCKS5 暂不支持，请填 http:// 开头（或在代理软件里开一个 HTTP 端口）")
        else:
            self.proxy_addr_row.set_desc(
                "仅支持 http://（SOCKS5 请在本机转成 HTTP 端口）；带密码写成 http://用户名:密码@主机:端口")
        self.config_changed.emit()
        self.proxy_changed.emit()

    def _commit_token(self) -> None:
        """只把 Token 从控件写进 cfg（不发信号，供 flush_edits 退出兜底）。"""
        if not hasattr(self, "token_edit"):
            return
        self.cfg["github_token"] = self.token_edit.text().strip()

    def _save_token(self) -> None:
        """GitHub Token 失焦提交：写 cfg 并落盘，下一轮扫描立即生效（Engine 读活配置）。"""
        self._commit_token()
        self.config_changed.emit()

    def _set_token_hint(self, text: str, fg_key: str = "text_muted") -> None:
        """更新 Token 行下方提示：同步 _fg_key，否则主题切换时结果色会被旧键覆盖。"""
        self.token_result_lbl.setProperty("_fg_key", fg_key)
        tint(self.token_result_lbl, getattr(THEME.p, fg_key, THEME.p.text_muted))
        self.token_result_lbl.setText(text)

    def _on_token_edited(self, *_args) -> None:
        """用户改了 Token 文本：之前那次检测结果已不对应当前内容，先清成提示。"""
        if not hasattr(self, "token_result_lbl"):
            return
        self._set_token_hint("Token 已修改，点「检测有效性」重新确认")

    def _check_token(self) -> None:
        """检测 Token 有效性：先提交输入框（可能还没失焦），后台请求官方接口。"""
        self._commit_token()
        w = getattr(self, "_token_check_worker", None)
        # 先判断再改文字：重复点击时本轮 done 不会再发，标签会永久卡在「检测中」
        if w is not None and w.isRunning():
            self._set_token_hint("正在检测，请稍候…")
            return
        self.token_check_btn.setEnabled(False)
        # 记下本轮检测的输入值：检测期间若又被修改，旧结果回来时丢弃，不误导用户
        self._token_checked_value = self.token_edit.text().strip()
        self._set_token_hint("正在连接 GitHub 官方接口检测…")
        w = _TokenCheckWorker(self.cfg)
        w.done.connect(self._on_token_checked)
        self._token_check_worker = w
        w.start()

    def _on_token_checked(self, res: dict) -> None:
        res = res if isinstance(res, dict) else {}
        state = str(res.get("state") or "")
        msg = str(res.get("message") or "")
        self.token_check_btn.setEnabled(True)
        if getattr(self, "_token_checked_value", None) != self.token_edit.text().strip():
            self._set_token_hint("Token 已修改，点「检测有效性」重新确认")
            return
        if state == "valid":
            fg_key = "success"
        elif state in ("invalid", "rate_limited", "ignored", "proxy_blocked"):
            fg_key = "danger"
        elif state == "empty":
            fg_key = "text_muted"      # 提示先填 Token，不算错误
        else:
            fg_key = "warning"         # 网络/格式异常
        self._set_token_hint(msg or "检测完成", fg_key)

    def flush_edits(self) -> None:
        """退出前提交还没失焦的文本框（webhook / 密钥 / 代理地址 / 探测端口 / Token）。

        这些框只在 editingFinished 保存：敲完直接关窗口或从托盘退出，焦点没
        离开就退出了，改动会丢。这里只写 cfg、不发信号、不重启代理，交给
        调用方统一 save_config。
        """
        for fn in (self._commit_ding, self._commit_proxy, self._commit_token):
            try:
                fn()
            except Exception:
                pass

    def _on_probe_mirrors(self) -> None:
        self.probe_btn.setEnabled(False)
        self.probe_btn.setText("测速中…")
        self.mirror_lbl.setText("正在并发测试所有镜像，请稍候…")
        self.mirror_probe_requested.emit()

    def set_mirror_results(self, ranked=None, error: str = "") -> None:
        self.probe_btn.setEnabled(True)
        self.probe_btn.setText("立即测速")
        if error:
            self.mirror_lbl.setText(f"测速失败：{error}")
            return
        ranked = ranked or []
        if not ranked:
            self.mirror_lbl.setText("所有镜像都没有响应，将回退到直连 / 本地代理")
            return
        top = "　".join(f"{m.replace('https://', '')}（{ms} ms）" for ms, m in ranked[:4])
        msg = f"测速完成，可用 {len(ranked)} 个：{top}"
        self.refresh_mirror_row()      # 顺带刷新候选数量 / 节点状态说明
        self.mirror_lbl.setText(msg)

    def set_network_info(self, text: str) -> None:
        """把当前代理与镜像状态接在「本地代理」行的说明后面。"""
        self.proxy_row.set_desc(f"{self.PROXY_DESC}　·　{text}" if text else self.PROXY_DESC)

    # ---------- 关于 ----------
    def _build_about(self, lay: QVBoxLayout) -> None:
        self._group(lay, "关于")
        self._row(lay, "info", f"{core.APP_NAME}", f"版本 v{core.APP_VERSION}")
        self._row(lay, "apps", "版本日志", "查看本程序从首个版本到现在的完整更新记录",
                  self._small_btn("查看", self.changelog_requested.emit))
        self._row(lay, "folder", "配置目录", core.config_dir(),
                  self._small_btn("打开", lambda: core.open_in_explorer(core.config_dir())))
        self._row(lay, "save", "备份目录", "覆盖前的旧版本都留在这里",
                  self._small_btn("打开", self._open_backup))
        self._row(lay, "folder", "日志与诊断", diag.log_dir(), self._diag_buttons())
        self._row(lay, "check", "便携模式", "配置与备份都在 exe 同目录，整个文件夹可随意移动")
        self._row(lay, "apps", "快捷键",
                  "Ctrl+1/2/3/4 切换页面　F5 重新检查　右键程序行可绑定仓库 / 排除文件夹")

    def _small_btn(self, text: str, slot) -> QPushButton:
        b = QPushButton(text)
        b.setObjectName("ghost")
        b.setCursor(Qt.PointingHandCursor)
        b.setFixedHeight(30)
        b.clicked.connect(slot)
        return b

    def _open_backup(self) -> None:
        roots = [r.get("path", "") for r in self.cfg.get("roots", []) if r.get("path")]
        target = os.path.join(roots[0], "Cache", "_backup") if roots else "."
        os.makedirs(target, exist_ok=True)
        core.open_in_explorer(target)

    def _diag_buttons(self) -> QWidget:
        """关于页「日志与诊断」行的两个按钮（v1.6.57）。"""
        box = QWidget()
        lay = QHBoxLayout(box)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(6)
        b_dir = self._small_btn("打开日志目录", lambda: diag.open_log_dir())
        b_dir.setToolTip("打开崩溃日志、运行错误日志与配置保存日志所在目录")
        lay.addWidget(b_dir)
        b_exp = self._small_btn("导出诊断包", self._export_diag)
        b_exp.setToolTip("最近 7 天日志 + 脱敏后的配置摘要打成 zip，便于反馈问题")
        lay.addWidget(b_exp)
        return box

    def _export_diag(self) -> None:
        path, _ = QFileDialog.getSaveFileName(
            self, "导出诊断包", diag.default_export_path(), "ZIP 压缩包 (*.zip)")
        if not path:
            return
        if not path.lower().endswith(".zip"):
            path += ".zip"
        try:
            out = diag.collect(path)
        except Exception as e:
            QMessageBox.warning(self, "导出失败", "没能生成诊断包：%s" % e)
            return
        QMessageBox.information(self, "已导出诊断包", out)

    # ---------- 主题刷新 ----------
    def refresh_theme(self) -> None:
        self._style_segmented()
        self._sync_blur_control()
        p = THEME.p
        for row in self.findChildren(RootRow):
            row.icon.set_color(p.accent)
            tint(row.path_lbl, p.text)
            tint(row.sub_lbl, p.text_muted)
            row.update()
        for card in self.findChildren(Card):
            card.update()
        for tab in (self.tab_general, self.tab_about):
            tab._apply()
        # 下拉框 / 筛选胶囊内部用了内联样式，theme 切换后必须手动重刷，否则残留旧配色
        for combo in self.findChildren(ThemedCombo):
            combo.refresh_theme()
        for chip in self.findChildren(Chip):
            chip.refresh_theme()
        # 卡片标题/说明/图标、分组标题也是内联 tint 着色，必须重刷，
        # 否则从深色切到浅色后会出现「浅色卡片 + 残留的深色浅字」看不清。
        # ExpandSetting（可展开卡片）与 SettingRow 是并列的 Card 子类，得单独遍历。
        for row in self.findChildren(SettingRow):
            row.refresh_theme()
        for row in self.findChildren(ExpandSetting):
            row.refresh_theme()
        for grp in self.findChildren(SettingGroup):
            grp.refresh_theme()
        # 通用兜底：_label() 生成的静态标签（展开卡片内的行、提示文字等）也带内联
        # tint，按记录的颜色键统一重刷，避免每加一类控件就漏一类。
        for w in self.findChildren(QWidget):
            key = w.property("_fg_key")
            if key:
                tint(w, getattr(p, key, p.text))


class StrategyDialog(ThemedDialog):
    """单个程序的更新策略：跟随全局 / 直接覆盖 / 删除后覆盖 / 先清空 / 仅增量。

    v1.6.59 起同时设置「旧文件删除方式」：跟随全局 / 彻底删除 / 移至回收站。
    """

    def __init__(self, parent, name: str, current: str, global_mode: str,
                 del_current: str = "", global_del: str = ""):
        super().__init__(parent, "更新策略", 520)
        self.value_ = current if current in core.INSTALL_MODES else ""
        self.del_value_ = del_current if del_current in core.DELETE_POLICIES else ""

        self.body.addWidget(_label(f"「{name}」", 13, "text", bold=True))
        self.body.addWidget(_label(
            "设置这个程序在更新时如何替换文件、以及清理掉的旧文件进不进回收站；"
            "选「跟随全局」则使用「更新策略」页里的默认设置。",
            11, "text_muted", wrap=True))

        g_lbl = core.INSTALL_MODE_LABELS.get(global_mode, global_mode)
        items = [("", f"跟随全局（{g_lbl}）")]
        items += [(m, core.INSTALL_MODE_LABELS[m]) for m in core.INSTALL_MODES]
        self.combo = ThemedCombo(items, self.value_, 260)
        self.combo.changed.connect(self._on_pick)
        self.body.addWidget(self.combo)

        self.hint = _label(core.INSTALL_MODE_HINTS.get(self.value_ or global_mode, ""),
                           11, "text_muted", wrap=True)
        self.body.addWidget(self.hint)

        g_del = core.DELETE_POLICY_LABELS.get(global_del, global_del)
        del_items = [("", f"跟随全局（{g_del}）")]
        del_items += [(p, core.DELETE_POLICY_LABELS[p]) for p in core.DELETE_POLICIES]
        self.body.addWidget(_label("旧文件删除方式", 12, "text", bold=True))
        self.del_combo = ThemedCombo(del_items, self.del_value_, 260)
        self.del_combo.changed.connect(self._on_del_pick)
        self.body.addWidget(self.del_combo)

        self.del_hint = _label(
            core.DELETE_POLICY_HINTS.get(self.del_value_ or global_del, ""),
            11, "text_muted", wrap=True)
        self.body.addWidget(self.del_hint)
        self.add_footer()

    def _on_pick(self, key: str) -> None:
        self.value_ = key if key in core.INSTALL_MODES else ""
        self.hint.setText(core.INSTALL_MODE_HINTS.get(self.value_ or "", ""))

    def _on_del_pick(self, key: str) -> None:
        self.del_value_ = key if key in core.DELETE_POLICIES else ""
        self.del_hint.setText(core.DELETE_POLICY_HINTS.get(self.del_value_ or "", ""))

    def value(self) -> str:
        return self.value_

    def value_del(self) -> str:
        return self.del_value_


class StrategyPage(QWidget):
    """更新策略页：全局默认策略 + 保留名单 + 检查调度 + 超时/重试/备份。

    单个程序的策略不在这里设置：它在「程序」页每行的策略徽章上
    （右键 →「更新策略…」同效），这样和程序清单天然一致。
    """

    config_changed = Signal()
    goto_programs = Signal()

    def __init__(self, cfg: dict, parent=None):
        super().__init__(parent)
        self.cfg = cfg
        self._items: list = []
        self._prog_rows: list = []      # 兼容旧调用，不再用于渲染

        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)
        self.scroll = self._scroll_page()
        outer.addWidget(self.scroll, 1)
        g = self.scroll.lay

        g.addWidget(_label(
            "控制更新时如何替换程序文件。下面这些是全局默认，作用于所有程序；"
            "单个程序的策略在「程序」页单独设置。",
            12, "text_muted", wrap=True))

        # ---- 按程序设置：入口 + 统计（界面在「程序」页） ----
        prog_box = QWidget()
        flat(prog_box)
        pl2 = QHBoxLayout(prog_box)
        pl2.setContentsMargins(0, 2, 0, 6)
        pl2.setSpacing(10)
        self.prog_hint = _label("", 11, "text_muted", wrap=True)
        pl2.addWidget(self.prog_hint, 1)
        self.go_progs_btn = QPushButton("去程序页")
        self.go_progs_btn.setObjectName("ghost")
        self.go_progs_btn.setCursor(Qt.PointingHandCursor)
        compact_btn(self.go_progs_btn, 28)
        self.go_progs_btn.setToolTip("在「程序」页点程序行标题旁的策略徽章，或右键 →「更新策略…」")
        self.go_progs_btn.clicked.connect(self.goto_programs.emit)
        pl2.addWidget(self.go_progs_btn, 0)
        g.addWidget(prog_box)

        # ---- 默认策略 ----
        self._group(g, "默认策略")
        self.mode_combo = ThemedCombo(
            [(m, core.INSTALL_MODE_LABELS[m]) for m in core.INSTALL_MODES],
            self._global_mode(), 176)
        self.mode_combo.changed.connect(self._on_global_mode)
        self.mode_row = self._row(g, "restore", "默认更新策略", "", self.mode_combo)

        # 旧文件删除方式（v1.6.59）：更新清理旧文件时进不进回收站
        self.del_combo = ThemedCombo(
            [(p, core.DELETE_POLICY_LABELS[p]) for p in core.DELETE_POLICIES],
            self._global_del_policy(), 176)
        self.del_combo.changed.connect(self._on_global_del_policy)
        self.del_row = self._row(g, "delete", "旧文件删除方式",
                                 core.DELETE_POLICY_HINTS.get(self._global_del_policy(), ""),
                                 self.del_combo)

        # 默认保留的文件夹（clean / incremental 生效）
        chips_box = QWidget()
        flat(chips_box)
        cl = QVBoxLayout(chips_box)
        cl.setContentsMargins(0, 0, 0, 0)
        cl.setSpacing(8)
        chip_row = QHBoxLayout()
        chip_row.setSpacing(7)
        self.preserve_chips: dict[str, Chip] = {}
        for name, text in core.COMMON_PRESERVE:
            c = Chip(text)
            c.setToolTip(f"更新时保留名字含「{name}」的文件夹，不删除也不覆盖其内容")
            c.set_active(self._preserve_on(name))
            c.clicked.connect(lambda _=False, n=name, cc=c: self._toggle_preserve(n, cc))
            self.preserve_chips[name] = c
            chip_row.addWidget(c)
        chip_row.addStretch(1)
        cl.addLayout(chip_row)

        self.extra_edit = QLineEdit("，".join(self._preserve_extras()))
        self.extra_edit.setPlaceholderText("其他关键词，用逗号分隔（如 mods，plugins）")
        self.extra_edit.setMinimumHeight(32)
        self.extra_edit.editingFinished.connect(self._save_extras)
        cl.addWidget(self.extra_edit)
        self.preserve_row = self._row(
            g, "folder", "默认保留的文件夹",
            "名字含这些关键词的文件夹原样保留（只匹配第一层文件夹，不区分大小写）",
            None, chips_box)
        self.preserve_box = chips_box
        self._preserve_fx = QGraphicsOpacityEffect(chips_box)
        self._preserve_fx.setOpacity(1.0)
        chips_box.setGraphicsEffect(self._preserve_fx)

        # ---- 检查调度（v1.6.14）----
        self._group(g, "检查调度")
        # 预发布版本通道（v1.6.57）：开启后把 GitHub pre-release 也纳入更新候选
        self.pre_toggle = ToggleSwitch(
            bool((self.cfg.get("update") or {}).get("prerelease", False)))
        self.pre_toggle.toggled.connect(self._save_prerelease)
        self._row(g, "rocket", "接收预发布版本",
                  "开启后检查更新时把 GitHub 的预发布版（pre-release）也纳入候选，按发布时间取最新；"
                  "关闭时仍优先正式版（只有仓库完全没有正式版时才使用预发布版）",
                  self.pre_toggle)
        self.scan_workers_spin = NumberStepper(
            int(self.cfg.get("update", {}).get("scan_workers", core.SCAN_WORKERS_DEFAULT)),
            core.SCAN_WORKERS_MIN, core.SCAN_WORKERS_MAX, 1, " 个", 108)
        self.scan_workers_spin.valueChanged.connect(self._save_scan_workers)
        self._row(g, "refresh", "同时检查数量",
                  f"默认 {core.SCAN_WORKERS_DEFAULT} 个，逐个错峰启动；"
                  f"改成 1 就是严格排队，最多 {core.SCAN_WORKERS_MAX} 个",
                  self.scan_workers_spin)
        delays = " / ".join(f"{int(s)} 秒" for s in core.SCAN_RETRY_DELAYS)
        self._row(g, "refresh", "检查失败自动重试",
                  f"查询失败时自动重试 {len(core.SCAN_RETRY_DELAYS)} 次（间隔 {delays}），"
                  "点「停止」立即中断")

        # 单个程序更新超时
        self.timeout_spin = NumberStepper(
            int(self.cfg.get("update", {}).get("timeout_min", 10)), 1, 180, 5, " 分钟", 108)
        self.timeout_spin.valueChanged.connect(self._save_timeout)
        self._row(g, "timer", "单个程序更新超时",
                  "下载 + 解压总时长超过该值即中止，避免卡死", self.timeout_spin)

        # 文件被占用自动等待
        retry = QWidget()
        flat(retry)
        rl = QHBoxLayout(retry)
        rl.setContentsMargins(0, 0, 0, 0)
        rl.setSpacing(10)
        self.retry_toggle = ToggleSwitch(
            bool(self.cfg.get("update", {}).get("retry_on_locked", True)))
        self.retry_toggle.toggled.connect(self._save_retry)
        self.retry_spin = NumberStepper(
            int(self.cfg.get("update", {}).get("retry_wait_min", 5)), 1, 30, 1, " 分钟", 108)
        self.retry_spin.valueChanged.connect(self._save_retry)
        rl.addWidget(self.retry_toggle)
        rl.addWidget(self.retry_spin)
        self._row(g, "refresh", "文件被占用时自动等待",
                  "检测到程序或文件正被使用时自动暂停，每 3 秒重试一次；"
                  "最长等待时长可右侧调整，随时可点「停止」中断", retry)

        # 覆盖前自动备份
        bk = QWidget()
        flat(bk)
        bkl = QHBoxLayout(bk)
        bkl.setContentsMargins(0, 0, 0, 0)
        bkl.setSpacing(10)
        self.backup_toggle = ToggleSwitch(bool(self.cfg.get("backup", {}).get("enabled", True)))
        self.backup_toggle.toggled.connect(self._save_backup)
        self.keep_spin = NumberStepper(
            int(self.cfg.get("backup", {}).get("keep", 2)), 1, 10, 1, " 份", 96)
        self.keep_spin.valueChanged.connect(self._save_backup)
        bkl.addWidget(self.backup_toggle)
        bkl.addWidget(self.keep_spin)
        self._row(g, "save", "覆盖前自动备份", "备份存放在根目录 Cache\\_backup 下", bk)

        g.addStretch(1)

        self._sync_mode_desc()
        self._sync_retry()
        self._rebuild_programs()

    # ---------- 结构 ----------
    def _scroll_page(self) -> QScrollArea:
        sc = QScrollArea()
        sc.setWidgetResizable(True)
        sc.setFrameShape(QFrame.NoFrame)
        sc.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        holder = QWidget()
        lay = QVBoxLayout(holder)
        lay.setContentsMargins(0, 4, 10, 22)
        lay.setSpacing(8)
        sc.setWidget(holder)
        sc.lay = lay
        return sc

    def _group(self, lay: QVBoxLayout, text: str) -> None:
        lay.addWidget(SettingGroup(text))

    def _row(self, lay: QVBoxLayout, icon: str, title: str, desc: str = "",
             control=None, content=None) -> SettingRow:
        row = SettingRow(icon, title, desc, control, content)
        lay.addWidget(row)
        return row

    # ---------- 全局默认策略 ----------
    def _global_mode(self) -> str:
        m = (self.cfg.get("update") or {}).get("install_mode", core.DEFAULT_INSTALL_MODE)
        return m if m in core.INSTALL_MODES else core.DEFAULT_INSTALL_MODE

    def _on_global_mode(self, mode: str) -> None:
        if mode not in core.INSTALL_MODES:
            return
        self.cfg.setdefault("update", {})["install_mode"] = mode
        self._sync_mode_desc()
        self._rebuild_programs()
        self.config_changed.emit()

    # ---------- 全局删除方式（v1.6.59） ----------
    def _global_del_policy(self) -> str:
        p = (self.cfg.get("update") or {}).get("delete_policy", core.DEFAULT_DELETE_POLICY)
        return p if p in core.DELETE_POLICIES else core.DEFAULT_DELETE_POLICY

    def _on_global_del_policy(self, policy: str) -> None:
        if policy not in core.DELETE_POLICIES:
            return
        self.cfg.setdefault("update", {})["delete_policy"] = policy
        self.del_row.set_desc(core.DELETE_POLICY_HINTS.get(policy, ""))
        self._rebuild_programs()
        self.config_changed.emit()

    def _sync_mode_desc(self) -> None:
        """策略与保留名单联动：覆盖/清空模式下保留名单不生效。"""
        mode = self._global_mode()
        self.mode_row.set_desc(core.INSTALL_MODE_HINTS.get(mode, ""))
        active = mode in ("clean", "incremental")
        self.preserve_row.set_desc(
            "名字含这些关键词的文件夹原样保留（只匹配第一层文件夹，不区分大小写）" if active
            else "当前策略不保留任何文件夹，此设置不生效（仅「删除后覆盖」「仅增量覆盖」生效）")
        self.preserve_box.setEnabled(active)
        self._preserve_fx.setOpacity(1.0 if active else 0.42)

    # ---------- 保留名单 ----------
    def _preserve_on(self, name: str) -> bool:
        low = name.lower()
        return any(str(e).lower() == low for e in self.cfg.get("preserve", []))

    def _preserve_extras(self) -> list[str]:
        common = {n.lower() for n, _ in core.COMMON_PRESERVE}
        return [str(e) for e in self.cfg.get("preserve", []) if str(e).lower() not in common]

    def _toggle_preserve(self, name: str, chip) -> None:
        on = not self._preserve_on(name)
        chip.set_active(on)
        cur = [e for e in self.cfg.get("preserve", []) if str(e).lower() != name.lower()]
        if on:
            cur.append(name)
        self.cfg["preserve"] = cur
        self.config_changed.emit()

    def _commit_extras(self) -> None:
        """把「默认保留的文件夹」输入框合并进 preserve（只写 cfg）。"""
        common = {n.lower() for n, _ in core.COMMON_PRESERVE}
        keep = [e for e in self.cfg.get("preserve", []) if str(e).lower() in common]
        seen = {str(e).lower() for e in keep}
        raw = self.extra_edit.text().replace("，", ",")
        for x in raw.split(","):
            x = x.strip()
            if x and x.lower() not in seen:
                keep.append(x)
                seen.add(x.lower())
        self.cfg["preserve"] = keep

    def _save_extras(self) -> None:
        self._commit_extras()
        self.extra_edit.setText("，".join(self._preserve_extras()))
        self.config_changed.emit()

    def flush_edits(self) -> None:
        """退出前提交还没失焦的「默认保留的文件夹」输入框。

        这个框只在 editingFinished 保存：敲完直接关窗口或从托盘退出，焦点没
        离开就退出了，改动会丢。这里只写 cfg，交给调用方统一 save_config。
        """
        try:
            self._commit_extras()
        except Exception:
            pass

    # ---------- 检查调度 / 超时 / 重试 / 备份 ----------
    def _save_scan_workers(self, *_):
        self.cfg.setdefault("update", {})["scan_workers"] = int(self.scan_workers_spin.value())
        self.config_changed.emit()

    def _save_prerelease(self, *_):
        self.cfg.setdefault("update", {})["prerelease"] = bool(self.pre_toggle.isChecked())
        self.config_changed.emit()

    def _save_timeout(self, *_):
        self.cfg.setdefault("update", {})["timeout_min"] = int(self.timeout_spin.value())
        self.config_changed.emit()

    def _sync_retry(self) -> None:
        self.retry_spin.setEnabled(self.retry_toggle.isChecked())

    def _save_retry(self, *_):
        self.cfg.setdefault("update", {})["retry_on_locked"] = self.retry_toggle.isChecked()
        self.cfg["update"]["retry_wait_min"] = int(self.retry_spin.value())
        self._sync_retry()
        self.config_changed.emit()

    def _save_backup(self, *_):
        self.cfg.setdefault("backup", {})
        self.cfg["backup"]["enabled"] = self.backup_toggle.isChecked()
        self.cfg["backup"]["keep"] = self.keep_spin.value()
        self.config_changed.emit()

    # ---------- 按程序设置（入口与统计） ----------
    def set_items(self, items) -> None:
        self._items = list(items or [])
        self._rebuild_programs()

    def _rebuild_programs(self) -> None:
        g_mode = self._global_mode()
        g_lbl = core.INSTALL_MODE_LABELS[g_mode]
        rel = [it for it in self._items if getattr(it, "kind", "") == "release"]
        n_git = sum(1 for it in self._items if getattr(it, "kind", "") == "git")
        n_unk = max(0, len(self._items) - len(rel) - n_git)
        if not rel:
            self.prog_hint.setText(
                "还没有可设置的程序：先在「设置 → 检查文件夹」里添加目录并检查一次")
            return
        overrides = self.cfg.get("install_mode_map") or {}
        n_over = sum(1 for it in rel if (overrides.get((it.name or "").lower()) in core.INSTALL_MODES))
        del_over = self.cfg.get("delete_policy_map") or {}
        n_del_over = sum(1 for it in rel if (del_over.get((it.name or "").lower()) in core.DELETE_POLICIES))
        # 说明要和「程序」页的总数对得上：那边是全部扫描结果，这里只有需要
        # 替换文件的 Release 程序，Git 仓库走 clone/pull，不吃这些策略。
        extra = []
        if n_git:
            extra.append(f"{n_git} 个 Git 仓库按 clone/pull 更新")
        if n_unk:
            extra.append(f"{n_unk} 个待检查的程序确认后自动归类")
        tail = ("（另外 " + "，".join(extra) + "，不受这些策略影响）") if extra else ""
        self.prog_hint.setText(
            f"共 {len(rel)} 个 Release 程序按这里的默认策略（{g_lbl}）替换文件{tail}，"
            f"其中 {n_over} 个单独设过策略、{n_del_over} 个单独设过删除方式；"
            "在「程序」页点策略徽章或右键「更新策略…」修改。")

    def _on_prog_mode(self, name: str, mode: str, combo=None) -> None:
        """保留接口：把某程序的策略写入配置并刷新统计（列表已搬到「程序」页）。"""
        key = (name or "").lower()
        mm = self.cfg.setdefault("install_mode_map", {})
        if mode in core.INSTALL_MODES:
            mm[key] = mode
        else:
            mm.pop(key, None)
        self._rebuild_programs()
        self.config_changed.emit()

    # ---------- 主题 ----------
    def refresh_theme(self) -> None:
        for combo in self.findChildren(ThemedCombo):
            combo.refresh_theme()
        for chip in self.findChildren(Chip):
            chip.refresh_theme()
        for row in self.findChildren(SettingRow):
            row.refresh_theme()
        for grp in self.findChildren(SettingGroup):
            grp.refresh_theme()
        for card in self.findChildren(Card):
            card.update()
        for w in self.findChildren(QWidget):
            key = w.property("_fg_key")
            if key:
                tint(w, getattr(THEME.p, key, THEME.p.text))
