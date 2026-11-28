"""cli.py — 三段生命周期命令行入口。

用法：

    python -m lifecycles harvest --root <dir>
    python -m lifecycles distill --root <dir> [--llm module:function]
    python -m lifecycles prune   --root <dir>

distill 不绑定任何模型供应商。`--llm module:function` 只是把“如何调用模型”
这个决定显式交给调用方；不传时命令只写出待蒸馏批次并返回 `pending`。
"""
from __future__ import annotations

import argparse
import importlib
import json
import sys
from typing import Callable

from .distill import DEFAULT_MAX_FACTS, run_distill
from .harvest import run_harvest
from .prune import run_prune


def load_callable(spec: str) -> Callable[[str], object]:
    """按 `module:function` 加载调用方提供的 LLM callable。

    callable 契约：接收一个 prompt 字符串，返回 JSON 字符串或已解析 dict。
    这里只做动态装载，不内置、不猜测、不偏爱任何 provider。
    """
    module_name, sep, func_path = (spec or "").partition(":")
    if not sep or not module_name or not func_path:
        raise ValueError("--llm 必须是 module:function 形式")
    module = importlib.import_module(module_name)
    value = module
    for part in func_path.split("."):
        value = getattr(value, part)
    if not callable(value):
        raise TypeError(f"{spec} 不是 callable")
    return value


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m lifecycles",
        description="记忆/轨迹三段式生命周期：收割、蒸馏、清理",
    )
    sub = parser.add_subparsers(dest="stage", required=True)

    p_harvest = sub.add_parser("harvest", help="收割原始会话轨迹，生成紧凑事实索引")
    p_harvest.add_argument("--root", required=True, help="生命周期工作区根目录")
    p_harvest.add_argument("--dry-run", action="store_true", help="只报告会追加什么，不写索引和水位线")
    p_harvest.add_argument("--exclude-profile", action="append", default=[],
                           help="跳过某个 profile；可重复传入")
    p_harvest.add_argument("--strict", action="store_true",
                           help="业务错误也返回非零退出码；默认继承生产 cron fail-open 纪律")

    p_distill = sub.add_parser("distill", help="蒸馏事实索引，产出失败模式/画像/需求")
    p_distill.add_argument("--root", required=True, help="生命周期工作区根目录")
    p_distill.add_argument("--llm", default=None,
                           help="调用方注入的 callable，格式 module:function；不传则只落待蒸馏批次")
    p_distill.add_argument("--max-facts", type=int, default=DEFAULT_MAX_FACTS,
                           help=f"单次 prompt 最多纳入多少条有信号事实（默认 {DEFAULT_MAX_FACTS}）")
    p_distill.add_argument("--no-persist-batch", action="store_true",
                           help="不把 distill-batch-latest.json 落盘")
    p_distill.add_argument("--strict", action="store_true",
                           help="业务错误也返回非零退出码；默认继承生产 cron fail-open 纪律")

    p_prune = sub.add_parser("prune", help="按 TTL 清理原始轨迹并压缩旧索引")
    p_prune.add_argument("--root", required=True, help="生命周期工作区根目录")
    p_prune.add_argument("--raw-ttl-days", type=float, default=7.0, help="原始轨迹保留天数，默认 7")
    p_prune.add_argument("--index-ttl-days", type=float, default=90.0, help="事实索引保留天数，默认 90")
    p_prune.add_argument("--dry-run", action="store_true", help="只报告会删什么，不实际删除或重写索引")
    p_prune.add_argument("--strict", action="store_true",
                         help="业务错误也返回非零退出码；默认继承生产 cron fail-open 纪律")
    return parser


def main(argv: list[str] | None = None) -> int:
    # Windows 控制台常是 GBK；CLI 输出固定 UTF-8，避免中文状态在管道里变乱码。
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure):
            try:
                reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass
    args = build_parser().parse_args(argv)
    try:
        if args.stage == "harvest":
            result = run_harvest(args.root, dry_run=args.dry_run,
                                 exclude_profiles=args.exclude_profile)
        elif args.stage == "distill":
            try:
                llm = load_callable(args.llm) if args.llm else None
            except Exception as exc:
                result = {"stage": "distill", "status": "error", "reason": "llm_load_error",
                          "error": f"{type(exc).__name__}: {exc}"}
            else:
                result = run_distill(args.root, llm=llm, max_facts=args.max_facts,
                                     persist_batch=not args.no_persist_batch)
        else:
            result = run_prune(args.root, raw_ttl_days=args.raw_ttl_days,
                               index_ttl_days=args.index_ttl_days, dry_run=args.dry_run)
    except Exception as exc:  # CLI 边界兜底：库内分段失败不应变成无格式 traceback 噪声。
        result = {"stage": getattr(args, "stage", "unknown"), "status": "internal_error",
                  "error": f"{type(exc).__name__}: {str(exc)[:300]}"}
        print(json.dumps(result, ensure_ascii=False, sort_keys=True))
        return 2

    print(json.dumps(result, ensure_ascii=False, sort_keys=True))
    if result.get("status") in {"ok", "dry_run", "pending", "skipped"}:
        return 0
    # 生产原版为 cron 噪声纪律 fail-open：业务错误只写 JSON，不用退出码
    # 打断其他独立任务。调用方显式加 --strict 时才把错误变成非零退出。
    return 1 if getattr(args, "strict", False) else 0


if __name__ == "__main__":  # pragma: no cover - 手工调试入口
    raise SystemExit(main())
