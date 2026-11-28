"""Resident social archive query plugin — thin adapters over existing query scripts.

Migration PoC (batch 1): proves "plug in existing external tools" at scale.
No query logic is rewritten. Each tool shells out to the existing archive
query script (wechat_query.py / telegram_query.py) via subprocess and returns
slimmed JSON (sender / time / text / contact / source) for the model.

QQ is intentionally NOT registered here — the qq-search plugin already owns it.
Graph (resident-profiles) is deferred to a later batch.
"""

from __future__ import annotations

import json
import sqlite3
import subprocess

# Existing assets — reused as-is, never rewritten.
WECHAT_QUERY_SCRIPT = r"<DATA_ROOT>"
WECHAT_QUERY_PYTHON = r"<DATA_ROOT>"

TELEGRAM_QUERY_SCRIPT = r"<DATA_ROOT>"
TELEGRAM_QUERY_PYTHON = r"<DATA_ROOT>"

_SUBPROCESS_FLAGS = getattr(subprocess, "CREATE_NO_WINDOW", 0)

# Media export assets (media_export.py: on-demand media decryption/export)
MEDIA_EXPORT_SCRIPT = r"<DATA_ROOT>"
MEDIA_EXPORT_PYTHON = r"<DATA_ROOT>"


# ---------------------------------------------------------------------------
# Shared subprocess plumbing
# ---------------------------------------------------------------------------


def _run(python: str, script: str, argv: list[str], timeout: int):
    """Run one archive query script; returns (returncode, stdout, stderr)."""
    try:
        proc = subprocess.run(
            [python, script, *argv],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            creationflags=_SUBPROCESS_FLAGS,
        )
    except subprocess.TimeoutExpired:
        return -1, "", "timed out after %ds" % timeout
    except Exception as exc:  # pragma: no cover - defensive
        return -2, "", "failed to run script: %s" % exc
    return proc.returncode, proc.stdout or "", proc.stderr or ""


def _parse(python: str, script: str, argv: list[str], timeout: int) -> dict:
    """Run a script and parse its JSON payload, or return an {ok:false} dict."""
    code, stdout, stderr = _run(python, script, argv, timeout)
    if code < 0:
        return {"ok": False, "error": stderr or "subprocess error"}
    try:
        payload = json.loads(stdout or "{}")
    except ValueError as exc:
        return {
            "ok": False,
            "error": "script returned non-JSON: %s" % exc,
            "stderr": (stderr or "")[:300],
        }
    if not isinstance(payload, dict):
        return {"ok": False, "error": "script returned a non-object JSON value"}
    if code != 0:
        return {
            "ok": False,
            "error": payload.get("error") or "script exited with code %d" % code,
            "stderr": (stderr or "")[:300],
        }
    return payload


def _err(message: str) -> str:
    return json.dumps({"ok": False, "error": message}, ensure_ascii=False)


def _int_arg(args: dict, key: str, default: int) -> int:
    try:
        return int(args.get(key, default) or default)
    except (TypeError, ValueError):
        return default


def _str_arg(args: dict, *keys: str) -> str:
    for key in keys:
        value = str(args.get(key, "") or "").strip()
        if value:
            return value
    return ""


# ---------------------------------------------------------------------------
# Slimming helpers
# ---------------------------------------------------------------------------


def _wechat_message_slim(msg: dict) -> dict:
    source = msg.get("source") or {}
    kind = source.get("kind") if isinstance(source, dict) else str(source)
    return {
        "sender": msg.get("sender", ""),
        "time": msg.get("time", ""),
        "text": msg.get("content", ""),
        "contact": msg.get("displayName", ""),
        "source": kind or "wechat-local-archive",
    }


def _wechat_entities_slim(entities: list) -> list:
    slim = []
    for ent in entities:
        if not isinstance(ent, dict):
            continue
        slim.append(
            {
                "contact": ent.get("displayName", ""),
                "entity": ent.get("entity", ""),
                "entityRef": ent.get("entityRef", ""),
                "entityType": ent.get("entityType", "") or ent.get("entity_type", ""),
            }
        )
    return slim


def _telegram_message_slim(msg: dict) -> dict:
    return {
        "sender": msg.get("sender", ""),
        "time": msg.get("time", ""),
        "text": msg.get("text", ""),
        "contact": msg.get("chat", ""),
        "source": "telegram-local-archive",
    }


def _telegram_sessions_slim(sessions: list) -> list:
    slim = []
    for sess in sessions:
        if not isinstance(sess, dict):
            continue
        slim.append(
            {
                "contact": sess.get("title", ""),
                "username": sess.get("username", ""),
                "type": sess.get("type", ""),
                "unreadCount": sess.get("unreadCount", 0),
                "lastMessageAt": sess.get("lastMessageAt", ""),
            }
        )
    return slim


# ---------------------------------------------------------------------------
# WeChat tools (wechat toolset) — wechat_query.py
# ---------------------------------------------------------------------------

MEDIA_EXPORT_SCHEMA = {
    "name": "media_export",
    "description": (
        "按需导出聊天媒体文件（图片/视频/语音/文件）。微信图片会实时解密 "
        "(密钥过期自动从微信进程重新提取)；微信视频/文件与 QQ 全部媒体为明文直接拷贝。"
        "输出到本地临时目录并返回文件路径清单，agent 可据此读取内容。"
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "platform": {
                "type": "string",
                "enum": ["wechat", "qq"],
                "description": "平台：wechat（微信）或 qq（QQ）",
            },
            "kind": {
                "type": "string",
                "enum": ["image", "video", "audio", "file", "all", "images", "media"],
                "description": "媒体类型：image 图片、video 视频、audio 语音、file 文件、all 全部；images/media 为旧兼容值",
            },
            "conversation": {
                "type": "string",
                "description": "会话标识：微信为 username（如 43431451126@chatroom 或 wxid_xxx）；QQ 为群号/会话 id",
            },
            "limit": {"type": "integer", "description": "最多导出条数（默认 10）"},
            "since": {"type": "integer", "description": "起始 Unix 时间戳（默认不限）"},
            "until": {"type": "integer", "description": "结束 Unix 时间戳（默认不限）"},
        },
        "required": ["platform", "conversation"],
    },
}

# Stable foreground name for the on-demand surface.  Keep media_export below
# as a compatibility alias for cached sessions and older profiles.
SOCIAL_MEDIA_SCHEMA = dict(MEDIA_EXPORT_SCHEMA)
SOCIAL_MEDIA_SCHEMA["name"] = "social_media"
SOCIAL_MEDIA_SCHEMA["description"] = (
    "按需读取单个已解析会话的指定媒体类型。必须明确 platform、conversation 和 kind；"
    "kind 只能是 image/video/audio/file/all。文本归档工具不会自动触发媒体导出。"
)
SOCIAL_MEDIA_SCHEMA["parameters"] = dict(MEDIA_EXPORT_SCHEMA["parameters"])
SOCIAL_MEDIA_SCHEMA["parameters"]["required"] = ["platform", "conversation", "kind"]


WECHAT_SEARCH_SCHEMA = {
    "name": "wechat_search",
    "description": (
        "Search archived WeChat messages for a keyword. When the named "
        "conversation is not archived yet, a bounded recent tail is captured "
        "first (auto-capture). Returns matching messages with sender, "
        "conversation contact, timestamp, and matched text."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "query": {"type": "string", "description": "Search keyword(s) to match against WeChat messages."},
            "object": {"type": "string", "description": "Optional conversation name (display name or wechat:entity/… ref) to restrict the search to."},
            "limit": {"type": "integer", "description": "Maximum number of results to return (default 10).", "default": 10},
            "mode": {"type": "string", "enum": ["fuzzy", "exact"], "description": "Match mode: fuzzy (keyword/FTS, default) or exact string match.", "default": "fuzzy"},
            "semantic": {"type": "boolean", "description": "Merge semantic vector retrieval (bge-m3) into results when true. Best-effort.", "default": False},
            "time_start": {"type": "string", "description": "Earliest bound: ISO timestamp (e.g. 2026-01-01) or unix epoch seconds."},
            "time_end": {"type": "string", "description": "Latest bound: ISO timestamp (e.g. 2026-01-31) or unix epoch seconds."},
        },
        "required": ["query"],
    },
}

WECHAT_REFRESH_SCHEMA = {
    "name": "wechat_refresh",
    "description": (
        "Targeted incremental refresh of ONE WeChat conversation (decrypt + re-archive its "
        "recent messages). Use when wechat_messages returned a stale tail (user just sent new "
        "messages) and the tail must be current before answering."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "object": {"type": "string", "description": "Conversation display name or wechat:entity/… ref (required)."},
            "timeout": {"type": "integer", "description": "Decrypt/capture timeout seconds (default 180)."},
        },
        "required": ["object"],
    },
}

WECHAT_MESSAGES_SCHEMA = {
    "name": "wechat_messages",
    "description": (
        "Read recent archived messages from one WeChat conversation "
        "(display name or wechat:entity/… ref). Auto-captures a bounded tail "
        "if the conversation is not archived yet."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "object": {"type": "string", "description": "Conversation display name or wechat:entity/… ref (required)."},
            "limit": {"type": "integer", "description": "Maximum number of messages to return (default 20).", "default": 20},
            "time_start": {"type": "string", "description": "Earliest bound: ISO timestamp (e.g. 2026-01-01) or unix epoch seconds."},
            "time_end": {"type": "string", "description": "Latest bound: ISO timestamp (e.g. 2026-01-31) or unix epoch seconds."},
        },
        "required": ["object"],
    },
}

WECHAT_DIRECTORY_SCHEMA = {
    "name": "wechat_directory",
    "description": (
        "List readable WeChat contacts/groups from the maintained D: display-name "
        "directory. Returns contact, entity kind, and opaque entityRef to use as "
        "the object selector in wechat_search / wechat_messages."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "query": {"type": "string", "description": "Optional substring to filter contacts by display name."},
            "entity_type": {"type": "string", "enum": ["contact", "group", "official"], "description": "Optional kind filter."},
            "limit": {"type": "integer", "description": "Maximum number of entries to return (default 100).", "default": 100},
        },
    },
}


def _resolve_wechat_media_conversation(selector: str) -> tuple[str | None, str | None]:
    """Resolve a public WeChat selector to the source username required by media_export.py."""
    index_path = r"<DATA_ROOT>"
    try:
        conn = sqlite3.connect(f"file:{index_path}?mode=ro", uri=True)
        try:
            if selector.startswith("wechat:entity/"):
                row = conn.execute(
                    "SELECT username FROM entities WHERE entity_ref=?", (selector,)
                ).fetchone()
            else:
                rows = conn.execute(
                    "SELECT username FROM entities WHERE display_name=? COLLATE NOCASE "
                    "ORDER BY updated_at DESC LIMIT 2", (selector,)
                ).fetchall()
                if len(rows) > 1:
                    return None, "微信会话显示名有歧义，请先用 wechat_directory 解析 entityRef。"
                row = rows[0] if rows else conn.execute(
                    "SELECT username FROM entities WHERE username=?", (selector,)
                ).fetchone()
            if row:
                return str(row[0]), None
        finally:
            conn.close()
    except sqlite3.Error as exc:
        return None, f"微信归档目录不可读: {exc}"
    return None, "微信会话未在本地目录中解析；请先用 wechat_directory 定位会话。"


def _handle_media_export(args: dict, **kw) -> str:
    """media_export: 按需导出聊天媒体（微信图片解密/视频文件明文，QQ 全明文）"""
    platform = _str_arg(args, "platform").lower()
    conversation = _str_arg(args, "conversation")
    kind = _str_arg(args, "kind") or "image"
    kind = {"images": "image", "media": "all"}.get(kind, kind)
    limit = _int_arg(args, "limit", 10)
    since = _int_arg(args, "since", 0)
    until = _int_arg(args, "until", 0)
    if not conversation:
        return _err("conversation 必填（微信 username 或 QQ 会话 id）")
    if platform not in ("wechat", "qq"):
        return _err("platform 必须是 wechat 或 qq")
    resolved_conversation = conversation
    if platform == "wechat":
        resolved_conversation, resolve_error = _resolve_wechat_media_conversation(conversation)
        if resolve_error:
            return json.dumps(
                {"ok": False, "error_code": "conversation_not_resolved", "error": resolve_error,
                 "conversation": conversation}, ensure_ascii=False,
            )

    if platform == "wechat":
        cmd = "wechat-images" if kind == "image" else "wechat-media"
        argv = [cmd, resolved_conversation, "--limit", str(limit)]
        if since:
            argv += ["--since", str(since)]
        argv += ["--kind", kind]
        if until:
            argv += ["--until", str(until)]
    else:
        argv = ["qq-media", conversation, "--limit", str(limit)]
        if since:
            argv += ["--since", str(since)]
        argv += ["--kind", kind]
        if until:
            argv += ["--until", str(until)]

    result = _parse(MEDIA_EXPORT_PYTHON, MEDIA_EXPORT_SCRIPT, argv, timeout=240)
    if not result.get("ok"):
        return _err(str(result.get("error") or "media export failed"))
    # 精简返回：只留路径/类型/大小，避免塞满上下文
    slim_items = [
        {"type": it.get("type"), "path": it.get("path"),
         "size": it.get("size"), "time": it.get("time")}
        for it in result.get("items", [])
    ]
    return json.dumps(
        {"ok": True, "key_refreshed": bool(result.get("key_refreshed")),
         "conversation": conversation,
         "resolvedConversation": resolved_conversation if platform == "wechat" else conversation,
         "count": len(slim_items), "requestedKind": result.get("requestedKind", kind), "items": slim_items,
         "matchedMessages": result.get("matchedMessages", 0), "emptyReason": result.get("emptyReason")},
        ensure_ascii=False,
    )


def _handle_wechat_search(args: dict, **kw) -> str:
    query = str(args.get("query", "")).strip()
    if not query:
        return _err("query is required")
    # Uses the maintained local D: index (`indexed-search`) instead of the
    # live bridge `search`: the bridge's per-chat semantic search returns no
    # hits for chats whose messages only exist in the captured archive, while
    # indexed-search serves them (with auto-capture) and returns real messages.
    argv = ["indexed-search", query, "--limit", str(_int_arg(args, "limit", 10)), "--timeout", "30"]
    mode = str(args.get("mode", "fuzzy") or "fuzzy").strip()
    if mode == "exact":
        argv += ["--mode", "exact"]
    if args.get("semantic"):
        argv += ["--semantic"]
    obj = _str_arg(args, "object", "chat")
    if obj:
        argv += ["--chat", obj]
    start = _str_arg(args, "time_start")
    end = _str_arg(args, "time_end")
    if start:
        argv += ["--start", start]
    if end:
        argv += ["--end", end]
    payload = _parse(WECHAT_QUERY_PYTHON, WECHAT_QUERY_SCRIPT, argv, timeout=150)
    if not payload.get("ok"):
        return json.dumps(payload, ensure_ascii=False)
    hits = [_wechat_message_slim(m) for m in (payload.get("hits") or []) if isinstance(m, dict)]
    return json.dumps(
        {
            "ok": True,
            "query": query,
            "count": len(hits),
            "hits": hits,
            "autoCaptured": payload.get("autoCaptured", []),
        },
        ensure_ascii=False,
    )


def _handle_wechat_messages(args: dict, **kw) -> str:
    obj = _str_arg(args, "object", "chat")
    if not obj:
        return _err("object is required (conversation display name or wechat:entity/… ref)")
    argv = ["messages", obj, "--limit", str(_int_arg(args, "limit", 20)), "--timeout", "30"]
    start = _str_arg(args, "time_start")
    end = _str_arg(args, "time_end")
    if start:
        argv += ["--start", start]
    if end:
        argv += ["--end", end]
    payload = _parse(WECHAT_QUERY_PYTHON, WECHAT_QUERY_SCRIPT, argv, timeout=150)
    if not payload.get("ok"):
        return json.dumps(payload, ensure_ascii=False)
    messages = [_wechat_message_slim(m) for m in (payload.get("messages") or []) if isinstance(m, dict)]
    return json.dumps(
        {
            "ok": True,
            "object": obj,
            "count": len(messages),
            "messages": messages,
            "autoCaptured": payload.get("autoCaptured", []),
        },
        ensure_ascii=False,
    )


def _handle_wechat_refresh(args: dict, **kw) -> str:
    """node-6c5658ae：定向增量刷新单个微信会话（refresh --chat），补齐 wechat_messages
    读到陈旧尾部时无法主动同步的缺口。archive-refresh-30min 保持全量轮转兜底。"""
    obj = _str_arg(args, "object", "chat")
    if not obj:
        return _err("object is required (conversation display name or wechat:entity/… ref)")
    argv = ["refresh", "--chat", obj, "--timeout", str(_int_arg(args, "timeout", 180))]
    payload = _parse(WECHAT_QUERY_PYTHON, WECHAT_QUERY_SCRIPT, argv, timeout=240)
    return json.dumps(payload, ensure_ascii=False)


def _handle_wechat_directory(args: dict, **kw) -> str:
    query = _str_arg(args, "query")
    entity_type = _str_arg(args, "entity_type")
    argv = ["directory", str(query or ""), "--limit", str(max(_int_arg(args, "limit", 200), 200))]
    # wechat_query.py consumes `query` as the positional argument; passing
    # `--query` prints its usage banner and runs nothing (2026-09-15 regression).
    # wechat_query.py directory supports entity_type at the SQL layer;
    # pass it through so filtering happens server-side (local filtering would
    # be a no-op: the slim projection keeps no entityType field).
    if entity_type:
        argv += ["--entity-type", str(entity_type)]
    payload = _parse(WECHAT_QUERY_PYTHON, WECHAT_QUERY_SCRIPT, argv, timeout=60)
    if not payload.get("ok"):
        return json.dumps(payload, ensure_ascii=False)
    entities = _wechat_entities_slim(payload.get("entities") or [])
    entities = entities[:_int_arg(args, "limit", 100)]
    return json.dumps(
        {
            "ok": True,
            "total": len(entities),
            "count": len(entities),
            "entities": entities,
        },
        ensure_ascii=False,
    )


# ---------------------------------------------------------------------------
# Telegram tools (telegram toolset) — telegram_query.py
# ---------------------------------------------------------------------------

TELEGRAM_SEARCH_SCHEMA = {
    "name": "telegram_search",
    "description": (
        "Search the local Telegram archive for messages matching a keyword. "
        "Optionally restrict to one chat (dialogId or unambiguous title). "
        "Read-only."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "query": {"type": "string", "description": "Search keyword(s) to match against archived Telegram messages."},
            "chat": {"type": "string", "description": "Optional chat selector: dialogId or unambiguous dialog title."},
            "limit": {"type": "integer", "description": "Maximum number of results to return (default 30).", "default": 30},
            "time_start": {"type": "string", "description": "Earliest bound: ISO timestamp (e.g. 2026-01-01) or unix epoch seconds."},
            "time_end": {"type": "string", "description": "Latest bound: ISO timestamp (e.g. 2026-01-31) or unix epoch seconds."},
        },
        "required": ["query"],
    },
}

TELEGRAM_MESSAGES_SCHEMA = {
    "name": "telegram_messages",
    "description": (
        "Read a bounded window of archived Telegram messages from one chat "
        "(dialogId or unambiguous title). Read-only."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "chat": {"type": "string", "description": "Chat selector: dialogId or unambiguous dialog title (required)."},
            "limit": {"type": "integer", "description": "Maximum number of messages to return (default 100).", "default": 100},
            "time_start": {"type": "string", "description": "Earliest bound: ISO timestamp (e.g. 2026-01-01) or unix epoch seconds."},
            "time_end": {"type": "string", "description": "Latest bound: ISO timestamp (e.g. 2026-01-31) or unix epoch seconds."},
        },
        "required": ["chat"],
    },
}

TELEGRAM_SESSIONS_SCHEMA = {
    "name": "telegram_sessions",
    "description": (
        "List locally cached Telegram dialogs (sessions). Optionally filter by "
        "title/username keyword or restrict to groups. Read-only."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "query": {"type": "string", "description": "Optional keyword to filter dialogs by title or username."},
            "groups": {"type": "boolean", "description": "Only list group chats when true.", "default": False},
            "limit": {"type": "integer", "description": "Maximum number of dialogs to return (default 100).", "default": 100},
        },
    },
}


def _handle_telegram_search(args: dict, **kw) -> str:
    query = str(args.get("query", "")).strip()
    if not query:
        return _err("query is required")
    argv = ["search", query, "--limit", str(_int_arg(args, "limit", 30))]
    chat = _str_arg(args, "chat")
    start = _str_arg(args, "time_start")
    end = _str_arg(args, "time_end")
    if chat:
        argv += ["--chat", chat]
    if start:
        argv += ["--start", start]
    if end:
        argv += ["--end", end]
    payload = _parse(TELEGRAM_QUERY_PYTHON, TELEGRAM_QUERY_SCRIPT, argv, timeout=60)
    if not payload.get("ok"):
        return json.dumps(payload, ensure_ascii=False)
    hits = [_telegram_message_slim(m) for m in (payload.get("hits") or []) if isinstance(m, dict)]
    return json.dumps(
        {"ok": True, "query": query, "count": len(hits), "hits": hits},
        ensure_ascii=False,
    )


def _handle_telegram_messages(args: dict, **kw) -> str:
    chat = _str_arg(args, "chat")
    if not chat:
        return _err("chat is required (dialogId or unambiguous dialog title)")
    argv = ["messages", chat, "--limit", str(_int_arg(args, "limit", 100))]
    start = _str_arg(args, "time_start")
    end = _str_arg(args, "time_end")
    if start:
        argv += ["--start", start]
    if end:
        argv += ["--end", end]
    payload = _parse(TELEGRAM_QUERY_PYTHON, TELEGRAM_QUERY_SCRIPT, argv, timeout=60)
    if not payload.get("ok"):
        return json.dumps(payload, ensure_ascii=False)
    messages = [_telegram_message_slim(m) for m in (payload.get("messages") or []) if isinstance(m, dict)]
    return json.dumps(
        {"ok": True, "chat": chat, "count": len(messages), "messages": messages},
        ensure_ascii=False,
    )


def _handle_telegram_sessions(args: dict, **kw) -> str:
    argv = ["sessions", "--limit", str(_int_arg(args, "limit", 100))]
    query = _str_arg(args, "query")
    if query:
        argv += ["--query", query]
    if args.get("groups"):
        argv += ["--groups"]
    payload = _parse(TELEGRAM_QUERY_PYTHON, TELEGRAM_QUERY_SCRIPT, argv, timeout=60)
    if not payload.get("ok"):
        return json.dumps(payload, ensure_ascii=False)
    sessions = _telegram_sessions_slim(payload.get("sessions") or [])
    return json.dumps(
        {"ok": True, "count": len(sessions), "sessions": sessions},
        ensure_ascii=False,
    )


# ---------------------------------------------------------------------------
# Registration
# ---------------------------------------------------------------------------


def register(ctx) -> None:
    """Register WeChat and Telegram archive tools into plugin toolsets.

    Called once by the plugin loader. Toolsets ``wechat`` and ``telegram``
    are registry-derived, so ``get_toolset("wechat")`` / ``get_toolset("telegram")``
    pick them up without touching core toolsets.
    """
    ctx.register_tool(
        name="wechat_search",
        toolset="wechat",
        schema=WECHAT_SEARCH_SCHEMA,
        handler=_handle_wechat_search,
        description=WECHAT_SEARCH_SCHEMA["description"],
        emoji="\U0001F4AC",  # ??
    )
    ctx.register_tool(
        name="media_export",
        toolset="wechat",
        schema=MEDIA_EXPORT_SCHEMA,
        handler=_handle_media_export,
        description=MEDIA_EXPORT_SCHEMA["description"],
        emoji="\U0001F5BC",  # ?? (picture frame)
    )
    ctx.register_tool(
        name="social_media",
        toolset="wechat",
        schema=SOCIAL_MEDIA_SCHEMA,
        handler=_handle_media_export,
        description=SOCIAL_MEDIA_SCHEMA["description"],
        emoji="\U0001F5BC",
    )
    ctx.register_tool(
        name="wechat_messages",
        toolset="wechat",
        schema=WECHAT_MESSAGES_SCHEMA,
        handler=_handle_wechat_messages,
        description=WECHAT_MESSAGES_SCHEMA["description"],
        emoji="\U0001F4AC",  # 💬
    )
    ctx.register_tool(
        name="wechat_refresh",
        toolset="wechat",
        schema=WECHAT_REFRESH_SCHEMA,
        handler=_handle_wechat_refresh,
        description=WECHAT_REFRESH_SCHEMA["description"],
        emoji="\U0001F504",  # 🔄
    )
    ctx.register_tool(
        name="wechat_directory",
        toolset="wechat",
        schema=WECHAT_DIRECTORY_SCHEMA,
        handler=_handle_wechat_directory,
        description=WECHAT_DIRECTORY_SCHEMA["description"],
        emoji="\U0001F4D3",  # 📓
    )
    ctx.register_tool(
        name="telegram_search",
        toolset="telegram",
        schema=TELEGRAM_SEARCH_SCHEMA,
        handler=_handle_telegram_search,
        description=TELEGRAM_SEARCH_SCHEMA["description"],
        emoji="\U0001F4AC",  # 💬
    )
    ctx.register_tool(
        name="telegram_messages",
        toolset="telegram",
        schema=TELEGRAM_MESSAGES_SCHEMA,
        handler=_handle_telegram_messages,
        description=TELEGRAM_MESSAGES_SCHEMA["description"],
        emoji="\U0001F4AC",  # 💬
    )
    ctx.register_tool(
        name="telegram_sessions",
        toolset="telegram",
        schema=TELEGRAM_SESSIONS_SCHEMA,
        handler=_handle_telegram_sessions,
        description=TELEGRAM_SESSIONS_SCHEMA["description"],
        emoji="\U0001F4D3",  # 📓
    )
    ctx.register_tool(
        name="wechat_status",
        toolset="wechat",
        schema=WECHAT_STATUS_SCHEMA,
        handler=_handle_wechat_status,
        description=WECHAT_STATUS_SCHEMA["description"],
        emoji="\U0001F4CB",  # 📋
    )
    ctx.register_tool(
        name="social_source_status",
        toolset="social",
        schema=SOCIAL_STATUS_SCHEMA,
        handler=_handle_social_source_status,
        description=SOCIAL_STATUS_SCHEMA["description"],
        emoji="\U0001F4CB",  # 📋
    )


# --------------------------------------------------------------------------
# WeChat / unified social source status
# --------------------------------------------------------------------------
QQ_STATUS_SCRIPT = r"<DATA_ROOT>"
QQ_STATUS_PYTHON = r"<DATA_ROOT>"

WECHAT_STATUS_SCHEMA = {
    "type": "object",
    "properties": {},
    "description": "微信归档健康/新鲜度：archiveReady、messageCount、实体目录规模（联系人/群/公众号）、最后同步。只读。",
}
SOCIAL_STATUS_SCHEMA = {
    "type": "object",
    "properties": {},
    "description": "统一返回 QQ/微信/Telegram 三源归档的可用性、消息数、最后同步、陈旧程度。用于判断各源是否可读及建议恢复方式。只读。",
}


def _handle_wechat_status(args: dict, **kw) -> str:
    return json.dumps(_parse(WECHAT_QUERY_PYTHON, WECHAT_QUERY_SCRIPT, ["status"], timeout=60), ensure_ascii=False)


def _handle_social_source_status(args: dict, **kw) -> str:
    result = {}
    # QQ
    try:
        import subprocess as _sp
        qq = _sp.run([QQ_STATUS_PYTHON, QQ_STATUS_SCRIPT, "status"], capture_output=True,
                     text=True, encoding="utf-8", errors="replace", timeout=90)
        try:
            qqj = json.loads(qq.stdout)
            quality = qqj.get("quality") or {}
            result["qq"] = {"archiveReady": qqj.get("archiveReady"), "messageCount": qqj.get("messageCount"),
                            "lastRefresh": qqj.get("lastRefresh"), "quality": quality,
                            "ok": not qqj.get("error") and quality.get("status", "ok") != "degraded"}
        except Exception:
            result["qq"] = {"ok": False, "error": "qq status parse failed"}
    except Exception as e:
        result["qq"] = {"ok": False, "error": str(e)}
    # WeChat
    try:
        wx = json.loads(_handle_wechat_status({}))
        result["wechat"] = {"archiveReady": wx.get("archiveReady"), "messageCount": wx.get("messageCount"),
                            "ok": not wx.get("error")}
    except Exception as e:
        result["wechat"] = {"ok": False, "error": str(e)}
    # Telegram
    try:
        tg = _parse(TELEGRAM_QUERY_PYTHON, TELEGRAM_QUERY_SCRIPT, ["sessions", "--limit", "5"], timeout=60)
        tgj = json.loads(tg) if isinstance(tg, str) else tg
        if not tgj.get("ok", True):
            # _parse 失败时返回 {"ok": False, "error": ...}——不能无视它谎报健康
            result["telegram"] = {"ok": False, "error": tgj.get("error") or "telegram_query.py failed"}
        else:
            sessions = tgj.get("sessions") or tgj.get("data") or []
            result["telegram"] = {"ok": True, "sessions_count": len(sessions) if isinstance(sessions, list) else "?"}
    except Exception as e:
        result["telegram"] = {"ok": False, "error": str(e)}
    return json.dumps(result, ensure_ascii=False, default=str)
