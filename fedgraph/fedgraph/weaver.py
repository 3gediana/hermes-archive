"""weaver.py — 后台会话提炼的落盘结构。

本模块**不做语义提炼**：它不调用 LLM、不伪装自己能判断画像真伪。
它只做三件机械工作：

  1. 把会话文本包装成一份明确的 extraction job（提示词契约 + 输出 schema）；
  2. 把调用方 LLM 返回的画像候选校验后放入 `graph_weaver_candidates`；
  3. 候选被人/后端策略接受时，按图谱写入纪律正式落为节点。

生产纪律：会话原文默认不进库，只存 session_ref 与 sha256 指纹。
"""
from __future__ import annotations

import hashlib
import json
import re
import uuid
from dataclasses import dataclass, field
from typing import Any, Iterable

from .graph import (
    NODE_KINDS,
    SELF_LAYER_KINDS,
    FederatedGraph,
    clean_text,
    clamp_confidence,
    optional_text,
    string_list,
    validate_agent_id,
    validate_namespace_name,
)
from .schema import utc_now


@dataclass(slots=True)
class WeaverCandidate:
    """一条待审画像候选。pending 不是事实，只有 accepted 后才进入图谱。"""

    id: str
    session_ref: str
    session_hash: str
    agent_id: str
    target_namespace: str
    kind: str
    statement: str
    confidence: float
    assertion: str = "inferred"
    scope: str = ""
    conditions: str = ""
    exceptions: str = ""
    tags: list[str] = field(default_factory=list)
    status: str = "pending"
    reason: str = ""
    node_id: str | None = None
    created_at: str = ""
    updated_at: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "session_ref": self.session_ref,
            "session_hash": self.session_hash,
            "agent_id": self.agent_id,
            "target_namespace": self.target_namespace,
            "kind": self.kind,
            "statement": self.statement,
            "confidence": self.confidence,
            "assertion": self.assertion,
            "scope": self.scope,
            "conditions": self.conditions,
            "exceptions": self.exceptions,
            "tags": list(self.tags),
            "status": self.status,
            "reason": self.reason,
            "node_id": self.node_id,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }


def _candidate_from_row(row) -> WeaverCandidate:
    try:
        tags = json.loads(row["tags"] or "[]")
    except (TypeError, json.JSONDecodeError):
        tags = []
    return WeaverCandidate(
        id=row["id"],
        session_ref=row["session_ref"],
        session_hash=row["session_hash"],
        agent_id=row["agent_id"],
        target_namespace=row["target_namespace"],
        kind=row["kind"],
        statement=row["statement"],
        confidence=float(row["confidence"]),
        assertion=row["assertion"],
        scope=row["scope"],
        conditions=row["conditions"],
        exceptions=row["exceptions"],
        tags=[str(x) for x in tags] if isinstance(tags, list) else [],
        status=row["status"],
        reason=row["reason"],
        node_id=row["node_id"],
        created_at=row["created_at"],
        updated_at=row["updated_at"],
    )


def build_extraction_job(
    session_text: str,
    *,
    session_ref: str = "",
    agent_id: str = "main",
    max_candidates: int = 8,
) -> dict[str, Any]:
    """构造给调用方 LLM 的提炼任务。返回值包含原文，但本函数不落盘。

    调用方应把 `instructions`、`output_schema`、`session_text` 交给自己的 LLM，
    然后把模型输出交给 `persist_candidates()`。
    """
    text = str(session_text or "").strip()
    if not text:
        raise ValueError("session_text is required")
    agent_id = validate_agent_id(agent_id)
    digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
    session_ref = optional_text(session_ref, 200) or f"session-{digest[:12]}"
    max_candidates = max(1, min(int(max_candidates or 8), 20))
    return {
        "job_id": f"weaver-job-{uuid.uuid4()}",
        "session_ref": session_ref,
        "session_hash": digest,
        "agent_id": agent_id,
        "instructions": (
            "你是后台 weaver。只提炼跨会话仍有价值的用户画像/自我层知识，"
            "不要记录一次性闲聊、秘密、口令、令牌或未证实的猜测。"
            f"最多输出 {max_candidates} 条。每条必须保守、可核验、带适用边界。"
            "shared:core 只用于 user_fact/preference/goal/pattern/strategy；"
            "private:agent 只用于 self_model/capability/world_knowledge。"
            "self_model/capability 的 statement 必须带 agent=<id> 归属前缀。"
            "shared:core 候选必须给 scope/conditions/exceptions，tags 至少包含 stable 或 durable，"
            "并声明 agent:all 或至少两个 agent:/domain: 标签。"
        ),
        "output_schema": {
            "type": "object",
            "required": ["candidates"],
            "properties": {
                "candidates": {
                    "type": "array",
                    "maxItems": max_candidates,
                    "items": {
                        "type": "object",
                        "required": ["kind", "statement", "confidence"],
                        "properties": {
                            "target_namespace": {"type": "string", "description": "shared:core 或 private:<name>；缺省按 kind 推导"},
                            "kind": {"enum": list(NODE_KINDS)},
                            "statement": {"type": "string"},
                            "confidence": {"type": "number", "minimum": 0, "maximum": 1},
                            "assertion": {"enum": ["inferred", "machine_inferred", "user_asserted"]},
                            "scope": {"type": "string"},
                            "conditions": {"type": "string"},
                            "exceptions": {"type": "string"},
                            "tags": {"type": "array", "items": {"type": "string"}},
                            "reason": {"type": "string", "description": "为什么它值得跨会话保留"},
                        },
                    },
                }
            },
        },
        "session_text": text,
    }


def _loads_candidates(payload: Any) -> tuple[list[dict[str, Any]], str]:
    """解析调用方 LLM 输出；兼容候选数组或 {candidates:[...]}。"""
    raw = payload if isinstance(payload, str) else json.dumps(payload, ensure_ascii=False)
    text = str(raw or "").strip()
    fence = re.match(r"^```(?:json)?\s*(.*?)\s*```$", text, re.S | re.I)
    if fence:
        text = fence.group(1).strip()
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        # 常见模型包装：前后有解释文字。只在能找到完整 JSON 数组/对象时兜底。
        start_candidates = [i for i in (text.find("["), text.find("{")) if i >= 0]
        if not start_candidates:
            raise ValueError("weaver output is not valid JSON")
        start = min(start_candidates)
        end = max(text.rfind("]"), text.rfind("}")) + 1
        try:
            data = json.loads(text[start:end])
        except json.JSONDecodeError as exc:
            raise ValueError("weaver output is not valid JSON") from exc
    if isinstance(data, dict) and isinstance(data.get("candidates"), list):
        items = data["candidates"]
    elif isinstance(data, list):
        items = data
    elif isinstance(data, dict) and data.get("statement"):
        items = [data]
    else:
        raise ValueError("weaver output must be a candidate list or an object with candidates")
    return [item for item in items if isinstance(item, dict)], text


def _default_namespace_for_kind(kind: str) -> str:
    return "private:agent" if kind in SELF_LAYER_KINDS else "shared:core"


def persist_candidates(
    db_path: str,
    job: dict[str, Any],
    llm_output: Any,
    *,
    actor: str = "weaver",
    store_raw_response: bool = False,
    max_candidates: int = 20,
) -> dict[str, Any]:
    """把 LLM 产物校验后存入候选台账。无效项记入 errors，不污染图谱本体。"""
    items, raw_text = _loads_candidates(llm_output)
    session_ref = optional_text(job.get("session_ref"), 200)
    if not session_ref:
        raise ValueError("job.session_ref is required")
    session_hash = optional_text(job.get("session_hash"), 128) or hashlib.sha256(str(job.get("session_text", "")).encode("utf-8")).hexdigest()
    agent_id = validate_agent_id(str(job.get("agent_id") or "main"))
    stored: list[str] = []
    duplicates: list[str] = []
    errors: list[str] = []
    now = utc_now()
    raw_store = raw_text[:4000] if store_raw_response else ""

    with FederatedGraph(db_path) as graph:
        def op() -> None:
            for index, item in enumerate(items[: max(1, min(max_candidates, 50))]):
                try:
                    kind = str(item.get("kind") or "").strip()
                    if kind not in NODE_KINDS:
                        raise ValueError(f"invalid kind: {kind or '<empty>'}")
                    statement = clean_text(item.get("statement"), "statement")
                    target = optional_text(item.get("target_namespace"), 100) or _default_namespace_for_kind(kind)
                    target = validate_namespace_name(target)
                    if not graph.conn.execute("SELECT 1 FROM graph_namespaces WHERE name=?", (target,)).fetchone():
                        raise ValueError(f"namespace is not registered: {target}")
                    assertion = optional_text(item.get("assertion"), 80) or "inferred"
                    if assertion not in ("inferred", "machine_inferred", "user_asserted", "user_corrected"):
                        raise ValueError(f"invalid assertion: {assertion}")
                    candidate_id = f"candidate-{uuid.uuid4()}"
                    cur = graph.conn.execute(
                        "INSERT OR IGNORE INTO graph_weaver_candidates"
                        "(id,session_ref,session_hash,agent_id,target_namespace,kind,statement,confidence,assertion,"
                        "scope,conditions,exceptions,tags,status,reason,raw_response,node_id,created_at,updated_at)"
                        " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                        (
                            candidate_id,
                            session_ref,
                            session_hash,
                            agent_id,
                            target,
                            kind,
                            statement,
                            clamp_confidence(item.get("confidence"), 0.5),
                            assertion,
                            optional_text(item.get("scope"), 500),
                            optional_text(item.get("conditions"), 800),
                            optional_text(item.get("exceptions"), 800),
                            json.dumps(string_list(item.get("tags"), 32, 80), ensure_ascii=False),
                            "pending",
                            optional_text(item.get("reason"), 600),
                            raw_store,
                            None,
                            now,
                            now,
                        ),
                    )
                    if cur.rowcount:
                        stored.append(candidate_id)
                    else:
                        row = graph.conn.execute(
                            "SELECT id FROM graph_weaver_candidates WHERE session_ref=? AND target_namespace=? AND kind=? AND statement=?",
                            (session_ref, target, kind, statement),
                        ).fetchone()
                        if row:
                            duplicates.append(row["id"])
                except Exception as exc:
                    errors.append(f"candidate[{index}]: {exc}")
            if stored:
                graph._record_event_tx(
                    actor,
                    "weaver.candidates_recorded",
                    None,
                    "weaver_job",
                    str(job.get("job_id") or session_ref),
                    {"session_ref": session_ref, "stored": len(stored), "duplicates": len(duplicates), "errors": len(errors)},
                )

        graph._transaction(op)
    return {
        "ok": not errors,
        "session_ref": session_ref,
        "stored": len(stored),
        "candidate_ids": stored,
        "duplicates": duplicates,
        "errors": errors,
    }


def list_candidates(db_path: str, *, status: str = "pending", limit: int = 50) -> list[WeaverCandidate]:
    """按状态读取候选。status=None/空串表示不过滤。"""
    with FederatedGraph(db_path, initialize=False) as graph:
        limit = max(1, min(int(limit or 50), 200))
        if status:
            rows = graph.conn.execute(
                "SELECT * FROM graph_weaver_candidates WHERE status=? ORDER BY created_at ASC LIMIT ?",
                (str(status), limit),
            ).fetchall()
        else:
            rows = graph.conn.execute("SELECT * FROM graph_weaver_candidates ORDER BY created_at ASC LIMIT ?", (limit,)).fetchall()
        return [_candidate_from_row(row) for row in rows]


def accept_candidate(db_path: str, candidate_id: str, *, actor: str = "network_weaver") -> dict[str, Any]:
    """接受候选并正式写为图谱节点。写入仍走 shared/core 与自我层准入校验。"""
    candidate_id = clean_text(candidate_id, "candidate_id", 200)
    with FederatedGraph(db_path, initialize=False) as graph:
        def op() -> dict[str, Any]:
            row = graph.conn.execute("SELECT * FROM graph_weaver_candidates WHERE id=?", (candidate_id,)).fetchone()
            if not row:
                raise ValueError("weaver candidate not found")
            candidate = _candidate_from_row(row)
            if candidate.status == "accepted" and candidate.node_id:
                return {"ok": True, "candidate_id": candidate_id, "node_id": candidate.node_id, "already": True}
            if candidate.status != "pending":
                raise ValueError(f"candidate is not pending: {candidate.status}")

            # 图谱本体仍按精确语句幂等；候选台账则保留审计轨迹。
            existing = graph.conn.execute(
                "SELECT * FROM graph_nodes WHERE namespace=? AND kind=? AND lower(statement)=lower(?)"
                " AND status IN ('verified','active','disputed') ORDER BY updated_at DESC LIMIT 1",
                (candidate.target_namespace, candidate.kind, candidate.statement),
            ).fetchone()
            if existing:
                node_id = existing["id"]
                created = False
            else:
                node = graph._prepare_node(
                    namespace=candidate.target_namespace,
                    kind=candidate.kind,
                    statement=candidate.statement,
                    aliases=[],
                    assertion=candidate.assertion,
                    source={
                        "ref": f"weaver:{candidate.session_ref}",
                        "summary": "后台 weaver 提炼候选被接受",
                        "sessionRef": candidate.session_ref,
                        "timeRange": candidate.created_at,
                        "messageRange": "session",
                    },
                    scope=candidate.scope,
                    conditions=candidate.conditions,
                    exceptions=candidate.exceptions,
                    confidence=candidate.confidence,
                    risk="low",
                    visibility=None,
                    status="active",
                    tags=candidate.tags,
                    evidence_ids=[candidate.id],
                )
                seq = graph._record_event_tx(
                    actor,
                    "weaver.node_written",
                    node.namespace,
                    "node",
                    node.id,
                    {"candidate_id": candidate.id, "session_ref": candidate.session_ref, "kind": node.kind},
                )
                node.version = seq
                graph._insert_node_tx(node)
                graph._bump_namespace_tx(node.namespace, seq)
                node_id = node.id
                created = True

            now = utc_now()
            graph.conn.execute(
                "UPDATE graph_weaver_candidates SET status='accepted',node_id=?,updated_at=? WHERE id=?",
                (node_id, now, candidate_id),
            )
            graph._record_event_tx(
                actor,
                "weaver.candidate_accepted",
                candidate.target_namespace,
                "weaver_candidate",
                candidate_id,
                {"node_id": node_id, "created_node": created},
            )
            return {"ok": True, "candidate_id": candidate_id, "node_id": node_id, "created_node": created}

        return graph._transaction(op)


def reject_candidate(db_path: str, candidate_id: str, *, reason: str = "", actor: str = "network_weaver") -> dict[str, Any]:
    """拒绝候选。候选不删，审计链保留。"""
    candidate_id = clean_text(candidate_id, "candidate_id", 200)
    reason = optional_text(reason, 600)
    with FederatedGraph(db_path, initialize=False) as graph:
        def op() -> dict[str, Any]:
            row = graph.conn.execute("SELECT status FROM graph_weaver_candidates WHERE id=?", (candidate_id,)).fetchone()
            if not row:
                raise ValueError("weaver candidate not found")
            now = utc_now()
            graph.conn.execute(
                "UPDATE graph_weaver_candidates SET status='rejected',reason=?,updated_at=? WHERE id=?",
                (reason, now, candidate_id),
            )
            graph._record_event_tx(actor, "weaver.candidate_rejected", None, "weaver_candidate", candidate_id, {"reason": reason})
            return {"ok": True, "candidate_id": candidate_id, "status": "rejected"}

        return graph._transaction(op)
