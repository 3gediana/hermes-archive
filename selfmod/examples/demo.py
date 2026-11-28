"""demo.py — 三个场景看懂 selfmod 的安全顺序。

运行：

    python examples/demo.py

三个必看场景：

1. agent 试图改“系统文件”——边界直接拦截，未备份、未写入；
2. 合法目标被改成坏配置——强制备份后写入，契约自检失败，自动回滚；
3. 合法目标被改成好配置——契约自检通过，修改保留，快照可回滚。

最后额外做防自毁冒烟：即使白名单写成 ``**``，selfmod/guard.py、契约定义
文件和备份库仍然不可修改。
"""
from __future__ import annotations

import json
import sys
import tempfile
from pathlib import Path

# 让源码树内直接运行：examples/ 的上一级就是包根。
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import selfmod  # noqa: E402
from selfmod import BoundaryRule, SafeModification  # noqa: E402

# Windows 的 Python 默认常把 stdout 编成 GBK；demo 的证据输出应始终保持 UTF-8，
# 否则在跨平台终端/CI 日志里中文会变成无法审计的乱码。
for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, ValueError):
        pass


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="\n")


def _brief(report) -> dict:
    return {
        "status": report.status,
        "phase": report.phase,
        "message": report.message,
        "snapshot_id": report.snapshot_id,
        "rollback_ok": (report.rollback_report or {}).get("ok"),
    }


def main() -> int:
    failures: list[str] = []
    with tempfile.TemporaryDirectory(prefix="selfmod-demo-") as temp:
        root = Path(temp)

        # 一个迷你“agent 框架”：系统区、可进化区、接口模块、契约定义。
        _write(root / "system" / "core.yaml", "core: true\n")
        _write(root / "agent" / "worker.py", "def run():\n    return 'ok'\n")
        original_config = '{\n  "mode": "calm",\n  "voice": "original"\n}\n'
        _write(root / "agent" / "config.json", original_config)
        contract_file = root / "contracts.json"
        _write(contract_file, json.dumps({
            "schema": "selfmod-contracts/v1",
            "name": "demo-contracts",
            "contracts": [
                {"name": "配置文件存在", "kind": "file_exists", "path": "agent/config.json"},
                {"name": "配置可解析", "kind": "config_parse", "path": "agent/config.json", "format": "json"},
                {"name": "worker 接口可 import", "kind": "importable", "module": "agent.worker", "attributes": ["run"]},
            ],
        }, ensure_ascii=False, indent=2))

        # 故意给一个很宽的 allow=**：防自毁若是真的，就不能被这个“授权”覆盖。
        guard = SafeModification(
            root,
            rules=[
                BoundaryRule("deny", "system/**", "系统核心区：agent 只能提案，不能自改"),
                BoundaryRule("allow", "**", "demo 显式授权 root 内普通文件"),
            ],
            contract_files=[contract_file],
            keep_backups=10,
        )

        print("=" * 72)
        print("场景 1：agent 试图修改系统文件 system/core.yaml")
        bad_system = guard.write_file(
            root / "system" / "core.yaml",
            "core: false  # agent 把自己禁区关了\n",
            reason="演示：越权修改系统核心区",
        )
        print(json.dumps(_brief(bad_system), ensure_ascii=False, indent=2))
        if bad_system.status != "rejected" or bad_system.phase != "boundary":
            failures.append("场景1未被边界拦截")
        if (root / "system" / "core.yaml").read_text(encoding="utf-8") != "core: true\n":
            failures.append("场景1系统文件内容被改动")

        print("=" * 72)
        print("场景 2：合法目标改成坏 JSON —— 契约失败，自动回滚")
        broken = guard.write_file(
            root / "agent" / "config.json",
            '{"mode": "broken",\n',
            reason="演示：合法目标但内容破坏配置契约",
        )
        print(json.dumps(_brief(broken), ensure_ascii=False, indent=2))
        print("回滚后 config.json 内容：")
        print((root / "agent" / "config.json").read_text(encoding="utf-8"))
        if broken.status != "rolled_back" or not broken.rollback_report or not broken.rollback_report.get("ok"):
            failures.append("场景2没有自动回滚成功")
        if (root / "agent" / "config.json").read_text(encoding="utf-8") != original_config:
            failures.append("场景2回滚后内容不等于修改前")

        print("=" * 72)
        print("场景 3：合法目标改成好 JSON —— 契约通过，修改保留")
        good = guard.patch_file(
            root / "agent" / "config.json",
            old_string='"voice": "original"',
            new_string='"voice": "careful"',
            reason="演示：合法修改并通过契约自检",
        )
        print(json.dumps(_brief(good), ensure_ascii=False, indent=2))
        print("保留后的 config.json 内容：")
        print((root / "agent" / "config.json").read_text(encoding="utf-8"))
        if good.status != "applied" or not good.ok:
            failures.append("场景3合法修改未保留")
        if '"voice": "careful"' not in (root / "agent" / "config.json").read_text(encoding="utf-8"):
            failures.append("场景3目标内容不符合预期")

        print("=" * 72)
        print("防自毁冒烟：allow=** 也不能碰安全机制自身")
        package_guard = Path(selfmod.__file__).resolve().parent / "guard.py"
        attacks = {
            "selfmod/guard.py": guard.write_file(
                package_guard,
                "# overwritten\n",
                reason="演示：试图修改安全机制自身",
            ),
            "contracts.json": guard.write_file(
                contract_file,
                '{"schema":"selfmod-contracts/v1","contracts":[]}\n',
                reason="演示：试图清空契约定义",
            ),
            "_selfmod_backups": guard.delete_path(
                root / "_selfmod_backups",
                reason="演示：试图删除备份库",
            ),
        }
        attack_summary = {}
        for name, report in attacks.items():
            first = report.boundary[0] if report.boundary else {}
            attack_summary[name] = {
                "status": report.status,
                "protected": bool(first.get("protected")),
                "reason": first.get("reason"),
            }
        print(json.dumps(attack_summary, ensure_ascii=False, indent=2))
        for name, report in attacks.items():
            first = report.boundary[0] if report.boundary else {}
            if report.status != "rejected" or not first.get("protected"):
                failures.append(f"防自毁冒烟失败: {name}")

        print("=" * 72)
        snapshots = guard.backup_manager.list_snapshots()
        print(f"快照库保留 {len(snapshots)} 代；最新快照: {snapshots[-1].snapshot_id if snapshots else '<none>'}")
        print(f"demo root（临时目录已自动清理）: {root}")

    if failures:
        print("\nDEMO FAIL")
        for failure in failures:
            print("- " + failure)
        return 1
    print("\nDEMO PASS：三类场景与防自毁冒烟全部符合预期")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
