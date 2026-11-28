"""Hermes Gateway lifecycle plugin for the local model resource pool.

This plugin owns process lifecycle only. The actual provider-neutral proxy
implementation stays in the adjacent service directory. The historical
OpenRouter key rotation remains compatible, but the service can also route
registered providers and maintain a model catalogue.

The supervisor is deliberately adoptive:
- a healthy listener on 127.0.0.1:15730 is reused;
- the heartbeat owns recovery while Hermes is running;
- a file lock closes the race between multiple Gateway/profile discoveries.
"""

from __future__ import annotations

import atexit
import ctypes
import json
import logging
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

log = logging.getLogger(__name__)

# 独立注册日志：Hermes 的 logging 在 gateway 早期可能还没配置好输出，插件
# 是否被加载/register 是否执行，用这个文件独立记录，排障不依赖 Hermes 日志。
_REGISTER_LOG = (Path(__file__).resolve().parents[2] / "services" / "or-rotator" / "plugin-register.log")


def _register_log(msg: str) -> None:
    try:
        _REGISTER_LOG.parent.mkdir(parents=True, exist_ok=True)
        with _REGISTER_LOG.open("a", encoding="utf-8") as f:
            f.write("%s %s\n" % (time.strftime("%Y-%m-%d %H:%M:%S"), msg))
    except Exception:
        pass

_SUPERVISOR: "RotatorSupervisor | None" = None
_SUPERVISOR_LOCK = threading.RLock()

_TRUTHY = frozenset({"1", "true", "yes", "on"})
_JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x2000


def _truthy(value: Any) -> bool:
    return str(value or "").strip().lower() in _TRUTHY


def _is_durable_host() -> bool:
    """Return whether the plugin runs inside the long-lived Gateway process.

    The value is retained for diagnostics and lifecycle policy decisions. The
    model pool is deliberately never assigned to the Gateway Job Object, so a
    Gateway restart does not terminate a healthy listener.
    """
    if _truthy(os.environ.get("HERMES_OR_ROTATOR_FORCE_DURABLE")):
        return True
    argv = [str(a).lower() for a in sys.argv]
    return "gateway" in argv and "run" in argv


def _service_root() -> Path:
    configured = str(os.environ.get("HERMES_OR_ROTATOR_ROOT") or "").strip()
    if configured:
        return Path(configured).expanduser().resolve()
    # Plugin: <hermes-data>/plugins/hermes-openrouter-rotator/__init__.py
    return (Path(__file__).resolve().parents[2] / "services" / "or-rotator").resolve()


def _bounded_float(name: str, default: float, low: float, high: float) -> float:
    try:
        value = float(os.environ.get(name, default))
    except (TypeError, ValueError):
        return default
    return max(low, min(high, value))


def _bounded_port() -> int:
    try:
        value = int(os.environ.get("HERMES_OR_ROTATOR_PORT", "15730"))
    except ValueError:
        value = 15730
    return value if 1 <= value <= 65535 else 15730


class _InstanceFileLock:
    """Small cross-platform advisory lock for the spawn/adopt critical section."""

    def __init__(self, path: Path, timeout: float = 10.0) -> None:
        self.path = path
        self.timeout = timeout
        self._file = None

    def __enter__(self) -> "_InstanceFileLock":
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._file = self.path.open("a+b")
        self._file.seek(0)
        self._file.write(b"0")
        self._file.flush()
        deadline = time.monotonic() + self.timeout
        while True:
            try:
                self._lock_once()
                return self
            except (OSError, IOError):
                if time.monotonic() >= deadline:
                    self._file.close()
                    self._file = None
                    raise TimeoutError(f"timed out acquiring rotator lock: {self.path}")
                time.sleep(0.05)

    def _lock_once(self) -> None:
        self._file.seek(0)
        if os.name == "nt":
            import msvcrt

            self._file.seek(0)
            msvcrt.locking(self._file.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(self._file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)

    def __exit__(self, exc_type, exc, tb) -> None:
        if self._file is None:
            return
        try:
            self._file.seek(0)
            if os.name == "nt":
                import msvcrt

                msvcrt.locking(self._file.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl

                fcntl.flock(self._file.fileno(), fcntl.LOCK_UN)
        except (OSError, IOError):
            pass
        finally:
            self._file.close()
            self._file = None


class _WindowsJob:
    """Kill-on-close Job Object for a child created by this plugin."""

    def __init__(self) -> None:
        self._handle = None
        self._kernel32 = None
        if os.name != "nt":
            return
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
            if not kernel32.SetInformationJobObject(
                handle,
                9,
                ctypes.byref(info),
                ctypes.sizeof(info),
            ):
                raise ctypes.WinError(ctypes.get_last_error())
            self._kernel32 = kernel32
            self._handle = handle
        except Exception as exc:
            log.warning("OpenRouter rotator Job Object unavailable: %s", type(exc).__name__)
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
            log.warning("OpenRouter rotator child could not join Job Object: %s", type(exc).__name__)

    def close(self) -> None:
        if self._handle is None:
            return
        try:
            self._kernel32.CloseHandle(self._handle)
        except Exception:
            pass
        self._handle = None


def _local_opener():
    # Do not send loopback lifecycle probes through the user's network proxy.
    return urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _probe_json(opener, url: str, timeout: float) -> dict | None:
    try:
        request = urllib.request.Request(url, headers={"Connection": "close"})
        with opener.open(request, timeout=timeout) as response:
            if response.status != 200:
                return None
            # 4MB 上限（原 128KB）：2026-10-29 /v1/status 涨到 183KB 后被截断，
            # json 解析失败 → _healthy() 永久 False，无论服务多快——假 unhealthy
            # 触发无限「重启/杀掉刚起的健康实例」churn（实例 PID 每 ~15s 换一次）。
            # 回环端点的一次性 JSON 快照，4MB 足够且不会掩盖真实问题。
            payload = json.loads(response.read(4 * 1024 * 1024).decode("utf-8"))
            return payload if isinstance(payload, dict) else None
    except (OSError, ValueError, urllib.error.URLError, urllib.error.HTTPError):
        return None


def _port_in_use(host: str, port: int) -> bool:
    try:
        with socket.create_connection((host, port), timeout=0.25):
            return True
    except OSError:
        return False


class RotatorSupervisor:
    """Ensure one existing rotator service and own only children we spawn."""

    def __init__(self, root: Path, host: str, port: int) -> None:
        self.root = root
        self.host = host
        self.port = port
        self.script = root / "server.py"
        self.python = str(os.environ.get("HERMES_OR_ROTATOR_PYTHON") or sys.executable or "python")
        self.startup_timeout = _bounded_float("HERMES_OR_ROTATOR_STARTUP_TIMEOUT", 15.0, 1.0, 60.0)
        self.probe_timeout = 0.8
        self.lock_path = root / "gateway-plugin-instance.lock"
        self.log_path = root / "gateway-plugin.log"
        self.process: subprocess.Popen | None = None
        self.owned = False
        self.durable = _is_durable_host()
        self._log_file = None
        # 只有长命网关宿主才创建/使用 Job Object；短命宿主持有句柄毫无意义。
        self._job = _WindowsJob() if self.durable else None

    @property
    def base_url(self) -> str:
        return f"http://{self.host}:{self.port}"

    def _healthy(self) -> bool:
        opener = _local_opener()
        health = _probe_json(opener, self.base_url + "/healthz", self.probe_timeout)
        if not health or health.get("ok") is not True:
            return False
        status = _probe_json(opener, self.base_url + "/v1/status", self.probe_timeout)
        return isinstance(status, dict) and isinstance(status.get("keys"), list)

    def _spawn(self) -> None:
        if not self.script.is_file():
            raise FileNotFoundError(f"rotator server.py not found: {self.script}")
        self.root.mkdir(parents=True, exist_ok=True)
        self._log_file = self.log_path.open("a", encoding="utf-8", buffering=1)
        env = dict(os.environ)
        env["HERMES_OR_ROTATOR_MANAGED"] = "1"
        creationflags = (
            getattr(subprocess, "CREATE_NO_WINDOW", 0)
            | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        )
        self.process = subprocess.Popen(
            [self.python, str(self.script)],
            cwd=str(self.root),
            stdin=subprocess.DEVNULL,
            stdout=self._log_file,
            stderr=subprocess.STDOUT,
            env=env,
            creationflags=creationflags,
            close_fds=True,
        )
        self.owned = True
        # The pool stays outside the Gateway Job Object. A Gateway restart must
        # not terminate a healthy pool; the heartbeat below adopts or replaces it.
        log.info("model resource pool spawned by Gateway plugin pid=%s durable=%s job=none", self.process.pid, self.durable)

    def _wait_healthy(self) -> bool:
        deadline = time.monotonic() + self.startup_timeout
        while time.monotonic() < deadline:
            if self.process is not None and self.process.poll() is not None:
                return False
            if self._healthy():
                return True
            time.sleep(0.2)
        return False

    def start(self) -> dict[str, Any]:
        self.root = self.root.resolve()
        with _InstanceFileLock(self.lock_path):
            if self._healthy():
                log.info("model resource pool already healthy; reusing existing instance")
                return {"state": "adopted", "owned": False, "url": self.base_url}
            if _port_in_use(self.host, self.port):
                # Gateway restarts kill the old proxy child but the port may
                # linger for a moment (TIME_WAIT / dying process). Blocking
                # forever strands CC Switch; schedule bounded retries instead.
                log.warning(
                    "OpenRouter rotator port %s occupied but health check failed; "
                    "scheduling retry in case the old instance is shutting down",
                    self.port,
                )
                self._schedule_retry(delay=3.0)
                return {"state": "blocked", "owned": False, "url": self.base_url}
            self._spawn()
            if self._wait_healthy():
                return {"state": "started", "owned": True, "url": self.base_url}
            self.stop(reason="startup_failed")
            return {"state": "degraded", "owned": False, "url": self.base_url}

    def _schedule_retry(self, *, delay: float) -> None:
        """Retry adoption later (bounded) when the port was briefly occupied.

        Uses a daemon thread so it never blocks Gateway shutdown; each retry
        re-enters the same lock-protected start() path, so concurrent
        Gateway/profile discoveries still resolve to one instance. Retries up
        to 5 times at ~4s intervals (~20s window) — long enough for a dying
        proxy process to release the port, without hammering forever.
        """

        def _retry() -> None:
            for attempt in range(1, 6):
                time.sleep(delay)
                with _SUPERVISOR_LOCK:
                    global _SUPERVISOR
                    if _SUPERVISOR is not None:
                        return  # someone else adopted/started meanwhile
                    try:
                        supervisor = RotatorSupervisor(self.root, self.host, self.port)
                        result = supervisor.start()
                        if result.get("state") in {"started", "adopted"}:
                            _SUPERVISOR = supervisor
                            log.info(
                                "OpenRouter rotator retry state=%s owned=%s url=%s",
                                result.get("state"), result.get("owned"), result.get("url"),
                            )
                            return
                        supervisor.stop(reason="retry_not_ready")
                    except Exception as exc:
                        log.warning(
                            "OpenRouter rotator retry %d failed: %s",
                            attempt, type(exc).__name__,
                        )

        thread = threading.Thread(target=_retry, name="or-rotator-retry", daemon=True)
        thread.start()

    def stop(self, *, reason: str = "plugin_unload") -> None:
        process = self.process
        self.process = None
        owned = self.owned
        self.owned = False
        if reason == "startup_failed" and owned and process is not None and process.poll() is None:
            # 唯一允许杀子进程的路径：自己刚拉起、但没等到健康——那是个坏实例。
            # 其他任何退出路径都不杀：短命宿主退出不牵连池子（2026-09-22 反复殉葬的
            # 修法）；长命网关的死亡语义交给 OS——Job Object kill-on-close 在网关
            # 进程退出时自动生效，不需要也不应该由 atexit 提前代劳。
            try:
                process.terminate()
                process.wait(timeout=3.0)
            except Exception:
                try:
                    process.kill()
                except Exception:
                    pass
        # 注意：这里故意不 close Job Object。close 句柄 = kill-on-close 触发，
        # 会长命网关的插件热重载时误杀池子；句柄随进程退出自然释放即可。
        if self._log_file is not None:
            try:
                self._log_file.close()
            except Exception:
                pass
            self._log_file = None
        log.info("OpenRouter rotator supervisor stopped reason=%s owned=%s durable=%s", reason, owned, self.durable)


def _start_heartbeat(supervisor: "RotatorSupervisor") -> None:
    """Keep the adopted or plugin-started pool available while Hermes runs.

    The loop is the only recovery owner for port 15730. It uses the same
    lock-protected adopt/start path as registration and never manages any
    unrelated service.
    """

    def _loop() -> None:
        interval = _bounded_float("HERMES_OR_ROTATOR_HEARTBEAT_SECONDS", 20.0, 5.0, 300.0)
        while True:
            time.sleep(interval)
            global _SUPERVISOR
            with _SUPERVISOR_LOCK:
                current = _SUPERVISOR
            if current is None:
                return
            try:
                if not current._healthy():
                    _register_log("heartbeat: proxy unhealthy, restarting")
                    with _SUPERVISOR_LOCK:
                        result = current.start()
                    _register_log("heartbeat: restart state=" + str(result.get("state")))
                    log.info("OpenRouter rotator heartbeat state=%s", result.get("state"))
            except Exception as exc:
                log.warning("OpenRouter rotator heartbeat failed: %s", type(exc).__name__)

    threading.Thread(target=_loop, name="or-rotator-heartbeat", daemon=True).start()


def _stop_supervisor(*, reason: str = "plugin_unload") -> None:
    global _SUPERVISOR
    with _SUPERVISOR_LOCK:
        supervisor = _SUPERVISOR
        _SUPERVISOR = None
    if supervisor is not None:
        supervisor.stop(reason=reason)


_SERVICE_TASK_DEFAULT = "Hermes_ModelPool_Serve"


def _standalone_enabled() -> bool:
    """Return whether an explicit scheduled-task-only override is enabled.

    The normal path keeps the pool under the Gateway plugin's adoptive
    heartbeat.  The pool process is deliberately outside the Gateway Job
    Object, so a Gateway restart does not terminate a healthy listener.
    Set ``HERMES_OR_ROTATOR_STANDALONE=1`` only when the scheduled task must
    be the sole owner. ``HERMES_OR_ROTATOR_INPROC=1`` remains a compatibility
    override for callers that explicitly request the in-process path.
    """
    if _truthy(os.environ.get("HERMES_OR_ROTATOR_INPROC", "0")):
        return False
    return _truthy(os.environ.get("HERMES_OR_ROTATOR_STANDALONE", "0"))


def _ensure_standalone_service() -> None:
    """Nudge the standalone scheduled task; never spawn or own a child."""
    task = str(os.environ.get("HERMES_OR_ROTATOR_SERVICE_TASK") or _SERVICE_TASK_DEFAULT).strip()
    supervisor = RotatorSupervisor(_service_root(), "127.0.0.1", _bounded_port())
    try:
        if supervisor._healthy():
            _register_log("standalone: pool healthy; gateway does not own it")
            return
    except Exception as exc:
        _register_log("standalone: health probe failed: %s" % type(exc).__name__)
    _register_log("standalone: pool down; running scheduled task " + task)
    try:
        subprocess.run(
            ["schtasks", "/Run", "/TN", task],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            timeout=15,
        )
    except Exception as exc:
        _register_log("standalone: task start failed: %s: %s" % (type(exc).__name__, exc))


def register(ctx: Any) -> None:
    """Ensure the proxy is running when this plugin loads.

    Intentionally does NOT gate on ``_HERMES_GATEWAY``: the CLI entry path
    may call plugin discovery before gateway/run.py sets that marker (the
    marker is set at module import, while discovery can run earlier), which
    previously caused the proxy to never start in the real gateway. The
    supervisor is fully idempotent (port probe + lock + adopt) and the child
    stays outside the Gateway Job Object; the heartbeat owns recovery while
    Hermes runs, and an adopted pool remains across a Gateway restart.
    """
    global _SUPERVISOR
    if _standalone_enabled():
        _register_log("register() standalone mode; HERMES_GATEWAY=" + str(os.environ.get("_HERMES_GATEWAY")))
        _ensure_standalone_service()
        return
    _register_log("register() called; HERMES_GATEWAY=" + str(os.environ.get("_HERMES_GATEWAY")))
    with _SUPERVISOR_LOCK:
        if _SUPERVISOR is not None:
            _register_log("register() skipped: supervisor already active")
            return
        try:
            supervisor = RotatorSupervisor(_service_root(), "127.0.0.1", _bounded_port())
            result = supervisor.start()
            _SUPERVISOR = supervisor if result.get("state") in {"started", "adopted"} else None
            _register_log("register() state=" + str(result.get("state")) + " owned=" + str(result.get("owned")))
            log.info(
                "OpenRouter rotator plugin state=%s owned=%s url=%s",
                result.get("state"), result.get("owned"), result.get("url"),
            )
            if _SUPERVISOR is None:
                supervisor.stop(reason="startup_not_ready")
                return
            on_unload = getattr(ctx, "on_unload", None)
            if callable(on_unload):
                on_unload(lambda: _stop_supervisor(reason="plugin_unload"))
            atexit.register(_stop_supervisor)
            _start_heartbeat(_SUPERVISOR)
        except Exception as exc:
            log.warning("OpenRouter rotator plugin start failed; Hermes continues: %s", type(exc).__name__)
            _SUPERVISOR = None
