"""paper-web — 论文阅读室生命周期插件（随 Gateway 同生共死）。

行为（模式与 plugins/joplin-server 一致）：
- register() 时探 127.0.0.1:{port} 是否已有健康阅读室；有则收编（adopted），无则
  Popen 拉起 services/paper-web/server.py（hermes-runtime python，默认 sys.executable）。
- 子进程加入 Job Object（KILL_ON_JOB_CLOSE），Gateway 退出时 OS 自动回收。
- on_unload / atexit 双保险主动终止。
- 心跳线程：子进程意外退出而 Gateway 仍活着 → 幂等拉起。
- 注册 paper_room 工具（toolset: paper，contract: all-profiles），供 agent 查状态、
  触发同步、读问答与阅读统计。
"""

from __future__ import annotations

import atexit
import ctypes
import json
import logging
import os
import socket
import subprocess
import sys
import threading
import time
import urllib.request
from pathlib import Path

log = logging.getLogger("paper-web")

_PORT = int(os.environ.get("HERMES_PAPERWEB_PORT", "15790"))
_BASE = f"http://127.0.0.1:{_PORT}"
_STARTUP_TIMEOUT = 40.0

_PLUGIN_DIR = Path(__file__).resolve().parent
_DATA_ROOT = Path(os.environ.get("HERMES_DATA_HOME") or _PLUGIN_DIR.parents[1])
_SERVICE = _DATA_ROOT / "services" / "paper-web" / "server.py"
_LOG_FILE = _DATA_ROOT / "state" / "paper-web" / "logs" / "gateway-plugin.log"

_JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x2000
_LOCK = threading.Lock()
_SUPERVISOR: "PaperWebSupervisor | None" = None


def _register_log(msg: str) -> None:
    try:
        _LOG_FILE.parent.mkdir(parents=True, exist_ok=True)
        with open(_LOG_FILE, "a", encoding="utf-8") as f:
            f.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} {msg}\n")
    except Exception:
        pass


def _local_opener():
    return urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _is_up() -> bool:
    try:
        with socket.create_connection(("127.0.0.1", _PORT), timeout=1.0):
            return True
    except OSError:
        return False


def _healthy() -> bool:
    try:
        req = urllib.request.Request(_BASE + "/api/health", headers={"Connection": "close"})
        with _local_opener().open(req, timeout=3.0) as resp:
            return resp.status == 200
    except Exception:
        return False


class _WinJob:
    """Windows Job Object：父进程退出即杀子进程（实现抄自 plugins/joplin-server）。"""

    def __init__(self) -> None:
        self._handle = None
        self._kernel32 = None
        try:
            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            handle = kernel32.CreateJobObjectW(None, None)
            if not handle:
                raise ctypes.WinError(ctypes.get_last_error())

            class _IoCounters(ctypes.Structure):
                _fields_ = [(name, ctypes.c_ulonglong) for name in (
                    "ReadOperationCount", "WriteOperationCount", "OtherOperationCount",
                    "ReadTransferCount", "WriteTransferCount", "OtherTransferCount",
                )]

            class _BasicLimit(ctypes.Structure):
                _fields_ = [
                    ("PerProcessUserTimeLimit", ctypes.c_longlong),
                    ("PerJobUserTimeLimit", ctypes.c_longlong),
                    ("LimitFlags", ctypes.c_uint32),
                    ("MinimumWorkingSetSize", ctypes.c_size_t),
                    ("MaximumWorkingSetSize", ctypes.c_size_t),
                    ("ActiveProcessLimit", ctypes.c_uint32),
                    ("Affinity", ctypes.c_size_t),
                    ("PriorityClass", ctypes.c_uint32),
                    ("SchedulingClass", ctypes.c_uint32),
                ]

            class _ExtendedLimit(ctypes.Structure):
                _fields_ = [
                    ("BasicLimitInformation", _BasicLimit),
                    ("IoInfo", _IoCounters),
                    ("ProcessMemoryLimit", ctypes.c_size_t),
                    ("JobMemoryLimit", ctypes.c_size_t),
                    ("PeakProcessMemoryUsed", ctypes.c_size_t),
                    ("PeakJobMemoryUsed", ctypes.c_size_t),
                ]

            info = _ExtendedLimit()
            info.BasicLimitInformation.LimitFlags = _JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
            if not kernel32.SetInformationJobObject(handle, 9, ctypes.byref(info), ctypes.sizeof(info)):
                raise ctypes.WinError(ctypes.get_last_error())
            self._kernel32 = kernel32
            self._handle = handle
        except Exception as exc:
            log.warning("paper-web Job Object unavailable: %s", type(exc).__name__)
            self._handle = None

    @property
    def available(self) -> bool:
        return self._handle is not None

    def assign(self, process: subprocess.Popen) -> None:
        if self._handle is None:
            return
        try:
            self._kernel32.AssignProcessToJobObject(self._handle, int(process._handle))
        except Exception as exc:
            log.warning("paper-web child could not join Job Object: %s", type(exc).__name__)

    def close(self) -> None:
        if self._handle is None:
            return
        try:
            self._kernel32.CloseHandle(self._handle)
        except Exception:
            pass
        self._handle = None


class PaperWebSupervisor:
    def __init__(self) -> None:
        self.process: subprocess.Popen | None = None
        self._job = _WinJob()

    def start(self) -> dict:
        if self.process is not None and self.process.poll() is None:
            return {"state": "adopted", "pid": self.process.pid, "owned": True}
        if _healthy():
            self.process = None
            return {"state": "adopted", "pid": None, "owned": False}
        if _is_up():
            # 端口被占但不健康：可能是别的东西占了端口，不硬抢
            return {"state": "port_busy_unhealthy", "error": f"port {_PORT} occupied"}

        log_file = _LOG_FILE
        log_file.parent.mkdir(parents=True, exist_ok=True)
        stdout = open(log_file, "a", encoding="utf-8", errors="replace")
        python = os.environ.get("HERMES_PAPERWEB_PYTHON") or sys.executable
        cmd = [python, str(_SERVICE)]
        kwargs = {
            "cwd": str(_SERVICE.parent),
            "stdin": subprocess.DEVNULL,
            "stdout": stdout,
            "stderr": subprocess.STDOUT,
        }
        if os.name == "nt":
            kwargs["creationflags"] = (
                getattr(subprocess, "CREATE_NO_WINDOW", 0)
                | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
            )
        try:
            self.process = subprocess.Popen(cmd, **kwargs)
        except Exception as exc:
            _register_log(f"start failed: {exc}")
            return {"state": "failed", "error": str(exc)}
        self._job.assign(self.process)
        _register_log(f"spawned pid={self.process.pid} python={python}")

        deadline = time.monotonic() + _STARTUP_TIMEOUT
        while time.monotonic() < deadline:
            if self.process.poll() is not None:
                self.stop(reason="startup_crash")
                return {"state": "failed", "error": f"child exited code {self.process.returncode}"}
            if _healthy():
                return {"state": "started", "pid": self.process.pid, "owned": True}
            time.sleep(0.5)
        self.stop(reason="startup_timeout")
        return {"state": "failed", "error": "startup timeout"}

    def stop(self, *, reason: str = "plugin_unload") -> None:
        proc = self.process
        if proc is not None and proc.poll() is None:
            try:
                proc.terminate()
                try:
                    proc.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    proc.kill()
            except Exception:
                pass
            _register_log(f"stopped pid={proc.pid} reason={reason}")
        self.process = None
        self._job.close()


def _heartbeat_loop(supervisor: PaperWebSupervisor) -> None:
    _register_log("heartbeat started")
    while True:
        time.sleep(20)
        # 卸载后必须停跳：_stop_supervisor 已把 _SUPERVISOR 置 None（并 close 了
        # Job 句柄），若这里还持有局部引用继续"救活"，会在插件已卸载后拉起一个
        # 无 Job Object 的孤儿服务（对照 hermes-telegram-stack 的写法）。
        with _LOCK:
            current = _SUPERVISOR
        if current is None or current is not supervisor:
            _register_log("heartbeat exiting: supervisor unloaded")
            return
        try:
            if supervisor.process is not None and supervisor.process.poll() is not None:
                _register_log(f"child died rc={supervisor.process.returncode}; restarting")
                supervisor.process = None
                result = supervisor.start()
                _register_log(f"restart state={result.get('state')}")
            elif supervisor.process is None and not _healthy():
                result = supervisor.start()
                _register_log(f"recover state={result.get('state')}")
        except Exception as exc:
            _register_log(f"heartbeat error: {type(exc).__name__}: {exc}")


def _stop_supervisor(*, reason: str = "plugin_unload") -> None:
    global _SUPERVISOR
    with _LOCK:
        if _SUPERVISOR is not None:
            _SUPERVISOR.stop(reason=reason)
            _SUPERVISOR = None


# ---------- paper_room 工具 ----------

def _api(path: str, method: str = "GET", payload: dict | None = None) -> dict:
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    req = urllib.request.Request(
        _BASE + path,
        data=data,
        method=method,
        headers={"Content-Type": "application/json"} if data else {},
    )
    with _local_opener().open(req, timeout=30.0) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _room_status(_args: dict) -> str:
    if not _healthy():
        return "阅读室服务不在线（127.0.0.1:{port}）。心跳线程会自动拉起，也可检查插件日志。".format(port=_PORT)
    try:
        notes = _api("/api/notes")["notes"]
        read = [n for n in notes if n.get("read_seconds", 0) >= 20]
        asked = [n for n in notes if n.get("qa_count", 0) > 0]
        total_read = sum(n.get("read_seconds", 0) for n in notes)
        return (
            f"阅读室在线（{_BASE}）。\n"
            f"馆藏 {len(notes)} 篇 | 读过 {len(read)} 篇 | 问过 {len(asked)} 篇 | "
            f"累计阅读 {total_read / 60:.0f} 分钟。\n"
            f"网页入口：{_BASE}"
        )
    except Exception as exc:
        return f"服务探活成功但查询失败：{type(exc).__name__}: {exc}"


def _room_sync(_args: dict) -> str:
    try:
        result = _api("/api/sync", method="POST")
        return f"已同步 {result.get('notes', '?')} 篇笔记进阅读室。"
    except Exception as exc:
        return f"同步失败：{type(exc).__name__}: {exc}"


def _room_qa_recent(args: dict) -> str:
    limit = max(1, min(50, int(args.get("limit", 10))))
    try:
        records = _api(f"/api/qa?limit={limit}")["records"]
    except Exception as exc:
        return f"读取问答记录失败：{type(exc).__name__}: {exc}"
    if not records:
        return "还没有任何问答记录。"
    lines = []
    for r in records:
        sel = f"（划选：{r['selection'][:40]}…）" if r.get("selection") else ""
        lines.append(
            f"- {time.strftime('%m-%d %H:%M', time.localtime(r['ts']))} "
            f"《{r.get('note_title', r['note_id'])}》{sel}：{r['question'][:80]}"
        )
    return "最近的问答：\n" + "\n".join(lines)


def _room_reading(args: dict) -> str:
    try:
        notes = _api("/api/notes")["notes"]
    except Exception as exc:
        return f"读取阅读统计失败：{type(exc).__name__}: {exc}"
    rows = [n for n in notes if n.get("read_seconds", 0) > 0 or n.get("qa_count", 0) > 0]
    if not rows:
        return "还没有阅读行为记录。"
    rows.sort(key=lambda n: -(n.get("read_seconds", 0) + n.get("qa_count", 0) * 60))
    lines = [
        f"- 《{n['title'][:40]}》读了 {n.get('read_seconds', 0) / 60:.0f} 分钟，问过 {n.get('qa_count', 0)} 次"
        for n in rows[: max(1, min(30, int(args.get("limit", 15))))]
    ]
    return f"阅读投入 Top（共 {len(rows)} 篇有记录）：\n" + "\n".join(lines)


def _room_profile(_args: dict) -> str:
    """读者画像（证据层实时算 + 夜间叙事层）——任何挂 paper 工具集的 Hermes 会话可读。"""
    try:
        sys.path.insert(0, str(_SERVICE.parent))
        import profile as profile_mod  # noqa: E402
        return profile_mod.profile_text()
    except Exception as exc:
        return f"读取画像失败：{type(exc).__name__}: {exc}"


_HANDLERS = {
    "status": _room_status,
    "sync": _room_sync,
    "qa_recent": _room_qa_recent,
    "reading": _room_reading,
    "profile": _room_profile,
}

_TOOLSETS = {k: "paper" for k in _HANDLERS}

_SCHEMAS = {
    "paper_room": {
        "name": "paper_room",
        "description": (
            "论文阅读室（本地 15790 网页端）的状态与数据入口：查看馆藏/阅读/问答统计、"
            "触发 Joplin 笔记同步、读最近的 AI 问答记录与阅读投入排行、读读者画像。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": ["status", "sync", "qa_recent", "reading", "profile"],
                    "description": "status=在线状态与总览；sync=立即同步 Joplin 笔记；qa_recent=最近问答；reading=阅读投入排行；profile=读者画像（水平/主题掌握度/复习到期）",
                },
                "limit": {
                    "type": "integer",
                    "description": "qa_recent/reading 返回条数上限，默认 10/15",
                },
            },
            "required": ["action"],
        },
    },
}


def _handle_paper_room(args: dict) -> str:
    action = (args or {}).get("action", "status")
    handler = _HANDLERS.get(action)
    if handler is None:
        return f"未知 action：{action}（可选：{', '.join(_HANDLERS)}）"
    try:
        return handler(args or {})
    except Exception as exc:
        return f"paper_room 执行出错：{type(exc).__name__}: {exc}"


def register(ctx) -> None:
    global _SUPERVISOR
    _register_log("register() called")
    for name, schema in _SCHEMAS.items():
        ctx.register_tool(
            name=name,
            toolset=_TOOLSETS.get(name, "paper"),
            schema=schema,
            handler=_handle_paper_room,
            description=schema["description"],
            emoji="\U0001F4D6",
        )
    with _LOCK:
        if _SUPERVISOR is not None:
            _register_log("register() skipped: already active")
            return
        supervisor = PaperWebSupervisor()
        result = supervisor.start()
        _SUPERVISOR = supervisor if result.get("state") in {"started", "adopted"} else None
        _register_log(f"register() state={result.get('state')} pid={result.get('pid')} error={result.get('error')}")
        if _SUPERVISOR is None:
            try:
                supervisor.stop(reason="startup_not_ready")
            except Exception:
                pass
            return
        on_unload = getattr(ctx, "on_unload", None)
        if callable(on_unload):
            on_unload(lambda: _stop_supervisor(reason="plugin_unload"))
        atexit.register(lambda: _stop_supervisor(reason="atexit"))
        threading.Thread(target=_heartbeat_loop, args=(supervisor,), name="paperweb-heartbeat", daemon=True).start()
        _register_log("register() complete")
