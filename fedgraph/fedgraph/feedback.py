"""feedback.py — 图谱纠错闭环台账。

闭环形状忠于 Hermes 生产版：

  前台/ agent 发现事实错误
    → report_error() 把旧节点标记 disputed，并落一条 open feedback
    → 后台每日 consume_feedback()
    → 有 correct_statement：写正确版本 + supersedes 边 + 旧节点 superseded
      无 correct_statement：旧节点 refuted
    → feedback 标 done，审计事件留痕

注意：这里的“验证”是确定性的用户纠错通道，不包含生产系统后端 agent 的语义
复核。若调用方接的是不可信反馈源，应先在自己的后端审查，再调用 consume。
"""
from __future__ import annotations

import uuid
from typing import Any

from .graph import FederatedGraph, clean_text, optional_text, validate_agent_id
from .schema import utc_now


def _insert_feedback_tx(
    graph: FederatedGraph,
    *,
    feedback_id: str,
    agent_id: str,
    node_id: str,
    feedback: str,
    correct_statement: str,
    kind: str,
    session_ref: str,
) -> None:
    now = utc_now()
    graph.conn.execute(
        "INSERT INTO graph_user_feedback"
        "(feedback_id,agent_id,node_id,feedback,correct_statement,kind,session_ref,status,resolution,created_at,updated_at,consumed_at)"
        " VALUES(?,?,?,?,?,?,?,?,?,?,?, '')",
        (
            feedback_id,
            agent_id,
            node_id,
            feedback,
            correct_statement,
            kind,
            session_ref,
            "open",
            "",
            now,
            now,
        ),
    )


def submit_feedback(
    db_path: str,
    *,
    feedback: str,
    session_ref: str,
    kind: str = "general",
    agent_id: str = "main",
) -> dict[str, Any]:
    """提交一般反馈（不一定是事实纠错）。台账只增不改。"""
    text = clean_text(feedback, "feedback", 1200)
    session_ref = clean_text(session_ref, "session_ref", 200)
    kind = optional_text(kind, 120) or "general"
    agent_id = validate_agent_id(agent_id)
    feedback_id = f"feedback-{uuid.uuid4()}"
    with FederatedGraph(db_path) as graph:
        def op() -> dict[str, Any]:
            _insert_feedback_tx(
                graph,
                feedback_id=feedback_id,
                agent_id=agent_id,
                node_id="",
                feedback=text,
                correct_statement="",
                kind=kind,
                session_ref=session_ref,
            )
            graph._record_event_tx(
                agent_id,
                "user_feedback.submitted",
                None,
                "feedback",
                feedback_id,
                {"kind": kind, "session_ref": session_ref},
            )
            return {"ok": True, "feedback_id": feedback_id, "status": "open"}

        return graph._transaction(op)


def report_error(
    db_path: str,
    *,
    node_id: str,
    reason: str,
    session_ref: str,
    correct_statement: str = "",
    agent_id: str = "main",
) -> dict[str, Any]:
    """前台纠错入口：旧事实先失去权威（disputed），证据保留。

    `correct_statement` 可为空；为空时后台消费只会正式驳斥旧节点，
    不会编造替代事实。
    """
    node_id = clean_text(node_id, "node_id", 200)
    reason = clean_text(reason, "reason", 800)
    session_ref = clean_text(session_ref, "session_ref", 200)
    correct_statement = optional_text(correct_statement, 1200)
    agent_id = validate_agent_id(agent_id)
    feedback_id = f"feedback-{uuid.uuid4()}"
    correction_text = ("应为：" + correct_statement) if correct_statement else "（未提供正确版本）"
    feedback_text = f"[事实纠错] node={node_id} 记录有误。原因：{reason}。用户指正{correction_text}。请后台验证后正式更正/清理。"

    with FederatedGraph(db_path) as graph:
        def op() -> dict[str, Any]:
            node = graph.get_node(node_id)
            if node is None:
                raise ValueError("graph node not found")
            graph._set_node_status_tx(
                node_id,
                "disputed",
                actor=agent_id,
                detail="前台报告事实有误，待后台验证：" + reason,
            )
            _insert_feedback_tx(
                graph,
                feedback_id=feedback_id,
                agent_id=agent_id,
                node_id=node_id,
                feedback=feedback_text,
                correct_statement=correct_statement,
                kind="fact-correction",
                session_ref=session_ref,
            )
            graph._record_event_tx(
                agent_id,
                "user_feedback.submitted",
                node.namespace,
                "feedback",
                feedback_id,
                {"node_id": node_id, "kind": "fact-correction", "session_ref": session_ref},
            )
            return {
                "ok": True,
                "node_id": node_id,
                "marked": "disputed",
                "feedback_id": feedback_id,
                "note": "该节点已标记为 disputed；后台消费时将正式更正或驳斥，证据保留。",
            }

        return graph._transaction(op)


def list_open_feedback(db_path: str, *, limit: int = 100) -> list[dict[str, Any]]:
    """读取 open 反馈队列；返回结构不包含无关表字段。"""
    with FederatedGraph(db_path, initialize=False) as graph:
        rows = graph.conn.execute(
            "SELECT * FROM graph_user_feedback WHERE status='open' ORDER BY created_at ASC LIMIT ?",
            (max(1, min(int(limit or 100), 500)),),
        ).fetchall()
        return [
            {
                "feedback_id": row["feedback_id"],
                "agent_id": row["agent_id"],
                "node_id": row["node_id"],
                "feedback": row["feedback"],
                "correct_statement": row["correct_statement"],
                "kind": row["kind"],
                "session_ref": row["session_ref"],
                "created_at": row["created_at"],
            }
            for row in rows
        ]


def _corrected_tags(old_tags: list[str], shared: bool) -> list[str]:
    tags = list(dict.fromkeys([*old_tags, "user_corrected", "fact_fixed"]))
    if shared:
        if not any(tag in ("stable", "durable", "stability:explicit", "stability:repeated") for tag in tags):
            tags.append("stable")
        agents = [tag for tag in tags if tag.startswith("agent:")]
        domains = [tag for tag in tags if tag.startswith("domain:")]
        if "agent:all" not in agents and len(agents) < 2 and "domain:all" not in domains and len(domains) < 2:
            tags.append("agent:all")
    return list(dict.fromkeys(tags))[:32]


def _write_correction_tx(graph: FederatedGraph, *, feedback_row, consumer: str) -> dict[str, Any]:
    """在单事务内执行一条事实纠错。成功才允许外层把 feedback 标 done。"""
    node_id = feedback_row["node_id"]
    correct = optional_text(feedback_row["correct_statement"], 1200)
    feedback_id = feedback_row["feedback_id"]
    old = graph.get_node(node_id) if node_id else None
    if old is None:
        return {"action": "node-missing", "node_id": node_id}
    if old.status != "disputed":
        # 生产纪律：消费器不重写正常知识，只处理已被前台纠错入口 disputed 的节点。
        return {"action": "skipped-not-disputed", "node_id": node_id, "status": old.status}

    if not correct:
        graph._set_node_status_tx(node_id, "refuted", actor=consumer, detail="后台消费用户纠错：未提供正确版本，正式驳斥")
        return {"action": "refuted", "node_id": node_id}

    if correct == old.statement:
        # 用户给出的“正确版本”与旧文本完全一致：视为确认事实，不再制造边。
        graph._set_node_status_tx(node_id, "verified", actor=consumer, detail="用户纠错文本与旧事实一致，恢复权威")
        return {"action": "verified-in-place", "node_id": node_id}

    # 若正确版本已经存在，复用它；否则按旧节点维度写正式更正节点。
    existing = graph.conn.execute(
        "SELECT * FROM graph_nodes WHERE namespace=? AND kind=? AND lower(statement)=lower(?)"
        " AND status IN ('verified','active','disputed') ORDER BY updated_at DESC LIMIT 1",
        (old.namespace, old.kind, correct),
    ).fetchone()
    if existing and existing["id"] != old.id:
        corrected_id = existing["id"]
        created_node = False
        if existing["status"] == "disputed":
            # 正确版本此前也被争议过；本次用户纠错就是它的验证事件。
            graph._set_node_status_tx(corrected_id, "verified", actor=consumer, detail="用户纠错复用了既有正确版本")
    else:
        node = graph._prepare_node(
            namespace=old.namespace,
            kind=old.kind,
            statement=correct,
            aliases=old.aliases,
            assertion="user_corrected",
            source={
                "ref": "feedback-correction",
                "summary": "用户纠错后的正确版本",
                "supersedes": old.id,
                "feedback_id": feedback_id,
                "sessionRef": feedback_row["session_ref"],
                "timeRange": feedback_row["created_at"],
                "messageRange": "完整用户反馈",
            },
            scope=old.scope or "用户明确纠正后",
            conditions=old.conditions or "该知识当前有效",
            exceptions=old.exceptions or "用户后续明确变更时",
            confidence=0.95,
            risk=old.risk,
            visibility=old.visibility,
            status="verified",
            tags=_corrected_tags(old.tags, old.namespace == "shared:core"),
            evidence_ids=[feedback_id],
        )
        seq = graph._record_event_tx(
            consumer,
            "feedback.correction_written",
            node.namespace,
            "node",
            node.id,
            {"feedback_id": feedback_id, "supersedes": old.id, "kind": node.kind},
        )
        node.version = seq
        graph._insert_node_tx(node)
        graph._bump_namespace_tx(node.namespace, seq)
        corrected_id = node.id
        created_node = True

    # 审计边：old -> corrected。重复消费/人工重放时不制造第二条同向边。
    duplicate = graph.conn.execute(
        "SELECT id FROM graph_edges WHERE from_id=? AND to_id=? AND type='supersedes' AND status IN ('verified','active') LIMIT 1",
        (old.id, corrected_id),
    ).fetchone()
    edge_id = duplicate["id"] if duplicate else ""
    if not duplicate:
        edge = graph._prepare_edge(
            namespace=old.namespace,
            from_id=old.id,
            to_id=corrected_id,
            type="supersedes",
            evidence_statement="用户纠错取代旧记录",
            source={"ref": "feedback-correction", "summary": "用户纠错取代旧记录", "feedback_id": feedback_id},
            mechanism="feedback-correction",
            scope="用户纠错闭环",
            conditions="feedback 台账消费成功且正确版本明确时",
            exceptions="后台语义审查推翻该纠错时",
            confidence=1.0,
            status="verified",
            evidence_ids=[feedback_id],
        )
        seq = graph._record_event_tx(
            consumer,
            "feedback.correction_edge_written",
            edge.namespace,
            "edge",
            edge.id,
            {"feedback_id": feedback_id, "from_id": old.id, "to_id": corrected_id},
        )
        edge.version = seq
        graph._insert_edge_tx(edge)
        edge_id = edge.id

    graph._set_node_status_tx(old.id, "superseded", actor=consumer, detail="已被用户纠错版本取代")
    return {
        "action": "corrected",
        "node_id": old.id,
        "corrected_node_id": corrected_id,
        "created_node": created_node,
        "edge_id": edge_id,
    }


def consume_feedback(
    db_path: str,
    *,
    limit: int = 50,
    consumer: str = "feedback-worker",
    dry_run: bool = False,
) -> dict[str, Any]:
    """消费 open 队列。单条失败不阻塞后续反馈；每条的结果都进返回摘要。

    `dry_run=True` 只报告计划动作，不改库，适合每日任务先审计再执行。
    """
    consumer = clean_text(consumer, "consumer", 120)
    limit = max(1, min(int(limit or 50), 200))
    with FederatedGraph(db_path, initialize=False) as graph:
        rows = graph.conn.execute(
            "SELECT * FROM graph_user_feedback WHERE status='open' ORDER BY created_at ASC LIMIT ?",
            (limit,),
        ).fetchall()
        results: list[dict[str, Any]] = []
        corrected = refuted = resolved = failed = 0
        for row in rows:
            feedback_id = row["feedback_id"]
            if dry_run:
                has_correct = bool(row["correct_statement"])
                action = "corrected" if row["kind"] == "fact-correction" and has_correct else (
                    "refuted" if row["kind"] == "fact-correction" else "recorded"
                )
                results.append({"feedback_id": feedback_id, "ok": True, "action": action, "dry_run": True})
                continue
            try:
                def op() -> dict[str, Any]:
                    if row["kind"] == "fact-correction":
                        outcome = _write_correction_tx(graph, feedback_row=row, consumer=consumer)
                    else:
                        outcome = {"action": "recorded", "node_id": row["node_id"]}
                    now = utc_now()
                    graph.conn.execute(
                        "UPDATE graph_user_feedback SET status='done',resolution=?,updated_at=?,consumed_at=? WHERE feedback_id=?",
                        (str(outcome.get("action") or "done"), now, now, feedback_id),
                    )
                    graph._record_event_tx(
                        consumer,
                        "user_feedback.resolved",
                        None,
                        "feedback",
                        feedback_id,
                        outcome,
                    )
                    return outcome

                outcome = graph._transaction(op)
                outcome = {"feedback_id": feedback_id, "ok": True, **outcome}
                results.append(outcome)
                resolved += 1
                if outcome.get("action") == "corrected":
                    corrected += 1
                elif outcome.get("action") == "refuted":
                    refuted += 1
            except Exception as exc:
                failed += 1
                results.append({"feedback_id": feedback_id, "ok": False, "error": str(exc)})
        return {
            "ok": failed == 0,
            "dry_run": dry_run,
            "open_seen": len(rows),
            "resolved": resolved if not dry_run else 0,
            "corrected": corrected,
            "refuted": refuted,
            "failed": failed,
            "results": results,
        }
