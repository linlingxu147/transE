"""界面令牌与基础控件。

设计取向：**校样台**。

这个工具做的事是把屏幕上的外文覆盖成中文——本质是「在原文上做批注」，
所以强调色取朱砂（校勘朱笔色），并且只允许出现在两个地方：
主行动按钮、当前页签下的那一笔。其余全部交给墨色与线的明度阶。

底色是带蓝相的冷炭，不用纯黑：覆盖层长期压在游戏画面上，
纯黑会在暗场景里显出一块死板。
"""
from __future__ import annotations

from pathlib import Path

from PySide6.QtCore import Qt
from PySide6.QtGui import QColor, QFont, QPainter, QPalette
from PySide6.QtWidgets import (
    QButtonGroup, QFrame, QGridLayout, QHBoxLayout, QLabel, QPushButton,
    QSizePolicy, QStackedWidget, QVBoxLayout, QWidget,
)

# ---------------------------------------------------------------- 令牌
CANVAS = "#0D0F13"      # 底：冷炭，L≈7，带蓝相
WORLD = "#151920"       # 面板
WORLD_2 = "#1C2129"     # 输入框 / 浮层
LINE = "#272D37"        # 分隔线（比底亮，不是黑边）
LINE_SOFT = "#1E232B"   # 更弱的分隔
INK = "#E4E8EF"         # 主文字（冷白，非纯白）
INK_DIM = "#8B94A3"     # 次要
INK_FAINT = "#5E6673"   # 三级 / 禁用
ACCENT = "#CE4A32"      # 朱砂：主行动 + 当前页签
ACCENT_HOVER = "#DC5A40"
ACCENT_HI = "#E2836A"   # 同色相提亮，只用于失败提示文字

FONT_UI = "Microsoft YaHei UI"
FONT_MONO = "Consolas"

# 字阶：30 / 20 / 15 / 13 / 11。
# display 到 body 跨 2.3×——工具面板挤，不可能每级都拉 1.45×，
# 但顶部这道断崖必须存在，否则整页读起来是平的。
SZ_DISPLAY = 30
SZ_TITLE = 20
SZ_ROW = 15
SZ_BODY = 13
SZ_META = 11

# 图标：不套用现成图标库的默认造型，自己给路径。
# 下拉箭头与勾选标记都画成 SVG 落盘，避免依赖字体字形（offscreen 会渲染成方框）。
_CHEVRON_SVG = (
    '<svg xmlns="http://www.w3.org/2000/svg" width="10" height="6" '
    'viewBox="0 0 10 6"><path d="M1 1.2 5 4.8 9 1.2" fill="none" '
    f'stroke="{INK_DIM}" stroke-width="1.3" stroke-linecap="round" '
    'stroke-linejoin="round"/></svg>'
)
_CHECK_SVG = (
    '<svg xmlns="http://www.w3.org/2000/svg" width="9" height="7" '
    'viewBox="0 0 9 7"><path d="M1 3.4 3.4 5.8 8 1.2" fill="none" '
    f'stroke="{CANVAS}" stroke-width="1.5" stroke-linecap="round" '
    'stroke-linejoin="round"/></svg>'
)


def _assets() -> dict[str, str]:
    d = Path(__file__).resolve().parent.parent / "data" / "_ui"
    d.mkdir(parents=True, exist_ok=True)
    out = {}
    for name, svg in (("chevron", _CHEVRON_SVG), ("check", _CHECK_SVG)):
        p = d / f"{name}.svg"
        if not p.exists() or p.read_text("utf-8") != svg:
            p.write_text(svg, "utf-8")
        out[name] = p.as_posix()
    return out


# ---------------------------------------------------------------- 样式表
def stylesheet(a: dict[str, str]) -> str:
    return f"""
/* ---------- 基底 ---------- */
QWidget {{
    background: {CANVAS};
    color: {INK};
    font-family: "{FONT_UI}";
    font-size: {SZ_BODY}px;
}}
QWidget#page {{ background: {CANVAS}; }}

QLabel {{ background: transparent; }}
QLabel#display {{
    font-size: {SZ_DISPLAY}px; font-weight: 600; color: {INK};
}}
QLabel#title {{
    font-size: {SZ_TITLE}px; font-weight: 600; color: {INK}; letter-spacing: 0.2px;
}}
QLabel#rowtitle {{
    font-size: {SZ_ROW}px; font-weight: 600; color: {INK};
}}
QLabel#meta {{ font-size: {SZ_META}px; color: {INK_DIM}; }}
QLabel#faint {{ font-size: {SZ_META}px; color: {INK_FAINT}; }}
QLabel#note {{ font-size: {SZ_META}px; color: #79828F; }}
QLabel#rowlabel {{ font-size: {SZ_BODY}px; color: {INK_DIM}; }}
QLabel#mono {{
    font-family: "{FONT_MONO}"; font-size: {SZ_META}px; color: {INK_DIM};
}}
QLabel#statval {{
    font-family: "{FONT_MONO}"; font-size: {SZ_BODY}px; color: {INK};
}}
QLabel#statkey {{
    font-family: "{FONT_MONO}"; font-size: 10px; color: {INK_DIM};
    letter-spacing: 0.5px;
}}
QLabel#warn {{ font-size: {SZ_META}px; color: {ACCENT_HI}; }}
QLabel#ok {{ font-size: {SZ_META}px; color: {INK_DIM}; }}

/* ---------- 页签 ---------- */
QWidget#tabbar {{ background: {CANVAS}; }}
QPushButton#tab {{
    background: transparent;
    border: none;
    border-bottom: 2px solid transparent;
    color: {INK_DIM};
    font-size: {SZ_BODY}px;
    padding: 9px 2px;
    margin-right: 20px;
}}
QPushButton#tab:hover {{ color: {INK}; }}
QPushButton#tab:checked {{
    color: {INK};
    font-weight: 600;
    border-bottom: 2px solid {ACCENT};
}}

/* ---------- 输入 ---------- */
QComboBox, QLineEdit {{
    background: {WORLD_2};
    border: 1px solid {LINE};
    border-radius: 6px;
    padding: 5px 9px;
    color: {INK};
    selection-background-color: {ACCENT};
    selection-color: {INK};
    min-height: 20px;
}}
QComboBox:hover, QLineEdit:hover {{ border-color: #333B47; }}
QComboBox:focus, QLineEdit:focus {{ border-color: {INK_FAINT}; }}
QComboBox:disabled, QLineEdit:disabled {{ color: {INK_FAINT}; }}
QComboBox::drop-down {{ border: none; width: 24px; }}
QComboBox::down-arrow {{
    image: url({a['chevron']});
    width: 10px; height: 6px;
    margin-right: 8px;
}}
QComboBox::down-arrow:disabled {{ opacity: 0.4; }}
QComboBox QAbstractItemView {{
    background: {WORLD_2};
    border: 1px solid {LINE};
    color: {INK};
    outline: none;
    padding: 4px;
    selection-background-color: #2A313D;
    selection-color: {INK};
}}

/* ---------- 按钮 ---------- */
QPushButton {{
    background: transparent;
    border: 1px solid {LINE};
    border-radius: 6px;
    color: {INK};
    padding: 6px 14px;
    min-height: 20px;
}}
QPushButton:hover {{ border-color: #3A424F; background: #171C24; }}
QPushButton:pressed {{ background: #1F2530; }}
QPushButton:disabled {{ color: {INK_FAINT}; border-color: {LINE_SOFT}; }}

QPushButton#primary {{
    background: {ACCENT};
    border: 1px solid {ACCENT};
    color: #FBF3F0;
    font-weight: 600;
    padding: 6px 20px;
    min-height: 20px;
}}
QPushButton#primary:hover {{ background: {ACCENT_HOVER}; border-color: {ACCENT_HOVER}; }}
QPushButton#primary:disabled {{
    background: #3A2A26; border-color: #3A2A26; color: #7A5A52;
}}
QPushButton#ghost {{ border: 1px solid {LINE_SOFT}; color: {INK_DIM}; }}
QPushButton#ghost:hover {{ color: {INK}; background: #171C24; border-color: {LINE}; }}
QPushButton#ghost:disabled {{ color: #3E454F; background: transparent; border-color: #1A1F26; }}
QPushButton#link {{
    border: none; background: transparent; color: {INK_DIM};
    padding: 4px 6px; font-size: {SZ_META}px;
}}
QPushButton#link:hover {{ color: {INK}; }}
QPushButton#link:disabled {{ color: #3E454F; }}

/* 列表行内的小按钮：不吃主按钮的 padding，也不受 min-height 撑高 */
QPushButton#small {{
    padding: 3px 10px; min-height: 0; font-size: 12px; border-radius: 5px;
}}

/* ---------- 功能条（单行药丸） ----------
   圆角三角色：壳 20（=高/2）/ 主键 13 / 图标键 8。
   图标键无字无框，只靠 hover 底色给反馈；禁用只淡图标不铺灰底。 */
QPushButton#miniicon {{
    background: transparent; border: none; border-radius: 8px; padding: 0;
    min-width: 26px; max-width: 26px; min-height: 26px; max-height: 26px;
}}
QPushButton#miniicon:hover {{ background: {WORLD_2}; }}
QPushButton#miniicon:pressed {{ background: {LINE}; }}
QPushButton#miniicon:disabled {{ background: transparent; }}
QPushButton#miniprimary {{
    background: {ACCENT}; border: none; border-radius: 13px;
    color: #FBF3F0; font-size: 12px; font-weight: 600; padding: 0 12px;
    min-height: 26px; max-height: 26px;
}}
QPushButton#miniprimary:hover {{ background: {ACCENT_HOVER}; }}
QPushButton#miniprimary:pressed {{ background: {ACCENT}; }}
QLabel#minireadout {{
    font-family: "{FONT_MONO}"; font-size: {SZ_META}px; color: {INK_DIM};
    background: transparent;
}}
QFrame#minisep {{ background: {LINE_SOFT}; border: none; }}

/* ---------- 文本页：卡片 / 芯片 / 分段 ---------- */
QWidget#card {{
    background: {WORLD};
    border: 1px solid {LINE_SOFT};
    border-radius: 10px;
}}
/* 模型页的分组卡：比文本页的卡再明确一点，行数多，需要边界托住 */
QWidget#mcard {{
    background: {WORLD};
    border: 1px solid {LINE};
    border-radius: 12px;
}}
/* 卡片内的行是普通 QWidget，不点掉底色就会把卡片的底盖成画布色 */
QWidget#modelrow, QWidget#modelrowbody {{ background: transparent; }}
QPlainTextEdit#flat {{
    background: {WORLD};
    border: none;
    border-radius: 0;
    padding: 0;
}}
QLabel#chip {{
    color: {INK_DIM};
    background: {WORLD_2};
    border: 1px solid {LINE_SOFT};
    border-radius: 4px;
    padding: 2px 8px;
    font-size: {SZ_META}px;
}}
QPushButton#seg {{
    background: transparent;
    border: 1px solid {LINE_SOFT};
    border-radius: 5px;
    color: {INK_DIM};
    padding: 3px 10px;
    min-height: 20px;
    font-size: 12px;
}}
QPushButton#seg:hover {{ color: {INK}; }}
QPushButton#seg:checked {{
    background: {WORLD_2};
    border-color: {LINE};
    color: {INK};
}}
QPushButton#seg:disabled {{ color: #3E454F; border-color: #1A1F26; }}
QSplitter::handle {{ background: transparent; }}
QSplitter::handle:hover {{ background: {LINE_SOFT}; }}

/* ---------- 复选 ---------- */
QCheckBox {{ color: {INK}; spacing: 8px; background: transparent; }}
QCheckBox::indicator {{
    width: 13px; height: 13px;
    border: 1px solid #39404D;
    border-radius: 3px;
    background-color: #12161C;
}}
QCheckBox::indicator:hover {{ border-color: {INK_FAINT}; }}
QCheckBox::indicator:checked {{
    background-color: {INK};
    border: 1px solid {INK};
    background-image: url({a['check']});
    background-position: center;
    background-repeat: no-repeat;
}}

/* ---------- 表格 / 文本域 ---------- */
QPlainTextEdit {{
    background: {WORLD};
    border: 1px solid {LINE};
    border-radius: 8px;
    color: {INK};
    padding: 8px;
    selection-background-color: #3A2A26;
    selection-color: {INK};
}}
QPlainTextEdit:focus {{ border-color: #333B47; }}

/* ---------- 滚动 ---------- */
QScrollArea {{ background: transparent; border: none; }}
QScrollArea > QWidget > QWidget {{ background: transparent; }}
QScrollBar:vertical {{
    background: transparent; width: 9px; margin: 0;
}}
QScrollBar::handle:vertical {{
    background: #2E3540; border-radius: 4px; min-height: 28px;
}}
QScrollBar::handle:vertical:hover {{ background: #3A424F; }}
QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {{ height: 0; }}
QScrollBar::add-page:vertical, QScrollBar::sub-page:vertical {{ background: none; }}
QScrollBar:horizontal {{ height: 0; }}

/* ---------- 进度 ---------- */
QProgressBar {{
    background: {LINE_SOFT};
    border: none;
    border-radius: 2px;
    height: 4px;
}}
QProgressBar::chunk {{ background: {INK_DIM}; border-radius: 2px; }}

QToolTip {{
    background: {WORLD_2}; color: {INK};
    border: 1px solid {LINE}; padding: 4px 7px;
}}
"""


def apply(app) -> None:
    """统一主题。不跟随系统明暗——这个工具长期压在游戏画面上，必须恒为暗色。"""
    app.setStyle("Fusion")
    p = QPalette()
    p.setColor(QPalette.Window, QColor(CANVAS))
    p.setColor(QPalette.WindowText, QColor(INK))
    p.setColor(QPalette.Base, QColor(WORLD))
    p.setColor(QPalette.AlternateBase, QColor(WORLD_2))
    p.setColor(QPalette.Text, QColor(INK))
    p.setColor(QPalette.Button, QColor(WORLD))
    p.setColor(QPalette.ButtonText, QColor(INK))
    p.setColor(QPalette.ToolTipBase, QColor(WORLD_2))
    p.setColor(QPalette.ToolTipText, QColor(INK))
    p.setColor(QPalette.Highlight, QColor(ACCENT))
    p.setColor(QPalette.HighlightedText, QColor("#FBF3F0"))
    p.setColor(QPalette.Disabled, QPalette.Text, QColor(INK_FAINT))
    p.setColor(QPalette.Disabled, QPalette.ButtonText, QColor(INK_FAINT))
    p.setColor(QPalette.Disabled, QPalette.WindowText, QColor(INK_FAINT))
    app.setPalette(p)

    f = QFont(FONT_UI)
    f.setPixelSize(SZ_BODY)
    app.setFont(f)
    app.setStyleSheet(stylesheet(_assets()))


# ---------------------------------------------------------------- 基础件
def hairline(soft: bool = False) -> QFrame:
    f = QFrame()
    f.setFixedHeight(1)
    f.setStyleSheet(f"background: {LINE_SOFT if soft else LINE}; border: none;")
    return f


def label(text: str = "", role: str = "meta") -> QLabel:
    lb = QLabel(text)
    lb.setObjectName(role)
    return lb


def vspace(h: int) -> QWidget:
    w = QWidget()
    w.setFixedHeight(h)
    w.setAttribute(Qt.WA_TransparentForMouseEvents)
    return w


class StatusPill(QLabel):
    """状态胶囊。三态：待机 / 运行 / 暂停。运行时不烧朱砂，留给主按钮。"""

    def __init__(self, text: str = "待机", parent=None):
        super().__init__(parent)
        self._state = "idle"
        self._text = text
        self.setAlignment(Qt.AlignCenter)
        self._restyle()

    def _restyle(self) -> None:
        self.setStyleSheet(
            f"QLabel {{ color: {INK_DIM}; font-size: {SZ_META}px;"
            f" border: 1px solid {LINE}; border-radius: 10px;"
            f" padding: 2px 10px 2px 8px; background: transparent; }}"
        )
        self.setText(f"●  {self._text}")

    def set_state(self, state: str, text: str | None = None) -> None:
        self._state = state
        self._text = text if text is not None else getattr(self, "_text", "待机")
        if state == "run":
            self.setStyleSheet(
                f"QLabel {{ color: {INK}; font-size: {SZ_META}px;"
                f" border: 1px solid #3A424F; border-radius: 10px;"
                f" padding: 2px 10px 2px 8px; background: #171C24; }}"
            )
        elif state == "error":
            self.setStyleSheet(
                f"QLabel {{ color: {ACCENT_HI}; font-size: {SZ_META}px;"
                f" border: 1px solid #3A2A26; border-radius: 10px;"
                f" padding: 2px 10px 2px 8px; background: transparent; }}"
            )
        else:
            self._restyle()
        self.setText(f"●  {self._text}")


class SegMeter(QWidget):
    """五格刻度，替代 ●●○○○ 这种字符拼贴。填的是墨色，不抢朱砂。"""

    def __init__(self, value: int = 0, total: int = 5, parent=None):
        super().__init__(parent)
        self._v = max(0, min(total, int(value)))
        self._n = total
        self.setFixedSize(total * 7 - 3, 9)
        self.setSizePolicy(QSizePolicy.Fixed, QSizePolicy.Fixed)

    def paintEvent(self, _e) -> None:  # noqa: N802
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing, True)
        for i in range(self._n):
            r = (i * 7, 2, 4, 5)
            if i < self._v:
                p.setBrush(QColor(INK))
                p.setPen(Qt.NoPen)
            else:
                p.setBrush(Qt.NoBrush)
                p.setPen(QColor(LINE))
            p.drawRoundedRect(*r, 1.2, 1.2)


class TabPane(QWidget):
    """自绘页签条 + 堆叠页。

    没有用 QTabWidget：它的 QSS 支不支持下划线随平台插件变化，
    而这个界面里页签下的那一笔朱砂是唯一的方向指示，必须稳。
    """

    def __init__(self, parent=None):
        super().__init__(parent)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(0)

        self._bar = QWidget()
        self._bar.setObjectName("tabbar")
        self._bar_lay = QHBoxLayout(self._bar)
        self._bar_lay.setContentsMargins(20, 6, 20, 0)
        self._bar_lay.setSpacing(0)
        self._bar_lay.addStretch(1)
        lay.addWidget(self._bar)
        lay.addWidget(hairline())

        self._stack = QStackedWidget()
        lay.addWidget(self._stack, 1)

        self._group = QButtonGroup(self)
        self._group.setExclusive(True)
        self._buttons: list[QPushButton] = []

    def addTab(self, widget: QWidget, title: str) -> int:  # noqa: N802
        btn = QPushButton(title)
        btn.setObjectName("tab")
        btn.setCheckable(True)
        btn.setCursor(Qt.PointingHandCursor)
        idx = len(self._buttons)
        btn.clicked.connect(lambda _=False, i=idx: self.setCurrentIndex(i))
        self._group.addButton(btn, idx)
        # 插在 stretch 之前，页签整体靠左
        self._bar_lay.insertWidget(self._bar_lay.count() - 1, btn)
        self._buttons.append(btn)
        self._stack.addWidget(widget)
        if idx == 0:
            btn.setChecked(True)
        return idx

    def setCurrentIndex(self, i: int) -> None:  # noqa: N802
        if not (0 <= i < len(self._buttons)):
            return
        self._buttons[i].setChecked(True)
        self._stack.setCurrentIndex(i)

    def currentIndex(self) -> int:  # noqa: N802
        return self._stack.currentIndex()


class StatGrid(QWidget):
    """键值读数网格。键在上、值在下，等宽分配，数字变化不会推走邻居。"""

    def __init__(self, keys: list[str], parent=None):
        super().__init__(parent)
        self._vals: dict[str, QLabel] = {}
        grid = QGridLayout(self)
        grid.setContentsMargins(0, 0, 0, 0)
        grid.setHorizontalSpacing(14)
        grid.setVerticalSpacing(1)
        for col, k in enumerate(keys):
            kl = label(k, "statkey")
            vl = label("—", "statval")
            self._vals[k] = vl
            grid.addWidget(kl, 0, col)
            grid.addWidget(vl, 1, col)
            grid.setColumnStretch(col, 1)

    def set(self, key: str, value: str) -> None:
        lb = self._vals.get(key)
        if lb is not None:
            lb.setText(value)
