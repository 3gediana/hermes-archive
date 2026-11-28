"""prune.py — 清理：原始轨迹是消耗品，紧凑索引才是耐久记录。

生产规则很朴素：

- 原始会话文件超过 7 天，按 mtime 删除，**不管有没有成功收割**；
- 事实索引中超过 90 天的行，按事实里的 `ts` 压掉；
- 本段不持有状态文件。

“无状态”不是没有水位线，而是水位线每次运行时由 `now - TTL` 重新计算。
它永远不会因为 prune 自己昨天写坏了游标而今天拒绝清扫；也不会反过来
污染 harvest/distill 的游标。
"""
from __future__ import annotations

import json
import os
import time
import uuid

from .harvest import TRAJECTORY_EXTENSIONS
from .layout import layout_for
from .watermark import iso_to_timestamp, timestamp_to_iso


def _atomic_write_lines(path: str, lines: list[str]) -> None:
    directory = os.path.dirname(path)
    if directory:
        os.makedirs(directory, exist_ok=True)
    tmp = f"{path}.{uuid.uuid4().hex[:8]}.tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as fh:
            for line in lines:
                fh.write(line.rstrip("\n") + "\n")
        os.replace(tmp, path)
    except Exception:
        try:
            os.remove(tmp)
        except OSError:
            pass
        raise


def run_prune(root: str, *, trajectory_dir: str | None = None,
              index_path: str | None = None,
              raw_ttl_days: float = 7.0, index_ttl_days: float = 90.0,
              dry_run: bool = False, now: float | None = None) -> dict:
    """运行清理段。

    `now` 可注入，方便测试和 demo 精确控制时间；生产调用不传它。
    返回结果里的 cutoff 就是本段的临时水位线，供审计展示。
    """
    layout = layout_for(root)
    trajectory_dir = trajectory_dir or layout.trajectories_dir
    index_path = index_path or layout.index_path
    now = float(time.time() if now is None else now)
    raw_cutoff = now - float(raw_ttl_days) * 86400
    index_cutoff = now - float(index_ttl_days) * 86400

    deleted = 0
    freed = 0
    candidates = 0
    errors: list[dict] = []
    deleted_files: list[str] = []

    if os.path.isdir(trajectory_dir):
        for fname in sorted(os.listdir(trajectory_dir)):
            ext = os.path.splitext(fname)[1].lower()
            if ext not in TRAJECTORY_EXTENSIONS:
                continue
            path = os.path.join(trajectory_dir, fname)
            try:
                st = os.stat(path)
            except OSError:
                continue
            if st.st_mtime >= raw_cutoff:
                continue
            candidates += 1
            if dry_run:
                deleted_files.append(fname)
                freed += st.st_size
                continue
            try:
                os.remove(path)
                deleted += 1
                freed += st.st_size
                deleted_files.append(fname)
            except OSError as exc:
                errors.append({"file": fname, "error": str(exc)[:200]})

    index_rows = 0
    index_rows_before = 0
    index_dropped = 0
    malformed_dropped = 0
    index_write_error = ""
    try:
        with open(index_path, encoding="utf-8") as fh:
            raw_lines = [line for line in fh.read().splitlines() if line.strip()]
    except OSError:
        raw_lines = []
    index_rows_before = len(raw_lines)
    keep_lines: list[str] = []
    for line in raw_lines:
        try:
            row = json.loads(line)
        except json.JSONDecodeError:
            malformed_dropped += 1
            continue
        ts = iso_to_timestamp(row.get("ts")) if isinstance(row, dict) else None
        if ts is not None and ts < index_cutoff:
            index_dropped += 1
            continue
        keep_lines.append(line)
    index_rows = len(keep_lines)
    if len(keep_lines) != len(raw_lines) and not dry_run:
        try:
            _atomic_write_lines(index_path, keep_lines)
        except OSError as exc:
            index_write_error = str(exc)[:200]
            errors.append({"file": os.path.basename(index_path), "error": index_write_error})
            index_rows = index_rows_before

    result = {
        "status": "dry_run" if dry_run else "ok",
        "stage": "prune",
        "raw_ttl_days": float(raw_ttl_days),
        "index_ttl_days": float(index_ttl_days),
        "raw_cutoff": raw_cutoff,
        "raw_cutoff_iso": timestamp_to_iso(raw_cutoff),
        "index_cutoff": index_cutoff,
        "index_cutoff_iso": timestamp_to_iso(index_cutoff),
        "candidates": candidates,
        "deleted": deleted,
        "would_delete": candidates,
        "deleted_files": deleted_files[:20],
        "freed_bytes": freed,
        "freed_kb": freed // 1024,
        "index_rows_before": index_rows_before,
        "index_rows": index_rows,
        "index_dropped": index_dropped,
        "malformed_dropped": malformed_dropped,
        "index_write_error": index_write_error,
        "errors": errors[:20],
    }
    if errors:
        result["status"] = "partial"
    return result
