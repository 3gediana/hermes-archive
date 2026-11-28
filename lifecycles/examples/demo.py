"""demo.py — 造一批假会话轨迹，端到端跑收割/蒸馏/清理。

运行：

    python examples/demo.py

demo 里的 `demo_llm` 不是模型，只是一个确定性 callable：它演示“调用方注入
模型”的缝隙在哪里。真实使用时把 callable 换成你的 OpenAI/Anthropic/本地模型
适配器即可，包本身不认识也不偏爱任何 provider。
"""
from __future__ import annotations

import json
import os
import shutil
import sys
import time
from datetime import datetime, timezone

# 允许直接从 examples/ 目录运行：`python examples/demo.py`。
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from lifecycles import run_distill, run_harvest, run_prune  # noqa: E402
from lifecycles.watermark import read_json  # noqa: E402

# Windows 控制台常见 GBK stdout；demo 输出固定 UTF-8，管道读取时不乱码。
for _stream in (sys.stdout, sys.stderr):
    _reconfigure = getattr(_stream, "reconfigure", None)
    if callable(_reconfigure):
        try:
            _reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.join(HERE, "demo_workspace")
TRAJ = os.path.join(ROOT, "trajectories")
STATE = os.path.join(ROOT, "state")


def iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def tag_call(name: str, arguments: dict | None = None) -> str:
    payload = {"name": name, "arguments": arguments or {}}
    return "<tool_call>" + json.dumps(payload, ensure_ascii=False) + "</tool_call>"


def tag_response(name: str, content) -> str:
    payload = {"name": name, "content": content}
    return "<tool_response>" + json.dumps(payload, ensure_ascii=False) + "</tool_response>"


def entry(ts: float, model: str, completed: bool, turns: list[dict]) -> dict:
    return {
        "timestamp": iso(ts),
        "model": model,
        "completed": completed,
        "conversations": turns,
    }


def write_jsonl(path: str, rows: list[dict]) -> None:
    with open(path, "w", encoding="utf-8") as fh:
        for row in rows:
            fh.write(json.dumps(row, ensure_ascii=False) + "\n")


def make_fixtures() -> None:
    """重建 demo 工作区。旧产物全部删除，保证每次运行从同一起点开始。"""
    if os.path.isdir(ROOT):
        shutil.rmtree(ROOT)
    os.makedirs(TRAJ, exist_ok=True)
    now = time.time()

    timeout_payload = json.dumps(
        {"status": "error", "exit_code": 1, "error": "timeout while waiting for search backend"},
        ensure_ascii=False,
    )

    # 两次 research 运行都调用 search/read，且都暴露同一种 timeout。蒸馏器应当
    # 能把它们聚成“重复失败模式”的证据。
    research_rows = []
    for idx, hours in enumerate((5, 2), 1):
        research_rows.append(entry(
            now - hours * 3600,
            "demo-small-model",
            False,
            [
                {"from": "human", "value": f"第 {idx} 次夜间调研"},
                {"from": "gpt", "value": tag_call("search_web", {"query": "agent memory lifecycle"})},
                {"from": "tool", "value": tag_response("search_web", timeout_payload)},
                {"from": "gpt", "value": tag_call("read_file", {"path": "notes.md"})},
                {"from": "tool", "value": tag_response("read_file", "ok")},
            ],
        ))
    write_jsonl(os.path.join(TRAJ, "research-run-20261120-210000-101-a1b2c3.jsonl"), research_rows)

    # 一个正常完成的 operator 运行：有工具使用但没有失败，用来观察画像差异。
    operator_row = entry(
        now - 3600,
        "demo-small-model",
        True,
        [
            {"from": "human", "value": "整理夜间报告"},
            {"from": "gpt", "value": tag_call("write_file", {"path": "report.md"})},
            {"from": "tool", "value": tag_response("write_file", {"status": "ok", "exit_code": 0})},
        ],
    )
    write_jsonl(os.path.join(TRAJ, "operator-run-20261120-230000-102-d4e5f6.jsonl"), [operator_row])

    # Markdown 会话：演示非 JSONL 输入。仍推荐用相同 tool_call/tool_response 标签。
    markdown = f"""timestamp: {iso(now - 1800)}
model: demo-small-model
completed: false

## human
再查一次记忆生命周期资料。

## assistant
{tag_call("search_web", {"query": "memory prune watermark"})}

## tool
{tag_response("search_web", timeout_payload)}
"""
    with open(os.path.join(TRAJ, "research-notes-run-20261121-000000-103-z9y8x7.md"), "w", encoding="utf-8") as fh:
        fh.write(markdown)

    # 100 天前的旧事实：prune 会压缩这条索引；原始文件 mtime 调到 8 天前，也会被删除。
    legacy = entry(
        now - 100 * 86400,
        "demo-old-model",
        False,
        [
            {"from": "human", "value": "旧时代的一次运行"},
            {"from": "gpt", "value": tag_call("search_web", {"query": "old"})},
            {"from": "tool", "value": tag_response("search_web", timeout_payload)},
        ],
    )
    legacy_path = os.path.join(TRAJ, "legacy-run-20260801-010000-104-old000.jsonl")
    write_jsonl(legacy_path, [legacy])
    old_mtime = now - 8 * 86400
    os.utime(legacy_path, (old_mtime, old_mtime))


def demo_llm(prompt: str) -> str:
    """确定性演示 callable：只读 prompt 末尾的事实 JSON，产出合法蒸馏 JSON。

    它不是智能模型；存在意义是让你看到包与模型供应商完全解耦。真实适配器
    只需要同样满足 `callable(prompt) -> JSON字符串或dict`。
    """
    facts_text = prompt.rsplit("待蒸馏事实：", 1)[1].strip()
    facts = json.loads(facts_text)
    failure_files = sorted({row.get("file") for row in facts if row.get("failures") and row.get("file")})
    profiles = sorted({row.get("profile") or "unknown" for row in facts})

    portrait = []
    for profile in profiles:
        tools = sorted({
            tool for row in facts if (row.get("profile") or "unknown") == profile
            for tool in (row.get("tool_counts") or {})
        })
        portrait.append({
            "profile": profile,
            "observation": f"本轮轨迹中反复使用工具：{', '.join(tools) or '无'}。",
        })

    result = {
        "failure_patterns": [],
        "portrait": portrait,
        "demands": [{
            "profile": "research",
            "need": "需要一种能区分瞬时搜索超时与长期后端故障的重试证据记录。",
            "context": "examples/demo.py",
        }],
    }
    if len(failure_files) >= 2:
        result["failure_patterns"].append({
            "pattern": "search_web 在多次运行中等待搜索后端时超时",
            "evidence": ",".join(failure_files),
            "profiles": ["research"],
        })
    return json.dumps(result, ensure_ascii=False)


def read_jsonl_lines(path: str) -> list[dict]:
    rows = []
    try:
        with open(path, encoding="utf-8") as fh:
            for line in fh:
                if line.strip():
                    rows.append(json.loads(line))
    except OSError:
        pass
    return rows


def print_json(title: str, value: dict) -> None:
    print(f"\n## {title}")
    print(json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True))


def main() -> int:
    make_fixtures()
    print(f"demo root: {ROOT}")

    harvest1 = run_harvest(ROOT)
    print_json("1. harvest 第一次收割", harvest1)

    distill1 = run_distill(ROOT, llm=demo_llm)
    print_json("2. distill 一次有界蒸馏", distill1)

    prune1 = run_prune(ROOT)
    print_json("3. prune mtime 清理", prune1)

    # 再跑一遍：harvest 应发现没有新事实，distill 应发现没有未蒸馏事实。
    # prune 已经删掉的 legacy 文件也会在 harvest 水位线里自愈清理。
    harvest2 = run_harvest(ROOT)
    distill2 = run_distill(ROOT, llm=demo_llm)
    print_json("4. 重复运行验证（第二轮）", {"harvest": harvest2, "distill": distill2})

    index_rows = read_jsonl_lines(os.path.join(STATE, "trajectory-index.jsonl"))
    distilled_rows = read_jsonl_lines(os.path.join(STATE, "distillations.jsonl"))
    harvest_wm = read_json(os.path.join(STATE, "harvest-watermark.json"), {})
    distill_wm = read_json(os.path.join(STATE, "distill-watermark.json"), {})

    summary = {
        "index_rows": len(index_rows),
        "index_files": sorted({row.get("file") for row in index_rows}),
        "distilled_records": len(distilled_rows),
        "distilled_statements": [row.get("statement") for row in distilled_rows],
        "harvest_watermark": {
            "processed_files": len((harvest_wm or {}).get("processed", {})),
            "last_run": (harvest_wm or {}).get("last_run"),
        },
        "distill_watermark": {
            "distilled_fact_ids": len((distill_wm or {}).get("distilled_fact_ids", [])),
            "last_distill_iso": (distill_wm or {}).get("last_distill_iso"),
        },
        "prune_watermark_is_ephemeral": {
            "raw_cutoff_iso": prune1.get("raw_cutoff_iso"),
            "index_cutoff_iso": prune1.get("index_cutoff_iso"),
        },
    }
    print_json("5. 产物与水位线摘要", summary)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
