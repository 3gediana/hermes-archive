# -*- coding: utf-8 -*-
"""resident-research lit_query 参数契约自检（2026-11-16 自修补）。

根因（埋点实证）：handler 用一张手写 flag_map 无条件透传参数，而
research-lit.py 每个子命令的 argparse 只认其中一部分——paper 不认
--source、raw 不认 --extra，子进程 100ms 内在 "unrecognized arguments"
上秒败，调用方看到的是"文献引擎崩溃"。

本测试锁三件事：
  1) 允许集只有一个事实源：插件枚举出的 flag 集 == 脚本 argparse 的 flag 集；
  2) 透传有过滤：paper 带 source、raw 带 extra 时命令行里不会出现这些 flag；
  3) 被丢掉的参数要明说：结果里出现 ignored_args，而不是静默忽略。

全程不打网络：subprocess.run 被替换成桩，只截获命令行。
"""
from __future__ import annotations

import importlib.util
import json
import sys
import types
from pathlib import Path

HERE = Path(__file__).resolve().parent
PLUGIN = HERE / "__init__.py"


def _find_lit_script() -> Path:
    """插件目录在 profiles/ 下是指向数据根的目录联接，__file__ 解析后层级会变；
    从插件目录向上找 scripts/research-lit.py，两种入口都适用。"""
    for parent in HERE.parents:
        candidate = parent / "scripts" / "research-lit.py"
        if candidate.is_file():
            return candidate
    raise RuntimeError("找不到 scripts/research-lit.py（插件目录层级与预期不符）")


LIT_SCRIPT = _find_lit_script()


def _load_plugin() -> types.ModuleType:
    spec = importlib.util.spec_from_file_location("resident_research_litflavour", str(PLUGIN))
    if spec is None or spec.loader is None:
        raise RuntimeError("cannot load resident-research plugin")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _load_lit_script() -> types.ModuleType:
    spec = importlib.util.spec_from_file_location("research_lit_flagtest", str(LIT_SCRIPT))
    if spec is None or spec.loader is None:
        raise RuntimeError("cannot load research-lit.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


PLUGIN_MODULE = _load_plugin()
LIT_MODULE = _load_lit_script()


class _FakeProc:
    returncode = 0
    stdout = json.dumps({"ok": True, "payload": "stub"}, ensure_ascii=False)
    stderr = ""


def _capture(command_args: dict) -> tuple[str, dict]:
    """跑 handler，返回 (实际命令行, 返回的 payload)。不打网络。"""
    captured: dict[str, list[str]] = {}

    def fake_run(cmd, **kwargs):
        captured["cmd"] = list(cmd)
        return _FakeProc()

    original = PLUGIN_MODULE.subprocess.run
    PLUGIN_MODULE.subprocess.run = fake_run
    try:
        result = json.loads(PLUGIN_MODULE._handle_lit_query(command_args))
    finally:
        PLUGIN_MODULE.subprocess.run = original
    return " ".join(captured.get("cmd", [])), result


def test_flag_sets_have_one_source_of_truth() -> None:
    plugin_flags = PLUGIN_MODULE._lit_action_flags()
    script_flags = LIT_MODULE.subcommand_flags()
    assert plugin_flags, "插件没能枚举出允许集（探测失败会退化成全透传）"
    for action, flags in script_flags.items():
        expected = {f for f in flags if f.startswith("--")}
        assert plugin_flags.get(action) == expected, (
            f"{action} 允许集不一致：插件 {plugin_flags.get(action)} vs 脚本 {expected}")


def test_paper_drops_unsupported_source() -> None:
    assert "--source" not in LIT_MODULE.subcommand_flags()["paper"]
    cmd, payload = _capture({"action": "paper", "id": "ARXIV:2611.08631",
                             "source": "openalex"})
    assert "--source" not in cmd, f"paper 仍透传了 --source：{cmd}"
    assert "--id" in cmd and "ARXIV:2611.08631" in cmd
    assert "source=openalex" in str(payload.get("ignored_args", "")), payload


def test_raw_drops_unsupported_extra() -> None:
    assert "--extra" not in LIT_MODULE.subcommand_flags()["raw"]
    cmd, payload = _capture({"action": "raw", "url": "/graph/v1/x?y=1",
                             "extra": "per-page=1"})
    assert "--extra" not in cmd, f"raw 仍透传了 --extra：{cmd}"
    assert payload.get("ok") is True
    assert "extra=per-page=1" in str(payload.get("ignored_args", "")), payload


def test_supported_flags_still_forwarded() -> None:
    cmd, payload = _capture({"action": "search", "query": "world model",
                             "source": "openalex", "limit": 3, "year": "2024-2026"})
    for flag in ("--query", "--source", "--limit", "--year"):
        assert flag in cmd, f"search 丢了该转发的 {flag}：{cmd}"
    assert not payload.get("ignored_args")


def test_paper_limit_still_dropped() -> None:
    cmd, payload = _capture({"action": "paper", "id": "ARXIV:2401.00001", "limit": 5})
    assert "--limit" not in cmd
    assert "limit=5" in str(payload.get("ignored_args", ""))


def main() -> int:
    tests = [
        test_flag_sets_have_one_source_of_truth,
        test_paper_drops_unsupported_source,
        test_raw_drops_unsupported_extra,
        test_supported_flags_still_forwarded,
        test_paper_limit_still_dropped,
    ]
    failed = 0
    for test in tests:
        try:
            test()
        except AssertionError as exc:
            failed += 1
            print(f"[FAIL] {test.__name__}: {exc}")
        else:
            print(f"[PASS] {test.__name__}")
    print(f"{len(tests) - failed}/{len(tests)} passed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
