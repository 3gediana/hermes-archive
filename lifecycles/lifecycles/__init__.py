"""lifecycles — 记忆/轨迹生命周期参考实现。

从退役个人 agent 系统 Hermes 的三段式记忆生命周期提炼而来：

  harvest  收割：原始会话轨迹 → 紧凑事实索引（零模型成本，纯解析）
  distill  蒸馏：事实索引 → 失败模式/画像/需求（一次有界、依赖注入的模型调用）
  prune    清理：原始轨迹按 mtime 过期，事实索引按 ts 压缩（无状态清扫）

本包只依赖 Python 标准库。它不管“记忆应该存在哪种数据库”，只管记忆如何
生老病死：什么该被压缩，什么该被提炼，什么该被扔掉，以及每一段失败后
如何不拖累其他段。
"""

__version__ = "1.0.0"

from .distill import DISTILL_PROMPT, prepare_batch, render_prompt, run_distill
from .harvest import parse_trajectory_file, run_harvest, split_run_filename
from .prune import run_prune
from .watermark import Watermark

__all__ = [
    "DISTILL_PROMPT",
    "Watermark",
    "parse_trajectory_file",
    "prepare_batch",
    "render_prompt",
    "run_distill",
    "run_harvest",
    "run_prune",
    "split_run_filename",
]
