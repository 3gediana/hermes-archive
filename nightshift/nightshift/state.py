"""state.py — 文件即状态：原子写、文件事件、水位线。

设计原则（来自 Hermes 生产实践）：
  凡是不能落盘的状态都不是状态。单元之间不靠对话记忆，只靠三样东西交接：
  交接单（内容）、file-events（信号）、workflow.json（依赖关系）。
"""
from __future__ import annotations

import json
import os
import time
import uuid


def atomic_write_json(path: str, data) -> None:
    """原子写 JSON：先写临时文件再 rename，任何一层死掉下一个 tick 读到
    的永远是完整状态，不是写了一半的残骸。"""
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = f"{path}.{uuid.uuid4().hex[:8]}.tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=1)
    os.replace(tmp, path)


def read_json(path: str, default=None):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, json.JSONDecodeError):
        return default


def append_jsonl(path: str, record: dict) -> None:
    """追加台账行。台账只增不改——审计链的根基。"""
    os.makedirs(os.path.dirname(path), exist_ok=True)
    record = dict(record)
    record.setdefault("ts", time.strftime("%Y-%m-%dT%H:%M:%S%z"))
    with open(path, "a", encoding="utf-8") as f:
        f.write(json.dumps(record, ensure_ascii=False) + "\n")


def emit_event(events_dir: str, kind: str, payload: dict) -> str:
    """发布文件事件。单元间的信号全靠它——上游落盘，下游轮询目录发现。
    没有消息队列，没有内存通知：进程死了事件还在。"""
    os.makedirs(events_dir, exist_ok=True)
    name = f"{int(time.time()*1000)}-{kind}-{uuid.uuid4().hex[:6]}.json"
    path = os.path.join(events_dir, name)
    atomic_write_json(path, {"kind": kind, "ts": time.time(), **payload})
    return path


def scan_events(events_dir: str, since: float = 0.0, kind: str | None = None) -> list[dict]:
    """扫描事件目录。返回按时间排序的事件列表。"""
    if not os.path.isdir(events_dir):
        return []
    out = []
    for name in sorted(os.listdir(events_dir)):
        if not name.endswith(".json"):
            continue
        path = os.path.join(events_dir, name)
        try:
            if os.path.getmtime(path) < since:
                continue
            ev = read_json(path)
            if ev and (kind is None or ev.get("kind") == kind):
                out.append(ev)
        except OSError:
            continue
    return out


class Watermark:
    """水位线：增量处理的游标。每段记忆生命周期（收割/蒸馏/清理）
    各持一条独立水位线——单段失败不污染其他段，可重复运行。"""

    def __init__(self, path: str):
        self.path = path
        self.value = read_json(path, {"mark": 0}).get("mark", 0)

    def advance(self, mark: float) -> None:
        atomic_write_json(self.path, {"mark": mark, "ts": time.time()})
        self.value = mark
