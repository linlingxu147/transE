"""游戏汉化页：把文件预翻译流水线接到界面上。

设计取舍：
- 所有工序都跑在 QThread 里，界面只收日志和结果，绝不在主线程碰磁盘。
- 质检结果直接变成可编辑表格，改一条就落一条 overrides，不需要手改 JSON。
- 工序之间不做自动串联：抽完先看条数，译完先看质检，再由人决定要不要打包。
  预翻译写错会坏游戏，自动跑到底反而是风险。
"""
from __future__ import annotations

import json
import webbrowser
from pathlib import Path

from PySide6.QtCore import QThread, Qt, Signal
from PySide6.QtGui import QColor
from PySide6.QtWidgets import (
    QFileDialog, QHBoxLayout, QHeaderView, QLineEdit, QMessageBox,
    QPlainTextEdit, QProgressBar, QPushButton, QSizePolicy, QSplitter,
    QTableWidget, QTableWidgetItem, QVBoxLayout, QWidget,
)

from .ui_kit import (ACCENT, ACCENT_HI, CANVAS, INK, INK_DIM, INK_FAINT, LINE,
                     LINE_SOFT, WORLD, ComboBox, Section, eyebrow, hairline,
                     label, vspace)

ROOT = Path(__file__).resolve().parent.parent
LANG_NAMES = {"en": "英文", "ja": "日文", "ko": "韩文", "zh": "中文",
              "ru": "俄文", "fr": "法文", "de": "德文", "es": "西班牙文"}
SEV_TEXT = {"ok": "通过", "review": "复核", "reject": "拒绝"}

TABLE_QSS = f"""
QTableWidget {{
    background: {CANVAS}; color: {INK}; border: 1px solid {LINE_SOFT};
    gridline-color: {LINE_SOFT}; font-family: "Microsoft YaHei UI";
    font-size: 12px; selection-background-color: #232A34;
    selection-color: {INK};
}}
QHeaderView::section {{
    background: {WORLD}; color: {INK_DIM}; border: none;
    border-bottom: 1px solid {LINE}; padding: 5px 8px;
    font-family: "Microsoft YaHei UI"; font-size: 11px;
}}
QComboBox, QLineEdit {{
    background: {WORLD}; color: {INK}; border: 1px solid {LINE_SOFT};
    border-radius: 5px; padding: 4px 8px; font-size: 12px;
}}
QComboBox::drop-down {{ border: none; width: 16px; }}
QComboBox QAbstractItemView {{
    background: {WORLD}; color: {INK}; border: 1px solid {LINE};
    selection-background-color: #232A34;
}}
QProgressBar {{
    background: {LINE_SOFT}; border: none; border-radius: 2px;
    height: 3px; text-align: center; color: transparent;
}}
QProgressBar::chunk {{ background: {ACCENT}; border-radius: 2px; }}
"""


class GameWorker(QThread):
    """跑一个工序。异常一律转成信号，线程里绝不弹窗。"""

    log = Signal(str)
    done = Signal(object)
    fail = Signal(str)

    def __init__(self, fn, parent=None):
        super().__init__(parent)
        self.fn = fn

    def run(self) -> None:
        try:
            self.done.emit(self.fn())
        except SystemExit as e:            # 流水线用 SystemExit 表达“条件不满足”
            self.fail.emit(str(e) or "工序中止")
        except Exception as e:
            self.fail.emit(f"{type(e).__name__}: {e}")


class GamePage(QWidget):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("page")
        self.setStyleSheet(TABLE_QSS)
        self.proj = None
        self.worker: GameWorker | None = None
        self._rows: list[dict] = []
        self._loading = False

        root = QVBoxLayout(self)
        root.setContentsMargins(22, 18, 22, 14)
        root.setSpacing(0)

        head = QHBoxLayout()
        head.setSpacing(12)
        titles = QVBoxLayout()
        titles.setSpacing(4)
        titles.addWidget(eyebrow("游戏汉化", "GAME"))
        titles.addWidget(label("游戏汉化", "display"))
        sub = label("抽出游戏文本 → 批量翻译 → 质检 → 回写补丁。全程不原地改文件，随时可还原。",
                    "faint")
        sub.setWordWrap(True)
        titles.addWidget(sub)
        head.addLayout(titles, 1)
        self.engine_chip = label("引擎 · 未选择", "chip")
        self.engine_chip.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        head.addWidget(self.engine_chip, 0, Qt.AlignmentFlag.AlignTop)
        root.addLayout(head)
        root.addWidget(vspace(12))
        root.addWidget(hairline())
        root.addWidget(vspace(10))

        # ---- 目录 ----
        sec1 = Section("01", "目录", "PATH", card=False)
        root.addWidget(sec1)
        dirs = QVBoxLayout()
        dirs.setSpacing(6)
        row1 = QHBoxLayout()
        row1.setSpacing(6)
        row1.addWidget(label("游戏目录", "rowlabel"))
        self.game_edit = QLineEdit()
        self.game_edit.setPlaceholderText("选择游戏根目录（含 data / www / Content 的那一层）")
        row1.addWidget(self.game_edit, 1)
        self.pick_game = QPushButton("浏览")
        self.pick_game.setObjectName("ghost")
        self.pick_game.clicked.connect(self._pick_game)
        row1.addWidget(self.pick_game)
        dirs.addLayout(row1)

        row2 = QHBoxLayout()
        row2.setSpacing(6)
        row2.addWidget(label("工程目录", "rowlabel"))
        self.work_edit = QLineEdit()
        self.work_edit.setPlaceholderText("留空则放在游戏目录旁的 _transE 文件夹")
        row2.addWidget(self.work_edit, 1)
        self.pick_work = QPushButton("浏览")
        self.pick_work.setObjectName("ghost")
        self.pick_work.clicked.connect(self._pick_work)
        row2.addWidget(self.pick_work)
        dirs.addLayout(row2)
        sec1.add_layout(dirs)
        root.addWidget(vspace(14))

        # ---- 参数与工序 ----
        sec2 = Section("02", "工序", "PIPELINE", card=False)
        root.addWidget(sec2)
        bar = QHBoxLayout()
        bar.setSpacing(8)
        bar.addWidget(label("源", "meta"))
        self.src_combo = ComboBox()
        for code, name in LANG_NAMES.items():
            self.src_combo.addItem(name, code)
        bar.addWidget(self.src_combo)
        bar.addWidget(label("→", "meta"))
        self.dst_combo = ComboBox()
        for code, name in LANG_NAMES.items():
            self.dst_combo.addItem(name, code)
        self.dst_combo.setCurrentIndex(self.dst_combo.findData("zh"))
        bar.addWidget(self.dst_combo)
        bar.addSpacing(8)
        self.backend = ComboBox()
        for code, name in (("stub", "演练（不加载模型）"), ("local", "本地模型"),
                           ("openai", "云端接口")):
            self.backend.addItem(name, code)
        self.backend.setCurrentIndex(0)
        bar.addWidget(self.backend)
        bar.addStretch(1)
        sec2.add_layout(bar)
        sec2.gap(8)

        acts = QHBoxLayout()
        acts.setSpacing(6)
        self.b_extract = self._act("抽取", self.on_extract, "primary")
        self.b_trans = self._act("翻译", self.on_translate, "ghost")
        self.b_check = self._act("质检", self.on_validate, "ghost")
        self.b_font = self._act("字体", self.on_fonts, "ghost")
        self.b_build = self._act("打包", self.on_build, "ghost")
        self.b_apply = self._act("回写", self.on_apply, "ghost")
        self.b_restore = self._act("还原", self.on_restore, "link")
        for b in (self.b_extract, self.b_trans, self.b_check, self.b_font,
                  self.b_build, self.b_apply, self.b_restore):
            acts.addWidget(b)
        acts.addStretch(1)
        self.open_work = QPushButton("打开工程目录")
        self.open_work.setObjectName("link")
        self.open_work.clicked.connect(self._open_work)
        acts.addWidget(self.open_work)
        sec2.add_layout(acts)
        root.addWidget(vspace(8))

        self.bar = QProgressBar()
        self.bar.setRange(0, 1)
        self.bar.setValue(0)
        self.bar.setTextVisible(False)
        self.bar.setVisible(False)
        root.addWidget(self.bar)
        root.addWidget(vspace(8))

        split = QSplitter(Qt.Vertical)
        split.setHandleWidth(10)
        split.setChildrenCollapsible(False)

        # 03/04 编号放在卡内：这两块住在 QSplitter 里，编号若提到卡外，
        # 两条抬头各要 34px，620 高的默认窗下日志区只剩一条缝。
        log_card = QWidget()
        log_card.setObjectName("card")
        lv = QVBoxLayout(log_card)
        lv.setContentsMargins(14, 11, 14, 12)
        lv.setSpacing(6)
        lh = QHBoxLayout()
        lh.setSpacing(8)
        lh.addWidget(label("03", "secno"))
        lh.addWidget(label("运行日志", "rowlabel"))
        lh.addStretch(1)
        self.clear_log = QPushButton("清空")
        self.clear_log.setObjectName("link")
        self.clear_log.clicked.connect(lambda: self.log_view.clear())
        lh.addWidget(self.clear_log)
        lv.addLayout(lh)
        self.log_view = QPlainTextEdit()
        self.log_view.setObjectName("flat")
        self.log_view.setReadOnly(True)
        self.log_view.setPlaceholderText("选好目录后点「抽取」。日志会写在这里。")
        lv.addWidget(self.log_view, 1)
        # 96 是「抬头 + 两行日志」的下限：再高，560×560 的最小窗下
        # 两块合计会超过分给分隔条的高度，04 质检的抬头会被整行剪掉。
        log_card.setMinimumHeight(96)
        split.addWidget(log_card)

        table_card = QWidget()
        table_card.setObjectName("card")
        tv = QVBoxLayout(table_card)
        tv.setContentsMargins(14, 11, 14, 12)
        tv.setSpacing(6)
        th = QHBoxLayout()
        th.setSpacing(8)
        th.addWidget(label("04", "secno"))
        th.addWidget(label("质检结果", "rowlabel"))
        self.table_info = label("译完点「质检」", "mono")
        th.addWidget(self.table_info)
        th.addStretch(1)
        th.addWidget(label("双击译文可改，改完自动记为人工覆盖", "faint"))
        tv.addLayout(th)
        self.table_empty = label("还没有结果。", "faint")
        self.table_empty.setContentsMargins(2, 4, 0, 0)
        tv.addWidget(self.table_empty)
        self.table = QTableWidget(0, 5)
        self.table.setHorizontalHeaderLabels(["文件", "位置", "原文", "译文", "状态"])
        self.table.verticalHeader().setVisible(False)
        self.table.setAlternatingRowColors(False)
        self.table.setSelectionBehavior(QTableWidget.SelectRows)
        self.table.setWordWrap(False)
        hh = self.table.horizontalHeader()
        hh.setSectionResizeMode(0, QHeaderView.ResizeToContents)
        hh.setSectionResizeMode(1, QHeaderView.ResizeToContents)
        hh.setSectionResizeMode(2, QHeaderView.Stretch)
        hh.setSectionResizeMode(3, QHeaderView.Stretch)
        hh.setSectionResizeMode(4, QHeaderView.ResizeToContents)
        self.table.itemChanged.connect(self._on_item_changed)
        tv.addWidget(self.table, 1)
        split.addWidget(table_card)
        split.setSizes([180, 320])
        root.addWidget(split, 1)

        self._set_busy(False)

    # ---------------------------------------------------------------- 基础
    def _act(self, text: str, slot, kind: str) -> QPushButton:
        b = QPushButton(text)
        b.setObjectName(kind)
        b.clicked.connect(slot)
        return b

    def _pick_game(self) -> None:
        d = QFileDialog.getExistingDirectory(self, "选择游戏根目录")
        if d:
            self.game_edit.setText(d)
            if not self.work_edit.text().strip():
                self.work_edit.setText(str(Path(d).parent / "_transE" / Path(d).name))

    def _pick_work(self) -> None:
        d = QFileDialog.getExistingDirectory(self, "选择工程目录")
        if d:
            self.work_edit.setText(d)

    def _open_work(self) -> None:
        p = self._work()
        if p:
            webbrowser.open(p.as_uri())

    def _work(self) -> Path | None:
        game = self.game_edit.text().strip()
        if not game:
            return None
        work = self.work_edit.text().strip()
        return Path(work) if work else Path(game).parent / "_transE" / Path(game).name

    def _project(self):
        game = self.game_edit.text().strip()
        work = self._work()
        if not game:
            QMessageBox.information(self, "还没选目录", "先选游戏根目录。")
            return None
        from tools.gametrans.project import Project
        # 界面传的是用户当前选的目录，不能沿用 project.json 里的旧路径
        self.proj = Project(game, work, rebind_root=True)
        return self.proj

    def _log(self, s: str) -> None:
        self.log_view.appendPlainText(s)

    def _set_busy(self, busy: bool) -> None:
        for b in (self.b_extract, self.b_trans, self.b_check, self.b_font,
                  self.b_build, self.b_apply, self.b_restore, self.pick_game):
            b.setEnabled(not busy)
        self.backend.setEnabled(not busy)
        self.src_combo.setEnabled(not busy)
        self.dst_combo.setEnabled(not busy)
        self.bar.setRange(0, 0 if busy else 1)
        self.bar.setValue(0)
        self.bar.setVisible(busy)      # 空闲时不占位，避免一条空槽看着像分隔线

    def _run(self, title: str, fn) -> None:
        if self.worker is not None and self.worker.isRunning():
            self._log("上一道工序还在跑，等它结束。")
            return
        self._log(f"— {title} —")
        self._set_busy(True)
        self.worker = GameWorker(fn, self)
        self.worker.log.connect(self._log)
        self.worker.done.connect(lambda r: self._finish(title, r))
        self.worker.fail.connect(lambda e: self._fail(title, e))
        # 工序在 GameWorker 子线程里调 project._log → sink(msg)；sink 必须走
        # worker.log.emit 经 Qt 队列投递回 GUI 线程，绝不能直接绑 _log 这个
        # 会操作 QPlainTextEdit 的绑定方法（跨线程碰控件是未定义行为）。
        if self.proj is not None:
            self.proj.sink = self.worker.log.emit
        self.worker.start()

    def _finish(self, title: str, result) -> None:
        self._set_busy(False)
        if isinstance(result, dict):
            if "units" in result:
                self._log(f"共抽出 {result['units']} 条文本单元。")
            if "translated" in result:
                self._log(f"共 {result['translated']} 条有译文，下一步点「质检」。")
            if "zip" in result:
                self._log(f"补丁包：{result['zip']}")
            if "applied" in result:
                self._log(f"写入 {result['applied']} 个文件，跳过 {result['skipped']} 个。")
            if "restored" in result:
                self._log(f"已还原 {result['restored']} 个文件。")
            if "gate_ok" in result:
                self._fill_table()
                self._log(f"结论：{'可以打包' if result['gate_ok'] else '存在拒绝项，先改译文'}"
                          f"（通过 {result['ok']} / 复核 {result['review']} / 拒绝 {result['reject']}"
                          f" / 缺译 {result.get('missing', 0)}）")
            if "fonts" in result and isinstance(result["fonts"], dict):
                fr = result["fonts"]
                self._log("字体：" + fr.get("verdict", "未检查"))
                self._offer_font_fix(fr)
            if "fonts_verdict" in result:
                self._log("字体：" + result["fonts_verdict"])
                self._offer_font_fix(result)
        self._log(f"{title} 完成。")

    def _offer_font_fix(self, result: dict) -> None:
        bad = [f for f in result.get("fonts", []) if f.get("missing")]
        for f in bad:
            self._log(f"  缺字 {f['missing']}：{Path(f['path']).name} → {f['missing_sample']}")
        if not bad or self.proj is None:
            return
        # 无头/自动测试环境不能弹模态框，否则事件循环被卡住
        from PySide6.QtGui import QGuiApplication
        if QGuiApplication.platformName() == "offscreen":
            return
        box = QMessageBox(self)
        box.setWindowTitle("字体缺字")
        box.setText("有字体显示不了译文里的字。怎么修？")
        box.setInformativeText("补 CSS：只对网页引擎有效，改动最小。\n"
                               "替换字体：用系统中文字体子集覆盖，通用但会改变字形风格。")
        css_btn = box.addButton("补 CSS 回退", QMessageBox.AcceptRole)
        rep_btn = box.addButton("替换字体", QMessageBox.ActionRole)
        box.addButton("稍后", QMessageBox.RejectRole)
        box.exec()
        if box.clickedButton() is css_btn:
            self._run_font_fix("css")
        elif box.clickedButton() is rep_btn:
            self._run_font_fix("replace")

    def _run_font_fix(self, mode: str) -> None:
        p = self.proj

        def job():
            from tools.gametrans.fonts import fix_css, replace_font, scan, used_chars
            texts = [r["dst"] for r in p.translations().values()]
            chars = used_chars(texts)
            if mode == "css":
                return {"css": fix_css(p.root)}
            done = 0
            for f in scan(p.root):
                if not f.codepoints or not f.missing(chars):
                    continue
                msg = replace_font(f, chars)
                p._log(msg)
                done += 1
            return {"replaced": done}
        self._run("字体修复", job)

    def _fail(self, title: str, msg: str) -> None:
        self._set_busy(False)
        self._log(f"{title} 失败：{msg}")

    # ---------------------------------------------------------------- 工序
    def on_extract(self) -> None:
        p = self._project()
        if not p:
            return
        self.engine_chip.setText("工程 · " + p.work.name)

        def job():
            units = p.extract()
            return {"units": len(units)}
        self._run("抽取", job)

    def on_translate(self) -> None:
        p = self._project()
        if not p:
            return
        backend = self.backend.currentData()
        src = self.src_combo.currentData() or "en"
        dst = self.dst_combo.currentData() or "zh"

        def job():
            from tools.gametrans.translator import build
            cfg = self._settings()
            if backend == "local" and not (cfg.get("local_model") or "").strip():
                # settings.json 里没设活动模型时，build() 会拿着空 id 报
                # "模型 '' 未登记"——页面上看不出该去哪设，直接挑最好的已装模型。
                from app.models import installed_nmt
                have = [s.id for s in installed_nmt()]
                for pref in ("hymt3-7b-q4", "hymt3-1.8b-q4"):
                    if pref in have:
                        cfg["local_model"] = pref
                        break
                else:
                    if have:
                        cfg["local_model"] = have[0]
                p.sink(f"使用本地模型：{cfg.get('local_model') or '（无可用模型）'}")
            tr = build(backend, cfg, None)
            recs = p.translate(tr, dst, src)
            return {"translated": len(recs)}
        self._run(f"翻译（{src}→{dst} · {backend}）", job)

    def on_validate(self) -> None:
        p = self._project()
        if not p:
            return

        def job():
            return p.validate()
        self._run("质检", job)

    def on_fonts(self) -> None:
        p = self._project()
        if not p:
            return

        def job():
            from tools.gametrans.fonts import analyze, report_md
            recs = p.translations()
            res = analyze(p.root, [r["dst"] for r in recs.values()])
            (p.work / "font-report.md").write_text(report_md(res), encoding="utf-8")
            return {"fonts_verdict": res["verdict"], "fonts": res["fonts"],
                    "chars": res["chars"]}
        self._run("字体检查", job)

    def on_build(self) -> None:
        p = self._project()
        if not p:
            return

        def job():
            zip_path = p.build()
            return {"zip": str(zip_path)}
        self._run("打包", job)

    def on_apply(self) -> None:
        p = self._project()
        if not p:
            return
        zips = sorted(p.work.glob("patch-*.zip"))
        if not zips:
            QMessageBox.information(self, "没有补丁", "先点「打包」生成补丁包。")
            return
        latest = max(zips, key=lambda x: x.stat().st_mtime)
        if QMessageBox.question(
                self, "写回游戏目录",
                f"将把 {latest.name} 写回：\n{p.root}\n\n"
                "只覆盖哈希一致的文件，原文件会备份到工程目录。继续？"
        ) != QMessageBox.Yes:
            return

        def job():
            written, skipped = p.apply(latest)
            return {"applied": written, "skipped": skipped}
        self._run("回写", job)

    def on_restore(self) -> None:
        p = self._project()
        if not p:
            return
        if QMessageBox.question(self, "还原", "用备份覆盖回游戏文件？") != QMessageBox.Yes:
            return

        def job():
            return {"restored": p.restore()}
        self._run("还原", job)

    # ---------------------------------------------------------------- 表格
    def _fill_table(self) -> None:
        if self.proj is None:
            return
        recs = list(self.proj.translations().values())
        sev_rank = {"reject": 0, "review": 1, "ok": 2}
        recs.sort(key=lambda r: (sev_rank.get(r.get("severity"), 3), r["file"]))
        shown = recs[:2000]
        self._rows = shown
        self._loading = True
        # 2000 行 × 5 列逐格 setItem 会触发大量重绘，先把更新挂起
        self.table.setUpdatesEnabled(False)
        self.table.setRowCount(0)
        self.table.setRowCount(len(shown))
        for i, r in enumerate(shown):
            self._set(i, 0, r["file"], INK_DIM)
            self._set(i, 1, r["path"], INK_FAINT)
            self._set(i, 2, r["src"], INK)
            self._set(i, 3, r["dst"], INK)
            sev = r.get("severity", "ok")
            self._set(i, 4, SEV_TEXT.get(sev, sev),
                      ACCENT_HI if sev == "reject" else (INK_DIM if sev == "review" else INK_FAINT))
            tip = "；".join(r.get("issues") or []) or "无问题"
            for c in range(4):
                self.table.item(i, c).setToolTip(tip)
            if sev != "ok":
                self.table.item(i, 4).setToolTip(tip)
        self._loading = False
        self.table.setUpdatesEnabled(True)
        self.table_empty.setVisible(self.table.rowCount() == 0)
        self.table_info.setText(f"{len(recs)} 条" + ("（显示前 2000）" if len(recs) > 2000 else ""))

    def _set(self, row: int, col: int, text: str, color: str) -> None:
        it = QTableWidgetItem(text)
        it.setForeground(QColor(color))
        it.setFlags(it.flags() & ~Qt.ItemIsEditable if col != 3 else it.flags())
        self.table.setItem(row, col, it)

    def _on_item_changed(self, item: QTableWidgetItem) -> None:
        """双击改译文 → 立刻写进 overrides.json，下次质检与打包直接生效。"""
        if self._loading or item.column() != 3 or self.proj is None:
            return
        row = item.row()
        if row >= len(self._rows):
            return
        rec = self._rows[row]
        dst = item.text().strip()
        if not dst or dst == rec["dst"]:
            return
        ov_path = self.proj.work / "overrides.json"
        data = {}
        if ov_path.exists():
            try:
                data = json.loads(ov_path.read_text(encoding="utf-8"))
            except json.JSONDecodeError:
                data = {}
        data[rec["uid"]] = {"dst": dst}
        ov_path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        # 覆盖只是换译文、不豁免规则：就地重判，改得不对要立刻看见 reject
        sev, issues = self.proj.gate(rec["uid"], dst)
        rec["dst"], rec["engine"] = dst, "manual"
        rec["severity"], rec["issues"] = sev, issues
        self._loading = True
        self._set(row, 4, SEV_TEXT.get(sev, sev),
                  ACCENT_HI if sev == "reject" else (INK_DIM if sev == "review" else INK_FAINT))
        self.table.item(row, 4).setToolTip("；".join(issues) or "无问题")
        self._loading = False
        self._log(f"人工覆盖：{rec['file']} · {rec['path']}")
        if issues:
            self._log(f"  仍需处理（{SEV_TEXT.get(sev, sev)}）：{'；'.join(issues)}")

    # ---------------------------------------------------------------- 配置
    @staticmethod
    def _settings() -> dict:
        p = ROOT / "settings.json"
        if p.exists():
            try:
                return json.loads(p.read_text(encoding="utf-8"))
            except json.JSONDecodeError:
                return {}
        return {}
