"""backup.py — 修改前强制快照：文件级、目录级，保留 N 代。

Hermes 生产机制里最重要的一条不是“备份”两个字，而是顺序：

    先拿到可恢复的完整快照，才允许碰目标；备份失败 = 修改取消。

本模块不关心白名单（那是 boundary.py 的职责），但它仍然守住两条底线：

* 目标必须位于调用方声明的 root 内；
* 若符号链接解析后逃出 root，拒绝快照。

快照是文件系统里的普通目录，不依赖数据库。文件才是真相，目录就是台账。
"""
from __future__ import annotations

import copy
import hashlib
import json
import os
import re
import shutil
import tempfile
import uuid
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable

from .boundary import is_within


class BackupError(RuntimeError):
    """快照无法建立或快照数据不合法。调用方必须把它当成修改中止信号。"""


@dataclass(frozen=True)
class Snapshot:
    """一次快照的句柄。manifest 是防御性副本，可安全序列化。"""

    snapshot_id: str
    path: Path
    manifest: dict[str, Any]

    def to_dict(self) -> dict[str, Any]:
        data = copy.deepcopy(self.manifest)
        data["snapshot_path"] = str(self.path)
        return data


_SNAPSHOT_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")
_SCHEMA = "selfmod-snapshot/v1"


def validate_snapshot_id(snapshot_id: str) -> str:
    """校验快照 id，防止把 id 当路径片段时发生穿越。"""
    text = str(snapshot_id or "").strip()
    if not _SNAPSHOT_ID_RE.fullmatch(text) or ".." in text:
        raise BackupError(f"非法 snapshot_id: {snapshot_id!r}")
    return text


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def digest_path(path: str | os.PathLike[str]) -> str:
    """计算文件/目录/符号链接的内容指纹。

    目录指纹包含相对路径、空目录、符号链接目标和文件内容；不包含 mtime，
    因为恢复后的 mtime 允许有细微差异，内容一致才算恢复成功。
    """
    target = Path(path)
    digest = hashlib.sha256()

    def feed(kind: str, rel: str, payload: bytes = b"") -> None:
        digest.update(kind.encode("utf-8"))
        digest.update(b"\0")
        digest.update(rel.replace(os.sep, "/").encode("utf-8"))
        digest.update(b"\0")
        digest.update(payload)
        digest.update(b"\n")

    if os.path.islink(target):
        feed("symlink", ".", os.readlink(target).encode("utf-8", errors="surrogateescape"))
        return digest.hexdigest()
    if target.is_file():
        feed("file", ".", _sha256_file(target).encode("ascii"))
        return digest.hexdigest()
    if not target.is_dir():
        raise BackupError(f"无法计算指纹，目标不是文件/目录/符号链接: {target}")

    feed("dir", ".")
    for current, dirnames, filenames in os.walk(target, followlinks=False):
        dirnames.sort(key=str.casefold)
        filenames.sort(key=str.casefold)
        current_path = Path(current)
        rel_dir = current_path.relative_to(target).as_posix()
        if rel_dir == ".":
            rel_dir = ""
        for dirname in list(dirnames):
            full = current_path / dirname
            rel = f"{rel_dir}/{dirname}".strip("/")
            if os.path.islink(full):
                feed("symlink", rel, os.readlink(full).encode("utf-8", errors="surrogateescape"))
                # 不进入符号链接目录，避免把 root 外的世界卷进快照指纹。
                dirnames.remove(dirname)
            else:
                feed("dir", rel)
        for filename in filenames:
            full = current_path / filename
            rel = f"{rel_dir}/{filename}".strip("/")
            if os.path.islink(full):
                feed("symlink", rel, os.readlink(full).encode("utf-8", errors="surrogateescape"))
            elif full.is_file():
                feed("file", rel, _sha256_file(full).encode("ascii"))
    return digest.hexdigest()


def atomic_write_json(path: Path, data: dict[str, Any]) -> None:
    """同目录临时文件 + os.replace，避免半写 JSON 成为“真相”。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=path.name + ".", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            json.dump(data, handle, ensure_ascii=False, indent=2)
            handle.write("\n")
        os.replace(tmp_name, path)
    finally:
        try:
            if os.path.exists(tmp_name):
                os.unlink(tmp_name)
        except OSError:
            pass


class BackupManager:
    """管理 root 的快照库。

    ``backup_root`` 默认是 ``root/_selfmod_backups``。保留代数 ``keep`` 指
    成功落盘的快照代数；快照 id 按时间排序，最旧的先淘汰。
    """

    def __init__(
        self,
        root: str | os.PathLike[str],
        backup_root: str | os.PathLike[str] | None = None,
        *,
        keep: int = 20,
    ) -> None:
        if root is None or str(root).strip() == "":
            raise BackupError("root 必填：备份不接受隐式当前目录")
        self.root = Path(root).expanduser().resolve(strict=False)
        if backup_root is None:
            self.backup_root = self.root / "_selfmod_backups"
        else:
            backup_candidate = Path(backup_root).expanduser()
            if not backup_candidate.is_absolute():
                backup_candidate = self.root / backup_candidate
            self.backup_root = backup_candidate.resolve(strict=False)
        if int(keep) < 1:
            raise BackupError("keep 必须 >= 1；不允许建立‘不留后路’的备份器")
        self.keep = int(keep)
        self.backup_root.mkdir(parents=True, exist_ok=True)

    # ------------------------------------------------------------------
    # 路径规范化：安全与忠实要同时成立
    # ------------------------------------------------------------------
    def logical_target(self, path: str | os.PathLike[str]) -> tuple[Path, str]:
        """返回（应操作的逻辑路径, root 相对路径）。

        ``Path.resolve()`` 会把符号链接折叠掉；那适合边界校验，却不适合备份，
        因为备份要恢复的是“这个位置原来是什么”，包括它是不是符号链接。
        因此这里同时计算两条路径：

        * logical：不折叠最后一级符号链接，作为实际操作位置；
        * resolved：折叠符号链接，用来确认它不会逃出 root。
        """
        raw = os.fspath(path).strip().strip('"')
        if not raw:
            raise BackupError("快照目标路径不能为空")
        candidate = Path(raw).expanduser()
        if not candidate.is_absolute():
            candidate = self.root / candidate
        logical = Path(os.path.abspath(os.fspath(candidate)))
        if not is_within(logical, self.root):
            raise BackupError(f"快照目标越界（逻辑路径不在 root 内）: {logical}")
        if os.path.islink(logical):
            # 最后一级符号链接本身是可以快照的状态（我们只记录 link target，不跟随
            # 它复制内容）。但父目录不能借链接逃出 root，否则“读链接文字”这个动作
            # 本身已经站在了外面。
            parent_resolved = logical.parent.resolve(strict=False)
            if not is_within(parent_resolved, self.root):
                raise BackupError(f"快照目标父目录经符号链接解析后逃出 root: {logical.parent}")
        else:
            resolved = logical.resolve(strict=False)
            if not is_within(resolved, self.root):
                raise BackupError(f"快照目标越界（符号链接解析后逃出 root）: {logical}")
        rel = os.path.relpath(os.fspath(logical), os.fspath(self.root)).replace(os.sep, "/")
        if rel == ".":
            rel = ""
        if rel.startswith("../") or rel == "..":
            raise BackupError(f"快照目标越界: {logical}")
        return logical, rel

    def _snapshot_dir(self, snapshot_id: str) -> Path:
        return self.backup_root / validate_snapshot_id(snapshot_id)

    def _check_overlaps(self, targets: list[Path]) -> None:
        ordered = sorted((os.path.normcase(os.fspath(path)) for path in targets), key=len)
        for index, first in enumerate(ordered):
            for second in ordered[index + 1:]:
                if first == second:
                    continue
                if is_within(second, first) or is_within(first, second):
                    raise BackupError(
                        "快照目标互相嵌套，恢复语义会有歧义；请拆成两次修改: "
                        f"{first} <-> {second}"
                    )

    @staticmethod
    def _reject_if_backup_inside_target(target: Path, backup_root: Path) -> None:
        if target.is_dir() and is_within(backup_root, target):
            raise BackupError(
                "不能把包含备份库的目录整树快照进备份库（会递归复制自身）；"
                "请把 backup_root 放到该目录外，或缩小修改目标"
            )

    # ------------------------------------------------------------------
    # 建快照
    # ------------------------------------------------------------------
    def snapshot(
        self,
        paths: str | os.PathLike[str] | Iterable[str | os.PathLike[str]],
        *,
        reason: str = "",
        metadata: dict[str, Any] | None = None,
        prune_exclude: Iterable[str] = (),
    ) -> Snapshot:
        """为一组目标建立同一版本的快照。

        目标可以不存在：这也是状态。回滚时“原来不存在”意味着删除修改后
        新建的目标，而不是凭空造一个空文件。
        """
        if isinstance(paths, (str, os.PathLike)):
            raw_paths = [paths]
        else:
            raw_paths = list(paths)
        if not raw_paths:
            raise BackupError("快照目标不能为空")

        prepared: list[tuple[Path, str]] = []
        seen: set[str] = set()
        for raw in raw_paths:
            logical, rel = self.logical_target(raw)
            key = os.path.normcase(os.fspath(logical))
            if key not in seen:
                seen.add(key)
                prepared.append((logical, rel))
        targets = [item[0] for item in prepared]
        self._check_overlaps(targets)
        for target in targets:
            self._reject_if_backup_inside_target(target, self.backup_root)

        # 同一秒内可能发生多次自动备份（修改快照 + 回滚前安全快照）。id 必须
        # 单调到微秒，不能靠 uuid 尾巴碰巧排序——保留 N 代按名字淘汰时，顺序就是生死。
        snapshot_id = datetime.now().strftime("%Y%m%d-%H%M%S-%f") + "-" + uuid.uuid4().hex[:8]
        final_dir = self._snapshot_dir(snapshot_id)
        staging_dir = self.backup_root / (".staging-" + snapshot_id)
        if staging_dir.exists():
            shutil.rmtree(staging_dir, ignore_errors=True)
        staging_dir.mkdir(parents=True, exist_ok=False)

        entries: list[dict[str, Any]] = []
        try:
            for index, (target, rel) in enumerate(prepared):
                payload_rel = f"payload/{index:04d}"
                payload = staging_dir / payload_rel
                entry: dict[str, Any] = {
                    "relative_path": rel,
                    "existed": os.path.lexists(target),
                    "kind": "missing",
                    "payload_path": None,
                    "sha256": None,
                    "size": None,
                }
                if os.path.lexists(target):
                    payload.parent.mkdir(parents=True, exist_ok=True)
                    if os.path.islink(target):
                        entry.update({
                            "kind": "symlink",
                            "payload_path": payload_rel,
                            "link_target": os.readlink(target),
                            "link_target_is_directory": os.path.isdir(target),
                            "size": 0,
                        })
                        payload.write_text(os.readlink(target), encoding="utf-8", errors="surrogateescape")
                    elif target.is_file():
                        shutil.copy2(target, payload)
                        entry.update({
                            "kind": "file",
                            "payload_path": payload_rel,
                            "size": target.stat().st_size,
                        })
                    elif target.is_dir():
                        shutil.copytree(target, payload, symlinks=True)
                        entry.update({
                            "kind": "dir",
                            "payload_path": payload_rel,
                        })
                    else:
                        raise BackupError(f"不支持的文件类型，无法快照: {target}")
                    entry["sha256"] = digest_path(target)
                entries.append(entry)

            manifest: dict[str, Any] = {
                "schema": _SCHEMA,
                "snapshot_id": snapshot_id,
                "created_at": datetime.now().astimezone().isoformat(timespec="seconds"),
                "root_relative": True,
                "reason": str(reason or ""),
                "entries": entries,
                "metadata": copy.deepcopy(metadata or {}),
            }
            atomic_write_json(staging_dir / "manifest.json", manifest)
            os.rename(staging_dir, final_dir)
        except Exception:
            shutil.rmtree(staging_dir, ignore_errors=True)
            raise

        self.prune(exclude=set(prune_exclude) | {snapshot_id})
        return Snapshot(snapshot_id, final_dir, copy.deepcopy(manifest))

    # ------------------------------------------------------------------
    # 读取与保留代数
    # ------------------------------------------------------------------
    def load(self, snapshot_id: str) -> Snapshot:
        snapshot_id = validate_snapshot_id(snapshot_id)
        path = self._snapshot_dir(snapshot_id)
        manifest_path = path / "manifest.json"
        try:
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        except Exception as exc:  # noqa: BLE001
            raise BackupError(f"快照 manifest 读取失败: {manifest_path}: {exc}") from exc
        if not isinstance(manifest, dict) or manifest.get("schema") != _SCHEMA:
            raise BackupError(f"快照 schema 不支持: {manifest_path}")
        if manifest.get("snapshot_id") != snapshot_id:
            raise BackupError(f"快照 id 与 manifest 不一致: {snapshot_id}")
        if not isinstance(manifest.get("entries"), list):
            raise BackupError(f"快照 entries 形状不合法: {manifest_path}")
        return Snapshot(snapshot_id, path, manifest)

    def list_snapshots(self) -> list[Snapshot]:
        """按创建顺序列出可读快照；坏快照不静默吞掉，而是跳过并留给审计。"""
        if not self.backup_root.is_dir():
            return []
        output: list[Snapshot] = []
        for child in sorted(self.backup_root.iterdir(), key=lambda item: item.name):
            if not child.is_dir() or child.name.startswith(".staging-"):
                continue
            try:
                output.append(self.load(child.name))
            except BackupError:
                continue
        return output

    def prune(self, *, exclude: set[str] | None = None) -> list[str]:
        """保留最新 N 代可淘汰快照，返回被删除的 snapshot_id 列表。

        ``exclude`` 是临时 pin：正在被恢复的一代不能因为“保留代数”而在
        操作半途被自己删掉。pin 会让淘汰顺序停在这里——宁可暂时多保留一代，
        也绝不为了凑够 N 去删除比 pin 更新的快照（那可能是刚建好的安全副本）。
        """
        exclude = set(exclude or set())
        snapshots = self.list_snapshots()  # id 前缀按时间单调，列表即旧 -> 新
        excess = max(0, len(snapshots) - self.keep)
        if excess <= 0:
            return []
        removed: list[str] = []
        for snap in snapshots:
            if excess <= 0:
                break
            if snap.snapshot_id in exclude:
                break
            shutil.rmtree(snap.path, ignore_errors=True)
            removed.append(snap.snapshot_id)
            excess -= 1
        return removed

    def write_result(self, snapshot_id: str, report: dict[str, Any]) -> None:
        """把一次修改编排结果写回快照目录，形成闭环审计。"""
        snap = self.load(snapshot_id)
        atomic_write_json(snap.path / "result.json", report)
