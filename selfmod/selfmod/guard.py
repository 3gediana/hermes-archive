"""guard.py — SafeModification 门面：把五步安全顺序钉死。

一次受守护修改的纪律是：

    校验边界 → 强制备份 → 应用修改 → 契约自检 → 失败自动回滚

顺序不能反过来，也不能靠调用方自觉。备份失败不动手，边界拒绝不动手，
自检红灯不把坏状态留在原地。防自毁的最核心规则埋在 boundary.py：
selfmod 包自身、备份库、契约定义文件永远不可修改，调用方没有 override 开关。
"""
from __future__ import annotations

import json
import os
import tempfile
import uuid
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping

from .backup import BackupError, BackupManager, Snapshot
from .boundary import BoundaryDecision, BoundaryError, BoundaryPolicy, BoundaryRule
from .contract import (
    ContractItem,
    ContractReport,
    ContractSuite,
    load_contract_file,
    merge_suites,
)
from .rollback import RollbackManager, RollbackReport, remove_path


class MutationError(RuntimeError):
    """修改内容本身不合法或应用失败。"""


ApplyFunc = Callable[[Path], Any]


@dataclass
class ModificationReport:
    """一次受守护修改的完整事实卡。"""

    status: str
    ok: bool
    phase: str
    message: str
    reason: str
    targets: list[str] = field(default_factory=list)
    snapshot_id: str | None = None
    boundary: list[dict[str, Any]] = field(default_factory=list)
    contract_report: dict[str, Any] | None = None
    rollback_report: dict[str, Any] | None = None
    error: str = ""
    created_at: str = field(
        default_factory=lambda: datetime.now().astimezone().isoformat(timespec="seconds")
    )

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema": "selfmod-modification-report/v1",
            "status": self.status,
            "ok": self.ok,
            "phase": self.phase,
            "message": self.message,
            "reason": self.reason,
            "targets": list(self.targets),
            "snapshot_id": self.snapshot_id,
            "boundary": self.boundary,
            "contract_report": self.contract_report,
            "rollback_report": self.rollback_report,
            "error": self.error,
            "created_at": self.created_at,
        }


def _as_list(value: Any) -> list[Any]:
    if value is None:
        return []
    if isinstance(value, (str, os.PathLike)):
        return [value]
    return list(value)


def atomic_write_text(path: str | os.PathLike[str], content: str, *, encoding: str = "utf-8") -> None:
    """同目录临时文件 + replace。宁可写失败，也不要留下半个配置文件。

    这里刻意不创建缺失父目录：否则“目标文件不存在”的快照无法表达“整条
    新建目录链也不存在”，契约失败回滚后会留下空目录这种中间态。要建新
    目录树，调用方应把该目录树列入 targets 并用自定义 apply。
    """
    target = Path(path)
    fd, tmp_name = tempfile.mkstemp(prefix=target.name + ".", suffix=".tmp", dir=str(target.parent))
    try:
        with os.fdopen(fd, "w", encoding=encoding, newline="") as handle:
            handle.write(str(content))
        os.replace(tmp_name, target)
    finally:
        try:
            if os.path.exists(tmp_name):
                os.unlink(tmp_name)
        except OSError:
            pass


def atomic_write_bytes(path: str | os.PathLike[str], content: bytes) -> None:
    target = Path(path)
    fd, tmp_name = tempfile.mkstemp(prefix=target.name + ".", suffix=".tmp", dir=str(target.parent))
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(bytes(content))
        os.replace(tmp_name, target)
    finally:
        try:
            if os.path.exists(tmp_name):
                os.unlink(tmp_name)
        except OSError:
            pass


class SafeModification:
    """自修改安全门面。

    参数全部围绕调用方传入的 ``root``；包内没有任何环境特异的绝对路径。
    ``rules`` 默认空，意味着默认拒绝。调用方必须显式声明白名单，但显式
    白名单也不能覆盖安全机制保护区。
    """

    def __init__(
        self,
        root: str | os.PathLike[str],
        *,
        rules: Iterable[BoundaryRule | Mapping[str, Any]] = (),
        boundary: BoundaryPolicy | None = None,
        backup_root: str | os.PathLike[str] | None = None,
        contracts: ContractSuite | Iterable[ContractItem] | str | os.PathLike[str] | None = None,
        contract_files: Iterable[str | os.PathLike[str]] = (),
        protected_paths: Iterable[str | os.PathLike[str]] = (),
        keep_backups: int = 20,
        require_contracts: bool = False,
    ) -> None:
        self.backup_manager = BackupManager(root, backup_root, keep=keep_backups)
        self.root = self.backup_manager.root
        self.backup_root = self.backup_manager.backup_root
        self.require_contracts = bool(require_contracts)

        base_suite = self._coerce_contract_suite(contracts)
        file_suites = [load_contract_file(path, self.root) for path in _as_list(contract_files)]
        self.contract_suite = merge_suites(self.root, [base_suite, *file_suites], name="baseline")

        # protected_paths 允许 root 相对写法；是否落到 root 下由 BoundaryPolicy 统一解释。
        explicit_protected = [Path(path).expanduser() for path in protected_paths]
        contract_paths = [Path(path) for path in self.contract_suite.definition_paths]
        inherited_rules: Iterable[BoundaryRule | Mapping[str, Any]]
        inherited_protected: list[Path] = []
        case_sensitive = None
        if boundary is not None:
            inherited_rules = boundary.rules
            inherited_protected = list(boundary.protected_paths)
            case_sensitive = boundary.case_sensitive
        else:
            inherited_rules = rules

        self.boundary = BoundaryPolicy(
            self.root,
            inherited_rules,
            protected_paths=[
                self.backup_root,
                *explicit_protected,
                *contract_paths,
                *inherited_protected,
            ],
            case_sensitive=case_sensitive,
        )

    # ------------------------------------------------------------------
    # 契约组装
    # ------------------------------------------------------------------
    def _coerce_contract_suite(
        self,
        contracts: ContractSuite | Iterable[ContractItem] | str | os.PathLike[str] | None,
    ) -> ContractSuite | None:
        if contracts is None:
            return None
        if isinstance(contracts, ContractSuite):
            return contracts
        if isinstance(contracts, (str, os.PathLike)):
            return load_contract_file(contracts, self.root)
        return ContractSuite(self.root, list(contracts), name="inline")

    def _effective_contract_suite(
        self,
        contracts: ContractSuite | Iterable[ContractItem] | str | os.PathLike[str] | None,
    ) -> ContractSuite:
        extra = self._coerce_contract_suite(contracts)
        return merge_suites(self.root, [self.contract_suite, extra], name="effective")

    def _clone_boundary_with_protected(
        self,
        boundary: BoundaryPolicy,
        extra_protected: Iterable[str | os.PathLike[str]],
    ) -> BoundaryPolicy:
        return BoundaryPolicy(
            boundary.root,
            boundary.rules,
            protected_paths=[*boundary.protected_paths, *list(extra_protected)],
            case_sensitive=boundary.case_sensitive,
        )

    # ------------------------------------------------------------------
    # 只读校验
    # ------------------------------------------------------------------
    def validate(self, path: str | os.PathLike[str], *, operation: str = "write") -> BoundaryDecision:
        return self.boundary.validate(path, operation=operation)

    def validate_request(self, request: Mapping[str, Any]) -> list[BoundaryDecision]:
        return self.boundary.validate_request(request)

    # ------------------------------------------------------------------
    # 内置语法契约：生产版 _post_check 的可组合化
    # ------------------------------------------------------------------
    def _intrinsic_contract_items(
        self,
        targets: list[Path],
        existing_items: Iterable[ContractItem] = (),
    ) -> list[ContractItem]:
        # 若调用方已经显式声明“config.json 必须可解析”，内置检查不再重复跑一遍。
        # 审计输出里一条事实只应出现一次。
        existing_keys: set[tuple[str, str]] = set()
        for item in existing_items:
            if item.kind not in {"python_compile", "config_parse"} or item.target is None:
                continue
            try:
                candidate = Path(os.fspath(item.target)).expanduser()
                if not candidate.is_absolute():
                    candidate = self.root / candidate
                key = os.path.normcase(os.fspath(candidate.resolve(strict=False)))
                existing_keys.add((item.kind, key))
            except (OSError, TypeError):
                continue

        items: list[ContractItem] = []

        def add(item: ContractItem) -> None:
            try:
                key = os.path.normcase(os.fspath(Path(item.target).resolve(strict=False)))
            except (OSError, TypeError):
                key = os.fspath(item.target)
            if (item.kind, key) not in existing_keys:
                items.append(item)
                existing_keys.add((item.kind, key))

        for target in targets:
            if not os.path.lexists(target) or os.path.islink(target) or not target.is_file():
                continue
            rel = os.path.relpath(os.fspath(target), os.fspath(self.root)).replace(os.sep, "/")
            suffix = target.suffix.lower()
            if suffix == ".py":
                add(ContractItem.python_compile(f"内置:Python语法:{rel}", target))
            elif suffix == ".json":
                add(ContractItem.config_parse(f"内置:JSON可解析:{rel}", target, format="json"))
            elif suffix == ".toml":
                add(ContractItem.config_parse(f"内置:TOML可解析:{rel}", target, format="toml"))
            elif suffix in {".ini", ".cfg"}:
                add(ContractItem.config_parse(f"内置:INI可解析:{rel}", target, format="ini"))
            # YAML 不在标准库内。这里不假装能解析；调用方若改 YAML，应显式注册
            # config_parse(..., format='yaml') 或自定义契约。
        return items

    # ------------------------------------------------------------------
    # 编排主入口
    # ------------------------------------------------------------------
    def modify(
        self,
        targets: str | os.PathLike[str] | Iterable[str | os.PathLike[str]],
        apply_change: ApplyFunc,
        *,
        reason: str,
        contracts: ContractSuite | Iterable[ContractItem] | str | os.PathLike[str] | None = None,
        metadata: dict[str, Any] | None = None,
        operation: str = "custom",
    ) -> ModificationReport:
        """执行一次受守护修改。

        ``apply_change`` 接收 root，真正的写动作由它完成。多目标修改必须把
        所有会被碰的文件/目录都列进 ``targets``；漏列就等于漏备份，这是调用
        方不能委托给 agent 自觉的契约。
        """
        reason_text = str(reason or "").strip()
        if not reason_text:
            raise ValueError("reason 必填：没有原因的框架修改不应发生")
        if not callable(apply_change):
            raise TypeError("apply_change 必须是接收 root 的 callable")

        raw_targets = _as_list(targets)
        if not raw_targets:
            raise ValueError("targets 不能为空")

        effective_suite = self._effective_contract_suite(contracts)
        effective_boundary = self._clone_boundary_with_protected(
            self.boundary,
            effective_suite.definition_paths,
        )
        # 契约文件一旦被用于判定“系统是否还活着”，就成为后续所有修改/回滚的
        # 永久保护区；不能只在这一次调用里临时有效。
        self.boundary = effective_boundary
        decisions = effective_boundary.validate_many(raw_targets, operation=operation)
        boundary_dicts = [item.to_dict() for item in decisions]
        denied = [item for item in decisions if not item.allowed]
        if denied:
            first = denied[0]
            return ModificationReport(
                status="rejected",
                ok=False,
                phase="boundary",
                message=f"边界拦截：{first.reason}",
                reason=reason_text,
                boundary=boundary_dicts,
                error=first.reason,
            )

        prepared: list[tuple[Path, str]] = []
        seen_targets: set[str] = set()
        try:
            for raw in raw_targets:
                logical, rel = self.backup_manager.logical_target(raw)
                key = os.path.normcase(os.fspath(logical))
                if key not in seen_targets:
                    seen_targets.add(key)
                    prepared.append((logical, rel))
        except Exception as exc:  # noqa: BLE001
            return ModificationReport(
                status="rejected",
                ok=False,
                phase="boundary",
                message=f"目标路径不安全：{exc}",
                reason=reason_text,
                boundary=boundary_dicts,
                error=str(exc),
            )

        logical_targets = [item[0] for item in prepared]
        rel_targets = [item[1] for item in prepared]

        custom_item_count = len(effective_suite.items)
        if self.require_contracts and custom_item_count == 0:
            return ModificationReport(
                status="rejected",
                ok=False,
                phase="contract",
                message="边界已通过，但未注册任何自定义契约；require_contracts=True 拒绝裸改",
                reason=reason_text,
                targets=rel_targets,
                boundary=boundary_dicts,
                error="missing contracts",
            )

        try:
            snapshot = self.backup_manager.snapshot(
                logical_targets,
                reason=reason_text,
                metadata={"operation": operation, **(metadata or {})},
            )
        except Exception as exc:  # noqa: BLE001
            return ModificationReport(
                status="backup_failed",
                ok=False,
                phase="backup",
                message=f"强制备份失败，修改未开始：{exc}",
                reason=reason_text,
                targets=rel_targets,
                boundary=boundary_dicts,
                error=str(exc),
            )

        apply_error = ""
        try:
            apply_change(self.root)
        except Exception as exc:  # noqa: BLE001 - 编排器必须把应用失败转成回滚流程
            apply_error = f"{type(exc).__name__}: {exc}"

        if apply_error:
            rollback = self._rollback(snapshot, effective_boundary)
            report = self._report_after_rollback(
                snapshot=snapshot,
                rollback=rollback,
                reason=reason_text,
                targets=rel_targets,
                boundary=boundary_dicts,
                phase="apply",
                original_error=apply_error,
                contract_dict=None,
            )
            self._record_result(snapshot, report)
            return report

        intrinsic = self._intrinsic_contract_items(logical_targets, effective_suite.items)
        contract_report = effective_suite.run(extra_items=intrinsic)
        contract_dict = contract_report.to_dict()
        if not contract_report.passed:
            rollback = self._rollback(snapshot, effective_boundary)
            detail = "；".join(
                f"{item.name}: {item.detail}" for item in contract_report.failed_required[:5]
            )
            report = self._report_after_rollback(
                snapshot=snapshot,
                rollback=rollback,
                reason=reason_text,
                targets=rel_targets,
                boundary=boundary_dicts,
                phase="contract",
                original_error=detail or contract_report.summary(),
                contract_dict=contract_dict,
            )
            self._record_result(snapshot, report)
            return report

        report = ModificationReport(
            status="applied",
            ok=True,
            phase="done",
            message=f"修改已保留：{contract_report.summary()}；快照 {snapshot.snapshot_id} 可回滚",
            reason=reason_text,
            targets=rel_targets,
            snapshot_id=snapshot.snapshot_id,
            boundary=boundary_dicts,
            contract_report=contract_dict,
        )
        self._record_result(snapshot, report)
        return report

    # 兼容语义更直观的别名：run 就是 modify。
    run = modify

    def _rollback(self, snapshot: Snapshot, boundary: BoundaryPolicy) -> RollbackReport:
        manager = RollbackManager(
            self.root,
            self.backup_root,
            boundary=boundary,
        )
        # 使用同一个 BackupManager，避免回滚前安全备份触发另一套保留策略。
        manager.backups = self.backup_manager
        return manager.restore(snapshot.snapshot_id, safety_backup=True)

    @staticmethod
    def _report_after_rollback(
        *,
        snapshot: Snapshot,
        rollback: RollbackReport,
        reason: str,
        targets: list[str],
        boundary: list[dict[str, Any]],
        phase: str,
        original_error: str,
        contract_dict: dict[str, Any] | None,
    ) -> ModificationReport:
        rollback_dict = rollback.to_dict()
        if rollback.ok:
            return ModificationReport(
                status="rolled_back",
                ok=False,
                phase=phase,
                message=f"{'修改应用' if phase == 'apply' else '契约自检'}失败，已自动回滚到修改前状态",
                reason=reason,
                targets=targets,
                snapshot_id=snapshot.snapshot_id,
                boundary=boundary,
                contract_report=contract_dict,
                rollback_report=rollback_dict,
                error=original_error,
            )
        return ModificationReport(
            status="rollback_failed",
            ok=False,
            phase=phase,
            message="修改失败且自动回滚也失败；需要人工立即接管",
            reason=reason,
            targets=targets,
            snapshot_id=snapshot.snapshot_id,
            boundary=boundary,
            contract_report=contract_dict,
            rollback_report=rollback_dict,
            error=original_error + "；rollback: " + "；".join(rollback.errors),
        )

    def _record_result(self, snapshot: Snapshot, report: ModificationReport) -> None:
        try:
            self.backup_manager.write_result(snapshot.snapshot_id, report.to_dict())
        except Exception:
            # 审计写入失败不能反过来毁掉已经完成的恢复/保留决策。
            pass

    # ------------------------------------------------------------------
    # 文件修改便捷入口：对应生产版 arch_change 的 write/patch 双模式
    # ------------------------------------------------------------------
    def modify_file(
        self,
        path: str | os.PathLike[str],
        *,
        mode: str,
        reason: str,
        content: str | bytes | None = None,
        old_string: str | None = None,
        new_string: str | None = None,
        encoding: str = "utf-8",
        contracts: ContractSuite | Iterable[ContractItem] | str | os.PathLike[str] | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> ModificationReport:
        mode_text = str(mode or "").strip().lower()
        if mode_text not in {"write", "patch", "delete"}:
            raise ValueError("mode 只支持 write / patch / delete")

        def apply(_root: Path) -> None:
            target, _rel = self.backup_manager.logical_target(path)
            if mode_text == "write":
                if content is None:
                    raise MutationError("mode=write 需要 content")
                if isinstance(content, bytes):
                    atomic_write_bytes(target, content)
                else:
                    atomic_write_text(target, str(content), encoding=encoding)
                return
            if mode_text == "patch":
                old = str(old_string or "")
                if not old:
                    raise MutationError("mode=patch 需要非空 old_string")
                if new_string is None:
                    raise MutationError("mode=patch 需要 new_string（允许空字符串，但不允许省略）")
                if not target.is_file():
                    raise MutationError(f"patch 目标不存在或不是文件: {target}")
                text = target.read_text(encoding=encoding)
                count = text.count(old)
                if count != 1:
                    raise MutationError(f"old_string 出现 {count} 次（要求恰好 1 次），未写入")
                atomic_write_text(target, text.replace(old, str(new_string), 1), encoding=encoding)
                return
            remove_path(target)

        return self.modify(
            [path],
            apply,
            reason=reason,
            contracts=contracts,
            metadata=metadata,
            operation=mode_text,
        )

    def write_file(
        self,
        path: str | os.PathLike[str],
        content: str | bytes,
        *,
        reason: str,
        contracts: ContractSuite | Iterable[ContractItem] | str | os.PathLike[str] | None = None,
    ) -> ModificationReport:
        return self.modify_file(path, mode="write", content=content, reason=reason, contracts=contracts)

    def patch_file(
        self,
        path: str | os.PathLike[str],
        *,
        old_string: str,
        new_string: str,
        reason: str,
        contracts: ContractSuite | Iterable[ContractItem] | str | os.PathLike[str] | None = None,
    ) -> ModificationReport:
        return self.modify_file(
            path,
            mode="patch",
            old_string=old_string,
            new_string=new_string,
            reason=reason,
            contracts=contracts,
        )

    def delete_path(
        self,
        path: str | os.PathLike[str],
        *,
        reason: str,
        contracts: ContractSuite | Iterable[ContractItem] | str | os.PathLike[str] | None = None,
    ) -> ModificationReport:
        return self.modify_file(path, mode="delete", reason=reason, contracts=contracts)

    def manual_rollback(self, snapshot_id: str, *, safety_backup: bool = True) -> RollbackReport:
        """人工按 snapshot_id 回滚。仍受同一套保护区约束。"""
        manager = RollbackManager(self.root, self.backup_root, boundary=self.boundary)
        manager.backups = self.backup_manager
        return manager.restore(snapshot_id, safety_backup=safety_backup)

    def describe(self) -> dict[str, Any]:
        """导出当前门面配置，供 agent 在动手前自省。"""
        return {
            "root": str(self.root),
            "backup_root": str(self.backup_root),
            "keep_backups": self.backup_manager.keep,
            "require_contracts": self.require_contracts,
            "boundary": self.boundary.to_dict(),
            "contracts": self.contract_suite.to_dict(),
        }
