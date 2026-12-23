# -*- coding: utf-8 -*-
"""zhuanfa_page.py — 「声卡转发」页：每张声卡一张卡片，卡片上勾选目标声卡就直接转发

卡片直接复用主界面的 SessionRow（全部/收藏/记忆 同一套控件），
只把「选声卡下拉」换成「每个目标声卡一个复选框」，其余外观、音量、电平、静音完全一致。
勾上哪张，就立刻把这张声卡的声音实时转发到哪张（可勾多张 = 一对多）；
取消勾选即停，没有单独的「开始 / 停止」按钮。
"""
from __future__ import annotations

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (QHBoxLayout, QLabel, QScrollArea,
                               QVBoxLayout, QWidget)

import shengka_zhuanfa as skz
import theme
from ui_widgets import SessionRow


class ZhuanfaPage(QWidget):
    running_changed = Signal(bool)
    status_changed = Signal(str)
    ev_signal = Signal(str, str, str, str)   # (kind, src_id, dst_id, text)

    def __init__(self, parent, store, device_provider, core=None):
        super().__init__(parent)
        self.setObjectName("ZhuanfaPage")
        self.store = store
        self._provider = device_provider
        self._core = core
        self._engine = skz.ZhuanfaYinqing()
        self._devices: list = []
        self._cards: dict[str, SessionRow] = {}
        self._checked: set[tuple[str, str]] = set()   # (源声卡 id, 目标声卡 id)
        self._last_error = ""
        self._was_running = False
        self._compact = False
        self._cols_now = 0

        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 4, 0)
        root.setSpacing(0)

        self.scroll = QScrollArea()
        self.scroll.setWidgetResizable(True)
        self.scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.host = QWidget()
        self.host.setObjectName("Body")
        self.list_layout = QVBoxLayout(self.host)
        self.list_layout.setContentsMargins(0, 0, 4, 0)
        self.list_layout.setSpacing(8)
        self.list_layout.addStretch(1)
        self.scroll.setWidget(self.host)
        root.addWidget(self.scroll, 1)

        self.ev_signal.connect(self._on_engine_event)
        self.reload_devices()

    # ---------------- 声卡卡片 ----------------
    def set_compact(self, on: bool):
        """精简模式：跟主界面精简模式一样的卡片网格，只是下拉换成复选框。"""
        on = bool(on)
        if on != self._compact:
            self._compact = on
            self._cols_now = 0
            self.reload_devices()

    def _cols(self) -> int:
        vw = max(420, self.scroll.viewport().width())
        return max(2, min(6, int((vw + 8) // 208)))

    def _card_w(self) -> int:
        vw = max(420, self.scroll.viewport().width())
        cols = self._cols()
        return int((vw - (cols - 1) * 8) / cols)

    def _dev_volume(self, dev_id: str) -> float:
        try:
            return float(self._core.device_volume(dev_id)) if self._core else 1.0
        except Exception:
            return 1.0

    def _dev_muted(self, dev_id: str) -> bool:
        try:
            return bool(self._core.device_muted(dev_id)) if self._core else False
        except Exception:
            return False

    def reload_devices(self):
        try:
            devs = list(self._provider() or [])
        except Exception:
            devs = []
        self._devices = devs
        alive = {d.id for d in devs}
        # 设备不在了、转给自己、或以默认声卡为目标的路由顺手停掉
        default_ids = {d.id for d in devs if getattr(d, "is_default", False)}
        for src, dst in list(self._checked):
            if (src not in alive or dst not in alive
                    or src == dst or dst in default_ids):
                self._checked.discard((src, dst))
                self._engine.remove_route(src, dst)
        # 重建卡片（末尾的 stretch 留着）
        while self.list_layout.count() > 1:
            item = self.list_layout.takeAt(0)
            w = item.widget()
            if w is not None:
                w.hide()
                w.setParent(None)
                w.deleteLater()
        self._cards.clear()
        dark = bool(getattr(self.parent(), "dark", False))
        c = theme.palette(dark)

        def make_row(d, no, compact):
            size = 18 if compact else 32
            icon = theme.device_pixmap(1, c["sub"], size)   # 统一用喇叭图标
            row = SessionRow(
                session=None, devices=devs, dark=dark, no=no,
                name=d.short_name, path="",
                compact=compact, card=compact,
                check_devices=devs, checked_pairs=self._checked,
                source_id=d.id, live=True,
                volume=self._dev_volume(d.id),
                muted=self._dev_muted(d.id),
                icon_pixmap=icon,
            )
            row.forward_toggled.connect(self._on_toggled)
            row.volume_changed.connect(self._on_card_volume)
            row.mute_toggled.connect(self._on_card_mute)
            self._cards[d.id] = row
            return row

        if self._compact:
            cols = self._cols()
            self._cols_now = cols
            card_w = self._card_w()
            for ci in range(0, len(devs), cols):
                chunk = devs[ci:ci + cols]
                host = QWidget()
                hl = QHBoxLayout(host)
                hl.setContentsMargins(0, 0, 0, 0)
                hl.setSpacing(8)
                hl.setAlignment(Qt.AlignTop | Qt.AlignLeft)
                for d in chunk:
                    row = make_row(d, devs.index(d) + 1, True)
                    row.setFixedWidth(card_w)
                    hl.addWidget(row, 0, Qt.AlignTop)
                hl.addStretch(1)
                self.list_layout.insertWidget(self.list_layout.count() - 1, host)
        else:
            self._cols_now = 0
            for i, d in enumerate(devs, 1):
                row = make_row(d, i, False)
                self.list_layout.insertWidget(i - 1, row)
        if not devs:
            hint = QLabel("未找到输出声卡")
            hint.setObjectName("Empty")
            hint.setAlignment(Qt.AlignCenter)
            self.list_layout.insertWidget(0, hint)
        self._last_error = ""
        self._sync_running()
        self._emit_status()

    def resizeEvent(self, e):
        super().resizeEvent(e)
        if self._compact and self.isVisible() and self._cols() != self._cols_now:
            self.reload_devices()

    def showEvent(self, e):
        super().showEvent(e)
        if self._compact and self._cols() != self._cols_now:
            self.reload_devices()

    def _name(self, dev_id: str) -> str:
        for d in self._devices:
            if d.id == dev_id:
                return d.short_name
        return dev_id[-12:]

    # ---------------- 声卡音量 / 静音 / 电平 ----------------
    def _on_card_volume(self, dev_id: str, level: float):
        if self._core is not None:
            try:
                self._core.set_device_volume(dev_id, level)
            except Exception:
                pass

    def _on_card_mute(self, dev_id: str, muted: bool):
        if self._core is not None:
            try:
                self._core.set_device_mute(dev_id, muted)
            except Exception:
                pass

    def set_volume(self, dev_id: str, level: float):
        """主界面顶部声卡卡片改音量时，同步一下转发页的滑条。"""
        row = self._cards.get(dev_id)
        if row is not None:
            row.set_volume_value(level)

    def update_meters(self):
        if self._core is None:
            return
        for did, row in self._cards.items():
            try:
                row.set_level(self._core.device_peak(did))
            except Exception:
                pass

    # ---------------- 勾选即转发 ----------------
    def _on_toggled(self, src_id: str, dst_id: str, on: bool):
        key = (src_id, dst_id)
        if on:
            if src_id == dst_id:
                return
            if any(d.id == dst_id and getattr(d, "is_default", False)
                   for d in self._devices):
                return
            if key in self._checked:
                return
            self._checked.add(key)
            self._last_error = ""
            self._engine.add_route(src_id, dst_id, self._on_engine_cb)
        else:
            self._checked.discard(key)
            self._engine.remove_route(src_id, dst_id)
        self._sync_running()
        self._emit_status()

    def _on_engine_cb(self, src_id: str, dst_id: str, kind: str, text: str):
        # 工作线程里回调：转成信号回界面线程
        self.ev_signal.emit(kind, src_id, dst_id, text)

    def _on_engine_event(self, kind: str, src_id: str, dst_id: str, text: str):
        if kind != "error":
            return
        key = (src_id, dst_id)
        if key not in self._checked:
            return
        self._checked.discard(key)
        self._engine.remove_route(src_id, dst_id)
        row = self._cards.get(src_id)
        if row is not None:
            row.set_check(dst_id, False)
        self._last_error = (
            f"「{self._name(src_id)} → {self._name(dst_id)}」转发失败：{text}")
        self._sync_running()
        self._emit_status()

    def _sync_running(self):
        on = bool(self._checked)
        if on != self._was_running:
            self._was_running = on
            self.running_changed.emit(on)

    def _emit_status(self):
        if self._last_error:
            self.status_changed.emit(self._last_error)
            return
        if not self._checked:
            self.status_changed.emit(
                "声卡转发：在卡片上勾选目标声卡即开始转发，取消勾选即停"
                "（一张源声卡可同时转发到多张）")
            return
        order = [d.id for d in self._devices]
        parts = []
        for sid in order:
            dsts = [did for did in order if (sid, did) in self._checked]
            if dsts:
                parts.append(f"{self._name(sid)} → "
                             + "、".join(self._name(x) for x in dsts))
        self.status_changed.emit("声卡转发中：" + "；".join(parts))

    def is_forwarding(self) -> bool:
        return bool(self._checked)

    def shutdown(self):
        """退出程序时调用：停掉全部转发。"""
        try:
            self._engine.stop_all()
        except Exception:
            pass
        self._checked.clear()
        self._was_running = False
