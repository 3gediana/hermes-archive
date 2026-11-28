"""resident-dispatch — one-hop Main/Steward -> Resident dispatch.

The plugin owns only the cross-profile boundary: it writes a minimal task file
and starts the named Resident through the profile-targeted oneshot runner.
Background scheduling, persistence, completion delivery, and recovery reuse
Hermes' native ``tools.async_delegation`` subsystem.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from pathlib import Path
from typing import Any

DATA_ROOT = (os.environ.get("INTEGRATION_HOME") or
             os.environ.get("HERMES_DATA") or
             os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..")))
PROFILE_DIR = os.path.join(DATA_ROOT, "profiles")
ONESHOT_FILE = (os.environ.get("HERMES_ONESHOT_FILE") or
                os.path.join(DATA_ROOT, "scripts", "hermes-oneshot-file.py"))
PYTHON = os.environ.get("HERMES_ONESHOT_PYTHON") or sys.executable
ALLOWED = {"social", "docs", "operator"}
_DEFAULT_TIMEOUT = 300
_QUEUE_WAIT_TIMEOUT = 30
_PROFILE_LOCKS: dict[str, threading.Lock] = {}
_PROFILE_LOCKS_GUARD = threading.Lock()
THREADS_PATH = Path(DATA_ROOT) / "state" / "resident-dispatch-threads.json"
_THREADS_LOCK = threading.Lock()

HANDOFF_KEYS = {"status", "answer", "evidence", "artifacts", "actions",
                "verification", "graph_candidates", "residual_risk"}

_PROMPT_TMPL = """你是 {profile}（专属 Resident）。这是 Main 派发的任务，请用你的专属工具完成。

## 任务
{task}

## 隔离与协作边界
- 你只代表 {profile} 完成这份子任务，优先使用自己的 profile 配置、技能、工具和工作目录。
- 不读取或改动其他 Resident 的私有 profile 文件；不要把自己的私有工具复制到其他 agent。
- 需要跨 agent 的事实只通过这份 handoff 或明确登记为 shared 的能力传递；不要把私有经验当成全局事实。
- 只完成任务契约中写明的范围；发现需要其他专业领域时，在 handoff 的 residual_risk 中指出，不要越权代做。

## 输出要求
完成后再输出一个**JSON 对象**（放在最后，用 ```json ... ``` 包裹），字段：
{{
  "status": "success|partial|failed|unknown",
  "answer": "对 Main 的最终答复（中文，简明）",
  "evidence": ["证据点/来源，可多个"],
  "artifacts": ["产物路径，可多个"],
  "actions": ["已执行的副作用动作，可多个"],
  "verification": "如何验证结果（或 'N/A'）",
  "graph_candidates": ["可提交图谱的候选观察/知识，带来源，可多个"],
  "residual_risk": "残余风险/未验证项，或 'none'"
}}
除 JSON 外不要输出其他最终内容（推理过程可省略）。"""


def _profile_lock(profile: str) -> threading.Lock:
    with _PROFILE_LOCKS_GUARD:
        return _PROFILE_LOCKS.setdefault(profile, threading.Lock())


def _load_threads() -> dict[str, dict[str, Any]]:
    with _THREADS_LOCK:
        try:
            payload = json.loads(THREADS_PATH.read_text(encoding="utf-8"))
            return payload if isinstance(payload, dict) else {}
        except (FileNotFoundError, json.JSONDecodeError, OSError):
            return {}


def _save_threads(threads: dict[str, dict[str, Any]]) -> None:
    with _THREADS_LOCK:
        THREADS_PATH.parent.mkdir(parents=True, exist_ok=True)
        temporary = THREADS_PATH.with_suffix(".tmp")
        temporary.write_text(json.dumps(threads, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        temporary.replace(THREADS_PATH)


def _new_thread_id() -> str:
    return "rthread_" + uuid.uuid4().hex[:12]


def _extract_session_id(output: str) -> str | None:
    matches = re.findall(r"(?m)^session_id:\s*([^\s]+)\s*$", output or "")
    return matches[-1] if matches else None


def _response(**fields: Any) -> str:
    return json.dumps(fields, ensure_ascii=False)


def _invalid_args(profile: str, task: str) -> str:
    missing = []
    if not profile:
        missing.append("profile")
    if not task:
        missing.append("task")
    return _response(
        status="failed",
        error_code="invalid_args",
        retryable=False,
        missing_fields=missing,
        answer="派发参数不完整；必须同时提供目标 Resident 和最小任务契约。",
        valid_profiles=sorted(ALLOWED),
        example={
            "profile": "social",
            "task": "目标 + 允许范围 + 验收标准",
            "background": True,
        },
        residual_risk="invalid_args",
    )


def _write_task_file(profile: str, task: str) -> str:
    fd, path = tempfile.mkstemp(prefix=f"rd-{profile}-", suffix=".md")
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(_PROMPT_TMPL.format(profile=profile, task=task))
    return path


def _extract_json(text: str) -> dict | None:
    t = text.strip()
    if t.startswith("{"):
        try:
            return json.loads(t)
        except Exception:
            pass
    match = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", text, re.S)
    if match:
        try:
            return json.loads(match.group(1))
        except Exception:
            pass
    start, end = t.find("{"), t.rfind("}")
    if start != -1 and end != -1:
        try:
            return json.loads(t[start:end + 1])
        except Exception:
            pass
    return None


def _run_oneshot(
    profile: str,
    task_path: str,
    timeout: int | None,
    *,
    resident_session_id: str | None = None,
    thread_name: str | None = None,
) -> dict:
    env = os.environ.copy()
    profile_home = os.path.join(PROFILE_DIR, profile)
    env["HERMES_HOME"] = profile_home
    env["HERMES_AGENT_HOME"] = profile_home
    env["HERMES_PROFILE"] = profile
    env.pop("HERMES_AGENT_ROLE", None)
    if not os.path.isfile(ONESHOT_FILE):
        return {
            "status": "failed", "error_code": "missing_oneshot",
            "answer": f"oneshot 文件不存在: {ONESHOT_FILE}", "evidence": [],
            "artifacts": [], "actions": [], "verification": "N/A",
            "graph_candidates": [], "residual_risk": "missing_oneshot",
        }
    command = [PYTHON, ONESHOT_FILE, task_path]
    if resident_session_id:
        command += ["--session-id", resident_session_id]
    elif thread_name:
        command += ["--thread-name", thread_name]
    try:
        proc = subprocess.run(
            command,
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=timeout, env=env,
        )
    except subprocess.TimeoutExpired:
        return {
            "status": "unknown", "error_code": "oneshot_timeout",
            "answer": f"Resident 执行超过 {timeout}s，已停止等待。",
            "evidence": [], "artifacts": [], "actions": [], "verification": "N/A",
            "graph_candidates": [], "residual_risk": "timeout",
        }
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip()
        return {
            "status": "failed", "error_code": "oneshot_exit",
            "answer": detail[:800] or f"oneshot exit={proc.returncode}",
            "evidence": [], "artifacts": [], "actions": [], "verification": "N/A",
            "graph_candidates": [], "residual_risk": f"oneshot_exit_{proc.returncode}",
        }
    output = (proc.stdout or "").strip()
    resident_session_id = _extract_session_id(output) or resident_session_id
    if not output and proc.stderr:
        output = f"[stderr] {proc.stderr[:500]}"
    handoff = _extract_json(output)
    if not handoff:
        return {
            "status": "failed", "error_code": "non_json_handoff",
            "answer": output[:800], "evidence": [], "artifacts": [], "actions": [],
            "verification": "N/A", "graph_candidates": [],
            "residual_risk": "non-JSON handoff",
        }
    for key in HANDOFF_KEYS:
        handoff.setdefault(key, None if key in ("answer", "verification", "residual_risk") else [])
    if resident_session_id:
        handoff["resident_session_id"] = resident_session_id
    return handoff


def _execute(
    profile: str,
    task: str,
    timeout: int | None,
    *,
    resident_session_id: str | None = None,
    thread_name: str | None = None,
) -> dict:
    started = time.monotonic()
    lock = _profile_lock(profile)
    acquired = lock.acquire(timeout=_QUEUE_WAIT_TIMEOUT)
    if not acquired:
        return {
            "status": "unknown", "error_code": "profile_busy",
            "answer": f"目标 profile={profile} 被占用，排队超过 {_QUEUE_WAIT_TIMEOUT}s。",
            "evidence": ["phase=queue_wait", f"wait_timeout={_QUEUE_WAIT_TIMEOUT}s"],
            "artifacts": [], "actions": [], "verification": "N/A",
            "graph_candidates": [], "residual_risk": "queued_timeout",
        }
    task_path = ""
    try:
        task_path = _write_task_file(profile, task)
        handoff = _run_oneshot(
            profile, task_path, timeout,
            resident_session_id=resident_session_id,
            thread_name=thread_name,
        )
        handoff.setdefault("evidence", [])
        if isinstance(handoff["evidence"], list):
            handoff["evidence"].append(
                f"phase=oneshot; queue_wait={time.monotonic() - started:.2f}s; timeout={timeout}s"
            )
        return handoff
    finally:
        lock.release()
        if task_path:
            try:
                os.remove(task_path)
            except OSError:
                pass


def _native_origin() -> tuple[str, str, str, str]:
    from tools.approval import get_current_session_key
    from gateway.session_context import get_session_env

    session_key = get_current_session_key(default="")
    source = get_session_env("HERMES_SESSION_SOURCE", "")
    if source == "tui":
        session_key = get_session_env("HERMES_SESSION_ID", "") or session_key
    parent_session_id = get_session_env("HERMES_SESSION_ID", "")
    origin_ui_session_id = get_session_env("HERMES_UI_SESSION_ID", "")
    # Gateway push platforms use session_key. API-server sessions need the raw
    # session id so Hermes can self-post the completion to the right thread.
    origin_session_id = (
        get_session_env("HERMES_SESSION_CHAT_ID", "")
        if get_session_env("HERMES_SESSION_PLATFORM", "") == "api_server"
        else ""
    )
    return session_key, parent_session_id, origin_ui_session_id, origin_session_id


def _handle_resident_dispatch(args: dict, **_kw) -> str:
    action = str(args.get("action") or "dispatch").strip().lower()
    task = str(args.get("task") or "").strip()
    if action not in {"dispatch", "follow_up"}:
        return _response(
            status="failed", error_code="invalid_action", retryable=False,
            answer="action 只能是 dispatch 或 follow_up。",
            residual_risk="invalid_action",
        )
    if not task:
        return _invalid_args("follow_up" if action == "follow_up" else str(args.get("profile") or ""), task)

    thread_id = str(args.get("resident_thread_id") or "").strip()
    profile = str(args.get("profile") or "").strip()
    resident_session_id = None
    thread_name = None
    threads = _load_threads()
    if action == "follow_up":
        record = threads.get(thread_id)
        if not record:
            return _response(
                status="failed", error_code="thread_not_found", retryable=False,
                answer="未找到 Resident 线程；请传入首次派发返回的 resident_thread_id。",
                residual_risk="thread_not_found",
            )
        if record.get("state") == "running":
            return _response(
                status="failed", error_code="thread_busy", retryable=True,
                answer="该 Resident 线程仍在执行上一条任务，等待完成回投后再继续。",
                resident_thread_id=thread_id, residual_risk="thread_busy",
            )
        profile = str(record.get("profile") or "")
        resident_session_id = str(record.get("resident_session_id") or "") or None
        thread_name = str(record.get("thread_name") or "") or None
        if not resident_session_id and not thread_name:
            return _response(
                status="failed", error_code="thread_session_missing", retryable=False,
                answer="该 Resident 线程没有可恢复的 Hermes session；请新建派发。",
                resident_thread_id=thread_id, residual_risk="thread_session_missing",
            )
    elif not profile:
        return _invalid_args(profile, task)

    if profile not in ALLOWED:
        return _response(
            status="failed", error_code="invalid_profile", retryable=False,
            answer=f"profile 必须是 social/docs/operator（got '{profile}'）",
            valid_profiles=sorted(ALLOWED), residual_risk="invalid_profile",
        )
    if action == "dispatch":
        thread_id = _new_thread_id()
        thread_name = f"resident-{profile}-{thread_id}"
        threads[thread_id] = {
            "profile": profile, "thread_name": thread_name, "state": "starting",
            "resident_session_id": None, "created_at": time.time(), "updated_at": time.time(),
        }
        _save_threads(threads)

    correlation_id = str(args.get("correlation_id") or uuid.uuid4().hex[:12])
    try:
        timeout = int(args.get("timeout") or _DEFAULT_TIMEOUT)
    except (TypeError, ValueError):
        timeout = _DEFAULT_TIMEOUT
    timeout = max(30, min(timeout, 1800))
    background = bool(args.get("background", True))
    execution_timeout = None if background else timeout

    def execute_and_record(mode: str) -> dict:
        handoff = _execute(
            profile, task, execution_timeout,
            resident_session_id=resident_session_id,
            thread_name=thread_name,
        )
        actual_session_id = handoff.get("resident_session_id") or resident_session_id
        current = _load_threads()
        record = current.get(thread_id, {})
        record.update({
            "profile": profile,
            "thread_name": record.get("thread_name") or thread_name,
            "resident_session_id": actual_session_id,
            "state": "completed" if handoff.get("status") in {"success", "partial", "failed", "unknown"} else "failed",
            "updated_at": time.time(),
        })
        current[thread_id] = record
        _save_threads(current)
        handoff.update(
            correlation_id=correlation_id, profile=profile, route="direct_resident",
            mode=mode, resident_thread_id=thread_id,
        )
        return handoff

    if not background:
        handoff = execute_and_record("sync")
        return _response(**handoff)

    try:
        from tools.async_delegation import dispatch_async_delegation
        from gateway.session_context import async_delivery_supported
    except Exception as exc:
        return _response(
            status="failed", error_code="native_async_unavailable", retryable=True,
            answer=f"无法加载 Hermes 原生后台派发: {type(exc).__name__}: {exc}",
            residual_risk="native_async_unavailable",
        )
    if not async_delivery_supported():
        return _response(
            status="failed", error_code="async_delivery_unsupported", retryable=False,
            answer="当前运行入口无法在任务结束后接收后台回投；请显式 background=false 同步执行。",
            residual_risk="async_delivery_unsupported",
        )
    session_key, parent_session_id, origin_ui_session_id, origin_session_id = _native_origin()
    if not session_key:
        return _response(
            status="failed", error_code="missing_return_route", retryable=False,
            answer="当前会话没有可验证的后台回投路由；请显式 background=false 同步执行。",
            residual_risk="missing_return_route",
        )

    current = _load_threads()
    current[thread_id]["state"] = "running"
    current[thread_id]["updated_at"] = time.time()
    _save_threads(current)

    def runner() -> dict:
        handoff = execute_and_record("background")
        return {
            "status": "completed" if handoff.get("status") == "success" else handoff.get("status", "failed"),
            "summary": json.dumps(handoff, ensure_ascii=False),
            "error": None if handoff.get("status") == "success" else handoff.get("answer"),
            "duration_seconds": None,
            "resident_handoff": handoff,
        }

    dispatch = dispatch_async_delegation(
        goal=f"Resident {profile}: {task}",
        context=(f"profile={profile}; correlation_id={correlation_id}; timeout={timeout}s; "
                 f"resident_thread_id={thread_id}; action={action}"),
        toolsets=None, role="resident", model=None, session_key=session_key,
        parent_session_id=parent_session_id or None,
        origin_ui_session_id=origin_ui_session_id, origin_session_id=origin_session_id,
        runner=runner, max_async_children=3,
    )
    if dispatch.get("status") != "dispatched":
        current = _load_threads()
        current[thread_id]["state"] = "rejected"
        current[thread_id]["updated_at"] = time.time()
        _save_threads(current)
        return _response(
            status="failed", error_code="background_rejected", retryable=True,
            answer=dispatch.get("error", "Hermes 原生后台派发被拒绝。"),
            residual_risk="background_rejected", correlation_id=correlation_id,
            profile=profile, route="native_async_resident", resident_thread_id=thread_id,
        )
    return _response(
        status="dispatched", mode="background", profile=profile,
        correlation_id=correlation_id, delegation_id=dispatch["delegation_id"],
        resident_thread_id=thread_id,
        resident_session_id=current.get(thread_id, {}).get("resident_session_id"),
        resident_thread_name=current.get(thread_id, {}).get("thread_name"),
        action=action, route="native_async_resident",
        answer=f"已提交给 {profile} Resident 后台执行；完成后 Hermes 会自动回投结果。",
        verification="任务已登记到 Hermes async_delegations；完成事件将由 Gateway 回投原会话。",
        residual_risk="任务仍在执行中；最终结果以完成回投为准。",
    )


SCHEMA = {
    "type": "object",
    "properties": {
        "action": {"type": "string", "enum": ["dispatch", "follow_up"], "default": "dispatch", "description": "dispatch 创建新的 Resident 会话线程；follow_up 必须携带 resident_thread_id 并恢复同一 Resident 上下文"},
        "resident_thread_id": {"type": "string", "description": "首次 dispatch 返回的稳定 Resident 线程编号；仅 action=follow_up 时必填"},
        "profile": {
            "type": "string", "enum": ["social", "docs", "operator"],
            "description": "目标 Resident profile（必填；加载其自身 config/SOUL/Pack/工具/登录态）",
        },
        "task": {
            "type": "string",
            "description": "最小 Task Spec（必填：目标 + 明确要求 + 验收 + 允许工具）",
        },
        "correlation_id": {"type": "string", "description": "本次派发的关联 ID（幂等/追踪）"},
        "timeout": {"type": "integer", "minimum": 30, "maximum": 1800, "description": "同步模式最大秒数，默认300；后台模式忽略此 wall-clock 限制，仅保留任务自身和进程生命周期约束"},
        "background": {"type": "boolean", "default": True, "description": "默认 true：使用 Hermes 原生持久后台委派并在完成后自动回投；false 仅用于必须当轮取得结果的短任务"},
    },
    "required": ["profile", "task"],
}

HANDLER = _handle_resident_dispatch
TOOLSET = "delegation"


def register(ctx) -> None:
    ctx.register_tool(
        name="resident_dispatch",
        toolset=TOOLSET,
        # OpenAI function-calling shape: JSON Schema body under "parameters"
        # (bare {properties, required} reaches the model with no parameter
        # definitions → model sends empty args {} on every call).
        schema={"description": "跨 profile 派发给 Social/Docs/Operator。默认复用 Hermes 原生持久后台委派和完成回投；必须传 profile 与 task。",
                "parameters": SCHEMA},
        handler=HANDLER,
        description="跨 profile 派发给 Social/Docs/Operator。默认复用 Hermes 原生持久后台委派和完成回投；必须传 profile 与 task。",
    )
