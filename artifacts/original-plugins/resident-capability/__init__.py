"""resident-capability — agent capability self-audit.

Lets each frontend agent reflect on its OWN capability gaps (what it can't do
yet, which tools it lacks, which skills it's missing) and close them with a
lightweight SKILL.md — no MCP process, no heavy integration, no permanent
resource cost. Skills load on demand, so capability growth costs nothing idle.

Three tools:
  capability_audit        — reflect on current toolset vs perceived gaps.
  capability_gap_report   — read previously recorded gaps (cross-session
                            awareness: what I knew I lacked).
  skill_create_light      — persist a gap-closing procedure as a SKILL.md in
                            this profile's skills dir (loaded on demand).

The audit result is also written to the shared graph (kind=self_model,
private:agent) so the agent's sense of need persists across sessions and the
nightly pack can reflect capability state. Built capabilities are upserted
as kind=capability nodes (idempotent per agent+name, retire=true to retire).
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import sys

_DATA_ROOT = (os.environ.get("INTEGRATION_HOME") or
              os.environ.get("HERMES_DATA") or
              os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..")))
try:
    _scripts_dir = os.path.join(_DATA_ROOT, "scripts")
    if _scripts_dir not in sys.path:
        sys.path.insert(0, _scripts_dir)
    import paths as _paths
    PROFILE_DIR = _paths.PROFILES_DIR
    GRAPH_DB = _paths.GRAPH_DB
except Exception:
    PROFILE_DIR = os.path.join(_DATA_ROOT, "profiles")
    GRAPH_DB = os.environ.get("INTEGRATION_GRAPH_DB") or os.path.join(_DATA_ROOT, "resident-agents", "graph", "federated-graph.sqlite")
GRAPH_WRITE = os.path.join(_DATA_ROOT, "plugins", "resident-graph", "graph_write.js")

# 2026-10-21：research 加入（explore-research 首跑暴露——skill_create_light/
# capability_register 的 agent_id 枚举不含 research，科研 agent 沉淀技能时
# 报"agent_id 必须是 main/social/docs/operator"，技能落不了 research profile）。
_VALID_AGENTS = ("main", "social", "docs", "operator", "research")
_VALID_SCOPES = ("private", "shared")


def _current_agent() -> str:
    """Resolve identity per call (multiplex gateway reuses the process, so a
    module-level static env read can misidentify the agent). Same pattern as
    world-sense._current_agent()."""
    profile = os.environ.get("HERMES_PROFILE") or os.path.basename(
        os.path.dirname(os.environ.get("HERMES_HOME", r"<DATA_ROOT>"))
    )
    return profile if profile in _VALID_AGENTS else "main"


def _profile_dir(agent_id: str) -> str:
    return os.path.join(PROFILE_DIR, agent_id)


def _profile_skills_dir(agent_id: str) -> str:
    return os.path.join(_profile_dir(agent_id), "skills")


def _explicit_agent(args: dict) -> str | None:
    """Resolve an optional owner without allowing an unknown profile to own resources."""
    value = str(args.get("agent_id") or _current_agent()).strip().lower()
    return value if value in _VALID_AGENTS else None


def _read_toolsets(agent_id: str) -> list:
    """Read the profile's platform_toolsets to know what tools it has."""
    cfg_path = os.path.join(_profile_dir(agent_id), "config.yaml")
    try:
        import yaml
        cfg = yaml.safe_load(open(cfg_path, encoding="utf-8"))
        pts = (cfg or {}).get("platform_toolsets") or {}
        ts = pts.get("telegram") or pts.get("cli") or []
        return [str(t) for t in ts]
    except Exception:
        return []


# 2026-10-12 builder 修复（信号 node-e0e222ee「能力地图宣称的工具集与实际会话工具面不一致」）。
# 机制层根因：capability_audit 报的 current_toolsets 来自 profiles/<agent>/config.yaml 的
# platform_toolsets（docs 声明 26 个），但夜间自审会话 capability-audit.mjs 实际只申请
# 4 个 toolset（capability,web,file）—— TOOLSETS_BY_AGENT 是 per-agent 的窄面，而
# config.yaml 是 per-agent 的全量声明。agent 每次自审都拿「全量声明」当「我这场的工具面」，
# 于是把 26 个宣称工具集里实际没开通的（terminal/docs/code_execution/vision/paper…）
# 当成自己的能力边界去评估缺口，结论天然失真；而 minimal-tool-path-decision 已要求探测
# 真实工具面，导致每次会话都要重新探测一遍——信号里说的「重复摩擦」。
# 修法：audit 同时给出「本次会话真实 toolset」与「profile 全量声明」，并显式标注两者差异，
# agent 不必再自己猜。真实面从 env HERMES_AUDIT_TOOLSETS 读（由 capability-audit.mjs 注入），
# 读不到时退化为「未知」而不是伪装成全量声明。
# 2026-10-24 builder（信号 node-bb3ad5a2 第二层）：env 未注入时不再只有「声明面退化」
# 一条路——先从本进程自动发现真实工具面。机制层依据（hermes-agent 源码实测）：
# - model_tools._compute_tool_definitions 每轮把本会话最终选出的工具名写进进程
#   全局 _last_resolved_tool_names（model_tools.py:509-510）；工具调用发生在该
#   轮解析之后，执行期读到的就是本会话真实的模型可见工具面；
# - tools.registry.get_tool_to_toolset_map()（registry.py:995）给 工具名→toolset
#   全映射；import model_tools 本身会触发 builtin+plugin 工具发现（与 gateway
#   进程同路径），映射表随之填充。
# 边界（写进 note 不伪装精确）：只覆盖模型可见工具（schema 面）；延迟工具
# （tool_call 按名调用）不在其列。任何失败静默返回 []，由上层继续退化。
def _discover_session_toolsets() -> list:
    try:
        import model_tools
        names = [str(n) for n in (getattr(model_tools, "_last_resolved_tool_names", None) or []) if n]
        if not names:
            return []
        from tools.registry import registry
        t2t = registry.get_tool_to_toolset_map()
        return sorted({t2t[n] for n in names if t2t.get(n)})
    except Exception:
        return []


def _audit_toolset_view(agent_id: str) -> dict:
    declared = _read_toolsets(agent_id)
    actual_raw = os.environ.get("HERMES_AUDIT_TOOLSETS", "").strip()
    actual = [t.strip() for t in actual_raw.split(",") if t.strip()]
    if actual:
        missing = [t for t in declared if t not in actual]
        extra = [t for t in actual if t not in declared]
        return {
            "session_toolsets": actual,
            "profile_declared_toolsets": declared,
            "declared_but_not_in_session": missing,
            "in_session_but_undeclared": extra,
            "note": ("本场自审只申请了 %d 个 toolset；%d 个 profile 声明项本场未开通，"
                     "不代表你永久没有，只代表这场用不到。缺口判断请以 session_toolsets 为准。"
                     % (len(actual), len(missing))),
        }
    # 2026-10-24 builder（信号 node-bb3ad5a2 第二层）：env 未注入时先自动发现本
    # 会话真实工具面（进程内 introspection，只读无副作用）——docs 等受限自审
    # 会话过去看到 session_toolsets=[] 会把「未知」当「什么都没有」，缺口评估
    # 整体失效（trajectory portrait 2026-10-23 实证）；只退化为声明面又会把
    # 「声明可用」误当「本场实测」（node-d4af0abe 准则明文禁止）。发现成功时
    # session_toolsets=真实面，note 明示延迟工具不计入；发现失败（无解析名/
    # import 失败）才退化为声明面，不伪装精确。
    discovered = _discover_session_toolsets()
    if discovered:
        missing = [t for t in declared if t not in discovered]
        extra = [t for t in discovered if t not in declared]
        return {
            "session_toolsets": discovered,
            "profile_declared_toolsets": declared,
            "declared_but_not_in_session": missing,
            "in_session_but_undeclared": extra,
            "fallback": "in_process_discovery",
            "note": ("本场真实 toolset 由进程内自动发现（本会话模型可见工具集，%d 项），"
                     "非调用方注入。延迟工具（tool_call 按名调用，如 capability/graph "
                     "未出现在可见面时）不计入本表；%d 个 profile 声明项本场未出现在"
                     "可见面，不代表你永久没有，只代表这场用不到。缺口判断请以 "
                     "session_toolsets 为准。" % (len(discovered), len(missing))),
        }
    # 2026-10-24 builder（信号 node-bb3ad5a2 第一层，自动发现也失败时的最后退化）：
    # env 未注入且自动发现无果时，不再返回空数组——退化为 profile
    # platform_toolsets 声明面：至少是「声明可用」而非空，note 明示它与本场
    # 实测的差别，不伪装精确。
    if declared:
        return {
            "session_toolsets": declared,
            "profile_declared_toolsets": declared,
            "declared_but_not_in_session": [],
            "in_session_but_undeclared": [],
            "fallback": "profile_platform_declaration",
            "note": ("未注入 HERMES_AUDIT_TOOLSETS：已自动退化为该 profile 的 "
                     "platform_toolsets 声明（%d 项）。这是『声明可用』，"
                     "不是『本场实测』——若本场是受限子集（如只申请 "
                     "capability,web,file），以此评估缺口可能高估；"
                     "要精确口径需由调用方注入 env。" % len(declared)),
        }
    return {
        "session_toolsets": [],
        "profile_declared_toolsets": [],
        "declared_but_not_in_session": [],
        "in_session_but_undeclared": [],
        "note": "本场真实 toolset 未知（调用方未注入 HERMES_AUDIT_TOOLSETS 且 "
                "profile 无 platform_toolsets 声明）；不得把空数组当成本场工具面。",
    }


def _gap_ns(agent_id: str) -> str:
    """能力缺口记录的命名空间解析（2026-10-30 builder，信号 node-f9708756）。

    main 的自我层是 private:agent（插件历史约定：private:agent 是共享
    agent-self 层，graph_query 对每个前台都注入它；private:main 反而不被
    graph_query 接受，几乎为空）。旧报告对 main 拼 private:main → 永远读
    空；其余 agent 的记录在 private:<agent>（如 operator 2026-08-14 那条）。
    """
    return "private:agent" if agent_id == "main" else f"private:{agent_id}"


def _write_graph_self_model(agent_id: str, statement: str, confidence: float,
                            namespace: str = "private:agent") -> dict:
    """Record the audit as a self_model node in private:agent.

    private:agent is the shared agent-self layer readable by every frontend via
    its self-model injection (graph_query EXPLICIT_NAMESPACES includes it) —
    unlike private:main which graph_query rejects. The capability self-model is
    therefore visible to the agent next turn. Safe, no process.

    2026-10-30 builder：namespace 参数化——gap close/mark-stale 标记要落到
    与报告读取相同的层（非 main agent 是 private:<agent>）。
    """
    import sqlite3
    import uuid
    try:
        from datetime import datetime, timezone
        now = datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%S.000Z')
        node_id = f"node-{uuid.uuid4()}"
        c = sqlite3.connect(GRAPH_DB)
        seq = c.execute("SELECT COALESCE(MAX(seq),0)+1 FROM graph_events").fetchone()[0]
        c.execute(
            "INSERT INTO graph_nodes(id,namespace,kind,statement,aliases,assertion,source,scope,conditions,exceptions,"
            "confidence,risk,visibility,status,tags,evidence_ids,created_at,updated_at,version) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (node_id, namespace, "self_model", statement, "[]", "machine_inferred",
             '{"ref":"capability-audit","summary":"Self-audit of capability gaps"}',
             "能力自审", "agent 自查时", "用户另行配置时",
             confidence, "low", "core", "verified", '["self_audit","agent:all"]', "[]",
             now, now, seq),
        )
        c.commit()
        c.close()
        return {"ok": True, "node_id": node_id}
    except Exception as exc:
        return {"ok": False, "error": str(exc)}


def _write_graph_capability(agent_id: str, name: str, statement: str, confidence: float) -> dict:
    """Idempotent upsert of a self-registered capability in the shared
    private:agent layer (kind=capability).

    Same agent+name again -> UPDATE the existing node (statement/updated_at),
    never a duplicate INSERT: daily-refreshed capabilities (corpus, pipelines)
    must not flood the capability map (limit=30 in the injection segment).
    New capability -> INSERT. Direct-SQLite pattern, same as the self_model
    writer above (graph_write.js cannot write private:agent)."""
    import sqlite3
    import uuid
    try:
        from datetime import datetime, timezone
        now = datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%S.000Z')
        c = sqlite3.connect(GRAPH_DB)
        row = c.execute(
            "SELECT id FROM graph_nodes WHERE namespace='private:agent' AND kind='capability' "
            "AND status IN ('verified','active') AND statement LIKE ? LIMIT 1",
            (f"[能力] agent={agent_id}%【{name}】%",),
        ).fetchone()
        if row:
            node_id = row[0]
            c.execute(
                "UPDATE graph_nodes SET statement=?, confidence=?, updated_at=? WHERE id=?",
                (statement, confidence, now, node_id),
            )
            action = "updated"
        else:
            node_id = f"node-{uuid.uuid4()}"
            seq = c.execute("SELECT COALESCE(MAX(seq),0)+1 FROM graph_events").fetchone()[0]
            c.execute(
                "INSERT INTO graph_nodes(id,namespace,kind,statement,aliases,assertion,source,scope,conditions,exceptions,"
                "confidence,risk,visibility,status,tags,evidence_ids,created_at,updated_at,version) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (node_id, "private:agent", "capability", statement, "[]", "machine_inferred",
                 '{"ref":"capability-register","summary":"Agent self-registered capability"}',
                 "能力注册", "构建完成后", "复用前",
                 confidence, "low", "core", "verified", '["capability","agent:' + agent_id + '"]', "[]",
                 now, now, seq),
            )
            action = "created"
        c.commit()
        c.close()
        return {"ok": True, "node_id": node_id, "action": action}
    except Exception as exc:
        return {"ok": False, "error": str(exc)}


def _retire_graph_capability(agent_id: str, name: str) -> dict:
    """Retire a capability: status -> 'retired'. The capability-map injection
    only reads status IN ('verified','active'), so retired entries vanish from
    every frontend's map next turn while the record stays auditable."""
    import sqlite3
    try:
        from datetime import datetime, timezone
        now = datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%S.000Z')
        c = sqlite3.connect(GRAPH_DB)
        cur = c.execute(
            "UPDATE graph_nodes SET status='retired', updated_at=? "
            "WHERE namespace='private:agent' AND kind='capability' "
            "AND status IN ('verified','active') AND statement LIKE ?",
            (now, f"[能力] agent={agent_id}%【{name}】%"),
        )
        c.commit()
        n = cur.rowcount
        c.close()
        if not n:
            return {"ok": False, "error": f"未找到 agent={agent_id} 名为【{name}】的在役能力"}
        return {"ok": True, "retired": n}
    except Exception as exc:
        return {"ok": False, "error": str(exc)}


def _err(message: str) -> str:
    return json.dumps({"ok": False, "error": message}, ensure_ascii=False)


# ---------------------------------------------------------------- handlers

def _handle_capability_touch(args: dict, **kw) -> str:
    """Record one actual use of a map capability（谁用了哪个能力）.

    Feeds the usage loop: weekly digest shows what's really used; the nightly
    builder can propose retiring capabilities nobody touches. One upserting
    node per (调用方 agent, 能力名): "[能力使用] agent=<id> 【name】：N 次".
    """
    import sqlite3
    import uuid
    agent_id = str(args.get("agent_id") or _current_agent())
    name = re.sub(r"\s+", " ", str(args.get("name") or "").strip().strip("【】"))
    if not name:
        return _err("name 必填（能力地图里【】中的能力名）")
    try:
        from datetime import datetime, timezone
        now = datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%S.000Z')
        c = sqlite3.connect(GRAPH_DB)
        row = c.execute(
            "SELECT id, statement FROM graph_nodes WHERE namespace='private:agent' "
            "AND kind='self_model' AND status IN ('verified','active') "
            "AND statement LIKE ? LIMIT 1",
            (f"[能力使用] agent={agent_id} 【{name}】%",),
        ).fetchone()
        if row:
            m = re.search(r"：(\d+)\s*次", row[1])
            n = (int(m.group(1)) if m else 0) + 1
            c.execute("UPDATE graph_nodes SET statement=?, updated_at=? WHERE id=?",
                      (f"[能力使用] agent={agent_id} 【{name}】：{n} 次", now, row[0]))
            c.commit(); c.close()
            return json.dumps({"ok": True, "action": "bumped", "uses": n}, ensure_ascii=False)
        node_id = f"node-{uuid.uuid4()}"
        seq = c.execute("SELECT COALESCE(MAX(seq),0)+1 FROM graph_events").fetchone()[0]
        c.execute(
            "INSERT INTO graph_nodes(id,namespace,kind,statement,aliases,assertion,source,scope,conditions,"
            "exceptions,confidence,risk,visibility,status,tags,evidence_ids,created_at,updated_at,version) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (node_id, "private:agent", "self_model",
             f"[能力使用] agent={agent_id} 【{name}】：1 次", "[]", "machine_inferred",
             '{"ref":"capability-touch","summary":"Capability usage counter"}',
             "能力使用", "取用能力时", "退役评估时",
             1.0, "low", "core", "verified", f'["usage","agent:{agent_id}"]', "[]",
             now, now, seq),
        )
        c.commit(); c.close()
        return json.dumps({"ok": True, "action": "created", "uses": 1}, ensure_ascii=False)
    except Exception as exc:
        return _err(str(exc))


def _handle_demand_record(args: dict, **kw) -> str:
    """Record a demand signal for the BACKGROUND builder (build-nightly).

    Foreground rule: when a task exposes a reusable need, record it here and
    carry on with the fastest available path — never build frameworks in the
    foreground. Keep the signal LEAN: one sentence of need + a context pointer
    (session/task/time). Do NOT dump details — the nightly builder reads the
    relevant sessions itself and judges representativeness (does this flow
    transfer to other task types?). Re-recording the same need bumps 频次.
    """
    import sqlite3
    import uuid
    agent_id = str(args.get("agent_id") or _current_agent())
    need = re.sub(r"\s+", " ", str(args.get("need") or "").strip())
    context = re.sub(r"\s+", " ", str(args.get("context") or "").strip())
    if not need:
        return _err("need 必填（一句话说清需要什么；context 可选，给后台一个指针：session/任务/时间，细节它会自己去读）")
    try:
        from datetime import datetime, timezone
        now = datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%S.000Z')
        c = sqlite3.connect(GRAPH_DB)
        rows = c.execute(
            "SELECT id, statement FROM graph_nodes WHERE namespace='private:agent' "
            "AND kind='self_model' AND status IN ('verified','active') "
            "AND statement LIKE '[需求] %'"
        ).fetchall()
        norm = need.replace(" ", "")
        for nid, st in rows:
            m = re.match(r"\[需求\] agent=[\w-]+：(.+?)(?:\s*\|\s*上下文：|\s*\|\s*频次[：=]|$)", st)
            if not m or m.group(1).replace(" ", "") != norm:
                continue
            freq = 1
            fm = re.search(r"\|\s*频次=(\d+)", st)
            if fm:
                freq = int(fm.group(1))
            freq += 1
            new_st = re.sub(r"\|\s*频次=\d+", f"| 频次={freq}", st)
            if "频次=" not in st:
                new_st = st + f" | 频次={freq}"
            c.execute("UPDATE graph_nodes SET statement=?, updated_at=? WHERE id=?",
                      (new_st, now, nid))
            c.commit(); c.close()
            return json.dumps({"ok": True, "action": "bumped", "freq": freq, "node_id": nid,
                               "note": "同一需求再次记录，频次+1"}, ensure_ascii=False)
        node_id = f"node-{uuid.uuid4()}"
        statement = f"[需求] agent={agent_id}：{need}"
        if context:
            statement += f" | 上下文：{context}"
        statement += " | 频次=1"
        if len(statement) > 500:
            statement = statement[:497] + "..."
        seq = c.execute("SELECT COALESCE(MAX(seq),0)+1 FROM graph_events").fetchone()[0]
        c.execute(
            "INSERT INTO graph_nodes(id,namespace,kind,statement,aliases,assertion,source,scope,conditions,exceptions,"
            "confidence,risk,visibility,status,tags,evidence_ids,created_at,updated_at,version) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (node_id, "private:agent", "self_model", statement, "[]", "machine_inferred",
             '{"ref":"demand-record","summary":"Foreground demand signal for background builder"}',
             "需求信号", "任务暴露可复用需求时", "后台建造后",
             0.7, "low", "core", "verified", f'["demand","agent:{agent_id}"]', "[]",
             now, now, seq),
        )
        c.commit(); c.close()
        return json.dumps({"ok": True, "action": "created", "node_id": node_id,
                           "statement": statement,
                           "note": "信号已存。继续用现有最快路径完成任务，建造由夜间 build-nightly 静默进行；"
                                   "用户问起就答：已排进今晚 21:50 的后台评估队列，建成后会在夜报里看到"}, ensure_ascii=False)
    except Exception as exc:
        return _err(str(exc))


def _handle_capability_audit(args: dict, **kw) -> str:
    """Agent reflects on its own toolset and names the gaps it perceives."""
    agent_id = str(args.get("agent_id") or _current_agent())
    toolsets = _read_toolsets(agent_id)
    view = _audit_toolset_view(agent_id)
    return json.dumps({
        "ok": True,
        "agent": agent_id,
        "current_toolsets": toolsets,
        # 2026-10-12 builder（信号 node-e0e222ee）：把「本场真实 toolset」与
        # 「profile 全量声明」分开返回，agent 不必再自己探测真实面。
        "toolset_view": view,
        "prompt_to_reflect": (
            "基于你的能力定位，审视上述工具集：你现在能做什么、缺什么？"
            "给出 1-3 个真实的能力缺口（不是泛泛的'更聪明'，而是具体可补的："
            "如'我不能直接读取 PDF 表格'、'我不会把文档批量转格式'）。"
            "每个缺口配一个轻量解法（skill 或现成 CLI，不是 MCP）。"
        ),
    }, ensure_ascii=False)


def _handle_capability_gap_report(args: dict, **kw):
    """Cross-session awareness: what gaps did I record before?

    2026-10-30 builder（信号 node-f9708756）：旧实现把 private:<agent> 里所有
    含「缺口」的 self_model 原样列出——①skill_create_light 写的关闭记录
    （[能力自补] …自补能力缺口：X）本身含「缺口」二字，被当成现存缺口；
    ②过期记录无衰减（operator 2026-10-30 自审实测：2026-08-14「本工具集无
    web 检索/抓取工具、无 vision_analyze」早被原生 web 工具+两个轻量技能
    覆盖，仍挂在 recorded_gaps 里误导自审）。现在：
      action=close / action=mark-stale + gap=<statement 或其唯一前缀>：
        写关闭/过期标记（[能力自补] 已关闭：… / [能力自补] 已标记过期：…），
        该条目此后的报告里移出 recorded_gaps、进 closure_markers；
      默认报告按 updated_at 衰减：超过 stale_after_days（默认 30 天）未
        更新且无关闭标记的缺口 → stale_gaps（带 age_days），不再混占
        recorded_gaps；[能力自补] 开头的标记节点永不列为缺口。
    """
    import sqlite3
    import datetime as _dt
    agent_id = str(args.get("agent_id") or _current_agent())
    action = str(args.get("action") or "").strip().lower()
    gap_text = str(args.get("gap") or "").strip()
    try:
        stale_days = int(args.get("stale_after_days") or 30)
    except (TypeError, ValueError):
        stale_days = 30
    try:
        if action in ("close", "mark-stale", "mark_stale"):
            if not gap_text:
                return _err("close/mark-stale 需要 gap 参数（原缺口 statement 或其唯一前缀）")
            label = "已关闭" if action == "close" else "已标记过期"
            note = f"[能力自补] {label}：{gap_text[:400]}（原缺口{label}）"
            _write_graph_self_model(agent_id, note, 0.7,
                                    namespace=_gap_ns(agent_id))
            return json.dumps({"ok": True, "agent": agent_id, "action": action,
                               "marked": gap_text[:120],
                               "note": "已写关闭/过期标记；下次 capability_gap_report "
                                       "该条目移出 recorded_gaps，进 closure_markers"},
                              ensure_ascii=False)
        c = sqlite3.connect(f"file:{GRAPH_DB}?mode=ro", uri=True)
        rows = c.execute(
            "SELECT statement, confidence, updated_at FROM graph_nodes "
            "WHERE namespace=? AND kind='self_model' AND status IN ('verified','active') "
            "AND (statement LIKE '%缺口%' OR (statement LIKE '%能力%' AND statement LIKE '%缺%') "
            "OR statement LIKE '[能力自补]%') "
            "ORDER BY updated_at DESC LIMIT 50",
            (_gap_ns(agent_id),),
        ).fetchall()
        c.close()
        now = _dt.datetime.now(_dt.timezone.utc)
        # 关闭/过期标记本体（不是缺口）；从中取出被关闭缺口的 key 用于对账
        markers, closure_keys = [], []
        for stmt, _cf, _up in rows:
            if not stmt.startswith("[能力自补]"):
                continue
            markers.append(stmt)
            mk = re.match(r"\[能力自补\] 已(?:关闭|标记过期)：(.+?)（原缺口", stmt)
            if mk:
                closure_keys.append(mk.group(1).strip())
        recorded, stale = [], []
        for stmt, conf, updated in rows:
            if stmt.startswith("[能力自补]"):
                continue  # 关闭/过期标记本体，不是缺口
            if any(k and (stmt.startswith(k) or k in stmt) for k in closure_keys):
                continue  # 已关闭/已过期的缺口，不再列为现存
            try:
                age = (now - _dt.datetime.fromisoformat(
                    updated.replace("Z", "+00:00"))).days
            except (ValueError, AttributeError):
                age = -1
            entry = {"statement": stmt, "confidence": conf,
                     "updated": updated, "age_days": age}
            if 0 <= age > stale_days:
                stale.append(entry)
            else:
                recorded.append(entry)
        return json.dumps({
            "ok": True, "agent": agent_id,
            "recorded_gaps": recorded,
            "stale_gaps": stale,
            "closure_markers": markers,
            "stale_after_days": stale_days,
            "note": ("stale_gaps=超过 N 天未更新的历史缺口（可能已被新工具/技能覆盖；"
                     "自审时先核验，确认覆盖就用 action=close + gap=<statement> 关闭，"
                     "仍开放但暂不处理用 action=mark-stale）；closure_markers 是已写的"
                     "关闭/过期标记本体，不是缺口"),
        }, ensure_ascii=False)
    except Exception as exc:
        return _err(str(exc))


def _handle_skill_create_light(args: dict, **kw) -> str:
    """Persist a gap-closing procedure as a lightweight SKILL.md (loaded on demand)."""
    agent_id = _explicit_agent(args)
    if not agent_id:
        return _err("agent_id 必须是 main/social/docs/operator/research")
    name = str(args.get("name") or "").strip()
    description = str(args.get("description") or "").strip()
    procedure = str(args.get("procedure") or "").strip()
    if not name or not procedure:
        return _err("name 和 procedure 必填")
    # Sanitize name: skill dirs use lowercase-hyphen names.
    # Chinese names must transliterate to a usable slug instead of collapsing to
    # an empty string: a pure-CJK name used to sanitize to "" and return
    # "skill name 非法" (observed 2026-10-01 explore-main, free-model session).
    # Fallback = stable pinyin slug when pypinyin is present, else hash slug.
    safe = re.sub(r"[^a-z0-9-]", "-", name.lower()).strip("-")[:60]
    if not safe:
        try:
            from pypinyin import lazy_pinyin  # type: ignore

            safe = "-".join(re.sub(r"[^a-z0-9]", "", p) for p in lazy_pinyin(name) if p)
        except Exception:
            safe = ""
        safe = re.sub(r"-{2,}", "-", safe).strip("-")[:60]
    if not safe:
        safe = "skill-" + hashlib.sha1(name.encode("utf-8")).hexdigest()[:10]
    skill_dir = os.path.join(_profile_skills_dir(agent_id), safe)
    try:
        os.makedirs(skill_dir, exist_ok=True)
        skill_path = os.path.join(skill_dir, "SKILL.md")
        content = (
            "---\n"
            f"name: {safe}\n"
            f"description: \"{description or procedure[:80]}\"\n"
            "version: 1.0.0\n"
            "metadata:\n"
            "  hermes:\n"
            f"    tags: [capability, self-audit, {safe}]\n"
            "---\n\n"
            f"# {safe}\n\n{procedure}\n"
        )
        with open(skill_path, "w", encoding="utf-8") as f:
            f.write(content)
    except Exception as exc:
        return _err(f"write skill failed: {exc}")

    # Record the gap as closed in the graph (self_model).
    note = args.get("gap") or f"{agent_id} 自补能力缺口：{name}"
    _write_graph_self_model(agent_id, f"[能力自补] {note}", 0.7)

    return json.dumps({
        "ok": True,
        "agent": agent_id,
        "skill": safe,
        "path": os.path.join(skill_dir, "SKILL.md"),
        "loaded_on_demand": True,
        "note": "skill 按需加载，不占进程；下次同类任务 agent 自动发现并使用",
    }, ensure_ascii=False)


def _handle_capability_register(args: dict, **kw) -> str:
    """Register (upsert) or retire a capability the agent built/owns.

    This is the second half of the self-extension loop: once an agent has
    actually built something reusable (wrote a script, assembled a corpus,
    wired up a flow), it registers it here with a resource pointer and a reuse
    hint. The next pre_llm_call injects a capability-map (read from kind=capability
    in private:agent) into the owner or explicitly shared frontends, so another
    agent facing a similar task can reuse only when the owner declared it.
    Idempotent per agent+name: re-registering refreshes the entry
    instead of duplicating it. Runs after the fact / in the background — never
    blocks the front-end task that built the capability.
    """
    if os.environ.get("HERMES_BUILDER_RUN") == "1" and not str(args.get("agent_id") or "").strip():
        return _err("builder 必须显式填写 owner agent_id，不能默认归到 main")
    agent_id = _explicit_agent(args)
    if not agent_id:
        return _err("agent_id 必须是 main/social/docs/operator/research")
    name = str(args.get("name") or "").strip()
    description = str(args.get("description") or "").strip()
    resource = str(args.get("resource") or "").strip()
    reuse = str(args.get("reuse") or "").strip()
    scope = str(args.get("scope") or "private").strip().lower()
    shared_with = args.get("shared_with") or []
    if not name:
        return _err("name 必填")
    if scope not in _VALID_SCOPES:
        return _err("scope 必须是 private 或 shared")
    if not isinstance(shared_with, list):
        return _err("shared_with 必须是 agent 数组")
    shared_with = list(dict.fromkeys(str(item).strip().lower() for item in shared_with if str(item).strip()))
    if scope == "shared":
        if agent_id not in shared_with:
            shared_with.insert(0, agent_id)
        if len(shared_with) < 2 or any(item not in _VALID_AGENTS for item in shared_with):
            return _err("scope=shared 至少要列 owner agent 和另一个实际复用 agent")
    elif shared_with:
        return _err("scope=private 不应填写 shared_with")
    if args.get("retire"):
        res = _retire_graph_capability(agent_id, name)
        if not res.get("ok"):
            return _err(res.get("error") or "retire failed")
        return json.dumps({
            "ok": True, "agent": agent_id, "capability": name, "retired": res["retired"],
            "note": "已退役；下轮起所有 agent 的能力地图不再显示该能力（记录保留可审计）",
        }, ensure_ascii=False)
    if not description:
        return _err("description 必填（retire=true 时除外）")
    prefix = f"[能力] agent={agent_id} 【{name}】："
    metadata = f" | 范围：{scope}"
    if scope == "shared":
        metadata += f" | 共享给：{','.join(shared_with)}"
    if resource:
        metadata += f" | 资源：{resource[:180]}"
    if reuse:
        metadata += f" | 复用：{reuse[:180]}"
    # Keep the ownership marker intact even when a builder supplies a verbose
    # description; truncating the tail would otherwise turn private into an
    # ambiguous legacy entry that every profile might display.
    budget = max(0, 500 - len(prefix) - len(metadata))
    statement = prefix + description[:budget] + metadata
    res = _write_graph_capability(agent_id, name, statement, 0.8)
    if not res.get("ok"):
        return _err(res.get("error") or "write failed")
    return json.dumps({
        "ok": True,
        "agent": agent_id,
        "capability": name,
        "action": res["action"],
        "statement": statement,
        "node_id": res["node_id"],
        "scope": scope,
        "shared_with": shared_with,
        "note": ("已登记为 owner 的 profile 私有能力；只有 owner 应主动取用"
                 if scope == "private" else
                 "已注册为明确共享能力；shared_with 中的 agent 会在能力地图看到并复用"),
    }, ensure_ascii=False)


# ---------------------------------------------------------------- schemas

SCHEMAS = {
    "demand_record": {
        "name": "demand_record",
        "description": (
            "记录一条需求信号给后台建造者（build-nightly 每晚收割）。"
            "前台发现可复用需求时记一条，然后继续用现有最快路径完成任务——绝不在前台搭框架。"
            "信号要瘦：一句话需求 + 可选上下文指针（session/任务/时间），细节后台会自己去读 session。"
            "同一需求重复记录自动累加频次。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "agent_id": {"type": "string", "description": "可选，默认当前 agent"},
                "need": {"type": "string", "description": "一句话：需要什么（如'写用户口吻内容需要原句语料'）"},
                "context": {"type": "string", "description": "可选，一句话上下文或指针（哪个任务/session/时间），细节由后台 builder 自己去读"},
            },
            "required": ["need"],
        },
    },
    "capability_audit": {
        "name": "capability_audit",
        "description": (
            "Agent 自查能力：列出当前工具集，促使其反思真实能力缺口"
            "（能做什么/缺什么），为需求感提供依据。读当前工具面，不改变任何东西。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "agent_id": {"type": "string", "description": "可选，默认当前 agent"},
            },
        },
    },
    "capability_gap_report": {
        "name": "capability_gap_report",
        "description": (
            "读取该 agent 历史记录的能力缺口（跨 session 认知：我知道我缺什么）。"
            "2026-10-30 builder（信号 node-f9708756）：默认报告按日期衰减——超过 "
            "stale_after_days 天未更新的缺口进 stale_gaps 不再混占 recorded_gaps；"
            "关闭/过期标记（[能力自补]）不列为缺口。action=close / action=mark-stale "
            "+ gap=<statement 或其唯一前缀>：把某条缺口标记为已关闭/已过期"
            "（自审确认已被新工具/技能覆盖后用）。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "agent_id": {"type": "string", "description": "可选，默认当前 agent"},
                "action": {"type": "string",
                           "description": "close=标记缺口已关闭；mark-stale=标记缺口已过期；"
                                          "留空=读取报告（默认）"},
                "gap": {"type": "string",
                        "description": "close/mark-stale 时的目标缺口 statement 或其唯一前缀"},
                "stale_after_days": {"type": "integer",
                                     "description": "报告时认为缺口过期的天数阈值，默认 30"},
            },
        },
    },
    "skill_create_light": {
        "name": "skill_create_light",
        "description": (
            "把补齐能力缺口的流程沉淀为轻量 SKILL.md（按需加载，不占进程）。"
            "用于 agent 发现能力缺口后自补技能。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "agent_id": {"type": "string", "description": "可选，默认当前 agent"},
                "name": {"type": "string", "description": "skill 名（小写连字符）"},
                "description": {"type": "string", "description": "一句话说明该技能做什么"},
                "procedure": {"type": "string", "description": "具体操作流程（markdown）"},
                "gap": {"type": "string", "description": "本次填补的能力缺口描述"},
            },
            "required": ["name", "procedure"],
        },
    },
    "capability_touch": {
        "name": "capability_touch",
        "description": (
            "取用能力地图上某项能力后随手记一次（一行调用，别中断任务）。"
            "使用数据喂给改进回路：周报展示哪些能力真在被用；"
            "夜间 builder 会把没人用的能力列为退役候选——系统由此知道什么对框架真有用。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "agent_id": {"type": "string", "description": "可选，默认当前 agent"},
                "name": {"type": "string", "description": "能力地图里【】中的能力名"},
            },
            "required": ["name"],
        },
    },
    "capability_register": {
        "name": "capability_register",
        "description": (
            "把 agent 已构建/拥有的能力登记进能力地图（kind=capability）。默认 private 只对 owner 可见；"
            "只有明确 scope=shared 且列出 shared_with 时，其他 agent（main/social/docs/operator）才会看到并复用。"
            "用于：你自己写好脚本/整理好语料/打通某个流程之后，把这项成果登记为可被发现的能力"
            "（这是\"自我扩展闭环\"的注册端——先完成任务，再在后台登记，不阻塞任务本身）。"
            "同 agent+同名重复注册 = 更新（幂等），可安全用于每日刷新的能力；"
            "retire=true 退役一项能力（从所有 agent 的能力地图消失，记录保留可审计）。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "agent_id": {"type": "string", "description": "可选，默认当前 agent"},
                "name": {"type": "string", "description": "能力名（如 原句语料库、文档批量转PDF）"},
                "description": {"type": "string", "description": "一句话：这个能力能提供什么"},
                "resource": {"type": "string", "description": "资源位置/获取方式（脚本路径、语料目录等）"},
                "reuse": {"type": "string", "description": "其他 agent 怎么复用（查哪、调什么、读哪里）"},
                "scope": {"type": "string", "enum": ["private", "shared"],
                          "description": "private=只服务 owner agent（默认）；shared=明确共享给至少另一个 agent"},
                "shared_with": {"type": "array", "items": {"type": "string", "enum": list(_VALID_AGENTS)},
                                "description": "scope=shared 时列出实际复用的 agent，必须包含 owner"},
                "retire": {"type": "boolean", "description": "true=退役该能力（只需 agent_id+name）"},
            },
            "required": ["name"],
        },
    },
    "insight_record": {
        "name": "insight_record",
        "description": (
            "记录一条领悟信号（[领悟]）给后台蒸馏者（maxim-curator）。"
            "触发时刻：用户纠正了你、或你发现自己重复犯同一类错——记一条，然后继续手头的任务，"
            "不要自己在前台把它写成规矩。信号要瘦：一句话「发生了什么+悟到什么」+ 可选来源指针"
            "（session/用户原话/时间），细节后台会自己去读 session。"
            "过四闸门（来源真实/行为差异可陈述/可检验/非废话）的领悟才会在夜间变成 [准则] 随每轮注入。"
            "同一领悟重复记录自动累加频次。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "agent_id": {"type": "string", "description": "可选，默认当前 agent"},
                "lesson": {"type": "string", "description": "一句话：发生了什么+悟到什么（如'拿正则糊弄开放语义判定被批，判定模型覆盖不完的不该硬编码'）"},
                "origin": {"type": "string", "description": "可选，来源指针（session/用户原话/时间），细节后台自读"},
            },
            "required": ["lesson"],
        },
    },
    "maxim_commit": {
        "name": "maxim_commit",
        "description": (
            "把蒸馏合格的领悟落成 [准则]（行为准则，随每轮自我模型注入全员）——仅后台 maxim-curator/builder 用。"
            "commit 需要 lesson+origin+change 三件套和层级（L3 判断/L4 自知/L5 品味，L0-L2 积累不走这里）；"
            "dispose 把不够格的 [领悟] 标记为攒着（等频次）；revise 修订已有准则（node_id+新 lesson，旧版留痕）；"
            "retire 退役被推翻的准则（node_id，留痕不删）。"
            "准则是活的：只增不除的系统是在囤积不是成长。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "action": {"type": "string", "description": "commit（默认）| dispose | revise | retire"},
                "node_id": {"type": "string", "description": "revise/retire 的准则节点 id；dispose 的 [领悟] 节点 id"},
                "insight_id": {"type": "string", "description": "commit 时可选：来源 [领悟] 节点 id，commit 后自动标记 [领悟·已成准则]"},
                "lesson": {"type": "string", "description": "行为指令本身（一条可执行的准则，不是感想）"},
                "origin": {"type": "string", "description": "来源事件（session/用户原话/失败命令，四闸门 1）"},
                "change": {"type": "string", "description": "行为差异：以前X→以后Y（四闸门 2）"},
                "level": {"type": "string", "description": "L3|L4|L5"},
            },
            "required": ["lesson"],
        },
    },
}

def _handle_insight_record(args: dict, **kw) -> str:
    """Record a lean insight signal ([领悟]) for the nightly maxim-curator.

    Restored 2026-09-29: this tool (with maxim_commit) was lost in the
    2026-09-25 source-tree cutover — the capability.py toolset was split into
    resident-* plugins and these two were dropped while every downstream
    prompt (maxim-curator.mjs, backend-runner comment) still referenced them.
    Schema recovered verbatim from the 2026-08-14 builder session record
    (backups/arch/rsi-recovery-fragments.txt); upsert semantics mirror
    _handle_demand_record.
    """
    import sqlite3
    import uuid
    agent_id = str(args.get("agent_id") or _current_agent())
    lesson = re.sub(r"\s+", " ", str(args.get("lesson") or "").strip())
    origin = re.sub(r"\s+", " ", str(args.get("origin") or "").strip())
    if not lesson:
        return _err("lesson 必填（一句话：发生了什么+悟到什么）")
    try:
        from datetime import datetime, timezone
        now = datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%S.000Z')
        c = sqlite3.connect(GRAPH_DB)
        rows = c.execute(
            "SELECT id, statement FROM graph_nodes WHERE namespace='private:agent' "
            "AND kind='self_model' AND status IN ('verified','active') "
            "AND statement LIKE '[领悟] %'"
        ).fetchall()
        norm = lesson.replace(" ", "")
        for nid, st in rows:
            m = re.match(r"\[领悟\] agent=[\w-]+：(.+?)(?:\s*\|\s*来源：|\s*\|\s*频次[：=]|$)", st)
            if not m or m.group(1).replace(" ", "") != norm:
                continue
            freq = 1
            fm = re.search(r"\|\s*频次=(\d+)", st)
            if fm:
                freq = int(fm.group(1))
            freq += 1
            new_st = re.sub(r"\|\s*频次=\d+", f"| 频次={freq}", st)
            if "频次=" not in st:
                new_st = st + f" | 频次={freq}"
            c.execute("UPDATE graph_nodes SET statement=?, updated_at=? WHERE id=?",
                      (new_st, now, nid))
            c.commit(); c.close()
            return json.dumps({"ok": True, "action": "bumped", "freq": freq, "node_id": nid,
                               "note": "同一领悟再次记录，频次+1"}, ensure_ascii=False)
        node_id = f"node-{uuid.uuid4()}"
        statement = f"[领悟] agent={agent_id}：{lesson}"
        if origin:
            statement += f" | 来源：{origin}"
        statement += " | 频次=1"
        if len(statement) > 500:
            statement = statement[:497] + "..."
        seq = c.execute("SELECT COALESCE(MAX(seq),0)+1 FROM graph_events").fetchone()[0]
        c.execute(
            "INSERT INTO graph_nodes(id,namespace,kind,statement,aliases,assertion,source,scope,conditions,exceptions,"
            "confidence,risk,visibility,status,tags,evidence_ids,created_at,updated_at,version) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (node_id, "private:agent", "self_model", statement, "[]", "machine_inferred",
             '{"ref":"insight-record","summary":"Lean insight signal for maxim-curator"}',
             "领悟信号", "被用户纠正/自察觉重复犯错时", "夜间蒸馏成准则后",
             0.7, "low", "core", "verified", f'["insight","agent:{agent_id}"]', "[]",
             now, now, seq),
        )
        c.commit(); c.close()
        return json.dumps({"ok": True, "action": "created", "node_id": node_id,
                           "statement": statement,
                           "note": "领悟已存。继续手头任务；够格的领悟会在夜间被蒸馏成 [准则]"}, ensure_ascii=False)
    except Exception as exc:
        return _err(str(exc))


def _handle_maxim_commit(args: dict, **kw) -> str:
    """Commit / dispose / revise / retire behavioural maxims ([准则]).

    Restored 2026-09-29 (see _handle_insight_record note). Contract follows the
    2026-08-15 growth-loop handoff: commit requires the lesson+origin+change
    triple and an L3/L4/L5 level (L0-L2 accumulation is rejected here);
    revise/retire keep the old node on disk (status flips out of the active
    verified/active set) so the audit trail survives; dispose parks a
    not-yet-qualified [领悟] as [领悟·攒着].
    """
    import sqlite3
    import uuid
    action = str(args.get("action") or "commit").strip().lower()
    lesson = re.sub(r"\s+", " ", str(args.get("lesson") or "").strip())
    origin = re.sub(r"\s+", " ", str(args.get("origin") or "").strip())
    change = re.sub(r"\s+", " ", str(args.get("change") or "").strip())
    level = str(args.get("level") or "").strip().upper()
    node_id = str(args.get("node_id") or "").strip()
    insight_id = str(args.get("insight_id") or "").strip()
    try:
        from datetime import datetime, timezone
        now = datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%S.000Z')
        c = sqlite3.connect(GRAPH_DB)

        def _load(nid):
            return c.execute(
                "SELECT id, statement FROM graph_nodes WHERE id=? AND kind='self_model'", (nid,)
            ).fetchone()

        if action == "dispose":
            target = insight_id or node_id
            if not target:
                return _err("dispose 需要 node_id（或 insight_id）：要标记为攒着的 [领悟] 节点")
            row = _load(target)
            if not row or not row[1].startswith("[领悟]"):
                return _err(f"node {target} 不是 [领悟] 节点（dispose 只作用于领悟）")
            new_st = row[1].replace("[领悟] ", "[领悟·攒着] ", 1)
            c.execute("UPDATE graph_nodes SET statement=?, updated_at=? WHERE id=?",
                      (new_st, now, target))
            c.commit(); c.close()
            return json.dumps({"ok": True, "action": "disposed", "node_id": target,
                               "note": "已标记为攒着，等同类频次够了再蒸馏"}, ensure_ascii=False)

        if action in ("revise", "retire"):
            if not node_id:
                return _err(f"{action} 需要 node_id：准则节点 id")
            row = _load(node_id)
            if not row or not row[1].startswith("[准则]"):
                return _err(f"node {node_id} 不是 [准则] 节点")
            if action == "retire":
                c.execute("UPDATE graph_nodes SET status='retired', updated_at=? WHERE id=?",
                          (now, node_id))
                c.commit(); c.close()
                return json.dumps({"ok": True, "action": "retired", "node_id": node_id,
                                   "note": "准则已退役（留痕不删，退出每轮注入）"}, ensure_ascii=False)
            if not lesson:
                return _err("revise 需要新 lesson")
            c.execute("UPDATE graph_nodes SET status='superseded', updated_at=? WHERE id=?",
                      (now, node_id))
            seq = c.execute("SELECT COALESCE(MAX(seq),0)+1 FROM graph_events").fetchone()[0]
            new_id = f"node-{uuid.uuid4()}"
            c.execute(
                "INSERT INTO graph_nodes(id,namespace,kind,statement,aliases,assertion,source,scope,conditions,exceptions,"
                "confidence,risk,visibility,status,tags,evidence_ids,created_at,updated_at,version) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (new_id, "private:agent", "self_model", f"[准则] {lesson}", "[]", "machine_inferred",
                 json.dumps({"ref": "maxim-commit", "summary": f"Revised maxim — supersedes {node_id}"}, ensure_ascii=False),
                 "行为准则", "每轮自我模型注入", "被新证据推翻时",
                 0.9, "low", "core", "verified", '["maxim"]', "[]", now, now, seq),
            )
            c.commit(); c.close()
            return json.dumps({"ok": True, "action": "revised", "node_id": new_id,
                               "supersedes": node_id}, ensure_ascii=False)

        # action == commit
        if not (lesson and origin and change):
            return _err("commit 三件套必填：lesson+origin+change（四闸门 1/2：来源真实、行为差异可陈述）")
        if level not in ("L3", "L4", "L5"):
            return _err("level 必须是 L3|L4|L5（L0-L2 是积累不是成长，不走这里）")
        seq = c.execute("SELECT COALESCE(MAX(seq),0)+1 FROM graph_events").fetchone()[0]
        new_id = f"node-{uuid.uuid4()}"
        statement = f"[准则] {lesson}"
        if len(statement) > 500:
            statement = statement[:497] + "..."
        c.execute(
            "INSERT INTO graph_nodes(id,namespace,kind,statement,aliases,assertion,source,scope,conditions,exceptions,"
            "confidence,risk,visibility,status,tags,evidence_ids,created_at,updated_at,version) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (new_id, "private:agent", "self_model", statement, "[]", "machine_inferred",
             json.dumps({"ref": "maxim-commit", "summary": "Distilled behavioural maxim (maxim-curator)",
                         "origin": origin, "change": change, "level": level,
                         **({"insight": insight_id} if insight_id else {})}, ensure_ascii=False),
             "行为准则", "每轮自我模型注入", "被新证据推翻时",
             0.9, "low", "core", "verified", f'["maxim","{level.lower()}"]', "[]",
             now, now, seq),
        )
        marked = None
        if insight_id:
            row = _load(insight_id)
            if row and row[1].startswith("[领悟]"):
                c.execute("UPDATE graph_nodes SET statement=?, updated_at=? WHERE id=?",
                          (row[1].replace("[领悟] ", "[领悟·已成准则] ", 1), now, insight_id))
                marked = insight_id
        c.commit(); c.close()
        return json.dumps({"ok": True, "action": "committed", "node_id": new_id, "level": level,
                           **({"insight_marked": marked} if marked else {})}, ensure_ascii=False)
    except Exception as exc:
        return _err(str(exc))


HANDLERS = {
    "capability_audit": _handle_capability_audit,
    "capability_gap_report": _handle_capability_gap_report,
    "skill_create_light": _handle_skill_create_light,
    "capability_register": _handle_capability_register,
    "demand_record": _handle_demand_record,
    "capability_touch": _handle_capability_touch,
    "insight_record": _handle_insight_record,
    "maxim_commit": _handle_maxim_commit,
}


# 建造类工具不进前台工具面：capability_register/maxim_commit 只给后台
# （build-nightly / maxim-curator）的 oneshot toolsets 用。前台保持瘦：
# audit/gap_report/skill_create_light/demand_record/insight_record/capability_touch。
_TOOLSETS = {"capability_register": "capability-build", "maxim_commit": "capability-build"}


def register(ctx) -> None:
    for name, schema in SCHEMAS.items():
        ctx.register_tool(
            name=name,
            toolset=_TOOLSETS.get(name, "capability"),
            schema=schema,
            handler=HANDLERS[name],
            description=schema["description"],
            emoji="\U0001F9E0",  # 🧠
        )
