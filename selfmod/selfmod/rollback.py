"""rollback.py — 按快照恢复修改前状态。

回滚不是一种“撤销编辑”的玄学，而是一次受约束的文件系统恢复：

1. 先读 manifest，确认快照 schema、payload、指纹都完整；
2. 能备份当前状态就再备份一次（回滚本身也留退路）；
3. 原来存在就恢复原来的文件/目录/符号链接，原来不存在就删掉新建物；
4. 恢复后重新算指纹，验证“看起来恢复了”不是口头恢复。

多目标、跨目录恢复在操作系统层面没有真正事务。这里的工程承诺是：
**修改前预检尽量把失败挡在动手之前；单文件用原子替换；失败项逐项报告，
不粉饰成全绿。** 这也是为什么契约自检应当小、快、确定。
"""
from __future__ import annotations

import os
import shutil
import stat
import tempfile
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable

from .backup import BackupError, BackupManager, Snapshot, digest_path
from .boundary import BoundaryPolicy, intrinsic_protected_paths, is_within


class RollbackError(RuntimeError):
    """快照恢复无法安全开始或恢复后验证失败。"""


@dataclass
class RollbackEntryResult:
    path: str
    ok: bool
    action: str
    detail: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "path": self.path,
            "ok": self.ok,
            "action": self.action,
            "detail": self.detail,
        }


@dataclass
class RollbackReport:
    snapshot_id: str
    ok: bool
    entries: list[RollbackEntryResult] = field(default_factory=list)
    safety_snapshot_id: str | None = None
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "snapshot_id": self.snapshot_id,
            "ok": self.ok,
            "entries": [entry.to_dict() for entry in self.entries],
            "safety_snapshot_id": self.safety_snapshot_id,
            "errors": list(self.errors),
            "warnings": list(self.warnings),
        }


def _remove_readonly(func, path, _exc_info) -> None:
    """Windows 只读文件会让 rmtree 失败；恢复语义要求尽力清掉旧状态。"""
    try:
        os.chmod(path, stat.S_IWRITE | stat.S_IREAD)
        func(path)
    except OSError:
        pass


def remove_path(path: Path) -> None:
    """删除文件、符号链接或整棵目录；不存在视为已达成。"""
    if not os.path.lexists(path):
        return
    if os.path.islink(path) or path.is_file():
        try:
            path.unlink()
            return
        except PermissionError:
            os.chmod(path, stat.S_IWRITE | stat.S_IREAD)
            path.unlink()
            return
    if path.is_dir():
        shutil.rmtree(path, onerror=_remove_readonly)
        return
    # 冷门文件类型不猜测语义，按单节点删除失败会显式上浮。
    path.unlink()


def _valid_relative_path(rel: Any) -> str:
    text = str(rel or "").replace("\\", "/")
    if text.startswith("/") or ":" in text:
        raise RollbackError(f"快照内的相对路径不合法: {rel!r}")
    parts = [part for part in text.split("/") if part not in {"", "."}]
    if any(part == ".." for part in parts):
        raise RollbackError(f"快照内的相对路径包含穿越段: {rel!r}")
    return "/".join(parts)


def _payload_path(snapshot: Snapshot, entry: dict[str, Any]) -> Path:
    rel = _valid_relative_path(entry.get("payload_path"))
    if not rel:
        raise RollbackError("快照 entry 缺 payload_path")
    payload = snapshot.path / Path(*rel.split("/"))
    if not is_within(payload, snapshot.path):
        raise RollbackError(f"快照 payload 越界: {rel!r}")
    return payload


class RollbackManager:
    """按 BackupManager 生成的快照恢复 root。"""

    def __init__(
        self,
        root: str | os.PathLike[str],
        backup_root: str | os.PathLike[str] | None = None,
        *,
        boundary: BoundaryPolicy | None = None,
    ) -> None:
        self.backups = BackupManager(root, backup_root)
        self.root = self.backups.root
        self.backup_root = self.backups.backup_root
        self.boundary = boundary

    def _target_from_entry(self, rel_value: Any) -> tuple[Path, str]:
        rel = _valid_relative_path(rel_value)
        if not rel:
            # 允许备份器在未来支持整 root 快照，但恢复整 root 意味着删除/替换
            # 当前工作根本身；这不是自修改包应该默默做的事。
            raise RollbackError("拒绝恢复 root 本身；请按子目录粒度快照和回滚")
        target = Path(os.path.abspath(os.fspath(self.root / Path(*rel.split("/")))))
        if not is_within(target, self.root):
            raise RollbackError(f"快照目标越界: {rel}")
        # 最后一级可以是失效/越界符号链接：恢复时会先摘掉这个链接本身，不会
        # 跟随它写外部世界。但父目录若已经解析出 root，继续操作就会真的碰外部，
        # 必须在动手前拒绝。
        parent_resolved = target.parent.resolve(strict=False)
        if not is_within(parent_resolved, self.root):
            raise RollbackError(f"目标父目录经符号链接解析后越界: {target.parent}")
        return target, rel

    def _check_protected(self, target: Path) -> None:
        # 即使调用方没有传 boundary，包自身和备份库也永远不可被“回滚”覆盖。
        # 防自毁不是策略默认值，而是不可授权关闭的底层不变量。
        protected_zones = [*intrinsic_protected_paths(), self.backup_root]
        if self.boundary is not None:
            protected_zones.extend(self.boundary.protected_paths)
        candidates = [target]
        try:
            candidates.append(target.resolve(strict=False))
        except OSError:
            pass
        for candidate in candidates:
            for protected in protected_zones:
                if is_within(candidate, protected):
                    raise RollbackError(
                        f"回滚目标位于安全机制保护区，拒绝覆盖: {candidate}（{protected}）"
                    )

    def _prevalidate_snapshot(self, snapshot: Snapshot) -> list[tuple[dict[str, Any], Path, str]]:
        entries = snapshot.manifest.get("entries")
        if not isinstance(entries, list) or not entries:
            raise RollbackError("快照 entries 为空或形状不合法")
        prepared: list[tuple[dict[str, Any], Path, str]] = []
        for entry in entries:
            if not isinstance(entry, dict):
                raise RollbackError("快照 entry 不是对象")
            target, rel = self._target_from_entry(entry.get("relative_path"))
            self._check_protected(target)
            existed = bool(entry.get("existed"))
            kind = str(entry.get("kind") or "")
            if not existed:
                if kind != "missing":
                    raise RollbackError(f"快照 entry existed=false 但 kind={kind!r}: {rel}")
                prepared.append((entry, target, rel))
                continue
            payload = _payload_path(snapshot, entry)
            if not os.path.lexists(payload):
                raise RollbackError(f"快照 payload 缺失: {rel} -> {payload}")
            expected = str(entry.get("sha256") or "")
            if kind in {"file", "dir"}:
                actual = digest_path(payload)
                if expected and actual != expected:
                    raise RollbackError(f"快照 payload 指纹损坏: {rel}")
            elif kind == "symlink":
                try:
                    stored = payload.read_text(encoding="utf-8", errors="surrogateescape")
                except OSError as exc:
                    raise RollbackError(f"快照符号链接 payload 读取失败: {rel}: {exc}") from exc
                if stored != str(entry.get("link_target") or ""):
                    raise RollbackError(f"快照符号链接 payload 与 manifest 不一致: {rel}")
            else:
                raise RollbackError(f"快照 entry kind 不支持: {kind!r}")
            prepared.append((entry, target, rel))

        # BackupManager 在建快照时已经拒绝嵌套目标；这里再查一次，是为了防止
        # 手工篡改 manifest 后借恢复顺序制造歧义。
        ordered = sorted((os.path.normcase(os.fspath(target)) for _e, target, _r in prepared), key=len)
        for index, first in enumerate(ordered):
            for second in ordered[index + 1:]:
                if first != second and (is_within(second, first) or is_within(first, second)):
                    raise RollbackError(f"快照目标互相嵌套，拒绝恢复: {first} <-> {second}")
        return prepared

    # ------------------------------------------------------------------
    # 三类恢复原语
    # ------------------------------------------------------------------
    @staticmethod
    def _restore_file(payload: Path, target: Path) -> None:
        target.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(prefix=target.name + ".restore-", dir=str(target.parent))
        os.close(fd)
        try:
            # 先把 payload 完整复制到同目录临时文件，再替换目标。目标若是不相容
            # 的目录才提前移除；普通文件/符号链接由 os.replace 原子顶替。
            if os.path.lexists(target) and not os.path.islink(target) and target.is_dir():
                remove_path(target)
            shutil.copy2(payload, tmp_name)
            try:
                os.replace(tmp_name, target)
            except PermissionError:
                if os.path.lexists(target) and not os.path.isdir(target):
                    os.chmod(target, stat.S_IWRITE | stat.S_IREAD)
                os.replace(tmp_name, target)
        finally:
            try:
                if os.path.exists(tmp_name):
                    os.unlink(tmp_name)
            except OSError:
                pass

    @staticmethod
    def _restore_symlink(entry: dict[str, Any], target: Path) -> None:
        target.parent.mkdir(parents=True, exist_ok=True)
        remove_path(target)
        link_target = str(entry.get("link_target") or "")
        if not link_target:
            raise RollbackError("symlink entry 缺 link_target")
        os.symlink(
            link_target,
            target,
            target_is_directory=bool(entry.get("link_target_is_directory")),
        )

    @staticmethod
    def _restore_dir(payload: Path, target: Path) -> None:
        target.parent.mkdir(parents=True, exist_ok=True)
        token = uuid.uuid4().hex[:8]
        staged = target.parent / (".selfmod-restore-new-" + token)
        old = target.parent / (".selfmod-restore-old-" + token)
        shutil.rmtree(staged, ignore_errors=True)
        shutil.rmtree(old, ignore_errors=True)
        shutil.copytree(payload, staged, symlinks=True)
        moved_old = False
        try:
            if os.path.lexists(target):
                os.rename(target, old)
                moved_old = True
            os.rename(staged, target)
        except Exception:
            # 新目录没换上去时，尽力把旧目录放回去。这里仍不是事务，但不把
            # 可逆错误粉饰成不可逆灾难。
            if moved_old and not os.path.lexists(target) and os.path.lexists(old):
                try:
                    os.rename(old, target)
                    moved_old = False
                except OSError:
                    pass
            shutil.rmtree(staged, ignore_errors=True)
            raise
        if os.path.lexists(old):
            remove_path(old)

    def _restore_entry(
        self,
        snapshot: Snapshot,
        entry: dict[str, Any],
        target: Path,
        rel: str,
    ) -> RollbackEntryResult:
        kind = str(entry.get("kind") or "missing")
        try:
            if not bool(entry.get("existed")):
                remove_path(target)
                if os.path.lexists(target):
                    raise RollbackError("删除后目标仍存在")
                return RollbackEntryResult(rel, True, "removed-new-file", "目标原来不存在，已删除修改后新建物")

            payload = _payload_path(snapshot, entry)
            if kind == "file":
                self._restore_file(payload, target)
            elif kind == "dir":
                self._restore_dir(payload, target)
            elif kind == "symlink":
                self._restore_symlink(entry, target)
            else:
                raise RollbackError(f"不支持的快照类型: {kind}")

            expected = str(entry.get("sha256") or "")
            if expected and digest_path(target) != expected:
                raise RollbackError("恢复后指纹与快照不一致")
            return RollbackEntryResult(rel, True, f"restored-{kind}", "恢复后指纹验证通过")
        except Exception as exc:  # noqa: BLE001 - 逐项记录，继续抢救其他目标
            return RollbackEntryResult(rel, False, "restore-failed", str(exc))

    # ------------------------------------------------------------------
    # 主入口
    # ------------------------------------------------------------------
    def restore(
        self,
        snapshot_id: str,
        *,
        safety_backup: bool = True,
    ) -> RollbackReport:
        """恢复快照。返回值永远说明逐项结果，不用异常掩盖半路上的事实。"""
        errors: list[str] = []
        warnings: list[str] = []
        try:
            snapshot = self.backups.load(snapshot_id)
            prepared = self._prevalidate_snapshot(snapshot)
        except Exception as exc:  # noqa: BLE001
            return RollbackReport(str(snapshot_id), False, errors=[str(exc)])

        safety_snapshot_id: str | None = None
        if safety_backup:
            try:
                safety = self.backups.snapshot(
                    [target for _entry, target, _rel in prepared],
                    reason=f"回滚 {snapshot.snapshot_id} 前的现状备份",
                    metadata={"rollback_of": snapshot.snapshot_id},
                    prune_exclude={snapshot.snapshot_id},
                )
                safety_snapshot_id = safety.snapshot_id
            except Exception as exc:  # noqa: BLE001
                # 自动回滚的第一优先级是离开坏状态，而不是因为“保险箱门坏了”
                # 就继续住在着火的房子里。警告留下，恢复继续。
                warnings.append(f"回滚前现状备份失败，仍继续恢复: {exc}")

        results: list[RollbackEntryResult] = []
        for entry, target, rel in prepared:
            results.append(self._restore_entry(snapshot, entry, target, rel))

        errors.extend(entry.detail for entry in results if not entry.ok)
        ok = bool(results) and all(entry.ok for entry in results)
        return RollbackReport(
            snapshot.snapshot_id,
            ok,
            entries=results,
            safety_snapshot_id=safety_snapshot_id,
            errors=errors,
            warnings=warnings,
        )


def rollback_snapshot(
    root: str | os.PathLike[str],
    backup_root: str | os.PathLike[str] | None,
    snapshot_id: str,
    *,
    boundary: BoundaryPolicy | None = None,
    safety_backup: bool = True,
) -> RollbackReport:
    """函数式便捷入口。"""
    manager = RollbackManager(root, backup_root, boundary=boundary)
    return manager.restore(snapshot_id, safety_backup=safety_backup)
