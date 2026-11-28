"""selfmod — Hermes 自进化安全框架的 clean-room 参考实现。

核心顺序：边界白名单 → 强制备份 → 应用修改 → 契约自检 → 失败自动回滚。
包自身、备份库和契约定义文件是内置禁区；这不是提示词纪律，而是代码闸门。
"""
from __future__ import annotations

from .backup import BackupError, BackupManager, Snapshot
from .boundary import BoundaryDecision, BoundaryError, BoundaryPolicy, BoundaryRule
from .contract import ContractItem, ContractReport, ContractResult, ContractSuite, load_contract_file
from .guard import ModificationReport, MutationError, SafeModification
from .rollback import RollbackError, RollbackManager, RollbackReport, rollback_snapshot

__version__ = "1.0.0"

__all__ = [
    "BackupError",
    "BackupManager",
    "BoundaryDecision",
    "BoundaryError",
    "BoundaryPolicy",
    "BoundaryRule",
    "ContractItem",
    "ContractReport",
    "ContractResult",
    "ContractSuite",
    "ModificationReport",
    "MutationError",
    "RollbackError",
    "RollbackManager",
    "RollbackReport",
    "SafeModification",
    "Snapshot",
    "load_contract_file",
    "rollback_snapshot",
]
