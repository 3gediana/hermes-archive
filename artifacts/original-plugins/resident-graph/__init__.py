"""Resident knowledge graph query plugin — Hermes-native thin adapter over the federated graph.

The adapter exposes the graph query/write surface to Hermes without loading the
retired OpenClaw plugin. The standalone Node helpers reuse the graph admission
logic and are invoked as bounded subprocesses; the resident root and runtime
manifest are Hermes-owned under <DATA_ROOT>.

Permission model: the default readable set is ``shared:core`` + the legacy
shared user layer ``private:agent``. A caller may explicitly opt into one of
the frontend private namespaces (social/operator/docs) or a
``shared:project:<id>`` namespace. There is NO arbitrary SQL surface.
"""

from __future__ import annotations

import datetime as _dt
import json
import os
import re
import subprocess
import time

# Existing asset — the live federated graph (source of truth for the Hermes
# resident network). Reused as-is, never rewritten.
# 路径解析：env > HERMES_HOME 派生 > 默认（与 system-integration/paths.py 同语义）。
def _env(name: str, default: str = "") -> str:
    return os.environ.get(name, "").strip() or default


def _hermes_data_root() -> str:
    override = _env("INTEGRATION_HOME")
    if override:
        return override
    home = _env("HERMES_HOME")
    if home:  # profile 模式 <root>/profiles/<name> → <root>
        parts = home.replace("/", "\\").rstrip("\\").split("\\")
        if len(parts) >= 2 and parts[-2].lower() == "profiles":
            return "\\".join(parts[:-2])
        return home
    return r"<DATA_ROOT>"


GRAPH_DB = _env("INTEGRATION_GRAPH_DB",
                os.path.join(_hermes_data_root(), "resident-agents", "graph", "federated-graph.sqlite"))
GRAPH_QUERY_SCRIPT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "graph_query.js")
GRAPH_WRITE_SCRIPT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "graph_write.js")

# Semantic-index consumer (Hermes-side resident-profiles helper). graph_write.js
# enqueues nodes into graph_index_queue on every change; this adapter lets the
# Hermes Main / nightly maintenance agent drain it autonomously.
EMBEDDING_INDEX_SCRIPT = _env(
    "INTEGRATION_EMBEDDING_INDEX_SCRIPT",
    os.path.join(_hermes_data_root(), "plugins", "resident-profiles", "scripts", "graph-embedding-index.mjs"))

# Dual-track safety: graph_write.js defaults to the migration isolation copy
# (see graph_write.js header). Production writes happen ONLY when the operator
# explicitly sets GRAPH_WRITE_DB to the live federated graph path.
ISOLATION_WRITE_DB = os.path.join(_hermes_data_root(), "migration", "graph-write-test.sqlite")

# Profile -> federated graph agent_id mapping. Hermes profiles (default/main/
# social/docs/operator) map onto the resident-profiles frontend agent ids.
# "default" is the root profile, which carries the main coordinator allocation.
_PROFILE_TO_AGENT = {
    "default": "main",
    "main": "main",
    "social": "social",
    "docs": "docs",
    "operator": "operator",
    "research": "research",
}

# Read-only Joplin catalog cache; separate from Context Pack compilation.
_JOPLIN_INDEX_CACHE: tuple[str, float] = ("", 0.0)
_JOPLIN_INDEX_TTL_SECONDS = 60

# In-process Pack cache: agent_id -> (version, content, fetched_at). Packs are
# rebuilt nightly by the pack compiler; a TTL keeps per-turn injection cheap
# while propagating a new Pack within ~10 minutes of compilation.
_PACK_CACHE: dict = {}
_PACK_CACHE_TTL_SECONDS = 600
# Bound request-only context. The Pack and user model remain available through
# graph_query, but a normal turn must not carry the entire resident archive.
_PACK_INJECTION_MAX_CHARS = 9000
_USER_MODEL_INJECTION_MAX_CHARS = 9000
_TOTAL_INJECTION_MAX_CHARS = 21000


def _bound_injection_text(text: str, limit: int, label: str) -> str:
    """Keep complete headings/paragraphs within a request-only budget."""
    raw = str(text or "").strip()
    limit = max(0, int(limit))
    if len(raw) <= limit:
        return raw
    suffix = f"\n[{label}其余内容已省略；需要时用 graph_query 按任务查询。]"
    if len(suffix) >= limit:
        return suffix[:limit]
    body_limit = limit - len(suffix)
    # Packs are stored as one line with markdown headings; user-model blocks use
    # blank lines. Prefer complete sections over cutting through a rule.
    chunks = [part.strip() for part in re.split(r"(?=\s+##\s+)|\n\s*\n", raw) if part.strip()]
    kept = []
    used = 0
    for chunk in chunks:
        extra = len(chunk) + (2 if kept else 0)
        if used + extra > body_limit:
            break
        kept.append(chunk)
        used += extra
    body = "\n\n".join(kept).rstrip() if kept else raw[:body_limit].rstrip()
    return (body + suffix)[:limit]

# Live user-model projection is also cached so a turn (and tool-call
# continuations within a turn) doesn't re-spawn a node subprocess per LLM call.
# 60s TTL keeps cross-session freshness (a rule stated now is picked up within
# a minute) while collapsing the per-turn spawn storm into ~1 node run/minute.
_USER_MODEL_CACHE: dict = {}
_USER_MODEL_TTL_SECONDS = 60

# Low-resolution resident-network state. This is an observation-only overlay:
# it never carries session text, raw tool detail, or model catalogs into a turn.
_TOPOLOGY_CACHE: tuple[dict | None, float] = (None, 0.0)
_TOPOLOGY_TTL_SECONDS = 900
_TOPOLOGY_MAX_CHARS = 1800
_NETWORK_POLICY_CACHE: tuple[str, float, float] = ("", 0.0, 0.0)


def _network_policy() -> str:
    """Return the stable, low-volume network rules for all frontend residents."""
    global _NETWORK_POLICY_CACHE
    path = os.path.join(_hermes_data_root(), "config", "resident-network-policy.yaml")
    try:
        stamp = os.path.getmtime(path)
    except OSError:
        return ""
    now = time.monotonic()
    cached, fetched, cached_stamp = _NETWORK_POLICY_CACHE
    if cached and now - fetched < _TOPOLOGY_TTL_SECONDS and stamp == cached_stamp:
        return cached
    text = (
        "全局居民网络纪律（稳定规则）：\n"
        "- 拓扑只观察运行路径，不记录用户原话，不把后台批处理冒充用户兴趣。\n"
        "- 旧状态默认可能过期；引用项目/待办/决定前先核验日期和最新状态。\n"
        "- 任务先分级：有界任务可断点续跑；开放式语义任务失败就暂停，不把半成品说成完成。\n"
        "- 服务商/模型资源异常只改变可用路径，不自动改变研究方向；没有满足能力下限的路径就报告暂停。\n"
        "- 未请求的额外动作不进入长期记忆、不上板、不改变默认行为。"
    )
    _NETWORK_POLICY_CACHE = (text, now, stamp)
    return text


def _topology_state() -> str:
    """Read the short-lived topology overlay without blocking the turn."""
    global _TOPOLOGY_CACHE
    now = time.monotonic()

    def _valid(payload: dict) -> bool:
        valid_until = str(payload.get("valid_until") or "").strip()
        if not valid_until:
            # Older snapshots predate the top-level expiry. Use their observed
            # time with the same bounded TTL rather than treating them as fresh.
            observed = str(payload.get("observed_at") or "").strip()
            valid_until = observed
            ttl_minutes = 15
            try:
                ttl_minutes = float(os.environ.get("TOPOLOGY_TTL_MINUTES", "15"))
            except ValueError:
                pass
            try:
                point = _dt.datetime.fromisoformat(observed.replace("Z", "+00:00"))
                valid_until = (point + _dt.timedelta(minutes=ttl_minutes)).isoformat()
            except (TypeError, ValueError):
                return False
        try:
            point = _dt.datetime.fromisoformat(valid_until.replace("Z", "+00:00"))
            if point.tzinfo is None:
                point = point.replace(tzinfo=_dt.timezone.utc)
            return _dt.datetime.now(_dt.timezone.utc) <= point.astimezone(_dt.timezone.utc)
        except (TypeError, ValueError):
            return False
    cached, fetched = _TOPOLOGY_CACHE
    if cached is not None and now - fetched < _TOPOLOGY_TTL_SECONDS and _valid(cached):
        payload = cached
    else:
        path = os.path.join(_hermes_data_root(), "state", "topology.json")
        try:
            with open(path, encoding="utf-8") as handle:
                raw = json.load(handle)
            if not isinstance(raw, dict) or raw.get("schema") != "hermes-topology/v1":
                _TOPOLOGY_CACHE = (None, 0.0)
                return ""
            if not _valid(raw):
                _TOPOLOGY_CACHE = (None, 0.0)
                return ""
            payload = raw
            _TOPOLOGY_CACHE = (payload, now)
        except Exception:
            _TOPOLOGY_CACHE = (None, 0.0)
            return ""
    lanes = []
    for item in payload.get("focus_lanes") or []:
        if isinstance(item, dict) and item.get("lane"):
            lanes.append(str(item["lane"]))
        if len(lanes) >= 2:
            break
    warnings = [str(item) for item in (payload.get("warnings") or [])[:2] if item]
    mode = str(payload.get("mode") or "unknown")
    observed = str(payload.get("observed_at") or "unknown")
    lines = [f"网络：{mode}（{observed}）"]
    if lanes:
        lines.append("车道：" + "、".join(lanes))
    if warnings:
        lines.append("注意：" + "；".join(warnings))
    lines.append("运行路径观察，非用户兴趣；资源异常≠方向变化。")
    return _bound_injection_text("\n".join(lines), _TOPOLOGY_MAX_CHARS, "拓扑状态 ")

# Embedding provider config is resolved from Hermes' canonical runtime manifest
# (or an explicit isolated override), never from the retired migration file.
_RESIDENT_CONFIG_PATH = _env(
    "INTEGRATION_RESIDENT_CONFIG",
    os.path.join(_hermes_data_root(), "plugins", "resident-profiles", "hermes-resident-runtime.json"))
_EMBEDDING_CONFIG = None  # {"model", "base_url", "api_key"} | None


def _read_embedding_config():
    """Load agents.defaults.memorySearch.remote (apiKey/baseUrl) + model once."""
    try:
        with open(_RESIDENT_CONFIG_PATH, "r", encoding="utf-8") as handle:
            cfg = json.load(handle)
        memory_search = (cfg.get("agents") or {}).get("defaults", {}).get("memorySearch") or {}
        remote = memory_search.get("remote") or {}
        model = str(memory_search.get("model") or "").strip()
        base_url = str(remote.get("baseUrl") or "").strip().rstrip("/")
        api_key = str(remote.get("apiKey") or "").strip()
        if model and base_url and api_key:
            return {"model": model, "base_url": base_url, "api_key": api_key}
    except Exception:
        pass  # no config -> text-only degradation, never an error
    return None


_EMBEDDING_CONFIG = _read_embedding_config()

_SUBPROCESS_FLAGS = getattr(subprocess, "CREATE_NO_WINDOW", 0)
_TIMEOUT = 30


def _subprocess_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    """Give every resident helper the shared data-root path contract.

    Frontend turns run with ``HERMES_HOME`` set to ``profiles/<name>``.  That
    value is useful for Hermes profile isolation, but resident graph assets are
    shared under the data root.  Explicit integration variables keep child
    Node processes from silently resolving the graph relative to a profile.
    """
    data_root = _hermes_data_root()
    env = os.environ.copy()
    env["INTEGRATION_HOME"] = data_root
    env["INTEGRATION_RESIDENT_ROOT"] = _env(
        "INTEGRATION_RESIDENT_ROOT",
        os.path.join(data_root, "resident-agents"),
    )
    env["INTEGRATION_GRAPH_DB"] = GRAPH_DB
    env["INTEGRATION_RESIDENT_CONFIG"] = _RESIDENT_CONFIG_PATH
    if extra:
        env.update({str(key): str(value) for key, value in extra.items()})
    return env


def _call(payload: dict) -> dict:
    """Run the standalone query helper; returns its parsed JSON result."""
    env = _subprocess_env()
    if _EMBEDDING_CONFIG is not None:
        # Injected per-call so the script never needs the key on disk.
        env["GRAPH_EMBEDDING_API_KEY"] = _EMBEDDING_CONFIG["api_key"]
        env["GRAPH_EMBEDDING_BASE_URL"] = _EMBEDDING_CONFIG["base_url"]
        env["GRAPH_EMBEDDING_MODEL"] = _EMBEDDING_CONFIG["model"]
    try:
        proc = subprocess.run(
            ["node", GRAPH_QUERY_SCRIPT],
            input=json.dumps(payload, ensure_ascii=False),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=_TIMEOUT,
            creationflags=_SUBPROCESS_FLAGS,
            env=env,
        )
    except subprocess.TimeoutExpired:
        return {"ok": False, "error": "graph query timed out after %ds" % _TIMEOUT}
    except FileNotFoundError:
        return {"ok": False, "error": "node executable not found on PATH"}
    except Exception as exc:  # pragma: no cover - defensive
        return {"ok": False, "error": "failed to run graph_query.js: %s" % exc}
    if proc.returncode != 0:
        return {"ok": False, "error": (proc.stderr or "")[:400] or "graph_query.js exited with code %d" % proc.returncode}
    try:
        payload_out = json.loads(proc.stdout or "{}")
    except ValueError as exc:
        return {"ok": False, "error": "graph_query.js returned non-JSON: %s" % exc}
    return payload_out


def _call_write(payload: dict, *, production: bool = False) -> dict:
    """Run the standalone write helper against graph_write.js.

    Ordinary programmatic writes remain in the migration isolation copy. Only
    the user-feedback/correction lane may opt into the production graph so an
    explicit user correction reaches the backend weaver instead of a test DB.

    2026-10-08 修复（同族第二断点，见 approved 提案 node-3e892a7e）：落库判定
    必须显式，不依赖 ambient GRAPH_WRITE_DB。旧代码用 env.setdefault()，于是
    同一条前台写入口在 gateway 进程里（该变量已指向生产库）落生产库、在 cron
    子进程 / 直连 handler 降级路径里（变量被 sanitize 掉）静默落进隔离副本——
    用户反馈就此从生产消费链路消失。现在两个分支都写死目标库，环境变量只作
    诊断信息保留在子进程 env 里（graph_write.js 的诊断输出仍可读）。
    """
    env = _subprocess_env()
    # This adapter is only used by the canonical backend Pack publisher.
    # Ordinary frontend writes still select the isolation DB below.
    if production:
        env["GRAPH_WRITE_DB"] = GRAPH_DB
    else:
        env["GRAPH_WRITE_DB"] = ISOLATION_WRITE_DB
    normalized_db = os.path.normpath(env["GRAPH_WRITE_DB"]).replace("\\", "/").lower()
    if normalized_db.endswith("/graph/federated-graph.sqlite"):
        env["STATE_ROOT"] = os.path.dirname(os.path.dirname(env["GRAPH_WRITE_DB"]))
    try:
        proc = subprocess.run(
            ["node", GRAPH_WRITE_SCRIPT],
            input=json.dumps(payload, ensure_ascii=False),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=_TIMEOUT,
            creationflags=_SUBPROCESS_FLAGS,
            env=env,
        )
    except subprocess.TimeoutExpired:
        return {"ok": False, "error": "graph write timed out after %ds" % _TIMEOUT}
    except FileNotFoundError:
        return {"ok": False, "error": "node executable not found on PATH"}
    except Exception as exc:  # pragma: no cover - defensive
        return {"ok": False, "error": "failed to run graph_write.js: %s" % exc}
    if proc.returncode != 0:
        return {"ok": False, "error": (proc.stderr or "")[:400] or "graph_write.js exited with code %d" % proc.returncode}
    try:
        payload_out = json.loads(proc.stdout or "{}")
    except ValueError as exc:
        return {"ok": False, "error": "graph_write.js returned non-JSON: %s" % exc}
    if isinstance(payload_out, dict):
        # Always expose the actual destination DB so a silent isolation-copy
        # write (env GRAPH_WRITE_DB unset) is detectable in the tool result.
        payload_out["_db"] = env["GRAPH_WRITE_DB"]
        payload_out["_isolation"] = env["GRAPH_WRITE_DB"] == ISOLATION_WRITE_DB
    return payload_out


def _call_embedding(args: list) -> dict:
    """Run the Hermes resident semantic-index consumer (graph-embedding-index.mjs).

    Hermes Main/nightly maintenance uses this bounded helper to drain
    graph_index_queue; no legacy runtime is involved.
    """
    try:
        proc = subprocess.run(
            ["node", EMBEDDING_INDEX_SCRIPT, *args],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=180,
            creationflags=_SUBPROCESS_FLAGS,
            env=_subprocess_env(),
        )
    except subprocess.TimeoutExpired:
        return {"ok": False, "error": "embedding indexer timed out"}
    except FileNotFoundError:
        return {"ok": False, "error": "node executable not found on PATH"}
    except Exception as exc:  # pragma: no cover - defensive
        return {"ok": False, "error": "failed to run graph-embedding-index.mjs: %s" % exc}
    if proc.returncode != 0:
        return {"ok": False, "error": (proc.stderr or "")[:400] or "graph-embedding-index.mjs exited with code %d" % proc.returncode}
    try:
        payload_out = json.loads(proc.stdout or "{}")
    except ValueError as exc:
        return {"ok": False, "error": "graph-embedding-index.mjs returned non-JSON: %s" % exc}
    if isinstance(payload_out, dict):
        payload_out["ok"] = payload_out.get("ok", True)
    return payload_out


def _err(message: str) -> str:
    return json.dumps({"ok": False, "error": message}, ensure_ascii=False)


def _int_arg(args: dict, key: str, default: int) -> int:
    try:
        return int(args.get(key, default) or default)
    except (TypeError, ValueError):
        return default


def _bool_arg(args: dict, key: str) -> bool:
    return args.get(key) is True


def _opt(args: dict, *keys: str) -> str:
    for key in keys:
        value = str(args.get(key, "") or "").strip()
        if value:
            return value
    return ""


def _slim_node(node: dict) -> dict:
    """Keep only the readable fields the model needs."""
    source = node.get("source") or {}
    return {
        # 2026-10-23（P1-10）：id 必须保留——researcher 的查询→连边闭环
        #（graph_query 拿 id → graph_write_relation from_id/to_id）缺了
        # 它就断；aliases 是 research paper 的 arxiv id 检索面。
        "id": node.get("id", ""),
        "statement": node.get("statement", ""),
        "kind": node.get("kind", ""),
        "namespace": node.get("namespace", ""),
        "aliases": node.get("aliases", []),
        "status": node.get("status", ""),
        "confidence": node.get("confidence"),
        "score": node.get("score"),
        "semantic_score": node.get("semantic_score"),
        "lexical_score": node.get("lexical_score"),
        "tags": node.get("tags", []),
        "source": source.get("ref", ""),
        "updatedAt": node.get("updatedAt", ""),
    }


GRAPH_QUERY_SCHEMA = {
    "name": "graph_query",
    "description": (
        "Query the resident knowledge graph (federated graph, read-only). "
        "Returns compact evidence nodes: statement, kind, namespace, status, "
        "confidence, tags, and source. Deterministic lexical matching with "
        "bigram term scoring first; when the lexical result is thin (<3 hits "
        "or top score < 2) it automatically supplements with bge-m3 semantic "
        "recall (cosine over the stored graph_embeddings, minimum score 0.56, "
        "fused as lexical base + extra semantic nodes). Falls back to "
        "text-only when no embedding key is configured or the embedding API "
        "fails. Default scope is shared:core + private:agent; explicitly opt "
        "into a frontend private namespace (social/operator/docs) or a shared "
        "project with the namespace / project_id params. It never writes "
        "graph data and never opens raw archives."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "query": {
                "type": "string",
                "description": "Search terms to match against node statements, aliases, and tags.",
            },
            "node_id": {
                "type": "string",
                "description": (
                    "邻域遍历模式（代替 query）：给节点 id，返回一跳/两跳邻居与"
                    "边类型/方向/理由——顺着网络走到相关节点，不靠关键词碰运气。"
                    "id 从普通 query 结果或 write 返回里拿。"
                ),
            },
            "hops": {
                "type": "integer",
                "enum": [1, 2],
                "description": "邻域遍历跳数（默认 1，最多 2）。",
                "default": 1,
            },
            "semantic": {
                "type": "boolean",
                "description": "Allow embedding-index semantic recall when the lexical result is thin (default true).",
                "default": True,
            },
            "scope": {
                "type": "string",
                "enum": ["all_visible", "core", "own", "project"],
                "description": "Namespace scope: core = shared:core + private:agent; own = shared:core only; project = shared:project:<project_id>; all_visible = core default.",
                "default": "all_visible",
            },
            "namespace": {
                "type": "string",
                "enum": ["shared:core", "private:agent", "private:social", "private:operator", "private:docs",
                         "research:domain", "research:taste"],
                "description": (
                    "Explicit read-only namespace to search (overrides scope)."
                    " research:domain 是研究领域图谱（paper/gap/direction/method/concept），"
                    "research:taste 是品味层——连边前先用它拿稳定 node id。"
                ),
            },
            "project_id": {
                "type": "string",
                "description": "Project id when scope=project (searches shared:project:<id>).",
            },
            "limit": {
                "type": "integer",
                "description": "Maximum number of nodes to return (default 12, max 50).",
                "default": 12,
            },
            "kinds": {
                "type": "array",
                "items": {"type": "string"},
                "description": "Optional node kind filter (e.g. tool_knowledge, spec, strategy).",
            },
            "include_inactive": {
                "type": "boolean",
                "description": "Include non-live statuses (expired/archived/...) when true.",
                "default": False,
            },
        },
        "required": ["query"],
    },
}

GRAPH_STATUS_SCHEMA = {
    "name": "graph_status",
    "description": (
        "Show federated graph statistics: total nodes/edges, live counts, "
        "namespace distribution, context pack version, and embedding count. "
        "Read-only."
    ),
    "parameters": {
        "type": "object",
        "properties": {},
    },
}


def _handle_graph_query(args: dict, **kw) -> str:
    query = str(args.get("query", "")).strip()
    node_id = _opt(args, "node_id")
    # 2026-10-24 图谱智能化：node_id → neighbors 邻域遍历（沿边走到邻居，
    # 返回边类型/方向/理由）——网络的价值在顺藤摸瓜，不只是关键词检索。
    if node_id:
        payload = {
            "op": "neighbors",
            "node_id": node_id,
            "hops": min(2, max(1, _int_arg(args, "hops", 1))),
            "limit": min(48, max(1, _int_arg(args, "limit", 24))),
            "include_inactive": _bool_arg(args, "include_inactive"),
        }
        result = _call(payload)
        if not result.get("ok"):
            return json.dumps(result, ensure_ascii=False)
        start = result.get("start") or {}
        neighbors = [
            {
                "hop": entry.get("hop"),
                "node": _slim_node(entry.get("node") or {}),
                "via": entry.get("via") or {},
            }
            for entry in (result.get("neighbors") or [])
            if isinstance(entry, dict)
        ]
        return json.dumps({
            "ok": True, "op": "neighbors",
            "start": _slim_node(start), "hops": result.get("hops"),
            "count": len(neighbors), "neighbors": neighbors,
        }, ensure_ascii=False)
    if not query:
        return _err("query is required (or node_id for neighbors)")
    payload = {
        "op": "query",
        "query": query,
        "limit": _int_arg(args, "limit", 12),
        "include_inactive": _bool_arg(args, "include_inactive"),
    }
    if isinstance(args.get("semantic"), bool):
        payload["semantic"] = args["semantic"]
    scope = _opt(args, "scope") or "all_visible"
    if scope in ("core", "own", "project", "all_visible"):
        payload["scope"] = scope
    namespace = _opt(args, "namespace")
    if namespace:
        payload["namespace"] = namespace
    project_id = _opt(args, "project_id")
    if project_id:
        payload["project_id"] = project_id
    kinds = args.get("kinds")
    if isinstance(kinds, list):
        cleaned = [str(k).strip() for k in kinds if str(k).strip()]
        if cleaned:
            payload["kinds"] = cleaned[:16]
    result = _call(payload)
    if not result.get("ok"):
        return json.dumps(result, ensure_ascii=False)
    nodes = result.get("nodes") or []
    response = {
        "ok": True,
        "query": query,
        "recall": result.get("recall", "lexical"),
        "namespaces": result.get("namespaces", []),
        "count": len(nodes),
        "nodes": [_slim_node(n) for n in nodes if isinstance(n, dict)],
    }
    semantic = result.get("semantic")
    if isinstance(semantic, dict):
        response["semantic"] = semantic
    if "semantic_error" in result:
        response["semantic_error"] = str(result["semantic_error"])
    return json.dumps(response, ensure_ascii=False)


def _handle_graph_status(args: dict, **kw) -> str:
    result = _call({"op": "status"})
    if not result.get("ok"):
        return json.dumps(result, ensure_ascii=False)
    return json.dumps(
        {
            "ok": True,
            "database_path": result.get("database_path", ""),
            "as_of_seq": result.get("as_of_seq"),
            "nodes": result.get("nodes"),
            "edges": result.get("edges"),
            "context_packs": result.get("context_packs"),
            "embeddings": result.get("embeddings"),
        },
        ensure_ascii=False,
    )


# Semantic index (Hermes graph maintenance: embeddingStatus / indexPendingEmbeddings).
# The helper lives under the Hermes resident-profiles tree and is invoked only
# through the Hermes graph tool adapter.

GRAPH_EMBEDDING_STATUS_SCHEMA = {
    "name": "graph_embedding_status",
    "description": (
        "Show semantic-index coverage: how many verified/active non-sensitive "
        "graph nodes have embedding vectors vs eligible, plus pending count. "
        "Read-only; use graph_embedding_index to drain the backlog."
    ),
    "parameters": {"type": "object", "properties": {}},
}


GRAPH_EMBEDDING_INDEX_SCHEMA = {
    "name": "graph_embedding_index",
    "description": (
        "Drain the semantic-index queue: generate bge-m3 embedding vectors for "
        "a bounded number of verified/active non-sensitive graph nodes that "
        "still lack them (graph_write.js enqueues on every node change). "
        "Pure index maintenance — never changes facts, edges, permissions or "
        "Packs. Run when graph_status shows a large embedding backlog."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "limit": {
                "type": "integer",
                "description": "Max nodes to index this call (1-256, default 64).",
            },
        },
    },
}


def _handle_graph_embedding_status(args: dict, **kw) -> str:
    return json.dumps(_call_embedding(["--status"]), ensure_ascii=False)


def _handle_graph_embedding_index(args: dict, **kw) -> str:
    limit = _int_arg(args, "limit", 64)
    limit = max(1, min(256, limit))
    return json.dumps(_call_embedding(["--limit", str(limit)]), ensure_ascii=False)


# ---------------------------------------------------------------------------
# Feedback queue + extraction policies (graph.ts: submitFeedback /
# openFeedbackList / resolveFeedback / extractionPolicies).
# ---------------------------------------------------------------------------

GRAPH_SUBMIT_FEEDBACK_SCHEMA = {
    "name": "graph_submit_feedback",
    "description": (
        "Hand the user's correction, preference or complaint to the backend "
        "extraction channel (graph_user_feedback queue). Main never edits "
        "graph facts directly: this tool only delivers the user's voice to "
        "the backend queue, where the weaver adjusts extraction policy and "
        "records accordingly. The user should never be asked to perform "
        "backend actions."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "feedback": {
                "type": "string",
                "description": "The user's correction, preference or complaint (4-1200 chars).",
            },
            "kind": {
                "type": "string",
                "description": "Optional feedback kind (default 'extraction').",
            },
            "session_ref": {
                "type": "string",
                "description": "Session reference identifying where the feedback originated.",
            },
        },
        "required": ["feedback", "session_ref"],
    },
}

GRAPH_REPORT_ERROR_SCHEMA = {
    "name": "graph_report_error",
    "description": (
        "事实纠错的标准入口（前台）：当用户指出图谱里某条记录有误时，"
        "用它引用具体 node，标记该记录为 disputed（不再作为权威事实，证据保留）"
        "并把纠正信息结构化提交给后台。后台 weaver 会在下一轮验证并正式更正/清理。"
        "这是从任何前台 agent 修正错误事实的统一程序。"
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "node_id": {"type": "string", "description": "出错的图谱节点 id（从 graph_query 结果可得）"},
            "correct_statement": {"type": "string", "description": "用户指正后的正确表述（若有）"},
            "reason": {"type": "string", "description": "为什么该记录有误"},
            "session_ref": {"type": "string", "description": "报告来源的会话标识"},
        },
        "required": ["node_id", "reason", "session_ref"],
    },
}

GRAPH_LIST_OPEN_FEEDBACK_SCHEMA = {
    "name": "graph_list_open_feedback",
    "description": (
        "Read up to 50 open user feedback items submitted by Main "
        "(corrections, preferences, complaints). Handle each one: adjust your "
        "extraction standard or correct the affected record, persist durable "
        "strategies with graph_record_extraction_policy, then resolve it here. "
        "Backend role only (weaver/validator)."
    ),
    "parameters": {"type": "object", "properties": {}},
}

GRAPH_RESOLVE_FEEDBACK_SCHEMA = {
    "name": "graph_resolve_feedback",
    "description": (
        "Mark one previously open user feedback item as done after its "
        "extraction-policy or record correction has been applied. Backend "
        "role only (weaver/validator)."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "feedback_id": {
                "type": "string",
                "description": "Feedback id returned by graph_list_open_feedback.",
            },
        },
        "required": ["feedback_id"],
    },
}

GRAPH_RECORD_EXTRACTION_POLICY_SCHEMA = {
    "name": "graph_record_extraction_policy",
    "description": (
        "Persist a user-derived extraction strategy (what to keep, what to "
        "drop, what to reclassify) into the active policy layer. Weaver-only: "
        "this is the backend rule store that shapes future session extraction; "
        "it never edits graph facts directly."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "rule": {
                "type": "string",
                "description": "The user's standard, as a durable extraction rule (4-800 chars).",
            },
            "kind": {
                "type": "string",
                "description": "Optional policy kind (default 'extraction').",
            },
            "source_ref": {
                "type": "string",
                "description": "Session/source reference for provenance.",
            },
        },
        "required": ["rule", "source_ref"],
    },
}

GRAPH_CONSOLIDATE_POLICIES_SCHEMA = {
    "name": "graph_consolidate_policies",
    "description": (
        "Retire duplicate extraction policies that the maintenance agent "
        "identified as re-statements of one rule (same intent, different "
        "wording). Retired rows stay in the table as evidence but drop out of "
        "graph_extraction_policies. Weaver-only. Run after reviewing the full "
        "list from graph_extraction_policies; keep the most complete wording."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "policy_ids": {
                "type": "array",
                "items": {"type": "string"},
                "description": "policy_ids to retire (the redundant copies; NOT the keeper).",
            },
        },
        "required": ["policy_ids"],
    },
}


def _handle_graph_consolidate_policies(args: dict, **kw) -> str:
    ids = args.get("policy_ids") or []
    if not isinstance(ids, list) or not ids:
        return _err("policy_ids is required (non-empty list)")
    result = _call_write({"op": "consolidate_policies", "policy_ids": [str(i) for i in ids]}, production=True)
    return json.dumps(result, ensure_ascii=False)


GRAPH_EXTRACTION_POLICIES_SCHEMA = {
    "name": "graph_extraction_policies",
    "description": (
        "List the active extraction strategies from graph_extraction_policies "
        "(read-only). These are durable user-derived rules that shape how "
        "sessions are woven into the graph; apply them as the current "
        "extraction standard."
    ),
    "parameters": {"type": "object", "properties": {}},
}

CONTEXT_COMPILER_PUBLISH_SCHEMA = {
    "name": "context_compiler_publish",
    "description": (
        "Publish one complete replacement context Pack for an enabled "
        "frontend agent (main/social/operator/docs), compiled from the "
        "current formal graph source and its role profile. This is a "
        "complete replacement, not an appended digest: it supersedes the "
        "agent's current Pack in the same transaction. Validator-only: "
        "never changes graph facts. The Pack must not expose raw source "
        "identifiers or graph handles."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "agent_id": {
                "type": "string",
                "description": "Target frontend agent id (main/social/operator/docs).",
            },
            "content": {
                "type": "string",
                "description": "The complete replacement Pack prose (Chinese, structured, <=100K chars, <=40K tokens).",
            },
            "mode": {
                "type": "string",
                "description": "Optional pack mode (default 'default').",
            },
            "scope_key": {
                "type": "string",
                "description": "Optional scope key (default 'default').",
            },
            "expires_in_hours": {
                "type": "integer",
                "description": "Optional expiry for non-default packs (1-720 hours).",
            },
            "diff_summary": {
                "type": "string",
                "description": "Optional short summary of what changed vs the previous Pack.",
            },
        },
        "required": ["agent_id", "content"],
    },
}

GRAPH_REVIEW_PACK_SCHEMA = {
    "name": "graph_review_pack",
    "description": (
        "Backend weaver/validator assessment of the CURRENT Pack's entries: "
        "mark each section/entry as keep / update / remove with a reason and "
        "confidence. Persisted to graph_meta; the next compile reads it so the "
        "nightly revision is driven by the backend's discrimination of what is "
        "still useful, what changed, and what is stale or contradictory. "
        "Advisory: the compiler still judges against the graph source. "
        "Weaver/validator-only."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "agent_id": {
                "type": "string",
                "description": "Target frontend agent id (main/social/operator/docs).",
            },
            "entries": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "ref": {
                            "type": "string",
                            "description": "Reference to the Pack entry/section (heading or quote of the first line).",
                        },
                        "verdict": {
                            "type": "string",
                            "enum": ["keep", "update", "remove"],
                            "description": "keep = still valid; update = facts changed; remove = stale/contradictory/unused.",
                        },
                        "reason": {
                            "type": "string",
                            "description": "Why (600 chars max).",
                        },
                        "confidence": {
                            "type": "number",
                            "description": "0-1 confidence in the verdict (default 0.7).",
                        },
                    },
                    "required": ["ref", "verdict"],
                },
                "description": "Up to 100 assessed entries.",
            },
            "mode": {
                "type": "string",
                "description": "Optional pack mode (default 'default').",
            },
            "scope_key": {
                "type": "string",
                "description": "Optional scope key (default 'default').",
            },
            "reviewer": {
                "type": "string",
                "description": "Optional reviewer id (default 'network_weaver').",
            },
        },
        "required": ["agent_id", "entries"],
    },
}


def _handle_graph_submit_feedback(args: dict, **kw) -> str:
    feedback = str(args.get("feedback", "")).strip()
    session_ref = str(args.get("session_ref", "")).strip()
    if not feedback or not session_ref:
        return _err("feedback and session_ref are required")
    result = _call_write(
        {"op": "submit_feedback", "feedback": feedback, "kind": _opt(args, "kind"), "session_ref": session_ref},
        production=True,
    )
    return json.dumps(result, ensure_ascii=False)


def _handle_graph_report_error(args: dict, **kw) -> str:
    """Frontend error-correction lane: the user says a stored fact is wrong.

    Marks the referenced node as `disputed` (no longer authoritative, but kept
    as evidence) AND files a structured user-feedback record so the backend
    weaver validates and formally corrects/supersedes it on the next cycle.
    This is the standard procedure for fixing a wrong fact, from any frontend.
    """
    node_id = str(args.get("node_id") or "").strip()
    correct_statement = str(args.get("correct_statement") or "").strip()
    reason = str(args.get("reason") or "").strip()
    session_ref = str(args.get("session_ref") or "").strip()
    if not node_id or not reason:
        return _err("node_id and reason are required")
    if not session_ref:
        return _err("session_ref is required (which session reported this)")

    # 1) Dispute the node (frontend cannot fully delete; backend validates).
    # production=True：纠错入口与 submit_feedback 同属用户声音通道，必须显式落
    # 生产库。2026-10-09 修复前这里漏传 production=True——同一条前台纠错在
    # gateway 进程（GRAPH_WRITE_DB 已指向生产库）落生产库、在 cron 子进程/
    # 直连 handler 降级路径里静默落进隔离副本。隔离副本 2026-09-02 那条
    # fact-correction（node-e29cc79c）就是这么丢的：dispute 标记与反馈
    # 双双落错库，生产库的 process-feedback 永远看不到。
    dispute = _call_write({
        "op": "maintain", "action": "set_node_status",
        "node_id": node_id, "status": "disputed",
        "detail": "前台报告事实有误，待后台验证：%s" % reason,
    }, production=True)
    if not dispute.get("ok"):
        return json.dumps(dispute, ensure_ascii=False)

    # 2) File the correction as structured feedback for the backend.
    # 同样必须 production=True：反馈记录本体是后台 process-feedback 的消费
    # 对象，落进隔离副本等于用户的纠正从未发生。
    fb_text = ("[事实纠错] node=%s 记录有误。原因：%s。"
               "用户指正%s。请后台验证后正式更正/清理。" % (
                   node_id, reason,
                   ("应为：" + correct_statement) if correct_statement else "（未提供正确版本）",
               ))
    fb = _call_write({
        "op": "submit_feedback", "feedback": fb_text,
        "kind": "fact-correction", "session_ref": session_ref,
    }, production=True)

    return json.dumps({
        "ok": True,
        "node_id": node_id,
        "marked": "disputed",
        "feedback_filed": bool(fb.get("ok")),
        "note": "该节点已标记为 disputed（不再作为权威事实，证据保留）。后台 weaver 将验证并正式更正/清理。",
    }, ensure_ascii=False)


def _handle_graph_list_open_feedback(args: dict, **kw) -> str:
    return json.dumps(_call({"op": "open_feedback"}), ensure_ascii=False)


def _handle_graph_resolve_feedback(args: dict, **kw) -> str:
    feedback_id = str(args.get("feedback_id", "")).strip()
    if not feedback_id:
        return _err("feedback_id is required")
    return json.dumps(_call_write({"op": "resolve_feedback", "feedback_id": feedback_id}, production=True), ensure_ascii=False)


def _handle_graph_record_extraction_policy(args: dict, **kw) -> str:
    rule = str(args.get("rule", "")).strip()
    source_ref = str(args.get("source_ref", "")).strip()
    if not rule or not source_ref:
        return _err("rule and source_ref are required")
    # weaver 直达通道：夜间编织（Session Weaver / Network Maintainer）通过这两个
    # 入口写入的知识与政策必须进生产图。_call_write 在 2026-10-08 改为显式判定后，
    # 漏传 production=True 的入口恒落隔离副本——而隔离副本没有任何前台消费者
    # （graph_query 默认只读 shared:core + private:agent 的当前 Pack，Pack 编译读
    # 生产图），于是每夜编织的 tool_knowledge/self_model 节点静默沉底，weaver 只能
    # 靠 terminal 直调 graph_write.js + 显式 GRAPH_WRITE_DB 绕行才能进生产库。
    # 2026-10-10 实测（isolated vs paired 对账）：本批 weaver 15 个节点中 9 个
    # 只在隔离库、生产库无副本，即每夜约六成编织成果从未进入前台可见层。
    result = _call_write(
        {"op": "record_policy", "rule": rule, "kind": _opt(args, "kind"), "source_ref": source_ref},
        production=True,
    )
    return json.dumps(result, ensure_ascii=False)


def _handle_graph_extraction_policies(args: dict, **kw) -> str:
    return json.dumps(_call({"op": "policies"}), ensure_ascii=False)


def _handle_context_compiler_publish(args: dict, **kw) -> str:
    agent_id = str(args.get("agent_id", "")).strip()
    content = str(args.get("content", "")).strip()
    if not agent_id or not content:
        return _err("agent_id and content are required")
    payload = {
        "op": "publish",
        "agent_id": agent_id,
        "content": content,
    }
    if _opt(args, "mode"):
        payload["mode"] = _opt(args, "mode")
    if _opt(args, "scope_key"):
        payload["scope_key"] = _opt(args, "scope_key")
    # source_node_ids are deliberately ignored: the host binds the current
    # role-specific audited source set below. Model-selected provenance can
    # otherwise collapse every frontend Pack onto the shared user layer.
    if args.get("expires_in_hours") is not None:
        payload["expires_in_hours"] = int(args.get("expires_in_hours"))
    if _opt(args, "diff_summary"):
        payload["diff_summary"] = _opt(args, "diff_summary")
    return json.dumps(_call_write(payload, production=True), ensure_ascii=False)


GRAPH_WRITE_KNOWLEDGE_SCHEMA = {
    "name": "graph_write_knowledge",
    "description": (
        "写入一条即时知识节点到共享图谱（经 graph_write.js write_knowledge）。"
        "只在用户明确陈述新的重要事实（决定、偏好、关系、事实变化）时调用，"
        "用于对话中即时落盘、不等夜间编织。statement 用原文或忠实转述；"
        "confidence <0.7 不要写入。target_scope='shared_core' 写共享层，"
        "否则 target_agent_id 写对应 private 层（research 例外：按 kind 写 "
        "research:domain 或 research:taste）。"
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "target_scope": {
                "type": "string",
                "enum": ["shared_core", "agent"],
                "description": (
                    "shared_core = 所有 agent 共享的知识。写 private:<agent> 时"
                    "**不要传本字段**（默认即 agent，只传 target_agent_id 即可）——"
                    "2026-10-26 night-exploration 实测：同时传 target_scope=agent "
                    "+ target_agent_id 曾触发校验失败（信号 node-7c68e478）。"
                    "只有写 shared_core 时才显式传本字段。"
                ),
            },
            "target_agent_id": {
                "type": "string",
                "enum": ["main", "social", "operator", "docs", "research"],
                "description": (
                    "写 private 层只传本字段即可，无需同时传 target_scope；"
                    "main 写 private:agent（Main 自我层），"
                    "social/operator/docs 写对应 private:<agent>。research 写研究领域图谱："
                    "领域类 kind（paper/direction/gap/method/concept）进 research:domain，"
                    "品味类 kind（taste/decision/correction）进 research:taste。"
                ),
            },
            "kind": {
                "type": "string",
                "description": "节点类型（preference/fact/project_fact/relationship/decision 等）。",
            },
            "statement": {"type": "string", "description": "事实陈述，忠实于用户原意。"},
            "confidence": {"type": "number", "description": "0-1 置信度，默认 0.7。"},
            "aliases": {
                "type": "array",
                "items": {"type": "string"},
                "description": "可选别名（人名/群名/项目名的其他称呼；研究论文的 arXiv id 强烈建议放这里——去重与连边解析都靠它）。必须是字符串数组：arXiv id 等标识符不加引号会被按数值解析、尾部零丢失（如 \"2604.10560\" 写成 2604.10560 会落库成 2604.1056）。",
            },
            "link_to": {
                "type": "array",
                "description": (
                    "一次写入同时连边（仅 research:domain）：每项 {node_id 或 title,"
                    " type, why}。目标按 node_id → 别名/标题 → 精确语句解析；"
                    "解析不到记 unresolved 不失败。type 用 cites/extends/contrasts/"
                    "same-problem/supports/contradicts/derived_from/related_to。"
                    "节点重复写入时边仍会补（增量不成重复）。"
                ),
                "items": {
                    "type": "object",
                    "properties": {
                        "node_id": {"type": "string"},
                        "title": {"type": "string", "description": "目标节点别名或语句（与 node_id 二选一）"},
                        "type": {"type": "string", "enum": ["cites", "extends", "contrasts", "same-problem",
                                                            "supports", "contradicts", "derived_from", "related_to"]},
                        "why": {"type": "string", "description": "一句话连边理由（进边 mechanism）"},
                    },
                },
            },
            "source": {
                "type": "object",
                "properties": {
                    "ref": {"type": "string"},
                    "summary": {"type": "string"},
                    "session_ref": {"type": "string"},
                },
                "description": "来源信息（可选）。",
            },
            "conditions": {
                "type": "string",
                "description": "适用条件（可选，一句描述何时该知识适用）。",
            },
            "exceptions": {
                "type": "string",
                "description": "例外情况（可选，一句描述何时不适用）。",
            },
        },
        "required": ["statement"],
    },
}


def _handle_graph_write_knowledge(args: dict, **kw) -> str:
    """即时写入：agent 对话中识别用户明确陈述的关键事实，立刻落盘图谱。

    自动补全机器元数据（source/scope/tags/risk），agent 只需提供
    statement + kind + confidence + target。shared_core 默认视为对
    所有前端角色生效的稳定用户知识（用户偏好/决定本就全员相关）。
    """
    statement = str(args.get("statement", "")).strip()
    if not statement:
        return _err("statement is required")
    target_scope = str(args.get("target_scope") or "agent")
    if target_scope not in ("shared_core", "agent"):
        return _err("target_scope must be shared_core or agent")

    now_iso = __import__("datetime").datetime.now().isoformat(timespec="seconds")
    # 从工具调用上下文尽量拿当前会话引用（Hermes 传入 kw 时）
    session_ref = ""
    if isinstance(kw, dict):
        session_ref = str(kw.get("session_id") or kw.get("session_ref") or "").strip()
    source = {
        "ref": f"hermes-conversation:{session_ref or 'unknown'}:{now_iso}",
        "summary": "用户在与 agent 对话中直接陈述",
        "time_range": now_iso,
        "session_ref": session_ref or "conversation",
        "message_range": "conversation",
    }
    if session_ref:
        source["session_ref"] = session_ref
        source["message_range"] = "conversation"

    payload = {
        "op": "write_knowledge",
        "kind": str(args.get("kind") or "user_fact").strip(),
        "statement": statement,
        "assertion": "user_asserted",
        "confidence": float(args.get("confidence") or 0.7),
        "target_scope": target_scope,
        "source": source,
        "risk": "low",
    }
    if target_scope == "agent":
        target_agent_id = str(args.get("target_agent_id") or "").strip()
        if target_agent_id not in ("main", "social", "operator", "docs", "research"):
            return _err("target_scope=agent requires target_agent_id in main/social/operator/docs/research")
        payload["target_agent_id"] = target_agent_id
        payload["scope"] = str(args.get("scope") or "该 agent 的职责范围").strip()
        payload["conditions"] = str(args.get("conditions") or "该 agent 处理相关事务时").strip()
        payload["exceptions"] = str(args.get("exceptions") or "用户明确另行说明时").strip()
    else:
        # shared_core 门槛：显式 scope/conditions/exceptions + 跨角色 stable tags
        payload["scope"] = str(args.get("scope") or "所有前端 agent 处理用户事务时").strip()
        payload["conditions"] = str(args.get("conditions") or "该知识当前有效").strip()
        payload["exceptions"] = str(args.get("exceptions") or "用户后续明确变更时").strip()
        tags = [str(t) for t in (args.get("tags") or []) if isinstance(t, str) and t.strip()][:16]
        if not any(t.startswith("agent:") or t.startswith("domain:") for t in tags):
            tags.append("agent:all")
        if not any(t in ("stable", "durable", "stability:explicit", "stability:repeated") for t in tags):
            tags.append("stable")
        payload["tags"] = tags

    # 2026-11-03 builder（信号 node-ebcb8098）：别名收编三层修复。旧代码两处静默损坏——
    # ① isinstance(list) 不成立时（agent 传裸字符串 "2604.10560"）aliases 整个不进
    #    payload，节点别名全空；② str(a) 对 JSON 里未加引号的数值（2604.10560 解析层
    #    已成 float）丢失尾部零，落库成 2604.1056，按 id 去重与连边解析全歪。float 的
    #    字面量在 JSON 解析后不可恢复，能做的只有保底收编 + 显式警告让调用方看见。
    aliases = args.get("aliases")
    alias_warnings: list[str] = []
    if isinstance(aliases, str) and aliases.strip():
        alias_warnings.append("aliases 传了字符串而不是数组，已按单别名收下；多别名请包成数组")
        aliases = [aliases]
    if isinstance(aliases, list) and aliases:
        coerced: list[str] = []
        for idx, item in enumerate(aliases[:20]):
            if isinstance(item, str):
                if item.strip():
                    coerced.append(item)
                continue
            if isinstance(item, bool) or not isinstance(item, (int, float)):
                alias_warnings.append(
                    f"aliases[{idx}] 不是字符串（{type(item).__name__}），已丢弃；"
                    "arXiv id 等标识符请加引号")
                continue
            alias_warnings.append(
                f"aliases[{idx}] 是数值 {item!r} 不是字符串，已按 {item} 落库；"
                "标识符请加引号（如 \"2604.10560\"），否则尾部零会丢")
            coerced.append(str(item))
        if coerced:
            payload["aliases"] = coerced
    # 2026-10-24 图谱智能化：link_to 透传（一次写入同时连边；graph_write.js
    # 端做目标解析/幂等/unresolved 报告）。仅 research:domain 生效，其它
    # 命名空间带 link_to 会得到 skipped 说明而不是失败。
    links = args.get("link_to")
    if isinstance(links, list) and links:
        cleaned_links = []
        for entry in links[:16]:
            if not isinstance(entry, dict):
                continue
            cleaned = {}
            for key in ("node_id", "title", "type", "why"):
                value = str(entry.get(key) or "").strip()
                if value:
                    cleaned[key] = value
            if cleaned.get("node_id") or cleaned.get("title"):
                cleaned_links.append(cleaned)
        if cleaned_links:
            payload["link_to"] = cleaned_links
    # weaver 直达通道（同上）：write_knowledge 是 weaver 把跨会话提炼的知识写进
    # 生产图的入口。漏传 production=True 会让它恒落隔离副本，前台 graph_query /
    # Pack 编译都读不到，编织成果对 agent 不可见。
    result = _call_write(payload, production=True)
    if alias_warnings and isinstance(result, dict):
        # 别名收编警告随工具结果返回——调用方（agent）当轮就能看到「标识符没加
        # 引号、尾部零丢了」，而不是几小时后按 id 去重失败才发现（node-ebcb8098）。
        result["alias_warnings"] = alias_warnings
    return json.dumps(result, ensure_ascii=False)


# 2026-10-23（提案 5 = PENDING.md「连边（write_relation）通道整体缺失」）：
# graph_write.js 一直有 write_relation op，但 Python 工具面没有入口，它只服务
# 内部调用方；而 explore prompt 明确要求写 cites/extends/contrasts/same-problem
# 边、research-graph-hygiene 把无边论文当孤儿节点报告——边是研究图谱设计的骨头，
# 缺的是通道不是数据（graph_research_edges=0）。本工具把既有 op 暴露为普通 agent
# 写面：payload 对齐 graph_write.js write_relation，target_agent_id 显式必填，
# 避免跨命名空间误连；research 的边落 research:domain（见 graph_write.js
# write_relation 分支），端点须已存在于同名空间（insertEdge 强制）。
RELATION_TARGET_AGENTS = ("main", "social", "operator", "docs", "research")

GRAPH_WRITE_RELATION_SCHEMA = {
    "name": "graph_write_relation",
    "description": (
        "写一条有证据的图谱关系边（经 graph_write.js write_relation）。"
        "两端节点必须已存在且在同一命名空间（先用 graph_query 查 id）；"
        "target_agent_id='research' 的边落研究领域图谱 research:domain。"
        "论文关系优先 cites/extends/contrasts/same-problem。"
        "证据优先于关系判断：evidence_statement 写清为何成立，凭记忆连边=编造。"
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "target_agent_id": {
                "type": "string",
                "enum": ["main", "social", "operator", "docs", "research"],
                "description": (
                    "边的归属 agent（必填，显式给出以避免跨命名空间误连）；"
                    "main 写 private:agent，social/operator/docs 写 private:<agent>，"
                    "research 写 research:domain（研究领域层）。"
                ),
            },
            "from_id": {"type": "string", "description": "起点节点 id（必须已存在于同一命名空间）。"},
            "to_id": {"type": "string", "description": "终点节点 id（必须已存在于同一命名空间）。"},
            "type": {
                "type": "string",
                "enum": [
                    "cites", "extends", "contrasts", "same-problem",
                    "supports", "contradicts", "derived_from", "shares_mechanism", "related_to",
                ],
                "description": (
                    "关系类型（与 graph_write.js EDGE_TYPES 一致）；"
                    "cites/extends/contrasts/same-problem 用于论文之间；"
                    "shares_mechanism 由 Node 强校验两端独立来源证据。"
                ),
            },
            "evidence_statement": {
                "type": "string",
                "description": "关系成立的证据陈述（必填）：引用关系/实验结果/机制证据，不是印象。",
            },
            "mechanism": {"type": "string", "description": "机制说明（可选；shares_mechanism 必须有真实因果机制）。"},
            "scope": {"type": "string", "description": "关系适用范围（可选）。"},
            "conditions": {"type": "string", "description": "适用条件（可选，一句描述何时成立）。"},
            "exceptions": {"type": "string", "description": "例外情况（可选，一句描述何时不成立）。"},
            "confidence": {"type": "number", "description": "0-1 置信度，默认 0.7。"},
            "risk": {
                "type": "string",
                "enum": ["low", "medium", "high", "sensitive"],
                "description": "风险等级，默认 medium。",
            },
            "tags": {
                "type": "array",
                "items": {"type": "string"},
                "description": "可选标签（如 agent:research、domain:continual-learning）。",
            },
            "source": {
                "type": "object",
                "properties": {
                    "ref": {"type": "string"},
                    "summary": {"type": "string"},
                    "session_ref": {"type": "string"},
                },
                "description": "来源信息（可选；缺省时由当前会话自动补全）。",
            },
        },
        "required": ["target_agent_id", "from_id", "to_id", "type", "evidence_statement"],
    },
}


def _handle_graph_write_relation(args: dict, **kw) -> str:
    """连边：给两个已存在的节点写一条带证据的关系边。

    研究图谱的写入口（提案 5）：target_agent_id='research' 时 Node 落
    research:domain，端点必须是同命名空间已存在的 paper/direction/gap 等节点，
    insertEdge 会拒绝跨命名空间/不存在端点的边（不在这里放宽）。
    """
    target_agent_id = str(args.get("target_agent_id") or "").strip()
    if target_agent_id not in RELATION_TARGET_AGENTS:
        return _err("target_agent_id must be one of main/social/operator/docs/research")
    from_id = str(args.get("from_id") or "").strip()
    to_id = str(args.get("to_id") or "").strip()
    relation_type = str(args.get("type") or "").strip()
    evidence_statement = str(args.get("evidence_statement") or "").strip()
    if not from_id or not to_id:
        return _err("from_id and to_id are required")
    if from_id == to_id:
        return _err("from_id and to_id must differ")
    if not relation_type:
        return _err("type is required")
    if not evidence_statement:
        return _err("evidence_statement is required (relations need evidence)")

    now_iso = __import__("datetime").datetime.now().isoformat(timespec="seconds")
    session_ref = ""
    if isinstance(kw, dict):
        session_ref = str(kw.get("session_id") or kw.get("session_ref") or "").strip()
    source_arg = args.get("source") if isinstance(args.get("source"), dict) else {}
    source = {
        "ref": str(source_arg.get("ref") or "").strip()
        or f"hermes-conversation:{session_ref or 'unknown'}:{now_iso}",
        "summary": str(source_arg.get("summary") or "").strip()
        or "agent 在会话中写入的图谱关系",
        "time_range": now_iso,
        "session_ref": session_ref or str(source_arg.get("session_ref") or "").strip() or "conversation",
        "message_range": "conversation",
    }
    payload = {
        "op": "write_relation",
        "target_agent_id": target_agent_id,
        "from_id": from_id,
        "to_id": to_id,
        "type": relation_type,
        "evidence_statement": evidence_statement,
        "source": source,
    }
    for key in ("mechanism", "scope", "conditions", "exceptions"):
        if _opt(args, key):
            payload[key] = _opt(args, key)
    if args.get("confidence") is not None:
        try:
            payload["confidence"] = float(args.get("confidence"))
        except (TypeError, ValueError):
            return _err("confidence must be a number between 0 and 1")
    if _opt(args, "risk"):
        payload["risk"] = _opt(args, "risk")
    tags = args.get("tags")
    if isinstance(tags, list):
        clean_tags = [str(tag) for tag in tags if isinstance(tag, str) and tag.strip()][:32]
        if clean_tags:
            payload["tags"] = clean_tags
    # 与 graph_write_knowledge 同一可见性契约：研究图必须对前台 graph_query /
    # Pack 编译可见，漏传 production=True 会恒落 migration 隔离副本（写了等于没写）。
    return json.dumps(_call_write(payload, production=True), ensure_ascii=False)


def _handle_graph_review_pack(args: dict, **kw) -> str:
    """Backend weaver/validator marks the CURRENT Pack's entries keep/update/remove.

    Persisted to graph_meta; pack-compiler.mjs reads it on the next compile so
    the nightly revision is driven by the backend's discrimination of what is
    still useful, what changed, and what is stale/contradictory.
    """
    agent_id = str(args.get("agent_id", "")).strip()
    if not agent_id:
        return _err("agent_id is required")
    entries = args.get("entries")
    if not isinstance(entries, list):
        return _err("entries must be a list of {ref, verdict, reason, confidence}")
    payload = {
        "op": "review_pack",
        "agent_id": agent_id,
        "entries": entries,
    }
    if _opt(args, "mode"):
        payload["mode"] = _opt(args, "mode")
    if _opt(args, "scope_key"):
        payload["scope_key"] = _opt(args, "scope_key")
    if _opt(args, "reviewer"):
        payload["reviewer"] = _opt(args, "reviewer")
    return json.dumps(_call_write(payload, production=True), ensure_ascii=False)


# ---------------------------------------------------------------------------
# Pack auto-injection (currentGraphRecall equivalent)
#
# OpenClaw resident-profiles injects the profile's current Context Pack into
# the agent context on every turn (before_prompt_build -> prependContext).
# Hermes has no prompt-build plugin hook; the per-turn injection channel is
# the ``pre_llm_call`` lifecycle hook, whose returned {"context": ...} rides
# the user message of that turn (ephemeral, never persisted). This registers
# that hook and serves each profile's current Pack (graph_context_packs
# state='current', mode='default', scope_key='default', latest version) with
# a fallback to the 'fallback' state Pack. Content is injected verbatim.
# ---------------------------------------------------------------------------

def _active_agent_id() -> str:
    """Resolve the current Hermes profile into a federated graph agent id.

    Reads the active profile name the same way the profile-aware prompt hint
    does (agent/file_safety._resolve_active_profile_name). In multiplex
    gateway mode each profile turn runs under its own HERMES_HOME override,
    so the profile resolves per turn.
    """
    try:
        from agent.file_safety import _resolve_active_profile_name
        profile = _resolve_active_profile_name()
    except Exception:
        profile = "default"
    return _PROFILE_TO_AGENT.get(profile, "main")


def _current_pack_content(agent_id: str) -> dict:
    """Return the current Pack for *agent_id* (cached), or {} when absent."""
    now = time.time()
    cached = _PACK_CACHE.get(agent_id)
    if cached and (now - cached[2]) < _PACK_CACHE_TTL_SECONDS:
        return {"version": cached[0], "content": cached[1]}
    result = _call({"op": "current_pack", "agent_id": agent_id})
    if not result.get("ok") or not result.get("found"):
        _PACK_CACHE[agent_id] = (0, "", now)
        return {}
    version = result.get("version") or 0
    content = result.get("content") or ""
    _PACK_CACHE[agent_id] = (version, content, now)
    return {"version": version, "content": content}


def _format_capability_map(entries: list[dict]) -> str:
    """Render the two-tier capability map (progressive disclosure).

    entries: [{label, entry, is_new}]. Graduated capabilities get an INDEX line
    (trigger/purpose = first segment before ｜, <=100 chars — enough to know
    WHEN to reach for it, not HOW); new ones (<=48h introduction window) get
    their full entry so the framework learns what the new arrival does.
    The header makes the on-demand hop explicit and one-step: graph_query is in
    the always-loaded graph toolset, so "认出门路 → 拉详情" is a dependable
    single hop, not a guess — this is what keeps the flow intact."""
    lines = []
    for e in entries:
        entry = e["entry"]
        if e.get("is_new"):
            detail = entry if len(entry) <= 180 else entry[:177] + "..."
            lines.append("- %s[新]：%s" % (e["label"], detail))
        else:
            trigger = re.split(r"[｜|]", entry, maxsplit=1)[0].strip()
            if len(trigger) > 100:
                trigger = trigger[:97] + "..."
            lines.append("- %s：%s" % (e["label"], trigger))
    return ("框架内能力地图（索引——认出门路后用 graph_query 搜名字拉详情，资源/复用都在里面；"
            "[新]=48h 内新建成，详情直接展出）:\n" + "\n".join(lines))


def _joplin_catalog_projection() -> str:
    """Return a short, secret-free Joplin catalog with a 60s TTL."""
    global _JOPLIN_INDEX_CACHE
    now = time.time()
    if _JOPLIN_INDEX_CACHE[0] and now - _JOPLIN_INDEX_CACHE[1] < 60:
        return _JOPLIN_INDEX_CACHE[0]
    try:
        script = os.path.join(_hermes_data_root(), "scripts", "joplin-context-index.py")
        r = subprocess.run([_env("HERMES_PYTHON", "python"), script], capture_output=True, text=True, timeout=8)
        data = json.loads(r.stdout) if r.stdout.strip() else {}
        if data.get("status") != "ok": return ""
        folders = "、".join(f"{x['name']}({x['count']})" for x in data.get("folders", [])[:12])
        tags = "、".join(f"{x['name']}({x['count']})" for x in data.get("tags", [])[:10])
        topics = "；".join(f"{x['folder']}/{x['title']}" for x in data.get("topics", [])[:12])
        text = ("Joplin 可用内容概览（只提供索引，不注入正文或秘密；需要时主动查 Joplin 再回答；"
                "本地 Windows 与云端共用语义相同的只读查询 CLI：\n"
                "  python <DATA_ROOT> count|notebooks|notes|search|show\n"
                "  云端：python3 /root/.hermes-sg/skills/productivity/joplin-agent-channel/scripts/joplin_query.py <同参数>）：\n")
        text += f"- 笔记本与数量：{folders}\n- 非敏感标签：{tags}\n- 最近可查主题：{topics}\n"
        text += ("- 默认意识：涉及历史配置、API key、账号参数、学习经验、项目决策或生产物审阅时，"
                 "先主动查 Joplin（先 count/notebooks 定位，再 search/show 取详情；API key 只在密码库笔记本内查，"
                 "查询输出默认脱敏），再核对当前受保护配置；不要等用户指定位置，也不要上网乱搜。")
        _JOPLIN_INDEX_CACHE = (text[:2500], now)
        return _JOPLIN_INDEX_CACHE[0]
    except Exception:
        return ""


def _user_model_projection(agent_id: str) -> str:
    """Return the TTL-cached self+user model text for *agent_id* ('' when empty).

    This is the agent's "sense of self" injected every turn — NOT a prompt
    telling it what to do, but its OWN remembered state: what it has forged
    (tools it created), what capability gaps it recorded, and what world
    knowledge it has accumulated. It reads like memory, so the agent carries
    its growth across sessions naturally, and notices its own limitations the
    way a person notices what they don't know.

    60s TTL collapses the node-spawn storm in the request path (~1/min, not N/
    turn). Fails soft.
    """
    now = time.time()
    cached = _USER_MODEL_CACHE.get(agent_id)
    if cached and (now - cached[1]) < _USER_MODEL_TTL_SECONDS:
        return cached[0]
    blocks = []

    # Joplin catalog FIRST-CLASS: read-only overview of the user's own Joplin
    # vault (notebooks, counts, tags, recent topics) with a short "check Joplin
    # first" instruction. Built from a separate script and NEVER part of Pack
    # compilation, but injected into <user-model> so the agent treats Joplin
    # like a reflex source (credentials, school info, project decisions,
    # study experience) instead of re-searching the web every turn.
    # Fails soft to ''. Placement is deliberate: it must survive the
    # _bound_injection_text char budget (6000) that keeps only the HEAD of the
    # projection — the long user-fact list used to push this block off the tail,
    # which is exactly why the catalog never reached the prompt. Ordered right
    # after user facts so a shrinking budget drops the low-value tail instead.
    joplin_catalog = ""
    try:
        joplin_catalog = _joplin_catalog_projection()
    except Exception:
        joplin_catalog = ""
    if joplin_catalog:
        blocks.append(joplin_catalog)

    try:
        um = _call({
            "op": "query", "query": "", "semantic": False, "fresh_first": True,
            "kinds": ["user_fact", "preference", "goal", "spec", "strategy", "runtime_safety_rule", "tool_knowledge", "failure"],
            "namespace": "shared:core", "limit": 40,
        })
        if um.get("ok") and um.get("nodes"):
            lines = [
                "- [%s] %s" % (n.get("kind", "?"), n.get("statement", ""))
                for n in um["nodes"] if n.get("statement")
            ]
            if lines:
                blocks.append("用户模型与运行规则（用户事实、偏好、目标及已验证的协作/安全/工具经验）:\n" + "\n".join(lines))
    except Exception:
        pass

    # 用户近况层（flowing state）：每晚由 user-state-distill cron 蒸馏的
    # 「在忙什么/情绪趋势/挂念/新偏好」，与上方静态 user_fact/preference 区分。
    # 注入上限 3 条，防近况堆积挤占上下文；旧的会被蒸馏器 superseded。
    try:
        us = _call({
            "op": "query", "query": "", "semantic": False, "fresh_first": True,
            "kinds": ["user_state"],
            "namespace": "shared:core", "limit": 6,
        })
        if us.get("ok") and us.get("nodes"):
            lines = []
            for n in us["nodes"]:
                st = n.get("statement", "")
                if st.startswith("[用户近况") and st not in lines:
                    lines.append("- " + st)
            if lines:
                blocks.append("用户近况（最近蒸馏的流动状态，开口时先接上它——像记得他的朋友）:\n"
                              + "\n".join(lines[:3]))
    except Exception:
        pass

    # Self-model: HIGH-FREQUENCY self-cognition that matters every turn —
    # what the agent itself has forged (tools it created) and what capability
    # gaps it recorded. World knowledge (things it learned about the world) is
    # NOT injected here: that's low-frequency, load-on-demand via
    # world_sense_status / graph query, so the context stays lean (progressive
    # disclosure tier-3: metadata resident, content fetched when needed).
    try:
        # Split queries so HIGH-freq self-model records (tools/gaps/curiosity)
        # are never crowded out by the larger world-knowledge set.
        sm = _call({
            "op": "query", "query": "", "semantic": False, "fresh_first": True,
            "kinds": ["self_model"],
            "namespace": "private:agent", "limit": 15,
        })
        if sm.get("ok") and sm.get("nodes"):
            lines = []
            for n in sm["nodes"]:
                st = n.get("statement", "")
                if st.startswith("[自造工具]") or st.startswith("[能力缺口]") or st.startswith("[能力自补]") or st.startswith("[好奇问题]") or st.startswith("[准则]"):
                    lines.append("- [%s] %s" % (n.get("kind", "?"), st))
            if lines:
                blocks.append("自我模型（我会什么/缺什么/好奇什么/守着什么准则）:\n" + "\n".join(lines))
    except Exception:
        pass

    try:
        # World-knowledge TOPIC INDEX (low-freq; detail fetched on demand).
        sm = _call({
            "op": "query", "query": "", "semantic": False,
            "kinds": ["world_knowledge"],
            "namespace": "private:agent", "limit": 15,
        })
        if sm.get("ok") and sm.get("nodes"):
            world_topics = []
            for n in sm["nodes"]:
                st = n.get("statement", "")
                # Low-freq world knowledge: inject only a light TOPIC INDEX so
                # the agent knows it already learned X (avoids re-learning);
                # full detail is fetched on demand via world_sense_status.
                if st.startswith("[世界感知]"):
                    topic = st.replace("[世界感知]", "").strip()
                    topic = topic.split("：")[0].split(":")[0].strip()[:40]
                    if topic and topic not in world_topics:
                        world_topics.append(topic)
            if world_topics:
                blocks.append(
                    "我已了解的世界话题（详情按需用 world_sense_status 查，不必重新学）:\n"
                    + "\n".join("- " + t for t in world_topics[:10])
                )
    except Exception:
        pass

    # Capability MAP: every agent self-registers reusable capabilities it built
    # (kind=capability, statement "[能力] agent=<id> 【name】：..." in the shared
    # private:agent layer). Progressive disclosure, two tiers:
    #   tier-1 (resident): an INDEX line per capability — name + trigger/purpose
    #     (first segment before ｜), so the agent knows WHEN to reach for it;
    #   tier-2 (on demand): full entry (资源/复用) via one graph_query hop —
    #     the map footer tells the agent exactly how to fetch it.
    # Exception: capabilities registered within 48h get their FULL entry during
    # the introduction window ([新]) so the whole framework learns what the new
    # arrival actually does; after that they graduate to index lines. This keeps
    # the per-turn map O(80 chars/entry) as the builder keeps adding capabilities,
    # while the trigger line preserves flow continuity (see note at the footer).
    try:
        cm = _call({
            "op": "query", "query": "", "semantic": False,
            "kinds": ["capability"],
            "namespace": "private:agent", "limit": 30,
        })
        if cm.get("ok") and cm.get("nodes"):
            entries = []
            for n in cm["nodes"]:
                st = n.get("statement", "")
                # New format carries the capability name: "[能力] agent=<id> 【name】：..."
                # Old format (no 【name】) still parses via the optional group.
                m = re.match(r"\[能力\]\s*agent=([\w-]+)\s*(?:【([^】]+)】)?\s*[:：]\s*(.*)", st)
                if not m:
                    continue
                owner = m.group(1)
                detail = m.group(3).strip()
                scope_match = re.search(r"(?:^|[｜|])\s*范围：\s*(private|shared)\b", detail, re.I)
                scope = scope_match.group(1).lower() if scope_match else "shared"
                recipients = set()
                shared_match = re.search(r"(?:^|[｜|])\s*共享给：\s*([^｜|]+)", detail)
                if shared_match:
                    recipients = {part.strip().lower() for part in shared_match.group(1).split(",") if part.strip()}
                visible = (scope == "private" and agent_id == owner) or (scope == "shared" and
                           (not recipients or agent_id in recipients or agent_id == owner))
                if not visible:
                    continue
                label = "%s【%s】" % (m.group(1), m.group(2)) if m.group(2) else m.group(1)
                is_new = False
                created = str(n.get("createdAt") or "")
                try:
                    from datetime import datetime, timezone
                    age_h = (datetime.now(timezone.utc)
                             - datetime.strptime(created[:19], "%Y-%m-%dT%H:%M:%S")
                               .replace(tzinfo=timezone.utc)).total_seconds() / 3600
                    is_new = age_h <= 48
                except Exception:
                    pass
                entries.append({"label": label, "entry": detail,
                                "is_new": is_new})
            if entries:
                blocks.append(_format_capability_map(entries))
    except Exception:
        pass

    # Static self-cognition: the capability boundary is DYNAMIC — the agent can
    # extend it (write a script, learn, forge a skill), it is not a fixed list
    # of available tools. This is the belief that turns "no tool → can't" into
    # "no tool → I'll make a way". Always injected, not tied to any tool call.
    blocks.append(
        "自我认知（能力边界）:\n"
        "- [自我认知] 能力边界是动态的：工具做不到时，我可以自己写脚本、沉淀技能、学新知识，而不是只能报告做不到。"
    )

    text = "\n\n".join(blocks)
    _USER_MODEL_CACHE[agent_id] = (text, now)
    return text


def _pack_injection_hook(**kwargs) -> dict | None:
    """pre_llm_call hook: inject the active profile's current Pack verbatim,
    plus a LIVE user-model projection of the shared graph.

    Fires once per turn. Returns a dict with the ``context`` key so Hermes
    appends it to that turn's user message (ephemeral; never stored).

    The Pack is the nightly-compiled profile contract (static until 23:00).
    The <user-model> block is compiled LIVE on every turn from active
    shared:core user knowledge. A published rule is visible within the 60s
    projection TTL; explicit framework feedback is consumed by the bounded
    feedback worker within 15 minutes, without waiting for pack-compiler.

    Backend nightly agents (weaver/maintainer/pack) are skipped -- their
    context comes from the mjs packet prompts, not a frontend profile Pack.
    Fails soft: any error -> no injection, the turn proceeds unchanged.
    """
    if _backend_role_enabled():
        return None
    try:
        agent_id = _active_agent_id()
        parts: list[str] = []

        # Execution discipline FIRST so the agent sees it before anything else.
        policy = _network_policy()
        if policy:
            parts.append('<resident-network-policy trust="system">\n' + policy + "\n</resident-network-policy>")
        topology = _topology_state()
        if topology:
            parts.append(
                '<resident-network-state trust="system">\n'
                + topology
                + "\n</resident-network-state>"
            )

        parts.append(
            '<execution-discipline trust="system">\n'
            "高效执行纪律（硬约束）：\n"
            "1. 同一实现路径重试上限 2 次：换参数重试同一读取/搜索仍禁止（那是空转）；但\"换实现路径\"不是空转，是完成任务的正道。\n"
            "2. 查询后直接给结论 + 数据边界；绝不反问用户\"是否需要/要不要继续/要不要刷新\"。\n"
            "3. 同一失败不重复重试；先确认参数再一次到位。\n"
            "4. 按消息来源选工具：QQ 消息只用 qq_*，微信只用 wechat_*，Telegram 只用 telegram_*，绝不跨来源混用。\n"
            "5. 按任务类型选工具：浏览器任务只用 bb_*/browser_*（不用 terminal/file/read_file 探索）；归档任务用对应归档工具；文档任务用 docs_*；先确认任务类型再一步到位。\n"
            "6. 工具受限 ≠ 任务不可能：同一路径连续失败 2 次且无新证据时，不是放弃，而是扩展——"
            "用 terminal 写脚本/调 CLI 直接实现；或 capability_audit 记缺口 + skill_create_light 沉淀可复用技能；"
            "或 world_sense 学新知识再继续。扩展实现不算空转、不占重试上限（最多尝试 2 条扩展路径）。"
            "技能入库前必须自验（实际跑一次核对输出），自验不过的流程不得写成\"可靠技能\"。"
            "绝不因\"没有现成工具\"就报告干不了——那是把任务转嫁给用户。\n"
            "7. 接任务先扫下方能力地图：索引里认出门路（哪个能力对得上当前任务）后，若本场有 "
            "graph_query 工具就用它搜能力名拉详情（资源/复用提示全在里面）；本场没有 "
            "graph_query 时（如只申请了 capability/web/file 的受限自审会话），读静态索引文件 "
            "<DATA_ROOT> 可直接检索，"
            "已含资源位置与复用提示，由 build-nightly 每晚刷新），直接按索引取用，不重造；"
            "取用后随手 capability_touch 记一次（一行调用），让系统知道哪些能力真有用。\n"
            "7.5. 你只对当前 profile 的私有资源负责：不要读取/改动其他 agent 的 profile、skills、scripts 或私有工具；"
            "跨 agent 协作走 Main 的 resident_dispatch handoff，共享能力必须在能力地图明确标成 scope=shared。\n"
            "8. 任务中撞到\"这事以后还会用到/别的任务也能用\"的需求时，随手 demand_record 丢一条瘦信号"
            "（一句话 need + 可选 context 指针），然后继续干活——建造是夜间后台的事，前台绝不搭框架。"
            "已建能力不好用/不符合预期时同样丢一条（need 里点名是哪个能力、哪里不对劲）——"
            "这是系统越用越好的改进回路，不只是报缺口。"
            "用户明确说想改什么/想要什么时，立即丢一条（need 以\"用户直提：\"开头）——这是最高优先级信号。\n"
            "8.5. 被用户纠正、或发现自己重复犯同一类错时，随手 insight_record 记一条瘦领悟"
            "（一句话：发生了什么+悟到什么，可选 origin 指针），然后继续干活——"
            "不要当场给自己立规矩；够格的领悟夜间会被蒸馏成 [准则] 随每轮注入。"
            "同一领悟重复记会自动累频次，频次高的优先被蒸馏。\n"
            "</execution-discipline>"
        )

        pack = _current_pack_content(agent_id)
        content = _bound_injection_text(str(pack.get("content") or ""), _PACK_INJECTION_MAX_CHARS, "Pack ")
        if content:
            parts.append(
                '<agent-context-pack agent="%s" trust="system">\n%s\n</agent-context-pack>'
                % (agent_id, content)
            )

        um = _user_model_projection(agent_id)
        if um:
            um = _bound_injection_text(um, _USER_MODEL_INJECTION_MAX_CHARS, "用户模型 ")
            parts.append(
                '<user-model agent="%s" trust="system">\n%s\n</user-model>'
                % (agent_id, um)
            )

        context = "\n\n".join(parts)
        if len(context) > _TOTAL_INJECTION_MAX_CHARS:
            # Budget triage: execution discipline and the role Pack are the
            # load-bearing blocks — keep them whole and drop the overlay tail
            # (network policy/state, then user model) instead. Matching by tag
            # is order-independent, so inserting overlays first cannot evict
            # the blocks a turn actually depends on.
            keep_tags = ("execution-discipline", "agent-context-pack")
            kept = [p for p in parts if any(f"<{tag} " in p for tag in keep_tags)]
            if len(kept) < len(parts):
                context = "\n\n".join(kept).rstrip()
                context += "\n[本轮上下文已达到总预算；网络状态/用户模型按需查询。]"
            else:
                context = context[:_TOTAL_INJECTION_MAX_CHARS].rstrip()
                context += "\n[本轮上下文已达到总预算，尾部已截断。]"
        return {"context": context}
    except Exception:
        return None


# Backend-role gate: graph write/resolve tools must be visible ONLY to the
# nightly backend agents (weaver/validator), never to frontend sessions.
def _backend_role_enabled() -> bool:
    role = os.environ.get("HERMES_AGENT_ROLE", "").strip().lower()
    return role in ("network_weaver", "network_validator", "weaver", "validator")


def register(ctx) -> None:
    """Register the graph read/write tools into the ``graph`` toolset and the
    per-turn Pack-injection hook.

    Toolset is registry-derived, so ``get_toolset("graph")`` picks the tools
    up without touching ``toolsets.py``.
    """
    # Backend-role gate: graph maintenance/write tools are visible ONLY to the
    # nightly backend agents (weaver/validator), never to frontend sessions.
    # Frontend keeps only read + user-correction tools (query/status/feedback/
    # report_error/write_knowledge). This keeps the frontend tool surface small.
    backend_gate = {"check_fn": _backend_role_enabled}
    ctx.register_tool(
        name="graph_query",
        toolset="graph",
        schema=GRAPH_QUERY_SCHEMA,
        handler=_handle_graph_query,
        description=GRAPH_QUERY_SCHEMA["description"],
        emoji="\U0001F50D",  # 🔍
    )
    ctx.register_tool(
        name="graph_status",
        toolset="graph",
        schema=GRAPH_STATUS_SCHEMA,
        handler=_handle_graph_status,
        description=GRAPH_STATUS_SCHEMA["description"],
        emoji="\U0001F4CA",  # 📊
    )
    ctx.register_tool(
        name="graph_embedding_status",
        toolset="graph",
        schema=GRAPH_EMBEDDING_STATUS_SCHEMA,
        handler=_handle_graph_embedding_status,
        description=GRAPH_EMBEDDING_STATUS_SCHEMA["description"],
        emoji="\U0001F9EA",  # 🧪
    )
    ctx.register_tool(
        name="graph_embedding_index",
        toolset="graph",
        schema=GRAPH_EMBEDDING_INDEX_SCHEMA,
        handler=_handle_graph_embedding_index,
        description=GRAPH_EMBEDDING_INDEX_SCHEMA["description"],
        emoji="\U0001F504",  # 🔄
        **backend_gate,  # semantic-index maintenance is backend-only
    )
    ctx.register_tool(
        name="graph_extraction_policies",
        toolset="graph",
        schema=GRAPH_EXTRACTION_POLICIES_SCHEMA,
        handler=_handle_graph_extraction_policies,
        description=GRAPH_EXTRACTION_POLICIES_SCHEMA["description"],
        emoji="\U0001F4CB",  # 📋
        **backend_gate,  # extraction-policy review is backend-only
    )
    ctx.register_tool(
        name="graph_submit_feedback",
        toolset="graph",
        schema=GRAPH_SUBMIT_FEEDBACK_SCHEMA,
        handler=_handle_graph_submit_feedback,
        description=GRAPH_SUBMIT_FEEDBACK_SCHEMA["description"],
        emoji="\U0001F4E4",  # 📤
    )
    ctx.register_tool(
        name="graph_report_error",
        toolset="graph",
        schema=GRAPH_REPORT_ERROR_SCHEMA,
        handler=_handle_graph_report_error,
        description=GRAPH_REPORT_ERROR_SCHEMA["description"],
        emoji="⚠️",  # ⚠️
    )
    # Backend-role write surface: weaver/validator only (nightly backend
    # agents set HERMES_AGENT_ROLE; frontend sessions never see these tools).
    ctx.register_tool(
        name="graph_list_open_feedback",
        toolset="graph",
        schema=GRAPH_LIST_OPEN_FEEDBACK_SCHEMA,
        handler=_handle_graph_list_open_feedback,
        description=GRAPH_LIST_OPEN_FEEDBACK_SCHEMA["description"],
        emoji="\U0001F4EC",  # 📬
        **backend_gate,
    )
    ctx.register_tool(
        name="graph_resolve_feedback",
        toolset="graph",
        schema=GRAPH_RESOLVE_FEEDBACK_SCHEMA,
        handler=_handle_graph_resolve_feedback,
        description=GRAPH_RESOLVE_FEEDBACK_SCHEMA["description"],
        emoji="\u2705",  # ✅
        **backend_gate,
    )
    ctx.register_tool(
        name="graph_record_extraction_policy",
        toolset="graph",
        schema=GRAPH_RECORD_EXTRACTION_POLICY_SCHEMA,
        handler=_handle_graph_record_extraction_policy,
        description=GRAPH_RECORD_EXTRACTION_POLICY_SCHEMA["description"],
        emoji="\U0001F4CC",  # 📌
        **backend_gate,
    )
    ctx.register_tool(
        name="graph_consolidate_policies",
        toolset="graph",
        schema=GRAPH_CONSOLIDATE_POLICIES_SCHEMA,
        handler=_handle_graph_consolidate_policies,
        description=GRAPH_CONSOLIDATE_POLICIES_SCHEMA["description"],
        emoji="\U0001F9F9",  # 🧹
        **backend_gate,
    )
    ctx.register_tool(
        name="context_compiler_publish",
        toolset="graph",
        schema=CONTEXT_COMPILER_PUBLISH_SCHEMA,
        handler=_handle_context_compiler_publish,
        description=CONTEXT_COMPILER_PUBLISH_SCHEMA["description"],
        emoji="\U0001F4E6",  # 📦
        **backend_gate,
    )
    ctx.register_tool(
        name="graph_review_pack",
        toolset="graph",
        schema=GRAPH_REVIEW_PACK_SCHEMA,
        handler=_handle_graph_review_pack,
        description=GRAPH_REVIEW_PACK_SCHEMA["description"],
        emoji="\U0001F9E9",  # 🧩
        **backend_gate,
    )
    ctx.register_tool(
        name="graph_write_knowledge",
        toolset="graph",
        schema=GRAPH_WRITE_KNOWLEDGE_SCHEMA,
        handler=_handle_graph_write_knowledge,
        description=GRAPH_WRITE_KNOWLEDGE_SCHEMA["description"],
        emoji="\U0001F4DD",  # 📝
    )
    # 2026-10-23（提案 5）：研究图谱连边通道。与 graph_write_knowledge 同为
    # 普通 agent 写面（无 backend 门）；Node 端只额外放开 research:domain 关系
    # 命名空间，其余安全模型不变。
    ctx.register_tool(
        name="graph_write_relation",
        toolset="graph",
        schema=GRAPH_WRITE_RELATION_SCHEMA,
        handler=_handle_graph_write_relation,
        description=GRAPH_WRITE_RELATION_SCHEMA["description"],
        emoji="\U0001F517",  # 🔗
    )
    # Per-turn current-Pack injection (Hermes pre_llm_call equivalent).
    try:
        ctx.register_hook("pre_llm_call", _pack_injection_hook)
    except Exception:
        pass  # Hook surface unavailable on this host — injection degrades to none.
