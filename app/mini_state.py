"""功能条位置/形态的纯逻辑：解析、夹屏、默认落点。

持久化与屏幕判断放在这里，UI 和贴边状态机只消费结果，方便脱离窗口测试。
"""
from __future__ import annotations

from dataclasses import dataclass

from PySide6.QtCore import QRect, QSize

FLOAT = "float"
DOCKED = "docked"
COLLAPSED = "collapsed"
EDGES = ("left", "right", "top", "bottom")


@dataclass(frozen=True)
class MiniState:
    x: int
    y: int
    edge: str | None
    state: str
    pinned: bool = False


def clamp_xy(x: int, y: int, size: QSize, screen: QRect, margin: int = 8) -> tuple[int, int]:
    """把左上角夹进屏幕可用区域，留出 margin 方便抓取。"""
    max_x = max(screen.left() + margin, screen.right() + 1 - margin - size.width())
    max_y = max(screen.top() + margin, screen.bottom() + 1 - margin - size.height())
    return (max(screen.left() + margin, min(int(x), max_x)),
            max(screen.top() + margin, min(int(y), max_y)))


def default_xy(size: QSize, screen: QRect, margin: int = 24) -> tuple[int, int]:
    """第一次运行放右下角，不挡视线也不居中。"""
    return (screen.right() + 1 - margin - size.width(),
            screen.bottom() + 1 - margin - size.height())


def resolve_state(cfg: dict, size: QSize, screen: QRect) -> MiniState:
    """把 settings.json 里的碎片恢复成一致形态。

    - 没有位置记录：右下角浮动；
    - 有位置：夹回当前屏幕（换显示器/改分辨率后仍够得着）；
    - 贴边形态缺边或边值非法：退回浮动，避免条子出现在不存在的边上；
    - pin 只在「贴边展开」时有意义。
    """
    raw_x, raw_y = cfg.get("mini_x"), cfg.get("mini_y")
    if not isinstance(raw_x, (int, float)) or not isinstance(raw_y, (int, float)):
        x, y = default_xy(size, screen)
    else:
        x, y = clamp_xy(raw_x, raw_y, size, screen)

    edge = cfg.get("mini_edge") or None
    state = cfg.get("mini_state") or FLOAT
    if edge not in EDGES or state not in (DOCKED, COLLAPSED):
        return MiniState(x, y, None, FLOAT, False)

    pinned = bool(cfg.get("mini_pin")) and state == DOCKED
    return MiniState(x, y, edge, state, pinned)
