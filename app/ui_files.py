"""文件翻译页：文档（Word / TXT / Markdown）与 PDF 两个拖拽区。

拖进来或点选的文件排成队列，共用实时翻译的引擎与缓存；译完按原格式另存。
"""
from __future__ import annotations

import threading
import time
from pathlib import Path

from PySide6.QtCore import Qt, QObject, Signal, QUrl
from PySide6.QtGui import QColor, QDesktopServices, QPainter, QPen
from PySide6.QtWidgets import (
    QFileDialog, QHBoxLayout, QLineEdit, QListWidget, QListWidgetItem,
    QProgressBar, QPushButton, QStackedWidget, QVBoxLayout, QWidget,
)

from . import filetranslate as ft
from .ui_kit import (
    INK, LINE_CONTROL, LINE_SOFT, WELL, WORLD_2,
    Section, eyebrow, hairline, label, vspace,
)

_LIST_QSS = f"""
QListWidget {{ background: {WELL}; border: 1px solid {LINE_SOFT};
    border-radius: 10px; padding: 2px; outline: none; }}
QListWidget::item {{ padding: 9px 10px; border-bottom: 1px solid {LINE_SOFT}; }}
QListWidget::item:hover {{ background: #1B212A; }}
QListWidget::item:selected {{ background: #2A313D; }}
"""


class _DropArea(QWidget):
    """虚线投放框：拖入或点击都走 picked 信号，扩展名在面板里再筛。

    两种形态：队列空的时候它就是空态（大块、居中、一句话）；
    队列有文件时收成 44px 的一条「继续拖入」，不再额外画一张「队列为空」的卡。
    """

    picked = Signal(list)

    def __init__(self, hint: str, compact: bool = False, parent=None):
        super().__init__(parent)
        self.setAcceptDrops(True)
        self.setCursor(Qt.PointingHandCursor)
        self._compact = compact
        if compact:
            self.setFixedHeight(44)
        else:
            # 空态投放区是「提示」不是「画布」：给到能放下两行字再加一点余量就够，
            # 剩下的高度留给文件列表，避免一屏只有虚线框。
            self.setFixedHeight(168)
        self.setToolTip("拖拽多个文件到这里，或点击手动选择")
        self._hot = False
        lay = QVBoxLayout(self)
        lay.setContentsMargins(8, 8, 8, 8)
        lay.setSpacing(4)
        if compact:
            lay.setAlignment(Qt.AlignCenter)
        self.main_hint = label("继续拖入文件" if compact else "拖入文件，或点击选择",
                               "rowlabel" if compact else "rowtitle")
        self.main_hint.setAlignment(Qt.AlignCenter)
        lay.addWidget(self.main_hint)
        if not compact:
            self.hint = label(hint, "note")
            self.hint.setAlignment(Qt.AlignCenter)
            self.hint.setWordWrap(True)
            # 上下各留一段伸缩，两行字才落在虚线框正中，而不是贴在顶边
            lay.insertStretch(0, 1)
            lay.addWidget(self.hint)
            lay.addStretch(1)

    def paintEvent(self, event):  # noqa: N802
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing, True)
        r = self.rect().adjusted(1, 1, -1, -1)
        edge = INK if self._hot else LINE_CONTROL if self.isEnabled() else LINE_SOFT
        p.setPen(QPen(QColor(edge), 1, Qt.SolidLine if self._hot else Qt.DashLine))
        p.setBrush(QColor(WORLD_2 if self._hot else WELL))
        p.drawRoundedRect(r, 8, 8)
        p.end()

    def _set_hot(self, hot: bool) -> None:
        self._hot = hot
        self.main_hint.setText(("松手，加入队列" if hot else "继续拖入文件")
                               if self._compact else
                               ("松手，加入队列" if hot else "拖入文件，或点击选择"))
        self.main_hint.setStyleSheet(f"color: {INK};" if hot else "")
        self.update()

    def dragEnterEvent(self, event):  # noqa: N802
        if event.mimeData().hasUrls() and self.isEnabled():
            event.acceptProposedAction()
            self._set_hot(True)

    def dragLeaveEvent(self, event):  # noqa: N802
        self._set_hot(False)

    def dropEvent(self, event):  # noqa: N802
        self._set_hot(False)
        paths = [u.toLocalFile() for u in event.mimeData().urls() if u.isLocalFile()]
        if paths:
            self.picked.emit(paths)
        event.acceptProposedAction()

    def mousePressEvent(self, event):  # noqa: N802
        if self.isEnabled():
            self.picked.emit([])     # 空列表代表走文件对话框
        super().mousePressEvent(event)


_TYPE_NAMES = {
    ".docx": "DOCX", ".txt": "TXT", ".md": "MD", ".pdf": "PDF",
    ".png": "PNG", ".jpg": "JPG", ".jpeg": "JPG", ".webp": "WEBP",
    ".bmp": "BMP", ".tif": "TIFF", ".tiff": "TIFF",
}


class _FilePanel(QWidget):
    """一个混合队列：文档与 PDF 一起收，按扩展名自动路由。"""

    picked = Signal(list)

    def __init__(self, title: str, desc: str, exts, parent=None):
        super().__init__(parent)
        self.exts = set(exts)
        self.items: dict[str, QListWidgetItem] = {}
        self.state: dict[str, str] = {}

        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(0)
        sec = Section("02", title, "QUEUE", card=False)
        self.count = label("0 个", "mono")
        sec.head.addWidget(self.count)
        lay.addWidget(sec)
        desc_lb = label(desc, "note")
        desc_lb.setWordWrap(True)
        sec.add(desc_lb)
        sec.gap(10)

        self.drop = _DropArea("支持多选 · Word / PDF / 图片 / TXT / MD")
        self.drop_small = _DropArea("", compact=True)
        self.drop_small.hide()
        sec.add(self.drop_small)
        sec.gap(0)

        bar = QHBoxLayout()
        bar.setSpacing(6)
        self.add_btn = QPushButton("选择文件")
        self.add_btn.setObjectName("ghost")
        self.remove_btn = QPushButton("移除选中")
        self.remove_btn.setObjectName("link")
        self.clear_btn = QPushButton("清空")
        self.clear_btn.setObjectName("link")
        bar.addWidget(self.add_btn)
        bar.addWidget(self.remove_btn)
        bar.addWidget(self.clear_btn)
        bar.addStretch(1)
        sec.add_layout(bar)
        sec.gap(6)

        self.list = QListWidget()
        self.list.setStyleSheet(_LIST_QSS)
        self.list.setSelectionMode(QListWidget.ExtendedSelection)
        self.list.setMinimumHeight(104)
        self.list.setToolTip("双击打开译文；选中后可移除")
        # 队列空时就是这一块：投放区自己充当空态，不再叠一张「队列为空」的卡
        self.empty = QWidget()
        self.empty.setObjectName("emptybox")
        el = QVBoxLayout(self.empty)
        el.setContentsMargins(0, 0, 0, 0)
        # 投放区贴着工具条走，别在空态里被垂直居中，否则离「选择文件」很远
        el.addWidget(self.drop, 0, Qt.AlignmentFlag.AlignTop)
        el.addStretch(1)
        self.stack = QStackedWidget()
        self.stack.addWidget(self.empty)
        self.stack.addWidget(self.list)
        self.stack.setCurrentWidget(self.empty)
        sec.add(self.stack, 1)

        self.remove_btn.clicked.connect(self.remove_selected)
        self.clear_btn.clicked.connect(self.clear)
        self.list.itemDoubleClicked.connect(self._open_item)
        self.drop.picked.connect(self.picked.emit)
        self.drop_small.picked.connect(self.picked.emit)

    def add(self, paths) -> tuple[int, int]:
        """返回 (新增数, 被过滤数)；同名文件只收一次。"""
        added = skipped = 0
        for raw in paths:
            p = Path(str(raw))
            if p.suffix.lower() not in self.exts or not p.is_file():
                skipped += 1
                continue
            key = str(p.resolve())
            if key in self.items:
                # 已完成的文件再拖一次 = 重译，不用先清空整个队列
                if self.state.get(key) == "完成":
                    self.set_state(key, "等待")
                    added += 1
                else:
                    skipped += 1
                continue
            kind = _TYPE_NAMES.get(p.suffix.lower(), p.suffix.upper().lstrip("."))
            item = QListWidgetItem(f"{kind}   ·   {p.name}   ·   等待")
            item.setData(Qt.UserRole, key)
            item.setToolTip(key)
            self.list.addItem(item)
            self.items[key] = item
            self.state[key] = "等待"
            added += 1
        self._sync_count()
        return added, skipped

    def paths(self) -> list[str]:
        """只排未完成的；译完的文件留在列表里供打开，但不重复跑。"""
        return [p for p, s in self.state.items() if s != "完成"]

    def set_state(self, path: str, state: str, detail: str = "") -> None:
        item = self.items.get(str(path))
        if item is None:
            return
        self.state[str(path)] = state
        name = Path(str(path)).name
        kind = _TYPE_NAMES.get(Path(str(path)).suffix.lower(), "")
        suffix = f"{kind}   ·   {name}   ·   {state}" + (
            f"  {detail}" if detail else "")
        item.setText(suffix)
        item.setToolTip(f"{path}\n{state} {detail}".strip())
        self._sync_count()

    def output_of(self, path: str) -> str:
        item = self.items.get(str(path))
        return item.data(Qt.UserRole + 1) or "" if item is not None else ""

    def remember_output(self, path: str, out: str) -> None:
        item = self.items.get(str(path))
        if item is not None:
            item.setData(Qt.UserRole + 1, out)

    def remove_selected(self) -> None:
        for item in self.list.selectedItems():
            key = item.data(Qt.UserRole)
            self.items.pop(key, None)
            self.state.pop(key, None)
            self.list.takeItem(self.list.row(item))
        self._sync_count()

    def clear(self) -> None:
        self.items.clear()
        self.state.clear()
        self.list.clear()
        self._sync_count()

    def busy(self, busy: bool) -> None:
        for widget in (self.drop, self.drop_small, self.add_btn,
                       self.remove_btn, self.clear_btn):
            widget.setEnabled(not busy)

    def _sync_count(self) -> None:
        n = len(self.items)
        pending = sum(1 for s in self.state.values() if s != "完成")
        self.count.setText(f"{n} 个" if n == pending else f"{pending}/{n} 待译")
        has_files = bool(n)
        self.stack.setCurrentWidget(self.list if has_files else self.empty)
        self.drop_small.setVisible(has_files)

    def _open_item(self, item: QListWidgetItem) -> None:
        key = item.data(Qt.UserRole)
        out = self.output_of(key)
        target = out if out and Path(out).exists() else key
        QDesktopServices.openUrl(QUrl.fromLocalFile(target))


class _Bridge(QObject):
    progress = Signal(str, str, str)
    failed = Signal(str, str)
    done = Signal(int, int, float, bool)


class FilesPage(QWidget):
    def __init__(self, service, engine_manager, get_target, cfg: dict,
                 save_config=None, parent=None):
        super().__init__(parent)
        self.service = service
        self.mgr = engine_manager
        self.get_target = get_target
        self.cfg = cfg
        self.save_config = save_config
        self._cancel: threading.Event | None = None
        self._thread: threading.Thread | None = None

        root = QVBoxLayout(self)
        root.setContentsMargins(22, 14, 22, 12)
        root.setSpacing(0)

        head = QHBoxLayout()
        head.setSpacing(12)
        titles = QVBoxLayout()
        titles.setSpacing(4)
        titles.addWidget(eyebrow("批量翻译", "FILES"))
        titles.addWidget(label("文件翻译", "display"))
        sub = label("Word、TXT、Markdown、PDF 与图片都拖进同一个窗口，按扩展名自动识别；"
                    "扫描 PDF 和图片会先还原版面再翻译，译完按原格式另存。"
                    "共用实时翻译的引擎与缓存。", "faint")
        sub.setWordWrap(True)
        titles.addWidget(sub)
        head.addLayout(titles, 1)
        self.target_chip = label("目标 · 中文", "chip")
        self.target_chip.setToolTip("在「实时翻译」页改目标语")
        head.addWidget(self.target_chip, 0, Qt.AlignTop)
        root.addLayout(head)
        root.addWidget(vspace(10))
        root.addWidget(hairline())
        root.addWidget(vspace(10))

        # 输出目录：默认 data/translated，可改并记住
        s1 = Section("01", "输出", "OUTPUT")
        out_row = QHBoxLayout()
        out_row.setSpacing(8)
        out_row.addWidget(label("输出目录", "rowlabel"))
        self.out_edit = QLineEdit(str(self._output_dir()))
        self.out_edit.setReadOnly(True)
        self.out_edit.setToolTip("译文写入这里；点「更改」换目录")
        out_row.addWidget(self.out_edit, 1)
        self.browse_btn = QPushButton("更改")
        self.browse_btn.setObjectName("ghost")
        self.folder_btn = QPushButton("打开")
        self.folder_btn.setObjectName("ghost")
        out_row.addWidget(self.browse_btn)
        out_row.addWidget(self.folder_btn)
        s1.add_layout(out_row)
        root.addWidget(s1)
        root.addWidget(vspace(18))

        self.panel = _FilePanel(
            "待译文件",
            "Word / TXT / Markdown 按段落或行翻译；PDF 与图片先还原版面"
            "（文字层优先，扫描件自动 OCR；表格按单元格重建），再把译文原位写回。",
            ft.SUPPORTED_EXTS)
        root.addWidget(self.panel, 1)
        root.addWidget(vspace(10))
        self.progress = QProgressBar()
        self.progress.setRange(0, 1)
        self.progress.setValue(0)
        self.progress.setTextVisible(False)
        self.progress.setFixedHeight(2)
        self.progress.hide()
        root.addWidget(self.progress)

        root.addWidget(hairline())
        bottom = QHBoxLayout()
        bottom.setContentsMargins(0, 9, 0, 0)
        bottom.setSpacing(8)
        self.status = label("就绪 · 拖入文件后点「开始翻译」", "mono")
        bottom.addWidget(self.status, 1)
        self.stop_btn = QPushButton("停止")
        self.stop_btn.setObjectName("ghost")
        self.stop_btn.setEnabled(False)
        self.go_btn = QPushButton("开始翻译")
        self.go_btn.setObjectName("primary")
        self.go_btn.setMinimumWidth(108)
        self.go_btn.setToolTip("只翻译队列里未完成的文件；完成后再拖同一文件可重译")
        bottom.addWidget(self.stop_btn)
        bottom.addWidget(self.go_btn)
        root.addLayout(bottom)

        self.panel.picked.connect(self._picked)
        self.panel.add_btn.clicked.connect(self._choose)

        self.bridge = _Bridge()
        self.bridge.progress.connect(self._on_progress)
        self.bridge.failed.connect(self._on_failed)
        self.bridge.done.connect(self._on_done)
        self.go_btn.clicked.connect(self._start)
        self.stop_btn.clicked.connect(self._stop)
        self.browse_btn.clicked.connect(self._choose_output)
        self.folder_btn.clicked.connect(self._open_folder)
        self._refresh_chip()

    def showEvent(self, event):  # noqa: N802
        super().showEvent(event)
        self._refresh_chip()

    def shutdown(self) -> None:
        """先置取消位，再等工作线程收尾。

        线程是 daemon：进程退出时不会等它，正写到一半的输出就会截断。现在
        文件本身都写临时文件再 os.replace，这里再 join 一小会儿让当前文件
        正常收口/清理临时文件；真的卡在模型里也不阻塞关窗。"""
        if self._cancel is not None:
            self._cancel.set()
        t = self._thread
        if t is not None and t.is_alive():
            t.join(timeout=2.0)

    def _refresh_chip(self) -> None:
        tgt = (self.get_target() or "zh").lower()
        name = {"zh": "中文", "en": "英文", "ja": "日文", "ko": "韩文"}.get(tgt, tgt.upper())
        self.target_chip.setText(f"目标 · {name}")

    def _output_dir(self) -> Path:
        p = self.cfg.get("file_output_dir", "")
        return Path(p) if p else _default_output()

    def _say(self, text: str, kind: str = "mono") -> None:
        self.status.setObjectName(kind)
        self.status.setText(text)
        self.status.style().unpolish(self.status)
        self.status.style().polish(self.status)

    # ---------------- 加文件 ----------------
    def _picked(self, paths: list[str]) -> None:
        if not paths:
            self._choose()
            return
        added, skipped = self.panel.add(paths)
        extra = f"，跳过 {skipped} 个（类型不符或重复）" if skipped else ""
        self._say(f"已加入 {added} 个文件{extra}" if added else f"没有可加入的文件{extra}",
                  "mono" if added else "warn")

    def _choose(self) -> None:
        paths, _ = QFileDialog.getOpenFileNames(
            self, "选择文件",
            filter="支持的文件 (*.docx *.txt *.md *.pdf *.png *.jpg *.jpeg "
                   "*.webp *.bmp *.tif *.tiff)")
        if paths:
            self._picked(paths)

    def _choose_output(self) -> None:
        d = QFileDialog.getExistingDirectory(self, "选择输出目录", str(self._output_dir()))
        if not d:
            return
        self.cfg["file_output_dir"] = d
        self.out_edit.setText(d)
        self.out_edit.setToolTip(d)
        if self.save_config is not None:
            self.save_config(self.cfg)

    def _open_folder(self) -> None:
        d = self._output_dir()
        d.mkdir(parents=True, exist_ok=True)
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(d)))

    # ---------------- 翻译队列 ----------------
    def _all_files(self) -> list[str]:
        return self.panel.paths()

    def _start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        files = self._all_files()
        if not files:
            self._say("没有待译文件。再拖同一文件可重译。" if self.panel.items
                      else "先拖入或选择文件。", "warn")
            return
        cancel = threading.Event()
        self._cancel = cancel
        self.go_btn.setEnabled(False)
        self.go_btn.setText("翻译中…")
        self.stop_btn.setEnabled(True)
        self.panel.busy(True)
        self.progress.setRange(0, len(files))
        self.progress.setValue(0)
        self.progress.show()
        self._say(f"准备翻译 {len(files)} 个文件…")
        # 会话式懒加载：第一次真正翻译时才触发当前选中引擎的加载
        if self.mgr is not None and hasattr(self.mgr, "ensure_started"):
            try:
                self.mgr.ensure_started()
            except Exception:
                pass

        svc, mgr = self.service, self.mgr
        target = self.get_target()
        out_dir = self._output_dir()
        bridge = self.bridge

        def work():
            ok = fail = 0
            used_names: set[str] = set()
            t0 = time.perf_counter()
            for path in files:
                if cancel.is_set():
                    break
                bridge.progress.emit(path, "翻译中", "")
                try:
                    ft.wait_engine(svc, mgr)
                    out = ft.output_path(path, out_dir, target, used_names)
                    def progress(done, total, _p=path):
                        bridge.progress.emit(_p, "翻译中", f"{done}/{total} 段")
                    ft.translate_file(path, out, svc, target,
                                      on_progress=progress,
                                      cancelled=cancel.is_set)
                    ok += 1
                    bridge.progress.emit(path, "完成", "")
                    # 输出路径走信号回主线程写入，双击列表项即可打开
                    bridge.progress.emit(path, "", out.as_posix())
                except ft.Cancelled:
                    bridge.progress.emit(path, "已停止", "")
                    break
                except Exception as exc:
                    fail += 1
                    msg = f"{type(exc).__name__}: {exc}"
                    bridge.progress.emit(path, "失败", "")
                    bridge.failed.emit(path, msg)
            bridge.done.emit(ok, fail, (time.perf_counter() - t0) * 1000,
                             cancel.is_set())

        self._thread = threading.Thread(target=work, daemon=True,
                                        name="file-translate")
        self._thread.start()

    def _stop(self) -> None:
        if self._cancel is not None:
            self._cancel.set()
        self.stop_btn.setEnabled(False)
        self._say("正在停止…（当前批次结束后退出）")

    def _on_progress(self, path: str, state: str, detail: str) -> None:
        if state == "完成":
            self.progress.setValue(min(self.progress.value() + 1,
                                       self.progress.maximum()))
        if state:
            self.panel.set_state(path, state, detail)
        elif detail:
            # 译完把输出路径记到该项，双击即可打开
            self.panel.remember_output(path, detail)

    def _on_failed(self, path: str, msg: str) -> None:
        self._say(f"{Path(path).name} 失败：{msg}", "warn")

    def _on_done(self, ok: int, fail: int, ms: float, stopped: bool) -> None:
        self.go_btn.setEnabled(True)
        self.go_btn.setText("开始翻译")
        self.stop_btn.setEnabled(False)
        self.panel.busy(False)
        self.progress.hide()
        self._thread = None
        tail = "已停止 · " if stopped else ""
        self._say(f"{tail}完成 {ok} 个，失败 {fail} 个 · {ms / 1000:.1f}s",
                  "warn" if fail else "mono")


def _default_output() -> Path:
    return Path(__file__).resolve().parent.parent / "data" / "translated"

