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
# 材质：冷炭（主窗）
CANVAS = "#0D0F13"      # 底：冷炭，L≈7，带蓝相
WORLD = "#151920"       # 面板 / 卡片 / 文本域
WORLD_2 = "#1C2129"     # 输入框 / 下拉浮层 / 悬停底
WELL = "#10141A"        # 内凹区：队列底、投放区
LINE_SOFT = "#1E232B"   # 列表行内弱分隔
LINE = "#272D37"        # 分区规则线、卡片边界
LINE_CONTROL = "#566070"  # 输入 / 次按钮边界（对 canvas 3.02:1）
LINE_HOVER = "#6B7686"    # 控件 hover 边界

# 墨色
INK = "#E4E8EF"         # 主文字（冷白，非纯白）15.61:1
INK_DIM = "#8B94A3"     # 次要 6.27:1
INK_FAINT = "#5E6673"   # 三级 / 禁用 / 占位 3.31:1（不承载信息）
NOTE = "#79828F"        # 段落注释 4.93:1

# 朱砂：一屏最多两处——位置 + 下一步
ACCENT = "#C8452D"      # 主按钮底 / 页签下划线 / 目录选中轨（白字 4.83:1）
ACCENT_HOVER = "#BE4029"  # 加深，不提亮（提亮会把白字压到 3.9:1）
ACCENT_PRESS = "#A93620"
ACCENT_TEXT = "#E2836A"   # 只做失败 / 阻断提示文字（7.02:1）
ACCENT_SOFT = "#2A1C18"   # 目录选中底
ON_ACCENT = "#FFFFFF"     # 主按钮文字
FOCUS = "#8FA0B8"         # 键盘焦点环（7.21:1）

# 贴条：暖炭浮层（功能条 / 覆盖 / 字幕 / 框选 / 悬停词卡）
SLIP = "#17130E"
SLIP_2 = "#1F1A13"
SLIP_LINE = "#3B3328"
SLIP_LINE_SOFT = "#2A241C"

# 旧名保留：老模块仍按这个名字取「失败文字色」
ACCENT_HI = ACCENT_TEXT

# 圆角：一个控件只用一档
R1, R2, R3, R4, R5 = 2, 4, 6, 10, 14

# 内容列最大宽度：操作台 / 阅读 640，工作台 / 库 880
COL_CONSOLE = 640
COL_WORKBENCH = 880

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
SZ_MICRO = 10   # 仅拉丁大写小标与等宽键名；中文最小 11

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
/* 不给裸 QWidget 铺底：QSS 的 QWidget 规则会盖到每个子控件上，卡片里的
   复选框、标签会各自刷出一条画布色横带，且后写的 QCheckBox 背景覆盖不掉它。
   底色交给 #page 容器与 palette 的 Window。 */
QWidget {{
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
QLabel#note {{ font-size: {SZ_META}px; color: {NOTE}; }}
QLabel#rowlabel {{ font-size: {SZ_BODY}px; color: {INK_DIM}; }}
/* 字段组标题：15/600，与行标题同级，但靠字重而非字号分层 */
QLabel#field {{ font-size: {SZ_ROW}px; font-weight: 600; color: {INK}; }}
QLabel#mono {{
    font-family: "{FONT_MONO}"; font-size: {SZ_META}px; color: {INK_DIM};
}}
QLabel#statval {{
    font-family: "{FONT_MONO}"; font-size: {SZ_BODY}px; color: {INK};
}}
QLabel#statkey {{
    font-family: "{FONT_MONO}"; font-size: {SZ_MICRO}px; color: {INK_DIM};
    letter-spacing: 0.5px;
}}
QLabel#warn {{ font-size: {SZ_META}px; color: {ACCENT_TEXT}; }}
QLabel#ok {{ font-size: {SZ_META}px; color: {INK_DIM}; }}
/* 分区编号与英文代号：结构标记，不烧朱砂 */
QLabel#secno {{
    font-family: "{FONT_MONO}"; font-size: 12px; color: {INK_DIM};
}}
QLabel#seccode {{
    font-family: "{FONT_MONO}"; font-size: {SZ_MICRO}px; color: {INK_FAINT};
    letter-spacing: 2px;
}}

/* ---------- 页签 ---------- */
QWidget#tabbar {{ background: {CANVAS}; }}
QPushButton#tab {{
    background: transparent;
    border: none;
    border-radius: 0;
    border-bottom: 2px solid transparent;
    color: {INK_DIM};
    font-size: {SZ_BODY}px;
    padding: 9px 6px;
    margin-right: 8px;
}}
QPushButton#tab:hover {{ color: {INK}; }}
QPushButton#tab:checked {{
    color: {INK};
    font-weight: 600;
    border-bottom: 2px solid {ACCENT};
}}
/* 页签不吃通用按钮的焦点框：下划线就是位置指示，多一道框会被看成两个选中项 */
QPushButton#tab:focus {{
    border: none; border-radius: 0; border-bottom: 2px solid transparent;
    padding: 9px 6px;
}}
QPushButton#tab:checked:focus {{ border-bottom: 2px solid {ACCENT}; }}

/* ---------- 输入 ---------- */
/* 外框降到最轻的一层（只用来交代控件边界），焦点由朱砂底线接手，不再套 2px 焦点环。
   原来的 #566070 硬框 + 焦点粗环在卡片里太吵：一条底线就够了。 */
QComboBox, QLineEdit {{
    background: {WORLD_2};
    border: 1px solid {LINE_SOFT};
    border-bottom: 1px solid {LINE_CONTROL};
    border-radius: {R3}px;
    padding: 6px 9px;
    color: {INK};
    selection-background-color: {ACCENT};
    selection-color: {ON_ACCENT};
    min-height: 20px;
}}
QComboBox:hover, QLineEdit:hover {{
    border-color: {LINE};
    border-bottom-color: {LINE_HOVER};
}}
QComboBox:focus, QLineEdit:focus {{
    border: 1px solid {LINE};
    border-bottom: 1px solid {ACCENT};
}}
QComboBox:disabled, QLineEdit:disabled {{
    color: {INK_FAINT}; border-color: {LINE_SOFT}; border-bottom-color: {LINE_SOFT};
}}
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
    border: 1px solid {LINE_CONTROL};
    border-radius: {R3}px;
    color: {INK};
    padding: 6px 14px;
    min-height: 20px;
}}
QPushButton:hover {{ border-color: {LINE_HOVER}; background: #171C24; }}
QPushButton:pressed {{ background: #1F2530; }}
QPushButton:focus {{ border: 2px solid {FOCUS}; padding: 5px 13px; }}
QPushButton:disabled {{ color: {INK_FAINT}; border-color: {LINE_SOFT}; }}

QPushButton#primary {{
    background: {ACCENT};
    border: 1px solid {ACCENT};
    color: {ON_ACCENT};
    font-weight: 600;
    padding: 6px 20px;
    min-height: 20px;
}}
QPushButton#primary:hover {{ background: {ACCENT_HOVER}; border-color: {ACCENT_HOVER}; }}
QPushButton#primary:pressed {{ background: {ACCENT_PRESS}; border-color: {ACCENT_PRESS}; }}
QPushButton#primary:focus {{ border: 2px solid {FOCUS}; padding: 5px 19px; }}
QPushButton#primary:disabled {{
    background: #3A2A26; border-color: #3A2A26; color: #7A5A52;
}}
QPushButton#ghost {{ border: 1px solid {LINE_SOFT}; color: {INK_DIM}; }}
QPushButton#ghost:hover {{ color: {INK}; background: #171C24; border-color: {LINE}; }}
QPushButton#ghost:focus {{ border: 2px solid {FOCUS}; padding: 5px 13px; }}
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
    min-width: 24px; max-width: 24px; min-height: 24px; max-height: 24px;
}}
QPushButton#miniicon:hover {{ background: {SLIP_2}; }}
QPushButton#miniicon:pressed {{ background: {SLIP_LINE}; }}
QPushButton#miniicon:disabled {{ background: transparent; }}
QPushButton#miniicon[active="true"] {{ background: {SLIP_2}; }}
QPushButton#miniprimary {{
    background: {ACCENT}; border: none; border-radius: 13px;
    color: {ON_ACCENT}; font-size: 12px; font-weight: 600; padding: 0 8px;
    min-height: 26px; max-height: 26px;
}}
QPushButton#miniprimary:hover {{ background: {ACCENT_HOVER}; }}
QPushButton#miniprimary:pressed {{ background: {ACCENT_PRESS}; }}
QLabel#ministatus {{
    font-size: {SZ_META}px; color: {INK}; background: transparent;
}}
QLabel#ministatus[state="idle"] {{ color: {INK_DIM}; }}
QLabel#ministatus[state="run"] {{ color: {INK}; font-weight: 600; }}
QLabel#ministatus[state="pause"] {{ color: {INK_DIM}; }}
QLabel#ministatus[state="error"] {{ color: {ACCENT_TEXT}; font-weight: 600; }}
QLabel#minitarget {{
    font-size: {SZ_MICRO}px; color: {INK_DIM}; background: transparent;
}}
QLabel#minitarget[state="error"] {{ color: {ACCENT_TEXT}; }}
QFrame#minisep {{ background: {SLIP_LINE_SOFT}; border: none; }}

/* ---------- 文本页：卡片 / 芯片 / 分段 ---------- */
QWidget#card {{
    background: {WORLD};
    border: 1px solid {LINE_SOFT};
    border-radius: {R4}px;
}}
/* 模型页的分组卡：比文本页的卡再明确一点，行数多，需要边界托住 */
QWidget#mcard {{
    background: {WORLD};
    border: 1px solid {LINE};
    border-radius: {R4}px;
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
    border: 1px solid {LINE_CONTROL};
    border-radius: 3px;
    background-color: {WORLD_2};
}}
QCheckBox::indicator:hover {{ border-color: {LINE_HOVER}; }}
QCheckBox::indicator:focus {{ border-color: {FOCUS}; }}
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
QPlainTextEdit:focus {{ border: 1px solid {LINE_HOVER}; }}

/* ---------- 提示块 ---------- */
QWidget#notice {{
    background: {WORLD_2};
    border: 1px solid {LINE};
    border-radius: {R3}px;
}}
QLabel#noticetitle {{ font-size: {SZ_BODY}px; font-weight: 600; color: {INK}; }}
QLabel#noticetext {{ font-size: {SZ_META}px; color: {INK_DIM}; }}
QWidget#emptystate {{ background: transparent; }}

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
    p.setColor(QPalette.HighlightedText, QColor(ON_ACCENT))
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


def eyebrow(text: str, code: str) -> QLabel:
    """页眉小字：`CODE · 中文`，9px 等宽、字距 2px、ink-faint。

    每页顶部一行，作用是「先报页码再报内容」——八个页签同一个抬头骨架，
    切页时不会觉得在换一个软件。
    """
    lb = label(f"{code}  ·  {text}", "mono")
    lb.setStyleSheet(
        f"color:{INK_FAINT}; font-family:'{FONT_MONO}'; font-size:9px;"
        f" letter-spacing:2px;")
    return lb


class Section(QWidget):
    """编号分区：`01 标题 CODE` 一行 +（可选）一张卡。

    编号用等宽墨色，不烧朱砂——一屏只允许两处朱砂（页签下划线、主行动），
    分区编号是结构标记，不是「下一步」。

    `card=True` 时分区自带卡片边界（底 world、1px line-soft、圆角 10、
    内边距 14/13/14/14）；只有需要「收拢一组控件」时才用，说明性的一行
    开关用 `card=False` 裸放，不给每个设置套盒子。
    """

    def __init__(self, no: str, title: str, code: str = "", note: str = "",
                 card: bool = True, parent=None):
        super().__init__(parent)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(0)

        head = QHBoxLayout()
        head.setContentsMargins(0, 0, 0, 0)
        head.setSpacing(8)
        head.addWidget(label(no, "secno"), 0, Qt.AlignVCenter)
        head.addWidget(label(title, "field"), 0, Qt.AlignVCenter)
        if code:
            head.addWidget(label(code, "seccode"), 0, Qt.AlignVCenter)
        head.addStretch(1)
        self.note = label(note, "mono") if note else None
        if self.note is not None:
            head.addWidget(self.note, 0, Qt.AlignVCenter)
        # 右侧还要塞小按钮（字数、清空、复制）的，往这里加
        self.head = head
        lay.addLayout(head)
        lay.addWidget(vspace(8))

        self.body = QWidget()
        if card:
            self.body.setObjectName("card")
            self.body.setAttribute(Qt.WA_StyledBackground, True)
        self.vbox = QVBoxLayout(self.body)
        if card:
            self.vbox.setContentsMargins(14, 13, 14, 14)
        else:
            self.vbox.setContentsMargins(0, 0, 0, 0)
        self.vbox.setSpacing(0)
        lay.addWidget(self.body)

    def add(self, widget, stretch: int = 0) -> None:
        self.vbox.addWidget(widget, stretch)

    def add_layout(self, layout) -> None:
        self.vbox.addLayout(layout)

    def gap(self, h: int = 10) -> None:
        self.vbox.addWidget(vspace(h))


class Column(QWidget):
    """居中内容列。

    窗口拉宽时，表单一拉就是一条横带——标签在左、控件在右，眼睛要走很远。
    这里给每页一个上限：操作台 640、工作台与库 880。窗口比它宽时两侧留白，
    比它窄时照常铺满（min 生效，不设 min-width）。
    """

    def __init__(self, inner: QWidget, max_width: int = COL_CONSOLE, parent=None):
        super().__init__(parent)
        self.setObjectName("page")
        self._inner = inner
        self._max = max_width
        lay = QHBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(0)
        lay.addStretch(1)
        lay.addWidget(inner, 0)
        lay.addStretch(1)

    def resizeEvent(self, ev) -> None:  # noqa: N802
        # 宽度在事件里定，而不是交给 stretch 分配：QLayout 会把富余空间
        # 平摊给三项，页面只拿到 sizeHint 那么宽，右半边就被裁掉了。
        self._inner.setFixedWidth(max(0, min(self._max, self.width())))
        super().resizeEvent(ev)


class Notice(QWidget):
    """中性提示块：底 world-2、1px 线。

    权限没开、独占全屏看不到覆盖层这类是「提示」，不是错误；所以不铺红底、
    不写红字长段落。真正的阻断错误才加左侧 2px 朱砂轨。
    """

    def __init__(self, title: str, text: str = "", parent=None,
                 action: QPushButton | None = None, blocking: bool = False):
        super().__init__(parent)
        self.setObjectName("notice")
        self.setAttribute(Qt.WA_StyledBackground, True)
        outer = QHBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)
        if blocking:
            rail = QFrame()
            rail.setFixedWidth(2)
            rail.setStyleSheet(f"background: {ACCENT_TEXT}; border: none;")
            outer.addWidget(rail)
        body = QVBoxLayout()
        body.setContentsMargins(12, 9, 12, 9)
        body.setSpacing(2)
        self.title = label(title, "noticetitle")
        self.title.setWordWrap(True)
        body.addWidget(self.title)
        self.text_label = label(text, "noticetext")
        self.text_label.setWordWrap(True)
        self.text_label.setVisible(bool(text))
        body.addWidget(self.text_label)
        self.action = action
        if action is not None:
            action.setObjectName("link")
            row = QHBoxLayout()
            row.setContentsMargins(0, 2, 0, 0)
            row.addWidget(action)
            row.addStretch(1)
            body.addLayout(row)
        outer.addLayout(body, 1)

    def text(self) -> str:
        return self.title.text()

    def set_text(self, text: str) -> None:
        self.text_label.setText(text)
        self.text_label.setVisible(bool(text))

    def set_title(self, text: str) -> None:
        self.title.setText(text)


class EmptyState(QWidget):
    """空态：一个校样角标 + 一句状态 + 一句动作。

    没有插画，没有大色块。空的地方就承认它空，只留一个下一步。
    """

    def __init__(self, title: str, text: str = "", parent=None,
                 action: QPushButton | None = None):
        super().__init__(parent)
        self.setObjectName("emptystate")
        lay = QVBoxLayout(self)
        lay.setContentsMargins(20, 18, 20, 18)
        lay.setSpacing(6)
        lay.setAlignment(Qt.AlignCenter)
        lay.addWidget(_ProofMark(), 0, Qt.AlignHCenter)
        lay.addSpacing(2)
        t = label(title, "rowtitle")
        t.setAlignment(Qt.AlignCenter)
        lay.addWidget(t)
        if text:
            d = label(text, "meta")
            d.setWordWrap(True)
            d.setAlignment(Qt.AlignCenter)
            lay.addWidget(d)
        if action is not None:
            action.setObjectName("ghost")
            lay.addSpacing(2)
            lay.addWidget(action, 0, Qt.AlignHCenter)


class _ProofMark(QWidget):
    """24px 校样角标：四个 1px 墨色折角，示意「这里是一块待填的版」。"""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setFixedSize(24, 24)

    def paintEvent(self, _e) -> None:  # noqa: N802
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing, True)
        p.setPen(QColor(LINE_CONTROL))
        for x, y, dx, dy in ((1, 1, 1, 1), (22, 1, -1, 1),
                             (1, 22, 1, -1), (22, 22, -1, -1)):
            p.drawLine(x, y, x + 6 * dx, y)
            p.drawLine(x, y, x, y + 6 * dy)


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

    页签条与页面一起住在一条最宽 880 的框里；页面自身再按类型收窄
    （操作台 640 / 工作台 880），窗宽变化时内容跟着居中而不是摊开。
    """

    def __init__(self, parent=None):
        super().__init__(parent)
        outer = QHBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)
        self._frame = QWidget()
        self._frame.setObjectName("page")
        outer.addStretch(1)
        self._frame.setMaximumWidth(COL_WORKBENCH)
        # 给大权重：留白与页框按 1:100:1 分空间，页框总是吃满到 880 上限；
        # 之前写 1 的时候，页面最小宽度一变小（表单收进卡片后），页框就只
        # 拿到 sizeHint 那点宽，整页缩在中间、两边空一大截。
        outer.addWidget(self._frame, 100)
        outer.addStretch(1)

        lay = QVBoxLayout(self._frame)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(0)

        self._bar = QWidget()
        self._bar.setObjectName("tabbar")
        self._bar_lay = QHBoxLayout(self._bar)
        self._bar_lay.setContentsMargins(22, 6, 22, 0)
        self._bar_lay.setSpacing(0)
        self._bar_lay.addStretch(1)
        lay.addWidget(self._bar)
        lay.addWidget(hairline())

        self._stack = QStackedWidget()
        lay.addWidget(self._stack, 1)

        self._group = QButtonGroup(self)
        self._group.setExclusive(True)
        self._buttons: list[QPushButton] = []
        self._columns: list[Column] = []

    def addTab(self, widget: QWidget, title: str,  # noqa: N802
               max_width: int = COL_CONSOLE) -> int:
        btn = QPushButton(title)
        btn.setObjectName("tab")
        btn.setCheckable(True)
        btn.setFocusPolicy(Qt.TabFocus)
        btn.setCursor(Qt.PointingHandCursor)
        idx = len(self._buttons)
        btn.clicked.connect(lambda _=False, i=idx: self.setCurrentIndex(i))
        self._group.addButton(btn, idx)
        # 插在 stretch 之前，页签整体靠左
        self._bar_lay.insertWidget(self._bar_lay.count() - 1, btn)
        self._buttons.append(btn)
        col = Column(widget, max_width)
        self._columns.append(col)
        self._stack.addWidget(col)
        if idx == 0:
            btn.setChecked(True)
        return idx

    def index_of(self, page: QWidget) -> int:
        """页对象 → 页签序号。插页后数字会漂，别写死。"""
        for i, col in enumerate(self._columns):
            if col is page or col._inner is page:
                return i
        return -1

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

