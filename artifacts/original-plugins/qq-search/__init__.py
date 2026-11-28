"""QQ archive plugin — thin adapters over the existing qq-archive query script.

Extends the original ``qq_search`` with the symmetric QQ surface (session
directory, latest messages, time-bounded reads, freshness/health, bounded
refresh) so Social can treat QQ and WeChat symmetrically. The real query logic
lives in ``qq_query.py`` (untouched); this module only bridges the Hermes tool
registry to that script via subprocess.
"""

from __future__ import annotations

import json
import subprocess

QQ_QUERY_SCRIPT = r"<DATA_ROOT>"
QQ_QUERY_PYTHON = r"<DATA_ROOT>"


def _run_qq(args: list, timeout: int = 90) -> dict:
    try:
        proc = subprocess.run(
            [QQ_QUERY_PYTHON, QQ_QUERY_SCRIPT, *args],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except subprocess.TimeoutExpired:
        return {"error": "qq_query.py timed out"}
    except Exception as exc:
        return {"error": f"failed to run qq_query.py: {exc}"}
    if proc.returncode != 0:
        return {"error": f"qq_query.py exited {proc.returncode}: {(proc.stderr or '')[:300]}"}
    try:
        return json.loads(proc.stdout or "{}")
    except ValueError:
        return {"error": "qq_query.py returned non-JSON"}


def _ok(payload: dict) -> str:
    if "error" in payload:
        return json.dumps({"ok": False, "error": payload["error"]}, ensure_ascii=False)
    return json.dumps(payload, ensure_ascii=False, default=str)


# ---------------------------------------------------------------- handlers

def _handle_qq_search(args: dict, **kw) -> str:
    query = str(args.get("query", "")).strip()
    if not query:
        return json.dumps({"error": "query is required"}, ensure_ascii=False)
    limit = int(args.get("limit") or kw.get("limit") or 3)
    cmd = ["search", "--query", query, "--limit", str(limit)]
    if args.get("semantic"):
        cmd.append("--semantic")
    payload = _run_qq(cmd)
    if not payload.get("ok"):
        # 查询失败（超时/非零退出/非 JSON）必须把 error 带出去，否则模型会把
        # 系统故障当成「归档里没有相关消息」向用户编造答案。
        return json.dumps({"ok": False, "query": query,
                           "error": payload.get("error") or "qq_query.py returned no result"},
                          ensure_ascii=False)
    messages = []
    for msg in (payload.get("messages") or []):
        messages.append({
            "sender": msg.get("senderDisplayName", ""),
            "contact": (msg.get("entity") or {}).get("displayName", ""),
            "source": msg.get("source", ""),
            "time": msg.get("timestamp", ""),
            "text": msg.get("evidence", ""),
        })
    return json.dumps({"ok": True, "query": query,
                       "count": len(messages), "messages": messages}, ensure_ascii=False)


def _handle_qq_status(args: dict, **kw) -> str:
    """Archive freshness / health. Returns ok, last sync, readable range."""
    payload = _run_qq(["status"])
    quality = payload.get("quality") if isinstance(payload, dict) else None
    if isinstance(quality, dict) and quality.get("status") == "degraded":
        payload = {**payload, "ok": False, "error": "QQ archive content is degraded", "quality": quality}
    return _ok(payload)


def _handle_qq_groups(args: dict, **kw) -> str:
    """Session directory (groups). Optional name filter, source, limit."""
    cmd = ["groups"]
    if args.get("query_filter"):
        cmd += ["--query", str(args["query_filter"])]
    if args.get("source"):
        cmd += ["--source", str(args["source"])]
    cmd += ["--limit", str(int(args.get("limit") or 100))]
    return _ok(_run_qq(cmd))


def _handle_qq_contacts(args: dict, **kw) -> str:
    cmd = ["contacts"]
    if args.get("query_filter"):
        cmd += ["--query", str(args["query_filter"])]
    cmd += ["--limit", str(int(args.get("limit") or 100))]
    return _ok(_run_qq(cmd))


def _handle_qq_latest(args: dict, **kw) -> str:
    """Latest messages for exactly one target (group OR contact)."""
    group = args.get("group")
    contact = args.get("contact")
    if bool(group) == bool(contact):
        return json.dumps({
            "ok": False,
            "error": "qq_latest 必须且只能指定一个目标：group（群名/ID）或 contact（联系人），不能都空也不能都传。先查 qq_groups/qq_contacts 得到目标。",
        }, ensure_ascii=False)
    cmd = ["latest", "--limit", str(int(args.get("limit") or 20))]
    if group:
        cmd += ["--group", str(group)]
    if contact:
        cmd += ["--contact", str(contact)]
    if args.get("source"):
        cmd += ["--source", str(args["source"])]
    return _ok(_run_qq(cmd))


def _handle_qq_recent(args: dict, **kw) -> str:
    """Recent messages in a time window (after/before ISO)."""
    cmd = ["recent", "--limit", str(int(args.get("limit") or 20))]
    if args.get("after"):
        cmd += ["--after", str(args["after"])]
    if args.get("before"):
        cmd += ["--before", str(args["before"])]
    if args.get("group"):
        cmd += ["--group", str(args["group"])]
    if args.get("source"):
        cmd += ["--source", str(args["source"])]
    return _ok(_run_qq(cmd))


def _handle_qq_stats(args: dict, **kw) -> str:
    return _ok(_run_qq(["stats"]))


def _handle_qq_refresh(args: dict, **kw) -> str:
    """Bounded refresh of the QQ archive (target-scoped, confirm flag)."""
    return _ok(_run_qq(["refresh", "--confirm-local-refresh"], timeout=180))


# ---------------------------------------------------------------- schemas

def _s(props: dict, required: list | None = None, desc: str = "") -> dict:
    # OpenAI function-calling shape: the JSON Schema body must be under
    # "parameters" — a bare {properties, required} schema leaves the model
    # without any parameter definitions and it then sends empty args {}.
    return {"description": desc,
            "parameters": {"type": "object", "properties": props, "required": required or []}}


_SCHEMAS = {
    "qq_search": _s({
        "query": {"type": "string", "description": "关键词"},
        "limit": {"type": "integer", "default": 3},
        "semantic": {"type": "boolean", "default": False,
                     "description": "合并 bge-m3 语义向量检索（近似语义匹配，非仅关键词）。会调用 embedding provider，耗时略长。"},
    }, ["query"], "仅搜索 QQ 归档消息（微信消息必须用 wechat_search/wechat_messages，Telegram 用 telegram_*，禁止跨来源混用）"),
    "qq_status": _s({}, [], "QQ 归档健康/新鲜度：ok、最后同步、可读范围"),
    "qq_groups": _s({
        "query_filter": {"type": "string", "description": "按名称过滤会话"},
        "source": {"type": "string", "enum": ["group", "c2c"]},
        "limit": {"type": "integer", "default": 100},
    }, [], "QQ 会话目录（群/联系人）"),
    "qq_contacts": _s({
        "query_filter": {"type": "string"},
        "limit": {"type": "integer", "default": 100},
    }, [], "QQ 联系人目录"),
    "qq_latest": _s({
        "limit": {"type": "integer", "default": 20},
        "source": {"type": "string", "enum": ["group", "c2c"]},
        "group": {"type": "string", "description": "指定群名/ID，读取其最新消息"},
        "contact": {"type": "string", "description": "指定联系人，读取其最新消息"},
    }, [], "QQ 最新消息。必须且只能传 group（群）或 contact（联系人）之一，否则后端报错。"),
    "qq_recent": _s({
        "limit": {"type": "integer", "default": 20},
        "after": {"type": "string", "description": "时间起点，ISO 格式如 '2026-08-14 00:00' 或 '2026-08-14T00:00:00+08:00'（含）"},
        "before": {"type": "string", "description": "时间终点，ISO 格式同上（含）"},
        "group": {"type": "string", "description": "限定群名/ID，必填时返回该群时间窗消息"},
        "contact": {"type": "string", "description": "限定联系人"},
        "source": {"type": "string", "enum": ["group", "c2c"]},
    }, [], "QQ 时间范围消息读取（after/before 为 ISO 时间；注意本机 QQ 正文只解析到 8-02，之后多为元数据）"),
    "qq_stats": _s({}, [], "QQ 归档统计"),
    "qq_refresh": _s({}, [], "限定刷新 QQ 归档（目标范围内）"),
}

_HANDLERS = {
    "qq_search": _handle_qq_search,
    "qq_status": _handle_qq_status,
    "qq_groups": _handle_qq_groups,
    "qq_contacts": _handle_qq_contacts,
    "qq_latest": _handle_qq_latest,
    "qq_recent": _handle_qq_recent,
    "qq_stats": _handle_qq_stats,
    "qq_refresh": _handle_qq_refresh,
}


def register(ctx) -> None:
    for name, schema in _SCHEMAS.items():
        ctx.register_tool(
            name=name,
            toolset="qq",
            schema=schema,
            handler=_HANDLERS[name],
            description=schema.get("description", ""),
            emoji="\U0001F4AC",
        )
