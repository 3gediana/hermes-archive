"""explore-nightly.py — autonomous world exploration, per profile.

Each frontend agent explores the world according to its OWN role positioning
(not just main). social explores content/social trends, docs explores document/
office tools, operator explores automation/desktop tools, main explores the
user's broad interests.

Runs the exploration agent under a proper secret scope so the cron scheduler
(which strips provider keys from subprocess env) still gets a working agent
call. cron runs this script (no_agent=True); the script loads secrets itself
and spawns the agent oneshot with a profile-tailored exploration prompt.

Usage:
  python explore-nightly.py                # default: main
  python explore-nightly.py --profile docs # explore as docs

Idempotent + silent: only writes to the graph, never pushes to the user.
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import time
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from model_routing import route_args, execution_route_args
import research_usage as usage_ledger


def _remember_failed_model(failed_models: list[str], model: str) -> None:
    """Keep a small ordered exclusion list for the current retry sequence."""
    model = str(model or "").strip()
    if model and model not in failed_models:
        failed_models.append(model)
    del failed_models[:-3]


def _execution_route_for(profile: str, failed_models: list[str],
                         task_class: str = "open_semantic") -> list[str]:
    if profile != "research":
        return route_args(f"explore-{profile}")
    return execution_route_args(exclude_models=failed_models, task_class=task_class)


def _attempt_task_class(profile: str, attempt: int) -> str:
    """research 夜探首发走免费池（bounded），之后 paid 证据路由兜底。

    2026-10-23 用户拍板：15730 免费池额度充足，定时任务里边界清楚的部分先用免费
    模型省付费配额；免费 attempt 失败不等于任务坏了——落到 paid 证据路由（只从
    他最近 7 天真实用过的非 GPT 模型里选）再试。判断重的责任（selfheal/夜间
    生产）不走这条，保持 open_semantic。"""
    if profile == "research" and attempt == 0:
        return "bounded"
    return "open_semantic"

# Cron redirects stdout to a file, which makes Python block-buffer it. If the
# wrapper timeout kills the process, everything still sitting in the buffer is
# lost — and this script's only diagnostic output is the retry/error string.
# Force line buffering so every retry decision lands on disk immediately.
try:
    sys.stdout.reconfigure(line_buffering=True)
    sys.stderr.reconfigure(line_buffering=True)
except (AttributeError, ValueError):
    pass
from hermes_runtime_trace import record as trace_record
from output_parse import extract_json_object as _extract_json_object
from hermes_inline_brief import publish as publish_inline_brief

HERMES_HOME = r"<DATA_ROOT>"
PROFILES = {
    "main": HERMES_HOME,
    "social": rf"{HERMES_HOME}\profiles\social",
    "docs": rf"{HERMES_HOME}\profiles\docs",
    "operator": rf"{HERMES_HOME}\profiles\operator",
    "research": rf"{HERMES_HOME}\profiles\research",
}
SECRETS = r"<DATA_ROOT>"
PYTHON = sys.executable
ONESHOT = r"<DATA_ROOT>"

# 夜探会话的真实工具面（2026-10-22 builder，信号 node-fc83f6ff）：下面 spawn 的
# --toolsets 是显式值，会覆盖 profile config 的 platform_toolsets——operator
# profile config 里明明配了 vision/computer_use/operator/browser-bridge，会话
# 实际拿不到（能力自审实测本场仅 terminal/file/web/capability），terminal 侧只能
# 靠 PowerShell 截图+rapidocr 回退，登录态浏览器交互与真机 adb 完全不可达。
# 按 profile 分化：operator 补上定位所需的四个原语（vision=vision_analyze、
# computer_use=桌面 GUI 控制、operator=operator_computer/android_node(adb)、
# browser-bridge=bb_* 登录态浏览器），与 operator config 的 cli 段对齐；其余
# profile 维持原列表不变（不擅自扩大 token 面与动作面）。
PROFILE_TOOLSETS = {
    "main": "graph,world-sense,capability,research,web,file,terminal,skills",
    "social": "graph,world-sense,capability,research,web,file,terminal,skills",
    "docs": "graph,world-sense,capability,research,web,file,terminal,skills",
    "operator": ("graph,world-sense,capability,research,web,file,terminal,skills,"
                 "vision,computer_use,operator,browser-bridge"),
}

import paths as _paths


def _research_focus() -> str:
    """探索「搜什么」只来自选题管线的 retrieval-plan.json，本文件不写死方向。"""
    plan_path = os.path.join(_paths.RESEARCH_ROOT, "_state", "retrieval-plan.json")
    try:
        with open(plan_path, encoding="utf-8") as fh:
            plan = json.load(fh)
    except (OSError, ValueError):
        return ("选题管线本期没有生成检索计划：先按 research/_state/user-direction.json 的"
                "当前方向找别人论文或开源项目里**有证据的具体缺陷**（复现不了、论文自认局限、"
                "issue 反复出现的失败模式），不找热点；并在简报里写一行「缺 retrieval-plan」")
    direction = str(plan.get("direction") or "").strip().rstrip("。；;. ")
    tracks = []
    for track in (plan.get("tracks") or [])[:4]:
        if not isinstance(track, dict):
            continue
        name = str(track.get("name") or "").strip()
        why = str(track.get("why") or "").strip()
        keywords = "、".join(str(k) for k in (track.get("keywords") or [])[:4])
        if name:
            tracks.append(f"· {name}（{why}；关键词：{keywords}）")
    track_text = "；".join(tracks) if tracks else "（本期计划未列战线）"
    return (f"按选题管线本期计划探索。主线：{direction or '（计划未写 direction）'}。"
            f"本期战线：{track_text}。"
            "重点找别人论文或开源项目里**有证据的具体缺陷**（复现不了、论文自认局限、"
            "issue 里反复出现的失败模式），不找热点；记录时标注对主线的相关性，以及这个缺陷"
            "是否有希望用自创的小方法修好（他偏爱正结果）")

# Per-profile exploration focus: each agent learns about what matters for ITS role.
PROFILE_FOCUS = {
    "main": ("只根据近期和长期会话中用户明确表达、反复讨论或实际投入项目的主题动态选择；优先 AI 自动化、模型基础设施、Hermes、开源和用户近期主动追踪的话题，禁止把单次历史猜测或固定主题当作兴趣", "用户关心领域"),
    "social": ("社交与内容趋势（网络梗/热点话题/社交平台新玩法/用户 QQ群/微信群在聊的新东西）+ 用户社交圈背景相关趋势", "社交内容趋势"),
    "docs": ("文档与办公工具的最新动态（文档格式/PDF工具/办公软件新特性/AI文档处理）", "文档办公工具"),
    "operator": ("桌面与自动化工具最新动态（桌面自动化/AI辅助工具/浏览器自动化/设备控制）", "桌面自动化工具"),
    # 2026-11-05 用户换方向：RL × 视觉感知（面向自动驾驶，兼看具身），液态网络不再是主线。
    "research": (_research_focus(), "科研前沿动态"),
}

BASE_PROMPT = (
    "夜间自主探索（无人打扰的自主学习）："
    "0) 先看有没有你的探索技能（skills_list / skill_view 找 night-exploration 或类似），有就按它的方法执行——"
    "那是你以前沉淀的探索流程，先用起来再改进。"
    # 2026-11-25 builder（信号 node-2e2bb33b + lab/operator 单查询执行族）：
    # trajectory 近 7 天 terminal -e/-c BLOCKED 61 次 + execute_code BLOCKED 14 次 +
    # heredoc BLOCKED 11 次，共享技能 unattended-execution-channel（skills_list
    # 可见）早已给出受控通道，但夜探 run 开场不加载=撞墙后才会摸到。启动步骤显式指向。
    "0.5) 本会话是单查询无人值守模式：要跑任何 Python/Shell（包括想用 python -c/-e、execute_code、heredoc 的场合），"
    "先 skill_view unattended-execution-channel 按受控通道执行——write_file 落盘成 .py 再 python 全路径跑；"
    "要回执/长任务用 run-cmd.py（--bg 拿作业目录随时查状态）；等条件用 wait-until.py。"
    "内联执行会被审批策略 BLOCKED（无用户在场不过审批），原样重发无效，别先撞墙再绕。operator 另见 single-query-script-landing。"
    "1) 先用启动包的「已学话题」去重摘要查你已经了解过什么（派发前刚汇总的本地事实，直接采信），避免重复学习同一个话题。"
    # 2026-10-23：启动包（explore-pack.py）已在派发前汇总全量去重结果，这一步从
    # 「每次开场自己跑」改成「读包」；原命令降级为怀疑包不全时的补查逃生口。
    "1.1) 只有启动包的摘要怀疑不全或和你正在做的事矛盾时，才自己跑全量去重索引："
    "python <DATA_ROOT> --dup-only"
    "它输出已学话题的规范化主题簇与近重复对；候选主题命中任一簇就换题，不要靠记忆逐条比对。"
    "2) 用 graph_query 读图谱里用户的兴趣画像，只采用有明确来源、近期仍有效或多次出现的兴趣；不得因为旧画像里出现过某个主题就固定追踪它。"
    # 2026-10-23 他拍板：沉淀≠兴趣。图谱/DIRECTIONS/taste/启动包里的一切都是
    # 「以前记过的东西」，只回答"我以前学过"，不回答"他关心这个"。
    "硬规则：启动包、图谱、DIRECTIONS、taste 里沉淀的东西不代表用户现在感兴趣——"
    "判断与用户的相关性只能用近期证据（近期会话、在跑的项目、他明确说过的偏好），"
    "没有近期证据的关联判断不许写进任何产出。"
    "若某主题没有近期会话证据、项目证据或用户明确偏好，必须排除；尤其不要默认探索 Minecraft/MC。"
    "3) 挑 1-2 个【还没了解过】的{focus_label}。选题优先级："
    "① 先看你的好奇问题清单（world_sense_status 或图谱里的 [好奇问题]），优先解答自己一直想搞清楚的问题"
    "② 用户明确表达的偏好和隐含背景（所在城市/学校/专业/社交圈相关，如深圳大学生关注深圳/坪山/校园/实习/本地生活）。"
    "用 world_sense 主动了解最新动态/新工具/新梗（你的训练知识有截止，这些是截止后的新东西）。"
    # 2026-10-12 builder 修复（信号 node-7b2eb8b2）：terminal 直连境外/国内 HTTPS 全断时
    # （2026-10-10 夜探 GitHub 全线 000），web_extract 是唯一可用兜底但依赖单工具。
    # 补一条一次性多路探测入口：先测 9 条 REST 通道再取数，避免逐个 curl 试探烧轮次。
    # （2026-10-21 token 瘦身：解释压缩，判据保留。）
    "3.1) 联网取数前先跑一次通道探测：python <DATA_ROOT> --from-cache"
    "（30 分钟共享缓存内秒回零网络，任何 profile 探过的结果直接复用；缓存过期会自动重探并刷新）"
    "——按它给的推荐路线走，备选顶上；全部不通改 web_search/web_extract 并在简报记录通道。"
    # 2026-10-14 builder 补漏（信号 node-f4889174 的收尾）：2026-10-13 已给 operator
    # 侧补上「releases/latest vs main 双线核验 + 归属核查」，但当时只改进了
    # profiles/operator/scripts/explore-nightly.py——而 cron 的 explore-operator.py
    # 实际委派的是本文件（scripts/explore-nightly.py，见 scripts/explore-operator.py
    # 的 _HERE 解析与 cron/jobs.json 的 script 字段），等于那次修复对真实调度路径
    # 零生效。这里把同一段 4.0 步补进活文件，四 profile 共用同一条入口。
    # 前置事实（2026-10-13 已实测）：gh-repo-snapshot.py 一次并行拉仓库元数据 +
    # releases/latest + tags + 最近 5 条提交，并直接输出 release_vs_main 三态判定。
    # （2026-10-21 token 瘦身：完整规则解释内聚进脚本 --help，prompt 只留判据。）
    "4.0) GitHub 仓库版本/归属核验先跑："
    "python <DATA_ROOT> <owner/repo>"
    "——release_vs_main=ahead 时把 recent_commits 摘要一并写记忆（不得只记 tag）；"
    "owner_mismatch=true 改用 full_name 当前归属；断网时标「未核验 main 状态」。"
    "4) 对每个话题用 world_sense_record 沉淀简洁理解为世界知识（含具体事实和截至日期，不写来源字段）。"
    "若该知识与用户明确表达过的偏好/项目相关（如用户做AI自动化/CS2分析/开源），在 summary 末尾标注'对用户X有用'——"
    "只从用户明确说过的关联，不要臆造用户的兴趣。"
    "5) 重点：探索中如果发现一个【可复用的做事方法/流程】用 skill_create_light 沉淀成 SKILL.md 技能（入库前先自验）。"
    "6) 用 capability_audit 审视：这次探索暴露了你哪方面的能力缺口？记录下来。"
    "7) 好奇心：探索后，记录 1 个你自己真正想搞清楚的问题（用 world_curiosity）——"
    "不是用户问你的，是你自己觉得值得弄明白的。这会成为你未来的探索方向。"
    # 2026-10-23 他拍板的表达纪律（原话：证书门控这个词他要看吐了，一股子 AI 味；
    # 又不许因为用户是在校生就把产出写成喂饭式大白话）。沉淀/简报/记录全部适用。
    "7.5) 表达纪律（写进任何产出前先读）："
    "① 禁自造复合词——用学界本来就叫的名字；没有通用名字就用一句正常话描述它是什么"
    "（如'用可测证书决定何时长单元/剪枝/重置'），不许把两个术语粘成一个新词当创新；"
    "② 禁 AI 味套话——不写'值得注意的是/综上所述/深入探讨/赋能/抓手'，不写排比堆砌，"
    "不把一句话能说清的事扩成三段架构；清单和数字优于形容词；"
    "③ 禁喂饭式大白话——用户是相关专业在读，不是外行更不是傻子：术语照用，"
    "说人话=正常技术交流，不是把每个词翻译成婴儿语；讲解详细可以，记录和简报用同行语气；"
    "④ 每条沉淀=一个可核验事实：带日期、带证据（论文 id/数字/来源），事实和判断分开写。"
    "8) 全程静默：结果写入图谱即可，不主动推送；最后返回 JSON，除 result 外必须带 brief_markdown。"
    "brief_markdown 必须是一篇不少于300字的中文简报，包含任务责任、实际探索内容、具体学到的东西、"
    "形成的能力/想法、未验证或未完成部分、下一轮方向；不要只写成功/失败。"
    "必须使用以下五个章节标题并逐字保留：‘这个任务负责什么’、‘本次实际做了什么’、‘本次产出或形成的新想法’、"
    "‘没有完成的部分’、‘下一轮会继续什么’；每个章节至少分两段，长内容使用项目符号列表，关键结论用 **粗体**，"
    "标题前后留空行，不要把全文压成一个段落，不要使用 HTML 换行。"
    "但‘下一轮方向’只有在结果中明确写入可被下一次任务读取的 continuation.persisted=true、source 和 items/next_input 时才可写具体事项；"
    "否则必须写明：本轮没有形成会自动带入下一轮上下文的续接事项，下一次运行不会继承本段计划，不把推测写成承诺。"
    # 2026-10-27 builder（洞察 node-f74dd06f）：夜探沉淀/续接连续多晚靠模型自觉失效
    # （docs 10-26 缺收尾、social 10-26 未做开场核对、main 10-23 研究成果全部未落图）。
    # 收尾契约内加强制 checkpoint：先落图再允许收尾；续接必须写进 continuation-store
    # 才算数，口头承诺不带入下一轮。
    "收尾硬规则：写 brief 之前，本轮已研究话题必须先落图/落盘（world_sense_record / "
    "graph_write / skill_create_light 至少其一），不允许带着未沉淀的研究成果收尾；"
    "某话题确实无法沉淀（无价值/无法核验）时，在简报‘没有完成的部分’写明原因。\n"
    "有续接事项就写进 continuation-store（一条命令）：\n"
    "python <DATA_ROOT> append --agent <本agent名> --item \"<条目>\" --next-input \"<下一轮输入>\"\n"
    "——写了这条命令才有 continuation.persisted=true 的依据；没写就不许在 brief 里承诺下一轮具体事项。"
)

# 2026-10-23：启动包注入段。explore-pack.py 在派发前本地聚合（0.5s 只读），
# 把「已学话题/上次状态/续接项/兴趣证据/科研资产」垫在 prompt 最前面——
# agent 开场直接读事实，不用再跑一轮仪式命令。包缺失时本段整段不出现，
# prompt 回退到原来的自查路径（1.1 的命令就是逃生口）。
PACK_USAGE = (
    "【启动包——派发前本地汇总，直接用】\n{pack}\n"
    "使用规则：包里已汇总的事实（已学话题/上次运行/续接项/兴趣证据/科研资产）直接采信，"
    "不要为它们重新跑命令；只有内容与你正在做的具体事矛盾时才自己补查"
    "（world-knowledge-index.py --dup-only / world_sense_status / graph_query）。\n"
    # 2026-10-27 builder（洞察 node-9c5d9f52 / node-f74dd06f 复现）：continuation-store
    # 入口只给动作名不够——当晚两个独立 session 分别误判「无工具面」与「幻影文件」，
    # 正确 CLI 早在 2026-09-23 建成却连续多晚在开场核对里整体丢失。给完整命令。
    "开场续接核对（每场开场必做，一条命令，别用记忆代替）：\n"
    "python <DATA_ROOT> load --agent <本agent名>\n"
    "（载体 <DATA_ROOT>；把输出里的续接条目与本轮计划对一遍，"
    "对得上再开工，对不上以磁盘最新状态为准）。\n"
    "包里没有的东西=「未知」，不是「不存在」。\n\n"
)


def _load_secrets() -> None:
    """Load provider keys into env (cron strips them from subprocess env)."""
    try:
        with open(SECRETS, encoding="utf-8-sig") as f:
            for line in f:
                line = line.strip()
                if line and "=" in line and not line.startswith("#"):
                    k, v = line.split("=", 1)
                    k = k.strip()
                    if k and k not in os.environ:
                        os.environ[k] = v.strip()
    except OSError:
        pass


def _read_research_event_state(path: str) -> dict:
    path = os.fspath(path)
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _write_research_event_state(path: str, current: dict, status: str,
                                *, success: bool = False) -> None:
    path = os.fspath(path)
    payload = {
        "last_attempt_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "last_attempt_status": status,
        "last_success": current if success else None,
    }
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(payload, fh, ensure_ascii=False)
    os.replace(tmp, path)


def _should_skip_research_event(last: dict, current: dict) -> bool:
    """Skip only after a recent successful run observed the same source state."""
    success = last.get("last_success") if isinstance(last, dict) else None
    if not isinstance(success, dict):
        # Backward-compatible state files written before the success marker are
        # deliberately not trusted to suppress the first retry.
        return False
    if last.get("last_attempt_status") != "ok":
        return False
    if (success.get("directions_mtime") != current.get("directions_mtime")
            or success.get("taste_mtime") != current.get("taste_mtime")):
        return False
    # Long-idle safety valve BEFORE the mtime match: after N quiet days the
    # skip must expire, or a parked profile never explores again even when its
    # artifacts stopped moving.
    try:
        stamp = str(last.get("last_attempt_at") or "")
        age_days = (time.time() - time.mktime(time.strptime(stamp, "%Y-%m-%dT%H:%M:%S"))) / 86400
        if age_days > float(os.environ.get("EXPLORE_EVENT_SKIP_MAX_DAYS", "7")):
            return False
    except (ValueError, OSError):
        pass
    return True


def _research_domain_node_count(hermes_home: str) -> int:
    """Count live research:domain nodes (read-only). -1 = probe unavailable.

    Bootstrap probe for the graph-write lane (selfheal 2026-10-22): the
    2026-10-21 prompt teaches explore to write papers into research:domain,
    but the event gate could keep skipping forever (DIRECTIONS/taste only
    move when explore itself runs), so the write path stayed unexercised.
    A zero count means "never exercised" -> the gate must release one run.
    """
    db_path = os.path.join(hermes_home, "resident-agents", "graph",
                           "federated-graph.sqlite")
    if not os.path.isfile(db_path):
        return -1
    try:
        import sqlite3
        con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True,
                              timeout=2.0)
        try:
            row = con.execute(
                "SELECT COUNT(*) FROM graph_nodes WHERE namespace='research:domain'"
            ).fetchone()
        finally:
            con.close()
        return int(row[0]) if row else -1
    except Exception:
        return -1


def _append_usage_audit(profile: str, usage: dict, ok: bool, error, duration_ms: int,
                        extra: dict | None = None) -> None:
    """Append one fire's token usage to cron/usage_audit.jsonl (best-effort).

    Selfheal 2026-10-22: explore jobs spawn their own oneshot subprocess, so
    the cron scheduler never audits them — the token ledger (and therefore
    research-metrics.py explore_tokens / failed_runs) stayed at runs=0 forever
    while 503-starved fires went invisible. Mirror the cron audit schema
    (job_id containing "explore-<profile>" is what the metrics parser greps).
    Selfheal 2026-10-24: budget refusals ("never launched") must be
    distinguishable from real failures — extra carries structured fields
    (budget_exhausted / budget_remaining_seconds / budget_seconds) so
    research-metrics can split them out of failed_runs.
    """
    path = os.path.join(HERMES_HOME, "cron", "usage_audit.jsonl")
    entry = {
        "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "job_id": f"explore-{profile}",
        "prompt_tokens": usage.get("input_tokens"),
        "completion_tokens": usage.get("output_tokens"),
        "total_tokens": usage.get("total_tokens"),
        "model": usage.get("model"),
        "duration_ms": int(duration_ms),
        "error": (str(error)[:400] if error else None),
    }
    if isinstance(extra, dict):
        entry.update({k: v for k, v in extra.items() if v is not None})
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry, ensure_ascii=False) + "\n")
    except OSError as exc:
        print(f"[explore-{profile}] usage audit append failed: {exc}", file=sys.stderr)


def _continuation_guard_command(profile: str, output: str) -> list[str]:
    """Build a bounded guard call; never pass the agent's raw output to a CLI."""
    guard = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                         "explore-continuation-guard.py")
    signal = "explore graph_query" if str(output or "").strip() else ""
    return [PYTHON, guard, "--profile", profile, "--stdout", signal]


def _run_continuation_guard(profile: str, output: str) -> dict:
    try:
        proc = subprocess.run(
            _continuation_guard_command(profile, output), capture_output=True,
            text=True, encoding="utf-8", errors="replace", timeout=60,
        )
        return {"returncode": proc.returncode,
                "stdout": (proc.stdout or "")[-500:],
                "stderr": (proc.stderr or "")[-200:]}
    except Exception as exc:
        return {"returncode": None, "error": f"{type(exc).__name__}: {exc}"}


def _landed_scripts_pickup(profile: str) -> dict:
    """docs 落盘待执行脚本的 nightly 接续（2026-10-23 builder，信号 node-00bcd0c5）。

    docs 受限会话（无 terminal）按 capability-degraded-docs 协议把待执行脚本
    落盘到 profile scripts 目录，历来靠「有 terminal 的会话偶遇」才首跑——
    caj-kdh-nh-convert 实测等了 6 天。这里在每个 docs 夜探收尾时批量接续：
    landed-scripts.py run-pending 逐条冒烟并回填登记表。fail-open：任何失败
    只记 stage，不拖死夜探主流程。仅 docs 分支启用（登记表是 docs 私有的）。
    """
    if profile != "docs":
        return {"status": "not-applicable"}
    tool = os.path.join(HERMES_HOME, "profiles", "docs", "scripts",
                        "landed-scripts.py")
    if not os.path.isfile(tool):
        return {"status": "skipped", "reason": "landed-scripts.py not found"}
    try:
        proc = subprocess.run(
            [PYTHON, tool, "run-pending"], capture_output=True,
            text=True, encoding="utf-8", errors="replace", timeout=180,
        )
        out = (proc.stdout or "").strip()
        try:
            payload = json.loads(out) if out.startswith("{") else {"raw": out[-300:]}
        except ValueError:
            payload = {"raw": out[-300:]}
        return {"returncode": proc.returncode, **payload}
    except Exception as exc:
        return {"returncode": None, "error": f"{type(exc).__name__}: {exc}"}


def _build_explorer_pack(profile: str) -> str | None:
    """派发前生成本次启动包（本地秒级只读）；失败不阻塞探索（回退自查路径）。"""
    script = os.path.join(os.path.dirname(os.path.abspath(__file__)), "explore-pack.py")
    if not os.path.isfile(script):
        return None
    try:
        proc = subprocess.run(
            [PYTHON, script, "--profile", profile],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=120)
        if proc.returncode != 0:
            return None
        payload = json.loads((proc.stdout or "").strip() or "{}")
        path = str(payload.get("path") or "")
        if not path or not os.path.isfile(path):
            return None
        with open(path, encoding="utf-8") as fh:
            text = fh.read().strip()
        return text or None
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return None


def _build_prompt(profile: str) -> str:
    """组装本 profile 的夜探 prompt（纯函数，便于自检；启动包在调用方追加）。"""
    # The logical Main agent now runs from the root profile home; resident
    # profiles keep their own isolated homes.
    focus, focus_label = PROFILE_FOCUS[profile]
    prompt = BASE_PROMPT.format(focus_label=focus_label) + f"\n本次探索方向：{focus}"
    if profile == "main":
        prompt += (
            "\n硬性选题门槛：最终选题必须在返回 JSON 的 selection_evidence 中列出至少两条"
            "来自近期/长期会话或图谱的具体证据（来源和日期）。没有证据的主题不得探索。"
            "若选题是 Minecraft/MC，必须证明用户近期明确主动讨论或正在投入，否则该选题判定无效并重新选择。"
        )
    if profile == "research":
        # 2026-10-21：research 夜探的嘴边管线+图谱写入指示（首跑后补——
        # 首跑没这段，agent 不知道有 CLI 和图谱通道，只能按四居民流程写
        # world_sense_record，research:domain 永远是空的）。
        prompt += (
            "\n【科研扫描专属——你的嘴边管线，直接用别自己拼】"
            "\n1) 扫描：python <DATA_ROOT> --query \"<关键词>\" --days 30 --max 10 --dedupe-against <DATA_ROOT>"
            "\n   检索词要具体（如 'pixel-based reinforcement learning autonomous driving failure'、'visual world model sim-to-real gap'），一条命令出候选清单（已对着 DIRECTIONS.md 去重）。"
            "\n2) 高价值候选读全文：python <DATA_ROOT> <arxiv id>"
            "\n   PDF 落 G 盘论文库。硬性规矩：判断必须基于全文，摘要只用于初筛。"
            "\n3) 图谱写入（关键——扫到的论文要进领域图谱，不是只写文件）："
            "\n   用 graph_write_knowledge(target_scope='agent', target_agent_id='research', kind='paper', statement='标题+方法+结果要点(300字内)', aliases='<arxiv id>')"
            "\n   缺口判断写 kind='gap'（statement=缺口描述），方向写 kind='direction'。"
            "\n   读全文后补边：与相关论文的关系用 graph 的边（cites/extends/contrasts/same-problem）。"
            "\n   连边前核实引用关系/影响力：lit_query 工具（action=citations, dir=in/out；"
            "\n   S2 限流就 source=openalex）——边是图谱的骨头，凭记忆连边=编造。"
            "\n4) DIRECTIONS.md 信号池追加：标题+arxiv id+日期+缺口判断+相关性标注。"
            "\n4.5) 主动观察（自主问题发现——你的核心价值）：对高相关论文用的模型/工具，"
            "不只读论文，动手用——跑边界案例看失效（使用层）、用 repr_analyze 看内部表征"
            "（内部层）、对比版本退化（版本层）。观察到的现象用 hypothesis_track 记"
            "（机制假设+可证伪预测+失败条件）。习以为常的东西最值得观察——每次版本更新"
            "都是别人挑过的问题，你要挑他们没挑的。方法论见 profiles/research/ACTIVE-DISCOVERY.md。"
            "\n4.6) 品味养成（拒稿语料已全量在本地）：taste_mine(action=sample, decision=reject, "
            "n=1) 抽一篇拒稿评审细读——这论文为什么死、自己的课题会不会同样死；真有新死法"
            "才 taste_record（方案级才记）。"
            "\n4.7) 选题纪律（2026-10-24 用户拍板修正：探索≠立项）：探索只负责跟上前沿、"
            "攒信号——发现值得做的题，就把它写成图谱的 gap/direction 节点和 DIRECTIONS.md 条目"
            "（带 arXiv id/日期/缺口判断/与课题相关性），**不要**在结果里输出 research_candidates、"
            "不要做立项判断；立项由每天 13:00 的选题官（topic-proposal，付费强模型深读全文后）负责。"
            "你攒的信号质量决定选题官的起点：每条 gap 写清「缺什么证据、最近的近邻是谁」。"
            "\n4.8) 云端检索外脑（资料边界拓展，2026-10-24 用户拍板）："
            "python <DATA_ROOT> status 看挂起请求。"
            "分工：你消化 INDEX 里世界知识类的条目（关键事实+来源进图谱/DIRECTIONS），"
            "近邻证据类的留给 13:00 选题官消化——开场先读 <DATA_ROOT>，"
            "把 digested=false 且属于你分工的条目消化掉（重复已有内容的跳过——结果去重），"
            "消化完把对应行改 digested=true——搜过的是资产，不重复搜。"
            "写图谱时两条纪律让它长成网络：graph_write_knowledge 的 aliases 放 arXiv id"
            "（换措辞重写自动归并不长重复节点）、link_to 连到相关节点（type+一句话 why）"
            "——孤岛节点在选题官全景测绘里等于不存在。"
            "遇到本地通道查不动、值得 Google 深挖的广度问题（领域综述/概念辨析/近邻全谱），"
            "用 gemini-bridge.py submit --origin explore 提交（标题会被去重：submit 返回 duplicate="
            "已有人在问，等那份结果，别重提——这是保护云端配额；确需重查才 --allow-duplicate）。"
            "正式准入必须生成 admission.json 并通过 scripts/research-topic-admission.py："
            "schema=research-topic-admission/v1，字段含 research_question、closest_work（至少2条，"
            "每条 title/source/date/what_it_did/difference/full_text_checked=true）、contribution_type"
            "（new_mechanism/new_theory/new_measurement/new_phenomenon/new_systematic_finding）、"
            "non_incremental_argument、real_validation_path、toy_only_risk、user_fit_evidence、"
            "stop_if_not_novel、first_milestone（accepted+验收标准+真实证据文件）。仅图谱/近期会话"
            "兴趣信号不能证明新颖；模型/免费额度不能证明用户品味。只有真实模型+真实 benchmark 路径、"
            "非增量贡献论证及首个里程碑证据全齐才可 admitted；没过只 screening，不开始实验。"
            "\n5) 步步为营：每扫完一个选题就落盘（DIRECTIONS.md+图谱），API 断线是常态。"
            "\n全程静默（拉取式），最后按 BASE_PROMPT 的五章节 brief_markdown 交付。"
        )
    if profile == "social":
        # 2026-10-19 builder（信号 node-53218d50）：social 夜探要验证公开趋势
        # 是否落地用户群聊，但 oneshot 会话没有 qq_*/wechat_*/telegram_* 原生
        # 工具面——2026-10-19 实测 agent 把「工具面未知或不可用」当成阻塞，
        # 放弃了落地验证。本地归档直调三平台 2026-10-10 起实测可用（10-19 复测
        # telegram 135 万条、新鲜到分钟），缺的不是能力而是 prompt 里的一句话。
        # 2026-10-20 builder（洞察 node-3321ace4）：三平台命令散落在技能里，夜探
        # 逐个换解释器/拼路径执行摩擦高；补趋势落地验证探针 trend-landing-probe.py
        # （一条命令覆盖三侧，输出命中数/首末次/语境+新鲜度），prompt 首选探针。
        prompt += (
            "\n归档落地核验（趋势是否进入用户群聊）：本会话没有 qq_*/wechat_*/telegram_* "
            "原生工具面不是阻塞——首选跑趋势落地验证探针（一条命令覆盖 telegram/QQ/微信三侧）："
            "python <DATA_ROOT> <趋势关键词>"
            "（输出每侧命中数/首末次出现/代表语境与三侧归档新鲜度，结果落盘 trend-landing-checks.jsonl）；"
            "探针报错或入口缺失时，退回 local-archive-cli-direct-call 技能的三平台命令"
            "（先 stats/status 看新鲜度与覆盖起点，再检索；全程只读）。检索命中数、首末次出现"
            "时间与代表语境写进 brief_markdown，作为「趋势是否落地」的证据；查不到按 "
            "陈旧/解析失败/真空窗 三口径区分，不直接断言未传播。"
        )
    return prompt


def _run_explore(profile: str, deadline: float | None = None) -> dict:
    """Run the exploration agent via oneshot under the profile's secret scope."""
    # The logical Main agent now runs from the root profile home; resident
    # profiles keep their own isolated homes.
    home = HERMES_HOME if profile == "main" else PROFILES[profile]
    prompt = _build_prompt(profile)
    # 2026-10-23：派发前生成本次启动包垫在 prompt 最前面（本地 0.5s 只读）；
    # 生成失败不阻塞——回落到 prompt 里的自查路径（1.1 的命令是逃生口）。
    pack_md = _build_explorer_pack(profile)
    if pack_md:
        prompt = PACK_USAGE.format(pack=pack_md) + prompt
    env = os.environ.copy()
    env["HERMES_HOME"] = home
    env["HERMES_AGENT_HOME"] = home
    # Expose the profile explicitly so plugins (skill_create_light etc.) route
    # their artifacts to THIS profile's dir, not a default/main one.
    env["HERMES_PROFILE"] = "default" if profile == "main" else profile
    env["HERMES_PYTHON"] = r"<DATA_ROOT>"
    # 2026-10-21 事件驱动门（优化项 008，参考 resident-graph 的事件监控模式：
    # 有动静才触发，没动静 no_agent 不烧 token）。research 夜探前置检查——
    # DIRECTIONS.md/taste.md 的 mtime 相对上次跑过之后有没有变化；另带
    # research:domain 零节点 bootstrap（2026-10-22 selfheal，见 skip 分支）。
    # 没变化且图谱写入通道已启用过 = 没有新方向/新品味/新论文可扫，跳过。
    # 2026-10-23（P1-2）：outbox 里还有「探索成功但候选未入库」的欠账时，
    # 即使 mtime 没变也不许跳——那正是崩溃丢候选的窗口。
    research_event_ctx: dict | None = None
    if profile == "research":
        research_root = os.environ.get(
            "INTEGRATION_RESEARCH_ROOT", os.path.join(HERMES_HOME, "research"))
        state_file = os.path.join(research_root, "_metrics", "explore-last-run.json")
        try:
            last = _read_research_event_state(state_file)
            def _mtime(path):
                return os.path.getmtime(path) if os.path.isfile(path) else 0
            directions = os.path.join(research_root, "DIRECTIONS.md")
            taste = os.path.join(research_root, "taste.md")
            current = {
                "directions_mtime": _mtime(directions),
                "taste_mtime": _mtime(taste),
            }
            if _should_skip_research_event(last, current) and not _outbox_has_recoverable():
                # 2026-10-22 selfheal：图谱写入通道 bootstrap——research:domain
                # 为 0 = 10-21 加的写入指示从未被真实执行过（事件门等
                # DIRECTIONS/taste 变化，而它们只由 explore 自己推进，形成
                # 空转死锁）。此时无视节流放行一次；写入成功后节点数 > 0，
                # 门自动恢复正常节流。探针不可用（-1）时维持原判不烧 token。
                if _research_domain_node_count(HERMES_HOME) == 0:
                    print(json.dumps({
                        "role": "explore-nightly", "profile": "research",
                        "status": "gate-bootstrap",
                        "detail": "事件门本应 skip，但 research:domain 节点数为 0："
                                  "图谱写入通道从未执行过，放行一次做 bootstrap",
                    }, ensure_ascii=False))
                else:
                    return {"ok": True, "skipped": True,
                            "result": {"status": "skipped",
                                       "reason": "事件驱动门：上次成功后 DIRECTIONS.md/taste.md 无变化，跳过不烧 token"}}
            # 只登记 attempt，不把未执行成功的输入状态伪装成 last_success。
            _write_research_event_state(state_file, current, "started")
            research_event_ctx = {"state_file": state_file, "current": current}
        except Exception as exc:
            # 门检查失败不阻塞（fail-open：宁可多跑一次不错过）
            print(f"[explore-research] 事件门检查失败，放行：{exc}", file=sys.stderr)
    import tempfile
    fd, prompt_path = tempfile.mkstemp(suffix=".txt", prefix=f"explore-{profile}-")
    usage_fd, usage_path = tempfile.mkstemp(suffix=".json", prefix=f"explore-{profile}-usage-")
    os.close(usage_fd)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(prompt)
    # Retry/backoff knobs: pool starvation windows change (fewer explore jobs,
    # a faster pool); env-tunable without editing the retry loop.
    attempts = int(os.environ.get("EXPLORE_ATTEMPTS", "3"))
    backoff_base = int(os.environ.get("EXPLORE_BACKOFF_BASE_SECONDS", "60"))
    # 2026-11-05：三个不同模型各 900s 全超时（换方向后检索面变大），单次放宽到 1200s。
    base_timeout = int(os.environ.get("EXPLORE_TIMEOUT_SECONDS", "1200"))
    result: dict = {}
    t0 = time.time()
    failed_models: list[str] = []
    stage_route: dict = {}
    # 2026-10-28 下午场：每次 attempt 的路由/结局都留档。原来只记最后一次，
    # 3×900s 全挂时看不出「挂起模型排除」到底生没生效（10-28 实测：日志里
    # 只剩 attempt 3 的路由，前两次无从复盘），下次照样白烧 45 分钟。
    attempt_log: list[dict] = []

    def _budgeted_sleep(seconds: float) -> None:
        if deadline is None:
            time.sleep(seconds)
            return
        remaining = deadline - time.monotonic()
        if remaining > 0:
            time.sleep(min(seconds, remaining))

    try:
        for attempt in range(attempts):
            # 2026-10-23（P1-12）：探索+简报共享一条 monotonic 预算线；预算
            # 见底时不再发起新模型调用，写出可重试状态交给下一轮。
            remaining = None if deadline is None else deadline - time.monotonic()
            if remaining is not None and remaining <= 120:
                result = {"ok": False, "budget_exhausted": True,
                          "budget_remaining_seconds": int(remaining),
                          "budget_seconds": int(os.environ.get(
                              "EXPLORE_TOTAL_BUDGET_SECONDS", "12600")),
                          "error": "explore budget_exhausted: %.0fs left before launch" % remaining}
                break
            attempt_timeout = (base_timeout if remaining is None
                               else max(60, min(base_timeout, int(remaining) - 60)))
            try:
                task_class = _attempt_task_class(profile, attempt)
                routed = _execution_route_for(profile, failed_models, task_class)
                stage_route = {"task_class": task_class, "attempt": attempt + 1,
                               "route": _route_summary(routed)}
                attempt_log.append({"attempt": attempt + 1,
                                    "task_class": task_class,
                                    "route": _route_summary(routed),
                                    "excluded_models": list(failed_models)})
                proc = subprocess.run(
                    [PYTHON, ONESHOT, prompt_path, *routed,
                     "--toolsets", PROFILE_TOOLSETS.get(profile, PROFILE_TOOLSETS["main"]),
                     "--usage-file", usage_path],
                    capture_output=True, text=True, encoding="utf-8", errors="replace",
                    timeout=attempt_timeout,
                    env=env,
                )
            except subprocess.TimeoutExpired:
                result = {
                    "ok": False,
                    "error": "explore agent timed out after %ss (attempt %d/%d)" % (
                        attempt_timeout, attempt + 1, attempts,
                    ),
                }
                try:
                    with open(usage_path, encoding="utf-8") as fh:
                        failed_usage = json.load(fh)
                    _remember_failed_model(failed_models, failed_usage.get("model"))
                except (OSError, ValueError, TypeError, AttributeError):
                    failed_usage = {}
                # 2026-10-25: 挂起形态（首个 API 调用 900s 未返回）时 usage 文件
                # 没有 model 记录，旧逻辑只记得住「有响应的慢模型」——同一挂起模型
                # 会被 attempt 2/3 原样重试再挂（实证：volc-ark 连挂 900s×2，
                # 整夜报废）。路由参数里就带 --model，超时也无条件记住并排除。
                if not failed_usage.get("model"):
                    routed_model = ""
                    for idx, flag in enumerate(routed or []):
                        if str(flag) == "--model" and idx + 1 < len(routed or []):
                            routed_model = str(routed[idx + 1])
                            break
                    _remember_failed_model(failed_models, routed_model)
                if attempt_log:
                    attempt_log[-1]["outcome"] = "timeout"
                    attempt_log[-1]["error"] = result.get("error")
                    attempt_log[-1]["excluded_after"] = list(failed_models)
                if attempt < attempts - 1:
                    # Five explore jobs share one 90-minute window against a
                    # single model pool. A timeout is nearly always pool
                    # starvation, not a broken prompt: back off so the other
                    # jobs drain before spending another attempt.
                    _budgeted_sleep(backoff_base * (attempt + 1))
                    continue
                break
            if proc.returncode != 0:
                error_text = (proc.stderr or proc.stdout or "")[:400]
                result = {"ok": False, "error": error_text}
                try:
                    with open(usage_path, encoding="utf-8") as fh:
                        failed_usage = json.load(fh)
                    failed_model = str(failed_usage.get("model") or "").strip()
                    if failed_model:
                        _remember_failed_model(failed_models, failed_model)
                    result["failed_model"] = failed_model or None
                    if attempt_log:
                        attempt_log[-1]["outcome"] = "nonzero-exit"
                        attempt_log[-1]["error"] = error_text
                        attempt_log[-1]["excluded_after"] = list(failed_models)
                except (OSError, ValueError, TypeError, AttributeError):
                    pass
                # 失败分类（2026-10-21）：auth/capacity/logic 不值得同路径盲试
                # 3 次——立即 break 把预算留给人工/下轮；transient/provider 才退避重试。
                # 2026-10-23：免费首发（bounded）例外——免费池失败≠任务坏了，
                # paid 证据路由兜底必须试到，所以首发不 break，落到退避重试。
                try:
                    from task_failure_classify import classify as _cls
                    kind = _cls(error_text)["category"]
                    result["failure_kind"] = kind
                    bounded_first = (profile == "research" and attempt == 0)
                    if kind in ("auth", "logic") or (kind == "capacity" and attempt >= 0):
                        if not bounded_first:
                            break
                except Exception:
                    pass
            else:
                out = (proc.stdout or "").strip()
                parsed = _extract_json_object(out)
                if parsed is None:
                    parsed = out
                result = {"ok": True, "result": parsed}
                if profile == "research":
                    # 2026-10-23（P1-11）：research 的 returncode=0 不等于业务
                    # 成功——非 dict、缺 research_candidates、空候选无理由、
                    # 字段类型错，一律是契约违约：不推水位，原始输出留证。
                    ok_contract, reason = _validate_explore_result_contract(parsed, profile)
                    if not ok_contract:
                        try:
                            _outbox_save(parsed, status="invalid_contract", error=reason)
                        except OSError:
                            pass
                        result = {"ok": False,
                                  "error": "explore_result_contract:" + reason,
                                  "contract_violation": reason,
                                  "result": parsed}
                    elif research_event_ctx is not None:
                        # 2026-10-23（P1-2）：结果先落 durable outbox，再谈
                        # 成功；入库确认之前水位不推。
                        try:
                            result["outbox_id"] = _outbox_save(
                                parsed, status="pending_ingestion",
                                event_context=research_event_ctx)
                        except OSError as exc:
                            result["ok"] = False
                            result["error"] = f"explore_outbox_write_failed: {exc}"
                if profile == "main" and isinstance(parsed, dict):
                    evidence = parsed.get("selection_evidence")
                    has_enough_evidence = isinstance(evidence, list) and len(evidence) >= 2
                    if not has_enough_evidence:
                        result["ok"] = False
                        result["error"] = "exploration_selection_evidence_missing"
                    text = json.dumps(parsed, ensure_ascii=False).lower()
                    if ("minecraft" in text or "maincraft" in text or "\u6211\u7684\u4e16\u754c" in text) and not has_enough_evidence:
                        result["ok"] = False
                        result["error"] = "unsupported_fixed_topic"
            if not result.get("ok") and attempt < attempts - 1:
                _budgeted_sleep(backoff_base * (attempt + 1))
                continue
            if attempt_log and "outcome" not in attempt_log[-1]:
                attempt_log[-1]["outcome"] = "ok" if result.get("ok") else "failed"
                attempt_log[-1]["error"] = result.get("error")
            break
        if isinstance(result, dict) and stage_route:
            result["stage_model"] = stage_route
        # 2026-10-28 下午场：每次 attempt 的路由+排除名单+结局全留档，
        # 让「45 分钟烧掉却没产品」的失败下一次能一眼定位（换模型有没有生效）。
        if isinstance(result, dict) and attempt_log:
            result["attempts_detail"] = attempt_log
        try:
            with open(usage_path, encoding="utf-8") as fh:
                usage = json.load(fh)
        except (OSError, ValueError, TypeError):
            usage = {}
        if isinstance(usage, dict):
            result["session_id"] = str(usage.get("session_id") or "").strip() or None
            result["usage"] = {key: usage.get(key) for key in ("session_id", "model", "provider", "completed") if usage.get(key) is not None}
        if research_event_ctx is not None:
            # 2026-10-23（P1-2）：水位只在候选入库确认后由 outbox 终结逻辑推进
            # （_finalize_outbox_ingestion）。这里只登记尝试状态；成功但入库
            # 未确认时 last_success 保持空，事件门下一轮不会 skip。
            try:
                _write_research_event_state(
                    research_event_ctx["state_file"], research_event_ctx["current"],
                    "ok" if result.get("ok") else "failed",
                    success=False,
                )
            except Exception as exc:
                print(f"[explore-research] 事件状态写入失败：{exc}", file=sys.stderr)
        if isinstance(result, dict) and research_event_ctx is not None:
            result["research_event_context"] = research_event_ctx
        # Token 审计（2026-10-22 selfheal）：oneshot 子进程不进 cron 审计，
        # 这里补一行让仪表盘的 explore_tokens/failed_runs 看得见真实消耗与失败。
        # 2026-10-24 selfheal：budget 拒绝带结构化字段——"没 launch"不是探索
        # 失败，metrics 据此分离，避免 failed_runs 被重试触发的拒绝灌水。
        budget_extra = None
        if isinstance(result, dict) and result.get("budget_exhausted"):
            budget_extra = {
                "budget_exhausted": True,
                "budget_remaining_seconds": result.get("budget_remaining_seconds"),
                "budget_seconds": result.get("budget_seconds"),
            }
        _append_usage_audit(
            profile, usage if isinstance(usage, dict) else {},
            bool(result.get("ok")), result.get("error"),
            int((time.time() - t0) * 1000),
            extra=budget_extra,
        )
        if profile == "research":
            try:
                usage_ledger.record(
                    "explore-research", usage if isinstance(usage, dict) else {},
                    ok=bool(result.get("ok")),
                    error_kind=str(result.get("error") or "")[:80] or None,
                    extra={"attempts": attempt + 1})
            except Exception:
                pass
        return result
    finally:
        try:
            os.remove(prompt_path)
        except OSError:
            pass
        try:
            os.remove(usage_path)
        except OSError:
            pass


def _research_approval_ingest(candidates: list[dict]) -> dict:
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "research-approvals.py")
    import importlib.util
    scripts_dir = os.path.dirname(path)
    if scripts_dir not in sys.path:
        sys.path.insert(0, scripts_dir)
    spec = importlib.util.spec_from_file_location("research_approvals", path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"cannot load research approvals module: {path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.ingest_candidates(candidates)


def _ingest_research_candidates(payload: dict) -> dict:
    if not isinstance(payload, dict):
        return {"status": "none", "candidate_ids": []}
    candidates = payload.get("research_candidates")
    if not isinstance(candidates, list) or not candidates:
        return {"status": "none", "candidate_ids": []}
    result = _research_approval_ingest(candidates)
    return result if isinstance(result, dict) else {"status": "failed", "candidate_ids": []}


# ---- 探索结果契约（P1-11）+ 候选 durable outbox（P1-2）---------------------
#
# 旧行为：oneshot returncode=0 → parsed 不是 dict 也当成功 → 「探索成功、
# 无候选、无审批批、水位推进」——非 JSON 文本一路伪装成业务成功。
# 新契约（research profile）：
#   * result 必须是 JSON object；
#   * 必须带 research_candidates 列表；
#   * 合法空候选必须显式给 no_candidate_reason；
#   * 每条候选 title/research_question 必须是非空字符串。
# 违反契约 = 探索失败（不推水位），原始输出存 outbox 留证（invalid_contract
# 不自动重放——数据本身坏了，重放也不会好）。

def _validate_explore_result_contract(parsed, profile: str):
    """返回 (ok, reason)。reason 为 None 表示通过。

    2026-10-24 修正：探索只做前沿跟踪，不再生产立项候选——契约不再
    要求 research_candidates（那是选题官 topic-proposal 的契约）。但
    P1-11 的初衷保留：research 的 returncode=0 不等于业务成功，结果
    必须是 JSON dict；顺手带回的 research_candidates 若形状非法仍判
    违约（防坏数据），但探索侧不会把它入库。
    """
    if profile != "research":
        return True, None
    if not isinstance(parsed, dict):
        kind = ("json_array" if isinstance(parsed, list)
                else "empty" if parsed is None or str(parsed).strip() == ""
                else "json_scalar" if not isinstance(parsed, str) else "not_json")
        return False, kind
    candidates = parsed.get("research_candidates")
    if candidates is not None:
        if not isinstance(candidates, list):
            return False, "research_candidates_not_list"
        for index, candidate in enumerate(candidates):
            if not isinstance(candidate, dict):
                return False, f"candidate_{index}_not_object"
            for field in ("title", "research_question"):
                value = candidate.get(field)
                if not isinstance(value, str) or not value.strip():
                    return False, f"candidate_{index}_{field}_invalid"
    return True, None


def _outbox_dir() -> str:
    return os.path.join(_research_state_root(), "_state", "explore-outbox")


def _outbox_path(run_id: str) -> str:
    return os.path.join(_outbox_dir(), f"{run_id}.json")


def _outbox_save(payload: dict, *, status: str, event_context: dict | None = None,
                 error: str = "") -> str:
    """探索结果先落 outbox 再推水位（P1-2 方案 A+C）。

    oneshot 成功与候选入库之间父进程崩掉，旧行为下候选只存在于内存里，
    第二晚事件门可能因为 mtime 没变直接 skip——候选永久丢失。outbox 让
    「探索成功」与「候选已入库」变成两个可分别确认的持久事实。
    """
    run_id = time.strftime("%Y%m%d-%H%M%S") + "-" + os.urandom(4).hex()
    entry = {
        "schema": "explore-outbox/v1",
        "run_id": run_id,
        "profile": "research",
        "status": status,          # pending_ingestion / ingested / failed_ingestion / invalid_contract
        "attempts": 0,
        "created_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "result": payload,
    }
    if event_context:
        entry["event_context"] = event_context
    if error:
        entry["error"] = str(error)[:500]
    os.makedirs(_outbox_dir(), exist_ok=True)
    tmp = _outbox_path(run_id) + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(entry, fh, ensure_ascii=False)
    os.replace(tmp, _outbox_path(run_id))
    return run_id


def _outbox_load(run_id: str) -> dict:
    try:
        with open(_outbox_path(run_id), encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _outbox_update(entry: dict) -> None:
    tmp = _outbox_path(entry["run_id"]) + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(entry, fh, ensure_ascii=False)
    os.replace(tmp, _outbox_path(entry["run_id"]))


def _outbox_recoverable_entries(max_attempts: int = 3) -> list[dict]:
    """pending_ingestion / 未到重试上限的 failed_ingestion 条目。"""
    output = []
    directory = _outbox_dir()
    if not os.path.isdir(directory):
        return output
    for name in sorted(os.listdir(directory)):
        if not name.endswith(".json"):
            continue
        try:
            with open(os.path.join(directory, name), encoding="utf-8") as fh:
                entry = json.load(fh)
        except (OSError, ValueError):
            continue
        if not isinstance(entry, dict):
            continue
        if entry.get("status") == "pending_ingestion":
            output.append(entry)
        elif (entry.get("status") == "failed_ingestion"
              and int(entry.get("attempts") or 0) < max_attempts):
            output.append(entry)
    return output


def _outbox_has_recoverable() -> bool:
    return bool(_outbox_recoverable_entries())


def _finalize_outbox_ingestion(entry: dict, ingestion: dict,
                               *, max_attempts: int = 3) -> dict:
    """入库结果回写 outbox；成功时推事件水位（水位 = 最后一步）。"""
    status = str(ingestion.get("status") or "failed")
    if status in {"pending_approval", "empty", "none"}:
        entry["status"] = "ingested"
        entry["ingestion"] = {
            "status": status, "batch_id": ingestion.get("batch_id"),
            "candidate_ids": ingestion.get("candidate_ids"),
            "ingested_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        }
        entry.pop("error", None)
        _outbox_update(entry)
        _advance_event_watermark(entry)
        return {"status": "ingested", "outbox_id": entry.get("run_id")}
    if status == "rejected":
        # placeholder 候选是数据质量问题，重放不会变好：终态留证。
        entry["status"] = "rejected_terminal"
        entry["ingestion"] = ingestion
        _outbox_update(entry)
        return {"status": "rejected_terminal", "outbox_id": entry.get("run_id")}
    entry["status"] = "failed_ingestion"
    entry["attempts"] = int(entry.get("attempts") or 0) + 1
    entry["error"] = str(ingestion.get("error") or status)[:500]
    entry["last_failed_at"] = time.strftime("%Y-%m-%dT%H:%M:%S")
    _outbox_update(entry)
    if entry["attempts"] >= max_attempts:
        entry["status"] = "failed_terminal"
        _outbox_update(entry)
        return {"status": "failed_terminal", "outbox_id": entry.get("run_id")}
    return {"status": "failed_ingestion", "outbox_id": entry.get("run_id"),
            "attempts": entry["attempts"]}


def _advance_event_watermark(entry: dict) -> None:
    """outbox 确认入库后才允许推事件门水位（P1-2：水位=可恢复的成功）。"""
    context = entry.get("event_context") or {}
    state_file = context.get("state_file")
    current = context.get("current")
    if not state_file or not isinstance(current, dict):
        return
    try:
        _write_research_event_state(state_file, current, "ok", success=True)
    except Exception as exc:
        print(f"[explore-research] 水位推进失败（outbox {entry.get('run_id')} 已入库，"
              f"下一轮事件门会重复一次探索，候选靠幂等去重兜底）：{exc}", file=sys.stderr)


def _replay_pending_outbox() -> list[dict]:
    """启动时补账：探索成功但候选入库未确认的，先重放进库再推水位。"""
    outcomes = []
    for entry in _outbox_recoverable_entries():
        payload = entry.get("result")
        if not isinstance(payload, dict):
            entry["status"] = "invalid_terminal"
            entry["error"] = "replay payload is not a dict"
            _outbox_update(entry)
            outcomes.append({"status": "invalid_terminal", "outbox_id": entry.get("run_id")})
            continue
        try:
            ingestion = _ingest_research_candidates(payload)
        except Exception as exc:
            ingestion = {"status": "failed", "error": f"{type(exc).__name__}: {exc}"}
        outcomes.append(_finalize_outbox_ingestion(entry, ingestion))
    return outcomes


def _record_candidate_ingestion(result: dict) -> dict:
    if not isinstance(result, dict) or not result.get("ok") or not isinstance(result.get("result"), dict):
        return result
    try:
        ingested = _ingest_research_candidates(result["result"])
    except Exception as exc:
        ingested = {"status": "failed", "error": f"{type(exc).__name__}: {exc}"}
    result["candidate_ingestion"] = ingested
    # outbox 终结（P1-2）：入库确认成功才推事件水位；失败留在 outbox 等重放。
    outbox_entry = _outbox_load(result["outbox_id"]) if result.get("outbox_id") else {}
    if outbox_entry:
        result["outbox_finalization"] = _finalize_outbox_ingestion(outbox_entry, ingested)
    else:
        context = result.get("research_event_context")
        if isinstance(context, dict):
            _advance_event_watermark({"event_context": context})
    if ingested.get("status") == "failed":
        result["ok"] = False
        result["error"] = "research_candidate_persistence_failed: " + str(ingested.get("error") or "unknown")
    return result


def _detect_profile() -> str:
    """Derive the profile from the script's own path (each profile's scripts dir)
    or HERMES_PROFILE / HERMES_HOME — so cron can run this without --profile."""
    for src in (os.environ.get("HERMES_PROFILE", ""),
                os.path.basename(os.path.dirname(os.environ.get("HERMES_HOME", ""))),
                os.path.basename(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))):
        if src in PROFILES:
            return src
    return "main"


# 阶段级模型策略（2026-10-23 他拍板：不同阶段可以用不同模型——探索免费优先，
# 简报付费，入库是确定性步骤不调模型；既不全程免费，也不全程付费）。
# 简报的付费不是"试一次就完"：调用侧会沿"用过且在榜"的付费证据路由逐个
# failover（失败模型加入 exclude_models 再选下一个），付费候选耗尽才用
# bounded 免费兜底。
STAGE_MODEL_POLICY = {
    "exploration": {"task_class": "bounded", "fallback_task_class": "open_semantic"},
    "ingestion": None,
    "brief": {"task_class": "open_semantic", "fallback_task_class": "bounded"},
}


def _route_summary(args: list[str]) -> dict:
    summary: dict = {"args": list(args)}
    for flag, key in (("--model", "model"), ("--provider", "provider"),
                      ("--reasoning", "reasoning")):
        try:
            summary[key] = args[args.index(flag) + 1]
        except (ValueError, IndexError):
            continue
    return summary


def _stage_route_args(stage: str, *, exclude_models=()) -> tuple[list[str], str]:
    """Resolve route args for a model stage (first choice, then fallback)."""
    policy = STAGE_MODEL_POLICY.get(stage) or {}
    tried: list[str] = []
    for task_class in (policy.get("task_class"), policy.get("fallback_task_class")):
        if not task_class:
            continue
        try:
            return (execution_route_args(task_class=str(task_class),
                                         exclude_models=tuple(exclude_models)),
                    str(task_class))
        except Exception as exc:
            tried.append(f"{task_class}: {type(exc).__name__}: {exc}")
    raise RuntimeError(f"no route for stage {stage}: " + "; ".join(tried or ["empty policy"]))


def _strip_brief_fields(value):
    """Drop exploration-model brief fields so the brief stage writes its own."""
    if isinstance(value, dict):
        return {key: _strip_brief_fields(item) for key, item in value.items()
                if key not in {"brief", "brief_markdown"}}
    if isinstance(value, list):
        return [_strip_brief_fields(item) for item in value]
    return value


def _record_brief_usage(usage: dict, *, ok: bool, route_args: list[str],
                        task_class: str, attempt: int) -> None:
    try:
        usage_ledger.record(
            "explore-brief", usage if isinstance(usage, dict) else {},
            ok=bool(ok),
            error_kind=None if ok else "model",
            route={"args": list(route_args or [])},
            extra={"task_class": task_class, "attempt": attempt})
    except Exception:
        pass


def _publish_brief(profile: str, result: dict, deadline: float | None = None) -> dict:
    """Stage 3: user-facing brief on its own route.

    research: fresh paid model call (different model from the free-first
    exploration stage). If a paid model fails, walk the remaining "used and in
    catalog" paid evidence routes (failed model excluded), and only after the
    paid candidates are exhausted fall back to bounded free. Other profiles
    keep the old same-session behavior.
    """
    if profile == "research":
        return _deliver_brief_with_routes(profile, _brief_payload_for(profile, result),
                                          deadline=deadline)
    brief = publish_inline_brief(
        f"explore-{profile}",
        _brief_payload_for(profile, result),
        role=f"explore-{profile}",
        session_id=result.get("session_id"),
        session_home=PROFILES[profile] if profile != "main" else HERMES_HOME,
        same_session_required=True,
    )
    return {"brief": brief, "task_class": None, "model": None, "usage": {}}


def _brief_payload_for(profile: str, result: dict) -> dict:
    """探索结果 → 简报阶段的输入 payload（纯函数，重试时复用同一份）。

    只有 research 剥 brief 字段（简报阶段独立付费重写）；其他 profile
    保留 agent 自带的 brief_markdown 供 publish() 直接采用。"""
    brief_payload = {"profile": profile, "exploration": {
        key: value for key, value in result.items()
        if key not in {"session_id", "usage", "stage_model"}
    }}
    if isinstance(result.get("result"), dict):
        brief_payload.update(result["result"])
    if profile == "research":
        brief_payload = _strip_brief_fields(brief_payload)
    return brief_payload


def _deliver_brief_with_routes(profile: str, brief_payload: dict,
                               deadline: float | None = None) -> dict:
    """research 简报：paid 证据路由逐个 failover，耗尽才 bounded 兜底。"""
    failed_models: list[str] = []
    attempts: list[dict] = []
    seen_routes: set[tuple[str, str]] = set()
    last_error = "no-route"
    max_attempts = max(1, int(os.environ.get("EXPLORE_BRIEF_ATTEMPTS", "6")))
    # 单次简报 oneshot 内部超时 1200s + 排版修复重试；预算线低于这个下限
    # 就不该再发起调用（P1-12：宁落 retry 状态也不让 cron 树杀我们）。
    brief_call_floor = int(os.environ.get("EXPLORE_BRIEF_BUDGET_FLOOR", "1500"))
    for attempt in range(1, max_attempts + 1):
        if deadline is not None:
            remaining = deadline - time.monotonic()
            if remaining < brief_call_floor:
                raise RuntimeError(
                    "brief budget_exhausted: %.0fs left < %ds floor; retry state saved"
                    % (remaining, brief_call_floor))
        try:
            route_args_list, task_class = _stage_route_args(
                "brief", exclude_models=failed_models)
        except Exception as exc:
            last_error = f"{type(exc).__name__}: {exc}"
            break
        model = str(_route_summary(route_args_list).get("model") or "")
        route_key = (task_class, model)
        if route_key in seen_routes:
            break
        seen_routes.add(route_key)
        usage: dict = {}
        try:
            brief = publish_inline_brief(
                f"explore-{profile}",
                brief_payload,
                role=f"explore-{profile}",
                session_id=None,
                session_home=PROFILES["research"],
                allow_fresh_route=True,
                route_override=route_args_list,
                usage_out=usage,
            )
        except Exception as exc:
            last_error = f"{type(exc).__name__}: {exc}"
            attempts.append({"attempt": attempt, "task_class": task_class,
                             "model": model or None, "status": "failed",
                             "error": str(exc)[:300]})
            _record_brief_usage(usage, ok=False, route_args=route_args_list,
                                task_class=task_class, attempt=attempt)
            if model:
                failed_models.append(model)
            continue
        attempts.append({"attempt": attempt, "task_class": task_class,
                         "model": model or None, "status": "ok"})
        _record_brief_usage(usage, ok=True, route_args=route_args_list,
                            task_class=task_class, attempt=attempt)
        return {"brief": brief, "task_class": task_class,
                "model": model or None, "usage": usage, "attempts": attempts}
    raise RuntimeError(
        "brief stage failed after %d attempt(s): %s" % (len(attempts), last_error))


# ---- 简报持久重试（P1-6）--------------------------------------------------
# 探索成功 → 简报失败 → cron success → 事件门 skip：这个序列曾让简报永远
# 丢掉。现在简报失败落一个持久 retry 状态，下一轮即使事件门 skip 也先补投。

def _research_state_root() -> str:
    return os.environ.get("INTEGRATION_RESEARCH_ROOT",
                          os.path.join(HERMES_HOME, "research"))


def _brief_retry_path() -> str:
    return os.path.join(_research_state_root(), "_state", "brief-retry.json")


def _read_brief_retry() -> dict:
    try:
        with open(_brief_retry_path(), encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _write_brief_retry(state: dict) -> None:
    path = _brief_retry_path()
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(state, fh, ensure_ascii=False)
    os.replace(tmp, path)


def _clear_brief_retry() -> None:
    try:
        os.remove(_brief_retry_path())
    except OSError:
        pass


BRIEF_RETRY_MAX_ATTEMPTS = int(os.environ.get("EXPLORE_BRIEF_RETRY_MAX", "5"))


def _save_brief_retry(profile: str, payload: dict, error: str) -> None:
    previous = _read_brief_retry()
    if previous.get("status") == "pending" and previous.get("task") == f"explore-{profile}":
        attempts = int(previous.get("attempts") or 0) + 1
    else:
        attempts = 1
    _write_brief_retry({
        "schema": "explore-brief-retry/v1",
        "task": f"explore-{profile}",
        "status": "pending",
        "payload": payload,
        "attempts": attempts,
        "last_error": str(error)[:500],
        "last_failed_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
    })


def _process_pending_brief_retry(profile: str) -> dict | None:
    """补投上一轮失败的简报；放在事件门之前——门 skip 不能吞掉欠账。"""
    state = _read_brief_retry()
    if state.get("status") != "pending" or state.get("task") != f"explore-{profile}":
        return None
    payload = state.get("payload")
    if not isinstance(payload, dict):
        state["status"] = "invalid"
        state["last_error"] = "retry payload is not a dict; quarantined"
        _write_brief_retry(state)
        return {"status": "failed", "stage": "brief_retry",
                "error": "invalid_retry_payload"}
    attempts = int(state.get("attempts") or 0)
    if attempts >= BRIEF_RETRY_MAX_ATTEMPTS:
        state["status"] = "exhausted"
        state["note"] = "重试次数耗尽，需要人工/下一晚新探索数据介入"
        _write_brief_retry(state)
        return {"status": "exhausted", "stage": "brief_retry", "attempts": attempts}
    try:
        brief = _deliver_brief_with_routes(profile, payload)
    except Exception as exc:
        state["attempts"] = attempts + 1
        state["last_error"] = f"{type(exc).__name__}: {exc}"[:500]
        state["last_failed_at"] = time.strftime("%Y-%m-%dT%H:%M:%S")
        _write_brief_retry(state)
        return {"status": "failed", "stage": "brief_retry",
                "attempts": attempts + 1, "error": state["last_error"]}
    _clear_brief_retry()
    return {"status": "ok", "stage": "brief_retry",
            "note_id": (brief.get("brief") or {}).get("note_id")}


def _persist_pipeline_state(profile: str, stages: dict, status: str) -> None:
    """分阶段状态持久化（P1-6.2）：探索/入库/简报各自记录，不互相掩盖。"""
    if profile != "research":
        return
    path = os.path.join(_research_state_root(), "_state", "explore-pipeline-last.json")
    payload = {
        "at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "status": status,
        "exploration_status": (stages.get("exploration") or {}).get("status"),
        "ingestion_status": (stages.get("ingestion") or {}).get("status"),
        "brief_status": (stages.get("brief") or {}).get("status"),
        "brief_retry_pending": _read_brief_retry().get("status") == "pending",
    }
    # 简报重试阶段（事件门 skip 的那轮）也算 delivery 状态的一部分。
    retry_stage = stages.get("brief_retry")
    if isinstance(retry_stage, dict):
        payload["brief_retry_status"] = retry_stage.get("status")
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, ensure_ascii=False)
        os.replace(tmp, path)
    except OSError as exc:
        print(f"[explore-{profile}] pipeline state persist failed: {exc}", file=sys.stderr)


def _exploration_stage(result: dict) -> dict:
    if result.get("skipped"):
        return {"status": "skipped", "model": result.get("stage_model"),
                "detail": result.get("result")}
    stage = {"status": "ok" if result.get("ok") else "failed",
             "model": result.get("stage_model")}
    if not result.get("ok"):
        stage["error"] = result.get("error")
    return stage


def _ingestion_stage(result: dict) -> dict:
    ingested = result.get("candidate_ingestion")
    ingested = ingested if isinstance(ingested, dict) else {}
    status = str(ingested.get("status") or "none")
    if status in {"pending_approval", "empty", "none"}:
        return {"status": "ok", "detail": status,
                "batch_id": ingested.get("batch_id"),
                "candidate_ids": ingested.get("candidate_ids")}
    # Placeholder/rejected candidates are a quality failure, not a successful
    # night: surface it instead of silently "no candidates".
    result["ok"] = False
    result.setdefault("error", "research_candidate_ingestion:" + status)
    return {"status": "failed", "detail": status,
            "error": ingested.get("error") or ingested.get("rejected") or status}


def _run_pipeline(profile: str) -> dict:
    """Explicit stages: exploration → ingestion (research) → brief (isolated)."""
    stages: dict = {}
    # 2026-10-23（P1-12）：探索重试 + 入库 + 简报共享一条 monotonic 预算线。
    # 默认 12600s = cron 窗口 14400s - 安全余量；预算内没跑完的写可重试
    # 状态交给下一轮，不再让总耗时悄悄超过 cron 窗口被树杀。
    budget_seconds = int(os.environ.get("EXPLORE_TOTAL_BUDGET_SECONDS", "12600"))
    deadline = time.monotonic() + budget_seconds
    if profile == "research":
        # 欠账的候选先补（P1-2）：探索成功但入库未确认的 outbox 条目重放进
        # 库；这件事不做，事件门就不该 skip，候选就悬空。
        replay = _replay_pending_outbox()
        if replay:
            stages["outbox_replay"] = replay
        # 欠账的简报先补（P1-6.4）：事件门 skip 的轮次也必须处理 pending retry，
        # 否则一次 brief 失败 + gate skip = 简报永久丢失。
        retry_outcome = _process_pending_brief_retry(profile)
        if retry_outcome is not None:
            stages["brief_retry"] = retry_outcome
    result = _run_explore(profile, deadline=deadline)
    stages["exploration"] = _exploration_stage(result)
    if result.get("skipped"):
        # Event gate said "nothing changed": do not spend the paid brief call.
        stages["ingestion"] = {"status": "skipped", "reason": "event_gate"}
        stages["continuation"] = {"status": "skipped", "reason": "event_gate"}
        stages["brief"] = {"status": "skipped", "reason": "event_gate_no_paid_call"}
        status = "ok" if not isinstance(stages.get("brief_retry"), dict) or \
            stages["brief_retry"].get("status") == "ok" else "degraded"
        trace_record(
            f"explore-{profile}", "ok" if status == "ok" else "failed",
            "night exploration skipped by event gate",
            profile=profile,
            detail=result.get("result"),
            stages=stages,
        )
        _persist_pipeline_state(profile, stages, status)
        return {"role": "explore-nightly", "profile": profile, "status": status,
                "detail": result.get("result"), "stages": stages,
                "continuation": {"status": "skipped"},
                "inlineBrief": {"status": "skipped", "reason": "event_gate"}}
    if profile == "research":
        # 2026-10-24 用户拍板修正：探索=前沿跟踪（信号→图谱/DIRECTIONS），
        # 不再生产/入库立项候选——选题移交给 13:00 的选题官（topic-proposal.py，
        # 付费证据路由深读全文）。outbox 仍走水位语义：探索成功（信号沉淀
        # 完成）即确认，事件门照常节流。
        try:
            entry = _outbox_load(result.get("outbox_id") or "")
            if entry:
                stages["ingestion"] = _finalize_outbox_ingestion(entry, {"status": "none"})
            else:
                context = result.get("research_event_context")
                # 2026-11-05 r41 selfheal：失败轮不得推水位。水位语义=「成功运行
                # 确认过这个源状态」——runner 已如实写 failed（_run_explore 752-756），
                # 这里不看 result.ok 的无条件直推会把失败覆盖成 ok+success=True
                # （实证 11-05 11:18 三次 900s 全超时后盘上 state=ok），事件门据
                # ok+mtime 未变把下一轮探索静默 skip。outbox 路径（entry 分支）只
                # 在合同有效成功时才有 outbox_id，不受影响；main profile 无此分支。
                if isinstance(context, dict) and result.get("ok"):
                    _advance_event_watermark({"event_context": context})
                stages["ingestion"] = {"status": "not-applicable",
                                       "reason": "candidates moved to topic-proposal"}
        except Exception as exc:
            print(f"[explore-research] 水位确认失败：{exc}", file=sys.stderr)
        result.pop("research_event_context", None)
    else:
        stages["ingestion"] = {"status": "not-applicable"}
    continuation_guard = _run_continuation_guard(
        profile, json.dumps(result.get("result", result.get("error", "")), ensure_ascii=False)
    )
    stages["continuation"] = continuation_guard
    # docs 落盘待执行脚本的 nightly 接续（2026-10-23 builder，信号 node-00bcd0c5）：
    # 受限会话落盘的脚本在此批量首跑冒烟并回填；fail-open，不拖夜探主流程。
    stages["landed_scripts"] = _landed_scripts_pickup(profile)
    brief = None
    brief_error = None
    try:
        brief = _publish_brief(profile, result, deadline=deadline)
        stages["brief"] = {"status": "ok",
                           "task_class": brief.get("task_class"),
                           "model": brief.get("model"),
                           "attempts": len(brief.get("attempts") or []),
                           "note_id": (brief.get("brief") or {}).get("note_id")}
        if profile == "research":
            _clear_brief_retry()
    except Exception as exc:
        brief_error = f"{type(exc).__name__}: {exc}"
        stages["brief"] = {"status": "failed", "error": brief_error}
        # 持久重试状态（P1-6.3）：下一轮即使事件门 skip 也会先补投。
        if profile == "research":
            try:
                _save_brief_retry(profile, _brief_payload_for(profile, result), brief_error)
            except Exception as save_exc:
                print(f"[explore-{profile}] brief retry state save failed: {save_exc}",
                      file=sys.stderr)
    # 简报失败必须反映到 pipeline 状态（P1-6.1）：探索成功 + 简报失败 =
    # degraded，cron 非零退出可见，不再被整体 success 掩盖。
    if result.get("ok") and stages["brief"].get("status") != "ok":
        pipeline_status = "degraded"
    elif result.get("ok"):
        pipeline_status = "ok"
    else:
        pipeline_status = "failed"
    trace_record(
        f"explore-{profile}",
        "ok" if result.get("ok") else "failed",
        "night exploration completed" if result.get("ok") else "night exploration failed",
        profile=profile,
        detail=result.get("result", result.get("error", "")),
        stages=stages,
        inline_brief=brief.get("brief") if isinstance(brief, dict) else None,
        inline_brief_error=brief_error,
    )
    _persist_pipeline_state(profile, stages, pipeline_status)
    return {"role": "explore-nightly", "profile": profile,
            "status": pipeline_status,
            "detail": result.get("result", result.get("error", "")),
            "stages": stages,
            "continuation": continuation_guard,
            "inlineBrief": ((brief or {}).get("brief") if isinstance(brief, dict)
                            else {"status": "failed", "error": brief_error})}


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--profile", default=None, choices=sorted(PROFILES))
    args = ap.parse_args()
    profile = args.profile or _detect_profile()
    _load_secrets()
    payload = _run_pipeline(profile)
    print(json.dumps(payload, ensure_ascii=False))
    # The Joplin note is a delivery copy; the graph writes above are the real
    # artifact, so a brief failure is recorded but must not fail the job.
    return 0 if payload.get("status") == "ok" else 1


if __name__ == "__main__":
    sys.exit(main())
