"""nightshift — 夜班自主研究管线（clean-room 参考实现）。

从退役个人 agent 系统 Hermes 的三个月生产实践中提炼出的架构骨架：
纯脚本驱动器在夜间派发工作单元给 CLI agent 工人，工人按十字段契约
写交接单，机器门控校验通过后推进课题目录里的 workflow.json。

本包只依赖 Python 标准库；全部状态都落在文件里，便于审计、复盘和
手工接管。这里的实现有意保持小而可读——它不是 Hermes 生产版的
完整复制，而是可迁移、可改造的参考实现。
"""

__version__ = "1.0.0"

__all__ = [
    "driver",
    "gate",
    "state",
    "workers",
    "workflow",
]
