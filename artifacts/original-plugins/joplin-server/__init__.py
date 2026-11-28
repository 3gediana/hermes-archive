"""joplin-server — Joplin Server 生命周期插件（随 Gateway 同生共死）。

行为：
- register() 时检查 80 端口是否已被 Joplin 监听；若否，Popen 拉起
  `node dist/index.js --env prod --env-file <server.env>`。
- 子进程加入 Job Object（KILL_ON_JOB_CLOSE），Gateway 进程退出时子进程自动被杀。
- on_unload / atexit 双保险：插件卸载或进程退出时主动终止子进程。
- 心跳线程：若子进程意外退出而 Gateway 仍活着，自动拉起（幂等，带端口探测）。
"""

from __future__ import annotations

import atexit
import ctypes
import logging
import os
import socket
import subprocess
import sys
import threading
import time
import urllib.request
from pathlib import Path

log = logging.getLogger("joplin-server")

SERVER_ROOT = Path(os.environ.get("JOPLIN_SERVER_ROOT") or r"<DATA_ROOT>")
ENV_FILE = Path(os.environ.get("JOPLIN_SERVER_ENV") or SERVER_ROOT / "server.env")
LOG_DIR = Path(SERVER_ROOT) / "logs"
LOG_FILE = LOG_DIR / "gateway-plugin.log"
PORT = int(os.environ.get("JOPLIN_SERVER_PORT") or "80")
HEALTH_URL = f"http://127.0.0.1:{PORT}/api/ping"
# 公网域名（服务器 origin 校验需要 Host = APP_BASE_URL）
PUBLIC_BASE = os.environ.get("JOPLIN_PUBLIC_BASE_URL") or "http://<DOMAIN>"
_STARTUP_TIMEOUT = 30.0

_JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x2000
_LOCK = threading.Lock()
_SUPERVISOR: "JoplinSupervisor | None" = None


class _WinJob:
    """Windows Job Object：父进程退出即杀子进程。"""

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
            log.warning("Joplin Job Object unavailable: %s", type(exc).__name__)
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
            log.warning("Joplin child could not join Job Object: %s", type(exc).__name__)

    def close(self) -> None:
        if self._handle is None:
            return
        try:
            self._kernel32.CloseHandle(self._handle)
        except Exception:
            pass
        self._handle = None


def _register_log(msg: str) -> None:
    try:
        LOG_DIR.mkdir(parents=True, exist_ok=True)
        with open(LOG_FILE, "a", encoding="utf-8") as f:
            f.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} {msg}\n")
    except Exception:
        pass


def _local_opener():
    return urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _is_up() -> bool:
    try:
        with socket.create_connection(("127.0.0.1", PORT), timeout=1.0):
            return True
    except OSError:
        return False


def _healthy() -> bool:
    """健康检查走公网域名（服务器 origin 校验需要），带 Host 头直连本机。"""
    try:
        import urllib.parse
        host = urllib.parse.urlsplit(PUBLIC_BASE).netloc
        request = urllib.request.Request(PUBLIC_BASE + "/api/ping", headers={
            "Connection": "close",
            "Host": host,
        })
        with _local_opener().open(request, timeout=3.0) as response:
            return response.status == 200
    except Exception:
        return False


class JoplinSupervisor:
    def __init__(self) -> None:
        self.root = SERVER_ROOT
        self.env_file = ENV_FILE
        self.process: subprocess.Popen | None = None
        self._job = _WinJob()

    def start(self) -> dict:
        if self.process is not None and self.process.poll() is None:
            return {"state": "adopted", "pid": self.process.pid, "owned": True}
        if _is_up():
            # 端口被占用但进程不在我们手上：可能是外部已起了一个（如人工调试），视为 adopted
            self.process = None
            return {"state": "adopted", "pid": None, "owned": False}

        LOG_DIR.mkdir(parents=True, exist_ok=True)
        stdout = open(LOG_FILE, "a", encoding="utf-8", errors="replace")
        env = dict(os.environ)
        env.setdefault("NODE_OPTIONS", "")
        env["NODE_OPTIONS"] = (env["NODE_OPTIONS"] + " --disable-proto=delete").strip()

        node_exe = shutil_which("node") or r"C:\Program Files\nodejs\node.exe"
        cmd = [
            node_exe,
            str(self.root / "dist" / "index.js"),
            "--env", "prod",
            "--env-file", str(self.env_file),
        ]
        kwargs = {
            "cwd": str(self.root),
            "stdin": subprocess.DEVNULL,
            "stdout": stdout,
            "stderr": subprocess.STDOUT,
            "env": env,
        }
        if os.name == "nt":
            kwargs["creationflags"] = (
                getattr(subprocess, "CREATE_NO_WINDOW", 0)
                | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
            )
        try:
            self.process = subprocess.Popen(cmd, **kwargs)
        except Exception as exc:
            log.error("Joplin start failed: %s", exc)
            _register_log(f"start failed: {exc}")
            return {"state": "failed", "error": str(exc)}
        self._job.assign(self.process)
        _register_log(f"spawned pid={self.process.pid} node={node_exe}")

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


def _heartbeat_loop(supervisor: JoplinSupervisor) -> None:
    _register_log("heartbeat started")
    while True:
        time.sleep(30)
        # 卸载后必须停跳：_stop_supervisor 已把 _SUPERVISOR 置 None（并 close 了
        # Job 句柄），若这里还持有局部引用继续"救活"，会在插件已卸载后拉起一个
        # 无 Job Object 的孤儿服务，Gateway 退出时无法连带回收（对照
        # hermes-telegram-stack 的 current = _SUPERVISOR 写法）。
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
                # 从未启动成功或外部杀掉：若 Gateway 仍活着，尽力再拉起一次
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


def shutil_which(name: str) -> str | None:
    import shutil
    return shutil.which(name)


def register(ctx) -> None:
    global _SUPERVISOR
    _register_log("register() called")
    with _LOCK:
        if _SUPERVISOR is not None:
            _register_log("register() skipped: already active")
            return
        supervisor = JoplinSupervisor()
        result = supervisor.start()
        _SUPERVISOR = supervisor if result.get("state") in {"started", "adopted"} else None
        _register_log(f"register() state={result.get('state')} pid={result.get('pid')}")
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
        threading.Thread(target=_heartbeat_loop, args=(supervisor,), name="joplin-heartbeat", daemon=True).start()
        _register_log("register() complete")