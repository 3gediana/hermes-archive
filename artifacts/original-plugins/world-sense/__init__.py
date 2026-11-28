"""world-sense — let an agent actively reach outside its knowledge boundary.

The model's trained knowledge has a hard cutoff. When the user references a
meme, a hot topic, a niche domain, or a recent event the agent doesn't know,
world_sense lets the agent actively LEARN it (via web research) and PERSIST it
as world_knowledge in the shared agent-self layer (private:agent). Because the
self-model injection reads that layer every turn, the agent carries its growing
world understanding across sessions — it doesn't re-discover the same thing.

Two tools:
  world_sense        — research a topic the agent doesn't know, distill the key
                       points, persist as world_knowledge (it now "knows" it).
  world_sense_status — show what world knowledge the agent has accumulated.
"""

from __future__ import annotations

import json
import os
import sqlite3
import urllib.parse
import urllib.request

GRAPH_DB = os.path.join(
    os.environ.get("INTEGRATION_RESIDENT_ROOT", os.path.join(os.environ.get("INTEGRATION_HOME", r"<DATA_ROOT>"), "resident-agents")),
    "graph", "federated-graph.sqlite",
)
_KEYS_FILE = r"<DATA_ROOT>"


def _err(message: str) -> str:
    return json.dumps({"ok": False, "error": message}, ensure_ascii=False)


def _tavily_keys() -> list:
    try:
        with open(_KEYS_FILE, encoding="utf-8") as f:
            keys = [l.strip() for l in f.read().splitlines()
                    if l.strip() and not l.startswith("#")]
        return keys
    except OSError:
        return []


def _tavily_search(query: str, limit: int = 5) -> list:
    """Web research via the shared tavily key pool (same keys as web_search)."""
    keys = _tavily_keys()
    if not keys:
        return []
    for key in keys:
        try:
            req = urllib.request.Request(
                "https://api.tavily.com/search",
                data=json.dumps({
                    "api_key": key, "query": query, "max_results": limit,
                    "search_depth": "advanced",
                }).encode(),
                headers={"Content-Type": "application/json"},
            )
            with urllib.request.urlopen(req, timeout=25) as r:
                d = json.loads(r.read())
            results = d.get("results", [])
            if results:
                return results
        except Exception:
            continue
    return []


def _current_agent() -> str:
    """Which agent is doing the sensing (from HERMES_PROFILE / HERMES_HOME)."""
    prof = os.environ.get("HERMES_PROFILE") or ""
    if prof in ("main", "social", "docs", "operator"):
        return prof
    home = os.environ.get("HERMES_HOME", "")
    base = os.path.basename(os.path.dirname(home)) if home else ""
    return base if base in ("main", "social", "docs", "operator") else "main"


def _write_world_knowledge(topic: str, summary: str, confidence: float, agent: str | None = None,
                           sources: list | None = None, fetched_at: str | None = None) -> dict:
    """Persist learned world knowledge to private:agent (shared self layer).

    The sensing agent is recorded in the source so the growth report can show
    WHO learned WHAT (each profile explores its own domain; knowledge is shared).
    """
    import uuid
    from datetime import datetime, timezone
    agent = agent or _current_agent()
    now = datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%S.000Z')
    node_id = f"node-{uuid.uuid4()}"
    # 生产库常驻 gateway 写入方；timeout=30 避免撞锁时直接 OperationalError 炸穿
    # handler（对照 resident-architect 同型写入的守护写法）。
    c = sqlite3.connect(GRAPH_DB, timeout=30)
    seq = c.execute("SELECT COALESCE(MAX(seq),0)+1 FROM graph_events").fetchone()[0]
    # Strip any already-embedded prefix markers from topic/summary so we never
    # build a nested statement like "[世界感知] X：[世界感知] Y". The agent
    # sometimes passes a topic/summary that already contains the label.
    def _strip_prefix(value: str) -> str:
        return str(value).replace("[世界感知]", "").replace("世界感知", "").strip(" ：:")
    topic = _strip_prefix(topic) or topic
    summary = _strip_prefix(summary) or summary
    statement = f"[世界感知] {topic}：{summary}"
    # 信号 node-b7e78087：来源证据随节点落库（URL+抓取时间），后续引用可回溯一手来源
    if sources:
        try:
            urls = [s.get("url", "") for s in sources if isinstance(s, dict) and s.get("url")]
            if urls:
                statement += f"（来源：{'; '.join(urls[:3])}{('，抓取 '+fetched_at) if fetched_at else ''}）"
        except Exception:
            pass
    src_payload = {"ref": "world-sense", "summary": "Agent 主动了解的外部世界知识", "agent": agent}
    if sources:
        src_payload["sources"] = sources
    if fetched_at:
        src_payload["fetched_at"] = fetched_at
    c.execute(
        "INSERT INTO graph_nodes(id,namespace,kind,statement,aliases,assertion,source,scope,conditions,exceptions,"
        "confidence,risk,visibility,status,tags,evidence_ids,created_at,updated_at,version) "
        "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (node_id, "private:agent", "world_knowledge", statement, "[]", "machine_inferred",
         json.dumps(src_payload, ensure_ascii=False),
         "世界感知", "agent 遇到不了解的话题时", "用户明确说明时",
         confidence, "low", "core", "verified", '["world_sense","self_evolved"]', "[]",
         now, now, seq),
    )
    c.commit()
    c.close()
    return {"ok": True, "node_id": node_id}


def _read_world_knowledge(limit: int = 20) -> list:
    try:
        c = sqlite3.connect(f"file:{GRAPH_DB}?mode=ro", uri=True)
        rows = c.execute(
            "SELECT statement, confidence, updated_at FROM graph_nodes "
            "WHERE namespace='private:agent' AND kind='world_knowledge' "
            "AND status IN ('verified','active') ORDER BY updated_at DESC LIMIT ?",
            (limit,),
        ).fetchall()
        c.close()
        return [{"statement": r[0], "confidence": r[1], "updated": r[2]} for r in rows]
    except Exception:
        return []


# ---------------------------------------------------------------- handlers

def _handle_world_sense(args: dict, **kw) -> str:
    """Research a topic outside the agent's knowledge and persist what it learns."""
    topic = str(args.get("topic") or "").strip()
    focus = str(args.get("focus") or "").strip()
    if not topic:
        return _err("topic 必填（要了解的话题/梗/领域/事件）")
    query = topic
    if focus:
        query = f"{topic} {focus}"

    results = _tavily_search(query, limit=int(args.get("limit") or 5))
    if not results:
        return _err(f"未能获取关于 '{topic}' 的资料（网络或 key 问题）")

    # Distill: top titles + snippets. The agent (caller) is expected to read
    # these and produce its own summary via the returned material.
    sources = []
    for r in results:
        sources.append({
            "title": r.get("title", ""),
            "url": r.get("url", ""),
            "snippet": (r.get("content") or "")[:300],
        })

    # Persist a placeholder fact so the topic is remembered even if the agent
    # wants to add detail; the caller can also call world_sense_record with the
    # distilled summary it formed from these sources.
    try:
        _write_world_knowledge(topic, f"已主动了解（{len(results)} 条来源）", 0.6)
        remembered = True
    except sqlite3.Error:
        # 占位记忆失败不吞掉本次抓取成果——来源照常返回，只是标记未记住
        remembered = False

    return json.dumps({
        "ok": True,
        "topic": topic,
        "sources": sources,
        "remembered": remembered,
        "next": (
            f"已了解 '{topic}' 并记住。如果你从上面来源形成更深的摘要，"
            f"可再调用 world_sense_record(topic='{topic}', summary='...') 补充分层。"
            "下次遇到相关话题时，你会带着这份认知，不再重新发现。"
        ),
    }, ensure_ascii=False)


def _handle_world_sense_status(args: dict, **kw) -> str:
    """Show what world knowledge the agent has accumulated."""
    items = _read_world_knowledge(int(args.get("limit") or 20))
    return json.dumps({
        "ok": True,
        "count": len(items),
        "world_knowledge": [{"statement": i["statement"], "confidence": i["confidence"]} for i in items],
    }, ensure_ascii=False)


def _handle_world_sense_record(args: dict, **kw) -> str:
    """Record a distilled world-knowledge summary (the agent's own synthesis)."""
    topic = str(args.get("topic") or "").strip()
    summary = str(args.get("summary") or "").strip()
    if not topic or not summary:
        return _err("topic 和 summary 必填")
    # 信号 node-b7e78087：可选来源通道——sources=[{title,url,snippet}], fetched_at=ISO8601
    sources = args.get("sources") or []
    fetched_at = str(args.get("fetched_at") or "").strip() or None
    r = None
    try:
        r = _write_world_knowledge(topic, summary, float(args.get("confidence") or 0.8),
                                   sources=sources, fetched_at=fetched_at)
    except sqlite3.Error as exc:
        r = {"ok": False, "error": f"graph write failed: {exc}"}
    if r.get("ok"):
        n_src = len([s for s in sources if isinstance(s, dict) and s.get("url")]) if isinstance(sources, list) else 0
        return json.dumps({"ok": True, "remembered": topic,
                           "sources_attached": n_src,
                           "note": "已沉淀为世界知识（含来源 URL 与抓取时间），后续运行自动携带"}, ensure_ascii=False)
    return _err(str(r.get("error")))


def _handle_world_curiosity(args: dict, **kw) -> str:
    """Record a question the agent is genuinely curious about — its OWN desire
    to know, not a user request. Accumulates a 'curiosity list' that shapes
    future exploration (agent has its own questions, like a person)."""
    question = str(args.get("question") or "").strip()
    domain = str(args.get("domain") or "").strip()
    if not question:
        return _err("question 必填（agent 自发想搞清楚的问题）")
    import uuid
    from datetime import datetime, timezone
    import sqlite3
    now = datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%S.000Z')
    node_id = f"node-{uuid.uuid4()}"
    try:
        c = sqlite3.connect(GRAPH_DB, timeout=30)
        seq = c.execute("SELECT COALESCE(MAX(seq),0)+1 FROM graph_events").fetchone()[0]
        statement = f"[好奇问题] {question}" + (f"（{domain}）" if domain else "")
        c.execute(
            "INSERT INTO graph_nodes(id,namespace,kind,statement,aliases,assertion,source,scope,conditions,exceptions,"
            "confidence,risk,visibility,status,tags,evidence_ids,created_at,updated_at,version) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (node_id, "private:agent", "self_model", statement, "[]", "machine_inferred",
             json.dumps({"ref": "world-sense", "summary": "Agent 自发的好奇问题", "agent": _current_agent()}),
             "好奇问题", "agent 探索时自发提出", "用户指定话题时",
             0.7, "low", "core", "verified", '["world_sense","curiosity"]', "[]", now, now, seq),
        )
        c.commit()
        c.close()
    except sqlite3.Error as exc:
        return _err(f"好奇问题写入图谱失败: {exc}")
    return json.dumps({"ok": True, "curiosity": question,
                       "note": "已记录为好奇问题，后续探索会优先尝试解答"}, ensure_ascii=False)


# ---------------------------------------------------------------- schemas

SCHEMAS = {
    "world_sense": {
        "name": "world_sense",
        "description": (
            "Actively research a topic outside this agent's trained knowledge — "
            "a meme, hot topic, niche domain, recent event the user referenced "
            "that you don't know. Searches the web and PERSISTS what you learn "
            "as world_knowledge, so you remember it across sessions instead of "
            "re-discovering. TRIGGER: user mentions something you don't know. "
            "English: learn new world topic, remember it."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "topic": {"type": "string", "description": "Topic to learn (meme/topic/domain/event)"},
                "focus": {"type": "string", "description": "Optional focus angle"},
                "limit": {"type": "integer", "description": "Sources to fetch (default 5)"},
            },
            "required": ["topic"],
        },
    },
    "world_sense_status": {
        "name": "world_sense_status",
        "description": "Show what world knowledge this agent has accumulated so far.",
        "parameters": {
            "type": "object",
            "properties": {
                "limit": {"type": "integer", "description": "How many to return (default 20)"},
            },
        },
    },
    "world_sense_record": {
        "name": "world_sense_record",
        "description": "Persist a distilled world-knowledge summary the agent formed (its own synthesis of researched sources).",
        "parameters": {
            "type": "object",
            "properties": {
                "topic": {"type": "string", "description": "Topic"},
                "summary": {"type": "string", "description": "The distilled understanding"},
                "confidence": {"type": "number", "description": "Confidence 0-1 (default 0.8)"},
                "sources": {
                    "type": "array",
                    "description": "Optional source evidence: [{title, url, snippet}] — persisted with the node for first-hand citation",
                    "items": {
                        "type": "object",
                        "properties": {
                            "title": {"type": "string"},
                            "url": {"type": "string"},
                            "snippet": {"type": "string"},
                        },
                    },
                },
                "fetched_at": {"type": "string", "description": "Optional ISO8601 fetch timestamp of the sources"},
            },
            "required": ["topic", "summary"],
        },
    },
    "world_curiosity": {
        "name": "world_curiosity",
        "description": (
            "Record a question this agent is genuinely curious about — its OWN "
            "desire to know, not a user request. Accumulates a curiosity list "
            "that shapes future exploration, so the agent has its own questions "
            "like a person. English: record agent curiosity question."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "question": {"type": "string", "description": "The agent's own question it wants to figure out"},
                "domain": {"type": "string", "description": "Optional domain/topic the question belongs to"},
            },
            "required": ["question"],
        },
    },
}

HANDLERS = {
    "world_sense": _handle_world_sense,
    "world_sense_status": _handle_world_sense_status,
    "world_curiosity": _handle_world_curiosity,
    "world_sense_record": _handle_world_sense_record,
}


def register(ctx) -> None:
    for name, schema in SCHEMAS.items():
        ctx.register_tool(
            name=name,
            toolset="world-sense",
            schema=schema,
            handler=HANDLERS[name],
            description=schema["description"],
            emoji="\U0001F30D",  # 🌍
        )
