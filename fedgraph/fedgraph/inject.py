"""inject.py — pre_llm_call 注入装配器。

每轮 LLM 调用前拼装三块临时上下文（不落盘）：

  execution-discipline   执行纪律硬约束
  agent-context-pack     调用方/夜间编译器发布的 profile 契约包
  user-model             实时用户模型投影 + 自我模型 + 世界话题索引 + 能力地图

纪律来自生产系统的两条底线：**60 秒 TTL 缓存**与 **fails soft**。
图谱损坏、路径错误、单块投影失败都不能阻塞本轮对话；最多损失记忆增强，
不能把基础交互打挂。
"""
from __future__ import annotations

import re
import time
from datetime import datetime, timezone
from typing import Any

from .graph import FederatedGraph, Node, validate_agent_id

DEFAULT_PACK_BUDGET_CHARS = 9000
DEFAULT_USER_MODEL_BUDGET_CHARS = 9000
DEFAULT_TOTAL_BUDGET_CHARS = 21000
DEFAULT_TTL_SECONDS = 60.0
BACKEND_ROLES = ("network_weaver", "network_validator", "weaver", "validator")


def execution_discipline() -> str:
    """六条通用执行纪律（clean-room 改写，不绑定任何生产工具名/路径）。"""
    return (
        "高效执行纪律（硬约束）：\n"
        "1. 同一实现路径无新证据最多重试 2 次；换实现路径不是空转，是完成任务的正道。\n"
        "2. 查询后直接给结论、证据和边界；不把本可自己执行的下一步反问回用户。\n"
        "3. 旧记忆默认可能过期；引用事实、项目状态、待办或决定前先核验时间与来源。\n"
        "4. 工具受限不等于任务不可能：同一路径失败后，优先复用能力、编写小脚本或沉淀可复用方法。\n"
        "5. 接任务先扫能力地图：认出门路再取详情；复用后留下使用反馈，让系统知道什么真有用。\n"
        "6. 被纠正或发现重复犯错时走反馈闭环；不把临时修补伪装成已验证的长期记忆。"
    )


def bound_text(text: str, limit: int, label: str) -> str:
    """按完整标题/段落截断，避免把一条规则从中间斩断。"""
    raw = str(text or "").strip()
    limit = max(0, int(limit))
    if len(raw) <= limit:
        return raw
    suffix = f"\n[{label}其余内容已省略；需要时按任务查询图谱。]"
    if len(suffix) >= limit:
        return suffix[:limit]
    body_limit = limit - len(suffix)
    chunks = [part.strip() for part in re.split(r"(?=\s+##\s+)|\n\s*\n", raw) if part.strip()]
    kept: list[str] = []
    used = 0
    for chunk in chunks:
        extra = len(chunk) + (2 if kept else 0)
        if used + extra > body_limit:
            break
        kept.append(chunk)
        used += extra
    body = "\n\n".join(kept).rstrip() if kept else raw[:body_limit].rstrip()
    return (body + suffix)[:limit]


def _parse_iso(value: str) -> datetime | None:
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None


def _capability_entries(nodes: list[Node], agent_id: str) -> list[dict[str, Any]]:
    """解析能力地图 statement，并按 scope/shared_with 过滤可见性。"""
    entries: list[dict[str, Any]] = []
    now = datetime.now(timezone.utc)
    for node in nodes:
        if node.status not in ("verified", "active"):
            continue
        statement = node.statement or ""
        match = re.match(r"\[能力\]\s*agent=([\w-]+)\s*(?:【([^】]+)】)?\s*[:：]\s*(.*)", statement)
        if not match:
            continue
        owner, name, detail = match.group(1), match.group(2), match.group(3).strip()
        scope_match = re.search(r"(?:^|[｜|])\s*范围：\s*(private|shared)\b", detail, re.I)
        scope = scope_match.group(1).lower() if scope_match else "shared"
        shared_match = re.search(r"(?:^|[｜|])\s*共享给：\s*([^｜|]+)", detail)
        recipients = {part.strip().lower() for part in shared_match.group(1).split(",") if part.strip()} if shared_match else set()
        visible = (scope == "private" and agent_id == owner) or (
            scope == "shared" and (not recipients or agent_id in recipients or agent_id == owner)
        )
        if not visible:
            continue
        label = f"{owner}【{name}】" if name else owner
        created = _parse_iso(node.created_at)
        is_new = bool(created and (now - created).total_seconds() <= 48 * 3600)
        entries.append({"label": label, "entry": detail, "is_new": is_new})
    return entries


def format_capability_map(entries: list[dict[str, Any]]) -> str:
    """两级渐进披露：成熟能力只放索引，48h 内新能力放详情。"""
    lines: list[str] = []
    for entry in entries:
        detail = str(entry.get("entry") or "")
        if entry.get("is_new"):
            short = detail if len(detail) <= 180 else detail[:177] + "..."
            lines.append(f"- {entry['label']}[新]：{short}")
        else:
            trigger = re.split(r"[｜|]", detail, maxsplit=1)[0].strip()
            if len(trigger) > 100:
                trigger = trigger[:97] + "..."
            lines.append(f"- {entry['label']}：{trigger}")
    if not lines:
        return ""
    return (
        "框架内能力地图（索引——认出门路后按能力名查询图谱拉详情，资源/复用都在里面；"
        "[新]=48h 内新建，详情直接展出）:\n" + "\n".join(lines)
    )


def user_model_projection(graph: FederatedGraph, agent_id: str) -> str:
    """实时投影用户模型与共享自我层。失败由调用方 fails soft。"""
    blocks: list[str] = []

    # 用户模型：shared:core 的五个用户模型类型。disputed 不再是权威事实，
    # 注入层显式排除；query 仍把它作为 live evidence 返回，便于审计。
    user_nodes = graph.query(
        "",
        namespaces=["shared:core"],
        kinds=["user_fact", "preference", "goal", "pattern", "strategy"],
        limit=20,
        fresh_first=True,
    )
    user_lines = [
        f"- [{node.kind}] {node.statement}"
        for node in user_nodes
        if node.statement and node.status in ("verified", "active")
    ]
    if user_lines:
        blocks.append("用户模型（事实、偏好、目标、稳定模式与协作策略）:\n" + "\n".join(user_lines))

    # 自我模型：跨 agent 共享自我层。生产版只注入高频自我认知；世界知识
    # 保持“话题索引”，详情按需查询，避免每轮背着整座仓库。
    self_nodes = graph.query("", namespaces=["private:agent"], kinds=["self_model"], limit=15, fresh_first=True)
    markers = ("[自造工具]", "[能力缺口]", "[能力自补]", "[好奇问题]", "[准则]")
    self_lines = [
        f"- [{node.kind}] {node.statement}"
        for node in self_nodes
        if node.status in ("verified", "active") and node.statement.startswith(markers)
    ]
    if self_lines:
        blocks.append("自我模型（我会什么/缺什么/好奇什么/守着什么准则）:\n" + "\n".join(self_lines))

    world_nodes = graph.query("", namespaces=["private:agent"], kinds=["world_knowledge"], limit=15, fresh_first=True)
    topics: list[str] = []
    for node in world_nodes:
        statement = node.statement or ""
        if node.status not in ("verified", "active") or not statement.startswith("[世界感知]"):
            continue
        topic = statement.replace("[世界感知]", "", 1).strip()
        topic = topic.split("：", 1)[0].split(":", 1)[0].strip()[:40]
        if topic and topic not in topics:
            topics.append(topic)
    if topics:
        blocks.append("我已了解的世界话题（详情按需查询，不必重新学）:\n" + "\n".join("- " + t for t in topics[:10]))

    capability_nodes = graph.query("", namespaces=["private:agent"], kinds=["capability"], limit=30, fresh_first=True)
    capability_map = format_capability_map(_capability_entries(capability_nodes, agent_id))
    if capability_map:
        blocks.append(capability_map)

    blocks.append(
        "自我认知（能力边界）:\n"
        "- [自我认知] 能力边界是动态的：工具做不到时，我可以自己写脚本、沉淀技能、学习新知识，而不是只能报告做不到。"
    )
    return "\n\n".join(blocks)


class InjectionAssembler:
    """注入装配器。实例级 TTL 缓存；一个进程内复用实例才有缓存收益。"""

    def __init__(
        self,
        db_path: str,
        *,
        ttl_seconds: float = DEFAULT_TTL_SECONDS,
        pack_budget_chars: int = DEFAULT_PACK_BUDGET_CHARS,
        user_model_budget_chars: int = DEFAULT_USER_MODEL_BUDGET_CHARS,
        total_budget_chars: int = DEFAULT_TOTAL_BUDGET_CHARS,
    ):
        self.db_path = str(db_path)
        self.ttl_seconds = max(0.0, float(ttl_seconds))
        self.pack_budget_chars = int(pack_budget_chars)
        self.user_model_budget_chars = int(user_model_budget_chars)
        self.total_budget_chars = int(total_budget_chars)
        self._cache: dict[tuple[str, int, bool], tuple[float, str]] = {}

    def clear_cache(self) -> None:
        self._cache.clear()

    @staticmethod
    def _scaled_component_budget(total: int, configured: int) -> int:
        """总预算变小时按比例收紧两块大图谱投影；总预算大时保持生产默认上限。"""
        return min(configured, max(200, int(total * 0.45)))

    def _assemble(self, profile: str, total_budget: int, include_discipline: bool) -> str:
        parts: list[str] = []
        if include_discipline:
            parts.append('<execution-discipline trust="system">\n' + execution_discipline() + "\n</execution-discipline>")

        graph: FederatedGraph | None = None
        try:
            graph = FederatedGraph(self.db_path, initialize=False)
            pack = graph.current_context_pack(profile)
            if pack and pack.get("content"):
                pack_budget = self._scaled_component_budget(total_budget, self.pack_budget_chars)
                content = bound_text(str(pack["content"]), pack_budget, "Pack ")
                if content:
                    parts.append(f'<agent-context-pack agent="{profile}" trust="system">\n{content}\n</agent-context-pack>')

            try:
                projection = user_model_projection(graph, profile)
            except Exception:
                projection = ""
            if projection:
                user_budget = self._scaled_component_budget(total_budget, self.user_model_budget_chars)
                projection = bound_text(projection, user_budget, "用户模型 ")
                parts.append(f'<user-model agent="{profile}" trust="system">\n{projection}\n</user-model>')
        finally:
            if graph is not None:
                graph.close()

        context = "\n\n".join(parts).strip()
        if len(context) <= total_budget:
            return context

        # 预算分诊：执行纪律与角色 Pack 是承重墙；先丢 user-model，再硬截断。
        keep_tags = ("<execution-discipline", "<agent-context-pack")
        kept = [part for part in parts if any(tag in part for tag in keep_tags)]
        if len(kept) < len(parts):
            context = "\n\n".join(kept).rstrip() + "\n[本轮上下文已达到总预算；用户模型按需查询。]"
        if len(context) > total_budget:
            suffix = "\n[本轮上下文已达到总预算，尾部已截断。]"
            if len(suffix) >= total_budget:
                context = suffix[:total_budget]
            else:
                context = context[: total_budget - len(suffix)].rstrip() + suffix
        return context[:total_budget]

    def pre_llm_call(
        self,
        profile: str,
        *,
        budget_chars: int | None = None,
        include_discipline: bool = True,
        skip_backend: bool = True,
    ) -> str:
        """输入 profile 名和预算，输出本轮注入文本。任何图谱故障都不抛出。

        生产纪律里后台 weaver/validator 不吃前台注入（它们的上下文由后台
        任务包提供）；`skip_backend=False` 可显式关闭这个启发式。
        """
        try:
            profile = validate_agent_id(profile)
        except ValueError:
            profile = "main"
        if skip_backend and profile in BACKEND_ROLES:
            return ""
        total_budget = max(0, int(budget_chars if budget_chars is not None else self.total_budget_chars))
        key = (profile, total_budget, bool(include_discipline), bool(skip_backend))
        now = time.monotonic()
        cached = self._cache.get(key)
        if cached and now - cached[0] < self.ttl_seconds:
            return cached[1]

        try:
            if total_budget == 0:
                text = ""
            else:
                text = self._assemble(profile, total_budget, include_discipline)
        except Exception:
            # fails soft：图谱挂了不阻塞对话。静态纪律不依赖图谱，仍可保留。
            try:
                text = (
                    '<execution-discipline trust="system">\n' + execution_discipline() + "\n</execution-discipline>"
                    if include_discipline and total_budget > 0
                    else ""
                )[:total_budget]
            except Exception:
                text = ""
        self._cache[key] = (now, text)
        return text


_ASSEMBLERS: dict[tuple[str, float, int, int, int], InjectionAssembler] = {}


def pre_llm_call(
    db_path: str,
    profile: str,
    *,
    budget_chars: int = DEFAULT_TOTAL_BUDGET_CHARS,
    ttl_seconds: float = DEFAULT_TTL_SECONDS,
    pack_budget_chars: int = DEFAULT_PACK_BUDGET_CHARS,
    user_model_budget_chars: int = DEFAULT_USER_MODEL_BUDGET_CHARS,
    include_discipline: bool = True,
    skip_backend: bool = True,
) -> str:
    """函数式便捷入口；模块级 assembler 让 60 秒 TTL 在同一进程内生效。"""
    key = (str(db_path), float(ttl_seconds), int(pack_budget_chars), int(user_model_budget_chars), int(budget_chars))
    assembler = _ASSEMBLERS.get(key)
    if assembler is None:
        assembler = InjectionAssembler(
            db_path,
            ttl_seconds=ttl_seconds,
            pack_budget_chars=pack_budget_chars,
            user_model_budget_chars=user_model_budget_chars,
            total_budget_chars=int(budget_chars),
        )
        _ASSEMBLERS[key] = assembler
    return assembler.pre_llm_call(
        profile,
        budget_chars=budget_chars,
        include_discipline=include_discipline,
        skip_backend=skip_backend,
    )
