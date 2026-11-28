# -*- coding: utf-8 -*-
"""夜间资源 broker：主车道继续推进，另开一个有界 CPU 准备 worker。"""
from __future__ import annotations

import argparse
import importlib.util
import json
import os
import subprocess
import sys
import time
import uuid

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import paths as P  # noqa: E402
import pipeline_heartbeat as _hb  # noqa: E402

# 2026-11-02 编码根因修复（与 night-production.py 同款）：--status / --dry-run 输出是 JSON，
# 而 scheduler-board.json / night-parallel.json 里含 GBK 控制台无法编码的字符（实测 U+2212），
# cp936 下 print(json.dumps(..., ensure_ascii=False)) 抛 UnicodeEncodeError、被 main 的
# except 兜住后以 rc=1 退出，把 integration-selftest 的 task_runtime 打成硬失败。
try:
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")
except Exception:  # noqa: BLE001 — 老解释器/非 tty 无 reconfigure 时静默跳过
    pass

NIGHT_SCRIPT = os.path.join(HERE, "night-production.py")
STATE_DIR = os.path.join(P.RESEARCH_ROOT, "_state")
MARKER_PATH = os.path.join(STATE_DIR, "night-parallel.json")
BROKER_LOCK_PATH = os.path.join(STATE_DIR, "night-parallel-broker.lock")
BOARD_PATH = os.path.join(STATE_DIR, "scheduler-board.json")
RESULT_DIR = os.path.join(STATE_DIR, "parallel-results")
LANES = 1  # 一个主任务并一项 CPU 准备；GPU 实验仍由主车道独占。
MAX_ATTEMPTS = int(os.environ.get("NIGHT_PARALLEL_MAX_ATTEMPTS", "2"))
# 2026-11-07: 20 分钟上限让这条车道事实上空转——夜里的 CPU 活（screening 30min、
# analysis 45min）全部超限被跳过，两个新课题和 sac-critic 收尾分析整夜没人接。
# 抬到 45 分钟，正好覆盖 screening/analysis 这类真实准备与研究活；
# 车道仍只接 CPU 阶段（GPU_KINDS 一律排除）。
UNIT_TIMEOUT_CAP = int(os.environ.get("NIGHT_PARALLEL_UNIT_TIMEOUT", "2700"))
MIN_WINDOW_MINUTES = int(os.environ.get("NIGHT_PARALLEL_MIN_WINDOW_MINUTES", "25"))
CPU_KINDS = {"design", "hypothesis", "literature", "literature_scan", "packaging",
             "screening", "verification_batch", "proof_check", "analysis", "document",
             "reading", "search"}
TERMINAL_WORKFLOW_STATUSES = {"archived", "stopped", "terminated", "retired", "closed"}

GPU_KINDS = {"experiment", "parallel_experiment", "training", "benchmark"}


def _load_night():
    spec = importlib.util.spec_from_file_location("night_production_parallel", NIGHT_SCRIPT)
    if spec is None or spec.loader is None:
        raise RuntimeError("cannot load night-production.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _read_json(path: str, fallback):
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return fallback


def _write_json(path: str, data: dict) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    temp = path + ".tmp-" + uuid.uuid4().hex[:8]
    with open(temp, "w", encoding="utf-8") as fh:
        json.dump(data, fh, ensure_ascii=False, indent=1, default=str)
    os.replace(temp, path)


def _load_marker() -> dict:
    value = _read_json(MARKER_PATH, {})
    return value if isinstance(value, dict) else {}


def _save_marker(data: dict) -> None:
    _write_json(MARKER_PATH, {"schema": "night-parallel/v1", **data})


def _workers(marker: dict) -> list[dict]:
    rows = marker.get("workers") if isinstance(marker.get("workers"), list) else []
    if not rows and isinstance(marker.get("active"), dict):
        rows = [marker["active"]]
    return [dict(row) for row in rows if isinstance(row, dict)]


def _save_workers(marker: dict, workers: list[dict]) -> dict:
    result = dict(marker or {})
    result["workers"] = workers
    result["active"] = workers[0] if workers else None
    return result


def _broker_lock_acquire(night, stale_s: int = 300) -> bool:
    """Atomic short broker lock; never held while a model/experiment runs."""
    os.makedirs(STATE_DIR, exist_ok=True)
    try:
        fd = os.open(BROKER_LOCK_PATH, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        os.write(fd, json.dumps({"pid": os.getpid(), "at": time.time()}).encode("utf-8"))
        os.close(fd)
        return True
    except FileExistsError:
        current = _read_json(BROKER_LOCK_PATH, {})
        try:
            pid = int(current.get("pid") or 0)
            age = time.time() - float(current.get("at") or 0)
        except (TypeError, ValueError):
            pid, age = 0, stale_s + 1
        if age > stale_s and (not pid or not night._pid_alive(pid)):
            try:
                os.remove(BROKER_LOCK_PATH)
            except OSError:
                return False
            return _broker_lock_acquire(night, stale_s)
        return False
    except OSError:
        return False


def _broker_lock_release() -> None:
    current = _read_json(BROKER_LOCK_PATH, {})
    try:
        owner = int(current.get("pid") or 0)
    except (TypeError, ValueError):
        return
    if owner == os.getpid():
        try:
            os.remove(BROKER_LOCK_PATH)
        except OSError:
            pass


def _marker_lock(night, timeout_s: float = 15) -> bool:
    path = MARKER_PATH + ".lock"
    deadline = time.time() + timeout_s
    while True:
        try:
            fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            os.write(fd, json.dumps({"pid": os.getpid(), "at": time.time()}).encode("utf-8"))
            os.close(fd)
            return True
        except FileExistsError:
            info = _read_json(path, {})
            try:
                pid, age = int(info.get("pid") or 0), time.time() - float(info.get("at") or 0)
            except (TypeError, ValueError):
                pid, age = 0, 9999
            if age > 120 and (not pid or not night._pid_alive(pid)):
                try:
                    os.remove(path)
                except OSError:
                    pass
                continue
            if time.time() >= deadline:
                return False
            time.sleep(0.1)
        except OSError:
            return False


def _marker_unlock() -> None:
    path = MARKER_PATH + ".lock"
    info = _read_json(path, {})
    if int(info.get("pid") or 0) != os.getpid():
        return
    try:
        os.remove(path)
    except OSError:
        pass


def _mutate_marker(night, mutate, timeout_s: float = 15):
    if not _marker_lock(night, timeout_s):
        return None
    try:
        marker = _load_marker()
        result = mutate(marker)
        if result is None:
            return None
        _save_marker(result)
        return result
    finally:
        _marker_unlock()


def _active_pid_alive(night, marker: dict) -> bool:
    active = marker.get("active") if isinstance(marker.get("active"), dict) else {}
    try:
        pid = int(active.get("pid") or 0)
    except (TypeError, ValueError):
        return False
    return bool(pid) and night._pid_alive(pid)


def _slot_for_run(marker: dict, run_id: str) -> dict | None:
    return next((dict(row) for row in _workers(marker)
                 if str(row.get("run_id") or "") == run_id), None)


def _slot_active(night, row: dict) -> bool:
    try:
        worker_pid = int(row.get("worker_pid") or 0)
        detached_pid = int(row.get("detached_pid") or 0)
    except (TypeError, ValueError):
        worker_pid = detached_pid = 0
    if any(pid and night._pid_alive(pid) for pid in (worker_pid, detached_pid)):
        return True
    if row.get("status") == "starting":
        try:
            return time.time() - float(row.get("started_epoch") or 0) < 120
        except (TypeError, ValueError):
            return True
    return False


def select_design_unit(night, snapshots: list[dict], marker: dict,
                       busy_projects: set[str] | None = None) -> tuple[dict | None, str]:
    attempts = marker.get("attempts") if isinstance(marker.get("attempts"), dict) else {}
    busy = busy_projects or set()
    for snapshot in snapshots:
        if not snapshot.get("admission_eligible") or snapshot.get("workflow_valid"):
            continue
        project = str(snapshot.get("project") or "").strip()
        if not project or project in busy or int(attempts.get(project, 0) or 0) >= MAX_ATTEMPTS:
            continue
        unit = night._admitted_design_unit(snapshot)
        if unit is not None:
            return unit, "admitted-design"
    return None, "no-cpu-work"


def _stage_kind(unit: dict) -> str:
    stage = unit.get("workflow_stage") if isinstance(unit.get("workflow_stage"), dict) else {}
    return str(unit.get("kind") or unit.get("stage_kind") or stage.get("kind") or "").strip().lower()


def _resource(unit: dict) -> str:
    stage = unit.get("workflow_stage") if isinstance(unit.get("workflow_stage"), dict) else {}
    resources = stage.get("resources") if isinstance(stage.get("resources"), dict) else {}
    device = str(stage.get("device") or resources.get("device") or unit.get("device") or "").lower()
    declared = str(stage.get("resource") or resources.get("resource") or
                   (stage.get("resources") if isinstance(stage.get("resources"), str) else "") or "").strip().lower()
    if "cuda" in device or device == "gpu" or declared == "gpu" or resources.get("gpu"):
        return "gpu"
    if declared in {"cpu", "none"} or device == "cpu":
        return declared or "cpu"
    kind = _stage_kind(unit)
    if kind in GPU_KINDS or "execution" in kind or kind.endswith("_training"):
        # A driver-generated CPU default is not an explicit workflow declaration.
        return "gpu"
    return str(unit.get("resource") or "cpu").strip().lower()


def _unit_for_snapshot(night, snapshot: dict) -> dict | None:
    project = str(snapshot.get("project") or "").strip()
    if not project or snapshot.get("terminal_action"):
        return None
    if snapshot.get("workflow_valid"):
        if snapshot.get("active"):
            try:
                unit = night._workflow_stage_unit(project)
            except Exception:
                unit = None
        elif snapshot.get("candidate") and not snapshot.get("admission_eligible"):
            unit = night._candidate_screening_unit(snapshot)
            if unit:
                unit.update({"kind": "screening", "resource": "cpu"})
        else:
            return None
    elif snapshot.get("admission_eligible"):
        unit = night._admitted_design_unit(snapshot)
        if unit:
            unit.update({"kind": "design", "resource": "cpu"})
    elif snapshot.get("candidate"):
        unit = night._candidate_screening_unit(snapshot)
        if unit:
            unit.update({"kind": "screening", "resource": "cpu"})
    else:
        unit = None
    if not unit:
        return None
    stage = unit.get("workflow_stage") if isinstance(unit.get("workflow_stage"), dict) else {}
    # 2026-11-17 fb-20bf17d0b3：park 判定必须与主选单一致——同一 (project,stage) 一夜 blocked
    # 达上限后，并行路径也不许再派（此前只有 _workflow_stage_unit 里有这条守卫）。
    stage_id = str(unit.get("stage") or stage.get("id") or "").strip()
    if stage_id:
        try:
            raw = night._stage_blocked_count(project, stage_id)
        except Exception:
            raw = None
        # 只有拿到真数字才判 park：MagicMock/None 这类替身会被 int() 悄悄变成 1，
        # 误触发守卫（2026-11-17 实测 pipeline-hardening-selftest 因此变红）。
        blocked_n = raw if isinstance(raw, (int, float)) and not isinstance(raw, bool) else None
        try:
            limit = int(getattr(night, "NIGHT_STAGE_BLOCKED_LIMIT", 2) or 2)
        except (TypeError, ValueError):
            limit = 2
        if blocked_n is not None and blocked_n >= limit:
            try:
                night._log({"event": "stage-parked", "project": project, "stage": stage_id,
                            "blocked_count": blocked_n, "limit": limit, "lane": "parallel"})
            except Exception:
                pass
            return None
    unit["kind"] = _stage_kind(unit)
    unit["resource"] = _resource(unit)
    unit.setdefault("estimate_min", stage.get("estimate_min", 30))
    return unit


def _project_rank(plan: dict | None, project: str) -> int:
    for index, item in enumerate((plan or {}).get("items") or []):
        if isinstance(item, dict) and str(item.get("project") or "") == project:
            return index
    return 10000


def select_lane_unit(night, snapshots, marker, busy_projects=None):
    busy = set(busy_projects or ())
    attempts = marker.get("attempts") if isinstance(marker.get("attempts"), dict) else {}
    paused = night._paused_projects()
    feedback_paused, _ = night._feedback_controls()
    plan, _ = night._load_night_plan()
    candidates = []
    for snapshot in snapshots:
        project = str(snapshot.get("project") or "").strip()
        if (not project or project in busy or project in paused or project in feedback_paused
                or snapshot.get("terminal_action")):
            continue
        # 归档/停止的课题没有任何可派阶段（实证 2026-11-12：archived 项目被重放第 10 次）
        wf_status = str(snapshot.get("workflow_status") or "").strip().lower()
        if wf_status in TERMINAL_WORKFLOW_STATUSES:
            continue
        if "ready_stage_ids" in snapshot and not (snapshot.get("ready_stage_ids") or []):
            continue
        unit = _unit_for_snapshot(night, snapshot)
        if not unit:
            continue
        kind, resource = _stage_kind(unit), _resource(unit)
        stage = unit.get("workflow_stage") if isinstance(unit.get("workflow_stage"), dict) else {}
        explicit_cpu = str(unit.get("resource") or stage.get("resource") or "").lower() == "cpu"
        if kind in GPU_KINDS or resource not in {"cpu", "none"}:
            continue
        if kind not in CPU_KINDS and not explicit_cpu:
            continue
        if (snapshot.get("candidate") or unit.get("pre_admission")) and int(attempts.get(project, 0) or 0) >= MAX_ATTEMPTS:
            continue
        estimate = int(unit.get("estimate_min") or 30)
        cap = min(UNIT_TIMEOUT_CAP // 60, int(unit.get("cap_minutes") or estimate))
        if cap < 1 or estimate > cap + 5:
            continue
        unit.update({"kind": kind, "resource": resource, "cap_minutes": cap})
        candidates.append((_project_rank(plan, project), estimate, project, unit))
    if not candidates:
        return None, "no-cpu-work"
    candidates.sort(key=lambda item: item[:3])
    unit = candidates[0][3]
    return unit, "admitted-design" if unit.get("pre_admission") else "cpu-safe-stage"


def _publish_receipt(night, unit: dict, result: dict, run_id: str,
                     event_id: str | None = None) -> str | None:
    if night._EVENTS is None:
        return None
    event_id = event_id or uuid.uuid4().hex
    event = night._EVENTS.make_event(
        "unit.receipt", str(unit.get("project") or "_portfolio"), run_id,
        {"logical_stage": str(unit.get("stage") or "design"),
         "status": str(result.get("status") or "failed"),
         "notes": str(result.get("notes") or "")[:1200],
         "artifacts": result.get("result_files") or result.get("artifacts") or [],
         "next_action": result.get("next_action"),
         "next_units": result.get("next_units") if isinstance(result.get("next_units"), list) else [],
         "workflow_stage": unit.get("workflow_stage"), "auto_ack": False,
         "auto_ack_reason": None, "parallel": True,
         "finished_at": time.strftime("%Y-%m-%dT%H:%M:%S")}, event_id=event_id)
    return event_id if night._EVENTS.publish_event(event, night.EVENT_SCOPE).get("ok") else None


def _reconcile_workers(night, marker: dict) -> tuple[dict, list[dict]]:
    kept, completed = [], []
    for row in _workers(marker):
        event_id = str(row.get("receipt_event_id") or "")
        if event_id and night._EVENTS is not None:
            try:
                processed = os.path.isfile(os.path.join(
                    night._EVENTS._stage_dir(night.EVENT_SCOPE, "processed"), event_id + ".json"))
            except Exception:
                processed = False
            if processed and not _slot_active(night, row):
                result_path = str(row.get("result_path") or "")
                if result_path:
                    try:
                        os.remove(result_path)
                    except OSError:
                        pass
                pid_ledger = str(row.get("pid_ledger") or "")
                if pid_ledger and os.path.isfile(pid_ledger):
                    try:
                        os.remove(pid_ledger)
                    except OSError:
                        pass
                completed.append(row)
                continue
            if not processed and row.get("status") == "receipt_pending":
                if not row.get("receipt_published"):
                    result_path = str(row.get("result_path") or "")
                    result = _read_json(result_path, None) if result_path else None
                    unit = row.get("unit") if isinstance(row.get("unit"), dict) else {
                        "project": row.get("project"), "stage": row.get("stage")}
                    if isinstance(result, dict):
                        published = _publish_receipt(night, unit, result,
                                                     str(row.get("run_id") or ""), event_id)
                        if published:
                            row["receipt_published"] = True
                # Keep the durable result until researcher moves the receipt
                # to processed; failed publish/relay retry must stay possible.
                kept.append(row)
                continue
        if _slot_active(night, row):
            kept.append(row)
            continue
        result_path = str(row.get("result_path") or "")
        result = _read_json(result_path, None) if result_path else None
        if not isinstance(result, dict):
            if row.get("status") == "starting" and time.time() - float(row.get("started_epoch") or 0) < 120:
                kept.append(row)
                continue
            result = {"status": "failed", "project": row.get("project"), "stage": row.get("stage"),
                      "artifacts": [], "result_files": [], "commits": [],
                      "notes": "并行 worker 无可读结果文件，按失败释放槽位"}
        detached_pid = int(result.get("_detached_pid") or 0)
        if detached_pid and night._pid_alive(detached_pid):
            row.update({"worker_pid": 0, "detached_pid": detached_pid,
                        "pid": detached_pid, "status": "detached"})
            kept.append(row)
            continue
        unit = row.get("unit") if isinstance(row.get("unit"), dict) else {
            "project": row.get("project"), "stage": row.get("stage")}
        run_id = str(row.get("run_id") or "")
        night._log({"event": "unit-done", "run_id": run_id,
                    "project": row.get("project"), "stage": row.get("stage"),
                    "kind": row.get("kind"), "status": result.get("status", "failed"),
                    "parallel": True, "artifacts": result.get("artifacts", []),
                    "commits": result.get("commits", []), "duration_s": result.get("_duration_s"),
                    "usage": result.get("_usage", {}),
                    "route_receipt": result.get("route_receipt"),
                    "execution_model": (result.get("_usage") or {}).get("model"),
                    "notes": str(result.get("notes") or ""),
                    "artifactsCount": len(result.get("artifacts") or []),
                    "commitsCount": len(result.get("commits") or []),
                    "resultFiles": (result.get("result_files") or [])[:12], "queue_added": 0})
        if result_path:
            try:
                os.remove(result_path)
            except OSError:
                pass
        event_id = _publish_receipt(night, unit, result, run_id,
                                    str(row.get("receipt_event_id") or "") or None)
        if event_id:
            row.update({"pid": 0, "worker_pid": 0, "detached_pid": 0,
                        "receipt_event_id": event_id, "status": "receipt_pending"})
            kept.append(row)
        else:
            completed.append(row)
    return _save_workers(marker, kept), completed


def _mutate_marker(night, mutate, timeout_s: float = 15):
    if not _marker_lock(night, timeout_s):
        return None
    try:
        marker = _load_marker()
        updated = mutate(marker)
        if updated is None:
            return None
        _save_marker(updated)
        return updated
    finally:
        _marker_unlock()


def _worker_run(run_id: str) -> int:
    night = _load_night()
    night._TICK_START = time.time()
    slot = _slot_for_run(_load_marker(), run_id)
    if not slot or not isinstance(slot.get("unit"), dict):
        return 2
    own_pid = os.getpid()
    deadline = time.time() + 90
    while time.time() < deadline:
        slot = _slot_for_run(_load_marker(), run_id)
        if not slot:
            return 2
        if int(slot.get("worker_pid") or 0) == own_pid and slot.get("status") == "running":
            break
        time.sleep(0.2)
    else:
        return 2
    unit = dict(slot["unit"])
    project = str(unit.get("project") or "")
    pid_ledger = str(slot.get("pid_ledger") or "")
    if pid_ledger:
        os.environ["NIGHT_UNIT_PIDS_PATH"] = pid_ledger
    unit["parallel"] = True
    cap_min = max(1, int(unit.get("cap_minutes") or UNIT_TIMEOUT_CAP // 60))
    unit["_timeout_cap_s"] = min(UNIT_TIMEOUT_CAP, cap_min * 60)
    unit["instruction"] = str(unit.get("instruction") or "") + (
        "\\n\\n【CPU 准备车道】不得访问 GPU、不得开始训练或 benchmark；只处理短时文献、设计、"
        "筛查或验证准备；只改本课题目录。")
    night._log({"event": "unit-start", "run_id": run_id, "project": project,
                "stage": unit.get("stage"), "kind": _stage_kind(unit),
                "role": "parallel", "parallel": True,
                "instruction": str(unit.get("instruction") or "")[:160]})
    window = night._window_status()
    remaining = float(window.get("remaining_min") or 0)
    if remaining < 5:
        result = {"status": "blocked", "notes": "剩余夜窗不足，留给后续调度"}
    else:
        try:
            result = night._dispatch_unit(unit, "local-only",
                                          remaining_min=min(remaining - 2, float(cap_min)))
        except Exception as exc:
            result = {"status": "failed", "project": project, "stage": unit.get("stage"),
                      "artifacts": [], "result_files": [], "commits": [],
                      "notes": f"parallel worker error: {type(exc).__name__}: {exc}"}
    result_path = str(slot.get("result_path") or "")
    os.makedirs(os.path.dirname(result_path), exist_ok=True)
    _write_json(result_path, result)
    return 0


def _spawn_worker(run_id: str) -> int:
    flags = (getattr(subprocess, "DETACHED_PROCESS", 0)
             | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
             | getattr(subprocess, "CREATE_BREAKAWAY_FROM_JOB", 0)) if os.name == "nt" else 0
    command = [sys.executable, os.path.abspath(__file__), "--worker-run", run_id]
    kwargs = dict(cwd=HERE, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                  stderr=subprocess.DEVNULL)
    try:
        proc = subprocess.Popen(command, creationflags=flags, **kwargs)
    except OSError as exc:
        # 2026-11-06: gateway 由计划任务拉起后整个进程树在不允许 breakaway 的
        # job 里，CREATE_BREAKAWAY_FROM_JOB 直接 WinError 5 → 并行车道自 11-01 起
        # 每 5 分钟 spawn-failed、一个 worker 都没起来。只对 winerror 5 退回不带
        # breakaway 的形态（同 hermes_cli/main_desktop.py 的做法）；cron 脚本的子进程
        # 在脚本退出后仍存活（夜班 detached 单元实证），所以 worker 不会被连带杀掉。
        # 用 CREATE_NO_WINDOW 而不是 DETACHED_PROCESS：子孙进程继承隐藏控制台，不弹窗。
        if os.name != "nt" or getattr(exc, "winerror", None) != 5:
            raise
        fallback = (getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
                    | getattr(subprocess, "CREATE_NO_WINDOW", 0))
        proc = subprocess.Popen(command, creationflags=fallback, **kwargs)
    return int(proc.pid)


def _publish_board(night, marker: dict, snapshots: list[dict], queued: list[dict]) -> dict:
    running = []
    active = night._read_active_unit()
    if active and str(active.get("status") or "") in {"running", "receipt_ready", "receipt_pending"}:
        resource = str(active.get("resource") or "cpu").lower()
        running.append({"lane": "main", "project": active.get("project_id"),
                        "stage": active.get("stage_id"), "status": active.get("status"),
                        "resource": resource, "started_at": active.get("started_at")})
    for row in _workers(marker):
        status = str(row.get("status") or "running")
        if status == "receipt_pending":
            continue
        lane = "cpu"
        running.append({"lane": lane, "project": row.get("project"),
                        "stage": row.get("stage"), "status": status,
                        "resource": "cpu", "started_at": row.get("started_at")})
    busy = {str(item.get("project") or "") for item in running}
    ready, blocked = [], []
    for snapshot in snapshots:
        project = str(snapshot.get("project") or "")
        if not project or project in busy or snapshot.get("terminal_action"):
            continue
        unit = _unit_for_snapshot(night, snapshot)
        if not unit:
            continue
        kind, resource = _stage_kind(unit), _resource(unit)
        item = {"project": project, "stage": unit.get("stage"), "kind": kind,
                "resource": resource, "estimate_min": unit.get("estimate_min", 30)}
        if resource in {"cpu", "none"} and (kind in CPU_KINDS or resource == "none"):
            ready.append(item)
        else:
            blocked.append({**item, "reason": "由主调度车道按 GPU/实验预算处理"})
    gpu = None
    try:
        probe = subprocess.run(["nvidia-smi", "--query-gpu=name,memory.total,memory.free,utilization.gpu",
                                "--format=csv,noheader"], capture_output=True, text=True,
                               encoding="utf-8", errors="replace", timeout=5)
        if probe.returncode == 0 and probe.stdout.strip():
            parts = [part.strip() for part in probe.stdout.strip().splitlines()[0].split(",")]
            if len(parts) >= 4:
                gpu = {"name": parts[0], "memory_total": parts[1],
                       "memory_free": parts[2], "utilization": parts[3]}
    except Exception:
        pass
    plan, _ = night._load_night_plan()
    board = {"schema": "research-scheduler-board/v1",
             "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
             "window": night._window_status(),
             "resources": {"logical_cpu": os.cpu_count(), "memory_percent": night._memory_percent(), "gpu": gpu},
             "slots": {"gpu": {"capacity": 1, "used": sum(x.get("resource") == "gpu" for x in running)},
                       "cpu": {"capacity": LANES, "used": sum(x.get("lane") == "cpu" for x in running)},
                       "awaiting_review": sum(x.get("lane") == "receipt" for x in running)},
             "running": running, "ready": ready[:50], "blocked": blocked[:50],
             "queued": queued[:50], "plan": {"id": (plan or {}).get("plan_id"),
                                                "revision": (plan or {}).get("revision")}}
    night._atomic_json(os.path.join(STATE_DIR, "scheduler-board.json"), board)
    return board


def _launch_worker(night, unit: dict, reason: str) -> dict | None:
    run_id = uuid.uuid4().hex
    unit_id = night._stable_event_id("parallel:" + run_id)
    receipt_id = night._stable_event_id("unit-receipt:" + run_id)
    result_path = os.path.join(RESULT_DIR, run_id + ".json")
    cap = max(1, min(UNIT_TIMEOUT_CAP // 60, int(unit.get("cap_minutes") or unit.get("estimate_min") or 20)))
    unit["cap_minutes"] = cap
    row = {"project": str(unit.get("project") or ""), "stage": str(unit.get("stage") or ""),
           "kind": _stage_kind(unit), "resource": _resource(unit), "run_id": run_id,
           "unit_id": unit_id, "receipt_event_id": receipt_id, "result_path": result_path,
           "pid_ledger": os.path.join(STATE_DIR, "night-parallel-pids-" + run_id + ".json"),
           "pid": 0, "worker_pid": 0, "started_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
           "started_epoch": time.time(), "lane": "parallel", "status": "starting", "unit": unit}

    def reserve(marker):
        workers = _workers(marker)
        # Shared per-project claim closes the race with the main selector.
        # Re-read the main active marker under the same claim window.
        active = night._read_active_unit() if hasattr(night, "_read_active_unit") else {}
        active_project = str(active.get("project_id") or "") if isinstance(active, dict) else ""
        if active_project and active_project != "_portfolio" and active_project == row["project"]:
            return None
        # A detached main worker can outlive the active marker. The main PID
        # ledger is keyed by process and retains the owning project until exit.
        for entry in night._load_unit_pids().values():
            if not isinstance(entry, dict) or entry.get("project") != row["project"]:
                continue
            try:
                main_pid = int(entry.get("pid") or 0)
            except (TypeError, ValueError):
                continue
            if main_pid > 0 and night._pid_alive(main_pid):
                night._log({"event": "parallel-worker-claim-blocked", "project": row["project"],
                            "stage": row["stage"], "reason": "main-project-pid-alive", "pid": main_pid})
                return None
        if str(row["project"]) in set(night._parallel_lane_busy_projects()):
            return None
        # Unprocessed receipts lock their project, not the shared CPU slot.
        running = [item for item in workers
                   if _slot_active(night, item) and item.get("status") != "receipt_pending"]
        if running or any(str(item.get("project") or "") == row["project"] for item in workers):
            return None
        workers.append(row)
        return _save_workers(marker, workers)

    claim_locked = False
    if hasattr(night, "_project_claim_lock_acquire"):
        claim_locked = bool(night._project_claim_lock_acquire(timeout_s=10.0))
        if not claim_locked:
            night._log({"event": "parallel-worker-claim-blocked",
                        "project": row["project"], "reason": "project-claim-lock-timeout"})
            return None
    try:
        marker = _mutate_marker(night, reserve)
    finally:
        if claim_locked and hasattr(night, "_project_claim_lock_release"):
            night._project_claim_lock_release()
    if marker is None:
        return None
    try:
        pid = _spawn_worker(run_id)
    except Exception as exc:
        def release(marker):
            return _save_workers(marker, [item for item in _workers(marker)
                                          if item.get("run_id") != run_id])
        _mutate_marker(night, release)
        night._log({"event": "parallel-worker-spawn-failed", "run_id": run_id,
                    "project": row["project"], "error": f"{type(exc).__name__}: {exc}"})
        return None

    def activate(marker):
        workers = _workers(marker)
        for item in workers:
            if item.get("run_id") == run_id:
                item.update({"pid": pid, "worker_pid": pid, "status": "running"})
        return _save_workers(marker, workers)
    _mutate_marker(night, activate)
    night._log({"event": "parallel-worker-start", "run_id": run_id, "unit_id": unit_id,
                "project": row["project"], "stage": row["stage"], "pid": pid,
                "reason": reason, "resource": row["resource"], "cap_minutes": cap})
    return {"run_id": run_id, "project": row["project"], "stage": row["stage"], "pid": pid}


def _broker_tick(night, *, dry_run: bool = False) -> dict:
    window = night._window_status()
    remaining = float(window.get("remaining_min") or 0)
    marker = _load_marker()

    def reconcile(marker):
        updated, completed = _reconcile_workers(night, marker)
        updated["_completed_count"] = len(completed)
        return updated
    marker = _mutate_marker(night, reconcile) or marker
    completed_count = int(marker.pop("_completed_count", 0) or 0)
    night._TICK_START = time.time()
    snapshots = night._project_snapshots()
    active = night._read_active_unit()
    busy = {str(row.get("project") or "") for row in _workers(marker)
            if row.get("status") != "receipt_pending" or not row.get("receipt_event_id")}
    if active and str(active.get("status") or "") in {"running", "receipt_ready", "receipt_pending", "missing_receipt_reported"}:
        project = str(active.get("project_id") or "")
        if project and project != "_portfolio":
            busy.add(project)
    active_cpu = any(_slot_active(night, row) and row.get("status") != "receipt_pending"
                     for row in _workers(marker))
    started = None
    if not active_cpu and remaining >= MIN_WINDOW_MINUTES and not night._global_paused() and not night._stop_tonight_active():
        unit, reason = select_lane_unit(night, snapshots, marker, busy)
        if unit:
            started = ({"project": unit.get("project"), "stage": unit.get("stage"), "dry_run": True}
                       if dry_run else _launch_worker(night, unit, reason))
    board = _publish_board(night, marker, snapshots, night._load_queue())
    return {"window": window, "started": started, "running": board["running"],
            "ready": board["ready"], "blocked": board["blocked"],
            "completed_reconciled": completed_count, "board": board}


def run(args) -> int:
    if args.worker_run:
        return _worker_run(args.worker_run)
    night = _load_night()
    night._TICK_START = time.time()
    window = night._window_status()
    remaining = float(window.get("remaining_min") or 0)
    if not window.get("in_window") or remaining < MIN_WINDOW_MINUTES:
        night._log({"event": "parallel-skip", "reason": "outside-window-or-too-short",
                    "remaining_min": remaining})
        return 0
    if night._global_paused() or night._stop_tonight_active():
        return 0
    # 用户在玩游戏吃 CPU 时，并行车道同样保持安静（2026-11-08 用户要求）。
    quiet = night._quiet_game_check()
    if quiet.get("busy"):
        night._log({"event": "parallel-quiet-game-pause", "process": quiet.get("process"),
                    "cpu": quiet.get("cpu")})
        return 0
    lock = night.NightLock(os.path.join(STATE_DIR, "night-parallel-broker.lock"))
    if not lock.acquire():
        return 0
    try:
        shift = night._read_shift_state()
        if (str(shift.get("status") or "") == "ended"
                and str(shift.get("end_reason") or "") in night.SHIFT_TERMINAL_REASONS):
            return 0
        ok, memory = night._ensure_memory_headroom()
        if not ok:
            night._log({"event": "parallel-memory-blocked", **memory})
            return 0
        result = _broker_tick(night, dry_run=args.dry_run)
        if not args.dry_run:
            _hb.record("parallel_lane", ok=True,
                       detail=f"started={bool(result['started'])} ready={len(result['ready'])}",
                       state_dir=STATE_DIR)
        print(json.dumps({"ok": True, "started": result["started"],
                          "running": len(result["running"]), "ready": len(result["ready"]),
                          "blocked": len(result["blocked"]),
                          "completed_reconciled": result["completed_reconciled"]}, ensure_ascii=False))
        return 0
    finally:
        lock.release()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="研究夜班资源调度板与 CPU 准备车道")
    parser.add_argument("--dry-run", action="store_true", help="只选任务，不启动 worker")
    parser.add_argument("--status", action="store_true", help="只读状态")
    parser.add_argument("--workers", type=int, default=None)
    parser.add_argument("--worker-run", default="", help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    global LANES
    if args.workers is not None:
        LANES = max(1, int(args.workers))
    try:
        night = _load_night()
        if args.worker_run:
            return _worker_run(args.worker_run)
        if args.status:
            print(json.dumps({"marker": _load_marker(), "board": _read_json(BOARD_PATH, None),
                              "window": night._window_status()}, ensure_ascii=False, indent=1))
            return 0
        return run(args)
    except Exception as exc:
        print(json.dumps({"ok": False, "error": f"{type(exc).__name__}: {exc}"}, ensure_ascii=False))
        return 1


if __name__ == "__main__":
    sys.exit(main())
