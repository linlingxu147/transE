"""入口：控制面板 + 覆盖层 + 三环流水线。"""
from __future__ import annotations

import json
import os
import sys
import threading
import time
from pathlib import Path

from PySide6.QtCore import QPoint, QRect, QRectF, Qt, QTimer, Signal
from PySide6.QtGui import QAction, QColor, QGuiApplication, QIcon, QPainter, QPixmap
from PySide6.QtWidgets import (
    QApplication, QCheckBox, QComboBox, QDialog, QFrame, QHBoxLayout,
    QLineEdit, QMainWindow, QMenu, QPushButton, QScrollArea,
    QSystemTrayIcon, QVBoxLayout, QWidget,
)

from . import __version__, glyphs, win32
from .dock import EdgeDock
from .hotkey import MOD_ALT, MOD_CONTROL, VK_Q, VK_S, VK_SPACE, GlobalHotkey
from .hover import Hover
from .instance import SingleInstance
from .lens import LensPanel
from .log import get_logger, setup_logging
from .mini_state import DOCKED, clamp_xy, resolve_state
from .models import EngineManager, by_id, for_pair
from .ocr import warm as warm_ocr
from .overlay import Overlay
from .pipeline import Pipeline
from .translate import LLMTranslator, TranslateService, TranslationCache
from .typer import focus as focus_window
from .uia_text import screen_at_physical
from .ui_kit import (
    ACCENT, COL_CONSOLE, COL_WORKBENCH, INK_DIM, INK_FAINT, SLIP_LINE,
    StatGrid, StatusPill, TabPane, Section, eyebrow, hairline, label, vspace,
)
from .ui_kit import apply as apply_theme
from .ui_files import FilesPage
from .ui_game import GamePage
from .ui_models import ModelsPage
from .ui_text import TextPage
from .ui_voice import VoicePage
from .learning import VocabBook, save_meaning
from .lexicon import Lexicon
from .sense import SenseRanker, pick_gloss, split_glosses
from .peek import PeekController, trigger_label
from .meminfo import avail_commit_mb
from .speech import speaker
from .supervisor import ScreenSupervisor
from .uia_events import UiaEventWatcher
from .ui_lab import LabPage
from .ui_study import StudyPage, WordPopup
from .vl_ocr import VlOcrEngine

# 可用提交内存（MB）的两道门槛：抢不到内存时本地模型加载失败是原生 abort，
# 用户只看到窗口一闪，所以宁可主动不加载，也别硬上。
WARM_MIN_MB = 1000     # 声纹预热
MODEL_MIN_MB = 1800    # 本地模型自动加载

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
        # 功能条位置/形态。mini_state: float / docked / collapsed
        "start_in_mini": False,
        "mini_x": None,
        "mini_y": None,
        "mini_edge": "",
        "mini_state": "float",
        "mini_pin": False,
        # 悬停取词翻译：显式开关、默认关闭。只读 UIA 标准控件，
        # 纯像素画面交给 Ctrl+Alt+Q 的 Lens，不做隐式 OCR 兜底。
        "hover_enabled": False,
        # 屏幕阅读（原第二轮重设计，①②④ 已转正）。
        # 膜默认开：只有按住右 Ctrl 才动作，空闲不抓屏；事件通道随它自动拉起。
        "peek_enabled": True,         # ① 翻译膜：按住右Ctrl译整屏
        "peek_mode": "native",        # native 原生覆盖 / ruby 行间注
        # 覆盖贴条皮肤：slip 暖炭贴条（默认）/ glass 薄一层 / minimal 只换字
        "overlay_skin": "slip",
        "peek_trigger": {"kind": "key", "vk": 163},   # 右 Ctrl；或 {"kind":"mouse","button":1}
        "events_enabled": True,       # ② 事件通道（膜的跟随依赖，无独立开关）
        "supervisor_enabled": False,  # ④ 语境监督环（异步术语表，需语境模型）
        # 仍在验证中的实验项：
        "learning_enabled": False,    # ⑤ 学习模式（行间注+点词+生词本）
        "vlm_enabled": False,         # ③ VLM 精读车道（框选精读）
    }
    if CONFIG_PATH.exists():
        try:
            defaults.update(json.loads(CONFIG_PATH.read_text("utf-8")))
        except Exception:
            # 解析不了就别让它留着被下一次 save_config 覆盖掉：先改名留档，
            # 否则 api_key / 模型选择会在用户毫无察觉的情况下永久丢失
            get_logger("config").warning(
                "配置文件解析失败，改名留档：%s", CONFIG_PATH, exc_info=True)
            try:
                CONFIG_PATH.replace(CONFIG_PATH.with_name(CONFIG_PATH.name + ".corrupt"))
            except OSError:
                get_logger("config").warning("留档改名失败", exc_info=True)
    return defaults


def save_config(cfg: dict) -> None:
    """原子写：临时文件写完再 os.replace 顶上去。

    直接 write_text 到 CONFIG_PATH，写到一半被杀（关窗、断电、磁盘满）就
    留下半截 JSON；下次 load_config 解析失败、静默回落默认值——用户的
    api_key 和模型选择就这么"自己没了"。同目录 os.replace 是原子的。
    """
    tmp = CONFIG_PATH.with_name(CONFIG_PATH.name + ".tmp")
    try:
        tmp.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), "utf-8")
        os.replace(tmp, CONFIG_PATH)
    except Exception:
        # 这里静默的话，用户看到的就是"设置改完重开又变回去了"
        get_logger("config").warning("保存配置失败：%s", CONFIG_PATH, exc_info=True)
        try:
            tmp.unlink()
        except OSError:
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
        # 暖炭贴条：功能条压在别人的画面上，冷灰会融进去，暖一档才像贴上去的纸
        p.setPen(QColor(SLIP_LINE))
        p.setBrush(QColor(23, 19, 14, 247))
        p.drawRoundedRect(r, rad, rad)
        p.setPen(QColor(255, 246, 232, 10))   # 内高光，交代形体，不当阴影用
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

    def apply_status(self, state: str, status: str, target: str,
                     detail: str = "") -> None:
        self.mini_stats.set_state(state, status, target, detail)
        self.mini_led.set_state(state)

    def sync_width(self) -> None:
        """pin 钮显隐会改变内容宽度，药丸壳跟着收放。"""
        self.layout().activate()
        self.setFixedWidth(self.layout().sizeHint().width())


class MiniGrip(QWidget):
    """拖拽把手：2×3 实心点，自绘（SVG 多子路径在小尺寸下丢点）。"""

    def __init__(self):
        super().__init__()
        self.setFixedSize(12, 26)
        self.setToolTip("拖拽移动功能条")

    def paintEvent(self, event):  # noqa: N802
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing, True)
        p.setPen(Qt.NoPen)
        p.setBrush(QColor(INK_FAINT))
        for cx in (3.0, 8.0):
            for cy in (7.0, 13.0, 19.0):
                p.drawEllipse(QRectF(cx - 1.0, cy - 1.0, 2.0, 2.0))
        p.end()


class MiniLed(QWidget):
    """运行状态灯：待机灰 / 运行朱砂 / 暂停冷白 / 错误亮朱砂。"""

    def __init__(self):
        super().__init__()
        self.setFixedSize(8, 26)
        self._c = QColor(INK_FAINT)
        self.setToolTip("待机")

    def set_state(self, state: str) -> None:
        self._c = QColor({"run": ACCENT, "pause": INK_DIM,
                          "error": "#E2836A"}.get(state, INK_FAINT))
        self.setToolTip({"run": "运行中", "pause": "已暂停",
                         "error": "有错误，点读数展开查看"}.get(state, "待机"))
        self.update()

    def paintEvent(self, event):  # noqa: N802
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing, True)
        p.setPen(Qt.NoPen)
        p.setBrush(self._c)
        p.drawEllipse(QRectF(1, 10, 6, 6))
        p.end()


class MiniReadout(QWidget):
    """功能条读数：上排人话状态，下排目标窗口短标题；细节全进 tooltip。

    错误态整块可点：展开主窗并把提示定位到实时页。正常态忽略鼠标事件，
    把拖拽让回给 MiniBar。
    """

    KEYS = ("帧率", "差分", "OCR", "区域", "命中", "引擎")
    error_clicked = Signal()

    def __init__(self):
        super().__init__()
        self._state = "idle"
        self._status = "待机"
        self._target = ""
        self._detail = ""
        self._metrics = {k: "—" for k in self.KEYS}
        self._press = None
        self.setFixedWidth(132)
        self.setAttribute(Qt.WA_Hover, True)

        self.status_lb = label("待机", "ministatus")
        self.target_lb = label("", "minitarget")
        # 38 高的药丸里要塞两行（11 / 10）：行高写死，别让字体度量把字顶出下缘
        self.status_lb.setFixedHeight(16)
        self.target_lb.setFixedHeight(13)
        for lb in (self.status_lb, self.target_lb):
            lb.setAttribute(Qt.WA_TransparentForMouseEvents, True)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(0)
        lay.addWidget(self.status_lb)
        lay.addWidget(self.target_lb)
        self.set_state("idle", "待机", "")

    @property
    def state(self) -> str:
        return self._state

    @property
    def error_clickable(self) -> bool:
        return self._state == "error"

    def status_text(self) -> str:
        return self._status

    def target_text(self) -> str:
        return self._target

    def set_state(self, state: str, status: str, target: str = "",
                  detail: str = "") -> None:
        self._state = state
        self._status = status
        self._target = target
        self._detail = detail
        for lb in (self.status_lb, self.target_lb):
            lb.setProperty("state", state)
            lb.style().unpolish(lb)
            lb.style().polish(lb)
        self.setCursor(Qt.PointingHandCursor if state == "error" else Qt.ArrowCursor)
        self._render()

    def set(self, key: str, value: str) -> None:
        if key in self._metrics:
            self._metrics[key] = value
            self._render_tooltip()

    def get(self, key: str):
        return self._metrics.get(key)

    def _fit_text(self, lb, text: str) -> str:
        """读数区固定宽：超长窗口标题截断加省略号，全文留给 tooltip。"""
        fm = lb.fontMetrics()
        return fm.elidedText(text, Qt.ElideRight, max(0, self.width() - 2))

    def _render(self) -> None:
        self.status_lb.setText(self._fit_text(self.status_lb, self._status))
        self.target_lb.setText(self._fit_text(self.target_lb, self._target))
        self.target_lb.setVisible(bool(self._target))
        self._render_tooltip()

    def _render_tooltip(self) -> None:
        parts = [self._status]
        if self._target:
            parts.append(self._target)
        if self._detail:
            parts.append(self._detail)
        parts.append("")
        parts.extend(f"{k}　{v}" for k, v in self._metrics.items())
        if self._state == "error":
            parts.append("点击展开主窗查看提示")
        self.setToolTip("\n".join(parts))

    def mousePressEvent(self, event):  # noqa: N802
        if self._state == "error" and event.button() == Qt.LeftButton:
            self._press = event.position().toPoint()
            event.accept()
            return
        event.ignore()

    def mouseReleaseEvent(self, event):  # noqa: N802
        if self._state == "error" and event.button() == Qt.LeftButton and self._press is not None:
            moved = (event.position().toPoint() - self._press).manhattanLength()
            self._press = None
            event.accept()
            if moved <= 8:
                self.error_clicked.emit()
            return
        event.ignore()


class ControlPanel(QMainWindow):
    popup_text = Signal(str, str, str)          # 膜上查词的异步直译：word, translation, error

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
        self.overlay.skin = self.cfg.get("overlay_skin", "slip")
        self._windows: list[win32.WindowInfo] = []
        self._started = False
        self._regions = 0
        # 提交余量：原生侧（onnxruntime / OpenBLAS）分配失败不会抛异常，
        # 而是 abort 整个进程。启动前先量一次，不够就别去碰模型。
        self._commit_mb = avail_commit_mb()
        # 清掉上次崩溃留下的 llama-server 孤儿：一个 2.2 GB，攒十几个就够把
        # 整机提交内存吃穿，下一次启动直接 abort。
        try:
            from .models.llama_server import reap_orphans
            reap_orphans()
        except Exception:
            pass
        self._target_title = ""
        self._mini_error: dict | None = None
        self._mini_error_source = ""
        # 流水线告警去抖：捕获环每 300ms 会把同一个异常再报一次，直接转成
        # _show_hint 会把功能条刷成频闪
        self._last_warn = ""
        self._last_warn_ts = 0.0
        self._snip_prev = None
        self._build_mini()
        self.dock = EdgeDock(self.mini)   # 吸附/自动隐藏只作用于功能条
        self.mini_dock.clicked.connect(self.dock.toggle)
        self.dock.changed.connect(self._on_dock_changed)

        self._mini_save_t = QTimer(self)
        self._mini_save_t.setSingleShot(True)
        self._mini_save_t.setInterval(300)
        self._mini_save_t.timeout.connect(self._save_mini_state_now)

        # 第二轮重设计实验功能：复用同一个 service / 缓存 / 引擎。
        self.vocab = VocabBook()
        self.lexicon = Lexicon()
        self.word_popup = WordPopup()               # 词典命中时的完整词卡
        self.word_popup.add_requested.connect(self._on_entry_add)
        self.word_popup.remove_requested.connect(self._on_entry_remove)
        self.popup_text.connect(self._on_popup_text)
        self._popup_token = 0
        # 声纹预热要占几百 MB；提交不够时这一句就是整个进程的墓碑，
        # 宁可这次不预热（第一次说话时再懒加载），也别让程序起不来。
        if self._commit_mb >= WARM_MIN_MB:
            threading.Thread(target=speaker().warm, daemon=True).start()
        self.peek = PeekController(self.service, lambda: self.cfg["target_lang"])
        self.peek.set_word_handler(self._on_word_clicked)
        self.peek.set_trigger(self.cfg.get("peek_trigger"))
        self.peek.mem.mode = self.cfg.get("peek_mode", "native")
        self.watcher = UiaEventWatcher()
        self.supervisor = ScreenSupervisor(self.service)
        self.sense = SenseRanker(self.supervisor.qwen)   # 共用同一个 Qwen，不另起服务
        self.sense.ranked.connect(self._on_sense_ranked)
        self._popup_word = ""
        self._popup_sentence = ""
        self._popup_entry: dict | None = None
        self._popup_in_vocab = False
        self._vlm: VlOcrEngine | None = None
        self.watcher.window_opened.connect(self.supervisor.trigger)
        self.watcher.text_changed.connect(self._on_text_event)

        self._build_ui()
        # 悬停取词与 Lens 都挂在主应用同一个 TranslateService 上：缓存、词表、
        # 当前引擎一致。悬停默认关闭，只有显式开启才初始化 UIA。
        self.hover = Hover(self.service, self.mgr,
                           lambda: self.cfg["target_lang"])
        self.lens = LensPanel(self.service, self.mgr,
                              lambda: self.cfg["target_lang"], self.cfg)
        self._connect()
        self._setup_hotkeys()
        self.refresh_windows()
        self._build_tray()
        self._restore_mini_state()
        self._sync_mini_state()
        self._sync_pin_button()
        self._sync_tray_menu()
        self._sync_trigger_btn()
        # 上次显式开启过悬停才恢复；首次运行保持关闭
        if self.cfg.get("hover_enabled", False):
            self.hover.set_enabled(True)
        # 全局热键可能在用户还没进过文本页时就触发；OCR 会话先建好，别让第一次框选干等。
        self._restore_lab_features()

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
        # 页签两个字；全称留给页标题。八个四字标签在 560px 最小宽度下会溢出。
        self.tabs.addTab(self._build_live_tab(), "实时", COL_CONSOLE)
        self.voice_page = VoicePage(
            self.cfg, save_config,
            service_provider=lambda: self.service,
            engine_provider=lambda: self.mgr.engine,
            on_need_models=lambda: self._goto_models(),
        )
        self.tabs.addTab(self.voice_page, "声音", COL_CONSOLE)
        self.text_page = TextPage(self.service, self.mgr,
                                  lambda: self.cfg["target_lang"])
        self.tabs.addTab(self.text_page, "文本", COL_WORKBENCH)
        self.study_page = StudyPage(
            self.lexicon, self.vocab, self.service,
            lambda: self.cfg["target_lang"], self.peek, self.cfg, save_config)
        # 查词页开关会连带改膜的开关；主面板与托盘的勾选要跟着 cfg 走，
        # 否则三处状态各说各话。
        self.study_page.click_check.toggled.connect(
            lambda _on: self._sync_peek_widgets())
        self.tabs.addTab(self.study_page, "查词", COL_CONSOLE)
        self.files_page = FilesPage(
            self.service, self.mgr, lambda: self.cfg["target_lang"],
            self.cfg, save_config)
        self.tabs.addTab(self.files_page, "文件", COL_WORKBENCH)
        self.game_page = GamePage()
        self.tabs.addTab(self.game_page, "游戏", COL_WORKBENCH)
        self.lab_page = LabPage(
            self.cfg, save_config, self.service,
            lambda: self.cfg["target_lang"], self._get_vlm,
            self._hide_for_snip, self._restore_after_snip)
        self.tabs.addTab(self.lab_page, "实验", COL_CONSOLE)
        self.models_page = ModelsPage(self.mgr)
        self.tabs.addTab(self.models_page, "模型", COL_WORKBENCH)
        self.setCentralWidget(self.tabs)
        self.setMinimumSize(560, 560)
        self.resize(680, 620)

    def _goto_models(self) -> None:
        """页签索引不要写死：插页后数字会漂，直接问页对象。"""
        idx = self.tabs.index_of(self.models_page)
        if idx >= 0:
            self.tabs.setCurrentIndex(idx)

    def _build_mini(self) -> None:
        """功能条：单行药丸。 grip+状态灯 | 人话状态/目标 | 主键 暂停 截图 贴边 展开 [pin]。"""
        self.mini = MiniBar()
        row = QHBoxLayout(self.mini)
        row.setContentsMargins(10, 4, 6, 4)
        row.setSpacing(3)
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
        self.mini_stop = QPushButton()
        self.mini_stop.setObjectName("miniicon")
        self.mini_stop.setIcon(glyphs.icon("stop", INK_DIM))
        self.mini_stop.setIconSize(glyphs.icon_size(15))
        self.mini_stop.setToolTip("停止并清空译文")
        self.mini_stop.setEnabled(False)
        self.mini_snip = QPushButton()
        self.mini_snip.setObjectName("miniicon")
        self.mini_snip.setIcon(glyphs.icon("crop", INK_DIM))
        self.mini_snip.setIconSize(glyphs.icon_size(15))
        self.mini_snip.setToolTip("框选翻译（Ctrl+Alt+Q）：翻译 / 提取表格")
        self.mini_dock = QPushButton()
        self.mini_dock.setObjectName("miniicon")
        self.mini_dock.setIcon(glyphs.icon("dock", INK_DIM))
        self.mini_dock.setIconSize(glyphs.icon_size(15))
        self.mini_dock.setToolTip("贴边吸附：收缩为悬浮条，悬停或点击展开")
        self.mini_expand = QPushButton()
        self.mini_expand.setObjectName("miniicon")
        self.mini_expand.setIcon(glyphs.icon("expand", INK_DIM))
        self.mini_expand.setIconSize(glyphs.icon_size(15))
        self.mini_expand.setToolTip("展开完整面板")
        self.mini_pin = QPushButton()
        self.mini_pin.setObjectName("miniicon")
        self.mini_pin.setIcon(glyphs.icon("pin", INK_DIM, 15))
        self.mini_pin.setIconSize(glyphs.icon_size(15))
        self.mini_pin.setToolTip("固定展开（不自动收缩）")
        self.mini_pin.hide()
        for w in (grip, self.mini_led, self.mini_stats, sep,
                  self.mini_start, self.mini_stop, self.mini_snip,
                  self.mini_dock, self.mini_expand, self.mini_pin):
            row.addWidget(w)
        self.mini.setFixedHeight(38)
        self.mini.mini_stats = self.mini_stats
        self.mini.mini_led = self.mini_led
        self.mini.sync_width()
        self.mini_start.clicked.connect(self._mini_toggle)
        self.mini_stop.clicked.connect(self.on_stop)
        self.mini_snip.clicked.connect(self._snip_hotkey)
        self.mini_expand.clicked.connect(self.enter_full)
        self.mini_pin.clicked.connect(self._toggle_pin)

    def _mini_toggle(self) -> None:
        """主键合一：待机→开始，运行→暂停，暂停→继续。停止交给右侧方形键。"""
        if self._started:
            self.on_pause()
        else:
            self.on_start()

    def _snip_hotkey(self) -> None:
        """功能条/全局热键/文本页共用入口。真正藏窗由 Lens 发 capture_begin 驱动。"""
        self.lens.start_capture()

    def _toggle_hover(self, checked: bool) -> None:
        """设置页 / 托盘共用：持久化开关并同步两处勾选，阻断信号回声。"""
        on = bool(checked)
        self.cfg["hover_enabled"] = on
        save_config(self.cfg)
        self.hover.set_enabled(on)
        for box in (getattr(self, "hover_check", None),
                    getattr(self, "tray_hover", None)):
            if box is None:
                continue
            box.blockSignals(True)
            box.setChecked(on)
            box.blockSignals(False)
        if on:
            self._show_hint(
                "悬停取词已开启：停在标准控件文字上 250 ms 即译；"
                "纯像素画面请用 Ctrl+Alt+Q 框选。", "ok", source="hover")

    # ---- 屏幕阅读：① 膜 / ② 事件通道 / ④ 监督环 ----
    def _sync_events_channel(self) -> None:
        """② 不做独立开关：它是膜的自动跟随依赖，谁需要谁拉起。"""
        want = (bool(self.cfg.get("peek_enabled"))
                or bool(self.cfg.get("supervisor_enabled")))
        if want:
            self.watcher.start()
            self.events_state.setText("事件通道：运行中（UIA 订阅，空闲 CPU 0%）")
        else:
            self.watcher.stop()
            self.events_state.setText("事件通道：待机（空闲 CPU 0%）")

    def _on_focus_event(self, hwnd: int) -> None:
        if self.cfg.get("peek_enabled") or self.cfg.get("supervisor_enabled"):
            self.events_state.setText(f"事件通道：运行中 · 当前窗口 #{hwnd}")
        if self.cfg.get("supervisor_enabled"):
            self.supervisor.trigger(hwnd)

    def _sync_peek_widgets(self) -> None:
        on = bool(self.cfg.get("peek_enabled", False))
        self.peek_check.blockSignals(True)
        self.peek_check.setChecked(on)
        self.peek_check.blockSignals(False)
        self._sync_tray_menu()

    def _toggle_peek(self, checked: bool) -> None:
        on = bool(checked)
        self.cfg["peek_enabled"] = on
        save_config(self.cfg)
        self.peek.set_enabled(on)
        if not on and self.study_page.click_check.isChecked():
            self.study_page.click_check.setChecked(False)
        self._sync_events_channel()
        self._sync_tray_menu()

    def _toggle_peek_mode(self, idx: int) -> None:
        mode = "native" if idx == 0 else "ruby"
        self.cfg["peek_mode"] = mode
        save_config(self.cfg)
        self.peek.mem.mode = mode
        self.peek.mem.update()

    def _skins(self) -> list[str]:
        return ["slip", "glass", "minimal"]

    def _toggle_overlay_skin(self, idx: int) -> None:
        """覆盖贴条皮肤：落盘 + 立刻重绘（不需要重启会话）。"""
        skins = self._skins()
        skin = skins[max(0, min(len(skins) - 1, idx))]
        self.cfg["overlay_skin"] = skin
        save_config(self.cfg)
        self.overlay.skin = skin
        self.overlay.update()

    def _toggle_supervisor(self, checked: bool) -> None:
        on = bool(checked)
        self.cfg["supervisor_enabled"] = on
        save_config(self.cfg)
        self.supervisor.set_enabled(on)
        self._sync_events_channel()
        if not on:
            self.sup_state.setText("未启用")

    # ---- 触发键改键 ----
    def _sync_trigger_btn(self) -> None:
        tr = self.peek.trigger()
        name = trigger_label(tr)
        self.trigger_btn.setText(name)
        self.peek_check.setText(f"翻译膜（按住{name}译整屏，松开淡出）")
        tray = getattr(self, "tray_peek", None)
        if tray is not None:
            tray.setText(f"翻译膜（按住{name}）")

    def _start_trigger_capture(self) -> None:
        if self.peek.capturing():          # 再点一次 = 取消
            self._cancel_capture()
            return
        self._capture_seq = getattr(self, "_capture_seq", 0) + 1
        self.trigger_btn.setText("按下任意键…（点此取消）")
        self.peek.begin_capture()
        QTimer.singleShot(8000, lambda: self._cancel_capture(
            getattr(self, "_capture_seq", 0)))

    def _cancel_capture(self, seq=None) -> None:
        if seq is not None and seq != getattr(self, "_capture_seq", 0):
            return                          # 上一轮的定时器，作废
        if self.peek.capturing():
            self.peek.end_capture()
        self._sync_trigger_btn()

    def _on_trigger_captured(self, tr: dict) -> None:
        self._capture_seq = getattr(self, "_capture_seq", 0) + 1   # 作废挂起的超时
        tr = self.peek.set_trigger(tr)
        self.cfg["peek_trigger"] = tr
        save_config(self.cfg)
        self._sync_trigger_btn()
        name = trigger_label(tr)
        if tr["kind"] == "key" and (0x30 <= tr["vk"] <= 0x39 or 0x41 <= tr["vk"] <= 0x5A):
            self._show_hint(f"已设为 {name}：这个键打字时会频繁误触，"
                            f"建议换功能键或鼠标侧键", "warn", source="peek")
        else:
            self._show_hint(f"触发键已改为：{name}", "ok", source="peek")

    def enter_mini(self) -> None:
        self.hide()
        self._fit_mini_to_screen()
        self.dock.resume(True)
        self.mini.raise_()
        self.dock.bar.raise_()
        self._sync_buttons()
        self._sync_pin_button()
        self._sync_tray_menu()
        self._save_mini_state()

    def enter_full(self) -> None:
        self._save_mini_state()
        self.dock.suspend()
        self.mini.hide()
        self._sync_pin_button()
        self.show()
        self.raise_()
        self.activateWindow()
        self._sync_tray_menu()

    def start(self) -> None:
        if self.cfg.get("start_in_mini", False):
            self.enter_mini()
        else:
            self.show()
        # 预热放到第一帧之后。这三件事（OCR 会话、本地 NMT、多语引擎）在
        # __init__ 里跑时窗口还没 paint，一开就吃掉 3.5 GB 内存与几秒 GIL，
        # 用户看到的就是「双击没反应 / 打开就卡死」。拖 0.6s 不耽误任何功能：
        # 引擎状态行本来就是异步刷的。
        QTimer.singleShot(600, self._warm_up)

    def _warm_up(self) -> None:
        threading.Thread(target=warm_ocr, daemon=True).start()
        self._autoload_model()
        # 主场景 en+ja：后台预热多语引擎，第一条日语不卡在加载上
        threading.Thread(target=self.service.warm_multi, daemon=True).start()

    def _mini_screen(self) -> QRect:
        scr = QGuiApplication.screenAt(self.mini.geometry().center())
        if scr is None:
            scr = QGuiApplication.primaryScreen()
        return scr.availableGeometry()

    def _fit_mini_to_screen(self) -> None:
        x, y = clamp_xy(self.mini.x(), self.mini.y(), self.mini.size(),
                        self._mini_screen(), margin=8)
        if (x, y) != (self.mini.x(), self.mini.y()):
            self.mini.move(x, y)

    def _restore_mini_state(self) -> None:
        """启动时把位置/形态恢复成一致状态，不主动显示窗口。"""
        st = resolve_state(self.cfg, self.mini.size(), self._mini_screen())
        self.mini.move(st.x, st.y)
        collapsed = st.state != DOCKED if st.edge else True
        self.dock.set_state(st.edge, collapsed, st.pinned)
        self.dock.bar.set_pinned(st.pinned)

    def _on_dock_changed(self) -> None:
        self._sync_pin_button()
        self._sync_tray_menu()
        self._save_mini_state()

    def _save_mini_state(self) -> None:
        if hasattr(self, "_mini_save_t"):
            self._mini_save_t.start()

    def _save_mini_state_now(self) -> None:
        if hasattr(self, "_mini_save_t"):
            self._mini_save_t.stop()
        pos = self.mini.pos()
        edge = self.dock.edge or ""
        state = self.dock.state()
        self.cfg.update({
            "mini_x": int(pos.x()),
            "mini_y": int(pos.y()),
            "mini_edge": edge,
            "mini_state": state,
            "mini_pin": bool(self.dock.pinned),
        })
        save_config(self.cfg)

    def _sync_pin_button(self) -> None:
        if not hasattr(self, "mini_pin"):
            return
        was = self.mini_pin.isVisible()
        show = bool(self.mini.isVisible() and self.dock.edge
                    and self.dock.expanded)
        self.mini_pin.setVisible(show)
        if show != was:
            self.mini.sync_width()
            self.dock.reposition_expanded()
            if not (self.dock.edge and self.dock.expanded):
                self._fit_mini_to_screen()
        self.mini_pin.setIcon(glyphs.icon(
            "pin", ACCENT if self.dock.pinned else INK_DIM, 15))
        self.mini_pin.setToolTip("取消固定" if self.dock.pinned else "固定展开（不自动收缩）")
        self.mini_pin.setProperty("active", "true" if self.dock.pinned else "false")
        self._repolish(self.mini_pin)

    def _toggle_pin(self) -> None:
        self.dock.set_pinned(not self.dock.pinned)

    def _set_mini_error(self, text: str, detail: str = "",
                        source: str = "hint") -> None:
        self._mini_error = {"text": text, "detail": detail or text}
        self._mini_error_source = source
        self._sync_mini_state()

    def _clear_mini_error(self, source: str | None = None) -> None:
        if self._mini_error is None:
            return
        if source is not None and source != self._mini_error_source:
            return
        self._mini_error = None
        self._mini_error_source = ""
        self._sync_mini_state()

    def _sync_mini_state(self) -> None:
        """功能条唯一状态源：错误优先，其次是运行/暂停/待机 + 目标标题。"""
        if not hasattr(self, "mini_stats"):
            return
        if self._mini_error is not None:
            kind = "error"
            status = self._mini_error["text"]
            detail = self._mini_error["detail"]
            if self._mini_error_source == "target":
                target = "点此选窗"
            else:
                target = self._target_title or "点此查看"
        else:
            kind = "idle"
            status = "待机"
            detail = ""
            target = self._target_title or "未选择窗口"
            paused = self.pause_btn.text() == "恢复"
            if self._started:
                kind = "pause" if paused else "run"
                status = "已暂停" if paused else "运行中"
                if self._regions:
                    status += f" · {self._regions} 处"
        self.mini.apply_status(kind, status, target, detail)
        self._sync_pin_button()

    def _on_mini_error_clicked(self) -> None:
        self._reveal_hint()

    def _reveal_hint(self) -> None:
        self.enter_full()
        idx = self.tabs.index_of(self.live_page)   # 页签外层是 Column，不能直接 indexOf
        if idx >= 0:
            self.tabs.setCurrentIndex(idx)
        if self._mini_error_source == "target":
            self.window_combo.setFocus()
        self.raise_()
        self.activateWindow()

    # ---------------- 目标窗口 ----------------
    def _sync_target(self) -> None:
        idx = self.window_combo.currentIndex()
        if 0 <= idx < len(self._windows):
            title = self._windows[idx].title.strip()
            self._target_title = title or self._windows[idx].label
        else:
            self._target_title = ""
        self._sync_mini_state()

    # ---------------- 托盘 / 启动形态 ----------------
    def _tray_icon(self) -> QIcon:
        path = ROOT / "extension" / "icons" / "icon32.png"
        if path.exists():
            ic = QIcon(str(path))
            if not ic.isNull():
                return ic
        pm = QPixmap(32, 32)
        pm.fill(Qt.transparent)
        p = QPainter(pm)
        p.setRenderHint(QPainter.Antialiasing, True)
        p.setPen(Qt.NoPen)
        p.setBrush(QColor(ACCENT))
        p.drawRoundedRect(QRectF(1, 1, 30, 30), 8, 8)
        p.setPen(QColor("#FBF3F0"))
        for y in (11, 16, 21):
            p.drawLine(QPoint(8, y), QPoint(24, y))
        p.end()
        return QIcon(pm)

    def _build_tray(self) -> None:
        self.tray = None
        self.tray_menu = None
        if not QSystemTrayIcon.isSystemTrayAvailable():
            return
        self.tray = QSystemTrayIcon(self._tray_icon(), self)
        self.tray.setToolTip("transE · 实时屏幕翻译")
        menu = QMenu()
        self.tray_toggle = QAction("显示功能条", menu)
        self.tray_toggle.triggered.connect(self._toggle_mini_visible)
        self.tray_full = QAction("展开主窗", menu)
        self.tray_full.triggered.connect(self.enter_full)
        self.tray_snip = QAction("框选翻译 (Ctrl+Alt+Q)", menu)
        self.tray_snip.triggered.connect(self._snip_hotkey)
        self.tray_hover = QAction("悬停取词翻译", menu)
        self.tray_hover.setCheckable(True)
        self.tray_hover.setChecked(bool(self.cfg.get("hover_enabled", False)))
        self.tray_hover.toggled.connect(self._toggle_hover)
        self.tray_peek = QAction("翻译膜（按住右Ctrl）", menu)
        self.tray_peek.setCheckable(True)
        self.tray_peek.setChecked(bool(self.cfg.get("peek_enabled", False)))
        self.tray_peek.toggled.connect(self._toggle_peek_tray)
        self.tray_learn = QAction("学习模式（点词查词典）", menu)
        self.tray_learn.setCheckable(True)
        self.tray_learn.setChecked(bool(self.cfg.get("learning_enabled", False)))
        self.tray_learn.toggled.connect(self._toggle_learn_tray)
        self.tray_start_mini = QAction("启动即功能条", menu)
        self.tray_start_mini.setCheckable(True)
        self.tray_start_mini.setChecked(bool(self.cfg.get("start_in_mini", False)))
        self.tray_start_mini.toggled.connect(self.on_start_mini_changed)
        self.tray_quit = QAction("退出", menu)
        self.tray_quit.triggered.connect(self._quit)
        menu.addAction(self.tray_toggle)
        menu.addAction(self.tray_full)
        menu.addAction(self.tray_snip)
        menu.addAction(self.tray_hover)
        menu.addAction(self.tray_peek)
        menu.addAction(self.tray_learn)
        menu.addAction(self.tray_start_mini)
        menu.addSeparator()
        menu.addAction(self.tray_quit)
        self.tray_menu = menu
        self.tray.setContextMenu(menu)
        self.tray.activated.connect(self._on_tray_activated)
        self.tray.show()

    def _on_tray_activated(self, reason) -> None:
        if reason == QSystemTrayIcon.DoubleClick:
            self.enter_full()

    def _quit(self) -> None:
        """托盘退出：主窗可能本来就隐藏，close() 不一定触发 lastWindowClosed。"""
        self.close()
        app = QApplication.instance()
        if app is not None:
            app.quit()

    def _sync_tray_menu(self) -> None:
        if getattr(self, "tray", None) is None:
            return
        mini_on = self.mini.isVisible() or self.dock.bar.isVisible()
        self.tray_toggle.setText("隐藏功能条" if mini_on else "显示功能条")
        self.tray_start_mini.blockSignals(True)
        self.tray_start_mini.setChecked(bool(self.cfg.get("start_in_mini", False)))
        self.tray_start_mini.blockSignals(False)
        self.tray_hover.blockSignals(True)
        self.tray_hover.setChecked(bool(self.cfg.get("hover_enabled", False)))
        self.tray_hover.blockSignals(False)
        self.tray_peek.blockSignals(True)
        self.tray_peek.setChecked(bool(self.cfg.get("peek_enabled", False)))
        self.tray_peek.blockSignals(False)
        self.tray_learn.blockSignals(True)
        self.tray_learn.setChecked(bool(self.cfg.get("learning_enabled", False)))
        self.tray_learn.blockSignals(False)

    def on_start_mini_changed(self, checked: bool) -> None:
        self.cfg["start_in_mini"] = bool(checked)
        save_config(self.cfg)
        self.start_mini_check.blockSignals(True)
        self.start_mini_check.setChecked(bool(checked))
        self.start_mini_check.blockSignals(False)
        self._sync_tray_menu()

    def _toggle_mini_visible(self) -> None:
        if self.mini.isVisible() or self.dock.bar.isVisible():
            self._save_mini_state()
            self.dock.suspend()
            self.mini.hide()
            self._sync_pin_button()
        else:
            self.enter_mini()
        self._sync_tray_menu()

    def _focus_main(self) -> None:
        """跨进程唤起时只靠 activateWindow 常被 Windows 前台锁吃掉，
        再走一次附着前台线程的原生聚焦。"""
        self.raise_()
        self.activateWindow()
        try:
            focus_window(int(self.winId()))
        except Exception:
            pass

    def reveal(self) -> None:
        """第二次启动/托盘唤起：露脸并聚焦；贴边形态保留，供再缩回。"""
        if self.isVisible():
            if self.isMinimized():
                self.showNormal()
            self._focus_main()
        elif self.mini.isVisible() or self.dock.bar.isVisible():
            # 功能条是置顶且不抢焦点的工具窗，单纯 raise 用户看不出反应；
            # 展开主窗才算「第二次启动有回应」，贴边记忆仍保留。
            self.enter_full()
            self._focus_main()
        elif self.cfg.get("start_in_mini", False):
            self.enter_mini()
        else:
            self.show()
            self._focus_main()
        if getattr(self, "tray", None) is not None:
            self.tray.show()
        self._sync_tray_menu()

    def _sync_buttons(self) -> None:
        paused = self.pause_btn.text() == "恢复"
        for start, pause, stop in (
            (self.start_btn, self.pause_btn, self.stop_btn),
        ):
            start.setEnabled(not self._started)
            pause.setEnabled(self._started)
            stop.setEnabled(self._started)
            pause.setText("恢复" if paused else "暂停")
        # 功能条：主键合一（开始/暂停/继续），停止单独用方形键，不重复表达同一件事
        running = self._started
        self.mini_start.setText(
            "继续" if (running and paused) else ("暂停" if running else "开始"))
        self.mini_start.setIcon(glyphs.icon(
            "pause" if (running and not paused) else "play", "#FBF3F0", 12))
        self.mini_start.setToolTip(
            "恢复运行" if (running and paused) else
            ("暂停（译文保留）" if running else "开始实时翻译"))
        self.mini_stop.setEnabled(running)
        self._sync_mini_state()

    def _build_live_tab(self) -> QWidget:
        page = QWidget()
        page.setObjectName("page")
        self.live_page = page
        outer = QVBoxLayout(page)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)

        body = QWidget()
        lay = QVBoxLayout(body)
        lay.setContentsMargins(22, 18, 22, 18)
        lay.setSpacing(0)

        # —— 抬头：眉标 + 字标 + 状态胶囊 ——
        lay.addWidget(eyebrow("实时字幕", "LIVE"))
        lay.addWidget(vspace(4))
        head = QHBoxLayout()
        head.setSpacing(10)
        head.addWidget(label("transE", "display"))
        head.addStretch(1)
        self.start_mini_check = QCheckBox("启动即功能条")
        self.start_mini_check.setToolTip("下次启动直接显示功能条；也可从托盘菜单切换")
        self.start_mini_check.setChecked(bool(self.cfg.get("start_in_mini", False)))
        head.addWidget(self.start_mini_check)
        self.mini_btn = QPushButton("功能条")
        self.mini_btn.setObjectName("ghost")
        self.mini_btn.setToolTip("缩小成置顶功能条（保留状态与动作键）；可贴边吸附、pin 固定")
        self.mini_btn.clicked.connect(self.enter_mini)
        head.addWidget(self.mini_btn)
        self.pill = StatusPill("待机")
        head.addWidget(self.pill, 0, Qt.AlignVCenter)
        lay.addLayout(head)
        lay.addWidget(vspace(12))
        lay.addWidget(hairline())
        lay.addWidget(vspace(16))

        # —— 01 目标：选窗口、定语言与场景 ——
        s1 = Section("01", "目标", "TARGET")
        s1.add(label("目标窗口", "rowlabel"))
        s1.gap(6)
        r1 = QHBoxLayout()
        r1.setSpacing(8)
        self.window_combo = QComboBox()
        r1.addWidget(self.window_combo, 1)
        self.refresh_btn = QPushButton("刷新")
        self.refresh_btn.setObjectName("ghost")
        self.refresh_btn.setFixedWidth(58)
        r1.addWidget(self.refresh_btn)
        s1.add_layout(r1)
        s1.gap(10)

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
        s1.add_layout(r2)

        s1.gap(8)
        self.scene_note = label("", "faint")
        self.scene_note.setWordWrap(True)
        self.scene_note.setContentsMargins(0, 0, 0, 0)
        s1.add(self.scene_note)
        self._sync_scene_note()
        lay.addWidget(s1)
        lay.addWidget(vspace(18))

        # —— 02 引擎：换引擎、两个取词开关、当前状态 ——
        s2 = Section("02", "引擎", "ENGINE")
        r3 = QHBoxLayout()
        r3.setSpacing(8)
        self.engine_combo = QComboBox()
        r3.addWidget(self.engine_combo, 1)
        self.reload_engine_btn = QPushButton("重载")
        self.reload_engine_btn.setObjectName("ghost")
        self.reload_engine_btn.setFixedWidth(54)
        r3.addWidget(self.reload_engine_btn)
        s2.add_layout(r3)

        s2.gap(11)
        self.glossary_check = QCheckBox("术语词表优先")
        self.glossary_check.setChecked(bool(self.cfg["glossary_first"]))
        s2.add(self.glossary_check)
        gnote = label("界面用语直接命中词表，准确且 0ms；模型只处理词表覆盖不到的句子。", "faint")
        gnote.setWordWrap(True)
        gnote.setContentsMargins(21, 1, 0, 0)
        s2.add(gnote)

        s2.gap(9)
        self.hover_check = QCheckBox("悬停取词翻译")
        self.hover_check.setChecked(bool(self.cfg.get("hover_enabled", False)))
        self.hover_check.setToolTip(
            "鼠标在同一处停留 250 ms 即译，浮卡不抢焦点。只读标准控件的文本；"
            "游戏 / 图片等纯像素画面请用 Ctrl+Alt+Q 框选（不做 OCR 兜底）。")
        s2.add(self.hover_check)
        hnote = label("鼠标停留即译，浮卡不抢焦点；纯像素画面请用框选。", "faint")
        hnote.setWordWrap(True)
        hnote.setContentsMargins(21, 1, 0, 0)
        s2.add(hnote)

        s2.gap(11)
        self.engine_state = label("未加载本地模型", "meta")
        self.engine_state.setWordWrap(True)
        s2.add(self.engine_state)

        # 内存告急时才有内容；平时是空标签，不占版式
        self.mem_note = label(
            "语音预热也已跳过。关掉占内存的程序后点「重载」，或重启本程序。", "meta")
        self.mem_note.setWordWrap(True)
        self.mem_note.setVisible(False)
        s2.add(self.mem_note)
        lay.addWidget(s2)
        lay.addWidget(vspace(18))

        # —— 03 屏幕阅读：翻译膜 + 覆盖贴条 + 语境监督环 ——
        s3 = Section("03", "屏幕阅读", "SCREEN")
        self.peek_check = QCheckBox("翻译膜（按住右 Ctrl 译整屏，松开淡出）")
        self.peek_check.setChecked(bool(self.cfg.get("peek_enabled", False)))
        s3.add(self.peek_check)

        s3.gap(9)
        rowp = QHBoxLayout()
        rowp.setSpacing(8)
        rowp.addWidget(label("呈现", "faint"))
        self.peek_mode = QComboBox()
        self.peek_mode.addItems(["原生覆盖", "行间注"])
        self.peek_mode.setCurrentIndex(
            0 if self.cfg.get("peek_mode", "native") == "native" else 1)
        rowp.addWidget(self.peek_mode)
        self.peek_now = QPushButton("译一次")
        self.peek_now.setObjectName("ghost")
        rowp.addWidget(self.peek_now)
        rowp.addStretch(1)
        s3.add_layout(rowp)

        s3.gap(6)
        rowt = QHBoxLayout()
        rowt.setSpacing(8)
        rowt.addWidget(label("触发", "faint"))
        self.trigger_btn = QPushButton(trigger_label(self.cfg.get("peek_trigger")))
        self.trigger_btn.setObjectName("ghost")
        self.trigger_btn.setToolTip(
            "点击后按下新的触发键：键盘任意键，或鼠标侧键（后退/前进）。"
            "再点一次可取消。")
        rowt.addWidget(self.trigger_btn)
        rowt.addStretch(1)
        s3.add_layout(rowt)

        s3.gap(6)
        pnote = label("膜内按 F8 切换呈现。原生覆盖像中文应用；行间注保留英文原文。"
                      "侧键触发会吞掉后退/前进。", "faint")
        pnote.setWordWrap(True)
        s3.add(pnote)

        s3.gap(12)
        s3.add(hairline(soft=True))
        s3.gap(12)
        rowk = QHBoxLayout()
        rowk.setSpacing(8)
        rowk.addWidget(label("覆盖贴条", "faint"))
        self.skin_combo = QComboBox()
        self.skin_combo.addItems(["替换式", "块底", "只换字"])
        self.skin_combo.setCurrentIndex(
            max(0, self._skins().index(self.cfg.get("overlay_skin", "slip"))
                if self.cfg.get("overlay_skin", "slip") in self._skins() else 0))
        rowk.addWidget(self.skin_combo)
        rowk.addStretch(1)
        s3.add_layout(rowk)
        s3.gap(6)
        knote = label("替换式：盖掉原文、看不出接缝，适合看网页和文档；"
                      "块底：半透明暖炭压在画面上，适合游戏和视频；"
                      "只换字：不铺底，版面一点不动，但底纹一花就很难读。", "faint")
        knote.setWordWrap(True)
        s3.add(knote)

        s3.gap(12)
        self.sup_check = QCheckBox("语境监督环（切换窗口时刷新术语表）")
        self.sup_check.setChecked(bool(self.cfg.get("supervisor_enabled", False)))
        s3.add(self.sup_check)
        self.sup_state = label("未启用", "faint")
        self.sup_state.setWordWrap(True)
        self.sup_state.setContentsMargins(21, 1, 0, 0)
        s3.add(self.sup_state)
        self.events_state = label("事件通道：待机（空闲 CPU 0%）", "faint")
        self.events_state.setContentsMargins(21, 0, 0, 0)
        s3.add(self.events_state)
        lay.addWidget(s3)
        lay.addWidget(vspace(18))

        # —— 04 云端：只有一个开关，裸放不套盒 ——
        s4 = Section("04", "云端", "CLOUD", card=False)
        cl2 = QHBoxLayout()
        cl2.setSpacing(8)
        self.llm_check = QCheckBox("本地引擎不可用时改用云端")
        self.llm_check.setChecked(bool(self.cfg["llm_enabled"]))
        cl2.addWidget(self.llm_check)
        cl2.addStretch(1)
        self.cloud_btn = QPushButton("配置…")
        self.cloud_btn.setObjectName("link")
        self.cloud_btn.setVisible(bool(self.cfg["llm_enabled"]))
        cl2.addWidget(self.cloud_btn)
        s4.add_layout(cl2)
        lay.addWidget(s4)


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
        readout.setContentsMargins(22, 8, 22, 2)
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

    def _show_hint(self, text: str = "", kind: str = "warn",
                   mini_text: str | None = None, source: str = "hint") -> None:
        self.hint.setObjectName(kind)
        self.hint.setStyleSheet("")
        self.hint.setText(text)
        self.hint.setVisible(bool(text))
        self.hint.style().unpolish(self.hint)
        self.hint.style().polish(self.hint)
        if text and kind == "warn":
            short = mini_text or (text[:16] + ("…" if len(text) > 16 else ""))
            self._set_mini_error(short, text, source)
        elif not text:
            self._clear_mini_error("hint")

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
        self.window_combo.currentIndexChanged.connect(self._sync_target)
        self.start_mini_check.toggled.connect(self.on_start_mini_changed)
        self.mini_stats.error_clicked.connect(self._on_mini_error_clicked)

        self.mgr.loading.connect(self.on_engine_loading)
        self.mgr.loaded.connect(self.on_engine_loaded)
        self.mgr.failed.connect(self.on_engine_failed)
        self.mgr.unloaded.connect(self.refresh_engine_combo)

        self.pipeline.items_ready.connect(self.overlay.set_items)
        self.pipeline.stats_ready.connect(self.on_stats)
        self.pipeline.status.connect(self.on_status)
        self.pipeline.warn.connect(self.on_warn)
        self.pipeline.fatal.connect(self.on_fatal)
        self.pipeline.geometry_changed.connect(self.on_geometry)

        # 框选翻译（Lens）：主窗在框选前让位，结果面板关闭后再恢复
        self.text_page.request_lens.connect(self._snip_hotkey)
        self.lens.capture_begin.connect(self._hide_for_snip)
        self.lens.capture_end.connect(self._restore_after_snip)
        self.hover_check.toggled.connect(self._toggle_hover)
        self.peek_check.toggled.connect(self._toggle_peek)
        self.peek_mode.currentIndexChanged.connect(self._toggle_peek_mode)
        self.skin_combo.currentIndexChanged.connect(self._toggle_overlay_skin)
        self.peek_now.clicked.connect(lambda: self.peek.refresh(manual=True))
        self.trigger_btn.clicked.connect(self._start_trigger_capture)
        self.peek.captured.connect(self._on_trigger_captured)
        self.sup_check.toggled.connect(self._toggle_supervisor)
        self.supervisor.status.connect(self.sup_state.setText)
        self.watcher.focus_changed.connect(self._on_focus_event)
        self.study_page.click_check.toggled.connect(lambda _: self._sync_tray_menu())

    # ---------------- 全局热键 ----------------
    def _setup_hotkeys(self) -> None:
        """Ctrl+Alt+Space 开关收音，Ctrl+Alt+S 开关字幕，Ctrl+Alt+Q 截图翻译。

        热键在游戏里也必须有效，所以注册在系统层而不是窗口内；
        组合被别的软件占用时逐个报出来，不能让前一个失败把后面的也短路掉。
        """
        self.hotkeys = GlobalHotkey()
        self.hotkeys.triggered.connect(self._on_hotkey)
        app = QApplication.instance()
        if app is not None:
            app.installNativeEventFilter(self.hotkeys)
        mods = MOD_CONTROL | MOD_ALT
        entries = (
            (1, mods, VK_SPACE, "Ctrl+Alt+Space"),
            (2, mods, VK_S, "Ctrl+Alt+S"),
            (3, mods, VK_Q, "Ctrl+Alt+Q"),
        )
        failed: list[str] = []
        for hid, m, vk, name in entries:
            if not self.hotkeys.register(hid, m, vk):
                failed.append(name)
        self._hotkey_ok = not failed
        if "Ctrl+Alt+Space" in failed:
            self.voice_page.show_notice(
                "全局热键 Ctrl+Alt+Space 被其他程序占用，先用页面上的按钮开始收听。", "warn")
        if failed:
            self._show_hint(
                "全局热键被占用：" + "、".join(failed)
                + "。可用页面或功能条上的按钮。",
                "warn", mini_text="热键被占用", source="hotkey")

    def _on_hotkey(self, hid: int) -> None:
        try:
            if hid == 1:
                self.voice_page.toggle()
            elif hid == 2:
                self.voice_page.toggle_subtitle()
            elif hid == 3:
                self._snip_hotkey()
        except Exception as exc:
            self._show_hint(f"热键处理失败：{exc}", "warn")

    # ---------------- 截图翻译的藏窗/还窗 ----------------
    def _hide_for_snip(self) -> None:
        """冻结底图之前先把自己藏掉，截图里才不会有控制面板/功能条。"""
        # 结果卡还开着时再按一次热键：此刻自己的窗口已经是隐藏态，不能拿
        # 这个中间态覆盖第一次框选前记下的形态，否则最后关闭卡片回不到原样。
        if getattr(self, "_snip_prev", None) is None:
            self._snip_prev = {
                "main": self.isVisible(),
                "mini": self.mini.isVisible(),
                "bar": self.dock.bar.isVisible(),
                "minimized": self.isMinimized(),
                "overlay": self.overlay.isVisible(),
            }
        self.dock.suspend()
        self.mini.hide()
        # 实时覆盖层也是自己的窗口：框选时必须一起让位，否则译文会连同
        # 原界面一起被截进选区，识别出一堆自家文字。
        self.overlay.hide()
        self.hide()

    def _restore_after_snip(self, restore: bool) -> None:
        if not restore:
            return
        prev = getattr(self, "_snip_prev", None)
        self._snip_prev = None
        if prev is None:
            if not self.isVisible() and not self.mini.isVisible():
                self.enter_mini()
            return
        if prev["main"]:
            self.show()
            if prev["minimized"]:
                self.showMinimized()
            else:
                self.raise_()
                self.activateWindow()
        elif prev["mini"] or prev["bar"]:
            self.enter_mini()
        else:
            # 启动后被整个藏起来的情况（没有主窗也没有功能条）：给一个可点的入口
            self.enter_mini()
        if prev.get("overlay") and self._started:
            # 实时翻译还在跑：把覆盖层放回原位，位置由 on_geometry 维护
            self.overlay.show()
            self.overlay.raise_()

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
        # 本地 NMT 常驻 0.6–1.5 GB。提交余量不够就明说，别硬上——
        # 抢不到时是原生 abort，用户只看到窗口一闪。
        if self._commit_mb < MODEL_MIN_MB:
            self.engine_state.setText(
                f"可用内存只剩 {self._commit_mb} MB，本地模型暂不自动加载。")
            if hasattr(self, "mem_note"):
                self.mem_note.show()
            return
        mid = self.cfg.get("local_model") or ""
        spec = by_id(mid) if mid else None
        if spec is None or not spec.installed:
            best = self._preferred_default()
            if best is not None:
                mid = best.id
            else:
                self.engine_state.setText(
                    "还没有本地翻译模型。到「模型」页下载一个，即可全程离线翻译。")
                return
        self.mgr.load_async(mid)

    def _preferred_default(self):
        """没有显式选择时挑默认引擎。

        有 NVIDIA 卡时优先 llama_server 批量模型：CUDA 一次能吞整屏 40+ 行
        （实测 0.2–0.8s），而"速度优先"会选中 CPU 版 ONNX——它整屏要 3s 以上。
        没卡就退回原来的速度优先，别让用户白等 NLLB。
        """
        pair = (self.cfg["source_lang"], self.cfg["target_lang"])
        try:
            from .models.llama_server import backends
            cands = backends()
            if cands and cands[0][0] == "cuda":
                gpu = [m for m in for_pair(*pair)
                       if m.installed and not m.builtin and m.runtime == "llama_server"]
                if gpu:
                    return max(gpu, key=lambda m: (m.quality, m.speed))
        except Exception:
            pass
        return self.mgr.best_for(*pair)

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
            self.tabs.setCurrentIndex(self.tabs.index_of(self.models_page))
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
        self._clear_mini_error("engine")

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
        self._clear_mini_error("engine")

    def on_engine_failed(self, msg: str) -> None:
        self.service.primary = self._build_cloud()
        self.engine_state.setObjectName("warn")
        self.engine_state.setText(msg)
        self._repolish(self.engine_state)
        self.refresh_engine_combo()
        self._show_hint(msg, "warn", mini_text="引擎加载失败", source="engine")

    @staticmethod
    def _repolish(w) -> None:
        w.style().unpolish(w)
        w.style().polish(w)

    # ---------------- 动作 ----------------
    def refresh_windows(self) -> None:
        # 按 PID 排掉本进程的窗口。按标题猜会误伤同名的别的窗口，
        # 而且构造时窗口还没 show，枚举不到自己——等用户点刷新它就冒出来了。
        old_hwnd = None
        idx = self.window_combo.currentIndex()
        if 0 <= idx < len(self._windows):
            old_hwnd = self._windows[idx].hwnd
        self._windows = win32.list_windows(exclude_pid=os.getpid())
        self.window_combo.clear()
        for w in self._windows:
            self.window_combo.addItem(w.label)
        if old_hwnd is not None:
            for i, w in enumerate(self._windows):
                if w.hwnd == old_hwnd:
                    self.window_combo.setCurrentIndex(i)
                    break
        if not self._windows:
            self._show_hint("没有找到可用窗口，先把目标窗口还原出来再点刷新。")
        self._sync_target()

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
        if self._started:
            return
        idx = self.window_combo.currentIndex()
        if idx < 0 or idx >= len(self._windows):
            self._show_hint("先选一个窗口。", "warn",
                            mini_text="未选择窗口", source="target")
            return
        info = self._windows[idx]
        rect = win32.get_window_rect(info.hwnd)
        if rect is None:
            # 窗口列表可能是几分钟前刷的；目标关了就先刷新一次，
            # 原 hwnd 还在就继续，找不到才让用户重选。
            self.refresh_windows()
            info = next((w for w in self._windows if w.hwnd == info.hwnd), None)
            if info is not None:
                rect = win32.get_window_rect(info.hwnd)
        if info is None or rect is None:
            self._show_hint("目标窗口已关闭，请重新选一个窗口。", "warn",
                            mini_text="目标已关闭", source="target")
            return
        info = win32.WindowInfo(info.hwnd, info.title, rect)
        self._clear_mini_error()

        # rect 是物理像素：screenAt 只认逻辑坐标，缩放屏上右下角的物理中心
        # 会落到逻辑范围外返回 None，多屏时选错屏 → dpr 错 → 覆盖层错位。
        screen = screen_at_physical(
            int(rect[0] + rect[2] / 2), int(rect[1] + rect[3] / 2))
        dpr = screen.devicePixelRatio() if screen else 1.0
        if dpr <= 0:
            dpr = 1.0

        x, y, w, h = rect
        self.overlay.setGeometry(QRect(int(x / dpr), int(y / dpr),
                                       int(w / dpr), int(h / dpr)))
        self.overlay.show()
        self.overlay.raise_()

        self.service.primary = self.mgr.engine or self._build_cloud()
        self.pipeline.set_target_lang(self.cfg["target_lang"])
        self.pipeline.set_scene(self.cfg["scene"])
        self.pipeline.start(info.hwnd, dpr)

        self._started = True
        self._regions = 0
        self.pause_btn.setText("暂停")
        self._sync_buttons()
        self._sync_target()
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
                "请把游戏画面模式改成「无边框窗口」或「窗口化全屏」。",
                "warn", mini_text="全屏可能看不到覆盖层", source="screen")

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
        self._regions = 0
        if self._mini_error_source in ("target", "screen", "fatal", "hint"):
            self._clear_mini_error(self._mini_error_source)
        self._sync_buttons()
        self.pill.set_state("idle", "待机")
        for k in ("帧率", "差分", "OCR", "区域", "命中", "引擎"):
            self.stat_grid.set(k, "—")
            self.mini_stats.set(k, "—")

    def on_geometry(self, x: int, y: int, w: int, h: int, dpr: float) -> None:
        # 目标窗口可能被拖到另一块缩放不同的显示器：dpr 不能停在 start 那一刻。
        scr = screen_at_physical(x + w // 2, y + h // 2)
        if scr is not None:
            d = float(scr.devicePixelRatio() or 1.0)
            if d != dpr:
                dpr = d
                self.pipeline.set_dpr(dpr)
        self.overlay.setGeometry(QRect(int(x / dpr), int(y / dpr),
                                       int(w / dpr), int(h / dpr)))
        self.overlay.raise_()

    def on_stats(self, s: dict) -> None:
        eng = str(s.get("engine", "-"))
        eng = eng.replace("glossary+", "").replace("local:", "")
        eng = eng.replace("opus-mt-en-zh-", "opus-").replace("nllb-200-600m-", "nllb-")
        if eng == "cache":
            eng = "缓存"
        self._regions = int(s.get("regions", 0) or 0)
        for grid in (self.stat_grid, self.mini_stats):
            grid.set("帧率", f"{s['fps']:.1f}")
            grid.set("差分", f"{s['diff_ms']:.2f}ms")
            grid.set("OCR", f"{s['ocr_calls']}")
            grid.set("区域", f"{s['regions']}")
            grid.set("命中", f"{s['cache_hit']:.0f}%")
            grid.set("引擎", eng)
        self._sync_mini_state()

    def on_status(self, msg: str) -> None:
        # 正常进度回来就把流水线留下的错误撤掉：否则一次瞬时异常（目标窗口
        # 短暂消失、PrintWindow 偶发失败）会让功能条一直挂着红灯，直到重启
        self._clear_mini_error("pipeline")
        self._show_hint(msg, "ok")

    def on_warn(self, msg: str) -> None:
        """流水线报错：用警示样式，别让"引擎已经哑了"显示成一切正常。"""
        now = time.monotonic()
        if msg == self._last_warn and now - self._last_warn_ts < 3.0:
            return                      # 同一句 3 秒内只提示一次
        self._last_warn, self._last_warn_ts = msg, now
        self._show_hint(msg, "warn", source="pipeline")

    def on_fatal(self, msg: str) -> None:
        self.on_stop()
        self._show_hint(msg, "warn", mini_text="翻译已停止", source="fatal")

    # ---------------- 实验功能（第二轮重设计） ----------------
    def _get_vlm(self) -> VlOcrEngine:
        if self._vlm is None:
            self._vlm = VlOcrEngine()
        return self._vlm

    def _on_word_clicked(self, word: str, rect, src: str = "", translated: str = "") -> None:
        """膜上点词 / 滑译短语：词典命中出完整词卡，查不到交给模型后台直译。

        词卡上多一条「本句语境：…」：先用本行译文匹配词典义项（零成本），
        译文意译得对不上时再异步问本地 Qwen，只加建议，不删义项。
        """
        entry = self.lexicon.lookup(word) if self.lexicon.available() else None
        if entry is not None:
            in_vocab = self.study_page._in_vocab(entry["word"])
            gloss, note, pending = self._rank_hint(entry, word, translated)
            # 作废在途的模型直译：点词 A（词典没有，等翻译）之后马上点词 B
            # （词典命中），A 的结果回来时不能把 B 的词卡替换掉。
            self._popup_token += 1
            self._popup_word = entry["word"]
            self._popup_sentence = translated or ""
            self._popup_entry = entry
            self._popup_in_vocab = in_vocab
            # 收藏时把词所在的英文原行留作语境：生词本/导出都会用到，
            # 只存词本身，回看时想不起这个词是在哪句话里遇到的。
            entry["context"] = (src or "").strip()[:200]
            self.word_popup.show_entry_at(entry, rect, in_vocab=in_vocab,
                                          rank_gloss=gloss, rank_note=note,
                                          pending=pending)
            self.study_page.edit.setText(entry["word"])
            if pending:
                self.sense.request(word, translated, entry["senses"])
            return
        self._popup_word = word
        self._popup_sentence = ""
        self._popup_entry = None
        self._popup_token += 1
        token = self._popup_token
        self.study_page.edit.setText(word)
        self.word_popup.show_loading_at(word, rect)
        tgt = self.cfg["target_lang"]
        svc = self.service

        def work():
            try:
                out = svc.translate([word], tgt)
                tr = (out or [""])[0] if out else ""
                err = ""
            except Exception as exc:
                tr, err = "", f"{type(exc).__name__}: {exc}"
            if token == self._popup_token:
                self.popup_text.emit(word, tr if tr != word else "", err)

        threading.Thread(target=work, daemon=True, name="peek-popup").start()

    def _rank_hint(self, entry: dict, word: str, translated: str):
        """返回 (建议义项, 依据, 是否还在等模型)。

        单义项 / 短语 / 没译文都不做：没有排序空间，硬给建议只会添噪。
        """
        senses = entry.get("senses") or []
        if " " in entry["word"] or not translated:
            return "", "", False
        glosses = split_glosses(senses)
        if len(glosses) < 2:          # 单义项没有排序空间
            return "", "", False
        idx, why = pick_gloss(glosses, translated)
        if idx >= 0:
            return glosses[idx], why, False
        if self.sense.available():
            return "", "", True
        return "", "", False

    def _on_sense_ranked(self, word: str, sentence: str, idx: int, gloss: str) -> None:
        """Qwen 兜底回来了：词和句子都对得上才补标，避免旧请求串台。"""
        if idx < 0 or not gloss:
            return
        if word != self._popup_word or sentence != self._popup_sentence:
            return
        if self._popup_entry is None:
            return
        self.word_popup.apply_rank(self._popup_entry, self._popup_in_vocab,
                                   gloss, "本行译文没能直接对上，由本地语境模型判断")

    def _on_popup_text(self, word: str, translation: str, error: str = "") -> None:
        # token 已经拦掉大部分串台；这里再按词核对一次，防未命中分支的
        # 结果落到另一个词的卡上。
        if word != self._popup_word:
            return
        if not self.word_popup.isVisible():
            return
        if error:
            self.word_popup.card.show_message("翻译失败", error)
            return
        self.word_popup.update_text(word, translation or "（没有查到释义）")

    def _on_entry_add(self, entry: dict) -> None:
        added = self.study_page.add_word(entry["word"], save_meaning(entry),
                                         entry.get("context", ""))
        # 浮层的按钮就地切收藏态：原来只弹主窗口提示，卡片仍是「＋ 生词本」，
        # 用户再点一次也没有任何反馈（add 返回 False，又被吞掉）。
        self.word_popup.card.set_saved(True)
        if added:
            self._show_hint(f"已加入生词本：{entry['word']}", "ok")
        else:
            self._show_hint(f"已在生词本：{entry['word']}", "ok")

    def _on_entry_remove(self, word: str) -> None:
        """浮层上「移出生词本」：阅读中误收藏，就地点一下撤销。"""
        self.vocab.remove(word)
        self.word_popup.card.set_saved(False)
        self.study_page.refresh_vocab()
        self._show_hint(f"已移出生词本：{word}", "ok")

    def _on_text_event(self, hwnd: int) -> None:
        # 事件驱动：文本变化时若膜正按住显示则刷新（学习模式常驻不自动刷）。
        # refresh_if_holding 内部限流，一次编辑连发的多条事件只刷一次。
        if self.cfg.get("peek_enabled") and not self.cfg.get("learning_enabled"):
            self.peek.refresh_if_holding()

    def _restore_lab_features(self) -> None:
        # 学习模式隐含膜：先把膜补上，再恢复学习，避免只亮行间注
        if self.cfg.get("learning_enabled") and not self.cfg.get("peek_enabled"):
            self.cfg["peek_enabled"] = True
            save_config(self.cfg)
            self.peek_check.blockSignals(True)
            self.peek_check.setChecked(True)
            self.peek_check.blockSignals(False)
        if self.cfg.get("peek_enabled"):
            self.peek.set_enabled(True)
        if self.cfg.get("supervisor_enabled"):
            self.supervisor.set_enabled(True)
        if self.cfg.get("learning_enabled"):
            self.study_page.set_clicked(True)     # 只同步勾选，副作用在下面统一做
            self.peek.set_learning(True)
        self._sync_events_channel()

    def _toggle_peek_tray(self, on: bool) -> None:
        self.peek_check.setChecked(bool(on))

    def _toggle_learn_tray(self, on: bool) -> None:
        box = self.study_page.click_check
        if box.isChecked() != bool(on):
            box.setChecked(bool(on))      # 走正常信号，副作用交给页面自己处理

    def closeEvent(self, event):  # noqa: N802
        # 每一步独立兜底：前面任一步失败都不能跳过子进程回收，
        # 否则 llama-server 会变成孤儿进程常驻 1.5GB。
        # 回调带名字：以前是一个匿名 lambda 列表，只 except: pass，退出后
        # "进程还在、内存没放"的时候根本不知道是哪一级没关，只能挨个猜。
        # 名字进日志，重启一次看日志就能定位。
        log = get_logger("shutdown")
        try:
            self._save_mini_state_now()
        except Exception:
            log.warning("保存 mini 状态失败", exc_info=True)
        steps = (
            ("hover", lambda: self.hover.shutdown()),
            ("lens", lambda: self.lens.shutdown()),
            ("pipeline", lambda: self.pipeline.stop()),
            ("overlay", lambda: self.overlay.close()),
            ("dock", lambda: self.dock.shutdown()),
            ("mini", lambda: self.mini.hide()),
            ("tray", lambda: self.tray.hide()
             if getattr(self, "tray", None) is not None else None),
            ("hotkeys", lambda: self.hotkeys.unregister_all()
             if getattr(self, "hotkeys", None) is not None else None),
            ("voice_page", lambda: self.voice_page.shutdown()),
            ("files_page", lambda: self.files_page.shutdown()),
            ("bridge", lambda: self.bridge.stop()
             if self.bridge is not None else None),
            ("peek", lambda: self.peek.shutdown()),
            ("watcher", lambda: self.watcher.stop()),
            ("supervisor", lambda: self.supervisor.shutdown()),
            ("lexicon", lambda: self.lexicon.close()),
            ("speaker", lambda: speaker().shutdown()),
            ("vlm", lambda: self._vlm.close()
             if self._vlm is not None else None),
            ("cache", lambda: self.cache.close()),   # SQLite 句柄不关会一直占着 cache.db
            ("engine_manager", lambda: self.mgr.shutdown()),  # llama-server 是子进程
        )
        for name, fn in steps:
            try:
                fn()
            except Exception:
                log.warning("关闭 %s 失败", name, exc_info=True)
        super().closeEvent(event)


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else list(argv)
    # 最早初始化：后面任何一句崩了都得留下现场（写不出来会自己降级）。
    # 冻结版没有控制台，只在真接了终端时才额外打一份到 stderr。
    setup_logging(console=bool(getattr(sys.stderr, "isatty", lambda: False)()))
    log = get_logger("main")
    log.info("启动 transE %s argv=%s", __version__, argv)
    if "--bridge" in argv:
        # 独立桥接：冻结版没有 python.exe，包内 run_bridge.bat 靠这个开关
        # 走和 python -m app.bridge 同一条路。
        from .bridge import main as bridge_main
        return bridge_main()
    win32.set_dpi_awareness()
    app = QApplication(sys.argv)
    app.setApplicationName("transE")
    apply_theme(app)
    guard = SingleInstance()
    if not guard.try_start():
        log.info("已有实例在跑，唤醒后退出")
        return 0
    win = ControlPanel()
    guard.show_requested.connect(win.reveal)
    app.aboutToQuit.connect(guard.close)
    win.start()
    try:
        return app.exec()
    finally:
        guard.close()
        log.info("退出")


if __name__ == "__main__":
    sys.exit(main())
