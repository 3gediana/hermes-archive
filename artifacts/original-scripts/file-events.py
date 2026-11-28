# -*- coding: utf-8 -*-
"""file-events.py — researcher/night-production 的最小文件事件交接协议。

设计（最小、通用，纯落盘，不启动模型、不做外部操作）：
- 目录布局（env-first，默认 HERMES_DATA/state/file-events/<scope>/）：
    inbox/       生产者发布的新事件（<event_id>.json）
    processing/  消费者已 claim、正在处理
    processed/   成功完成
    deadletter/  处理失败或损坏隔离（子目录 corrupt/）
- 事件 JSON：schema "hermes.file-event/1"、event_id（唯一）、event_type、
  project_id、unit_id、payload、attempt、created_at。
- 生产者：临时文件写完 → os.replace 原子落到 inbox；重复 event_id 幂等。
- 消费者：claim（inbox→processing）→ 处理 → processed / deadletter。
  claim 用 os.replace 原子改名，天然单消费者互斥。
- 崩溃恢复：recover_processing() 把滞留 processing 的事件 attempt+1 送回 inbox。
- watcher 约定：只认 <uuid>.json 形状的文件，其他文件一律忽略（不触发、不动它）。
- 心跳兜底：expect_event / check_expectation 只做时间比较，超时产出
  missing_predecessor / help 类事件发布到 inbox（纯文件操作）。

用法（CLI，供 cron 接线）：
  python file-events.py publish --scope night --event-type unit.done \
      --project P --unit U --payload '{"k":"v"}' [--event-id ID]
  python file-events.py claim --scope night
  python file-events.py complete --scope night --event-id ID --result processed
  python file-events.py recover --scope night
  python file-events.py check --scope night --event-type unit.done \
      --project P --unit U --timeout-min 60 [--message "..."]
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import uuid
from datetime import datetime, timedelta

try:
    import paths as _paths
except Exception:  # standalone smoke/tests may not have scripts/ on sys.path
    _paths = None

SCHEMA = "hermes.file-event/1"
EVENT_NAME_RE = re.compile(r"^[0-9a-f]{32}\.json$")  # uuid4().hex
STAGES = ("inbox", "processing", "processed", "deadletter")
CORRUPT_DIR = os.path.join("deadletter", "corrupt")


def _root(scope: str) -> str:
    data_root = (os.environ.get("HERMES_DATA") or
                 (getattr(_paths, "HERMES_DATA", "") if _paths is not None else "") or
                 r"<DATA_ROOT>")
    base = os.environ.get("INTEGRATION_EVENTS_ROOT") or os.path.join(
        data_root, "state", "file-events")
    return os.path.join(base, scope)


def _stage_dir(scope: str, stage: str) -> str:
    return os.path.join(_root(scope), stage)


def _now() -> datetime:
    return datetime.now().astimezone()


def _iso(dt: datetime) -> str:
    return dt.isoformat(timespec="seconds")


def _parse_iso(value: str) -> datetime | None:
    try:
        return datetime.fromisoformat(str(value))
    except ValueError:
        return None


def make_event(event_type: str, project_id: str, unit_id: str,
               payload: dict | None = None, event_id: str | None = None,
               attempt: int = 0) -> dict:
    return {
        "schema": SCHEMA,
        "event_id": event_id or uuid.uuid4().hex,
        "event_type": event_type,
        "project_id": project_id,
        "unit_id": unit_id,
        "payload": payload if isinstance(payload, dict) else {},
        "attempt": int(attempt),
        "created_at": _iso(_now()),
    }


def validate_event(data: object) -> dict | None:
    """返回合法事件 dict，否则 None。"""
    if not isinstance(data, dict) or data.get("schema") != SCHEMA:
        return None
    for key in ("event_id", "event_type", "project_id", "unit_id"):
        if not isinstance(data.get(key), str) or not data[key]:
            return None
    if not re.fullmatch(r"[0-9a-f]{32}", data["event_id"]):
        return None
    if not isinstance(data.get("payload"), dict):
        return None
    try:
        data["attempt"] = int(data.get("attempt", 0))
    except (TypeError, ValueError):
        return None
    return data


def _read_json(path: str) -> object | None:
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return None


def has_event(scope: str, event_id: str) -> bool:
    """event_id 是否已存在于任一阶段（inbox/processing/processed/deadletter）。"""
    for stage in STAGES:
        path = os.path.join(_stage_dir(scope, stage), event_id + ".json")
        if os.path.isfile(path):
            return True
    return False


def publish(event: dict, scope: str) -> dict:
    """原子发布事件到 inbox。重复 event_id 幂等：返回 duplicate，不动已有文件。

    去重跨所有阶段：事件被 claim/完结后重发同一 event_id 也不会重建副本
    （processed/deadletter 保留原件，processing 表示正在处理）。
    """
    if validate_event(event) is None:
        return {"ok": False, "status": "invalid", "event_id": None}
    inbox = _stage_dir(scope, "inbox")
    os.makedirs(inbox, exist_ok=True)
    if has_event(scope, event["event_id"]):
        return {"ok": True, "status": "duplicate", "event_id": event["event_id"]}
    target = os.path.join(inbox, event["event_id"] + ".json")
    tmp = target + ".tmp-" + uuid.uuid4().hex[:8]
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(event, fh, ensure_ascii=False, indent=1)
    os.replace(tmp, target)
    return {"ok": True, "status": "published", "event_id": event["event_id"]}


def _is_event_file(name: str) -> bool:
    """watcher 触发条件：只有 <uuid4hex>.json 是事件文件，其余一律忽略。"""
    return bool(EVENT_NAME_RE.fullmatch(name))


def _load_event_file(path: str) -> tuple[dict | None, str]:
    data = _read_json(path)
    event = validate_event(data)
    return event, ("" if event else "corrupt")


def publish_event(event: dict, scope: str) -> dict:
    """publish 的语义别名（生产者 API 主入口）。"""
    return publish(event, scope)


def claim(scope: str, event_types: set[str] | tuple[str, ...] | None = None) -> dict | None:
    """原子 claim 一个 inbox 事件（inbox→processing）。

    event_types 可限制消费者职责；不匹配事件保留在 inbox，不会被错误消费。
    无关/损坏文件仍按原约定忽略或隔离。
    """
    inbox = _stage_dir(scope, "inbox")
    processing = _stage_dir(scope, "processing")
    os.makedirs(processing, exist_ok=True)
    try:
        names = sorted(os.listdir(inbox))
    except OSError:
        return None
    for name in names:
        src = os.path.join(inbox, name)
        if not os.path.isfile(src):
            continue
        if not _is_event_file(name):
            continue  # 无关文件：不触发、不移动
        if event_types is not None:
            candidate, candidate_err = _load_event_file(src)
            if candidate_err:
                dst = os.path.join(processing, name)
                try:
                    os.replace(src, dst)
                except OSError:
                    continue
                _quarantine(scope, dst, "unreadable-or-invalid")
                continue
            if candidate.get("event_type") not in event_types:
                continue  # 此消费者不负责该事件，留在 inbox
        dst = os.path.join(processing, name)
        try:
            os.replace(src, dst)  # 原子 rename = claim
        except OSError:
            continue  # 被别的消费者抢走
        event, err = _load_event_file(dst)
        if err:
            _quarantine(scope, dst, "unreadable-or-invalid")
            continue  # 隔离损坏文件后继续扫描 inbox
        return event
    return None


def _quarantine(scope: str, path: str, reason: str) -> None:
    corrupt = _stage_dir(scope, CORRUPT_DIR)
    os.makedirs(corrupt, exist_ok=True)
    dst = os.path.join(corrupt, os.path.basename(path))
    try:
        os.replace(path, dst)
    except OSError:
        return
    with open(dst + ".reason.txt", "w", encoding="utf-8") as fh:
        fh.write(reason + "\n")


def _move_event(scope: str, event_id: str, stage: str, extra: dict | None = None) -> dict:
    for from_stage in ("processing", "inbox"):
        src = os.path.join(_stage_dir(scope, from_stage), event_id + ".json")
        if not os.path.isfile(src):
            continue
        dst_dir = _stage_dir(scope, stage)
        os.makedirs(dst_dir, exist_ok=True)
        event, err = _load_event_file(src)
        if err:
            _quarantine(scope, src, "unreadable-or-invalid")
            return {"ok": False, "status": "corrupt", "event_id": event_id}
        if extra:
            event.update(extra)
        tmp = os.path.join(dst_dir, event_id + ".json.tmp")
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(event, fh, ensure_ascii=False, indent=1)
        os.replace(tmp, os.path.join(dst_dir, event_id + ".json"))
        try:
            os.remove(src)
        except OSError:
            pass
        return {"ok": True, "status": stage, "event_id": event_id}
    return {"ok": False, "status": "not_found", "event_id": event_id}


def complete(scope: str, event_id: str, result: str = "processed",
             note: str = "") -> dict:
    """处理结束：result ∈ {processed, deadletter}。重复调用幂等（找不到即已完结）。"""
    if result not in ("processed", "deadletter"):
        return {"ok": False, "status": "bad_result", "event_id": event_id}
    return _move_event(scope, event_id, result,
                       {"completed_at": _iso(_now()), "result_note": note[:300]})


def release(scope: str, event_id: str, note: str = "") -> dict:
    """处理者主动放行：processing→inbox，保留 event_id 与 attempt（不加注）。
    与 recover 不同：不视作崩溃，attempt 不变，用于 worker 让出/延后处理。"""
    result = _move_event(scope, event_id, "inbox",
                         {"released_at": _iso(_now()),
                          "release_note": note[:300]})
    if result.get("ok"):
        result["status"] = "released"
    return result


def recover_processing(scope: str, max_attempt: int = 5) -> list:
    """崩溃恢复：滞留 processing 的事件 attempt+1 送回 inbox；超过 max_attempt 进 deadletter。"""
    processing = _stage_dir(scope, "processing")
    recovered = []
    try:
        names = sorted(os.listdir(processing))
    except OSError:
        return recovered
    for name in names:
        path = os.path.join(processing, name)
        if not _is_event_file(name) or not os.path.isfile(path):
            continue
        event, err = _load_event_file(path)
        if err:
            _quarantine(scope, path, "unreadable-or-invalid")
            continue
        event["attempt"] = int(event.get("attempt", 0)) + 1
        if event["attempt"] > max_attempt:
            _move_event(scope, event["event_id"], "deadletter",
                        {"result_note": "attempt limit exceeded"})
            recovered.append({"event_id": event["event_id"], "action": "deadletter"})
        else:
            _move_event(scope, event["event_id"], "inbox", {"attempt": event["attempt"]})
            recovered.append({"event_id": event["event_id"], "action": "requeued",
                              "attempt": event["attempt"]})
    return recovered


def wait_for_change(scope: str, timeout_s: float, poll_s: float = 1.0,
                    watch_stages: tuple[str, ...] = ("inbox",),
                    sleep=None) -> dict | None:
    """轮询等待 watched 阶段出现新事件文件（相对快照的变化）。

    可移植、零依赖（纯 os.listdir + time.sleep；不使用 ReadDirectoryChangesW）。
    返回新出现的第一个事件 dict；timeout 到仍无变化返回 None。
    语义：只对"新增"事件文件触发——claim 走掉/完结的文件不算变化；
    publish 用原子 rename，快照轮询不会看到半写文件。
    sleep 参数仅供自检注入，默认 time.sleep。
    """
    import time as _time
    doze = sleep or _time.sleep
    stages = list(watch_stages or ("inbox",))
    dirs = [_stage_dir(scope, s) for s in stages]

    def snap() -> set:
        seen = set()
        for stage, d in zip(stages, dirs):
            try:
                for name in os.listdir(d):
                    if _is_event_file(name):
                        seen.add((stage, name))
            except OSError:
                continue
        return seen

    baseline = snap()
    deadline = _time.monotonic() + timeout_s
    while True:
        doze(poll_s)
        current = snap()
        fresh = current - baseline
        if fresh:
            stage, name = sorted(fresh)[0]
            event, err = _load_event_file(
                os.path.join(_stage_dir(scope, stage), name))
            if not err:
                return event
            _quarantine(scope, os.path.join(_stage_dir(scope, stage), name),
                        "unreadable-or-invalid")
        if _time.monotonic() >= deadline:
            return None
        baseline = current  # 消失的文件不算变化，只看新增


def check_expectation(scope: str, event_type: str, project_id: str, unit_id: str,
                      timeout_min: float, message: str = "",
                      now: datetime | None = None) -> dict:
    """心跳兜底：预期事件在 timeout 内没出现在 inbox/processing/processed → 发 help 事件。

    纯时间比较 + 纯文件操作；不启动模型、不做外部操作。
    预期事件的定位约定：payload 里带 expects={<event_type>: <iso deadline>} 的
    waiting 事件，或直接比较最近一次同 project/unit 的 waiting 记录文件
    expectations/<key>.json。这里用后者（心跳写 expectation 文件即可）。
    """
    root = _root(scope)
    exp_dir = os.path.join(root, "expectations")
    os.makedirs(exp_dir, exist_ok=True)
    key = f"{project_id}__{unit_id}__{event_type}".replace("/", "_")
    exp_path = os.path.join(exp_dir, key + ".json")
    now = now or _now()

    exp = _read_json(exp_path)
    if not isinstance(exp, dict) or not exp.get("deadline"):
        # 首次登记：从现在起等 timeout；started_at 之后的同型事件才算"到达"，
        # 防止登记前遗留的同类型旧事件错误满足本次等待。
        started_at = _iso(now)
        deadline = now + timedelta(minutes=timeout_min)
        tmp_path = f"{exp_path}.tmp-{os.getpid()}-{uuid.uuid4().hex[:8]}"
        try:
            with open(tmp_path, "w", encoding="utf-8") as fh:
                json.dump({"schema": SCHEMA, "expect": event_type,
                           "project_id": project_id, "unit_id": unit_id,
                           "started_at": started_at,
                           "deadline": _iso(deadline)}, fh, ensure_ascii=False)
            os.replace(tmp_path, exp_path)
        finally:
            if os.path.exists(tmp_path):
                try:
                    os.remove(tmp_path)
                except OSError:
                    pass
        return {"ok": True, "status": "registered",
                "started_at": started_at, "deadline": _iso(deadline)}

    arrived = _event_exists(scope, event_type, project_id, unit_id,
                            since=str(exp.get("started_at") or ""))
    if arrived:
        try:
            os.remove(exp_path)
        except OSError:
            pass
        return {"ok": True, "status": "arrived", "event_type": event_type}

    deadline = _parse_iso(str(exp.get("deadline", "")))
    if deadline is None or now < deadline:
        return {"ok": True, "status": "waiting",
                "deadline": str(exp.get("deadline"))}

    # 超时：产出 missing_predecessor / help 事件，并重置 expectation 再等一轮
    os.remove(exp_path)
    event = make_event(
        "help.missing_predecessor", project_id, unit_id,
        payload={"expected_event": event_type,
                 "message": message[:300] or f"{event_type} 超时未出现",
                 "timeout_min": timeout_min})
    result = publish(event, scope)
    return {"ok": True, "status": "timeout", "published": result,
            "event_id": event["event_id"]}


def _event_exists(scope: str, event_type: str, project_id: str,
                  unit_id: str, since: str | None) -> bool:
    """since（ISO 时间）之后创建的同型事件才算存在；None = 不过滤。"""
    since_dt = _parse_iso(since) if since else None
    for stage in ("inbox", "processing", "processed"):
        d = _stage_dir(scope, stage)
        try:
            names = os.listdir(d)
        except OSError:
            continue
        for name in names:
            if not _is_event_file(name):
                continue
            event, err = _load_event_file(os.path.join(d, name))
            if err:
                continue
            if (event["event_type"] == event_type
                    and event["project_id"] == project_id
                    and event["unit_id"] == unit_id):
                if since_dt is not None:
                    created = _parse_iso(str(event.get("created_at", "")))
                    if created is None or created < since_dt:
                        continue
                return True
    return False


# ---------------------------------------------------------------- CLI ----

def main() -> int:
    ap = argparse.ArgumentParser(description="文件事件交接协议")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("publish")
    p.add_argument("--scope", required=True)
    p.add_argument("--event-type", required=True)
    p.add_argument("--project", required=True)
    p.add_argument("--unit", required=True)
    p.add_argument("--payload", default="{}")
    p.add_argument("--event-id", default=None)
    p.add_argument("--attempt", type=int, default=0)

    p = sub.add_parser("claim"); p.add_argument("--scope", required=True)
    p = sub.add_parser("complete"); p.add_argument("--scope", required=True)
    p.add_argument("--event-id", required=True)
    p.add_argument("--result", choices=["processed", "deadletter"], default="processed")
    p.add_argument("--note", default="")
    p = sub.add_parser("recover"); p.add_argument("--scope", required=True)
    p = sub.add_parser("release"); p.add_argument("--scope", required=True)
    p.add_argument("--event-id", required=True)
    p.add_argument("--note", default="")
    p = sub.add_parser("check")
    p.add_argument("--scope", required=True)
    p.add_argument("--event-type", required=True)
    p.add_argument("--project", required=True)
    p.add_argument("--unit", required=True)
    p.add_argument("--timeout-min", type=float, required=True)
    p.add_argument("--message", default="")

    a = ap.parse_args()
    if a.cmd == "publish":
        try:
            payload = json.loads(a.payload)
        except ValueError:
            print(json.dumps({"ok": False, "status": "bad_payload"}, ensure_ascii=False))
            return 1
        result = publish(make_event(a.event_type, a.project, a.unit, payload,
                                    a.event_id, a.attempt), a.scope)
    elif a.cmd == "claim":
        event = claim(a.scope)
        result = {"ok": event is not None, "event": event}
    elif a.cmd == "complete":
        result = complete(a.scope, a.event_id, a.result, a.note)
    elif a.cmd == "recover":
        result = {"ok": True, "recovered": recover_processing(a.scope)}
    elif a.cmd == "release":
        result = release(a.scope, a.event_id, a.note)
    else:
        result = check_expectation(a.scope, a.event_type, a.project, a.unit,
                                   a.timeout_min, a.message)
    print(json.dumps(result, ensure_ascii=False))
    return 0 if result.get("ok", False) else 1


if __name__ == "__main__":
    sys.exit(main())
