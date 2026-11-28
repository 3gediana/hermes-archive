# -*- coding: utf-8 -*-
"""task-checkpoint.py — 长任务断点登记（文件就是状态，不碰数据库）。

他布置一个明确任务后，agent 要能长久/持续/稳定地跑：断了能续、败了知道
败在哪、下次不重复已完成的工作、完成了必须有产物证据。本脚本是这套机制
的登记中心，字段固定、幂等、可被 metrics/selfheal/恢复卡消费。

生命周期：
  init     → 领任务（记 goal/产物契约/输入指纹/generation）
  update   → 每完成有意义的一步落一笔（stage/step/产物路径）
  get/list → 恢复时读（新会话/断线续接的第一件事）
  complete → 完成（必须带产物路径，防口头完成）
  cancel   → 他喊停（cancelled 不删，可复活）
  supersede→ 输入已变（指纹不匹配时自动标，不盲接旧断点）

用法：
  python task-checkpoint.py init   --task <id> --goal "..." --output <路径> [--inputs <路径,路径>]
  python task-checkpoint.py update --task <id> --stage <阶段> --note "..." [--artifact <路径>]
  python task-checkpoint.py get    --task <id>
  python task-checkpoint.py list   [--all]
  python task-checkpoint.py complete --task <id> --artifact <路径> [--note "..."]
  python task-checkpoint.py cancel   --task <id> --reason "..."
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
import time

HERMES_DATA = os.environ.get("HERMES_DATA", r"<DATA_ROOT>")
CHECKPOINT_DIR = os.environ.get(
    "TASK_CHECKPOINT_DIR", os.path.join(HERMES_DATA, "state", "task-checkpoints"))
DEFAULT_TTL_DAYS = float(os.environ.get("TASK_CHECKPOINT_TTL_DAYS", "14"))
MAX_ATTEMPTS = int(os.environ.get("TASK_MAX_ATTEMPTS", "6"))


def _now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S")


def _path(task: str) -> str:
    safe = "".join(c for c in task if c.isalnum() or c in "-_.") or "unknown"
    return os.path.join(CHECKPOINT_DIR, f"{safe}.json")


def _load(task: str) -> dict:
    try:
        with open(_path(task), encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _save(data: dict) -> None:
    os.makedirs(CHECKPOINT_DIR, exist_ok=True)
    path = _path(str(data.get("task_id")))
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(data, fh, ensure_ascii=False, indent=1)
    os.replace(tmp, path)


def _input_fingerprint(paths: list[str]) -> dict:
    """mtime+size 指纹：文件变了→旧断点 superseded，不盲接。"""
    fp = {}
    for p in paths:
        p = p.strip()
        if not p:
            continue
        try:
            st = os.stat(p)
            fp[p] = {"mtime": int(st.st_mtime), "size": st.st_size}
        except OSError:
            fp[p] = {"missing": True}
    return fp


def _fingerprints_differ(old: dict, new: dict) -> bool:
    for key, meta in new.items():
        old_meta = old.get(key)
        if old_meta != meta:
            return True
    return False


def _expire(data: dict) -> dict:
    """TTL 到期标 expired（不删——历史可读）。"""
    try:
        updated = time.mktime(time.strptime(str(data.get("updated_at", ""))[:19], "%Y-%m-%dT%H:%M:%S"))
        if (time.time() - updated) / 86400 > DEFAULT_TTL_DAYS and data.get("status") in ("active", "checkpointed"):
            data["status"] = "expired"
            data["expire_note"] = f">{DEFAULT_TTL_DAYS:.0f} 天未动（引用前先人工确认）"
    except (ValueError, OSError):
        pass
    return data


def cmd_init(a) -> dict:
    existing = _load(a.task)
    if existing and existing.get("status") in ("active", "checkpointed"):
        # 幂等：同任务重复 init 返回现状不重置（重置=丢断点）。
        return {"ok": True, "idempotent": True, "checkpoint": existing,
                "note": "已有活跃断点，未重置；要重开就先 cancel 或 supersede"}
    inputs = [p for p in (a.inputs or "").split(",") if p.strip()]
    data = {
        "task_id": a.task,
        "status": "active",
        "goal": a.goal or "",
        "output_contract": a.output or "",
        "generation": int(existing.get("generation") or 0) + 1,
        "attempts": int(existing.get("attempts") or 0) + 1,
        "max_attempts": MAX_ATTEMPTS,
        "input_fingerprint": _input_fingerprint(inputs),
        "steps": [],
        "artifacts": [],
        "paid_rescue_used": False,
        "created_at": _now(),
        "updated_at": _now(),
    }
    _save(data)
    return {"ok": True, "checkpoint": data,
            "note": f"断点已登记（第 {data['generation']} 代）；每完成一步 update 一次"}


def cmd_update(a) -> dict:
    data = _load(a.task)
    if not data:
        return {"ok": False, "error": f"无断点：{a.task}（先 init）"}
    data = _expire(data)
    if data.get("status") in ("cancelled", "superseded", "expired") and not a.force:
        return {"ok": False, "error": f"断点状态 {data.get('status')}，不能直接 update（init 重开或 force=1）"}
    # 指纹对账：输入变了就自动 superseded，防刻舟求剑
    if data.get("input_fingerprint"):
        inputs = list(data["input_fingerprint"].keys())
        fresh = _input_fingerprint(inputs)
        if _fingerprints_differ(data["input_fingerprint"], fresh):
            data["status"] = "superseded"
            data["supersede_note"] = "输入文件已变化——旧断点不盲接，重新 init 建新一代"
            data["updated_at"] = _now()
            _save(data)
            return {"ok": False, "superseded": True, "checkpoint": data}
    data.setdefault("steps", []).append({
        "stage": a.stage or "", "note": (a.note or "")[:300],
        "artifact": a.artifact or "", "ts": _now()})
    if a.artifact and a.artifact not in data.setdefault("artifacts", []):
        data["artifacts"].append(a.artifact)
    data["status"] = "checkpointed"
    data["updated_at"] = _now()
    _save(data)
    return {"ok": True, "checkpoint": data}


def cmd_get(a) -> dict:
    data = _expire(_load(a.task))
    if data and data.get("updated_at"):
        _save(data)  # 过期标记落盘
    if not data:
        return {"ok": False, "error": f"无断点：{a.task}"}
    return {"ok": True, "checkpoint": data}


def cmd_list(a) -> dict:
    if not os.path.isdir(CHECKPOINT_DIR):
        return {"ok": True, "checkpoints": []}
    out = []
    for name in sorted(os.listdir(CHECKPOINT_DIR)):
        if not name.endswith(".json"):
            continue
        try:
            with open(os.path.join(CHECKPOINT_DIR, name), encoding="utf-8") as fh:
                data = json.load(fh)
        except (OSError, ValueError):
            continue
        data = _expire(data)
        if not a.all and data.get("status") in ("complete", "cancelled"):
            continue
        out.append({k: data.get(k) for k in
                    ("task_id", "status", "goal", "generation", "attempts",
                     "updated_at", "artifacts")})
    return {"ok": True, "checkpoints": out}


def cmd_complete(a) -> dict:
    data = _load(a.task)
    if not data:
        return {"ok": False, "error": f"无断点：{a.task}"}
    # 完成必须有产物证据——防口头完成（他 2026-10-21 纪律：文件才是真相）
    if not a.artifact:
        return {"ok": False, "error": "complete 必须带 --artifact（产物路径）；没有产物=没完成"}
    if not os.path.exists(a.artifact):
        return {"ok": False, "error": f"产物不存在：{a.artifact}——先落盘再 complete"}
    data["status"] = "complete"
    data["final_artifact"] = a.artifact
    if a.note:
        data["complete_note"] = a.note[:300]
    data["updated_at"] = _now()
    _save(data)
    return {"ok": True, "checkpoint": data}


def cmd_cancel(a) -> dict:
    data = _load(a.task)
    if not data:
        return {"ok": False, "error": f"无断点：{a.task}"}
    data["status"] = "cancelled"
    data["cancel_reason"] = (a.reason or "")[:300]
    data["updated_at"] = _now()
    _save(data)
    return {"ok": True, "note": "cancelled 不删——要复活就 init（generation+1）"}


def main() -> int:
    ap = argparse.ArgumentParser(description="长任务断点登记")
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("init"); p.add_argument("--task", required=True)
    p.add_argument("--goal", default=""); p.add_argument("--output", default="")
    p.add_argument("--inputs", default="")
    p = sub.add_parser("update"); p.add_argument("--task", required=True)
    p.add_argument("--stage", default=""); p.add_argument("--note", default="")
    p.add_argument("--artifact", default=""); p.add_argument("--force", action="store_true")
    p = sub.add_parser("get"); p.add_argument("--task", required=True)
    p = sub.add_parser("list"); p.add_argument("--all", action="store_true")
    p = sub.add_parser("complete"); p.add_argument("--task", required=True)
    p.add_argument("--artifact", required=True); p.add_argument("--note", default="")
    p = sub.add_parser("cancel"); p.add_argument("--task", required=True)
    p.add_argument("--reason", default="")
    a = ap.parse_args()
    result = {"init": cmd_init, "update": cmd_update, "get": cmd_get,
              "list": cmd_list, "complete": cmd_complete, "cancel": cmd_cancel}[a.cmd](a)
    print(json.dumps(result, ensure_ascii=False))
    return 0 if result.get("ok") else 1


if __name__ == "__main__":
    sys.exit(main())
