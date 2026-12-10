"""入口：控制面板 + 覆盖层 + 三环流水线。"""
from __future__ import annotations

import json
import os
import sys
import threading
from pathlib import Path

from PySide6.QtCore import QPoint, QRect, QRectF, Qt, QTimer
from PySide6.QtGui import QColor, QGuiApplication, QPainter
from PySide6.QtWidgets import (
    QApplication, QCheckBox, QComboBox, QDialog, QFrame, QHBoxLayout,
    QLineEdit, QMainWindow, QPushButton, QScrollArea, QVBoxLayout, QWidget,
)

from . import glyphs, win32
from .dock import EdgeDock
from .hotkey import MOD_ALT, MOD_CONTROL, VK_S, VK_SPACE, GlobalHotkey
from .models import EngineManager, by_id, for_pair
from .overlay import Overlay
from .pipeline import Pipeline
from .translate import LLMTranslator, TranslateService, TranslationCache
from .ui_kit import (
    ACCENT, INK_DIM, INK_FAINT, LINE, WORLD_2,
    StatGrid, StatusPill, TabPane, hairline, label, vspace,
)
from .ui_kit import apply as apply_theme
from .ui_files import FilesPage
from .ui_game import GamePage
from .ui_models import ModelsPage
from .ui_text import TextPage
from .ui_voice import VoicePage

ROOT = Path(__file__).resolve().parent.parent
DATA = ROOT / "data"
CONFIG_PATH = ROOT / "settings.json"


def load_config() -> dict:
    defaults = {
        "target_lang": "zh",
        "source_lang": "en",
        "scene": "game",
        "local_model": "",
        "glossary_first": True,
        "auto_lang": True,
        "llm_enabled": False,
        "base_url": "https://api.openai.com/v1",
        "api_key": "",
        "model": "gpt-4o-mini",
        "bridge_enabled": True,
        "bridge_port": 18765,
        # 语音链路。默认不自动开麦：录音在系统层面是敏感权限，
        # 由用户在「声音翻译」页点开始才启动。
        "voice_direction": "zh2en",
        "voice_asr_model": "whisper-small",
        "voice_device": "cpu",
        "voice_mic": "",
        # 音源：mic = 我说的，loop = 电脑放的（队友），both = 两个都听
        "voice_source": "mic",
        "voice_loop_device": "",
        # 说话人：声纹模型 + 锁定对话人（-1 = 不锁）
        "voice_speaker": True,
        "voice_spk_model": "campplus-zh-en",
        "voice_only_focus": False,
        "voice_focus": -1,
        "voice_sensitivity": "normal",
        "voice_ptt": False,
        "voice_type_out": False,
        "voice_type_mode": "type",
        "voice_type_speed": "stable",
        "voice_type_enter": True,
        "voice_type_window": "",
        "voice_subtitle": True,
        # 文件翻译的输出目录；空串表示 data/translated
        "file_output_dir": "",
    }
    if CONFIG_PATH.exists():
        try:
            defaults.update(json.loads(CONFIG_PATH.read_text("utf-8")))
        except Exception:
            pass
    return defaults


def save_config(cfg: dict) -> None:
    try:
        CONFIG_PATH.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), "utf-8")
    except Exception:
        pass


class CloudDialog(QDialog):
    """云端补充的三项配置。

    这三个字段一年动一次，放在主面板上会用掉 90px 竖向空间，
    并且一展开就把页脚顶出窗口——收进对话框，主面板只留一个开关。
    """

    def __init__(self, cfg: dict, parent=None):
        super().__init__(parent)
        self.setWindowTitle("云端补充")
        self.setModal(True)
        self.setMinimumWidth(430)

        lay = QVBoxLayout(self)
        lay.setContentsMargins(22, 20, 22, 18)
        lay.setSpacing(0)

        note = label("本地引擎缺席时才调用。三项都填了才生效。", "faint")
        note.setWordWrap(True)
        lay.addWidget(note)
        lay.addWidget(vspace(16))

        self.fields: dict[str, QLineEdit] = {}
        for caption, key, secret in (
            ("Base URL", "base_url", False),
            ("API Key", "api_key", True),
            ("Model", "model", False),
        ):
            lay.addWidget(label(caption, "rowlabel"))
            lay.addWidget(vspace(6))
            ed = QLineEdit(cfg.get(key, ""))
            if secret:
                ed.setEchoMode(QLineEdit.Password)
            self.fields[key] = ed
            lay.addWidget(ed)
            lay.addWidget(vspace(12))

        lay.addWidget(vspace(2))
        row = QHBoxLayout()
        row.setSpacing(8)
        row.addStretch(1)
        cancel = QPushButton("取消")
        cancel.setObjectName("ghost")
        ok = QPushButton("保存")
        ok.setObjectName("primary")
        row.addWidget(cancel)
        row.addWidget(ok)
        lay.addLayout(row)
        cancel.clicked.connect(self.reject)
        ok.clicked.connect(self.accept)

    def values(self) -> dict:
        return {k: w.text().strip() for k, w in self.fields.items()}


class MiniBar(QWidget):
    """缩小态功能条：单行药丸状置顶工具条（glance 读数 + 图标动作键）。

    只有这个形态参与贴边吸附/自动隐藏；完整面板不吸附。
    空白/读数区可拖拽，按钮区正常点击。
    壳自绘圆角：深色浮层不压黑影，用 1px 描边 + 顶缘内高光交代形体。
    """

    def __init__(self):
        super().__init__(None)
        self.setWindowFlags(Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint | Qt.Tool)
        self.setAttribute(Qt.WA_ShowWithoutActivating, True)
        self.setAttribute(Qt.WA_TranslucentBackground, True)
        self.setObjectName("minibar")
        self._drag = None

    def paintEvent(self, event):  # noqa: N802
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing, True)
        r = QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5)
        rad = r.height() / 2
        p.setPen(QColor(LINE))
        p.setBrush(QColor(WORLD_2))
        p.drawRoundedRect(r, rad, rad)
        p.setPen(QColor(255, 255, 255, 12))   # 内高光，代替深色页的黑影
        p.setBrush(Qt.NoBrush)
        p.drawRoundedRect(r.adjusted(1, 1, -1, -1), rad - 1, rad - 1)
        p.end()

    def mousePressEvent(self, event):  # noqa: N802
        if event.button() == Qt.LeftButton:
            self._drag = event.globalPosition().toPoint() - self.frameGeometry().topLeft()
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event):  # noqa: N802
        if self._drag is not None:
            self.move(event.globalPosition().toPoint() - self._drag)
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event):  # noqa: N802
        self._drag = None
        super().mouseReleaseEvent(event)


class MiniGrip(QWidget):
    """拖拽把手：2×3 实心点，自绘（SVG 多子路径在小尺寸下丢点）。"""

    def __init__(self):
        super().__init__()
        self.setFixedSize(20, 26)
        self.setToolTip("拖拽移动功能条")

    def paintEvent(self, event):  # noqa: N802
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing, True)
        p.setPen(Qt.NoPen)
        p.setBrush(QColor(INK_DIM))
        for cx in (7.0, 13.0):
            for cy in (7.0, 13.0, 19.0):
                p.drawEllipse(QRectF(cx - 1.5, cy - 1.5, 3.0, 3.0))
        p.end()


class MiniLed(QWidget):
    """运行状态灯：待机灰 / 运行朱砂 / 暂停冷白。朱砂在此只作第二处强调。"""

    def __init__(self):
        super().__init__()
        self.setFixedSize(10, 26)
        self._c = QColor(INK_FAINT)
        self.setToolTip("待机")

    def set_state(self, state: str) -> None:
        self._c = QColor({"run": ACCENT, "pause": INK_DIM}.get(state, INK_FAINT))
        self.setToolTip({"run": "运行中", "pause": "已暂停"}.get(state, "待机"))
        self.update()

    def paintEvent(self, event):  # noqa: N802
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing, True)
        p.setPen(Qt.NoPen)
        p.setBrush(self._c)
        p.drawEllipse(QRectF(1, 9, 8, 8))
        p.end()


class MiniReadout(QWidget):
    """功能条读数：只留三项 glance 值（帧率/区域/命中），全量六项进 tooltip。

    差分、OCR 次数、引擎名是排障信息，完整面板里仍有；条上不再占宽度。
    固定宽度，数字跳动不推走邻居。
    """

    KEYS = ("帧率", "差分", "OCR", "区域", "命中", "引擎")

    def __init__(self):
        super().__init__()
        self._v = {k: "—" for k in self.KEYS}
        self.lb = label("", "minireadout")
        self.lb.setFixedWidth(168)
        lay = QHBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.addWidget(self.lb)
        self._render()

    def set(self, key: str, value: str) -> None:
        self._v[key] = value
        self._render()

    def get(self, key: str):
        return self._v.get(key)

    def _render(self) -> None:
        v = self._v
        # 纯拉丁缩写：等宽字体无 CJK 字形，汉字单位会出豆腐块；中文全量在 tooltip
        self.lb.setText(f"{v['帧率']}fps · {v['区域']}reg · {v['命中']}")
        self.lb.setToolTip("\n".join(f"{k}　{v[k]}" for k in self.KEYS))


class ControlPanel(QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle("transE · 实时屏幕翻译")
        self.setMinimumWidth(560)

        self.cfg = load_config()
        DATA.mkdir(exist_ok=True)
        self.cache = TranslationCache(DATA / "cache.db")
        self.mgr = EngineManager()
        self.service = TranslateService(
            self.cache, use_glossary=bool(self.cfg["glossary_first"]),
            auto_lang=bool(self.cfg.get("auto_lang", True)))
        self.pipeline = Pipeline(self.cache, target_lang=self.cfg["target_lang"],
                                 service=self.service, scene=self.cfg["scene"])
        self.bridge = self._start_bridge()
        self.overlay = Overlay()
        self._windows: list[win32.WindowInfo] = []
        self._started = False
        self._build_mini()
        self.dock = EdgeDock(self.mini)   # 吸附/自动隐藏只作用于功能条
        self.mini_dock.clicked.connect(self.dock.toggle)

        self._build_ui()
        self._connect()
        self._setup_hotkeys()
        self.refresh_windows()
        self._autoload_model()
        # 主场景 en+ja：后台预热多语引擎，第一条日语不卡在加载上
        threading.Thread(target=self.service.warm_multi, daemon=True).start()

    # ---------------- 浏览器桥接 ----------------
    def _start_bridge(self):
        """给浏览器扩展供翻译的本地 HTTP 桥（127.0.0.1）。

        与桌面共享同一份缓存和引擎：界面切模型，扩展立即跟着变。
        端口被占（另一份 transE 或独立桥在跑）就静默放弃，不影响主功能。
        """
        if not self.cfg.get("bridge_enabled", True):
            return None
        from .bridge import BridgeServer, bridge_port

        def engine_info():
            spec = self.mgr.spec
            return {
                "engine": getattr(self.service.primary, "name", None) or "dict",
                "model": spec.id if spec is not None else "",
                "backend": getattr(self.mgr.engine, "backend", ""),
                "loading": self.mgr.busy,
            }

        try:
            srv = BridgeServer(self.service, engine_info,
                               port=bridge_port(self.cfg), mode="embedded",
                               target_lang=self.cfg["target_lang"], cfg=self.cfg)
            srv.start()
            return srv
        except OSError:
            return None

    # ---------------- UI ----------------
    def _build_ui(self) -> None:
        self.tabs = TabPane()
        self.tabs.addTab(self._build_live_tab(), "实时翻译")
        self.voice_page = VoicePage(
            self.cfg, save_config,
            service_provider=lambda: self.service,
            engine_provider=lambda: self.mgr.engine,
            on_need_models=lambda: self._goto_models(),
        )
        self.tabs.addTab(self.voice_page, "声音翻译")
        self.text_page = TextPage(self.service, self.mgr,
                                  lambda: self.cfg["target_lang"])
        self.tabs.addTab(self.text_page, "文本翻译")
        self.files_page = FilesPage(
            self.service, self.mgr, lambda: self.cfg["target_lang"],
            self.cfg, save_config)
        self.tabs.addTab(self.files_page, "文件翻译")
        self.game_page = GamePage()
        self.tabs.addTab(self.game_page, "游戏汉化")
        self.models_page = ModelsPage(self.mgr)
        self.tabs.addTab(self.models_page, "模型")
        self.setCentralWidget(self.tabs)
        self.resize(680, 620)

    def _goto_models(self) -> None:
        """页签索引不要写死：插页后数字会漂，直接问页对象。"""
        idx = self.tabs._stack.indexOf(self.models_page)
        if idx >= 0:
            self.tabs.setCurrentIndex(idx)

    def _build_mini(self) -> None:
        """功能条：单行药丸。 grip+状态灯 | 三项读数 | 主键(开始/停止) 暂停 贴边 展开。"""
        self.mini = MiniBar()
        row = QHBoxLayout(self.mini)
        row.setContentsMargins(12, 7, 8, 7)
        row.setSpacing(6)
        grip = MiniGrip()
        self.mini_led = MiniLed()
        self.mini_stats = MiniReadout()
        sep = QFrame()
        sep.setObjectName("minisep")
        sep.setFixedSize(1, 16)
        self.mini_start = QPushButton("开始")
        self.mini_start.setObjectName("miniprimary")
        self.mini_start.setIcon(glyphs.icon("play", "#FBF3F0", 12))
        self.mini_start.setIconSize(glyphs.icon_size(12))
        self.mini_start.setToolTip("开始实时翻译")
        self.mini_pause = QPushButton()
        self.mini_pause.setObjectName("miniicon")
        self.mini_pause.setIcon(glyphs.icon("pause", INK_DIM))
        self.mini_pause.setIconSize(glyphs.icon_size(16))
        self.mini_pause.setToolTip("暂停")
        self.mini_pause.setEnabled(False)
        self.mini_dock = QPushButton()
        self.mini_dock.setObjectName("miniicon")
        self.mini_dock.setIcon(glyphs.icon("dock", INK_DIM))
        self.mini_dock.setIconSize(glyphs.icon_size(16))
        self.mini_dock.setToolTip("贴边吸附：收缩为悬浮条，悬停展开")
        self.mini_expand = QPushButton()
        self.mini_expand.setObjectName("miniicon")
        self.mini_expand.setIcon(glyphs.icon("expand", INK_DIM))
        self.mini_expand.setIconSize(glyphs.icon_size(16))
        self.mini_expand.setToolTip("展开完整面板")
        for w in (grip, self.mini_led, self.mini_stats, sep,
                  self.mini_start, self.mini_pause, self.mini_dock, self.mini_expand):
            row.addWidget(w)
        self.mini.setFixedHeight(40)
        self.mini.adjustSize()
        self.mini.setFixedWidth(self.mini.width())
        self.mini_start.clicked.connect(self._mini_toggle)
        self.mini_pause.clicked.connect(self.on_pause)
        self.mini_expand.clicked.connect(self.enter_full)

    def _mini_toggle(self) -> None:
        """主键合并开始/停止：待机→开始，运行→停止。常亮，不出现灰禁用态。"""
        if self._started:
            self.on_stop()
        else:
            self.on_start()

    def enter_mini(self) -> None:
        self.dock.undock()
        self.hide()
        self.mini.show()
        self.mini.raise_()
        self._sync_buttons()

    def enter_full(self) -> None:
        self.dock.undock()
        self.mini.hide()
        self.show()
        self.raise_()

    def _sync_buttons(self) -> None:
        paused = self.pause_btn.text() == "恢复"
        for start, pause, stop in (
            (self.start_btn, self.pause_btn, self.stop_btn),
        ):
            start.setEnabled(not self._started)
            pause.setEnabled(self._started)
            stop.setEnabled(self._started)
            pause.setText("恢复" if paused else "暂停")
        # 功能条：主键随状态换 图标+文案；暂停键换 暂停/恢复 图标；状态灯同步
        self.mini_start.setText("停止" if self._started else "开始")
        self.mini_start.setIcon(glyphs.icon(
            "stop" if self._started else "play", "#FBF3F0", 12))
        self.mini_start.setToolTip("停止并清空译文" if self._started else "开始实时翻译")
        self.mini_pause.setEnabled(self._started)
        self.mini_pause.setIcon(glyphs.icon("play" if paused else "pause", INK_DIM))
        self.mini_pause.setToolTip("恢复" if paused else "暂停")
        self.mini_led.set_state(
            "pause" if paused else "run" if self._started else "idle")

    def _build_live_tab(self) -> QWidget:
        page = QWidget()
        page.setObjectName("page")
        outer = QVBoxLayout(page)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)

        body = QWidget()
        lay = QVBoxLayout(body)
        lay.setContentsMargins(22, 18, 22, 6)
        lay.setSpacing(0)

        # —— 抬头：字标 + 状态胶囊 ——
        head = QHBoxLayout()
        head.setSpacing(10)
        head.addWidget(label("transE", "display"))
        head.addStretch(1)
        self.mini_btn = QPushButton("功能条")
        self.mini_btn.setObjectName("ghost")
        self.mini_btn.setToolTip("缩小成置顶功能条（保留读数与动作键）；功能条可贴边吸附/自动隐藏")
        self.mini_btn.clicked.connect(self.enter_mini)
        head.addWidget(self.mini_btn)
        self.pill = StatusPill("待机")
        head.addWidget(self.pill, 0, Qt.AlignVCenter)
        lay.addLayout(head)
        lay.addWidget(vspace(12))
        lay.addWidget(hairline())
        lay.addWidget(vspace(14))

        # —— 目标窗口 ——
        lay.addWidget(label("目标窗口", "rowlabel"))
        lay.addWidget(vspace(6))
        r1 = QHBoxLayout()
        r1.setSpacing(8)
        self.window_combo = QComboBox()
        r1.addWidget(self.window_combo, 1)
        self.refresh_btn = QPushButton("刷新")
        self.refresh_btn.setObjectName("ghost")
        self.refresh_btn.setFixedWidth(58)
        r1.addWidget(self.refresh_btn)
        lay.addLayout(r1)
        lay.addWidget(vspace(12))

        # —— 语言 / 场景 ——
        r2 = QHBoxLayout()
        r2.setSpacing(10)
        cl = QVBoxLayout()
        cl.setSpacing(6)
        cl.addWidget(label("目标语言", "rowlabel"))
        self.lang_combo = QComboBox()
        self.lang_combo.addItem("中文", "zh")
        self.lang_combo.addItem("英文", "en")
        idx = self.lang_combo.findData(self.cfg["target_lang"])
        self.lang_combo.setCurrentIndex(max(0, idx))
        cl.addWidget(self.lang_combo)
        cs = QVBoxLayout()
        cs.setSpacing(6)
        cs.addWidget(label("场景", "rowlabel"))
        self.scene_combo = QComboBox()
        self.scene_combo.addItem("游戏", "game")
        self.scene_combo.addItem("通用桌面", "desktop")
        sidx = self.scene_combo.findData(self.cfg["scene"])
        self.scene_combo.setCurrentIndex(max(0, sidx))
        cs.addWidget(self.scene_combo)
        r2.addLayout(cl, 1)
        r2.addLayout(cs, 1)
        lay.addLayout(r2)

        self.scene_note = label("", "faint")
        self.scene_note.setWordWrap(True)
        lay.addWidget(vspace(6))
        lay.addWidget(self.scene_note)
        self._sync_scene_note()

        lay.addWidget(vspace(14))
        lay.addWidget(hairline())
        lay.addWidget(vspace(14))

        # —— 翻译引擎 ——
        lay.addWidget(label("翻译引擎", "rowlabel"))
        lay.addWidget(vspace(6))
        r3 = QHBoxLayout()
        r3.setSpacing(8)
        self.engine_combo = QComboBox()
        r3.addWidget(self.engine_combo, 1)
        self.reload_engine_btn = QPushButton("重载")
        self.reload_engine_btn.setObjectName("ghost")
        self.reload_engine_btn.setFixedWidth(54)
        r3.addWidget(self.reload_engine_btn)
        lay.addLayout(r3)

        lay.addWidget(vspace(9))
        self.glossary_check = QCheckBox("术语词表优先")
        self.glossary_check.setChecked(bool(self.cfg["glossary_first"]))
        lay.addWidget(self.glossary_check)
        gnote = label("界面用语直接命中词表，准确且 0ms；模型只处理词表覆盖不到的句子。", "faint")
        gnote.setWordWrap(True)
        gnote.setContentsMargins(21, 1, 0, 0)
        lay.addWidget(gnote)

        lay.addWidget(vspace(9))
        self.engine_state = label("未加载本地模型", "meta")
        self.engine_state.setWordWrap(True)
        lay.addWidget(self.engine_state)

        # —— 云端：默认折叠，不占版面 ——
        lay.addWidget(vspace(14))
        lay.addWidget(hairline())
        lay.addWidget(vspace(12))
        cl = QHBoxLayout()
        cl.setSpacing(8)
        self.llm_check = QCheckBox("本地引擎不可用时改用云端")
        self.llm_check.setChecked(bool(self.cfg["llm_enabled"]))
        cl.addWidget(self.llm_check)
        cl.addStretch(1)
        self.cloud_btn = QPushButton("配置…")
        self.cloud_btn.setObjectName("link")
        self.cloud_btn.setVisible(bool(self.cfg["llm_enabled"]))
        cl.addWidget(self.cloud_btn)
        lay.addLayout(cl)

        lay.addStretch(1)

        # 内容区可滚动：云端展开时窗口不会被撑高，折叠时也不会把页脚顶走
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.NoFrame)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        scroll.setWidget(body)
        self.body_scroll = scroll
        outer.addWidget(scroll, 1)

        # —— 底部：读数 + 传输键。读数贴着动作条，一起构成仪表页脚 ——
        footer = QWidget()
        fl = QVBoxLayout(footer)
        fl.setContentsMargins(0, 0, 0, 0)
        fl.setSpacing(0)
        fl.addWidget(hairline())

        readout = QHBoxLayout()
        readout.setContentsMargins(22, 10, 22, 2)
        self.hint = label("", "warn")
        self.hint.setWordWrap(True)
        self.hint.hide()
        self.stat_grid = StatGrid(["帧率", "差分", "OCR", "区域", "命中", "引擎"])
        readout.addWidget(self.stat_grid, 1)
        fl.addLayout(readout)
        fl.addWidget(self.hint)

        inner = QHBoxLayout()
        inner.setContentsMargins(22, 12, 22, 13)
        inner.setSpacing(8)
        self.start_btn = QPushButton("开始翻译")
        self.start_btn.setObjectName("primary")
        self.pause_btn = QPushButton("暂停")
        self.pause_btn.setObjectName("ghost")
        self.pause_btn.setEnabled(False)
        self.stop_btn = QPushButton("停止")
        self.stop_btn.setObjectName("ghost")
        self.stop_btn.setEnabled(False)
        inner.addWidget(self.start_btn, 3)
        inner.addWidget(self.pause_btn, 2)
        inner.addWidget(self.stop_btn, 2)
        fl.addLayout(inner)
        outer.addWidget(footer)
        return page

    def _sync_scene_note(self) -> None:
        if self.cfg["scene"] == "game":
            self.scene_note.setText(
                "两帧确认：粒子与闪光一闪而过会被滤掉，文字真换了才翻。"
                "独占全屏看不到覆盖层，需切成无边框窗口。")
        else:
            self.scene_note.setText(
                "逐帧响应，适合静态界面。画面里任何像素变化都会触发重新识别。")

    def _show_hint(self, text: str = "", kind: str = "warn") -> None:
        self.hint.setObjectName(kind)
        self.hint.setStyleSheet("")
        self.hint.setText(text)
        self.hint.setVisible(bool(text))
        self.hint.style().unpolish(self.hint)
        self.hint.style().polish(self.hint)
    def _connect(self) -> None:
        self.refresh_btn.clicked.connect(self.refresh_windows)
        self.start_btn.clicked.connect(self.on_start)
        self.pause_btn.clicked.connect(self.on_pause)
        self.stop_btn.clicked.connect(self.on_stop)
        self.llm_check.toggled.connect(self.on_config_changed)
        self.glossary_check.toggled.connect(self.on_config_changed)
        self.cloud_btn.clicked.connect(self.open_cloud_dialog)
        self.lang_combo.currentIndexChanged.connect(self.on_config_changed)
        self.scene_combo.currentIndexChanged.connect(self.on_config_changed)
        self.engine_combo.currentIndexChanged.connect(self.on_engine_selected)
        self.reload_engine_btn.clicked.connect(self.on_reload_engine)
        self.models_page.engine_requested.connect(self.on_engine_requested)

        self.mgr.loading.connect(self.on_engine_loading)
        self.mgr.loaded.connect(self.on_engine_loaded)
        self.mgr.failed.connect(self.on_engine_failed)
        self.mgr.unloaded.connect(self.refresh_engine_combo)

        self.pipeline.items_ready.connect(self.overlay.set_items)
        self.pipeline.stats_ready.connect(self.on_stats)
        self.pipeline.status.connect(self.on_status)
        self.pipeline.fatal.connect(self.on_fatal)
        self.pipeline.geometry_changed.connect(self.on_geometry)

    # ---------------- 全局热键 ----------------
    def _setup_hotkeys(self) -> None:
        """Ctrl+Alt+Space 开关收音，Ctrl+Alt+S 开关字幕。

        热键在游戏里也必须有效，所以注册在系统层而不是窗口内；
        组合被别的软件占用时会静默失效，只在语音页的提示行里说明。
        """
        self.hotkeys = GlobalHotkey()
        self.hotkeys.triggered.connect(self._on_hotkey)
        app = QApplication.instance()
        if app is not None:
            app.installNativeEventFilter(self.hotkeys)
        mods = MOD_CONTROL | MOD_ALT
        self._hotkey_ok = (
            self.hotkeys.register(1, mods, VK_SPACE)
            and self.hotkeys.register(2, mods, VK_S)
        )
        if not self._hotkey_ok:
            self.voice_page.show_notice(
                "全局热键 Ctrl+Alt+Space 被其他程序占用，先用页面上的按钮开始收听。", "warn")

    def _on_hotkey(self, hid: int) -> None:
        try:
            if hid == 1:
                self.voice_page.toggle()
            elif hid == 2:
                self.voice_page.toggle_subtitle()
        except Exception as exc:
            self._show_hint(f"热键处理失败：{exc}", "warn")

    # ---------------- 本地引擎 ----------------
    def refresh_engine_combo(self) -> None:
        self.engine_combo.blockSignals(True)
        self.engine_combo.clear()
        self.engine_combo.addItem("仅术语词表（不加载模型）", "")
        src = self.cfg["source_lang"]
        tgt = self.cfg["target_lang"]
        for spec in for_pair(src, tgt):
            if spec.builtin:
                continue
            mark = "" if spec.installed else "（未下载）"
            self.engine_combo.addItem(f"{spec.name}{mark}", spec.id)
        active = self.mgr.spec.id if self.mgr.spec is not None else ""
        # 模型正在后台加载时 mgr.spec 还是空，这时不要把握手选中的值弹回第一项
        if not active:
            active = self.cfg.get("local_model") or ""
        idx = self.engine_combo.findData(active)
        self.engine_combo.setCurrentIndex(max(0, idx))
        self.engine_combo.blockSignals(False)

    def _autoload_model(self) -> None:
        self.refresh_engine_combo()
        mid = self.cfg.get("local_model") or ""
        spec = by_id(mid) if mid else None
        if spec is None or not spec.installed:
            best = self.mgr.best_for(self.cfg["source_lang"], self.cfg["target_lang"])
            if best is not None:
                mid = best.id
            else:
                self.engine_state.setText(
                    "还没有本地翻译模型。到「模型」页下载一个，即可全程离线翻译。")
                return
        self.mgr.load_async(mid)

    def on_engine_selected(self) -> None:
        mid = self.engine_combo.currentData()
        if not mid:
            self.mgr.unload()
            self.cfg["local_model"] = ""
            save_config(self.cfg)
            self.service.primary = self._build_cloud()
            self.engine_state.setText("仅用术语词表：覆盖常见界面用语，其余保持原文。")
            return
        self.on_engine_requested(mid)

    def on_engine_requested(self, mid: str) -> None:
        spec = by_id(mid)
        if spec is None:
            return
        if not spec.installed:
            self.tabs.setCurrentIndex(self.tabs._stack.indexOf(self.models_page))
            self.engine_state.setText(f"{spec.name} 尚未下载，请在模型页下载后再选。")
            self.refresh_engine_combo()
            return
        self.cfg["local_model"] = mid
        save_config(self.cfg)
        self.mgr.load_async(mid)

    def on_reload_engine(self) -> None:
        mid = self.engine_combo.currentData()
        if mid:
            self.mgr.unload()
            self.mgr.load_async(mid)

    def on_engine_loading(self, name: str) -> None:
        self.engine_state.setObjectName("meta")
        self.engine_state.setText(f"正在加载 {name}…  首次加载需要几秒")
        self._repolish(self.engine_state)

    def on_engine_loaded(self, name: str, ms: float) -> None:
        self.service.primary = self.mgr.engine or self._build_cloud()
        self.engine_state.setObjectName("ok")
        extra = f"  {ms/1000:.1f}s" if ms > 1 else ""
        spec = self.mgr.spec
        short = spec.name if spec is not None else name.replace("local:", "")
        tag = getattr(self.mgr.engine, "backend", "")
        where = tag.upper() if tag else "全程离线"
        self.engine_state.setText(f"就绪  {short}{extra}  ·  {where}")
        self._repolish(self.engine_state)
        self.refresh_engine_combo()

    def on_engine_failed(self, msg: str) -> None:
        self.service.primary = self._build_cloud()
        self.engine_state.setObjectName("warn")
        self.engine_state.setText(msg)
        self._repolish(self.engine_state)
        self.refresh_engine_combo()

    @staticmethod
    def _repolish(w) -> None:
        w.style().unpolish(w)
        w.style().polish(w)

    # ---------------- 动作 ----------------
    def refresh_windows(self) -> None:
        # 按 PID 排掉本进程的窗口。按标题猜会误伤同名的别的窗口，
        # 而且构造时窗口还没 show，枚举不到自己——等用户点刷新它就冒出来了。
        self._windows = win32.list_windows(exclude_pid=os.getpid())
        self.window_combo.clear()
        for w in self._windows:
            self.window_combo.addItem(w.label)
        if not self._windows:
            self._show_hint("没有找到可用窗口，先把目标窗口还原出来再点刷新。")

    def on_config_changed(self) -> None:
        self.cfg["target_lang"] = self.lang_combo.currentData()
        self.cfg["scene"] = self.scene_combo.currentData()
        self.cfg["glossary_first"] = self.glossary_check.isChecked()
        self.cfg["llm_enabled"] = self.llm_check.isChecked()
        save_config(self.cfg)

        self.cloud_btn.setVisible(self.cfg["llm_enabled"])
        self._sync_scene_note()
        self.service.use_glossary = self.cfg["glossary_first"]
        self.pipeline.set_target_lang(self.cfg["target_lang"])
        self.pipeline.set_scene(self.cfg["scene"])
        self.service.primary = self.mgr.engine or self._build_cloud()
        if self.bridge is not None:
            self.bridge.target_lang = self.cfg["target_lang"]
        self.refresh_engine_combo()

    def open_cloud_dialog(self) -> None:
        dlg = CloudDialog(self.cfg, self)
        if dlg.exec() != QDialog.Accepted:
            return
        self.cfg.update(dlg.values())
        save_config(self.cfg)
        self.service.primary = self.mgr.engine or self._build_cloud()
        if not (self.cfg["base_url"] and self.cfg["api_key"] and self.cfg["model"]):
            self._show_hint("云端三项没填全，本地引擎缺席时不会有兜底。")
        else:
            self._show_hint("")

    def _build_cloud(self):
        """云端只在本地引擎缺席时兜底。"""
        if not self.cfg["llm_enabled"]:
            return None
        if not (self.cfg["base_url"] and self.cfg["api_key"] and self.cfg["model"]):
            return None
        return LLMTranslator(
            self.cfg["base_url"], self.cfg["api_key"], self.cfg["model"],
            target_lang="zh-CN" if self.cfg["target_lang"] == "zh" else "en",
        )

    def on_start(self) -> None:
        idx = self.window_combo.currentIndex()
        if idx < 0:
            self._show_hint("先选一个窗口。")
            return
        info = self._windows[idx]
        screen = QGuiApplication.screenAt(QPoint(
            int((info.rect[0] + info.rect[2] / 2)),
            int((info.rect[1] + info.rect[3] / 2)),
        )) or QGuiApplication.primaryScreen()
        dpr = screen.devicePixelRatio() if screen else 1.0
        if dpr <= 0:
            dpr = 1.0

        x, y, w, h = info.rect
        self.overlay.setGeometry(QRect(int(x / dpr), int(y / dpr),
                                       int(w / dpr), int(h / dpr)))
        self.overlay.show()
        self.overlay.raise_()

        self.service.primary = self.mgr.engine or self._build_cloud()
        self.pipeline.set_target_lang(self.cfg["target_lang"])
        self.pipeline.set_scene(self.cfg["scene"])
        self.pipeline.start(info.hwnd, dpr)

        self._started = True
        self.pause_btn.setText("暂停")
        self._sync_buttons()
        self.pill.set_state("run", "运行中")
        self._show_hint("")
        self._warn_if_fullscreen(info, screen)

    def _warn_if_fullscreen(self, info, screen) -> None:
        """目标窗口铺满整个显示器时提示：独占全屏看不到覆盖层。

        无法可靠区分「独占全屏」和「无边框窗口」，所以只陈述条件与后果，
        不断言当前一定是哪一种。
        """
        if screen is None:
            return
        g = screen.geometry()
        dpr = screen.devicePixelRatio() or 1.0
        mw, mh = int(g.width() * dpr), int(g.height() * dpr)
        x, y, w, h = info.rect
        covers = (w >= mw - 2 and h >= mh - 2)
        if covers and self.cfg["scene"] == "game":
            self._show_hint(
                "该窗口铺满了整个显示器。如果游戏用的是独占全屏，覆盖层不会显示——"
                "请把游戏画面模式改成「无边框窗口」或「窗口化全屏」。")

    def on_pause(self) -> None:
        if not self._started:
            return
        paused = self.pause_btn.text() == "暂停"
        self.pipeline.set_paused(paused)
        self.pause_btn.setText("恢复" if paused else "暂停")
        self._sync_buttons()
        self.pill.set_state("pause" if paused else "run", "已暂停" if paused else "运行中")
        # 暂停时捕获已停，放开抓屏排除才能截到译文；恢复前重新关上
        self.overlay.set_capturable(paused)
        if paused:
            self._show_hint(
                "已暂停：现在系统截图能拍到译文。点「恢复」继续，覆盖层会重新对截图隐藏。",
                "ok")
        else:
            self._show_hint("")

    def on_stop(self) -> None:
        self.pipeline.stop()
        self.overlay.clear_items()
        self.overlay.hide()
        self._started = False
        self._sync_buttons()
        self.pill.set_state("idle", "待机")
        for k in ("帧率", "差分", "OCR", "区域", "命中", "引擎"):
            self.stat_grid.set(k, "—")
            self.mini_stats.set(k, "—")

    def on_geometry(self, x: int, y: int, w: int, h: int, dpr: float) -> None:
        self.overlay.setGeometry(QRect(int(x / dpr), int(y / dpr),
                                       int(w / dpr), int(h / dpr)))
        self.overlay.raise_()

    def on_stats(self, s: dict) -> None:
        eng = str(s.get("engine", "-"))
        eng = eng.replace("glossary+", "").replace("local:", "")
        eng = eng.replace("opus-mt-en-zh-", "opus-").replace("nllb-200-600m-", "nllb-")
        if eng == "cache":
            eng = "缓存"
        for grid in (self.stat_grid, self.mini_stats):
            grid.set("帧率", f"{s['fps']:.1f}")
            grid.set("差分", f"{s['diff_ms']:.2f}ms")
            grid.set("OCR", f"{s['ocr_calls']}")
            grid.set("区域", f"{s['regions']}")
            grid.set("命中", f"{s['cache_hit']:.0f}%")
            grid.set("引擎", eng)

    def on_status(self, msg: str) -> None:
        self._show_hint(msg, "ok")

    def on_fatal(self, msg: str) -> None:
        self._show_hint(msg, "warn")
        self.on_stop()

    def closeEvent(self, event):  # noqa: N802
        # 每一步独立兜底：前面任一步失败都不能跳过子进程回收，
        # 否则 llama-server 会变成孤儿进程常驻 1.5GB。
        for fn in (
            lambda: self.pipeline.stop(),
            lambda: self.overlay.close(),
            lambda: self.mini.hide(),
            lambda: self.dock.bar.hide(),
            lambda: (self.hotkeys.unregister_all()
                     if getattr(self, "hotkeys", None) is not None else None),
            lambda: self.voice_page.shutdown(),
            lambda: self.files_page.shutdown(),
            lambda: self.bridge.stop() if self.bridge is not None else None,
            lambda: self.mgr.shutdown(),   # 混元的 llama-server 是子进程
        ):
            try:
                fn()
            except Exception:
                pass
        super().closeEvent(event)


def main() -> int:
    win32.set_dpi_awareness()
    app = QApplication(sys.argv)
    app.setApplicationName("transE")
    apply_theme(app)
    win = ControlPanel()
    win.show()
    return app.exec()


if __name__ == "__main__":
    sys.exit(main())
