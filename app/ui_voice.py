"""语音页：本地语音识别 + 中英日俄互译 + 可选键盘输出。

版式沿用「实时翻译」页的骨架：抬头（标题 + 状态胶囊）、发丝线、
可滚动设置区、底部状态行。设置项按「听什么 → 识别 → 翻译 → 怎么用」
的顺序排，和实际链路一致，出问题时能顺着同一顺序排查。
"""
from __future__ import annotations

import os

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QCheckBox, QComboBox, QFrame, QHBoxLayout, QPushButton, QScrollArea,
    QVBoxLayout, QWidget,
)

from . import win32
from . import typer
from .asr import cuda_devices
from .audio import list_input_devices, list_output_devices, loopback_available, mic_block_reason
from .models import asr_specs, by_id, for_pair, installed_spk
from .subtitle import SubtitleBar
from .ui_kit import (INK, ComboBox, Notice, Section, StatusPill, eyebrow,
                     hairline, label, vspace)
from .voice import DIRECTIONS, LANG_NAMES, VoiceService, pair_label

_DIRECTIONS = [(f"{LANG_NAMES[a]} → {LANG_NAMES[b]}", key)
               for key, (a, b) in DIRECTIONS.items() if key != "auto"]
_DIRECTIONS.append(("自动判断（中↔英，其他→中）", "auto"))
_SENS = [("灵敏（安静环境）", "high"), ("普通", "normal"), ("抗噪（风扇/键盘声）", "low")]
_SOURCES = [("麦克风（我说的话）", "mic"), ("系统声音（队友说的话）", "loop"),
            ("两者同时", "both")]


class VoicePage(QWidget):
    def __init__(self, cfg: dict, save, service_provider, engine_provider,
                 on_need_models, parent=None):
        super().__init__(parent)
        self.cfg = cfg
        self._save = save
        self._on_need_models = on_need_models
        self.svc = VoiceService(cfg, engine_provider, service_provider, self)
        self.subtitle = SubtitleBar()
        self._windows: list[win32.WindowInfo] = []

        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)

        body = QWidget()
        body.setObjectName("page")
        lay = QVBoxLayout(body)
        lay.setContentsMargins(22, 18, 22, 8)
        lay.setSpacing(0)

        # —— 抬头 ——
        lay.addWidget(eyebrow("声音翻译", "VOICE"))
        lay.addWidget(vspace(4))
        head = QHBoxLayout()
        head.setSpacing(10)
        titles = QVBoxLayout()
        titles.setSpacing(3)
        titles.addWidget(label("声音翻译", "display"))
        sub = label("本地识别 · 本地翻译 · 可直接打进聊天框", "faint")
        titles.addWidget(sub)
        head.addLayout(titles, 1)
        self.pill = StatusPill("待机")
        head.addWidget(self.pill, 0, Qt.AlignTop)
        lay.addLayout(head)
        lay.addWidget(vspace(12))
        lay.addWidget(hairline())
        lay.addWidget(vspace(14))

        # —— 动作条：开始/停止 + 快捷键提示 ——
        bar = QHBoxLayout()
        bar.setSpacing(8)
        self.go = QPushButton("开始收听")
        self.go.setObjectName("primary")
        self.go.setMinimumWidth(112)
        bar.addWidget(self.go)
        self.info = label("Ctrl+Alt+Space 开始/停止 · Ctrl+Alt+S 字幕", "mono")
        bar.addWidget(self.info, 1)
        lay.addLayout(bar)
        lay.addWidget(vspace(8))
        # 提示就在动作条下面：模型缺失、热键被占这类事，用户一眼能看到。
        # 用中性提示块，不铺红字——「权限没开」不是错误，是下一步该做什么。
        self.hint = Notice("", "")
        self.hint.hide()
        lay.addWidget(self.hint)
        lay.addWidget(vspace(10))

        # —— 最近一条 ——
        # 放在最上面：一边说一边就能看到识别和译文，不用往下滚
        lay.addWidget(vspace(16))
        s1 = Section("01", "最近一条", "LAST")
        self.who_label = label("", "statkey")
        self.who_label.hide()
        s1.add(self.who_label)
        self.src_label = label("还没听到内容。开始收听或播放声音后，这里显示原文与译文。", "meta")
        self.src_label.setWordWrap(True)
        self.src_label.setTextInteractionFlags(Qt.TextSelectableByMouse)
        s1.add(self.src_label)
        self.tgt_label = label("", "rowtitle")
        self.tgt_label.setWordWrap(True)
        self.tgt_label.setTextInteractionFlags(Qt.TextSelectableByMouse)
        self.tgt_label.hide()
        s1.add(self.tgt_label)
        self.stat_label = label("", "mono")
        self.stat_label.setWordWrap(True)
        self.stat_label.hide()
        s1.add(self.stat_label)
        self.side_label = label("", "faint")
        self.side_label.setWordWrap(True)
        self.side_label.hide()
        s1.add(self.side_label)
        lay.addWidget(s1)
        lay.addWidget(vspace(18))

        # —— 02 识别：翻什么、怎么切句、用哪个模型 ——
        s2 = Section("02", "识别", "ASR")
        r0 = QHBoxLayout()
        r0.setSpacing(10)
        c1 = QVBoxLayout()
        c1.setSpacing(6)
        c1.addWidget(label("翻译方向", "rowlabel"))
        self.dir_combo = ComboBox()
        for text, val in _DIRECTIONS:
            self.dir_combo.addItem(text, val)
        idx = self.dir_combo.findData(cfg.get("voice_direction", "zh2en"))
        self.dir_combo.setCurrentIndex(max(0, idx))
        self.dir_combo.setToolTip(
            "支持中文 / 英文 / 日语 / 俄语 任意两两互译。箭头是麦克风（我）的方向，"
            "系统声音（队友）按反方向翻；自动判断：中文→英文，其他→中文。")
        c1.addWidget(self.dir_combo)
        c2 = QVBoxLayout()
        c2.setSpacing(6)
        c2.addWidget(label("断句灵敏度", "rowlabel"))
        self.sens_combo = ComboBox()
        for text, val in _SENS:
            self.sens_combo.addItem(text, val)
        idx = self.sens_combo.findData(cfg.get("voice_sensitivity", "normal"))
        self.sens_combo.setCurrentIndex(max(0, idx))
        c2.addWidget(self.sens_combo)
        r0.addLayout(c1, 1)
        r0.addLayout(c2, 1)
        s2.add_layout(r0)
        s2.gap(10)

        r1 = QHBoxLayout()
        r1.setSpacing(10)
        c1 = QVBoxLayout()
        c1.setSpacing(6)
        c1.addWidget(label("识别模型", "rowlabel"))
        self.asr_combo = ComboBox()
        for spec in asr_specs():
            mark = "" if spec.installed else "（未下载）"
            self.asr_combo.addItem(f"{spec.name.replace(' · 语音识别', '')}{mark}", spec.id)
        idx = self.asr_combo.findData(cfg.get("voice_asr_model", "nemotron-3.5-streaming-0.6b"))
        self.asr_combo.setCurrentIndex(max(0, idx))
        self.asr_combo.setToolTip(
            "流式模型（Nemotron 3.5）边说边出灰字预览、静音收句后出译文，"
            "支持中英日俄与自动语种；Qwen3-ASR 是整句高精度识别（中英日俄都准，"
            "没有灰字预览）；Whisper 是整句识别，说完才出结果。")
        c1.addWidget(self.asr_combo)
        c2 = QVBoxLayout()
        c2.setSpacing(6)
        c2.addWidget(label("运行设备", "rowlabel"))
        self.dev_combo = ComboBox()
        self.dev_combo.addItem("CPU · int8", "cpu")
        if cuda_devices() > 0:
            self.dev_combo.addItem("显卡 · CUDA", "cuda")
        idx = self.dev_combo.findData(cfg.get("voice_device", "cpu"))
        self.dev_combo.setCurrentIndex(max(0, idx))
        c2.addWidget(self.dev_combo)
        r1.addLayout(c1, 2)
        r1.addLayout(c2, 1)
        s2.add_layout(r1)
        self._sync_asr_device()
        lay.addWidget(s2)
        lay.addWidget(vspace(18))

        # —— 03 音源：听谁、用哪个设备 ——
        # 音源决定「听谁」：麦克风是我，系统回环是队友（游戏把语音混在输出里）。
        s3 = Section("03", "音源", "INPUT")
        s3.add(label("音源", "rowlabel"))
        s3.gap(6)
        self.src_combo = ComboBox()
        for text, val in _SOURCES:
            if val != "mic" and not loopback_available():
                continue
            self.src_combo.addItem(text, val)
        idx = self.src_combo.findData(cfg.get("voice_source", "mic"))
        self.src_combo.setCurrentIndex(max(0, idx))
        self.src_combo.setToolTip(
            "麦克风＝我说的；系统声音＝电脑正在放的（队友语音和音效都在里面）。"
            "戴耳机，别让队友的声音再从麦克风进一遍。")
        if not loopback_available():
            self.src_combo.setToolTip("缺少 soundcard，听不了系统声音；装依赖后可用")
        s3.add(self.src_combo)

        s3.gap(10)
        s3.add(label("麦克风", "rowlabel"))
        s3.gap(6)
        rm = QHBoxLayout()
        rm.setSpacing(8)
        self.mic_combo = ComboBox()
        rm.addWidget(self.mic_combo, 1)
        self.mic_refresh = QPushButton("刷新")
        self.mic_refresh.setObjectName("ghost")
        self.mic_refresh.setFixedWidth(58)
        rm.addWidget(self.mic_refresh)
        s3.add_layout(rm)
        self._load_mics()

        s3.gap(10)
        s3.add(label("系统声音（回环录制）", "rowlabel"))
        s3.gap(6)
        rl = QHBoxLayout()
        rl.setSpacing(8)
        self.loop_combo = ComboBox()
        rl.addWidget(self.loop_combo, 1)
        self.loop_refresh = QPushButton("刷新")
        self.loop_refresh.setObjectName("ghost")
        self.loop_refresh.setFixedWidth(58)
        rl.addWidget(self.loop_refresh)
        s3.add_layout(rl)
        self._load_speakers()

        s3.gap(11)
        self.ptt_check = QCheckBox("按住 F8 说话（不按就不收音）")
        self.ptt_check.setChecked(bool(cfg.get("voice_ptt")))
        self.ptt_check.setToolTip("只作用于麦克风；系统声音一直听着")
        s3.add(self.ptt_check)
        lay.addWidget(s3)
        lay.addWidget(vspace(18))

        # —— 04 对话人：谁在说、只翻谁 ——
        s4 = Section("04", "对话人", "SPEAKER")
        self.spk_reset = QPushButton("重新识别")
        self.spk_reset.setObjectName("link")
        s4.head.addWidget(self.spk_reset)
        self.spk_box = QHBoxLayout()
        self.spk_box.setSpacing(6)
        self.spk_box.setContentsMargins(0, 0, 0, 0)
        s4.add_layout(self.spk_box)
        self.spk_hint = label("还没听到队友说话。听到后这里会列出说话人。", "faint")
        self.spk_hint.setWordWrap(True)
        self.spk_hint.setMinimumHeight(18)
        s4.add(self.spk_hint)
        s4.gap(8)
        self.focus_check = QCheckBox("只翻译锁定的对话人（其他人只提示，不翻译）")
        self.focus_check.setChecked(bool(cfg.get("voice_only_focus")))
        self.focus_check.setToolTip("点上方某个说话人即可锁定；再点一次取消锁定")
        s4.add(self.focus_check)
        lay.addWidget(s4)
        lay.addWidget(vspace(18))

        # —— 05 键盘输出：把译文打进别人的输入框 ——
        s5 = Section("05", "键盘输出", "TYPE")
        self.type_check = QCheckBox("把译文直接打进目标窗口（例如游戏聊天框）")
        self.type_check.setChecked(bool(cfg.get("voice_type_out")))
        self.type_check.setToolTip("只输出麦克风那一路：队友的话不会被替他说进聊天框")
        s5.add(self.type_check)

        s5.gap(9)
        rt = QHBoxLayout()
        rt.setSpacing(8)
        self.win_combo = ComboBox()
        rt.addWidget(self.win_combo, 1)
        self.win_refresh = QPushButton("刷新")
        self.win_refresh.setObjectName("ghost")
        self.win_refresh.setFixedWidth(58)
        rt.addWidget(self.win_refresh)
        s5.add_layout(rt)
        self.refresh_windows()

        s5.gap(8)
        rm2 = QHBoxLayout()
        rm2.setSpacing(10)
        self.mode_combo = ComboBox()
        self.mode_combo.addItem("模拟键入（兼容性好）", "type")
        self.mode_combo.addItem("剪贴板粘贴（快，部分游戏禁用）", "paste")
        idx = self.mode_combo.findData(cfg.get("voice_type_mode", "type"))
        self.mode_combo.setCurrentIndex(max(0, idx))
        rm2.addWidget(self.mode_combo, 1)
        self.speed_combo = ComboBox()
        self.speed_combo.addItem("稳妥", "stable")
        self.speed_combo.addItem("快速", "fast")
        idx = self.speed_combo.findData(cfg.get("voice_type_speed", "stable"))
        self.speed_combo.setCurrentIndex(max(0, idx))
        rm2.addWidget(self.speed_combo, 1)
        s5.add_layout(rm2)

        s5.gap(9)
        self.enter_check = QCheckBox("输出后按回车发送")
        self.enter_check.setChecked(bool(cfg.get("voice_type_enter", True)))
        s5.add(self.enter_check)
        s5.gap(6)
        note = label(
            "打字时会把目标窗口切到前台，打完不切回。游戏收不到就改「无边框窗口」，"
            "或换另一种输出方式。", "faint")
        note.setWordWrap(True)
        s5.add(note)
        lay.addWidget(s5)
        lay.addWidget(vspace(18))

        # —— 06 字幕：一行开关，裸放 ——
        s6 = Section("06", "字幕", "SUBTITLE", card=False)
        self.sub_check = QCheckBox("显示浮动字幕条（置顶、且不会被屏幕翻译再次识别）")
        self.sub_check.setChecked(bool(cfg.get("voice_subtitle", True)))
        s6.add(self.sub_check)
        lay.addWidget(s6)

        lay.addWidget(vspace(16))

        lay.addStretch(1)

        # 下拉框的最小宽度默认按最长条目算，「抗噪（风扇/键盘声）」这种条目
        # 会把两列并排的一行顶出 560 宽的最小窗。定 6 字宽即可，条目全称
        # 在下拉浮层里照常读。
        # body 还没挂到 self 上（要到 setWidget 才认父），得从 body 找
        for cb in body.findChildren(QComboBox):
            cb.setSizeAdjustPolicy(
                QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
            cb.setMinimumContentsLength(6)

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.NoFrame)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        scroll.setWidget(body)
        outer.addWidget(scroll, 1)

        self._connect()
        self._sync_engine_hint()
        self._render_speakers(self.svc.speaker_state())

    # ---------------- 设备 / 窗口列表 ----------------
    def _load_mics(self) -> None:
        self.mic_combo.clear()
        self.mic_combo.addItem("系统默认", "")
        saved = self.cfg.get("voice_mic", "")
        for i, name in list_input_devices():
            self.mic_combo.addItem(name, str(i))
        idx = self.mic_combo.findData(str(saved) if saved not in (None, "") else "")
        self.mic_combo.setCurrentIndex(max(0, idx))
        if self.mic_combo.count() == 1:
            self.mic_combo.setToolTip("没有找到可用的麦克风：检查系统隐私设置里的「麦克风」权限")

    def _load_speakers(self) -> None:
        self.loop_combo.clear()
        self.loop_combo.addItem("当前默认播放设备", "")
        saved = self.cfg.get("voice_loop_device", "")
        names = list_output_devices()
        for name in names:
            self.loop_combo.addItem(name, name)
        idx = self.loop_combo.findData(saved) if saved else 0
        self.loop_combo.setCurrentIndex(max(0, idx))
        if not names:
            self.loop_combo.setToolTip("没有找到播放设备，或缺少 soundcard 依赖")

    def _sync_source(self) -> None:
        """按音源开关启用对应的设备行，避免用户以为某个设置没生效。"""
        src = self.src_combo.currentData() or "mic"
        use_mic = src in ("mic", "both")
        use_loop = src in ("loop", "both")
        self.mic_combo.setEnabled(use_mic)
        self.mic_refresh.setEnabled(use_mic)
        self.ptt_check.setEnabled(use_mic)
        self.loop_combo.setEnabled(use_loop)
        self.loop_refresh.setEnabled(use_loop)
        self.spk_reset.setEnabled(use_loop)
        self.focus_check.setEnabled(use_loop)
        for i in range(self.spk_box.count()):
            w = self.spk_box.itemAt(i).widget()
            if w is not None:
                w.setEnabled(use_loop)

    def _render_speakers(self, items: list[dict]) -> None:
        """把说话人列表画成一排可点的按钮：点一下锁定，再点取消。"""
        while self.spk_box.count():
            it = self.spk_box.takeAt(0)
            w = it.widget()
            if w is not None:
                w.deleteLater()
        if not items:
            self.spk_hint.setText(
                "还没听到队友说话。听到后这里会列出说话人。" if self.src_combo.currentData() != "mic"
                else "当前只收麦克风。把音源改成「系统声音」或「两者同时」才能分辨队友。")
            self._sync_source()
            return
        for it in items:
            on = bool(it.get("locked"))
            btn = QPushButton(f"{'●' if on else '○'} {it['label']} · {it['count']} 句")
            btn.setObjectName("small")
            btn.setCheckable(True)
            btn.setChecked(on)
            if on:
                # 锁定态用亮字 + 亮边，朱砂留给主按钮
                btn.setStyleSheet(
                    f"QPushButton {{ color:{INK}; border:1px solid #4A5464; }}")
                btn.setToolTip("再点一次取消锁定")
            btn.clicked.connect(lambda _=False, i=it["idx"]: self._lock_speaker(i))
            self.spk_box.addWidget(btn)
        self.spk_box.addStretch(1)
        self.spk_hint.setText(
            ("已锁定一个对话人：只有他/她的话会被翻译。" if any(i.get("locked") for i in items)
             else "点一下某个说话人，把他设为对话人。")
            + ("" if installed_spk() else "  （未安装声纹模型，暂时分不出人）"))
        self._sync_source()

    def _lock_speaker(self, idx: int) -> None:
        cur = int(self.cfg.get("voice_focus", -1) or -1)
        self.svc.set_focus(-1 if cur == idx else idx)
        self._save(self.cfg)
        self._render_speakers(self.svc.speaker_state())

    def refresh_windows(self) -> None:
        self._windows = win32.list_windows(exclude_pid=os.getpid())
        self.win_combo.clear()
        self.win_combo.addItem("当前前台窗口（不切换）", "")
        for w in self._windows:
            self.win_combo.addItem(w.label, str(w.hwnd))
        saved = str(self.cfg.get("voice_type_window") or "")
        idx = self.win_combo.findData(saved)
        self.win_combo.setCurrentIndex(max(0, idx))

    # ---------------- 交互 ----------------
    def _connect(self) -> None:
        self.go.clicked.connect(self.toggle)
        self.mic_refresh.clicked.connect(self._load_mics)
        self.loop_refresh.clicked.connect(self._load_speakers)
        self.win_refresh.clicked.connect(self.refresh_windows)
        self.spk_reset.clicked.connect(self._reset_speakers)
        self.src_combo.currentIndexChanged.connect(self._on_config)
        self.dir_combo.currentIndexChanged.connect(self._on_config)
        self.sens_combo.currentIndexChanged.connect(self._on_config)
        self.asr_combo.currentIndexChanged.connect(self._on_config)
        self.dev_combo.currentIndexChanged.connect(self._on_config)
        self.mic_combo.currentIndexChanged.connect(self._on_config)
        self.loop_combo.currentIndexChanged.connect(self._on_config)
        self.mode_combo.currentIndexChanged.connect(self._on_config)
        self.speed_combo.currentIndexChanged.connect(self._on_config)
        self.win_combo.currentIndexChanged.connect(self._on_config)
        for chk in (self.ptt_check, self.type_check, self.enter_check,
                    self.sub_check, self.focus_check):
            chk.toggled.connect(self._on_config)

        self.svc.state.connect(self._on_state)
        self.svc.asr_loading.connect(lambda n: self._set_hint(f"正在加载 {n}…", "meta"))
        self.svc.asr_ready.connect(self._on_asr_ready)
        self.svc.result.connect(self._on_result)
        self.svc.partial.connect(self._on_partial)
        self.svc.heard.connect(self._on_heard)
        self.svc.speakers.connect(self._render_speakers)
        self.svc.notice.connect(lambda t: self._set_hint(t, "meta") if t else None)
        self.svc.error.connect(lambda m: self._set_hint(m, "warn"))
        self.svc.level.connect(self._on_level)

    def _reset_speakers(self) -> None:
        self.svc.reset_speakers()
        self.cfg["voice_focus"] = -1
        self._save(self.cfg)
        self._render_speakers([])

    def _on_config(self) -> None:
        self.cfg["voice_direction"] = self.dir_combo.currentData()
        self.cfg["voice_sensitivity"] = self.sens_combo.currentData()
        self.cfg["voice_asr_model"] = self.asr_combo.currentData()
        self.cfg["voice_device"] = self.dev_combo.currentData()
        self.cfg["voice_mic"] = self.mic_combo.currentData() or ""
        self.cfg["voice_source"] = self.src_combo.currentData() or "mic"
        self.cfg["voice_loop_device"] = self.loop_combo.currentData() or ""
        self.cfg["voice_ptt"] = self.ptt_check.isChecked()
        self.cfg["voice_only_focus"] = self.focus_check.isChecked()
        self.cfg["voice_type_out"] = self.type_check.isChecked()
        self.cfg["voice_type_mode"] = self.mode_combo.currentData()
        self.cfg["voice_type_speed"] = self.speed_combo.currentData()
        self.cfg["voice_type_enter"] = self.enter_check.isChecked()
        self.cfg["voice_type_window"] = self.win_combo.currentData() or ""
        # 连进程号一起记：HWND 会被系统回收，交付前要核对句柄还是不是
        # 当初选的那个窗口（见 typer.deliver 的 expect_pid）。
        try:
            self.cfg["voice_type_window_pid"] = (
                typer.window_pid(int(self.cfg["voice_type_window"]))
                if self.cfg["voice_type_window"] else "")
        except (TypeError, ValueError):
            self.cfg["voice_type_window_pid"] = ""
        self.cfg["voice_subtitle"] = self.sub_check.isChecked()
        self._save(self.cfg)
        if not self.sub_check.isChecked():
            self.subtitle.clear()
        self._sync_source()
        self._sync_asr_device()
        self._sync_engine_hint()

    def _sync_asr_device(self) -> None:
        """sherpa 模型固定走 CPU：禁掉「运行设备」，并显示成 CPU，免得用户以为选了显卡没生效。"""
        spec = by_id(self.asr_combo.currentData() or "")
        runtime = getattr(spec, "runtime", "")
        stream = runtime == "sherpa_stream"
        cpu_only = runtime in ("sherpa_stream", "sherpa_qwen3")
        if cpu_only:
            if not hasattr(self, "_dev_before_stream"):
                self._dev_before_stream = self.dev_combo.currentIndex()
            cpu = self.dev_combo.findData("cpu")
            if cpu >= 0 and self.dev_combo.currentIndex() != cpu:
                self.dev_combo.setCurrentIndex(cpu)
        elif hasattr(self, "_dev_before_stream"):
            prev, self._dev_before_stream = self._dev_before_stream, None
            if 0 <= prev < self.dev_combo.count():
                self.dev_combo.setCurrentIndex(prev)
        self.dev_combo.setEnabled(not cpu_only)
        if stream:
            tip = "流式模型走 CPU（int8 即可实时），把显卡留给 Hy-MT3 翻译"
        elif runtime == "sherpa_qwen3":
            tip = "Qwen3-ASR 走 CPU（离线整句识别，无灰字预览），把显卡留给 Hy-MT3 翻译"
        else:
            tip = ""
        self.dev_combo.setToolTip(tip)

    def _sync_engine_hint(self) -> None:
        source = self.src_combo.currentData() or "mic"
        # 隐私设置禁了麦克风时，别让用户点了「开始收听」才发现，先在页面上说清楚。
        # 只听系统声音时不受这条限制。
        denied = mic_block_reason() if source in ("mic", "both") else ""
        if denied:
            self._set_hint(denied, "warn")
            return
        src, tgt = DIRECTIONS.get(self.dir_combo.currentData() or "", ("", ""))
        if not src:
            return
        pairs = [(src, tgt)]
        if source in ("loop", "both"):
            pairs.append((tgt, src))     # 队友说的是反方向
        for s, t in pairs:
            avail = [m for m in for_pair(s, t) if m.installed and not m.builtin]
            if not avail:
                if {s, t} == {"zh", "en"}:
                    how = "到「模型」页下载对应 OPUS-MT，或用 NLLB / Hy-MT3。"
                else:
                    how = "到「模型」页下载 Hy-MT3（102 语种，推荐）或 NLLB（200 语向）。"
                self._set_hint(f"还没有 {pair_label(s, t)} 的本地翻译模型：{how}", "warn")
                return
        if self.hint.text().startswith("还没有"):
            self._set_hint("", "meta")
        # 中→英只有 NLLB / Hy-MT3 时能跑，但单句延迟是 0.3–1 s；
        # OPUS-MT 中→英 只有 123 MB、60 ms，值得单独提示一次。
        if src == "zh" and tgt == "en":
            avail = [m for m in for_pair(src, tgt) if m.installed and not m.builtin]
            if not any(m.id == "opus-mt-zh-en-int8" for m in avail):
                self._set_hint(
                    "当前中→英走多语大模型（每句 0.3–1 s）。想要更跟手，"
                    "到「模型」页加下 OPUS-MT 中→英 int8（123 MB）。", "meta")

    def _set_hint(self, text: str, kind: str = "warn") -> None:
        """提示只有一种形态：中性提示块，一句现象 + 一句下一步。

        长句子按第一个句号拆成标题与正文，别让一整段粗体压在页面上。
        kind 仍收 warn/meta 两种旧值，避免各处调用一起改。
        """
        if not text:
            self.hint.setVisible(False)
            return
        head, sep, tail = text.partition("。")
        if sep and tail.strip():
            self.hint.set_title(head + "。")
            self.hint.set_text(tail.strip())
        else:
            self.hint.set_title(text)
            self.hint.set_text("")
        self.hint.setVisible(True)

    def show_notice(self, text: str, kind: str = "warn") -> None:
        """给主窗口用的提示入口（热键注册失败等跨页通知）。"""
        self._set_hint(text, kind)

    # ---------------- 服务回调 ----------------
    def _on_state(self, state: str) -> None:
        if state == "loading":
            self.pill.set_state("run", "加载模型")
            self.go.setText("停止收听")
        elif state == "listening":
            self.pill.set_state("run", "收听中")
            self.go.setText("停止收听")
            if self.sub_check.isChecked():
                self.subtitle.set_listening(True)
        elif state == "working":
            self.pill.set_state("run", "识别中")
        elif state == "idle":
            self.pill.set_state("idle", "待机")
            self.go.setText("开始收听")
            self.subtitle.set_listening(False)
            self.subtitle.clear_partial()
            if not self.sub_check.isChecked():
                self.subtitle.clear()

    def _on_asr_ready(self, name: str, ms: float) -> None:
        tail = f"  {ms/1000:.1f}s" if ms > 200 else ""
        self._set_hint(f"识别模型就绪  {name}{tail}", "meta")

    def _on_partial(self, src: str, speaker: str) -> None:
        """流式预览：原文先上屏（弱化显示），译文等收句定稿后由 _on_result 补。"""
        if not src:
            return
        self.who_label.setText(speaker)
        self.who_label.setVisible(bool(speaker))
        self.src_label.setText(src)
        self.tgt_label.hide()
        self.stat_label.hide()
        if self.sub_check.isChecked():
            note = f"{speaker}  ·  识别中…" if speaker else "识别中…"
            self.subtitle.set_partial(src, note)

    def _on_result(self, src: str, tgt: str, info: str, speaker: str) -> None:
        self.who_label.setText(speaker)
        self.who_label.setVisible(bool(speaker))
        self.src_label.setText(src)
        self.tgt_label.setText(tgt)
        self.tgt_label.setVisible(bool(tgt))
        self.stat_label.setText(info)
        self.stat_label.setVisible(bool(info))
        self.side_label.setText("")
        self.side_label.hide()
        if self.sub_check.isChecked():
            self.subtitle.set_text(src, tgt, f"{speaker}  ·  {info}" if speaker else info)
        self._set_hint("", "meta")

    def _on_heard(self, speaker: str, text: str) -> None:
        # 被锁定策略挡下的句子不翻译，但要让用户知道「刚才有人说话」
        self.side_label.setText(f"旁听 · {speaker}  {text}")
        self.side_label.show()

    def _on_level(self, lv: float) -> None:
        # 状态胶囊没有电平条，用 tooltip 之外的方式表达会抢朱砂，这里只留语义
        self.pill.setToolTip(f"输入电平 {lv*100:.0f}%")

    # ---------------- 开关 ----------------
    def toggle(self) -> None:
        if self.svc.running:
            self.svc.stop()
            self.pill.set_state("idle", "待机")
            self.go.setText("开始收听")
            if not self.sub_check.isChecked():
                self.subtitle.clear()
            return
        self._on_config()
        spec = by_id(self.cfg.get("voice_asr_model") or "")
        if spec is None or not spec.installed:
            self._set_hint(f"{spec.name if spec else '识别模型'} 还没下载，先到「模型」页下载。", "warn")
            self._on_need_models()
            return
        self._set_hint("", "meta")
        self.svc.start()

    def toggle_subtitle(self) -> None:
        self.sub_check.setChecked(not self.sub_check.isChecked())
        if self.sub_check.isChecked() and self.svc.running:
            self.subtitle.show_bar()

    def shutdown(self) -> None:
        self.svc.shutdown()
        self.subtitle.clear()
