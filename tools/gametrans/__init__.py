"""游戏文件预翻译（transE 离线模式）。

与实时 OCR 链路共享同一套模型，但输入是文件而不是屏幕，产出是可回写的补丁。
"""
from .project import Project
from .units import Unit

__all__ = ["Project", "Unit"]