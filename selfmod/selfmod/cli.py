"""cli.py — python -m selfmod 的运维入口。

CLI 只暴露三类安全动作：

* check：边界/契约检查，不修改；
* backup：显式建快照；
* rollback：按快照恢复。

真正的“应用修改”入口刻意不放 CLI：修改内容通常来自 agent 的 Python 编排层，
CLI 只做可审计、可恢复的基础操作。
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Any

from .backup import BackupManager
from .boundary import BoundaryPolicy, BoundaryRule
from .contract import load_contract_file
from .rollback import RollbackManager


def _print(data: dict[str, Any]) -> None:
    print(json.dumps(data, ensure_ascii=False, indent=2))


def _read_rules_file(path: Path) -> list[BoundaryRule]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:  # noqa: BLE001
        raise ValueError(f"边界规则文件读取失败: {path}: {exc}") from exc
    rows = data.get("rules") if isinstance(data, dict) else None
    if not isinstance(rows, list):
        raise ValueError(f"边界规则文件缺 rules 列表: {path}")
    return [BoundaryRule(str(row.get("action") or ""), str(row.get("pattern") or ""),
                         str(row.get("reason") or "")) for row in rows]


def _policy_from_args(args: argparse.Namespace, *, default_allow: bool = False) -> BoundaryPolicy:
    root = Path(args.root).expanduser().resolve(strict=False)
    protected: list[Path] = []
    backup_root = getattr(args, "backup_root", None)
    if backup_root:
        backup_path = Path(backup_root).expanduser()
        if not backup_path.is_absolute():
            backup_path = root / backup_path
        protected.append(backup_path.resolve(strict=False))
    else:
        protected.append(root / "_selfmod_backups")
    for item in getattr(args, "protect", None) or []:
        # 相对 protect 按 root 解释，避免同一命令随 cwd 漂移出另一套边界。
        protected.append(Path(item).expanduser())

    rules: list[BoundaryRule] = []
    rules_file = getattr(args, "rules", None)
    if rules_file:
        rules_path = Path(rules_file).expanduser()
        if not rules_path.is_absolute():
            rules_path = root / rules_path
        rules_path = rules_path.resolve(strict=False)
        protected.append(rules_path)
        rules.extend(_read_rules_file(rules_path))
    for pattern in getattr(args, "deny", None) or []:
        rules.append(BoundaryRule("deny", pattern, "CLI deny"))
    for pattern in getattr(args, "allow", None) or []:
        rules.append(BoundaryRule("allow", pattern, "CLI allow"))
    if not rules and default_allow:
        rules.append(BoundaryRule("allow", "**", "rollback 默认许可；保护区仍然优先"))
    contract_file = getattr(args, "contracts", None)
    if contract_file:
        # load_contract_file 也按 root 解释相对路径；这里只负责把它列入保护区。
        protected.append(Path(contract_file).expanduser())
    return BoundaryPolicy(root, rules, protected_paths=protected)


def cmd_check(args: argparse.Namespace) -> int:
    policy = _policy_from_args(args)
    decisions = policy.validate_many(args.target, operation=args.operation)
    boundary_ok = all(item.allowed for item in decisions)
    output: dict[str, Any] = {
        "ok": boundary_ok,
        "boundary": [item.to_dict() for item in decisions],
    }
    contract_ok = True
    if args.contracts:
        suite = load_contract_file(args.contracts, args.root)
        report = suite.run()
        contract_ok = report.passed
        output["contract_report"] = report.to_dict()
        output["ok"] = boundary_ok and contract_ok
    if not args.rules and not args.allow and not args.deny:
        output["warning"] = "未提供白名单规则；边界语义是默认拒绝"
    _print(output)
    if not boundary_ok:
        return 2
    if not contract_ok:
        return 1
    return 0


def cmd_backup(args: argparse.Namespace) -> int:
    manager = BackupManager(args.root, args.backup_root, keep=args.keep)
    snapshot = manager.snapshot(args.target, reason=args.reason, metadata={"source": "selfmod-cli"})
    _print({"ok": True, "snapshot": snapshot.to_dict()})
    return 0


def cmd_rollback(args: argparse.Namespace) -> int:
    policy = _policy_from_args(args, default_allow=True)
    manager = RollbackManager(args.root, args.backup_root, boundary=policy)
    report = manager.restore(args.snapshot_id, safety_backup=not args.no_safety_backup)
    _print({"ok": report.ok, "rollback": report.to_dict()})
    return 0 if report.ok else 1


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m selfmod",
        description="自修改安全框架：边界检查 / 强制备份 / 快照回滚",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    def common(p: argparse.ArgumentParser) -> None:
        p.add_argument("--root", required=True, help="被修改系统的根目录（一切边界都相对它计算）")
        p.add_argument("--backup-root", default=None, help="备份库位置；默认 root/_selfmod_backups")
        p.add_argument("--rules", default=None, help="JSON 边界规则文件")
        p.add_argument("--allow", action="append", default=[], help="追加 allow glob，可重复")
        p.add_argument("--deny", action="append", default=[], help="追加 deny glob，可重复")
        p.add_argument("--protect", action="append", default=[], help="追加不可修改保护路径，可重复")

    p_check = sub.add_parser("check", help="检查目标是否可改；可同时跑契约自检")
    common(p_check)
    p_check.add_argument("--target", action="append", required=True, help="目标路径，可重复")
    p_check.add_argument("--operation", default="write", help="修改类型标记（默认 write）")
    p_check.add_argument("--contracts", default=None, help="JSON 契约定义文件")
    p_check.set_defaults(func=cmd_check)

    p_backup = sub.add_parser("backup", help="为文件或目录建立快照")
    p_backup.add_argument("--root", required=True)
    p_backup.add_argument("--backup-root", default=None)
    p_backup.add_argument("--target", action="append", required=True, help="文件/目录，可重复")
    p_backup.add_argument("--reason", default="manual backup")
    p_backup.add_argument("--keep", type=int, default=20, help="保留最新 N 代快照")
    p_backup.set_defaults(func=cmd_backup)

    p_rb = sub.add_parser("rollback", help="按 snapshot_id 恢复")
    common(p_rb)
    p_rb.add_argument("--snapshot-id", required=True)
    p_rb.add_argument("--no-safety-backup", action="store_true", help="回滚前不再备份当前状态（不建议）")
    p_rb.set_defaults(func=cmd_rollback)
    return parser


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass
    args = build_parser().parse_args(argv)
    try:
        return int(args.func(args))
    except Exception as exc:  # noqa: BLE001 - CLI 边界输出机器可读错误
        _print({"ok": False, "error": f"{type(exc).__name__}: {exc}"})
        return 1


if __name__ == "__main__":
    sys.exit(main())
