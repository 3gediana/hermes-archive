"""resident-architect — 系统集成能力：框架心智模型 + 影响面评估 + 防自毁改动。

让框架内 agent 安全地自我改造框架（改 SOUL.md 行为、改 config 工具面、
改插件、加 cron、打通跨 agent 信息通道），而不是靠裸 terminal 乱改。

Five tools (toolsets: "architect" 前台只读+丢认知 / "architect-build" 后台建造):
  arch_map       — 框架心智模型查询：每个组件是什么/怎么咬合/改哪连带影响哪。
  arch_assess    — 影响面评估素材组装：边界核查 + 组件卡片 + 生效语义 + 活的框架认知。
                   只评估，不改动；不做关键词匹配，拆解决策归 agent 自己。
  arch_learn     — 把摸清的机制认知沉淀进图谱 [框架认知]（活的认知层，幂等）。
  arch_change    — 受守护的框架改动（architect-build）：边界校验 → 强制备份 →
                   执行 → 改后自检，自检失败自动回滚。白名单之外一律拒绝。
  arch_rollback  — 按 change_id 回滚（architect-build；回滚前再备份，可撤销）。

知识两层：knowledge/components.yaml（冷启动种子，机制变更时经 arch_change 维护）
+ 图谱 [框架认知]（活的认知层，后台建造者随施工沉淀）。
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import uuid
from datetime import datetime

PLUGIN_DIR = os.path.dirname(os.path.abspath(__file__))
KNOWLEDGE_DIR = os.path.join(PLUGIN_DIR, "knowledge")
HERMES_DATA = os.environ.get("INTEGRATION_HOME", r"<DATA_ROOT>").strip().strip('"')
BACKUP_ROOT = os.path.join(HERMES_DATA, "backups", "arch")
GRAPH_DB = os.environ.get(
    "INTEGRATION_GRAPH_DB", os.path.join(HERMES_DATA, "resident-agents", "graph", "federated-graph.sqlite")
).strip().strip('"')

_VALID_AGENTS = ("main", "social", "docs", "operator")

# ---------------------------------------------------------------- boundary

# 禁区：前缀匹配（规范化小写、正斜杠）
_FORBIDDEN_PREFIXES = (
    "c:/",
    "<DATA_ROOT>",     # 当前运行源码：框架源码区，留人工决策
    "<DATA_ROOT>",   # 框架源码：插件层够用，源码改动留人工决策
    "<DATA_ROOT>",                   # 图谱库/微信QQ归档库：禁止直改
)
_FORBIDDEN_NAMES = {"secrets.env"}
_FORBIDDEN_EXTS = {".sqlite", ".db", ".wal", ".shm"}

# 白名单（<DATA_ROOT> 之下，正则 fullmatch 相对路径）
# 2026-10-12 builder：补 .mjs 扩展名缺口。resident-profiles 的 session-source.mjs /
# session-weaver.mjs 与 backend-runner-*.mjs 是 weaver 编排的实际实现（.mjs 与 .js
# 同为 Node ES 模块），此前只放行 .js，导致 weaver 打包/编排代码只能靠子进程绕改，
# 与「改框架文件一律走 arch_change（自动备份+自检+可回滚）」相悖——绕改反而更不安全。
_ALLOWED_PATTERNS = (
    r"config\.yaml$",
    r"profiles/(main|social|docs|operator|research)/SOUL\.md$",
    r"profiles/(main|social|docs|operator|research)/config\.yaml$",
    r"profiles/(main|social|docs|operator|research)/cron/jobs\.json$",
    r"profiles/(main|social|docs|operator|research)/scripts/[^/\\]+$",
    r"profiles/(main|social|docs|operator|research)/skills/[^/\\]+/[^/\\]+$",
    r"cron/jobs\.json$",
    r"plugins/[^/\\]+/[^/\\]+(\.py|\.js|\.mjs|\.yaml|\.yml|\.md|\.json)$",
    r"plugins/[^/\\]+/[^/\\]+/[^/\\]+(\.py|\.js|\.mjs|\.yaml|\.yml|\.md|\.json)$",
    r"custom-tools/[^/\\]+\.py$",
    r"scripts/[^/\\]+$",
    r"docs/[^/\\]+$",
    r"corpus/[^/\\]+$",
    r"handoff/[^/\\]+$",
)


def _norm(path: str) -> str:
    return os.path.normpath(path.strip().strip('"')).replace("\\", "/").lower()


def _check_boundary(target_path: str) -> str | None:
    """Return an error string if the path is out of bounds, else None."""
    p = _norm(target_path)
    if not os.path.isabs(target_path.strip().strip('"')):
        return "需要绝对路径"
    for bad in _FORBIDDEN_PREFIXES:
        if p.startswith(bad):
            return f"禁区：{bad}（红线和防自毁边界，拒绝改动）"
    if os.path.basename(p) in _FORBIDDEN_NAMES:
        return "禁区：凭据文件，禁止改动"
    if os.path.splitext(p)[1] in _FORBIDDEN_EXTS:
        return "禁区：数据库文件，禁止直改（走 graph_write_knowledge / capability_register 等工具）"
    root = _norm(HERMES_DATA) + "/"
    if not p.startswith(root):
        return f"越界：只允许改动 {HERMES_DATA} 白名单内的文件"
    rel = p[len(root):]
    if not any(re.fullmatch(pat, rel, re.IGNORECASE) for pat in _ALLOWED_PATTERNS):
        return ("不在白名单：允许的范围是 profiles/<agent>/{SOUL.md,config.yaml,cron/jobs.json,scripts/*,skills/*/*}、"
                "cron/jobs.json、plugins/*/**（.py/.js/.yaml/.md/.json，至多三级）、custom-tools/*.py、"
                "scripts/*、docs/*、corpus/*、handoff/*")
    return None


# ---------------------------------------------------------------- knowledge

def _load_yaml(name: str) -> dict:
    try:
        import yaml
    except ImportError:  # 插件宿主解释器无 PyYAML 时回退内置 hermes_yaml（2026-10-21 builder：arch_map 在此环境恒 ImportError）
        import hermes_yaml as yaml
    path = os.path.join(KNOWLEDGE_DIR, name)
    if not os.path.exists(path):
        raise FileNotFoundError(
            f"架构认知索引缺失: {path}; "
            "arch_map/arch_assess 依赖该冷启动种子。请从 arch 备份恢复，"
            "不要继续执行需要影响面评估的框架改动。"
        )
    with open(path, encoding="utf-8") as f:
        data = yaml.safe_load(f) or {}
    if not isinstance(data, dict) or not isinstance(data.get("components"), list):
        raise ValueError(f"架构认知索引格式无效: {path}（需要 components 列表）")
    return data


def _component_card(c: dict) -> str:
    lines = [f"## {c.get('name')}（id={c.get('id')}）", f"- 位置: {c.get('path')}",
             f"- 是什么: {_squash(c.get('what'))}", f"- 改动影响: {_squash(c.get('change_effect'))}",
             f"- 咬合: {', '.join(c.get('coupled') or [])}",
             f"- 脆弱级: {c.get('fragility')}"]
    if c.get("fragility_note"):
        lines.append(f"- 脆弱点: {c['fragility_note']}")
    lines.append(f"- 备份要求: {c.get('backup')}")
    return "\n".join(lines)


def _squash(text) -> str:
    return " ".join(str(text or "").split())


def _find_component_for_path(target_path: str, components: list) -> dict | None:
    p = _norm(target_path)
    base = os.path.basename(p)
    for c in components:
        cid = c.get("id", "")
        if cid == "soul_md" and base == "soul.md":
            return c
        if cid == "config_yaml" and base == "config.yaml":
            return c
        if cid == "cron" and base == "jobs.json":
            return c
        if cid == "plugins" and "/plugins/" in p:
            return c
        if cid == "custom_tools" and "/custom-tools/" in p:
            return c
        if cid == "scripts" and "/scripts/" in p:
            return c
        if cid == "corpus" and "/corpus/" in p:
            return c
    return None


# ---------------------------------------------------------------- backup

def _sha256(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _do_backup(target_path: str, change_id: str, reason: str) -> dict:
    bdir = os.path.join(BACKUP_ROOT, change_id)
    os.makedirs(bdir, exist_ok=True)
    existed = os.path.exists(target_path)
    bpath = os.path.join(bdir, os.path.basename(target_path))
    if existed:
        shutil.copy2(target_path, bpath)
    manifest = {
        "change_id": change_id,
        "target_path": target_path,
        "backup_path": bpath if existed else None,
        "existed_before": existed,
        "sha256_before": _sha256(target_path) if existed else None,
        "time": datetime.now().isoformat(timespec="seconds"),
        "reason": reason,
    }
    with open(os.path.join(bdir, "manifest.json"), "w", encoding="utf-8") as f:
        json.dump(manifest, f, ensure_ascii=False, indent=2)
    return manifest


def _post_check(target_path: str) -> str | None:
    """Return error string if the changed file fails sanity checks."""
    ext = os.path.splitext(target_path)[1].lower()
    try:
        if not os.path.exists(target_path) or os.path.getsize(target_path) == 0:
            return "文件为空或不存在"
        if ext in (".yaml", ".yml"):
            try:
                import yaml
            except ImportError:  # 插件宿主解释器无 PyYAML 时回退内置 hermes_yaml（2026-10-21 builder：改后自检在此环境恒失败）
                import hermes_yaml as yaml
            with open(target_path, encoding="utf-8") as f:
                if yaml.safe_load(f) is None:
                    return "yaml 解析结果为空"
        elif ext == ".json":
            with open(target_path, encoding="utf-8") as f:
                json.load(f)
        elif ext == ".py":
            with open(target_path, encoding="utf-8") as f:
                compile(f.read(), target_path, "exec")
        elif os.path.basename(target_path).lower() == "soul.md":
            with open(target_path, encoding="utf-8") as f:
                content = f.read()
            if len(content) < 200:
                return "SOUL.md 过短（<200字符），疑似被截断"
    except Exception as exc:
        return f"自检失败: {exc}"
    return None


# ---------------------------------------------------------------- handlers

def _err(message: str) -> str:
    return json.dumps({"ok": False, "error": message}, ensure_ascii=False)


def _handle_arch_map(args: dict, **kw) -> str:
    """Query the framework mental model."""
    query = str(args.get("query") or "").strip().lower()
    kb = _load_yaml("components.yaml")
    components = kb.get("components") or []
    if not query:
        lines = ["框架组件总览（arch_map(query=...) 查完整卡片；改框架前先 arch_assess）:"]
        for c in components:
            lines.append(f"- {c.get('id')}: {c.get('name')} ｜脆弱级 {c.get('fragility')} ｜{_squash(c.get('what'))[:60]}…")
        lines.append("\n全局生效语义:")
        lines += ["- " + r for r in (kb.get("effect_rules") or [])]
        return "\n".join(lines)
    # Components are commonly discovered from the path shown in the card
    # (for example, "components.yaml" or "resident-graph").  Matching only
    # id/name made the map report a healthy file as "not found" and forced
    # agents to guess the component id first.
    hits = []
    for c in components:
        path = str(c.get("path") or "")
        aliases = c.get("aliases") or []
        fields = (str(c.get("id") or ""), str(c.get("name") or ""), path,
                  *(str(alias) for alias in aliases))
        normalized_path = _norm(path) if path else ""
        basename = os.path.basename(normalized_path) if normalized_path else ""
        if (any(query in field.lower() for field in fields)
                or (basename and query in basename)
                or (normalized_path and query in normalized_path)):
            hits.append(c)
    # A concrete on-demand tool name (for example ``hn_search``) belongs to
    # the custom-tools component even though the card intentionally points at
    # the directory rather than enumerating every instance artifact.
    query_file = os.path.basename(query.replace("\\", "/"))
    custom_tool = os.path.join(HERMES_DATA, "custom-tools", query_file)
    if not os.path.splitext(custom_tool)[1]:
        custom_tool += ".py"
    if os.path.isfile(custom_tool):
        card = next((c for c in components if c.get("id") == "custom_tools"), None)
        if card and card not in hits:
            hits.append(card)
    # components.yaml is the architecture index itself, so it is not a
    # separate component card. Pointing at that file should still land on the
    # plugin/architecture component instead of claiming the index is absent.
    query_base = os.path.basename(query.replace("\\", "/"))
    if not hits and query_base == os.path.basename(os.path.join(KNOWLEDGE_DIR, "components.yaml")):
        hits = [c for c in components if c.get("id") == "plugins"]
    if not hits:
        return _err(f"未找到组件：{query}（无参调用看总览）")
    out = [_component_card(c) for c in hits]
    out.append("\n全局生效语义:\n" + "\n".join("- " + r for r in (kb.get("effect_rules") or [])))
    return "\n\n".join(out)


def _read_framework_knowledge(limit: int = 30) -> list:
    """Read the living framework-knowledge entries ([框架认知]) that background
    builders accumulate as they work the mechanisms. Grows over time — this is
    the learned layer, as opposed to components.yaml (the cold-start seed)."""
    import sqlite3
    try:
        c = sqlite3.connect(f"file:{GRAPH_DB}?mode=ro", uri=True)
        rows = c.execute(
            "SELECT statement FROM graph_nodes WHERE namespace='private:agent' "
            "AND kind='self_model' AND status IN ('verified','active') "
            "AND statement LIKE '[框架认知]%' ORDER BY updated_at DESC LIMIT ?",
            (limit,),
        ).fetchall()
        c.close()
        return [r[0] for r in rows]
    except Exception:
        return []


def _handle_arch_learn(args: dict, **kw) -> str:
    """Persist a framework-mechanism insight into the living knowledge layer
    ([框架认知] in private:agent). Background builders call this after working
    out how something actually behaves; foreground agents may drop a one-liner
    when they stumble on a mechanism fact. Idempotent per exact statement."""
    import sqlite3
    import uuid
    note = re.sub(r"\s+", " ", str(args.get("note") or "").strip())
    topic = re.sub(r"\s+", " ", str(args.get("topic") or "").strip())
    if not note:
        return _err("note 必填（一条机制事实：它怎么运行/为什么这样设计/改哪会崩哪）")
    statement = f"[框架认知] {topic}：{note}" if topic else f"[框架认知] {note}"
    if len(statement) > 500:
        statement = statement[:497] + "..."
    try:
        from datetime import datetime, timezone
        now = datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%S.000Z')
        c = sqlite3.connect(GRAPH_DB)
        row = c.execute(
            "SELECT id FROM graph_nodes WHERE namespace='private:agent' AND kind='self_model' "
            "AND status IN ('verified','active') AND statement=? LIMIT 1",
            (statement,),
        ).fetchone()
        if row:
            c.execute("UPDATE graph_nodes SET updated_at=? WHERE id=?", (now, row[0]))
            c.commit(); c.close()
            return json.dumps({"ok": True, "action": "refreshed", "node_id": row[0]}, ensure_ascii=False)
        node_id = f"node-{uuid.uuid4()}"
        seq = c.execute("SELECT COALESCE(MAX(seq),0)+1 FROM graph_events").fetchone()[0]
        c.execute(
            "INSERT INTO graph_nodes(id,namespace,kind,statement,aliases,assertion,source,scope,conditions,exceptions,"
            "confidence,risk,visibility,status,tags,evidence_ids,created_at,updated_at,version) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (node_id, "private:agent", "self_model", statement, "[]", "machine_inferred",
             '{"ref":"arch-learn","summary":"Framework mechanism insight"}',
             "框架认知", "摸清机制时", "机制变更时",
             0.85, "low", "core", "verified", '["framework_knowledge"]', "[]",
             now, now, seq),
        )
        c.commit(); c.close()
        return json.dumps({"ok": True, "action": "created", "node_id": node_id,
                           "statement": statement}, ensure_ascii=False)
    except Exception as exc:
        return _err(str(exc))


def _handle_arch_assess(args: dict, **kw) -> str:
    """Assemble ground truth for impact assessment. Deliberately does NOT do
    keyword-pattern matching: the decomposition of a need is the agent's own
    reasoning job — this tool lays out the verified facts (boundaries,
    component cards, effect semantics, accumulated framework knowledge) for
    that reasoning to stand on. Assessment only — never changes anything."""
    need = str(args.get("need") or "").strip()
    if not need:
        return _err("need 必填（用自然语言描述需求，如'让 docs 能写用户口吻的文章'）")
    planned = args.get("planned_targets") or []
    components = _load_yaml("components.yaml").get("components") or []

    out = [f"# 影响面评估素材：{need}",
           "",
           "本工具不做关键词匹配式拆解——需求怎么拆、用哪种形态实现，由你基于以下事实自己推理。"]

    knowledge = _read_framework_knowledge()
    out.append("\n## 框架认知库（后台建造者持续沉淀的机制认知，越积越深）:")
    if knowledge:
        out += ["- " + k for k in knowledge]
    else:
        out.append("- （暂空）每次建造/探索摸清的机制细节应经 arch_learn 沉淀到这里，供后续评估复用")

    if planned:
        out.append("\n## 计划改动目标逐条核查:")
        for t in planned:
            t = str(t)
            boundary = _check_boundary(t)
            card = _find_component_for_path(t, components)
            out.append(f"\n### {t}")
            out.append(f"- 边界: {'❌ ' + boundary if boundary else '✅ 白名单内（建造时经 arch_change：强制备份+自检+可回滚）'}")
            if card:
                out.append(f"- 命中组件: {card.get('name')} ｜脆弱级 {card.get('fragility')}"
                           + (f"（{card['fragility_note']}）" if card.get("fragility_note") else ""))
                out.append(f"- 连带: {', '.join(card.get('coupled') or [])}")
                out.append(f"- 生效: {_squash(card.get('change_effect'))}")

    out.append("\n## 全局生效语义（算波及面时必须算入）:")
    out += ["- " + r for r in (_load_yaml("components.yaml").get("effect_rules") or [])]

    out.append("""
## 你的评估步骤（推理由你完成）
1. 用 arch_map(query=...) 查你打算碰的每个组件的完整卡片，搞清咬合关系
2. 对照认知库与生效语义算波及面：哪些 agent 的提示词/行为/工具面受影响、碰哪些共享机制、已缓存会话快照（config/SOUL/插件改动对已开会话不生效）
3. 同一个需求先枚举几种实现形态——协作模式调整/新插件或工具/技能/脚本/调度——比选开销（token/维护成本/耦合面）与效果，选开销最少、效果最好的
4. 产物影响范围由改动性质决定：只服务一个 agent、全员可用、还是改变全员行为——在注册和汇报里写明
5. 禁区或高风险（改 SOUL/注入/插件核心）：只产出提案，不执行，先问用户
6. 低/中风险改动由后台 builder 经 arch_change 执行；建造中学到的新机制用 arch_learn 沉淀""")
    return "\n".join(out)


def _handle_arch_change(args: dict, **kw) -> str:
    """Guarded framework change: boundary -> backup -> apply -> post-check
    (auto-rollback on failure)."""
    target = str(args.get("target_path") or "").strip().strip('"')
    mode = str(args.get("mode") or "").strip()
    reason = str(args.get("reason") or "").strip()
    if not target or not reason:
        return _err("target_path 和 reason 必填")
    boundary = _check_boundary(target)
    if boundary:
        return _err(boundary)

    change_id = datetime.now().strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:6]
    manifest = _do_backup(target, change_id, reason)

    try:
        if mode == "write":
            content = args.get("content")
            if content is None:
                return _err("mode=write 需要 content")
            os.makedirs(os.path.dirname(target), exist_ok=True)
            with open(target, "w", encoding="utf-8") as f:
                f.write(str(content))
        elif mode == "patch":
            old, new = str(args.get("old_string") or ""), str(args.get("new_string") or "")
            if not old:
                return _err("mode=patch 需要 old_string/new_string")
            if not os.path.exists(target):
                return _err("patch 目标不存在")
            with open(target, encoding="utf-8") as f:
                text = f.read()
            if text.count(old) != 1:
                return _err(f"old_string 出现 {text.count(old)} 次（要求恰好 1 次），未改动；备份已在 {change_id}")
            with open(target, "w", encoding="utf-8") as f:
                f.write(text.replace(old, new))
        else:
            return _err("mode 只支持 write / patch")
    except Exception as exc:
        return _err(f"写入失败: {exc}（未改动或已部分写入，可用 arch_rollback({change_id}) 恢复）")

    check = _post_check(target)
    if check:
        # auto-rollback
        try:
            if manifest["existed_before"]:
                shutil.copy2(manifest["backup_path"], target)
            else:
                os.remove(target)
            rolled = True
        except Exception as exc:
            rolled = False
            check += f"；自动回滚也失败: {exc}"
        return _err(f"改后{check}。{'已自动回滚到改前状态' if rolled else '请立即人工检查'}（change_id={change_id}）")

    base = os.path.basename(target).lower()
    if base == "config.yaml":
        effect = "config 热读：下次 toolset 解析即生效；已缓存会话的工具快照不变，新会话才见新工具"
    elif base == "soul.md":
        effect = "系统提示每会话构建一次：对该 agent 的新会话生效"
    elif base == "jobs.json":
        effect = "调度器按周期重读；确认脚本在对应 HERMES_HOME/scripts 内"
    elif target.endswith(".py") and ("/plugins/" in _norm(target)
                                      or "/custom-tools/" in _norm(target)):
        effect = "按需代码：下次显式调用使用新文件；不改变已缓存会话工具快照"
    else:
        effect = "即时生效"
    return json.dumps({
        "ok": True, "change_id": change_id, "target": target, "mode": mode,
        "backup": manifest["backup_path"], "post_check": "passed",
        "effect_hint": effect,
        "rollback": f"arch_rollback(change_id=\"{change_id}\")",
    }, ensure_ascii=False)


def _handle_arch_rollback(args: dict, **kw) -> str:
    """Rollback a change by change_id (backs up the current file first, so the
    rollback itself is undoable)."""
    change_id = str(args.get("change_id") or "").strip()
    if not change_id:
        return _err("change_id 必填")
    mpath = os.path.join(BACKUP_ROOT, change_id, "manifest.json")
    if not os.path.exists(mpath):
        return _err(f"找不到改动记录：{change_id}")
    with open(mpath, encoding="utf-8") as f:
        manifest = json.load(f)
    target = manifest["target_path"]
    boundary = _check_boundary(target)
    if boundary:
        return _err(boundary)
    try:
        if os.path.exists(target):
            safety_id = change_id + "-prerollback"
            _do_backup(target, safety_id, f"回滚 {change_id} 前的现状备份")
        if manifest["existed_before"]:
            shutil.copy2(manifest["backup_path"], target)
            restored = True
        else:
            os.remove(target)
            restored = False
    except Exception as exc:
        return _err(f"回滚失败: {exc}")
    check = _post_check(target) if os.path.exists(target) else None
    return json.dumps({
        "ok": not check, "change_id": change_id, "target": target,
        "restored_from_backup": restored,
        "post_check": check or "passed",
        "note": "回滚前的现状已另存备份（-prerollback 后缀），回滚本身可撤销",
    }, ensure_ascii=False)


# ---------------------------------------------------------------- schemas

SCHEMAS = {
    "arch_map": {
        "name": "arch_map",
        "description": (
            "框架心智模型查询：Hermes 每个组件（SOUL.md/config.yaml/插件/注入/图谱/skills/cron/"
            "gateway/corpus…）是什么、怎么互相咬合、改哪一处连带影响哪一处、脆弱点和备份要求。"
            "无参=组件总览+全局生效语义；query=组件 id 或名（如 soul_md / config_yaml / graph / cron）。"
            "要改框架但不确定动哪里时，先查这里。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "组件 id 或名称关键词，空=总览"},
            },
        },
    },
    "arch_assess": {
        "name": "arch_assess",
        "description": (
            "需求拆解 + 影响面评估（只评估，不改动）。改框架前必须先过这一步："
            "把需求拆成框架改动点，评估波及哪些 agent 的提示词/行为/工具面、碰哪些共享机制、"
            "风险分级、必做事项（备份/验证/回滚预案）、生效语义（新会话 vs 热读 vs 重启）。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "need": {"type": "string", "description": "自然语言需求，如'让 docs 能写用户口吻的文章'"},
                "planned_targets": {
                    "type": "array", "items": {"type": "string"},
                    "description": "可选，计划改动的文件绝对路径列表，逐条核查边界+连带",
                },
            },
            "required": ["need"],
        },
    },
    "arch_change": {
        "name": "arch_change",
        "description": (
            "受守护的框架改动：边界校验（白名单外一律拒绝：C盘/框架源码/凭据/数据库禁止）→ "
            "强制备份 → 执行（write 全量 / patch 精确替换）→ 改后自检（yaml/json/py语法、SOUL完整性），"
            "自检失败自动回滚。返回 change_id，可用 arch_rollback 回滚。"
            "改 SOUL.md/config.yaml/插件/jobs.json/脚本一律走这里，不用裸 file 工具。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "target_path": {"type": "string", "description": "目标文件绝对路径（白名单内）"},
                "mode": {"type": "string", "enum": ["write", "patch"], "description": "write=全量写 content；patch=old_string→new_string 精确替换（须唯一出现）"},
                "content": {"type": "string", "description": "mode=write 时的完整新内容"},
                "old_string": {"type": "string", "description": "mode=patch：被替换的原文（须唯一）"},
                "new_string": {"type": "string", "description": "mode=patch：替换后的内容"},
                "reason": {"type": "string", "description": "改动原因（记入备份 manifest，必填）"},
            },
            "required": ["target_path", "mode", "reason"],
        },
    },
    "arch_rollback": {
        "name": "arch_rollback",
        "description": (
            "按 change_id 回滚一次 arch_change 改动（从 backups/arch/<change_id> 恢复）；"
            "回滚前会对当前文件再备份（-prerollback），回滚本身也可撤销。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "change_id": {"type": "string", "description": "arch_change 返回的 change_id"},
            },
            "required": ["change_id"],
        },
    },
    "arch_learn": {
        "name": "arch_learn",
        "description": (
            "把一条框架机制认知沉淀进活的认知层（图谱 private:agent 的 [框架认知]）。"
            "后台建造者摸清某个机制怎么运行/为什么这样设计/改哪会崩哪之后调用；"
            "前台 agent 偶然发现机制事实也可记一条（一句话，幂等）。"
            "arch_assess 评估时会读出全部认知——知识越积越深，不靠写死的模式表。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "note": {"type": "string", "description": "一条机制事实（怎么运行/为什么这样/改哪崩哪）"},
                "topic": {"type": "string", "description": "可选，主题词（如 cron调度 / 注入语义 / 工具快照）"},
            },
            "required": ["note"],
        },
    },
}

HANDLERS = {
    "arch_map": _handle_arch_map,
    "arch_assess": _handle_arch_assess,
    "arch_change": _handle_arch_change,
    "arch_rollback": _handle_arch_rollback,
    "arch_learn": _handle_arch_learn,
}


# 前台只挂只读工具（arch_map/arch_assess）；建造类（arch_change/arch_rollback）
# 在 architect-build toolset，只给后台 builder 的 oneshot 用——前台不搭框架。
_TOOLSETS = {"arch_change": "architect-build", "arch_rollback": "architect-build"}


def register(ctx) -> None:
    for name, schema in SCHEMAS.items():
        ctx.register_tool(
            name=name,
            toolset=_TOOLSETS.get(name, "architect"),
            schema=schema,
            handler=HANDLERS[name],
            description=schema["description"],
            emoji="\U0001F3D7\uFE0F",  # 🏗️
        )
