"""demo.py — fedgraph 端到端演示。

演示链路：
  建库 → 注册领域 namespace → 写入用户事实 → 注册能力 → 发布上下文包
  → 生成 pre_llm_call 注入 → 报告事实错误 → 消费纠错闭环 → weaver 候选落盘

运行：
  python examples/demo.py
  python examples/demo.py --db ./demo-graph.sqlite

所有内容都是虚构示例；不传 --db 时使用临时目录，退出后自动清理。
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile

# 直接从源码树运行时，examples/ 是 sys.path[0]；把包根补进来。
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from fedgraph import (  # noqa: E402
    FederatedGraph,
    InjectionAssembler,
    accept_candidate,
    build_extraction_job,
    consume_feedback,
    initialize_database,
    list_candidates,
    persist_candidates,
    report_error,
)


def run_demo(db_path: str) -> dict:
    initialize_database(db_path)
    print(f"[1] 数据库已初始化: {db_path}")

    with FederatedGraph(db_path) as graph:
        # 联邦分区：shared:core / private:agent 默认存在；领域私有区显式注册。
        graph.create_namespace("private:docs", owner="docs", description="示例文档领域私有区")
        print("[2] namespaces:", ", ".join(ns.name for ns in graph.list_namespaces()))

        fact = graph.add_node(
            namespace="shared:core",
            kind="user_fact",
            statement="示例用户目前住在一楼",
            assertion="user_asserted",
            source={"ref": "demo:session-001", "summary": "演示会话中用户直接陈述", "sessionRef": "demo-session-001"},
            scope="所有 agent 处理用户事务时",
            conditions="该事实当前有效",
            exceptions="用户后续明确变更时",
            confidence=0.9,
            tags=["stable", "agent:all", "demo"],
        )
        preference = graph.add_node(
            namespace="shared:core",
            kind="preference",
            statement="示例用户偏好先给结论、再给证据边界的回答",
            assertion="user_asserted",
            source={"ref": "demo:session-001", "summary": "演示会话中用户直接陈述", "sessionRef": "demo-session-001"},
            scope="所有实质回答",
            conditions="用户没有另行指定格式",
            exceptions="用户明确要求完整过程或逐行审计时",
            confidence=0.92,
            tags=["stable", "agent:all", "demo"],
        )
        print(f"[3] 用户事实已写入: {fact.id}; 偏好: {preference.id}")

        capability = graph.register_capability(
            agent_id="main",
            name="会议摘要",
            description="把长会议记录压缩成决策/行动项/风险三段式",
            scope="shared",
            shared_with=["docs"],
            resource="examples/demo.py",
            reuse="需要整理会议或长对话时先复用",
        )
        print(f"[4] 能力注册: {capability['action']} -> {capability['node_id']}")

        pack = graph.publish_context_pack(
            agent_id="main",
            content=(
                "## 身份\n"
                "main 是示例协调 agent：先核验事实，再调动领域 agent。\n\n"
                "## 当前任务\n"
                "演示联邦知识图谱的注入、能力地图和纠错闭环。"
            ),
            diff_summary="demo pack",
        )
        print(f"[5] context pack 已发布: version={pack['version']}, tokens≈{pack['token_estimate']}")

    assembler = InjectionAssembler(db_path, ttl_seconds=60)
    injection = assembler.pre_llm_call("main", budget_chars=5000)
    print(f"[6] pre_llm_call 注入生成: {len(injection)} chars")
    print("---- 注入预览 ----")
    print(injection[:1400] + ("\n...[截断预览]" if len(injection) > 1400 else ""))
    print("---- 注入预览结束 ----")

    correction = report_error(
        db_path,
        node_id=fact.id,
        reason="演示：用户随后说明楼层信息记错了",
        correct_statement="示例用户目前住在二楼",
        session_ref="demo-session-002",
    )
    consumed = consume_feedback(db_path)
    print(
        "[7] 纠错闭环: disputed={} feedback={} consume={}/{}".format(
            correction["marked"],
            correction["feedback_id"],
            consumed["resolved"],
            consumed["open_seen"],
        )
    )

    # weaver 演示：提炼本身应由调用方 LLM 完成；这里手工给出一个模拟输出，
    # 只验证“候选台账 → 接受 → 正式节点”的机械链路。
    job = build_extraction_job("用户说：以后总结都先列行动项。", session_ref="demo-session-003")
    simulated_llm_output = {
        "candidates": [
            {
                "kind": "pattern",
                "statement": "示例用户偏好总结类输出先列行动项",
                "confidence": 0.76,
                "assertion": "inferred",
                "scope":"所有总结类回答",
                "conditions":"用户要求总结、复盘或会议纪要时",
                "exceptions":"用户明确要求按原文顺序或文学化表达时",
                "tags": ["stable", "agent:all", "demo"],
                "reason":"用户明确表达了可复用的输出结构偏好",
            }
        ]
    }
    persisted = persist_candidates(db_path, job, simulated_llm_output)
    candidate_id = persisted["candidate_ids"][0]
    accepted = accept_candidate(db_path, candidate_id)
    pending = list_candidates(db_path, status="pending")
    print(f"[8] weaver: stored={persisted['stored']} accepted_node={accepted['node_id']} pending={len(pending)}")

    with FederatedGraph(db_path, initialize=False) as graph:
        live_core = graph.read_namespace("shared:core", limit=20)
        status = graph.status()
        print("[9] shared:core live statements:")
        for node in live_core:
            print(f"    - [{node.kind}/{node.status}] {node.statement}")
        print("[10] graph status:", json.dumps({
            "nodes": status["nodes"],
            "edges": status["edges"],
            "feedback": status["feedback"],
            "weaver_candidates": status["weaver_candidates"],
            "as_of_seq": status["as_of_seq"],
        }, ensure_ascii=False))

    return {
        "db_path": db_path,
        "injection_chars": len(injection),
        "correction": correction,
        "consumed": consumed,
        "accepted_weaver_node": accepted["node_id"],
        "status": status,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", default="", help="sqlite 数据库路径；缺省使用临时文件")
    args = parser.parse_args()
    if args.db:
        run_demo(args.db)
    else:
        with tempfile.TemporaryDirectory(prefix="fedgraph-demo-") as tmp:
            run_demo(os.path.join(tmp, "federated-graph.sqlite"))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
