"""Shared provider/model routing for Hermes background jobs.

The provider registry is the single source of truth for background roles.  A
role may have an explicit entry in ``role_routes``; otherwise it inherits
``backend_route``.  This keeps old deployments compatible while making model
switches independent from the frontend default route.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Iterable
from urllib.parse import urlencode
from urllib.request import urlopen

import paths as P


CONTROL_PATH = (Path(os.environ["PROVIDER_CONTROL"]) if os.environ.get("PROVIDER_CONTROL")
                else Path(P.HERMES_DATA) / "config" / "provider-sync.yaml")

# These roles carry durable tool-execution responsibility. Their concrete model
# is resolved from the live pool at dispatch time, never from a stale registry pin.
# 2026-10-23: research 夜探的首发 attempt 以 task_class="bounded" 解析（免费池
# 优先，paid 证据路由兜底）；自修补/夜间生产等判断重责任保持 open_semantic。
SUSTAINED_EXECUTION_ROLES = frozenset({
    "explore-research", "night-production", "research-selfheal",
})


def _load_yaml(text: str) -> Any:
    try:
        import yaml
        return yaml.safe_load(text)
    except ModuleNotFoundError:
        code = "import json,sys,yaml; print(json.dumps(yaml.safe_load(sys.stdin.read()), ensure_ascii=False))"
        result = subprocess.run(
            [sys.executable, "-c", code], input=text, capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=30,
        )
        if result.returncode != 0:
            raise RuntimeError(f"YAML parser unavailable: {(result.stderr or result.stdout)[:300]}")
        return json.loads(result.stdout)


def load_control(path: Path | None = None) -> dict[str, Any]:
    target = path or CONTROL_PATH
    value = _load_yaml(target.read_text(encoding="utf-8-sig")) or {}
    if not isinstance(value, dict):
        raise ValueError(f"{target}: registry root must be a mapping")
    return value


def _primary_route() -> tuple[str, str]:
    """Read the active primary route so execution never hardcodes a provider/model."""
    home = Path(os.environ.get("HERMES_HOME") or P.HERMES_DATA)
    try:
        config = _load_yaml((home / "config.yaml").read_text(encoding="utf-8")) or {}
        model = config.get("model") if isinstance(config.get("model"), dict) else {}
        return str(model.get("provider") or "").strip().lower(), str(
            model.get("default") or model.get("model") or "").strip().lower()
    except Exception:
        return "", ""


def _candidate_usage(model_id: str, recent_usage: dict[str, int]) -> int:
    """Match a catalog id against usage-ledger keys (full id or bare tail)."""
    mid = model_id.strip().lower()
    if mid in recent_usage:
        return int(recent_usage[mid])
    tail = mid.split("/")[-1]
    for key, count in recent_usage.items():
        if key.split("/")[-1] == tail:
            return int(count)
    return 0


def _collect_recent_usage(db_paths: Iterable[Path | str] | None = None, *,
                          window_days: float | None = None,
                          now: float | None = None) -> dict[str, int]:
    """Model usage evidence from session ledgers: what the user actually ran.

    只统计前台/交互来源（telegram/local/cli/subagent/...）；定时任务链路
    （source=cron / kanban worker / cron 脚本 spawn 的 oneshot）和系统辅助
    任务（title_generation/vision/compression 等 task 非空）不算“常用”。
    """
    import sqlite3

    if db_paths is None:
        homes = [Path(P.HERMES_DATA) / "state.db"]
        profiles_dir = Path(P.HERMES_DATA) / "profiles"
        try:
            if profiles_dir.is_dir():
                for profile_dir in profiles_dir.iterdir():
                    db = profile_dir / "state.db"
                    if db.is_file():
                        homes.append(db)
        except OSError:
            pass
        db_paths = homes
    if window_days is None:
        try:
            window_days = float(os.environ.get("RECENT_MODEL_WINDOW_DAYS", "7"))
        except ValueError:
            window_days = 7.0
    if now is None:
        now = time.time()
    cutoff = now - max(0.0, window_days) * 86400
    raw_excluded = os.environ.get("RECENT_MODEL_EXCLUDE_SOURCES", "cron,kanban,oneshot")
    excluded_sources = {s.strip().lower() for s in raw_excluded.split(",") if s.strip()}
    usage: dict[str, int] = {}
    for db_path in db_paths:
        try:
            conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
        except Exception:
            continue
        try:
            if excluded_sources:
                placeholders = ",".join("?" for _ in excluded_sources)
                rows = conn.execute(
                    f"SELECT su.model, COUNT(*) FROM session_model_usage su "
                    f"LEFT JOIN sessions s ON s.id = su.session_id "
                    f"WHERE su.last_seen >= ? AND (su.task IS NULL OR su.task = '') "
                    f"AND (s.source IS NULL OR LOWER(s.source) NOT IN ({placeholders})) "
                    f"GROUP BY su.model",
                    (cutoff, *excluded_sources),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT su.model, COUNT(*) FROM session_model_usage su "
                    "LEFT JOIN sessions s ON s.id = su.session_id "
                    "WHERE su.last_seen >= ? AND (su.task IS NULL OR su.task = '') "
                    "GROUP BY su.model",
                    (cutoff,),
                ).fetchall()
            usage.update({str(m).strip().lower(): int(c) for m, c in rows
                          if m is not None and str(m).strip()})
        except Exception:
            continue
        finally:
            try:
                conn.close()
            except Exception:
                pass
    return usage


def select_execution_candidate(
    models: list[dict[str, Any]], *, exclude_models: Iterable[str] = (),
    recent_usage: dict[str, int] | None = None,
) -> dict[str, Any] | None:
    """Select a currently verified paid tool-capable model distinct from the primary.

    ``recent_usage`` provides the user's own recent-usage evidence (from
    ``_collect_recent_usage``): when given, only models the user actually ran
    in the window qualify, ranked by real usage count first, route_score second.
    Evidence set empty -> None (fail-closed, no fallback to unproven models).
    """
    primary_provider, primary_model = _primary_route()
    primary_ids = {primary_model} if primary_model else set()
    if primary_provider and primary_model:
        primary_ids.add(f"{primary_provider}/{primary_model}".lower())
    # primary 排除只针对 GPT 类协调路线（不让 GPT 自己执行）；primary 已是
    # 非 GPT 时它本身就是用户常用证据的一部分，保留参选资格。
    primary_is_gpt = ("gpt" in primary_model.lower() or "gpt" in primary_provider.lower()
                      or primary_provider.lower() == "openai")
    excluded = {str(model).strip().lower() for model in exclude_models if str(model).strip()}
    ranked = []
    for item in models:
        if not isinstance(item, dict):
            continue
        model_id = str(item.get("id") or "").strip()
        provider = str(item.get("provider") or "").strip().lower()
        capabilities = item.get("capabilities") or {}
        health = item.get("health") or {}
        if not model_id or not provider or model_id == "free-model":
            continue
        identity = f"{provider}/{model_id}".lower()
        if ("gpt" in identity or "openai" in provider):
            continue
        if primary_is_gpt and (model_id.lower() in primary_ids or identity in primary_ids):
            continue
        if identity in excluded or model_id.lower() in excluded:
            continue
        # 2026-10-25 用户拍板：智谱 pro 型号贵，付费执行一律不自动选；
        # 智谱家族只保留 flash 型号做兜底。手动 pin 不受影响。
        if "zhipu" in provider or "zhipu" in identity:
            if "flash" not in model_id.lower():
                continue
        if item.get("free") is True or item.get("auto_ready") is not True:
            continue
        if item.get("rotation_available") is not True:
            continue
        if capabilities.get("chat") is not True or capabilities.get("tools") is not True:
            continue
        if health.get("rotation_available") is False or health.get("delisted") is True:
            continue
        if int(health.get("cooldown_until") or 0) > __import__("time").time():
            continue
        score = float(item.get("route_score") or 0)
        if recent_usage is not None:
            usage = _candidate_usage(model_id, recent_usage)
            if usage <= 0:
                continue
            ranked.append((-usage, -score, model_id, item))
        else:
            ranked.append((0, -score, model_id, item))
    if not ranked:
        return None
    ranked.sort(key=lambda row: (row[0], row[1], row[2]))
    return dict(ranked[0][3])


def select_free_candidate(
    models: list[dict[str, Any]], *, exclude_models: Iterable[str] = (),
) -> dict[str, Any] | None:
    """Select a currently healthy free tool-capable model for BOUNDED tasks.

    2026-10-23 用户拍板：15730 免费池额度充足后，research 定时任务里边界清楚的
    部分（检索/扫描/读取/落盘）可以走免费池省付费配额。与 paid 执行选择的差别：
      - 不要求「他最近 7 天真实用过」——那条是 paid 模型的质量代理证据；免费池
        按池内健康度和 route_score 选，池子自己管额度与冷却；
      - 同样保留的底线：非 GPT、chat+tools 能力、auto_ready、rotation_available、
        不在冷却/已下架；「free-model」别名条目跳过（要落到具体模型才可排除失败项）。
    """
    excluded = {str(model).strip().lower() for model in exclude_models if str(model).strip()}
    ranked = []
    for item in models:
        if not isinstance(item, dict):
            continue
        model_id = str(item.get("id") or "").strip()
        provider = str(item.get("provider") or "").strip().lower()
        if not model_id or not provider or model_id == "free-model":
            continue
        identity = f"{provider}/{model_id}".lower()
        if "gpt" in identity or "openai" in provider:
            continue
        if identity in excluded or model_id.lower() in excluded:
            continue
        if item.get("free") is not True:
            continue
        if item.get("auto_ready") is not True or item.get("rotation_available") is not True:
            continue
        capabilities = item.get("capabilities") or {}
        health = item.get("health") or {}
        if capabilities.get("chat") is not True or capabilities.get("tools") is not True:
            continue
        if health.get("rotation_available") is False or health.get("delisted") is True:
            continue
        if int(health.get("cooldown_until") or 0) > time.time():
            continue
        ranked.append((-float(item.get("route_score") or 0), model_id, item))
    if not ranked:
        return None
    ranked.sort(key=lambda row: (row[0], row[1]))
    return dict(ranked[0][2])


def select_leaderboard_candidate(
    models: list[dict[str, Any]], order: Iterable[str], *,
    exclude_models: Iterable[str] = (),
) -> dict[str, Any] | None:
    """按 15730 付费池排行榜顺序选第一个「在实时 catalog 且合格」的模型。

    2026-10-25 用户拍板：夜班付费执行路由按榜单走，不把模型写死；榜单只提供
    顺序，资格门槛沿用 paid 执行底线（非 GPT、paid、chat+tools、auto_ready、
    rotation_available、不在冷却/下架）。只接受同时出现在实时 routing catalog
    的模型——榜单里已经不可用的名字不会把整班派死。
    """
    by_id: dict[str, dict[str, Any]] = {}
    for item in models:
        if not isinstance(item, dict):
            continue
        model_id = str(item.get("id") or "").strip()
        if model_id:
            by_id[model_id.lower()] = item
    excluded = {str(model).strip().lower() for model in exclude_models if str(model).strip()}
    for rank, model_id in enumerate(order or [], start=1):
        wanted = str(model_id or "").strip()
        item = by_id.get(wanted.lower())
        if item is None:
            continue
        provider = str(item.get("provider") or "").strip().lower()
        capabilities = item.get("capabilities") or {}
        health = item.get("health") or {}
        identity = f"{provider}/{wanted}".lower()
        if "gpt" in identity or "openai" in provider:
            continue
        if identity in excluded or wanted.lower() in excluded:
            continue
        # 2026-10-25 用户拍板：智谱 pro 型号贵，付费执行不自动选；智谱家族
        # 只放行 flash（"要用也是用 5.3flash"），非 flash 的 glm 直接跳过。
        if "zhipu" in provider or "zhipu" in identity:
            if "flash" not in wanted.lower():
                continue
        if item.get("free") is True or item.get("auto_ready") is not True:
            continue
        if item.get("rotation_available") is not True:
            continue
        if capabilities.get("chat") is not True or capabilities.get("tools") is not True:
            continue
        if health.get("rotation_available") is False or health.get("delisted") is True:
            continue
        if int(health.get("cooldown_until") or 0) > time.time():
            continue
        selected = dict(item)
        selected["_leaderboard_rank"] = rank
        return selected
    return None


def _reasoning_registry_path() -> Path:
    """GPT 推理候选池的数据源 = 中央 provider 注册表（CONTROL_PATH）。

    2026-10-24 两次修正（用户拍板）：①GPT 不在 15730 rotator 的池子里（实测
    catalog/全池均无 GPT 系），旧实现查 rotator 等于结构性查空；②候选池不绑死
    任何单一后端/运行时 config——就是中央注册表 provider-sync.yaml（本模块的
    CONTROL_PATH，single source of truth），注册了哪些 GPT 家族 provider 就用哪些，
    以后加新后端自动入池。REASONING_REGISTRY_CONFIG 可覆盖。
    """
    override = os.environ.get("REASONING_REGISTRY_CONFIG", "").strip()
    if override:
        return Path(override)
    return CONTROL_PATH


def _load_yaml_config(path: Path) -> dict[str, Any]:
    try:
        import yaml  # type: ignore
        value = yaml.safe_load(path.read_text(encoding="utf-8-sig"))
    except ModuleNotFoundError:
        from ruamel.yaml import YAML  # type: ignore
        value = YAML(typ="safe", pure=True).load(path.read_text(encoding="utf-8-sig"))
    return value if isinstance(value, dict) else {}


def select_reasoning_candidate(
    *, exclude_models: Iterable[str] = (),
    registry_path: Path | None = None,
) -> dict[str, Any] | None:
    """Select a GPT-family reasoning candidate from the provider registry.

    2026-10-24 修正版：候选来自 oneshot 实际使用的 config.yaml providers
    （research profile 注册了 aether/GPT 系），不是 15730 rotator 的 catalog。
    家族特征识别（provider id 含 aether/openai，或模型 id 含 gpt），注册表顺序
    + default_model 优先；注册表无健康数据可查，死活交给调用方的重试+fallback
    链。具体型号来自实时注册表，不写死。
    """
    excluded = {str(model).strip().lower() for model in exclude_models if str(model).strip()}
    registry = registry_path or _reasoning_registry_path()
    if not registry.is_file():
        return None
    config = _load_yaml_config(registry)
    providers = config.get("providers") or {}
    ranked: list[tuple[int, str, str]] = []  # (order, model_id, provider_key)
    for order, (provider_key, spec) in enumerate(providers.items()):
        if not isinstance(spec, dict):
            continue
        identity = str(provider_key).lower()
        if not ("aether" in identity or "openai" in identity):
            continue  # 只有 GPT 家族 provider 入池；池里其他 provider 的模型与他无关
        # 只取注册表 default_model：用户拍板（2026-10-24）GPT 默认跟注册表走
        # （现值 gpt-6.2-sol，出新模型他改注册表一行），**绝不自动落回该 provider
        # 的其他型号**（没点名的 GPT 型号不授权，贵的更不自动用）；本型号失败=
        # 整个 GPT 段失败，交给调用方的非 GPT fallback 链。
        default_model = str(spec.get("default_model") or "").strip()
        if not default_model or default_model.lower() in excluded:
            continue
        ranked.append((order, default_model, str(provider_key)))
    if not ranked:
        return None
    ranked.sort()
    return {"id": ranked[0][1], "provider": ranked[0][2], "registry": str(registry)}


def reasoning_route(*, exclude_models: Iterable[str] = ()) -> dict[str, str]:
    """GPT-first reasoning route（fail-closed：注册表里没有 GPT 家族候选就抛错，
    由调用方走自己的 fallback 链——通常是 open_semantic 非 GPT 证据路由）。"""
    candidate = select_reasoning_candidate(exclude_models=exclude_models)
    if candidate is None:
        raise RuntimeError(
            "no GPT-family candidate in the provider registry (reasoning route); "
            "caller should fall back to open_semantic")
    return {"provider": str(candidate["provider"]), "model": str(candidate["id"]),
            "registry": str(candidate.get("registry") or ""),
            "pool": "gpt-reasoning"}


def reasoning_route_args(*, exclude_models: Iterable[str] = ()) -> list[str]:
    route = reasoning_route(exclude_models=exclude_models)
    return ["--model", route["model"], "--provider", route["provider"]]


def _rotator_catalog(*, base_url: str | None = None, timeout: float = 10.0) -> list[dict[str, Any]]:
    base = (base_url or os.environ.get("INTEGRATION_ROTATOR_URL") or
            "http://127.0.0.1:15730").rstrip("/")
    query = urlencode({"catalog": "routing", "profile": "reliable", "requires": "tools",
                       "task": "research-execution", "limit": "100"})
    with urlopen(f"{base}/v1/route/preview?{query}", timeout=timeout) as response:
        payload = json.loads(response.read().decode("utf-8"))
    rows = payload.get("data") or []
    return rows if isinstance(rows, list) else []


def _rotator_catalog_for_discussion(*, base_url: str | None = None,
                                    timeout: float = 10.0) -> list[dict[str, Any]]:
    rows = _rotator_catalog(base_url=base_url, timeout=timeout)
    eligible = []
    for item in rows:
        if not isinstance(item, dict) or item.get("free") is True:
            continue
        if item.get("auto_ready") is not True or item.get("rotation_available") is not True:
            continue
        caps = item.get("capabilities") or {}
        health = item.get("health") or {}
        if caps.get("chat") is not True or health.get("delisted") is True:
            continue
        if int(health.get("cooldown_until") or 0) > time.time():
            continue
        if item.get("provider") == "model-resource-pool":
            continue
        eligible.append(item)
    return eligible


def _fetch_routing_catalog(*, base_url: str | None = None,
                           timeout: float = 10.0) -> list[dict[str, Any]]:
    base = (base_url or os.environ.get("INTEGRATION_ROTATOR_URL") or
            "http://127.0.0.1:15730").rstrip("/")
    query = urlencode({"catalog": "routing", "profile": "reliable", "requires": "tools",
                       "task": "research-execution", "limit": "100"})
    with urlopen(f"{base}/v1/route/preview?{query}", timeout=timeout) as response:
        payload = json.loads(response.read().decode("utf-8"))
    rows = payload.get("data") or []
    return rows if isinstance(rows, list) else []


def _fetch_paid_leaderboard(*, base_url: str | None = None,
                            timeout: float = 10.0) -> dict[str, Any]:
    """从 15730 取付费池排行榜（`/v1/paid-leaderboard`，服务内部维护顺序）。

    2026-10-25 用户拍板：付费模型的执行顺序不钉死某个型号，按这个榜单挑；
    拿不到榜单就返回空 dict，让调用方回退原有证据路由，绝不静默换池。
    """
    base = (base_url or os.environ.get("INTEGRATION_ROTATOR_URL") or
            "http://127.0.0.1:15730").rstrip("/")
    with urlopen(f"{base}/v1/paid-leaderboard", timeout=timeout) as response:
        payload = json.loads(response.read(2 * 1024 * 1024).decode("utf-8"))
    return payload if isinstance(payload, dict) else {}


def live_execution_route(*, base_url: str | None = None, timeout: float = 10.0,
                         exclude_models: Iterable[str] = (),
                         task_class: str = "open_semantic",
                         exclude_gpt: bool = False,
                         prefer_leaderboard: bool = False) -> dict[str, str]:
    """Resolve an execution route from the live pool; fail closed when no candidate exists.

    质量门槛（2026-10-22 用户拍板）：paid 执行候选只能来自他最近 7 天真实使用过的
    模型（前台/交互来源；cron/kanban/oneshot 定时链路与系统辅助任务不算），
    集合内按真实使用次数优先、route_score 次之。证据为空或交集为空一律
    fail-closed，不回退到未经验证的模型。

    task_class（2026-10-23 用户拍板，免费池额度充足后开放）：
      - "open_semantic"（默认）：上面的 paid 证据路由，原样不动——判断重的活
        （实验/核查/深读/自修补）不碰免费池；
      - "bounded"：边界清楚的定时任务（夜探首发）先走免费池——健康、有工具、
        非 GPT、按 route_score 选具体模型；免费池没有健康候选才回落 paid 证据
        路由。换池不换底线：两头都不接受不健康/不可用/GPT 的候选。

    exclude_gpt（2026-10-25 用户拍板）：连 paid 证据路由也排除 GPT 家族。
    笔记润色这类「观察状态写散文」的活不需要 GPT——让它抛错，调用方回落
    确定性基线，也比偷偷烧 GPT 好。

    prefer_leaderboard（2026-10-25 用户拍板）：paid 执行先按 15730 付费池
    排行榜挑（顺序=榜单排名，资格门槛与 paid 执行一致），不钉死某个型号；
    榜单不可用/无合格候选时才回退原来的「最近使用证据」路由。夜班所有
    workflow/continuation/design 单元用它。
    """
    rows = _fetch_routing_catalog(base_url=base_url, timeout=timeout)
    if task_class == "bounded":
        candidate = select_free_candidate(rows, exclude_models=exclude_models)
        if candidate is not None:
            return {"provider": "openrouter-rotator", "model": str(candidate["id"]),
                    "live_provider": str(candidate.get("provider") or ""),
                    "route_score": str(candidate.get("route_score") or "0"),
                    "pool": "free"}
    if task_class == "open_semantic" and prefer_leaderboard:
        try:
            board = _fetch_paid_leaderboard(base_url=base_url, timeout=timeout)
        except Exception:
            board = {}
        order = board.get("order") if isinstance(board, dict) else None
        if isinstance(order, list):
            candidate = select_leaderboard_candidate(
                rows, order, exclude_models=exclude_models)
            if candidate is not None:
                return {"provider": "openrouter-rotator",
                        "model": str(candidate["id"]),
                        "live_provider": str(candidate.get("provider") or ""),
                        "route_score": str(candidate.get("route_score") or "0"),
                        "leaderboard_rank": int(candidate.get("_leaderboard_rank") or 0),
                        "pool": "paid-leaderboard"}
    recent = _collect_recent_usage()
    if not recent:
        raise RuntimeError(
            "recent 7-day user-facing model usage ledger is empty — cannot verify "
            "execution model quality; blocked for manual recheck")
    # select_execution_candidate 内部本来就排除 GPT 家族（identity 含 gpt 或
    # provider 是 openai 直接 skip），所以 exclude_gpt 在这里只是显式声明意图。
    candidate = select_execution_candidate(rows, exclude_models=exclude_models,
                                           recent_usage=recent)
    if candidate is None:
        raise RuntimeError(
            "no eligible execution route among recently used models "
            "(paid + tools + healthy + non-GPT); blocked for manual recheck")
    return {"provider": "openrouter-rotator", "model": str(candidate["id"]),
            "live_provider": str(candidate.get("provider") or ""), "route_score": str(candidate.get("route_score") or "0")}


def _clean_route(value: Any) -> dict[str, str] | None:
    if not isinstance(value, dict):
        return None
    provider = str(value.get("provider") or "").strip()
    model = str(value.get("model") or "").strip()
    if not provider or not model:
        return None
    prefix = f"{provider}/"
    if model.startswith(prefix):
        model = model[len(prefix):]
    result = {"provider": provider, "model": model}
    reasoning = str(value.get("reasoning_effort") or "").strip().lower()
    if reasoning:
        valid = {"none", "minimal", "low", "medium", "high", "xhigh", "max", "ultra"}
        if reasoning not in valid:
            return None
        result["reasoning_effort"] = reasoning
    return result


def route_for(role: str, *, path: Path | None = None) -> dict[str, str]:
    """Return a validated route for a background role.

    Sustained research execution roles resolve from the live capability catalog;
    short-horizon coordinator roles continue using the provider registry.
    """
    if role in SUSTAINED_EXECUTION_ROLES:
        return live_execution_route()
    control = load_control(path)
    routes = control.get("role_routes") or {}
    route = _clean_route(routes.get(role) if isinstance(routes, dict) else None)
    route = route or _clean_route(control.get("backend_route"))
    if not route:
        raise ValueError(f"provider registry has no route for background role: {role}")
    providers = control.get("providers") or {}
    entry = providers.get(route["provider"]) if isinstance(providers, dict) else None
    if not isinstance(entry, dict):
        raise ValueError(f"background role {role} references unregistered provider {route['provider']}")
    models = entry.get("models") or {}
    if isinstance(models, dict) and models and route["model"] not in models:
        raise ValueError(f"background role {role} references unregistered model {route['provider']}/{route['model']}")
    return route


def all_role_routes(*, path: Path | None = None) -> dict[str, dict[str, str]]:
    """Return explicit role routes plus the effective legacy backend route."""
    control = load_control(path)
    result: dict[str, dict[str, str]] = {}
    routes = control.get("role_routes") or {}
    if isinstance(routes, dict):
        for role in routes:
            try:
                result[str(role)] = route_for(str(role), path=path)
            except ValueError:
                continue
    try:
        result.setdefault("backend", route_for("backend", path=path))
    except ValueError:
        pass
    return result


def route_args(role: str, *, path: Path | None = None) -> list[str]:
    route = route_for(role, path=path)
    args = ["--model", route["model"], "--provider", route["provider"]]
    if route.get("reasoning_effort"):
        args.extend(["--reasoning", route["reasoning_effort"]])
    return args


def _manual_execution_args(unit: dict) -> list[str] | None:
    """他手动指定的 model+provider 绝对优先；成对给出才直通，否则走自动选路。"""
    if not isinstance(unit, dict):
        return None
    model = str(unit.get("model") or "").strip()
    provider = str(unit.get("provider") or "").strip()
    if model and provider:
        return ["--model", model, "--provider", provider]
    return None


def execution_route_args(*, path: Path | None = None,
                         exclude_models: Iterable[str] = (),
                         task_class: str = "open_semantic",
                         exclude_gpt: bool = False,
                         prefer_leaderboard: bool = False) -> list[str]:
    """Return a live, responsibility-specific route for sustained tool execution.

    task_class="bounded" 时允许首发走免费池（2026-10-23 用户拍板，见
    live_execution_route 文档）；默认 open_semantic 保持 paid 证据路由。

    exclude_gpt=True（2026-10-25 用户拍板「笔记润色用不着 researcher 主模型，
    让免费模型更新」）：免费池和 paid 证据路由两头都排除 GPT 家族，一个候选
    都没有就抛错——绝不偷偷用 GPT 干不需要它的活。

    prefer_leaderboard=True（2026-10-25 用户拍板）：paid 执行先按 15730 付费池
    排行榜顺序挑，不钉死单一型号；夜班 unit 派发用它。
    """
    route = live_execution_route(exclude_models=exclude_models, task_class=task_class,
                                 exclude_gpt=exclude_gpt,
                                 prefer_leaderboard=prefer_leaderboard)
    return ["--model", route["model"], "--provider", route["provider"]]


def route_env_json(*, path: Path | None = None) -> str:
    return json.dumps(all_role_routes(path=path), ensure_ascii=False, separators=(",", ":"))
