"""模型管理页：左侧分类目录 + 右侧分组卡片，列出模型并下载 / 删除 / 切换。

版式借了设置页的骨架：左栏是 01–04 的编号目录，选中项落在朱砂色的
浅底块上；右栏每组一行「编号 + 组名 + 英文小标」，下面一张圆角卡片，
卡内每个模型一行，行与行之间只隔一条细线。模型之间的差别在数值
（速度、质量、体积），所以数值仍交给等宽字体，不给每行配彩色底。
"""
from __future__ import annotations

import threading

from PySide6.QtCore import QEasingCurve, QObject, QPropertyAnimation, Qt, Signal
from PySide6.QtWidgets import (
    QFrame, QGridLayout, QHBoxLayout, QLabel, QMessageBox, QProgressBar,
    QPushButton, QScrollArea, QVBoxLayout, QWidget,
)

from .models import (
    CATALOG, NMT_SPECS, Cancelled, ModelSpec, Progress, by_id, catalog_by_kind,
    disk_usage, download_model, remove_model,
)
from .ui_kit import (
    ACCENT_HI, FONT_MONO, INK, INK_DIM, INK_FAINT,
    SegMeter, eyebrow, hairline, label, vspace,
)


class _Bridge(QObject):
    """把下载线程的进度安全地送回 UI 线程。"""
    progress = Signal(object)
    finished = Signal(str)
    failed = Signal(str, str)
    deleted = Signal(str, bool, str)      # mid, ok, error
    disk_ready = Signal(str, str)         # text, tooltip


class _FsBridge(QObject):
    """删除模型与磁盘统计的后台线程 → UI 线程回传。"""
    deleted = Signal(str, bool, str)
    disk_ready = Signal(str, str)


def _spec_table(rows: list[tuple[str, str, str]], parent: QWidget) -> QWidget:
    """游戏式「最低 / 推荐配置」小表，挂在需要标注的模型行下方。

    三列：项目 / 最低 / 推荐。表头用 statkey、数据用 note 与 mono，数值对齐
    左缘，不铺色块——和卡片里其它数值一样靠字色区分，不加第二层框。
    """
    box = QWidget(parent)
    grid = QGridLayout(box)
    grid.setContentsMargins(15, 2, 12, 11)
    grid.setHorizontalSpacing(10)
    grid.setVerticalSpacing(5)
    grid.setColumnStretch(1, 1)
    grid.setColumnStretch(2, 1)

    for col, name in enumerate(("项目", "最低配置", "推荐配置")):
        grid.addWidget(label(name, "statkey"), 0, col, 1, 1, Qt.AlignTop)
    grid.addWidget(hairline(soft=True), 1, 0, 1, 3)

    for r, (item, low, rec) in enumerate(rows, 2):
        grid.addWidget(label(item, "note"), r, 0, 1, 1, Qt.AlignTop)
        lb = label(low, "mono")
        lb.setWordWrap(True)
        grid.addWidget(lb, r, 1, 1, 1, Qt.AlignTop)
        rb = label(rec, "mono")
        rb.setWordWrap(True)
        grid.addWidget(rb, r, 2, 1, 1, Qt.AlignTop)
    return box


class _RailItem(QWidget):
    """左栏的一条目录项：编号 + 组名。

    用 QWidget 而不是 QPushButton，是为了让编号和组名各自有颜色——
    选中时编号走朱砂、组名保持主文字色，整条落在浅底块上。
    """
    clicked = Signal(str)

    def __init__(self, num: int, title: str, kind: str, parent=None):
        super().__init__(parent)
        self.kind = kind
        self.setObjectName("railitem")
        # 纯 QWidget 默认不画样式表里的背景，选中态的浅底块要靠这个属性
        self.setAttribute(Qt.WA_StyledBackground, True)
        self.setCursor(Qt.PointingHandCursor)
        self.setFixedHeight(34)
        lay = QHBoxLayout(self)
        lay.setContentsMargins(11, 0, 8, 0)
        lay.setSpacing(10)
        self.num = label(f"{num:02d}", "mono")
        self.num.setFixedWidth(18)
        self.name = label(title, "rowlabel")
        lay.addWidget(self.num, 0, Qt.AlignVCenter)
        lay.addWidget(self.name, 0, Qt.AlignVCenter)
        lay.addStretch(1)
        self.set_active(False)

    def set_active(self, on: bool) -> None:
        if getattr(self, "_active", None) == on:
            return
        self._active = on
        if on:
            self.setStyleSheet(
                "#railitem { background:#2A1E1A; border:none; border-radius:7px; }")
            self.num.setStyleSheet(
                f"color:{ACCENT_HI}; font-family:'{FONT_MONO}'; font-size:11px;"
                f" background:transparent; border:none;")
            self.name.setStyleSheet(
                f"color:{INK}; font-size:13px; background:transparent; border:none;")
        else:
            self.setStyleSheet("#railitem { background:transparent; border:none; }")
            self.num.setStyleSheet(
                f"color:{INK_FAINT}; font-family:'{FONT_MONO}'; font-size:11px;"
                f" background:transparent; border:none;")
            self.name.setStyleSheet(
                f"color:{INK_DIM}; font-size:13px; background:transparent; border:none;")

    def mousePressEvent(self, ev) -> None:
        if ev.button() == Qt.LeftButton:
            self.clicked.emit(self.kind)
        super().mousePressEvent(ev)

    def enterEvent(self, ev) -> None:
        if not self._active:
            self.setStyleSheet(
                "#railitem { background:#171B22; border:none; border-radius:7px; }")
        super().enterEvent(ev)

    def leaveEvent(self, ev) -> None:
        if not self._active:
            self.setStyleSheet("#railitem { background:transparent; border:none; }")
        super().leaveEvent(ev)


class ModelRow(QWidget):
    use_clicked = Signal(str)
    delete_clicked = Signal(str)

    def __init__(self, spec: ModelSpec, parent=None, last: bool = False):
        super().__init__(parent)
        self.spec = spec
        self._downloading = False
        self._active = False
        self.setObjectName("modelrow")

        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        body = QWidget()
        body.setObjectName("modelrowbody")
        body.setToolTip(f"许可  {spec.license}")
        row = QHBoxLayout(body)
        row.setContentsMargins(15, 12, 12, 12)
        row.setSpacing(16)

        left = QVBoxLayout()
        left.setSpacing(5)

        # 名称 + 状态
        head = QHBoxLayout()
        head.setSpacing(9)
        self.title = label(spec.name, "rowtitle")
        head.addWidget(self.title)
        self.badge = label("", "faint")
        head.addWidget(self.badge, 0, Qt.AlignVCenter)
        head.addStretch(1)
        left.addLayout(head)

        # 速度 / 质量 / 体积
        metrics = QHBoxLayout()
        metrics.setSpacing(6)
        metrics.addWidget(label("速度", "statkey"))
        metrics.addWidget(SegMeter(spec.speed))
        metrics.addSpacing(10)
        metrics.addWidget(label("质量", "statkey"))
        metrics.addWidget(SegMeter(spec.quality))
        metrics.addStretch(1)
        if spec.builtin:
            size_txt = ""
        else:
            size_txt = f"{spec.quant}  ·  {spec.size_mb:.0f} MB"
        if size_txt:
            metrics.addWidget(label(size_txt, "mono"))
        left.addLayout(metrics)

        note = label(spec.note, "note")
        note.setWordWrap(True)
        left.addWidget(note)

        self.status = label("", "mono")
        self.status.hide()
        left.addWidget(self.status)

        self.bar = QProgressBar()
        self.bar.setFixedHeight(3)
        self.bar.setTextVisible(False)
        self.bar.hide()
        left.addWidget(self.bar)

        row.addLayout(left, 1)

        # 右侧动作列：和截图里的控件列同一位置，宽度固定，文字列才不会被挤
        acts = QVBoxLayout()
        acts.setSpacing(4)
        acts.addStretch(1)
        self.use_btn = QPushButton("设为当前引擎")
        self.dl_btn = QPushButton("下载")
        self.del_btn = QPushButton("删除")
        self.cancel_btn = QPushButton("取消")
        for b in (self.use_btn, self.dl_btn):
            b.setObjectName("small")
            b.setFixedWidth(100)
            acts.addWidget(b)
        for b in (self.del_btn, self.cancel_btn):
            b.setObjectName("link")
            b.setFixedWidth(100)
            acts.addWidget(b)
        self.cancel_btn.hide()
        acts.addStretch(1)
        row.addLayout(acts, 0)

        root.addWidget(body)
        # 只有需要标注的大型模型（Hy-MT3 两条）才挂配置表；CPU 模型没有
        # 显卡/显存要求，表格对它们没有意义，不占版面。
        spec_rows = NMT_SPECS.get(spec.id)
        if spec_rows:
            root.addWidget(hairline(soft=True))
            root.addWidget(_spec_table(spec_rows, self))
        if not last:
            root.addWidget(hairline(soft=True))

        self.use_btn.clicked.connect(lambda: self.use_clicked.emit(self.spec.id))
        self.dl_btn.clicked.connect(lambda: self._start_download())
        self.del_btn.clicked.connect(lambda: self.delete_clicked.emit(self.spec.id))
        self.cancel_btn.clicked.connect(self._cancel)

        self._cancel_evt = threading.Event()
        self._bridge = _Bridge()
        self._bridge.progress.connect(self._on_progress)
        self._bridge.finished.connect(self._on_finished)
        self._bridge.failed.connect(self._on_failed)
        self.refresh()

    # ---------------- 状态 ----------------
    def refresh(self, active_id: str | None = None,
                selected_id: str | None = None) -> None:
        spec = self.spec
        installed = spec.installed
        self._active = (active_id == spec.id)
        if selected_id is not None:
            self._selected_id = selected_id
        selected = bool(getattr(self, "_selected_id", "") == spec.id)

        if self._active:
            self.badge.setText("使用中")
            self.badge.setStyleSheet(
                f"QLabel {{ color:{INK}; font-size:11px; border:1px solid #3A424F;"
                f" border-radius:9px; padding:1px 8px; background:#171C24; }}")
        elif selected and installed and not spec.builtin:
            self.badge.setText("已选择")
            self.badge.setStyleSheet(
                f"QLabel {{ color:{INK}; font-size:11px; border:1px solid #3A424F;"
                f" border-radius:9px; padding:1px 8px; background:#171C24; }}")
        elif spec.builtin:
            self.badge.setText("内置")
            self.badge.setStyleSheet(
                f"QLabel {{ color:{INK_DIM}; font-size:11px; background:transparent; }}")
        elif installed:
            self.badge.setText("已安装")
            self.badge.setStyleSheet(
                f"QLabel {{ color:{INK_DIM}; font-size:11px; background:transparent; }}")
        else:
            self.badge.setText("未下载")
            self.badge.setStyleSheet(
                f"QLabel {{ color:{INK_FAINT}; font-size:11px; background:transparent; }}")

        if self._downloading:
            return
        is_dict = spec.runtime == "builtin"
        is_nmt = spec.kind == "nmt"
        self.dl_btn.setVisible(not installed and not spec.builtin)
        self.del_btn.setVisible(installed and not spec.builtin)
        # 只有翻译模型能当引擎；OCR 模型挂在识别链路上，不在这颗按钮的语义里
        self.use_btn.setVisible(
            is_nmt and installed and not is_dict and not self._active and not selected)
        self.use_btn.setText("设为当前引擎")

    # ---------------- 下载 ----------------
    def _start_download(self) -> None:
        if self._downloading:
            return
        self._downloading = True
        self._cancel_evt.clear()
        self.bar.setValue(0)
        self.bar.show()
        self.status.show()
        self.dl_btn.hide()
        self.del_btn.hide()
        self.use_btn.hide()
        self.cancel_btn.show()
        self.badge.setText("下载中")
        self.badge.setStyleSheet(
            f"QLabel {{ color:{INK_DIM}; font-size:11px; background:transparent; }}")

        spec = self.spec
        bridge = self._bridge
        evt = self._cancel_evt

        def work():
            try:
                download_model(spec, evt, lambda p: bridge.progress.emit(p))
                bridge.finished.emit(spec.id)
            except Cancelled:
                bridge.failed.emit(spec.id, "已取消")
            except Exception as exc:
                bridge.failed.emit(spec.id, f"{type(exc).__name__}: {exc}")

        threading.Thread(target=work, daemon=True).start()

    def _cancel(self) -> None:
        self._cancel_evt.set()
        self.status.setText("正在取消…")

    def _on_progress(self, p: Progress) -> None:
        self.bar.setValue(int(p.ratio * 100))
        mb = p.done_bytes / 1e6
        tot = p.total_bytes / 1e6
        self.status.setText(
            f"{p.file_name}  {mb:.0f}/{tot:.0f} MB  {p.speed_bps/1e6:.1f} MB/s")

    def _on_finished(self, mid: str) -> None:
        self._downloading = False
        self.bar.hide()
        self.cancel_btn.hide()
        self.status.hide()
        self.refresh()
        self.parent_page_refresh()

    def _on_failed(self, mid: str, msg: str) -> None:
        self._downloading = False
        self.bar.hide()
        self.cancel_btn.hide()
        self.status.show()
        self.status.setText(msg)
        self.refresh()

    def parent_page_refresh(self) -> None:
        p = self.parent()
        while p is not None:
            if hasattr(p, "refresh_all"):
                p.refresh_all()
                return
            p = p.parent()


class ModelsPage(QWidget):
    engine_requested = Signal(str)

    def __init__(self, engine_manager, parent=None, selected_id=None):
        super().__init__(parent)
        self.mgr = engine_manager
        self._selected_id = selected_id if callable(selected_id) else (lambda: "")
        self.rows: dict[str, ModelRow] = {}
        self.section_counts: dict[str, QLabel] = {}
        self.sections: dict[str, QWidget] = {}
        self.rail_items: dict[str, _RailItem] = {}
        self._active_kind: str | None = None
        self._rail_guard = False
        self._disk_busy = False
        self._fs = _FsBridge(self)
        self._fs.deleted.connect(self._on_deleted)
        self._fs.disk_ready.connect(self._on_disk_ready)

        outer = QVBoxLayout(self)
        outer.setContentsMargins(22, 16, 22, 12)
        outer.setSpacing(0)

        # 页眉：小字眉标 + 大标题，右侧是磁盘占用（对应参考图的「保存时机」）
        outer.addWidget(eyebrow("本地模型库", "MODELS"))
        outer.addWidget(vspace(4))

        head = QHBoxLayout()
        head.setSpacing(8)
        head.addWidget(label("模型", "title"))
        head.addStretch(1)
        cap = QVBoxLayout()
        cap.setSpacing(2)
        cap.addWidget(label("— 磁盘占用", "faint"), 0, Qt.AlignRight)
        self.disk = label("", "mono")
        cap.addWidget(self.disk, 0, Qt.AlignRight)
        head.addLayout(cap)
        outer.addLayout(head)
        outer.addWidget(vspace(8))

        intro = label(
            "推理全在本机，离线可用。模型按用途分组，下载走 hf-mirror 镜像，"
            "支持断点续传。", "faint")
        intro.setWordWrap(True)
        outer.addWidget(intro)
        outer.addWidget(vspace(12))
        outer.addWidget(hairline())
        outer.addWidget(vspace(12))

        cats = catalog_by_kind()

        body = QHBoxLayout()
        body.setSpacing(12)

        # 左栏：01–04 编号目录
        # 142 + 12 的间距：右栏比原来宽 24px。少这 24px，opus-mt 那条说明
        # 会把「推荐默认。」的「认。」掉到第二行，一条两字的孤行很显眼。
        rail = QWidget()
        rail.setFixedWidth(142)
        rail_lay = QVBoxLayout(rail)
        rail_lay.setContentsMargins(0, 2, 0, 0)
        rail_lay.setSpacing(2)
        cap2 = label("分类", "faint")
        cap2.setStyleSheet(
            f"color:{INK_FAINT}; font-size:9px; letter-spacing:3px;")
        rail_lay.addWidget(cap2)
        rail_lay.addSpacing(6)
        for i, (kind, title, _desc, _code, _items) in enumerate(cats, 1):
            item = _RailItem(i, title, kind)
            item.clicked.connect(self._jump)
            self.rail_items[kind] = item
            rail_lay.addWidget(item)
        rail_lay.addStretch(1)
        self.rail = rail
        body.addWidget(rail, 0)

        # 右栏：可滚动的分组卡片
        self.scroll = QScrollArea()
        self.scroll.setWidgetResizable(True)
        self.scroll.setFrameShape(QFrame.NoFrame)
        self.scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        inner = QWidget()
        self.list_layout = QVBoxLayout(inner)
        self.list_layout.setContentsMargins(0, 28, 14, 0)
        self.list_layout.setSpacing(0)
        for gi, (kind, title, desc, code, items) in enumerate(cats):
            if gi:
                self.list_layout.addSpacing(22)
            self._add_section(kind, title, desc, code, items, inner)
        self.list_layout.addStretch(1)
        self.scroll.setWidget(inner)
        body.addWidget(self.scroll, 1)
        outer.addLayout(body, 1)

        self.scroll.verticalScrollBar().valueChanged.connect(self._spy)

        outer.addWidget(vspace(8))
        self.msg = label("", "meta")
        self.msg.setWordWrap(True)
        self.msg.setContentsMargins(154, 0, 0, 0)
        outer.addWidget(self.msg)

        self.mgr.loading.connect(lambda n: self._say(f"正在加载 {n}…", "meta"))
        self.mgr.loaded.connect(self._on_loaded)
        self.mgr.failed.connect(lambda m: self._say(m, "warn"))
        self.refresh_all()
        if cats:
            self._set_rail(cats[0][0])

    def resizeEvent(self, ev):
        super().resizeEvent(ev)
        # 最小窗（560）下把分类目录收起：它只是跳转索引，卡片本身仍按序排好，
        # 不收会把右列的「设为当前引擎」挤到视口外面点不到。宽窗一律显示。
        on = self.width() >= 640
        self.rail.setVisible(on)
        msg = getattr(self, "msg", None)
        if msg is not None:      # 状态行原本缩进到右栏起点（150 + 18），收栏后归零
            msg.setContentsMargins(154 if on else 0, 0, 0, 0)

    # ---------------- 分组 ----------------
    def _add_section(self, kind: str, title: str, desc: str, code: str,
                     items: list[ModelSpec], parent: QWidget) -> None:
        """一组 = 编号标题 + 一张卡片；说明作为卡片的脚注，不另起一段。"""
        box = QWidget(parent)
        lay = QVBoxLayout(box)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(8)

        head = QHBoxLayout()
        head.setSpacing(8)
        num = label(f"{len(self.sections) + 1:02d}", "mono")
        num.setStyleSheet(
            f"color:{ACCENT_HI}; font-family:'{FONT_MONO}'; font-size:12px;")
        head.addWidget(num, 0, Qt.AlignVCenter)
        # 组名比模型名多半档（16 对 15），否则一页看下去标题和行名一样重
        grp = label(title, "rowtitle")
        grp.setStyleSheet(f"font-size:16px; font-weight:600; color:{INK};")
        head.addWidget(grp, 0, Qt.AlignVCenter)
        en = label(code, "mono")
        en.setStyleSheet(
            f"color:{INK_FAINT}; font-family:'{FONT_MONO}'; font-size:10px;"
            f" letter-spacing:2px;")
        head.addWidget(en, 0, Qt.AlignVCenter)
        head.addStretch(1)
        count = label("", "mono")
        self.section_counts[kind] = count
        head.addWidget(count, 0, Qt.AlignVCenter)
        lay.addLayout(head)

        card = QWidget(box)
        card.setObjectName("mcard")
        # 滚动区里的 QWidget 不吃全局样式表的底色，得显式打开
        card.setAttribute(Qt.WA_StyledBackground, True)
        rows = QVBoxLayout(card)
        rows.setContentsMargins(0, 2, 0, 0)
        rows.setSpacing(0)
        for i, spec in enumerate(items):
            r = ModelRow(spec, card, last=(i == len(items) - 1))
            r.use_clicked.connect(self._on_use)
            r.delete_clicked.connect(self._on_delete)
            self.rows[spec.id] = r
            rows.addWidget(r)

        if desc:
            rows.addWidget(hairline(soft=True))
            hint = label(desc, "faint")
            hint.setWordWrap(True)
            hint.setContentsMargins(16, 10, 16, 11)
            rows.addWidget(hint)

        lay.addWidget(card)
        self.sections[kind] = box
        self.list_layout.addWidget(box)

    # ---------------- 左栏联动 ----------------
    def _set_rail(self, kind: str) -> None:
        if getattr(self, "_active_kind", None) == kind:
            return
        self._active_kind = kind
        for k, item in self.rail_items.items():
            item.set_active(k == kind)

    def _jump(self, kind: str) -> None:
        w = self.sections.get(kind)
        if w is None or not self.rail_items:
            return
        bar = self.scroll.verticalScrollBar()
        anim = QPropertyAnimation(bar, b"value", self)
        anim.setDuration(240)
        anim.setEasingCurve(QEasingCurve.OutCubic)
        anim.setStartValue(bar.value())
        anim.setEndValue(max(0, w.y() - 2))
        self._rail_guard = True
        anim.finished.connect(lambda: setattr(self, "_rail_guard", False))
        anim.start(QPropertyAnimation.DeleteWhenStopped)
        self._anim = anim
        self._set_rail(kind)

    def _spy(self, value: int) -> None:
        """滚到哪一组，左栏就亮哪一条。到底时高亮最后一组，否则尾部几组永远轮不到。"""
        if self._rail_guard or not self.sections:
            return
        bar = self.scroll.verticalScrollBar()
        if bar.maximum() > 0 and value >= bar.maximum() - 1:
            self._set_rail(list(self.sections)[-1])
            return
        current = next(iter(self.sections))
        for kind, w in self.sections.items():
            if w.y() - 40 <= value:
                current = kind
        self._set_rail(current)

    def _say(self, text: str, kind: str = "meta") -> None:
        self.msg.setObjectName(kind)
        self.msg.setText(text)
        self.msg.style().unpolish(self.msg)
        self.msg.style().polish(self.msg)

    def _on_loaded(self, name: str, ms: float) -> None:
        tail = f"  {ms/1000:.1f}s" if ms > 1 else ""
        short = name.replace("local:", "")
        self._say(f"已切换到 {short}{tail}", "ok")
        self.refresh_selection()

    def _on_use(self, mid: str) -> None:
        self.engine_requested.emit(mid)

    def _on_delete(self, mid: str) -> None:
        spec = by_id(mid)
        if spec is None:
            return
        box = QMessageBox(self)
        box.setWindowTitle("删除模型")
        box.setText(f"删除 {spec.name}？")
        box.setInformativeText(f"将释放约 {spec.size_mb:.0f} MB，之后可重新下载。")
        box.setStandardButtons(QMessageBox.Yes | QMessageBox.No)
        box.setDefaultButton(QMessageBox.No)
        if box.exec() != QMessageBox.Yes:
            return
        if self.mgr.spec is not None and self.mgr.spec.id == mid:
            self.mgr.unload()
        # 数 GB 的 rmtree 放后台线程：GUI 线程同步删会让整个窗口假死；
        # 结果经信号回 GUI 线程再提示并刷新。
        br = self._fs

        def work():
            try:
                remove_model(spec)
                br.deleted.emit(mid, True, "")
            except Exception as exc:
                br.deleted.emit(mid, False, f"{type(exc).__name__}: {exc}")

        threading.Thread(target=work, daemon=True, name="models-delete").start()

    def _on_deleted(self, mid: str, ok: bool, msg: str) -> None:
        spec = by_id(mid)
        name = spec.name if spec is not None else mid
        if ok:
            self._say(f"已删除 {name}")
        else:
            self._say(f"删除失败：{msg}", "warn")
        self.refresh_all()

    def _on_disk_ready(self, text: str, tip: str) -> None:
        self._disk_busy = False
        self.disk.setText(text)
        self.disk.setToolTip(tip)

    def refresh_selection(self) -> None:
        """只刷新「使用中/已选择」与按钮显隐，不做耗时的磁盘占用扫描。"""
        active = self.mgr.spec.id if self.mgr.spec is not None else None
        sel = self._selected_id() if callable(self._selected_id) else ""
        for cid, r in self.rows.items():
            r.refresh(active, sel)

    def refresh_all(self) -> None:
        self.refresh_selection()
        for kind, lbl in self.section_counts.items():
            items = [m for m in CATALOG if m.kind == kind]
            done = sum(1 for m in items if m.installed)
            mb = sum(m.size_mb for m in items if m.installed and not m.builtin)
            tail = f"  ·  {mb:.0f} MB" if mb else ""
            lbl.setText(f"{done}/{len(items)} 已装{tail}")
        self._refresh_disk()

    def _refresh_disk(self) -> None:
        """磁盘占用全树 rglob+stat 很慢，后台算；已有任务在跑就不叠加。"""
        if self._disk_busy:
            return
        self._disk_busy = True
        br = self._fs

        def work():
            try:
                u = disk_usage()
                br.disk_ready.emit(f"{u['total']/1e6:.0f} MB", str(u["root"]))
            except Exception:
                br.disk_ready.emit("—", "")

        threading.Thread(target=work, daemon=True, name="models-disk").start()


