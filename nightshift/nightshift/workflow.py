"""workflow.py — 阶段依赖引擎。

每个课题目录下一个 workflow.json 声明阶段依赖关系。本模块回答唯一的问题：
"现在该派哪个阶段？"

选择优先级（生产版拍板顺序）：
  ① workflow 有 ready 阶段 → 硬派它（统筹不许抢）
  ② 看板/队列有卡 → 派它
  ③ 都没有 → None（交给统筹兜底/熔断）

workflow.json 形状：
{
  "stages": {
    "scout":    {"status": "done", "deps": []},
    "design":   {"status": "done", "deps": ["scout"]},
    "execute":  {"status": "ready", "deps": ["design"]},
    "verify":   {"status": "blocked", "deps": ["execute"]},
    "write":    {"status": "pending", "deps": ["verify"]}
  }
}
status ∈ pending / ready / running / done / failed / blocked
"""
from __future__ import annotations

import os

from .state import atomic_write_json, read_json


def load_workflow(root: str, project: str) -> dict | None:
    return read_json(os.path.join(root, project, "workflow.json"))


def stage_status(wf: dict, stage: str) -> str:
    return wf.get("stages", {}).get(stage, {}).get("status", "pending")


def deps_satisfied(wf: dict, stage: str) -> bool:
    deps = wf.get("stages", {}).get(stage, {}).get("deps", [])
    return all(stage_status(wf, d) == "done" for d in deps)


def promote_pending(wf: dict) -> list[str]:
    """把"依赖已满足但还挂着 pending"的阶段提升为 ready。
    每个 tick 开头先跑这个——依赖推进是确定性的，不该留给模型判断。"""
    promoted = []
    for stage, meta in wf.get("stages", {}).items():
        if meta.get("status", "pending") == "pending" and deps_satisfied(wf, stage):
            meta["status"] = "ready"
            promoted.append(stage)
    return promoted


def next_ready_stage(wf: dict) -> str | None:
    """返回该硬派的 ready 阶段。生产纪律：有 ready 就硬派，统筹不许抢。"""
    for stage, meta in wf.get("stages", {}).items():
        if meta.get("status") == "ready":
            return stage
    return None


def advance(root: str, project: str, stage: str, ok: bool) -> dict | None:
    """交接门控通过后推进状态机：成功 → done 并级联 promote；失败 → failed。
    失败不自动重试——负结果也是结果，重试决策交给白天复盘（L3）。"""
    path = os.path.join(root, project, "workflow.json")
    wf = read_json(path)
    if not wf:
        return None
    wf["stages"][stage]["status"] = "done" if ok else "failed"
    promoted = promote_pending(wf)
    atomic_write_json(path, wf)
    return {"stage": stage, "ok": ok, "promoted": promoted}


def scan_projects(root: str) -> list[str]:
    """列出所有含 workflow.json 的课题。"""
    if not os.path.isdir(root):
        return []
    return [d for d in sorted(os.listdir(root))
            if os.path.exists(os.path.join(root, d, "workflow.json"))]
