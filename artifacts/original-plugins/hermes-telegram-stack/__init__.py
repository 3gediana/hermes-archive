"""Hermes Gateway lifecycle plugin for the local Telegram network stack.

Supervises two components (the same adoptive pattern as hermes-openrouter-rotator):

- telegram-smart-proxy.py (:17890): the only throat hermes itself goes through
  (start-gateway.py sets TELEGRAM_PROXY=http://127.0.0.1:17890 for every bot
  call and every cron telegram: delivery). Nothing else watched it — when it
  died, all hermes telegram delivery silently broke.
- telegram-node-guard.py (:17891): keeps api.telegram.org reachable through the
  Clash Verge mihomo 故障转移 (Fallback) group, switching nodes on error. Owns
  its own single-instance mutex on :17891, so a plugin-spawned replacement
  never fights a surviving manual instance for node switches.

Semantics (per-process, like every hermes plugin):
- a healthy TCP listener is adopted (owned=False) — never killed by us;
- a dead listener is spawned as our child and assigned to a kill-on-close
  Windows Job Object, so "gateway lives -> stack lives; gateway exits -> stack
  dies", and the next gateway re-adopts/re-spawns;
- a 20s heartbeat re-enters the idempotent ensure path.

Log: <DATA_ROOT> (register/heartbeat
trail) and <DATA_ROOT> (child
stdout/stderr).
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
from pathlib import Path
from typing import Any

log = logging.getLogger(__name__)

_DATA_HOME = Path(__file__).resolve().parents[2]
_REGISTER_LOG = _DATA_HOME / "logs" / "hermes-telegram-stack-plugin.log"
_SPAWN_LOG = _DATA_HOME / "logs" / "hermes-telegram-stack-spawn.log"
_LOCK_PATH = _DATA_HOME / "logs" / "hermes-telegram-stack.lock"

_SUPERVISOR: "TelegramStackSupervisor | None" = None
_SUPERVISOR_LOCK = threading.RLock()

_TRUTHY = frozenset({"1", "true", "yes", "on"})
_JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x2000


def _register_log(msg: str) -> None:
    try:
        _REGISTER_LOG.parent.mkdir(parents=True, exist_ok=True)
        with _REGISTER_LOG.open("a", encoding="utf-8") as f:
            f.write("%s %s\n" % (time.strftime("%Y-%m-%d %H:%M:%S"), msg))
    except Exception:
        pass


def _truthy(value: Any) -> bool:
    return str(value or "").strip().lower() in _TRUTHY


def _bounded_float(name: str, default: float, low: float, high: float) -> float:
    try:
        value = float(os.environ.get(name, default))
    except (TypeError, ValueError):
        return default
    return max(low, min(high, value))


def _bounded_int(name: str, default: int) -> int:
    try:
        value = int(os.environ.get(name, default))
    except ValueError:
        return default
    return value if 1 <= value <= 65535 else default


def _netstat_listening(port: int) -> bool:
    """True when a LISTENING row exists for the port.

    node-guard's single-instance mutex is bind()+listen(1) with NO accept():
    after the first TCP probe fills the backlog, every later connect() just
    times out — a connect probe would false-negative a perfectly healthy guard
    (and trigger a doomed respawn). A LISTENING row has no such side effect.
    """
    if os.name != "nt":
        return False
    try:
        out = subprocess.run(
            ["netstat", "-ano"],
            capture_output=True,
            timeout=5,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        ).stdout
    except Exception:
        return False
    # netstat 在中文 Windows 出 GBK 字节流：绝不能用 text=True（reader 线程
    # UnicodeDecodeError 会让 .stdout 变 None），按字节收、容错解码。
    text = (out or b"").decode("utf-8", errors="replace")
    needle = ":%d " % port
    for line in text.splitlines():
        if needle in line and "LISTENING" in line.upper():
            return True
    return False


def _is_durable_host() -> bool:
    """True only inside the long-lived `hermes gateway run` process.

    与 hermes-openrouter-rotator 同一教训（2026-09-22）：短命 hermes 进程
    （cron 投递/oneshot/CLI）也会 register 本插件；若把组件 spawn 进它们的
    kill-on-close Job Object，宿主几秒/几分钟后退出就会连带杀掉刚拉起的组件。
    长命网关宿主才做严格同生共死；短命宿主只拉自由身实例，下轮 register 收养。
    """
    if _truthy(os.environ.get("TG_STACK_FORCE_DURABLE")):
        return True
    argv = [str(a).lower() for a in sys.argv]
    return "gateway" in argv and "run" in argv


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
                    raise TimeoutError(f"timed out acquiring telegram stack lock: {self.path}")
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
    """Kill-on-close Job Object for children spawned by this plugin."""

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
                    "ReadTransferCount", "WriteTransferCount",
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
            log.warning("telegram stack Job Object unavailable: %s", type(exc).__name__)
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
            log.warning("telegram stack child could not join Job Object: %s", type(exc).__name__)

    def close(self) -> None:
        if self._handle is None:
            return
        try:
            self._kernel32.CloseHandle(self._handle)
        except Exception:
            pass
        self._handle = None


class _Unit:
    """One supervised component: script + probe port + optional child."""

    def __init__(self, name: str, script: Path, port: int, probe: str = "tcp", extra_env: dict[str, str] | None = None) -> None:
        self.name = name
        self.script = script
        self.port = port
        self.probe = probe  # "tcp" = connect probe; "netstat" = LISTENING row probe
        self.extra_env = extra_env or {}
        self.process: subprocess.Popen | None = None
        self.owned = False

    def listening(self, timeout: float = 0.8) -> bool:
        if self.probe == "netstat":
            return _netstat_listening(self.port)
        try:
            with socket.create_connection(("127.0.0.1", self.port), timeout=timeout):
                return True
        except OSError:
            return False


class TelegramStackSupervisor:
    """Ensure both telegram components are up; own only children we spawn."""

    def __init__(self) -> None:
        self.python = str(os.environ.get("TG_STACK_PYTHON") or sys.executable or "python")
        self.startup_timeout = _bounded_float("TG_STACK_STARTUP_TIMEOUT", 10.0, 1.0, 60.0)
        self.durable = _is_durable_host()
        # 只有长命网关宿主才创建/使用 Job Object。
        self._job = _WindowsJob() if self.durable else None
        self.units: list[_Unit] = [
            _Unit(
                "smart-proxy",
                _DATA_HOME / "scripts" / "telegram-smart-proxy.py",
                _bounded_int("TELEGRAM_SMART_PROXY_PORT", 17890),
            ),
            _Unit(
                "node-guard",
                _DATA_HOME / "scripts" / "telegram-node-guard.py",
                _bounded_int("TELEGRAM_NODE_GUARD_MUTEX_PORT", 17891),
                probe="netstat",
            ),
        ]
        self._spawn_file = None
        # 注意：此处不得再无条件创建 _WindowsJob()（历史死赋值曾覆盖上面的
        # durable 判定）——短命宿主持有 kill-on-close 句柄毫无意义，且会让
        # start() 返回的 "job" 字段谎报可用。

    def _spawn(self, unit: _Unit) -> None:
        if not unit.script.is_file():
            raise FileNotFoundError(f"telegram stack script not found: {unit.script}")
        if self._spawn_file is None:
            self._spawn_file = _SPAWN_LOG.open("a", encoding="utf-8", errors="replace", buffering=1)
        env = dict(os.environ)
        env.update(unit.extra_env)
        env["HERMES_TELEGRAM_STACK_MANAGED"] = "1"
        creationflags = (
            getattr(subprocess, "CREATE_NO_WINDOW", 0)
            | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        )
        unit.process = subprocess.Popen(
            [self.python, str(unit.script)],
            stdin=subprocess.DEVNULL,
            stdout=self._spawn_file,
            stderr=subprocess.STDOUT,
            env=env,
            creationflags=creationflags,
            close_fds=True,
        )
        unit.owned = True
        # 同生共死只对长命网关宿主生效；短命宿主拉起的组件是自由身。
        if self.durable and self._job is not None:
            self._job.assign(unit.process)
        log.info("telegram stack spawned %s pid=%s durable=%s", unit.name, unit.process.pid, self.durable)

    def _wait_listening(self, unit: _Unit) -> bool:
        deadline = time.monotonic() + self.startup_timeout
        while time.monotonic() < deadline:
            if unit.process is not None and unit.process.poll() is not None:
                return False
            if unit.listening():
                return True
            time.sleep(0.2)
        return False

    def ensure_unit(self, unit: _Unit) -> str:
        if unit.listening():
            if unit.owned:
                # 我们亲生的还活着：什么都不做
                return "up_owned"
            return "adopted"
        # 端口死了。若我们 spawn 的孩子已退出，清掉旧记录再重生。
        if unit.process is not None and unit.process.poll() is not None:
            unit.process = None
            unit.owned = False
        self._spawn(unit)
        if self._wait_listening(unit):
            return "started"
        # 起不来（被 mutex 挡了、脚本报错）：杀掉这个刚拉起的坏实例再放弃，
        # 下一轮 register/心跳/看门狗再收养。这是唯一允许杀子进程的路径——
        # 其余退出路径一律不杀：短命宿主退出不牵连组件（见 _is_durable_host）。
        self._abandon_failed(unit)
        return "failed"

    def _abandon_failed(self, unit: _Unit) -> None:
        process = unit.process
        unit.process = None
        unit.owned = False
        if process is not None and process.poll() is None:
            try:
                process.terminate()
                process.wait(timeout=3.0)
            except Exception:
                try:
                    process.kill()
                except Exception:
                    pass

    def start(self) -> dict[str, Any]:
        with _InstanceFileLock(_LOCK_PATH):
            states = {unit.name: self.ensure_unit(unit) for unit in self.units}
        return {"states": states, "job": self._job is not None and self._job.available}

    def healthy(self) -> bool:
        return all(unit.listening() for unit in self.units)

    def stop(self, *, reason: str = "plugin_unload") -> None:
        # 不杀任何子进程：短命宿主退出不牵连组件；长命网关的死亡语义由 OS 的
        # Job Object kill-on-close 在进程退出时自动生效（也不 close 句柄——
        # 插件热重载时关句柄会误杀组件；句柄随进程退出自然释放）。
        for unit in self.units:
            unit.process = None
            unit.owned = False
        if self._spawn_file is not None:
            try:
                self._spawn_file.close()
            except Exception:
                pass
            self._spawn_file = None
        log.info("telegram stack supervisor stopped reason=%s durable=%s", reason, self.durable)


def _start_heartbeat(supervisor: TelegramStackSupervisor) -> None:
    interval = _bounded_float("TG_STACK_HEARTBEAT_SECONDS", 20.0, 5.0, 300.0)

    def _loop() -> None:
        while True:
            time.sleep(interval)
            with _SUPERVISOR_LOCK:
                current = _SUPERVISOR
            if current is None:
                return
            try:
                for unit in current.units:
                    if not unit.listening():
                        _register_log(f"heartbeat: {unit.name} down, restarting")
                        with _SUPERVISOR_LOCK:
                            with _InstanceFileLock(_LOCK_PATH):
                                state = current.ensure_unit(unit)
                        _register_log(f"heartbeat: {unit.name} state={state}")
            except Exception as exc:
                log.warning("telegram stack heartbeat failed: %s", type(exc).__name__)

    threading.Thread(target=_loop, name="telegram-stack-heartbeat", daemon=True).start()


def _stop_supervisor(*, reason: str = "plugin_unload") -> None:
    global _SUPERVISOR
    with _SUPERVISOR_LOCK:
        supervisor = _SUPERVISOR
        _SUPERVISOR = None
    if supervisor is not None:
        supervisor.stop(reason=reason)


def register(ctx: Any) -> None:
    """Ensure the telegram stack is running whenever any Hermes process loads this plugin."""
    global _SUPERVISOR
    if _truthy(os.environ.get("TG_STACK_DISABLE")):
        _register_log("register() skipped: TG_STACK_DISABLE set")
        return
    _register_log("register() called")
    with _SUPERVISOR_LOCK:
        if _SUPERVISOR is not None:
            _register_log("register() skipped: supervisor already active")
            return
        try:
            _register_log("register() building supervisor")
            supervisor = TelegramStackSupervisor()
            _register_log("register() supervisor built durable=%s" % supervisor.durable)
            result = supervisor.start()
            _register_log("register() start() -> %s" % (result,))
            _SUPERVISOR = supervisor
            _register_log("register() states=%s job=%s" % (result["states"], result["job"]))
            log.info("telegram stack plugin states=%s job=%s", result["states"], result["job"])
            on_unload = getattr(ctx, "on_unload", None)
            if callable(on_unload):
                on_unload(lambda: _stop_supervisor(reason="plugin_unload"))
            atexit.register(_stop_supervisor)
            _start_heartbeat(_SUPERVISOR)
        except Exception as exc:
            log.warning("telegram stack plugin start failed; Hermes continues: %s", type(exc).__name__)
            _register_log("register() failed: %s" % type(exc).__name__)
            _SUPERVISOR = None
