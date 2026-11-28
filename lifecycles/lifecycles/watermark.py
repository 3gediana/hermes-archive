"""watermark.py — 文件即状态：原子写与独立水位线。

设计原则（来自 Hermes 生产实践）：
  凡是不能落盘的状态都不是状态。记忆生命周期的每一段都必须能在进程死掉、
  机器重启、另一段失败之后继续工作；它们交接的不是内存对象，而是磁盘上
  可审计、可手工修复的 JSON 文件。

本模块只提供很小的文件状态底座。它不依赖 nightshift；这里复制的是
“原子写 + 每段独立游标”的思想，而不是跨包 import。
"""
from __future__ import annotations

import json
import os
import time
import uuid
from datetime import datetime, timezone


def utc_now_iso() -> str:
    """返回 UTC 秒级 ISO 时间，统一用 `Z` 结尾，便于跨工具阅读。"""
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def timestamp_to_iso(ts: float) -> str:
    """epoch 秒 → UTC ISO 字符串。"""
    return datetime.fromtimestamp(float(ts), tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def iso_to_timestamp(text: object) -> float | None:
    """宽容解析 ISO 时间；解析失败返回 None，而不是让生命周期段崩掉。"""
    if not isinstance(text, str) or not text.strip():
        return None
    try:
        dt = datetime.fromisoformat(text.strip().replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except ValueError:
        return None


def atomic_write_json(path: str, data) -> None:
    """原子写 JSON：先写临时文件再 replace。

    进程在任意一行之后死亡，读者看到的都应该是旧完整文件或新完整文件，
    而不是半个 JSON。所有水位线文件都经过这个窄门。
    """
    directory = os.path.dirname(path)
    if directory:
        os.makedirs(directory, exist_ok=True)
    tmp = f"{path}.{uuid.uuid4().hex[:8]}.tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(data, fh, ensure_ascii=False, indent=1, sort_keys=True)
            fh.write("\n")
        os.replace(tmp, path)
    except Exception:
        try:
            os.remove(tmp)
        except OSError:
            pass
        raise


def read_json(path: str, default=None):
    """读 JSON 文件；不存在或损坏时返回 default。

    生命周期段不能因为一个状态文件坏掉就连锁死亡。损坏状态被视为
    “没有水位线”，下一次运行会从头扫描；幂等输出负责吸收重复。
    """
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, json.JSONDecodeError):
        return default


def append_jsonl(path: str, rows: list[dict]) -> None:
    """追加 JSONL 行。调用方负责在追加成功后再推进自己的水位线。"""
    if not rows:
        return
    directory = os.path.dirname(path)
    if directory:
        os.makedirs(directory, exist_ok=True)
    with open(path, "a", encoding="utf-8") as fh:
        for row in rows:
            fh.write(json.dumps(row, ensure_ascii=False, sort_keys=True) + "\n")


def read_jsonl(path: str) -> list[dict]:
    """读取 JSONL，跳过空行和坏行。坏行不阻断后续良好记录。"""
    out: list[dict] = []
    try:
        with open(path, encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    value = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if isinstance(value, dict):
                    out.append(value)
    except OSError:
        pass
    return out


class Watermark:
    """一段生命周期独占的水位线文件。

    `Watermark` 不规定游标形状：可以是单值 `mark`，也可以是
    `{processed: {...}}` 或 `{distilled_fact_ids: [...]}` 这样的结构。
    真正的纪律只有两条：

    1. 每段写自己的文件，绝不写别人的文件；
    2. 只有产物已经落盘，才允许推进水位线。
    """

    def __init__(self, path: str, default: dict | None = None):
        self.path = path
        base = dict(default or {})
        loaded = read_json(path, None)
        if isinstance(loaded, dict):
            base.update(loaded)
        self.data = base

    @property
    def mark(self) -> float:
        """兼容单值水位线用法；没有 mark 时返回 0。"""
        try:
            return float(self.data.get("mark") or 0)
        except (TypeError, ValueError):
            return 0.0

    def get(self, key: str, default=None):
        return self.data.get(key, default)

    def advance(self, mark: float, **fields) -> None:
        """推进单值水位线，并可顺带记录审计字段。"""
        self.data.update(fields)
        self.data["mark"] = mark
        self.data["updated_at"] = utc_now_iso()
        atomic_write_json(self.path, self.data)

    def update(self, **fields) -> None:
        """更新结构化水位线并原子落盘。"""
        self.data.update(fields)
        self.data["updated_at"] = utc_now_iso()
        atomic_write_json(self.path, self.data)

    def replace(self, data: dict) -> None:
        """整体替换水位线内容。调用方应传入 dict。"""
        self.data = dict(data)
        self.data["updated_at"] = utc_now_iso()
        atomic_write_json(self.path, self.data)
