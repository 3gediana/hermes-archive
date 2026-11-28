"""Thin optional loader for the Hermes Companion Hall lifecycle bridge.

The Hall implementation stays in the Companion service checkout.  This file
is intentionally small so a missing checkout, unsupported Gateway runtime, or
loader error can never prevent Hermes Gateway startup.
"""

from __future__ import annotations

import importlib.util
import logging
import os
import sys
from pathlib import Path
from types import ModuleType
from typing import Any

log = logging.getLogger(__name__)
_SUPERVISOR: Any = None


def _stop_supervisor(*, reason: str = "plugin_unload") -> None:
    """Release the Hall child when Hermes unloads this plugin.

    Gateway shutdown still has the process-level ``atexit``/Job Object
    fallback in the service bridge, but PluginManager unloads are a separate
    lifecycle (disable, force rediscovery, and rollback).  Keep the global
    reference clear before stopping so a reentrant cleanup cannot stop a new
    supervisor twice.
    """
    global _SUPERVISOR
    supervisor = _SUPERVISOR
    _SUPERVISOR = None
    if supervisor is None:
        return
    try:
        supervisor.stop(reason=reason)
    except Exception as exc:  # defensive boundary: unload must not break Gateway
        log.warning("Hermes Companion Hall plugin stop failed (%s); continuing", type(exc).__name__)


def _load_runtime() -> ModuleType | None:
    root_raw = str(os.environ.get("HERMES_COMPANION_SERVICE_ROOT") or "").strip()
    script_raw = str(os.environ.get("HERMES_COMPANION_HALL_SCRIPT") or "").strip()
    if not root_raw and not script_raw:
        log.warning(
            "Hermes Companion Hall plugin is installed but not deployed: "
            "set HERMES_COMPANION_SERVICE_ROOT; Gateway continues without Hall"
        )
        return None
    root = Path(root_raw or script_raw).expanduser()
    if root.is_file():
        root = root.parent
    module_path = root / "adapters" / "gateway" / "plugin_lifecycle.py"
    if not module_path.is_file():
        log.warning("Hermes Companion Hall lifecycle module is unavailable; Gateway continues")
        return None
    try:
        spec = importlib.util.spec_from_file_location("hermes_companion_plugin_lifecycle", module_path)
        if spec is None or spec.loader is None:
            return None
        module = importlib.util.module_from_spec(spec)
        # Dataclasses and postponed annotations resolve through sys.modules
        # while the external lifecycle module is executing.
        sys.modules[spec.name] = module
        spec.loader.exec_module(module)
        return module
    except Exception as exc:  # pragma: no cover - exercised by deployment failures
        log.warning("Hermes Companion Hall plugin load failed (%s); Gateway continues", type(exc).__name__)
        return None


def register(ctx: Any) -> None:
    """Start one Hall child only inside the actual Hermes Gateway process."""
    global _SUPERVISOR
    if str(os.environ.get("_HERMES_GATEWAY") or "") != "1":
        log.warning(
            "Hermes Companion Hall plugin loaded outside Gateway; "
            "compatibility=limited reason=gateway_process_marker_missing"
        )
        return
    if _SUPERVISOR is not None:
        return
    runtime = _load_runtime()
    if runtime is None:
        return
    try:
        config = runtime.CompanionLifecycleConfig.from_env()
        if config is None:
            log.warning("Hermes Companion Hall plugin is unconfigured; Gateway continues")
            return
        _SUPERVISOR = runtime.GatewayCompanionSupervisor(config)
        result = _SUPERVISOR.start()
        log.info(
            "Hermes Companion Hall lifecycle state=%s compatibility=%s",
            result.get("state"), result.get("compatibility_mode"),
        )
        on_unload = getattr(ctx, "on_unload", None)
        if callable(on_unload):
            # PluginManager invokes this callback on disable, force discovery,
            # and rollback.  Gateway process exit remains covered by the
            # supervisor's own atexit/Job Object fallback.
            on_unload(lambda: _stop_supervisor(reason="plugin_unload"))
        else:
            log.warning(
                "Hermes Companion Hall plugin compatibility=degraded "
                "reason=plugin_unload_hook_unavailable"
            )
        install_atexit = getattr(runtime, "install_atexit_shutdown", None)
        if callable(install_atexit):
            install_atexit(_SUPERVISOR)
        else:
            log.warning(
                "Hermes Companion Hall plugin compatibility=degraded "
                "reason=atexit_shutdown_hook_unavailable"
            )
    except Exception as exc:  # defensive boundary: plugin must not break Gateway
        _stop_supervisor(reason="plugin_start_failed")
        _SUPERVISOR = None
        log.warning("Hermes Companion Hall plugin start failed (%s); Gateway continues", type(exc).__name__)
