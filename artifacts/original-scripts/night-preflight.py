"""Night preflight: check the five break classes that actually cost us nights.

Everything here failed at least once in the last two weeks:

1. a workflow stage names a role that is not in ``config/research-agent-roles.yaml``
   (11-10: 56 builder-errors, stage never dispatched);
2. tomorrow's night plan targets a stage that is not dispatchable
   (11-10: plan rejected 7× -> whole plan dropped, GPU idle);
3. a config.yaml no longer parses strictly (11-10: transient half-written file
   made oneshot units exit 2);
4. the paid pool has no healthy model left (11-03: every model 429/quota);
5. the gateway or the cron ticker is dead, or the D: disk is nearly full
   (11-04: 18.7 h outage; 11-09: 60 GB left).

Read-only: writes ``research/_state/night-preflight.json`` and appends one line
to AGENDA.md. Exit code 0 when clean, 1 when a check fails.
"""

from __future__ import annotations

import json
import os
import socket
import statistics
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))
import paths as P  # noqa: E402
import pipeline_heartbeat as _hb  # noqa: E402

HERMES_DATA = Path(os.environ.get("HERMES_DATA", P.HERMES_DATA))
RESEARCH = HERMES_DATA / "research"
STATE = RESEARCH / "_state"
AGENDA = STATE / "AGENDA.md"
OUT = STATE / "night-preflight.json"
HEALTH = HERMES_DATA / "services" / "or-rotator" / "health.json"
ROLES = HERMES_DATA / "config" / "research-agent-roles.yaml"
MIN_PAID_ALIVE = 2
MIN_FREE_GB = 20.0


def _yaml():
    import yaml  # noqa: PLC0415
    return yaml


def check_roles() -> dict[str, Any]:
    try:
        roles = set((_yaml().safe_load(ROLES.read_text(encoding="utf-8")) or {}).get("roles") or {})
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "detail": f"roles file unreadable: {type(exc).__name__}"}
    bad: list[str] = []
    for wf_path in sorted(RESEARCH.glob("*/workflow.json")):
        try:
            wf = json.loads(wf_path.read_text(encoding="utf-8-sig"))
        except Exception:  # noqa: BLE001
            continue
        for stage in wf.get("stages") or []:
            if not isinstance(stage, dict) or stage.get("status") in {"done", "superseded"}:
                continue
            role = str(stage.get("role") or "").strip()
            if role and role not in roles:
                bad.append(f"{wf_path.parent.name[:28]}/{stage.get('id')}:{role}")
    return {"ok": not bad, "detail": bad[:8], "unknown_roles": len(bad)}


def _target_plan_day(now: Any = None) -> str:
    """Datum the upcoming shift will read (2026-11-13 fix).

    The 21:00 standup writes ``night-plan-<tomorrow>.json``; the dispatcher only
    adopts it after midnight.  Preflight therefore has to look at *tomorrow*
    when it runs in the evening, not at the newest file lying around — on
    2026-11-13 the standup was interrupted by a gateway kill and preflight
    still reported plan/supply ok because yesterday's plan was the newest.
    """
    import datetime as _dt
    stamp = now or _dt.datetime.now()
    day = stamp.date()
    if stamp.hour >= 12:
        day += _dt.timedelta(days=1)
    return day.isoformat()


def _target_plan_path() -> tuple[Path, str]:
    day = _target_plan_day()
    return STATE / f"night-plan-{day}.json", day


def _plan_paths() -> list[Path]:
    import re as _re
    out = []
    for path in STATE.glob("night-plan-*.json"):
        if _re.fullmatch(r"night-plan-\d{4}-\d{2}-\d{2}\.json", path.name):
            out.append(path)
    return sorted(out)[-1:]


def check_plan() -> dict[str, Any]:
    path, day = _target_plan_path()
    if not path.is_file():
        return {"ok": False, "plan_day": day,
                "detail": [f"缺 night-plan-{day}.json：21:00 站会没产出，今晚只能回退 workflow 选单"]}
    try:
        plan = json.loads(path.read_text(encoding="utf-8-sig"))
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "plan_day": day, "detail": f"{path.name}: {type(exc).__name__}"}
    problems: list[str] = []
    warnings: list[str] = []
    items = [i for i in (plan.get("items") or []) if isinstance(i, dict)]
    deferred = {(str(d.get("project") or "").strip(),
                 str(d.get("target_stage") or d.get("stage") or "").strip())
                for d in (plan.get("deferred") or []) if isinstance(d, dict) and d.get("project")}
    for item in items:
        if str(item.get("status") or "").lower() in {"done", "deferred", "superseded", "failed", "blocked", "monitoring", "cancelled"}:
            continue
        project = str(item.get("project") or "").strip()
        stage = str(item.get("target_stage") or item.get("stage") or "").strip()
        if (project, stage) in deferred or (project, "") in deferred:
            problems.append(f"{project}/{stage}: items/deferred conflict; put conditions in done_when")
        pdir = RESEARCH / project
        wf_path = pdir / "workflow.json"
        if not wf_path.is_file():
            problems.append(f"{project[:26]}/{stage}: no workflow.json")
            continue
        wf = json.loads(wf_path.read_text(encoding="utf-8-sig"))
        stages = {str(s.get("id")): s for s in wf.get("stages") or [] if isinstance(s, dict)}
        if stage in {"continuation", "wrap", "portfolio"}:
            # pseudo-stages the dispatcher synthesises itself, not workflow ids
            continue
        row = stages.get(stage)
        if row is None:
            problems.append(f"{project[:26]}/{stage}: stage missing from workflow")
            continue
        status = str(row.get("status") or "")
        if status not in {"ready", "pending", "running"}:
            # 2026-11-17 站会：以前只记 warning，结果 11-16/11-17 各 2 次 plan-stale
            # （00:35 全项未编译、02:34 打包未就绪）。计划里点一个不可派的阶段，
            # 整份计划的顺序与 cap 都会作废，所以这里升级成 problems：写不进计划，
            # 比半夜被拒掉强。
            problems.append(f"{project[:26]}/{stage}: status={status} not dispatchable "
                            f"(plan would go stale)")
        adm = pdir / "admission.json"
        eligible = False
        if adm.is_file():
            try:
                blob = json.loads(adm.read_text(encoding="utf-8-sig"))
                eligible = bool(blob.get("eligible")) or str(blob.get("decision")) == "admitted"
            except Exception:  # noqa: BLE001
                eligible = False
        if not eligible:
            kind = str(row.get("kind") or "")
            if kind == "literature_scan":
                warnings.append(f"{project[:26]}/{stage}: screening stage — admission is its own output")
            elif kind == "packaging":
                # 2026-11-15 站会：打包不跑科学、只固化证据；screening-negative 的
                # admission 永远 ineligible，旧口径会让这些课题的交付债永远清不掉。
                warnings.append(f"{project[:26]}/{stage}: packaging stage — admission gate waived")
            else:
                problems.append(f"{project[:26]}/{stage}: admission missing/not eligible")
    return {"ok": not problems, "plan": path.name, "detail": problems[:8],
            "warnings": warnings[:8], "checked_items": len(items), "problems": len(problems)}


def _supply_project_admitted(project_dir: Path) -> bool:
    import importlib
    return importlib.import_module("research-topic-admission").load_admission(project_dir).get("eligible") is True


def check_supply() -> dict[str, Any]:
    """今晚有没有"料"：计划总时长下限 + 实验条数下限（2026-11-12 用户要求）。

    站会只写 2 项 60 分钟、或全是打包/设计，就会在 21:35 直接判失败——不再靠
    Lead 事后手工补排。
    """
    paths = _plan_paths()
    path, day = _target_plan_path()
    if not path.is_file():
        return {"ok": False, "plan_day": day,
                "detail": [f"缺 night-plan-{day}.json：没有可排的料（站会未产出）"]}
    try:
        plan = json.loads(path.read_text(encoding="utf-8-sig"))
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "plan_day": day, "detail": f"{path.name}: {type(exc).__name__}"}
    items = [i for i in (plan.get("items") or []) if isinstance(i, dict)]
    live = [i for i in items
            if str(i.get("status") or "").lower() not in
            {"done", "deferred", "superseded", "failed", "blocked", "monitoring"}]
    cap_minutes = 0
    experiments = 0
    import importlib
    workflow = importlib.import_module("research-workflow")
    deferred = {(str(d.get("project") or ""), str(d.get("target_stage") or d.get("stage") or ""))
                for d in (plan.get("deferred") or []) if isinstance(d, dict)}
    seen: set[tuple[str, str]] = set()
    blocked: list[str] = []
    for item in live:
        project = str(item.get("project") or "")
        stage = str(item.get("target_stage") or item.get("stage") or "")
        key = (project, stage)
        if key in seen or key in deferred or (project, "") in deferred:
            continue
        if not project or project in {".", ".."} or Path(project).name != project:
            continue
        project_dir = RESEARCH / project
        try:
            wf = workflow.load_workflow(project_dir)
            row = next((s for s in workflow.ready_stages(wf) if s.get("id") == stage), None)
            cap = int(item.get("cap_minutes") or 0)
            if row is None or cap <= 0 or not _supply_project_admitted(project_dir):
                blocked.append(f"{project}/{stage}")
                continue
        except (OSError, ValueError, TypeError):
            blocked.append(f"{project}/{stage}")
            continue
        seen.add(key)
        cap_minutes += cap
        if row.get("kind") in {"experiment", "parallel_experiment", "experiment_execution"}:
            experiments += 1
    floor_minutes = max(300, int(os.environ.get("NIGHT_SUPPLY_MIN_MINUTES", "300")))
    floor_experiments = int(os.environ.get("NIGHT_SUPPLY_MIN_EXPERIMENTS", "2"))
    detail: list[str] = []
    if cap_minutes < floor_minutes:
        detail.append(f"plan capacity {cap_minutes}min < {floor_minutes}min floor")
    if experiments < floor_experiments:
        detail.append(f"experiment items {experiments} < {floor_experiments} floor "
                      f"(packaging/design don't produce numbers)")
    return {"ok": not detail, "cap_minutes": cap_minutes, "experiments": experiments,
            "items": len(seen), "excluded_items": blocked[:8], "detail": detail}


def check_configs() -> dict[str, Any]:
    yaml = _yaml()
    bad: list[str] = []
    paths = [HERMES_DATA / "config.yaml"] + sorted((HERMES_DATA / "profiles").glob("*/config.yaml"))
    for path in paths:
        if not path.is_file():
            continue
        try:
            yaml.safe_load(path.read_text(encoding="utf-8-sig"))
        except Exception as exc:  # noqa: BLE001
            bad.append(f"{path.relative_to(HERMES_DATA)}: {type(exc).__name__}")
    return {"ok": not bad, "detail": bad[:6], "checked": len(paths)}


def check_pool() -> dict[str, Any]:
    try:
        health = json.loads(HEALTH.read_text(encoding="utf-8"))
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "detail": f"health.json unreadable: {type(exc).__name__}"}
    # only models still registered in the pool count: health.json keeps stale rows
    # after a provider is removed (e.g. xiaomi-mimo on 2026-11-10).
    try:
        reg = json.loads((HERMES_DATA / "services" / "or-rotator" / "registry.json")
                         .read_text(encoding="utf-8"))
        registered = {str(k) for k in (reg.get("models") or {})}
    except Exception:  # noqa: BLE001
        registered = set()
    now = time.time()
    alive: list[str] = []
    for name, row in (health.get("models") or {}).items():
        if not isinstance(row, dict):
            continue
        if name.startswith("openrouter/"):
            continue  # free pool, not the paid chain
        if registered and name not in registered:
            continue
        status = row.get("last_status")
        cooldown = float(row.get("cooldown_until") or 0)
        if status == 200 and cooldown <= now:
            alive.append(name)
    alive.sort()
    return {"ok": len(alive) >= MIN_PAID_ALIVE, "alive": alive[:12], "count": len(alive)}


def check_runtime() -> dict[str, Any]:
    problems: list[str] = []
    state_file = HERMES_DATA / "gateway_state.json"
    try:
        state = json.loads(state_file.read_text(encoding="utf-8"))
        if str(state.get("gateway_state")) not in {"running", "starting", "degraded"}:
            problems.append(f"gateway_state={state.get('gateway_state')}")
    except Exception:  # noqa: BLE001
        problems.append("gateway_state.json unreadable")
    try:
        sock = socket.create_connection(("127.0.0.1", 18642), timeout=3)
        sock.close()
    except OSError:
        problems.append("port 18642 not listening")
    try:
        raw = (HERMES_DATA / "cron" / "ticker_heartbeat").read_text(encoding="utf-8").split()
        age = time.time() - float(raw[0])
        if age > 180:
            problems.append(f"ticker heartbeat {age:.0f}s old")
    except Exception:  # noqa: BLE001
        problems.append("ticker heartbeat unreadable")
    try:
        import shutil  # noqa: PLC0415
        free_gb = shutil.disk_usage(str(HERMES_DATA)).free / (1024 ** 3)
        if free_gb < MIN_FREE_GB:
            problems.append(f"free {free_gb:.1f} GB < {MIN_FREE_GB:.0f} GB")
    except Exception:  # noqa: BLE001
        free_gb = -1.0
    return {"ok": not problems, "detail": problems, "d_free_gb": round(free_gb, 1)}


def check_contracts() -> dict[str, Any]:
    """Run offline static contract checks via scripts/contract-lint.py."""
    try:
        import importlib.util  # noqa: PLC0415
        spec = importlib.util.spec_from_file_location("contract_lint", HERE / "contract-lint.py")
        if spec is None or spec.loader is None:
            return {"ok": False, "detail": ["contract-lint.py missing"]}
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        rep = mod.run_lint(HERMES_DATA)
        errs = [f"{f['code']}:{f['target']}" for f in rep.get("findings", []) if f.get("severity") == "error"]
        warns = [f"{f['code']}:{f['target']}" for f in rep.get("findings", []) if f.get("severity") == "warning"]
        return {"ok": bool(rep.get("ok")), "errors": len(errs), "warnings": len(warns),
                "detail": errs[:8], "warning_sample": warns[:6]}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "detail": [f"contract-lint failed: {type(exc).__name__}: {exc}"]}


def check_controls() -> dict[str, Any]:
    """陈旧全局暂停守卫：非用户来源且超 TTL 的 paused=true 自动解除。

    2026-11-13 实证：00:34 置 paused=true 后无人恢复，管线死 15.7h。
    守卫本体在 scripts/research-pause-guard.py，这里只调用并把它作为 7 号检查。
    """
    try:
        import importlib.util  # noqa: PLC0415
        spec = importlib.util.spec_from_file_location(
            "research_pause_guard", HERMES_DATA / "scripts" / "research-pause-guard.py")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)  # type: ignore[union-attr]
        res = mod.check(ttl_hours=6.0, apply=True)
        return {"ok": True, "detail": res}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "detail": [f"pause-guard failed: {exc}"]}


def check_main_authorization() -> dict[str, Any]:
    """Report the main dispatcher's current gate, without modifying permissions."""
    try:
        import importlib
        dispatcher = importlib.import_module("night-production")
        allowed, gate = dispatcher._gate_authorization()
    except (ImportError, OSError, TypeError, ValueError) as exc:
        return {"ok": False, "detail": f"authorization check failed: {type(exc).__name__}"}
    ready = allowed and gate.get("gate") == "authorized"
    expired = gate.get("expired") is True
    if gate.get("gate") == "forced-pilot":
        detail = "supervised local-only override is not unattended authorization"
    elif ready:
        detail = "main lane authorized at preflight; dispatcher rechecks at launch"
    else:
        detail = "main lane authorization expired" if expired else "main lane not authorized"
    return {"ok": ready, "expired": expired, "detail": detail}


def main() -> int:
    started = datetime.now().astimezone()
    result: dict[str, Any] = {
        "schema": "night-preflight/v1",
        "at": started.isoformat(timespec="seconds"),
        "checks": {
            "roles": check_roles(),
            "plan": check_plan(),
            "supply": check_supply(),
            "main_authorization": check_main_authorization(),
            "configs": check_configs(),
            "pool": check_pool(),
            "runtime": check_runtime(),
            "controls": check_controls(),
            "contracts": check_contracts(),
        },
    }
    result["ok"] = all(bool(c.get("ok")) for c in result["checks"].values())
    failures = [name for name, c in result["checks"].items() if not c.get("ok")]
    result["failures"] = failures
    STATE.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".night-preflight-", suffix=".tmp", dir=str(STATE))
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(json.dumps(result, ensure_ascii=False, indent=2) + "\n")
        os.replace(tmp, OUT)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)
    _hb.record("preflight", ok=bool(result["ok"]),
               detail=("ok" if result["ok"] else "failed=" + ",".join(failures)),
               state_dir=STATE)
    line = f"- {started.strftime('%Y-%m-%d %H:%M')} 夜班体检："
    if result["ok"]:
        line += f"{len(result['checks'])}/{len(result['checks'])} 通过（" + "/".join(result["checks"]) + "）"
    else:
        line += "失败 " + ",".join(failures) + "；" + json.dumps(
            {k: result["checks"][k].get("detail") for k in failures}, ensure_ascii=False)[:600]
    try:
        with AGENDA.open("a", encoding="utf-8") as fh:
            fh.write("\n" + line + "\n")
    except OSError:
        pass
    print(line)
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())