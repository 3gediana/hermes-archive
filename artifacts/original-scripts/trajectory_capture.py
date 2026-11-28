"""trajectory_capture.py — switch on Hermes' native trajectory saving for
background (oneshot) agent runs, routed into a per-run file under
state/trajectories/.

Why this exists: the session store only keeps foreground conversations. Cron
spawned oneshot agents (explore-nightly and friends) drive a full tool-calling
conversation and then die with it — the self-evolution loop only ever saw tool
names (no attribution, no outcome) and the agent's own brief, never what the
agent actually did step by step. Hermes already ships the machinery
(AIAgent(save_trajectories=True) -> agent.trajectory.save_trajectory, ShareGPT
JSONL); this module turns it on for the oneshot entry point and redirects the
output to a per-run, per-profile file.

Installed by hermes-oneshot-file.py before oneshot.run_oneshot() drives the
agent (both the plain and --reasoning paths). The reasoning path subclasses
run_agent.AIAgent afterwards, so install() must run first — its subclass then
inherits the capture behavior.

Fail-open by contract: every failure path returns silently. Trajectory capture
must NEVER break a production run — if anything here fails, the run proceeds
uncaptured exactly as before.
"""
from __future__ import annotations

import os
import re
import uuid
from datetime import datetime

_INSTALLED = False

# Known token shapes first (whole-token redaction) ...
_TOKEN_RE = re.compile(
    r"\b(?:sk-or-[A-Za-z0-9_\-]{12,}|sk-[A-Za-z0-9]{20,}|ghp_[A-Za-z0-9]{20,}|"
    r"github_pat_[A-Za-z0-9_]{20,}|xox[baprs]-[A-Za-z0-9\-]{10,}|AIza[A-Za-z0-9_\-]{20,})\b"
)
# ... then key=value / key: value shapes (keep the key name, drop the value).
_KV_RE = re.compile(
    r"(?i)\b(api[_\-]?key|access[_\-]?token|refresh[_\-]?token|password|passwd|secret|"
    r"authorization|bearer|credential)\b\s*[:=]\s*[^\s,;\"']{6,}"
)


def _scrub(text: str) -> str:
    """Best-effort secret scrub for trajectory payloads (tool results can echo
    credentials the agent happened to read). Cheap regex, never raises."""
    if not isinstance(text, str) or len(text) < 8:
        return text
    try:
        text = _TOKEN_RE.sub("[REDACTED]", text)
        text = _KV_RE.sub(lambda m: f"{m.group(1)}=[REDACTED]", text)
    except Exception:
        return text
    return text


def current_run_id() -> str:
    return os.environ.get("HERMES_RUN_ID") or ""


def install() -> str | None:
    """Enable per-run trajectory capture for this process. Returns the run id
    on success, None when capture could not be installed (fail-open)."""
    global _INSTALLED
    if _INSTALLED:
        return current_run_id() or None
    _INSTALLED = True

    # --- run identity: hooks (capability-usage-probe) inherit this env, so a
    # tool call can be attributed to the exact run that made it.
    run_id = os.environ.get("HERMES_RUN_ID") or (
        f"run-{datetime.now().strftime('%Y%m%d-%H%M%S')}-{os.getpid()}-{uuid.uuid4().hex[:6]}"
    )
    os.environ["HERMES_RUN_ID"] = run_id
    profile = (
        os.environ.get("HERMES_PROFILE")
        or os.path.basename(os.path.dirname(os.environ.get("HERMES_HOME", "")))
        or "default"
    )
    os.environ.setdefault("HERMES_PROFILE", profile)

    home = os.environ.get("HERMES_DATA") or os.environ.get("INTEGRATION_HOME") or r"<DATA_ROOT>"
    out_dir = os.path.join(home, "state", "trajectories")
    out_path = os.path.join(out_dir, f"{profile}-{run_id}.jsonl")
    os.environ["HERMES_TRAJECTORY_FILE"] = out_path
    try:
        os.makedirs(out_dir, exist_ok=True)
    except OSError:
        return None

    # --- 1) route the module-level trajectory writer to our per-run file.
    # agent.session_persistence binds the name at import time
    # (`from agent.trajectory import save_trajectory as _save_trajectory_to_file`),
    # so the patch must replace the attribute on session_persistence itself.
    try:
        import agent.session_persistence as sp

        _orig_save = sp._save_trajectory_to_file

        def _routed_save(trajectory, model, completed, filename=None):
            target = filename or os.environ.get("HERMES_TRAJECTORY_FILE")
            payload = trajectory
            try:
                payload = [
                    {"from": t.get("from"), "value": _scrub(str(t.get("value") or ""))}
                    for t in trajectory if isinstance(t, dict)
                ]
            except Exception:
                payload = trajectory  # scrub is best-effort; never lose the run
            return _orig_save(payload, model, completed, target)

        sp._save_trajectory_to_file = _routed_save
    except Exception:
        return None

    # --- 2) force save_trajectories on the agent class the oneshot imports.
    # oneshot._run_agent does `from run_agent import AIAgent` at call time, so
    # replacing the attribute here is picked up by the run.
    try:
        import run_agent

        base = run_agent.AIAgent

        class TrajectoryCaptureAgent(base):
            def __init__(self, *a, **kw):
                kw["save_trajectories"] = True
                super().__init__(*a, **kw)

        TrajectoryCaptureAgent.__name__ = "AIAgent"
        TrajectoryCaptureAgent.__qualname__ = "AIAgent"
        run_agent.AIAgent = TrajectoryCaptureAgent
    except Exception:
        return None

    return run_id
