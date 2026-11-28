"""layout.py — 调用方给根目录，包内只推导相对布局。

本包没有任何写死的绝对路径。所有输入、索引、水位线和蒸馏产物都挂在
调用方传入的 `root` 之下；测试用临时目录、生产用真实状态目录，同一份
代码不需要改路径。
"""
from __future__ import annotations

import os
from dataclasses import dataclass


@dataclass(frozen=True)
class LifecycleLayout:
    """一个记忆生命周期工作区的标准文件布局。"""

    root: str

    @property
    def trajectories_dir(self) -> str:
        return os.path.join(self.root, "trajectories")

    @property
    def state_dir(self) -> str:
        return os.path.join(self.root, "state")

    @property
    def index_path(self) -> str:
        return os.path.join(self.state_dir, "trajectory-index.jsonl")

    @property
    def harvest_watermark_path(self) -> str:
        return os.path.join(self.state_dir, "harvest-watermark.json")

    @property
    def distill_watermark_path(self) -> str:
        return os.path.join(self.state_dir, "distill-watermark.json")

    @property
    def distillations_path(self) -> str:
        return os.path.join(self.state_dir, "distillations.jsonl")

    @property
    def latest_batch_path(self) -> str:
        return os.path.join(self.state_dir, "distill-batch-latest.json")


def layout_for(root: str) -> LifecycleLayout:
    """构造布局。root 可以是相对路径或绝对路径，由调用方决定。"""
    if not root:
        raise ValueError("root 不能为空：生命周期产物必须落在调用方指定目录内")
    return LifecycleLayout(os.fspath(root))
