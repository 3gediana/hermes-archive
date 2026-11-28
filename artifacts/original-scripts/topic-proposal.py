#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""topic-proposal.py — 选题官：SOUL 选题推荐协议的定时自主执行（2026-10-24）。

背景（用户拍板，两次纠偏后定型）：
- 探索（explore-research，免费首发）只做前沿跟踪攒信号，不立项。
- 选题是整条科研管线里判断最重的环节——按 researcher SOUL 的
  「选题推荐协议」（2026-10-21 翻车复盘定稿）四步走的定时自主版：
    0. 兴趣档案代替「先问他」（定时任务没法问；审批批本身就是问他）
    1. 全景测绘：graph 缺口地图 + DIRECTIONS 信号池 + taste + harvest 资产
    2. 近邻核验：lit_query 引文 + 全文深读（PDF 落 G 盘），摘要只做初筛
    3. 顶刊适配：taste_mine 拒稿死法对照，拥挤的直接淘汰
    4. 输出 1-3 条带四件套的候选 → 既有 ingest/审批批管线 → 手机拍板
- 路由：open_semantic 付费证据路由 + reasoning max（planner 级责任，
  2026-10-24 用户明令：选题不许交给免费首发）。

崩溃语义：候选先原子写 pending 文件再 ingest；ingest 成功才删。
下一轮启动先补账 pending。信号门防每天硬烧付费：图谱 gap/direction
计数 + DIRECTIONS mtime + harvest 未消化数都没变且上次成功 → skip。
"""
from __future__ import annotations

import datetime as dt
import importlib.util
import json
import os
import re
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import paths as P  # noqa: E402
import research_usage as usage_ledger  # noqa: E402
from model_routing import execution_route_args, reasoning_route_args  # noqa: E402
# Model-free candidate quality gate. Optional import keeps recovery usable.
QUALITY_GATE_SPEC = importlib.util.spec_from_file_location("research_quality_gate", Path(P.SCRIPTS_DIR) / "quality-gate.py")
QUALITY_GATE = importlib.util.module_from_spec(QUALITY_GATE_SPEC) if QUALITY_GATE_SPEC else None
if QUALITY_GATE_SPEC and QUALITY_GATE_SPEC.loader and QUALITY_GATE is not None:
    try:
        QUALITY_GATE_SPEC.loader.exec_module(QUALITY_GATE)
    except Exception:
        QUALITY_GATE = None

HERMES_HOME = P.HERMES_DATA
RESEARCH_ROOT = Path(P.RESEARCH_ROOT)

try:
    import research_owner_intake as _owner_intake
except Exception:
    _owner_intake = None
STATE_FILE = RESEARCH_ROOT / "_metrics" / "topic-proposal-last.json"
PENDING_FILE = RESEARCH_ROOT / "_state" / "topic-proposal-pending.json"
RAW_EVIDENCE = RESEARCH_ROOT / "_state" / "topic-proposal-last-raw.txt"
# 2026-11-18：上一次 attempt 的模型原文（覆盖式）。此前只有 RAW_EVIDENCE 一个
# 落盘口，而它是「契约违约 out[-20000:]」和「证据核验拒绝日志」两种用途混用、
# 且只在违约/拒绝时才写——正常产 0 候选或 provider 返回垃圾文本时一个字都不留，
# 失败上下文没法重放。仪表盘的 raw_bytes 又把它当成「模型 raw」读，于是任何一次
# 失败都会被几天前的旧文件冒充「有 raw 可重放」。分开两件事：这份存原文，
# RAW_EVIDENCE 继续存证据/违约日志。
RAW_RESPONSE = RESEARCH_ROOT / "_state" / "topic-proposal-last-response.txt"
MAX_RAW_CHARS = int(os.environ.get("TOPIC_PROPOSAL_RAW_MAX_CHARS", "524288"))
ONESHOT = os.path.join(P.SCRIPTS_DIR, "hermes-oneshot-file.py")
PYTHON = sys.executable
ATTEMPTS = int(os.environ.get("TOPIC_PROPOSAL_ATTEMPTS", "3"))
TIMEOUT = int(os.environ.get("TOPIC_PROPOSAL_TIMEOUT_SECONDS", "2400"))
SKIP_MAX_DAYS = float(os.environ.get("TOPIC_PROPOSAL_SKIP_MAX_DAYS", "7"))
# GPT-first 路由链（2026-10-24 用户拍板）：判断最重的选题先走 GPT 推理路线，
# xhigh 就好（max 容易开一堆子 agent）；API 不稳给足同模型重试+退避，
# 耗尽换下一个 GPT 候选（最多 GPT_MODEL_SLOTS 个），全不行降非 GPT 证据
# fallback（open_semantic，判断重不落免费池），双段全断=blocked。
GPT_RETRIES = int(os.environ.get("TOPIC_PROPOSAL_GPT_RETRIES", "3"))
GPT_BACKOFF_SECONDS = [20, 45, 90]
GPT_MODEL_SLOTS = int(os.environ.get("TOPIC_PROPOSAL_GPT_MODEL_SLOTS", "2"))
GPT_REASONING = "xhigh"        # 用户明令：不用 max
FALLBACK_REASONING = "high"
# 背压闸（2026-10-24 用户拍板）：课题满负荷或候选积压时上游停产——
# 烧付费模型的选题不该在系统消化不良时继续制造审批负担。
MAX_ACTIVE_PROJECTS = int(os.environ.get("RESEARCH_MAX_ACTIVE_PROJECTS", "3"))
MAX_PENDING_CANDIDATES = int(os.environ.get("TOPIC_PROPOSAL_MAX_PENDING_CANDIDATES", "6"))

BACKPRESSURE_NOTE = """
【背压】当前系统课题满负荷或审批批候选积压。本轮你只做资料消化：
harvest INDEX 里 digested=false 的条目照常消化进图谱/DIRECTIONS（这是
一次性成本，值得做），但必须输出 research_candidates: [] 且
no_candidate_reason 写明"背压中：课题 N 个满负荷/候选 M 条待审批"。
不要在本轮提出新候选。
"""

try:
    sys.stdout.reconfigure(line_buffering=True)
    sys.stderr.reconfigure(line_buffering=True)
except (AttributeError, ValueError):
    pass

PROMPT = """你是 researcher 的选题官（topic officer）。这是白天定时任务：把信号池变成可审批的立项候选。
选题协议来自用户拍板的 SOUL「选题推荐协议」（四步缺一不可；翻车案例：只调几次 lit_query 就甩候选）。

第 0 步：兴趣档案（代替"先问他"；审批批本身就是问他）
- 主兴趣线以「用户指定方向（有时效）」为准（2026-11-05 起：RL × 视觉感知，面向自动驾驶、兼看具身；
  液态网络/持续学习不再是主线，旧的「Agent 记忆与自进化」口径作废）；不做应用层封装。
- 他举的例子只是影子不是选题；智能小车竞赛是他自己的，不碰。
- 兴趣证据只认：taste.md、DIRECTIONS.md 相关性标注、近期会话/项目证据；沉淀≠兴趣。
  DIRECTIONS.md 里大量 LNN/持续学习旧信号是换方向前攒的，不算当前兴趣。
- 模式与方向：全自动=你产出的候选会被自动立项并开跑（同时进审批笔记供他打叉）；
  半自动=候选进审批笔记等他点勾。本提示词开头若已注入「用户指定方向（有时效）」，
  就在该方向里找有证据的缺陷、用自创方法解（按第 4.6 步创新铁律）；没注入=没生效方向，回信号池。他不会敲命令，别在输出里
  让他去改配置。

第 1 步：全景测绘（必做，不许跳过直接想题）
- graph_query 工具查 namespace=research:domain（gaps/directions 缺口地图；
  命令行等价物：python <DATA_ROOT> gaps / directions）。
  拿到节点后用 graph_query 的 node_id 邻域遍历（hops=2）顺藤摸瓜——沿边走到
  相邻论文/缺口/方法，网络的上下文比孤立条目有用得多。
- 读 <DATA_ROOT> 信号池 + <DATA_ROOT>。
- 方向过滤（2026-11-05）：图谱里 2026-11-05 之前写入的缺口几乎全是液态网络/持续学习旧方向，
  **不算本轮候选来源**；每批最多借 1 条旧缺口作「跨领域借问题」，并注明借的是什么。
  新方向缺口不够时，自己按第 2 步去检索补，不要拿旧缺口凑数。
- 读 <DATA_ROOT>：digested=false 的云端检索资产先消化
  （读对应文件，摘记关键事实，消化完把对应行改 digested=true）。

第 2 步：近邻核验（每个入围信号）
- lit_query 查引用关系（action=citations, dir=in/out；S2 限流就 source=openalex）。
- 高价值论文用 python <DATA_ROOT> <arxiv id> 读全文，
  PDF 落 G 盘——近邻对照必须基于全文，摘要只做初筛。
- 凭记忆下判断=编造；每条对照给 arXiv id/DOI。
- Google 面的缺口（最新博客/开源实现/工业界报告/workshop 页面——lit_query 查不到的）：
  先 gemini-bridge.py status 看有没有挂起请求；没有就 submit --origin topic-officer
  （title 一句话，正文三段：背景/缺口/验收几条证据算查清；一次请求一个 MECE 切面，
  别拆碎别混杂）。
  submit 返回 duplicate=已有人在问（hint 里带 existing_rid），等那份结果，别重提。
  该信号在结论里标注"等云端检索补充"，不阻塞本次判断——次日开场先收
  gemini-bridge.py harvest 后的资产再升级该信号。

第 2.5 步：云端资产收割（开场兜底）
- python <DATA_ROOT> harvest 先跑一次（幂等），
  新到的 outbox 结果会资产化进 research/harvest/ 并进 INDEX。
- INDEX.md 里 digested=false 且探索（10:30）没消化掉的条目，由你消化：
  逐条来源核验（每条事实能点开）→ 有用的进本次近邻对照/DIRECTIONS，
  重复已有图谱/DIRECTIONS 内容的直接跳过（结果层去重）→ 消化完改 digested=true。
- 值得长期保留的事实（概念定义/方法机制/缺口判断）用 graph_write_knowledge
  写入 research:domain（kind=concept/method/gap，statement 带来源 id）——
  写入时两条纪律让它长成网络而不是孤岛：aliases 放 arXiv id（同一论文换
  措辞重写会自动归并到既有节点）；link_to 连到相关节点（{title: arXiv id
  或标题, type: cites/extends/contrasts/same-problem/derived_from, why:
  一句话理由}）——资料要送进知识网络消化并挂上网，不是只躺文件里。

第 3 步：顶刊适配（taste_mine 死法对照）
- taste_mine(action=sample, decision=reject, n=1) 抽拒稿评审：这个选题会怎么死？
- 自己都判断"这块拥挤/增量说不清"的信号直接淘汰，不许进候选。

第 4 步：输出 1-3 条候选（他拍板，不单推一个）
每条四件套映射到 schema：
- why_it_matters = 为什么适合他（挂主线兴趣，不是 exotic 机制）
- closest_work ≥ 2 条、每条 {title, source, date, what_it_did, difference, full_text_checked}——
  flag 如实填：真读过全文才 true；没读到的近邻如实标 false，别硬凑（false 的近邻会被
  PDF 证据闸逐候选机械核，缺 PDF 的候选整条拒；查不到全文就换成已核对完的近邻）
- validation_path = 第一个实验：30 分钟能验证什么
- uncertainties 里写顶刊风险（对照死法桶）
候选自检（SUPERVISOR-METHODS 五问，profiles/research/SUPERVISOR-METHODS.md）：
相对最近邻的增量是什么 / 凭什么不是换指标 / 最便宜的证伪实验是什么——答不上不许输出。

第 4.5 步：写法铁律（2026-10-24 他原话：两条候选看不懂 = 白做）
- 每条候选必须有 plain_summary：2-4 句大白话，讲清「这题到底要干什么、为什么值得做、
  怎么用 30 分钟先验一下」。不许出现没解释的缩写/符号/希腊字母；术语第一次出现时括号里
  用一句人话解释（例：ε-rank 是衡量「网络还剩多少个有效方向可用」的谱指标）。
- 其余字段也用大白话写：title ≤ 28 字且先说要做什么；research_question 一句话说清；
  why_it_matters 讲对他的实际意义；validation_path 写成「拿什么数据、跑什么、看哪个数、多久」。
- 近邻 difference 写人话：他做了什么、我们哪里不同，不要只丢符号对比。

第 4.6 步：难点铁律（2026-11-09 他的原话：「要是只是换零件这么简单的事，别人难道不会做？」）
- 目标仍然是「别人论文/开源项目里的一个具体缺陷」，但必须**说清这件事难在哪**：如果只是换零件这么简单，别人早就做了，做出来也证明不了判断力。
  不许把已发表的方法换到另一个位置（把 A 换成 B、借某模块来替代某模块 = 组合 = 零创新）。
- 每条候选必须写清五件事（是判断，不是表态），第一件就是难点：
  0) difficulty：难点属于哪一类——洞察（别人没意识到这个因果）/ 工程（知道要做但搭不出或太贵）/ 理论（缺一个界、构造或等价性）/ 算法（策略）——直接产出新算法或新策略，有自己的更新规则或决策规则、能说清为什么该这样——**测量/审计/评测类不许写**（他不感兴趣，量出别人哪里有问题不算研究产出）——并回答「如果它不难，为什么近邻/开源还没做」。答不出、或只写「没人试过/很新」= 退回；
  1) defect：缺陷是什么（哪个模块/哪个训练细节/哪个失败模式），给证据（全文位置/issue/复现记录）；
  2) mechanism：缺陷由哪个可测量决定（一句因果解释；写不出机制=还没想清，不许输出）；
  3) new_method：我们造的那个东西——新算子/新目标/新判据/新协议/新界。必须给 method_name
     （这东西叫什么）、输入 → 输出 → 为什么必须这样 → 退化情形，写到能照着实现的伪代码级；
  4) three_arm_test：新方法 vs 最接近的现成做法 vs 原方法，三臂；只有三臂才能把增益归因到我们的机制。
- 出现下面写法立即退回：「把 A 换成 B」「对已发表 X 改一个小细节」「把固定阈值改成分位数」
  「用 A 替换 B」——这些是排列组合。
- 新理论/通用机制/新算子可以作为手段（旧口径一律封死是错的）；仍禁止：综述、空谈框架、
  需要新数据集或超算才能起步的题。
- 产出仍是能放 GitHub 的独立小仓库：可复现脚本 + README + 一组小结果 + **METHOD.md**
  （新方法定义 + 伪代码 + 与最接近现成做法的差别 + 退化分析）；单卡 8G、pilot 30 分钟内见第一组数。
- **数据计划（2026-11-09 他第三次拍板，硬规则）**：validation_path 里必须写清数据/权重放哪——
  一律 `G:\hermes-large-data\`（数据集 `datasets\`，权重/checkpoint `checkpoints\`，HF 缓存
  `cache-hf\`），写预估体积，并写「用完删原始包/临时解压副本」。**禁止出现 D 盘路径、禁止默认
  HF/Torch 缓存落盘**；要下 >200MB 的数据，先跑 `python scripts/research-disk-guard.py check --need-gb 20`。
  凡是要在 D 盘堆 >5GB 或需要先下几十 GB 才能开工的题，直接不出。
- 热点/可落地照旧要挂，但热点只当「挂得上应用」的落点，不许拿它把口子开大。
- 敲门砖标准（2026-11-05 他的原话：仓库要甩给想进的组看，「让别人看见我的能力」）：
  每条候选自问「一个组长花 5 分钟（多半让 AI 读仓库）看完，会不会觉得这人能独立做研究」。
  能力只从三处看出来：问题选得准（难点说得清）、方法里有我们自己写的一块（不是只调别人的库/换别人的模块）、证据硬（三臂+多种子+一条命令复现）。
  靠文档撑起来的候选不合格——没人读文档。
- 主线优先：先读 `research/_state/mainline.md`（若存在）。三条候选里至少一条要能给主线供零件或证据，
  并在 why_it_matters 里写明「它给主线补哪一块」。
- 押正结果（他偏爱正结果）：优先缺陷有现成证据（复现记录/issue/论文自认局限）、机制清楚、
  pilot 30 分钟能见方向的题；在 validation_path 里写一句「为什么我们认为它大概率能成」。
  只能指望出负结果的题不出。


第 4.6c 步：问题铁律（2026-11-11 用户原话：「是问题的话就应该不停的尝试，试图解决，想法才验证不行就丢」）
- 每条候选的 research_question 必须写成**问题**（一个要解决的可判定问题，不是「A 能不能打过 B」的单假设），并落三个字段：
  problem_statement=问题一句话（含「在什么条件下、要解决什么」）；success_criterion=可测的成功标准（数字/统计判定/交付物）；attempts_budget=打算尝试几次（默认 5，写 3–8 的整数）。
- hypothesis 只描述**第一个尝试**，不是课题本身；允许它在后续被替换。
- 反例（旧口径，别再写）：「用 CfC 替换 SAC 的 critic，看能不能更好」——这是一次尝试，不是问题。
- 正例：「在低数据/高噪声的连续控制里，怎么让价值估计的时间尺度自适应？」成功标准=样本效率提升 ≥20% 且不损最终回报；预算 5 次尝试。

第 4.6d 步：高正结果率与本机可跑基座硬锁（2026-11-18 全量归因补：消灭无权重空转与盲拍死门）
- **禁止幽灵基座**：严禁押注本机不存在、公开下载不到或单卡 8GB 显存装不下的闭源自动驾驶世界模型权重/私有模拟器（前车之鉴：740cfee7 与 7e48763c 因缺合法驾驶世界模型权重连转 16–27 个纯文档阶段零训练）。validation_path 必须点名本机 Python 环境立即可跑通端到端三臂实测的公开基座（如 Gymnasium/HighwayEnv/MetaDrive/DMC/MuJoCo/MinAtar + 开源轻量视觉编码器 ≤1B，或已有落盘数据的闭环任务）。
- **先测噪声与梯度再定门线**：success_criterion 不许盲拍算术不可达的复合死门；pilot 前 10 分钟必须先验新模块梯度范数比 ≥1%（防隐状态置零或学习率失配）并测基线种子间标准差，门线须设在真实可检出效应（MDE）之上。
- **优先消化晚间站会种子**：若上方注入了「晚间站会立项简报（topic-brief）」，优先把其中本机可实跑的 seed_directions 深化为带近邻 PDF 核验与完整四件套的立项候选，同时避开「历史结案死法清单」里的同类陷阱。


第 4.6b 步：价值铁律（2026-11-09 他当场判两条题「瞎搞」：换零件的、审计别人基准的）
- 每条候选必须回答「谁，因为这条题，会改变什么决定」。落成字段 stakeholder_decision：
  写一个真正在造东西的人（训练流程作者 / 评测选型者 / 部署工程师 / 数据采集方案作者），
  他现在怎么做、看完我们的结果以后改成怎么做。说不出具体的人 + 具体的决定 = 退回。
- 必须给 capability_gain（能力增量）：能用「原来做不到 → 现在做到」「更快/更准/更省/更稳」
  这类话，并带量级（pp、倍、分钟、显存、样本数）。只写「发现了 / 揭示了 / 指出 X 有问题 /
  证明了某个榜单不可靠」而不接一句「因此我们可以……」，一律退回。
- 直接禁止的两类（2026-11-09 实证，别再产出）：
  ① 换零件：把 SAC 的目标网络换成液态网络、把 A 模块换成 B 模块、给现成方法加个修正项——
     数据再干净也不要；这类题没有我们的零件。
  ② 纯审计 / 纯复现 / 纯批评：证明某个公开榜单的排名有偏、某篇论文的指标复现不出来、
     某个基准的身份可推断。**审计别人的东西不是研究产出**。除非问题出在我们自己依赖的组件上，
     而且我们顺手把它修好——那时主结果是修好的那个方法，审计只是证据。
- 与他的当前方向（RL × 视觉/感知，自动驾驶与具身）对齐：候选要么让这个方向的某件事变好，
  要么拆掉挡在它前面的一个具体障碍；帮不上这个方向的题，就算方法新也不出。

第 4.7 步：候选质量评分（机械闸）
- 每条候选必须给 quality_score，六维 0-5：importance（问题重要性）、novelty（独立新意）、frontier_connection（与热门/前沿的真实连接）、deliverable_2_3d（2-3 天能交付）、failure_information_gain（失败后的信息增益）、non_reproduction（非单纯复现）。
- 每维至少 2 分、总分至少 21/30；用户方向只作为 user_direction_signal，不是硬过滤。
输出契约：stdout 最后一行必须是一个 JSON 对象（不包代码块）：
{"research_candidates": [ <schema 如上，完整字段：title/research_question/paradigm/
why_it_matters/plain_summary/closest_work/evidence_summary/validation_path/uncertainties/
source_ids/estimated_effort/quality_score/user_direction_signal/
problem_statement/success_criterion/attempts_budget/defect/mechanism/new_method/method_name/why_new/three_arm_test/stakeholder_decision/capability_gain/difficulty> ], "no_candidate_reason": "无候选时必填：信号池缺什么"}
defect=缺陷（含证据）、mechanism=缺陷由哪个可测量决定（因果解释）、new_method=自创新零件的伪代码级定义、
method_name=我们造的东西叫什么、why_new=与最接近现成做法的差别一句、stakeholder_decision=谁因为这条题会改变什么决定（具体的人+具体的决定）、capability_gain=因此能多做到什么（带量级，且必须接「因此可以……」）、difficulty=这件事难在哪（洞察/工程/理论 三类选一；测量/审计类不许写）+ 「如果它不难，为什么近邻还没做」一句、three_arm_test=三个臂的名字数组
（新方法 / 最接近的现成做法 / 原方法）。缺任一字段或写成「把 A 换成 B」= 机械闸退回。
estimated_effort 两种写法都收：字符串（如「2-3 天」）或结构体
{"pilot": "30分钟", "repository": "5-8 天", "formal_validation": "1-2 周",
"compute": "单卡 8G"}。机械闸按 repository 键检查交付窗口（结构体认不出交付键时
按全部值保守检查）——pilot/formal_validation 写多长不拦，repository 带
周/月级字样会被拦，写清「可复现脚本 + README + 一组小结果」的仓库窗口即可。
全程静默（拉取式），除最后一行 JSON 外不要输出别的内容。
"""


# ---------------------------------------------------------------- 信号门

def _read_state() -> dict:
    try:
        with open(STATE_FILE, encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _write_state(payload: dict) -> None:
    import tempfile as _tf
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    fd, temp = _tf.mkstemp(prefix=".topic-state-", suffix=".tmp", dir=str(STATE_FILE.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, ensure_ascii=False)
            fh.flush()
            os.fsync(fh.fileno())
        for attempt in range(4):
            try:
                os.replace(temp, STATE_FILE)
                break
            except PermissionError:
                if attempt == 3:
                    raise
                time.sleep(0.04 * (attempt + 1))
    finally:
        if os.path.exists(temp):
            try:
                os.unlink(temp)
            except OSError:
                pass


def _latest_topic_brief() -> tuple[str, dict]:
    """读取 21:00 站会生成的最新 topic-brief-<YYYYMMDD>.json（72h 内有效）。"""
    state_dir = RESEARCH_ROOT / "_state"
    if not state_dir.is_dir():
        return "", {}
    briefs = []
    for path in state_dir.glob("topic-brief-*.json"):
        is_famine = path.stem.startswith("topic-brief-famine-")
        date = path.stem.removeprefix("topic-brief-famine-" if is_famine else "topic-brief-")
        if len(date) == 8 and date.isascii() and date.isdigit():
            briefs.append((date, not is_famine, path))
    for _, _, latest in sorted(briefs, reverse=True):
        try:
            if (time.time() - latest.stat().st_mtime) > 72 * 3600:
                continue
            data = json.loads(latest.read_text(encoding="utf-8-sig"))
            if isinstance(data, dict) and data:
                return latest.name, data
        except (OSError, ValueError):
            continue
    return "", {}


def _closed_lines_digest(limit: int = 5) -> list[dict]:
    """已收口/判死线的摘要（防每日候选重提同一条死线）。

    动机（2026-11-20 实证）：f5bf860b 在 00:40 以 screening-negative 收口
    （workflow.status=stopped），同日 13:04 定时选题仍把同一想法（按动作截止
    时刻分配视觉查询）当候选提交，整轮模型时间与额度被一条已判死的线吃掉。
    提示词里只写了「避开历史结案死法清单」，但那份清单从未被注入——
    这里补上：读各课题 workflow.json 的 status/stopped_reason。
    """
    lines: list[dict] = []
    try:
        for wf in RESEARCH_ROOT.glob("*/workflow.json"):
            try:
                data = json.loads(wf.read_text(encoding="utf-8-sig"))
            except (OSError, ValueError):
                continue
            if not isinstance(data, dict):
                continue
            if str(data.get("status") or "") not in {"stopped", "archived"}:
                continue
            raw_hyp = data.get("hypothesis")
            hyp: dict = raw_hyp if isinstance(raw_hyp, dict) else {}
            lines.append({
                "project": wf.parent.name[:60],
                "question": str(hyp.get("question") or "")[:90],
                "stopped_reason": str(data.get("stopped_reason") or "")[:140],
                "updated_at": str(data.get("updated_at") or ""),
            })
    except OSError:
        return []
    lines.sort(key=lambda item: item["updated_at"], reverse=True)
    return lines[:limit]


def _owner_seed_value(method):
    try:
        value = getattr(_owner_intake, method)(root=RESEARCH_ROOT)
        return value if isinstance(value, str) else ""
    except Exception:
        return ""


def _signal_snapshot() -> dict:
    """图谱缺口计数 + DIRECTIONS mtime + harvest 未消化数（本地秒级，不烧钱）。"""
    gap_count = -1
    db_path = P.GRAPH_DB
    if os.path.isfile(db_path):
        try:
            con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=2.0)
            try:
                row = con.execute(
                    "SELECT COUNT(*) FROM graph_nodes WHERE namespace='research:domain' "
                    "AND kind IN ('gap','direction')").fetchone()
                gap_count = int(row[0]) if row else -1
            finally:
                con.close()
        except Exception:
            gap_count = -1
    directions = os.path.join(str(RESEARCH_ROOT), "DIRECTIONS.md")
    directions_mtime = os.path.getmtime(directions) if os.path.isfile(directions) else 0.0
    undigested = 0
    index_path = RESEARCH_ROOT / "harvest" / "INDEX.md"
    if index_path.is_file():
        try:
            undigested = index_path.read_text(encoding="utf-8").count("| false |")
        except OSError:
            undigested = 0
    return {"gap_count": gap_count, "directions_mtime": directions_mtime,
            "harvest_undigested": undigested,
            "owner_ideas": _owner_seed_value("seed_signal")}


def _should_skip(last: dict, current: dict) -> bool:
    success = last.get("last_success") if isinstance(last.get("last_success"), dict) else None
    if not success:
        return False
    if last.get("last_attempt_status") != "ok":
        return False
    brief_name, _brief_data = _latest_topic_brief()
    if brief_name and str(last.get("last_topic_brief") or "") != brief_name:
        return False
    if (success.get("gap_count") == current.get("gap_count")
            and success.get("directions_mtime") == current.get("directions_mtime")
            and success.get("owner_ideas", "") == current.get("owner_ideas", "")
            and success.get("harvest_undigested", 0) == 0
            and current.get("harvest_undigested", 0) == 0):
        # 长闲置安全阀：信号池安静太久也放行一次，防止 parked 永不再选题
        try:
            stamp = str(last.get("last_attempt_at") or "")
            age_days = (time.time() - time.mktime(time.strptime(stamp, "%Y-%m-%dT%H:%M:%S"))) / 86400
            return age_days <= SKIP_MAX_DAYS
        except (ValueError, OSError):
            return True
    return False


# ---------------------------------------------------------------- 候选契约

_INNOVATION_FIELDS = ("defect", "mechanism", "new_method", "method_name", "why_new")
_COMBINATION_MARKERS = ("换成", "替换", "改用", "改为", "改成", "把")
_DEFINITION_MARKERS = ("输入", "输出", "退化", "伪代码", "算法", "规则", "算子", "目标函数",
                       "判据", "协议", "上界", "定义")


def _innovation_issues(candidate: dict) -> list:
    """2026-11-05 用户拍板：小改进=排列组合=没创新。

    机械闸只拦「没写清自创零件」的候选：四件事缺一、或通篇只有「把 A 换成 B」而没有任何
    新零件的定义要素，就退回。判断自创性最终靠人/站会，这里只保证候选不是一句话换组件。
    """
    issues = []
    # 2026-11-12 修：模型常把方法名写在 new_method 首行「方法名：XXX」，契约却要求
    # 独立字段 → 11-11 两个高质量候选（PAM/RSA）被 method_name_missing 整批拒。
    # 有「方法名：」前缀时做无损提升，不猜、不补写。
    if not str(candidate.get("method_name") or "").strip():
        match = re.search(r"方法名[：:]\s*([^\n。；;]+)", str(candidate.get("new_method") or ""))
        if match:
            candidate["method_name"] = match.group(1).strip()
    for field in _INNOVATION_FIELDS:
        value = candidate.get(field)
        if not isinstance(value, str) or not value.strip():
            issues.append(f"{field}_missing")
    text = " ".join(str(candidate.get(field) or "") for field in ("new_method", "why_new")).lower()
    new_method_text = str(candidate.get("new_method") or "")
    defined = [marker for marker in _DEFINITION_MARKERS if marker in new_method_text]
    if any(marker in text for marker in _COMBINATION_MARKERS) and (
            not defined or len(new_method_text.strip()) < 80):
        # 「把 A 换成 B」式描述通常一句话就写完了；真新零件要写清输入/输出/退化。
        issues.append("combination_only")
    if len(defined) < 2:
        issues.append("new_method_underspecified")
    arms = candidate.get("three_arm_test")
    if isinstance(arms, str):
        arms = [part for part in re.split(r"[,，/、;；\n]", arms) if part.strip()]
    if not isinstance(arms, list) or len([arm for arm in arms if str(arm).strip()]) < 3:
        issues.append("three_arm_test_lt3")
    return issues


_VALUE_AUDIT_WORDS = ("审计", "评估他人", "盘点", "揭示", "指出", "证明", "不可靠", "有偏",
                      "复现不出来", "不可复现", "rank 不稳", "排名不稳")
_VALUE_GAIN_WORDS = ("更快", "更准", "更省", "更稳", "更低", "更高", "能做", "可以做", "提升",
                     "减少", "加速", "延迟", "精度", "样本效率", "显存", "吞吐", "成本")
_VALUE_DECISION_ROLES = ("训练", "评测", "部署", "工程", "开发者", "研究员", "系统", "流程",
                         "选型", "数据", "调参", "推理")


def _value_issues(candidate: dict) -> list:
    """2026-11-09 他判「换零件的 / 审计别人基准的 = 瞎搞」。

    机械闸只做两件便宜事：① 两个价值字段必须有内容；② 通篇是「发现别人有问题」而没有
    「因此可以……」的能力增量 → 当纯审计退回。判断重要性仍靠站会，这里只拦明确不合格。
    """
    issues = []
    decision = str(candidate.get("stakeholder_decision") or "").strip()
    gain = str(candidate.get("capability_gain") or "").strip()
    if not decision:
        issues.append("stakeholder_decision_missing")
    elif not any(role in decision for role in _VALUE_DECISION_ROLES):
        issues.append("stakeholder_decision_vague")
    if not gain:
        issues.append("capability_gain_missing")
    else:
        auditish = any(word in gain for word in _VALUE_AUDIT_WORDS)
        has_gain = any(word in gain for word in _VALUE_GAIN_WORDS)
        has_so_that = any(word in gain for word in ("因此", "从而", "以便", "就可以", "于是"))
        if auditish and not (has_gain and has_so_that):
            issues.append("audit_only")
        if not has_gain:
            # 2026-11-12 修：旧闸只认词表（「下降/提到」不在表内），把已量化的
            # 「从 0.4 提到 ≥0.8 / 侵入率下降 ≥30%」误判 unquantified；数字+比较符
            # 是更直接的量化证据，词表只作补充。
            if re.search(r"(≥|≤|>|<|→|从)[^。；;]{0,24}[0-9]+([.][0-9]+)?", gain):
                has_gain = True
        if not has_gain:
            issues.append("capability_gain_unquantified")
    difficulty = str(candidate.get("difficulty") or "").strip()
    scope_text = " ".join(str(candidate.get(field) or "") for field in
                          ("title", "research_question", "plain_summary"))
    if any(word in scope_text + difficulty for word in ("测量", "审计", "评测基准", "基准审计",
                                                            "基准可靠性", "榜单可靠性", "身份混淆")):
        issues.append("measurement_or_audit_banned")
    if not difficulty:
        issues.append("difficulty_missing")
    else:
        kinds = [word for word in ("洞察", "工程", "理论", "算法", "策略") if word in difficulty]
        if not kinds:
            issues.append("difficulty_kind_missing")
        if any(word in difficulty for word in ("没人试过", "没人做过", "很新", "首次尝试")) and not kinds:
            issues.append("difficulty_is_merely_new")
        if not any(word in difficulty for word in ("近邻", "别人", "为什么还没", "没做", "没人")):
            issues.append("difficulty_no_prior_comparison")

    question = str(candidate.get("research_question") or "") + str(candidate.get("title") or "")
    if any(word in question for word in ("审计", "身份混淆", "可靠性", "不可复现")) and not gain:
        issues.append("audit_only")
    return issues


def _problem_issues(candidate: dict) -> list:
    """课题必须是问题，不是一次假设（2026-11-11 用户拍板）。

    缺 `problem_statement` / `success_criterion` / `attempts_budget` 的候选直接退回；
    问题要写成问句形态，成功标准要可测（数字/统计/交付物），预算 3–8 次。
    """
    issues: list = []
    problem = str(candidate.get("problem_statement") or "").strip()
    criterion = str(candidate.get("success_criterion") or "").strip()
    budget = candidate.get("attempts_budget")
    if not problem:
        issues.append("problem_statement_missing")
    else:
        if not any(token in problem for token in ("?", "？", "怎么", "如何", "为什么", "能否", "怎样")):
            issues.append("problem_statement_not_a_question")
        if "能不能打过" in problem or "是否优于" in problem:
            # 单假设伪装成问题：一次证伪就会死，正是 11-11 之前 10 次收口的形状。
            issues.append("problem_is_single_hypothesis")
    if not criterion:
        issues.append("success_criterion_missing")
    elif not any(ch.isdigit() for ch in criterion):
        issues.append("success_criterion_unmeasurable")
    try:
        budget_value = int(budget)
    except (TypeError, ValueError):
        issues.append("attempts_budget_missing")
    else:
        if not 3 <= budget_value <= 8:
            issues.append("attempts_budget_out_of_range")
    return issues


def validate_candidates(parsed) -> tuple[bool, str]:
    if not isinstance(parsed, dict):
        return False, "not_json_object"
    candidates = parsed.get("research_candidates")
    if not isinstance(candidates, list):
        return False, "research_candidates_missing_or_not_list"
    if len(candidates) > 3:
        return False, "too_many_candidates"
    for index, candidate in enumerate(candidates):
        if not isinstance(candidate, dict):
            return False, f"candidate_{index}_not_object"
        for field in ("title", "research_question", "validation_path", "plain_summary"):
            value = candidate.get(field)
            if not isinstance(value, str) or not value.strip():
                return False, f"candidate_{index}_{field}_invalid"
        plain = str(candidate.get("plain_summary") or "").strip()
        # 大白话摘要必须短到能被一眼读完；长成第二篇摘要就是没写大白话。
        if len(plain) > 400:
            return False, f"candidate_{index}_plain_summary_too_long"
        innovation = _innovation_issues(candidate)
        if innovation:
            return False, f"candidate_{index}_innovation:" + ",".join(innovation)
        value = _value_issues(candidate)
        if value:
            return False, f"candidate_{index}_value:" + ",".join(value)
        problem = _problem_issues(candidate)
        if problem:
            return False, f"candidate_{index}_problem:" + ",".join(problem)
        closest = candidate.get("closest_work")
        if not isinstance(closest, list) or len(closest) < 2:
            return False, f"candidate_{index}_closest_work_lt2"
        for work_index, work in enumerate(closest):
            # 2026-11-06 r43 合同修正：防造假防线在 verify_fulltext_evidence 的
            # PDF 落盘闸（逐候选拒，2026-10-24 拍板），不在自我声明层。旧逻辑
            # 要求 flag 必须为 True，等于整批杀掉诚实报 false 的输出（11-06
            # 13:18 candidate_1_closest_2 实证：2 条全核候选陪葬），而谎报
            # true 反而只死自己——激励倒挂。现在只要求 flag 是有意识填写的
            # bool；false=如实承认未核对，交证据闸机械核。
            if not isinstance(work, dict) or not isinstance(work.get("full_text_checked"), bool):
                return False, f"candidate_{index}_closest_{work_index}_fulltext_flag_missing"
        if QUALITY_GATE is None:
            return False, "quality_gate_unavailable"
        score = QUALITY_GATE.validate_candidate(candidate)
        if not score.get("eligible"):
            detail = score.get("reasons") or score.get("missing") or []
            return False, f"candidate_{index}_quality_gate:" + ",".join(detail)
    if not candidates:
        reason = parsed.get("no_candidate_reason")
        if not isinstance(reason, str) or not reason.strip():
            return False, "no_candidate_reason_missing"
    return True, ""


# ---------------------------------------------------------------- 背压闸

def _load_project_state():
    spec = importlib.util.spec_from_file_location(
        "research_project_state", os.path.join(P.SCRIPTS_DIR, "research-project-state.py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _drop_pre_direction_projects(active) -> set:
    """2026-11-05：用户换了方向后，旧方向下立的课题只是在收尾，不该占新方向的名额。

    否则旧题不结，新方向一题都出不来（11-05 13:00 实证：3 个 LNN 旧题顶满上限，
    换方向当天选题官停产）。按课题目录创建时间与 user-direction.set_at 比较；
    读不到方向或时间就原样返回（fail-open 到旧行为）。
    """
    names = set(active or [])
    try:
        path = os.path.join(str(RESEARCH_ROOT), "_state", "user-direction.json")
        with open(path, encoding="utf-8") as fh:
            direction = json.load(fh)
        set_at = dt.datetime.fromisoformat(str(direction.get("set_at") or "")).timestamp()
        expires = dt.datetime.fromisoformat(str(direction.get("expires_at") or "")).timestamp()
    except Exception:
        return names
    if time.time() > expires:
        return names
    kept = set()
    for name in names:
        try:
            created = os.stat(os.path.join(str(RESEARCH_ROOT), name)).st_ctime
        except OSError:
            kept.add(name)
            continue
        if created >= set_at:
            kept.add(name)
    return kept


def _backpressure_reason() -> str | None:
    """课题满负荷或审批批候选积压 → 返回跳过原因；None=可跑。

    fail-open：状态模块读不了不阻塞（宁可多产候选也别静默停摆，
    审批批对用户可见；异常记进返回 JSON 的 backpressure 字段）。
    """
    try:
        state = _load_project_state()
        active = state.active_project_names(root=str(RESEARCH_ROOT))
        active = _drop_pre_direction_projects(active)
        if len(active) >= MAX_ACTIVE_PROJECTS:
            return (f"active_projects={len(active)}≥{MAX_ACTIVE_PROJECTS}："
                    f"课题满负荷，选题官停产（结题/停止后自动恢复）")
    except Exception as exc:
        print(f"[topic-proposal] 背压-课题状态读取失败（fail-open）：{exc}",
              file=sys.stderr)
    try:
        approvals = _load_approvals()
        pending_count = sum(
            len([c for c in batch.get("candidates", [])
                 if isinstance(c, dict) and c.get("status") == "pending"])
            for batch in approvals.load_pending_batches())
        if pending_count >= MAX_PENDING_CANDIDATES:
            return (f"pending_candidates={pending_count}≥{MAX_PENDING_CANDIDATES}："
                    f"审批批候选积压，选题官停产等你消化")
    except Exception as exc:
        print(f"[topic-proposal] 背压-审批批读取失败（fail-open）：{exc}",
              file=sys.stderr)
    return None


# ---------------------------------------------------------------- 候选证据核验

_ARXIV_ID_RE = re.compile(r"(\d{4}\.\d{4,5})", re.IGNORECASE)


def verify_fulltext_evidence(candidates: list) -> tuple[list, list]:
    """arxiv 近邻必须在 G 盘论文库有 PDF 落盘（防 full_text_checked 声明造假）。

    选题官协议要求近邻全文深读且 fetch-paper 落盘——PDF 在不在是机械可验
    的客观证据。每条候选：arxiv 近邻 ≥2 且全部有 PDF 才放行。
    返回 (accepted, rejected)；rejected 带 title/reason/missing。
    """
    papers_dir = Path(P.RESEARCH_PAPERS_DIR)
    accepted: list = []
    rejected: list = []
    for candidate in candidates:
        works = candidate.get("closest_work") or []
        arxiv_ids: list[str] = []
        for work in works:
            if not isinstance(work, dict):
                continue
            match = _ARXIV_ID_RE.search(
                str(work.get("source") or "") + " " + str(work.get("title") or ""))
            if match:
                arxiv_ids.append(match.group(1))
        title = str(candidate.get("title") or "")[:60]
        if len(arxiv_ids) < 2:
            rejected.append({"title": title, "reason": "arxiv_neighbors_lt2",
                             "found": len(arxiv_ids)})
            continue
        missing = [aid for aid in arxiv_ids
                   if not (papers_dir / f"{aid}.pdf").is_file()]
        if missing:
            rejected.append({"title": title,
                             "reason": "missing_fulltext_evidence",
                             "missing_pdfs": missing})
            continue
        accepted.append(candidate)
    return accepted, rejected


# ---------------------------------------------------------------- 入库

def _load_approvals():
    spec = importlib.util.spec_from_file_location(
        "research_approvals", os.path.join(P.SCRIPTS_DIR, "research-approvals.py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _ingest(candidates: list) -> dict:
    approvals = _load_approvals()
    result = approvals.ingest_candidates(candidates)
    return result if isinstance(result, dict) else {"status": "failed", "error": "ingest returned non-dict"}


def _flush_pending() -> dict | None:
    """崩溃补账：上一轮已验证但没入库成功的候选先入库。"""
    if not PENDING_FILE.is_file():
        return None
    try:
        pending = json.loads(PENDING_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return {"status": "failed", "stage": "pending_replay",
                "error": f"pending unreadable: {exc}"}
    candidates = pending.get("research_candidates")
    ok, reason = validate_candidates(pending)
    if not ok or not isinstance(candidates, list):
        return {"status": "failed", "stage": "pending_replay", "error": reason}
    ingested = _ingest(candidates)
    if ingested.get("status") in {"pending_approval", "auto_approved"}:
        try:
            PENDING_FILE.unlink()
        except OSError:
            pass
    return {"status": "replayed", "stage": "pending_replay", "ingestion": ingested}


# ---------------------------------------------------------------- 主流程

def _remember_failed(failed_models: list, model: str) -> None:
    model = str(model or "").strip()
    if model and model not in failed_models:
        failed_models.append(model)
    del failed_models[:-3]


# ---------------------------------------------------------------- 预算闸
# 2026-10-24 用户拍板：GPT API 不稳是常态，路由链不能无限烧——没有总预算时
# 最坏 2 slot×3 重试×2400s 超时+退避+fallback ≈ 6 小时，13:00 开跑会撞
# 16:00 推进会。总预算内 GPT 段占大头、fallback 留储备；段预算耗尽不再
# 发起调用（显式 budget-exhausted 落 routes_log），双段都没出结果=
# failed/budget_exhausted，不假装 blocked。唤醒模式自限在外层硬杀之前
# 到期（外层杀掉本进程会留下孤儿 oneshot 继续烧 token）。

def _kill_process_tree(pid: int) -> None:
    """超时后整树杀（Windows 上 oneshot 的孙进程会抱着 stdout 管道）。

    2026-11-21 实证：选题官 oneshot 超时后只杀父进程，孙进程仍持有管道，
    communicate() 继续阻塞约 700s，把整轮总预算烧光，非 GPT 的 fallback
    路线一秒都没跑到（history: duration 1411s / error_kind budget_exhausted）。
    """
    try:
        if os.name == "nt":
            subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"],
                           capture_output=True, timeout=15)
        else:
            os.killpg(os.getpgid(pid), 9)
    except Exception:
        pass


def _spawn_process(command: list, env: dict):
    """起子进程的唯一接缝（selftest 用它注入假过程，不摸真 oneshot）。"""
    return subprocess.Popen(
        command, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        text=True, encoding="utf-8", errors="replace",
        env=env, stdin=subprocess.DEVNULL,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )


def _run_bounded(command: list, *, timeout: int, env: dict,
                 drain_seconds: int = 15) -> tuple[int | None, str, str, bool]:
    """跑子进程并强制超时。返回 (returncode, stdout, stderr, timed_out)。

    超时 = 整树杀 + 限时排空管道，保证调用方拿回控制权；不用
    subprocess.run，因为它在 Windows 上超时后仍会等孙进程放掉管道。
    """
    proc = _spawn_process(command, env)
    try:
        out, err = proc.communicate(timeout=timeout)
        return proc.returncode, out or "", err or "", False
    except subprocess.TimeoutExpired:
        _kill_process_tree(proc.pid)
        try:
            proc.communicate(timeout=drain_seconds)
        except subprocess.TimeoutExpired:
            pass
        return None, "", "", True


def _min_call_seconds() -> float:
    return float(os.environ.get("TOPIC_PROPOSAL_MIN_CALL_SECONDS", "300"))


def _budget_deadlines(wake: bool) -> tuple[float, float]:
    """(总预算截止, GPT 段截止) 的 monotonic 时刻。env 每次现读（测试可注入）。"""
    total = float(os.environ.get("TOPIC_PROPOSAL_TOTAL_BUDGET_SECONDS", "5400"))
    share = float(os.environ.get("TOPIC_PROPOSAL_GPT_BUDGET_SHARE", "0.6"))
    if wake:
        cap = (float(os.environ.get("GEMINI_WAKE_TIMEOUT_SECONDS", "4200"))
               - 600.0)  # 收尾余量：外层 subprocess 超时会硬杀本进程
        total = min(total, max(cap, 600.0))
    share = min(max(share, 0.1), 0.9)
    start = time.monotonic()
    return start + max(total, 0.1), start + max(total, 0.1) * share


WAKE_NOTE = """
【事件唤醒】云端 Gemini 检索结果刚被收割进 research/harvest/（INDEX 里
digested=false 的就是新到的）。接着你上次的近邻核验继续：先消化新资料
（值得长期保留的事实 graph_write_knowledge 写入 research:domain），
然后完成本轮选题输出。上次未完成的判断在你现有会话上下文里，不要重做
已完成步骤。
"""


def _direction_note() -> str:
    """用户点名方向（带时效）+ 过往反馈台账：一起注入选题提示词。

    2026-10-24 用户拍板：指定的方向要有 时效性，不许一直往那走；而且
    「留下所有我有意义的反馈信息，用于自进化、熟悉我」——所以这里除了
    当前方向，还并上 user-feedback.jsonl 的近期摘录（批准附言/否决理由/
    改过的方向/原话），让选题官真正「记得他」。
    """
    text = ""
    try:
        spec = importlib.util.spec_from_file_location(
            "research_direction", os.path.join(P.SCRIPTS_DIR, "research-direction.py"))
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        text = module.note()
    except Exception:
        text = ""
    digest = ""
    try:
        spec = importlib.util.spec_from_file_location(
            "research_feedback", os.path.join(P.SCRIPTS_DIR, "research-feedback.py"))
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        digest = module.digest()
    except Exception:
        digest = ""
    parts = []
    if text:
        parts.append(f"\n【用户指定方向（有时效）】\n{text}\n")
    if digest:
        parts.append(digest)
    brief_name, brief_data = _latest_topic_brief()
    if brief_name and brief_data:
        seeds = brief_data.get("seed_directions") if isinstance(brief_data.get("seed_directions"), list) else []
        compact_seeds = [
            {
                "id": s.get("id"),
                "resource": s.get("resource"),
                "idea": str(s.get("idea") or "")[:200],
                "we_build": str(s.get("we_build") or "")[:180],
                "capability_gain": str(s.get("capability_gain") or "")[:160],
                "unverified_premise": str(s.get("unverified_premise") or "")[:140],
            }
            for s in seeds[:3] if isinstance(s, dict)
        ]
        brief_digest = {
            "brief_file": brief_name,
            "capacity_note": str(brief_data.get("capacity_note") or "")[:240],
            "seed_directions": compact_seeds,
        }
        parts.append(
            "\n【晚间站会立项简报（topic-brief 种子，优先挑本机可实跑种子补全近邻 PDF 与四件套立项）】\n"
            + json.dumps(brief_digest, ensure_ascii=False, separators=(",", ":"))[:2200]
            + "\n"
        )
    closed = _closed_lines_digest()
    if closed:
        parts.append(
            "\n【已收口/判死的线（原样重提=白跑整轮；同类想法须给出与它们不同的缺陷与新判据）】\n"
            + json.dumps(closed, ensure_ascii=False, separators=(",", ":"))[:900]
            + "\n"
        )
    rules_path = RESEARCH_ROOT / "_state" / "strategy-rules.json"
    if rules_path.is_file():
        try:
            rules_snap = json.loads(rules_path.read_text(encoding="utf-8-sig"))
            ready_rules = [
                {
                    "rule_id": r.get("rule_id"),
                    "source": r.get("source_project"),
                    "probe": str(r.get("cheap_probe") or "")[:110],
                }
                for r in (rules_snap.get("rules") or [])
                if isinstance(r, dict) and r.get("status") in {"validated", "candidate_pending_prereg"}
            ][:5]
            if ready_rules:
                parts.append(
                    "\n【历史结案防死探针（新候选 validation_path 须避开同类死法并前置便宜探针）】\n"
                    + json.dumps(ready_rules, ensure_ascii=False, separators=(",", ":"))[:950]
                    + "\n"
                )
        except (OSError, ValueError):
            pass
    parts.append(_owner_seed_value("seed_note"))
    return "".join(parts)


def _persist_raw_response(text: str, target: Path | None = None) -> dict:
    """把这次 attempt 的模型原文覆盖落盘，返回 {bytes, at}（fail-open）。

    失败上下文只有落在盘上才能重放：provider 返回自然语言、契约违约、空输出
    这三种形态都必须留原文，否则下一轮只能看到一个 error_kind 就重烧一次调用。
    只留最近一次（覆盖式），不做堆积——这条通道的用途是「刚才那轮长什么样」。
    """
    path = target or RAW_RESPONSE
    try:
        payload = (text or "")[:MAX_RAW_CHARS]
        path.parent.mkdir(parents=True, exist_ok=True)
        temp = path.with_name(path.name + ".tmp")
        temp.write_text(payload, encoding="utf-8", errors="replace")
        os.replace(temp, path)
        return {"bytes": path.stat().st_size,
                "at": dt.datetime.now().astimezone().isoformat(timespec="seconds")}
    except OSError:
        return {"bytes": None, "at": None}


def _history_path() -> Path:
    configured = os.environ.get("TOPIC_PROPOSAL_HISTORY_FILE", "").strip().strip('"')
    if configured:
        return Path(configured)
    return RESEARCH_ROOT / "_state" / "topic-proposal-history.jsonl"


def _append_proposal_history(entry: dict) -> None:
    """Append one compact funnel row to topic-proposal-history.jsonl (fail-open, crash-safe)."""
    try:
        target = _history_path()
        target.parent.mkdir(parents=True, exist_ok=True)
        payload = {"schema": "topic-proposal-history/v1", **entry}
        raw = (json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8")
        with target.open("ab+") as handle:
            handle.seek(0, os.SEEK_END)
            pos = handle.tell()
            if pos > 0:
                handle.seek(pos - 1)
                if handle.read(1) != b"\n":
                    handle.seek(0, os.SEEK_END)
                    handle.write(b"\n")
            handle.seek(0, os.SEEK_END)
            handle.write(raw)
            handle.flush()
    except Exception:
        pass


def run(wake: bool = False) -> dict:
    t0 = time.monotonic()
    now_iso = dt.datetime.now().astimezone().isoformat(timespec="seconds")
    brief_name_start, _ = _latest_topic_brief()
    replay = _flush_pending()
    if isinstance(replay, dict) and replay.get("status") == "failed":
        failure = {"schema": "topic-proposal-health/v2",
                   "last_attempt_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
                   "last_attempt_status": "failed", "last_success": None,
                   "error_kind": "replay", "error": str(replay.get("error") or "pending replay failed")[:500],
                   "replay_pending": True}
        _write_state(failure)
        _append_proposal_history({
            "at": now_iso, "status": "failed", "wake": bool(wake),
            "duration_s": round(time.monotonic() - t0, 2),
            "topic_brief": brief_name_start or None,
            "error_kind": "replay", "error": failure["error"],
            "funnel": {"raw": 0, "contract_passed": 0, "contract_dropped": 0,
                       "evidence_accepted": 0, "evidence_rejected": 0, "ingested": 0},
        })
        return replay
    last = _read_state()
    current = _signal_snapshot()
    if not wake and _should_skip(last, current):
        skip_reason = "信号池无变化（图谱缺口/DIRECTIONS/harvest）"
        _append_proposal_history({
            "at": now_iso, "status": "skipped", "wake": False,
            "duration_s": round(time.monotonic() - t0, 2),
            "topic_brief": brief_name_start or None,
            "skip_reason": skip_reason, "signals": current,
            "funnel": {"raw": 0, "contract_passed": 0, "contract_dropped": 0,
                       "evidence_accepted": 0, "evidence_rejected": 0, "ingested": 0},
        })
        return {"status": "skipped", "reason": skip_reason, "signals": current}
    # 背压闸（2026-10-24 用户拍板）：定时模式直接停产；唤醒模式继续跑但
    # 注入背压指令——资料消化照做（一次性成本），本轮不产新候选。
    pressure = _backpressure_reason()
    if pressure and not wake:
        _append_proposal_history({
            "at": now_iso, "status": "backpressure-skip", "wake": False,
            "duration_s": round(time.monotonic() - t0, 2),
            "topic_brief": brief_name_start or None,
            "skip_reason": pressure, "signals": current,
            "funnel": {"raw": 0, "contract_passed": 0, "contract_dropped": 0,
                       "evidence_accepted": 0, "evidence_rejected": 0, "ingested": 0},
        })
        return {"status": "backpressure-skip", "reason": pressure, "signals": current}
    # 事件唤醒续会话：gemini-watch 收到结果立刻叫醒我们，--session-id
    # 恢复上次选题官会话（含它挂起的近邻核验上下文）。
    resume_session = None
    if wake:
        resume_session = str(last.get("last_session_id") or "").strip() or None
    _write_state({**last, "last_attempt_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
                  "last_attempt_status": "started", "last_success": None})

    prompt_fd = None
    usage_fd, usage_path = None, None
    import tempfile
    prompt_fd, prompt_path = tempfile.mkstemp(suffix=".txt", prefix="topic-proposal-")
    usage_fd, usage_path = tempfile.mkstemp(suffix=".json", prefix="topic-proposal-usage-")
    os.close(usage_fd)
    with os.fdopen(prompt_fd, "w", encoding="utf-8") as fh:
        fh.write(((WAKE_NOTE if wake else "")
                  + (BACKPRESSURE_NOTE if pressure else "")
                  + _direction_note()
                  + PROMPT))
    env = os.environ.copy()
    env["HERMES_HOME"] = os.path.join(HERMES_HOME, "profiles", "research")
    env["HERMES_AGENT_HOME"] = env["HERMES_HOME"]
    env["HERMES_PROFILE"] = "research"
    env["HERMES_PYTHON"] = r"<DATA_ROOT>"
    if getattr(P, "RESEARCH_PYTHON", ""):
        env.setdefault("RESEARCH_PYTHON", P.RESEARCH_PYTHON)
    failed_models: list[str] = []   # fallback 段（非 GPT 执行证据路由）的失败排除
    gpt_failed: list[str] = []      # GPT 段的失败排除（独立计数：充足重试后再换）
    routes_log: list[dict] = []
    # 本次 attempt 的模型原文落盘结果；空 dict=这轮压根没起模型调用。
    # health 里显式写 0 而不是沿用上一轮的值，否则仪表盘会拿旧原文冒充本轮可重放。
    raw_slot: dict = {}
    result: dict = {"status": "failed", "error": "no attempt made"}
    route_info: dict = {}
    usage: dict = {}

    def _classify_failure(text: str) -> str:
        try:
            from task_failure_classify import classify
            return str(classify(text)["category"])
        except Exception:
            return "unknown"

    def _read_usage_model() -> str:
        try:
            with open(usage_path, encoding="utf-8") as fh:
                value = json.load(fh)
            if isinstance(value, dict):
                return str(value.get("model") or "")
        except (OSError, ValueError):
            pass
        return ""

    def _parse_output(out: str):
        for line in reversed(out.splitlines()):
            line = line.strip().strip("`")
            if line.startswith("{"):
                try:
                    value = json.loads(line)
                    if isinstance(value, dict):
                        return value
                except ValueError:
                    continue
        # Fallback: backwards JSONDecoder.raw_decode for multi-line JSON envelopes
        decoder = json.JSONDecoder()
        for idx in reversed([i for i, ch in enumerate(out) if ch == "{"]):
            try:
                obj, _end = decoder.raw_decode(out, idx)
            except ValueError:
                continue
            if isinstance(obj, dict) and "research_candidates" in obj:
                return obj
        return None

    def _salvage_valid_subset(parsed_obj: Any) -> dict | None:
        """单条候选小瑕疵不连坐整批合格候选（防止 2 好 + 1 瑕全灭导致连续 0 产出）。"""
        if not isinstance(parsed_obj, dict):
            return None
        cands = parsed_obj.get("research_candidates")
        if not isinstance(cands, list) or not (1 < len(cands) <= 3):
            return None
        kept = []
        dropped = []
        for idx, cand in enumerate(cands):
            sub_ok, sub_reason = validate_candidates({"research_candidates": [cand]})
            if sub_ok:
                kept.append(cand)
            else:
                dropped.append({"index": idx, "reason": sub_reason})
        if not kept:
            return None
        return {**parsed_obj, "research_candidates": kept, "_contract_dropped": dropped}

    def _call_once(routed: list[str], reasoning: str,
                   call_timeout: int | None = None) -> tuple[str, dict | None, str]:
        """跑一次选题官 oneshot。outcome ∈ ok / violated / timeout / failed。"""
        effective_timeout = int(call_timeout or TIMEOUT)
        command = [PYTHON, ONESHOT, prompt_path, *routed, "--reasoning", reasoning,
                   "--toolsets", "file,terminal,research,graph,web,skills",
                   "--usage-file", usage_path]
        if resume_session:
            command.extend(["--session-id", resume_session])
        rc, out, err, timed_out = _run_bounded(
            command, timeout=effective_timeout, env=env)
        if timed_out:
            return "timeout", None, f"topic officer timed out after {effective_timeout}s"
        if rc != 0:
            return "failed", None, (err or out or "")[:400]
        out = (out or "").strip()
        raw_slot.update(_persist_raw_response(out))
        parsed = _parse_output(out)
        ok, reason = validate_candidates(parsed)
        if not ok:
            salvaged = _salvage_valid_subset(parsed)
            if salvaged is not None:
                return "ok", salvaged, ""
            try:
                RAW_EVIDENCE.write_text(
                    out[-20000:] or json.dumps({"error": f"topic_contract:{reason}",
                                                "stdout_empty": True}, ensure_ascii=False),
                    encoding="utf-8")
            except OSError:
                pass
            return "violated", None, f"topic_contract:{reason}"
        return "ok", parsed, ""

    try:
        outcome: str = "none"
        parsed: dict | None = None
        error: str = ""
        total_deadline, gpt_deadline = _budget_deadlines(wake)

        def _stage_call_timeout(stage_deadline: float) -> int:
            remaining = min(stage_deadline, total_deadline) - time.monotonic()
            return int(max(60, min(TIMEOUT, remaining - 30)))

        # ---- 段 1：GPT 推理路线（2026-10-24 用户拍板：高智商任务优先 GPT，
        # xhigh 就好——max 容易开一堆子 agent；API 不稳给足同模型重试，
        # 重试耗尽换下一个 GPT 候选）----
        for _slot in range(GPT_MODEL_SLOTS):
            if gpt_deadline - time.monotonic() < _min_call_seconds():
                if _slot == 0:  # GPT 段一次都没跑就预算尽：留一条可观测记录
                    routes_log.append({"stage": "gpt", "outcome": "budget-exhausted",
                                       "detail": f"stage {int(max(gpt_deadline - time.monotonic(), 0))}s left"})
                break
            try:
                routed = reasoning_route_args(exclude_models=tuple(gpt_failed))
            except Exception as exc:
                routes_log.append({"stage": "gpt", "outcome": "no-candidate",
                                   "detail": str(exc)[:140]})
                break
            gpt_model = routed[routed.index("--model") + 1] if "--model" in routed else ""
            gpt_provider = (routed[routed.index("--provider") + 1]
                            if "--provider" in routed else "")
            for retry in range(1, GPT_RETRIES + 1):
                remaining_stage = gpt_deadline - time.monotonic()
                remaining_total = total_deadline - time.monotonic()
                if (remaining_stage < _min_call_seconds()
                        or remaining_total < _min_call_seconds()):
                    routes_log.append({"stage": "gpt", "model": gpt_model,
                                       "outcome": "budget-exhausted",
                                       "detail": f"stage {int(max(remaining_stage, 0))}s / "
                                                 f"total {int(max(remaining_total, 0))}s left"})
                    outcome = "budget-exhausted"
                    break
                route_info = {"stage": "gpt", "model": gpt_model,
                              "provider": gpt_provider,
                              "reasoning": GPT_REASONING, "attempt": retry}
                outcome, parsed, error = _call_once(
                    routed, GPT_REASONING,
                    call_timeout=_stage_call_timeout(gpt_deadline))
                entry = dict(route_info, outcome=outcome,
                             **({"error": error[:160]} if error else {}))
                if outcome in ("timeout", "failed"):
                    used = _read_usage_model() or gpt_model
                    if used:
                        _remember_failed(gpt_failed, used)
                    kind = (_classify_failure(error) if outcome == "failed"
                            else "timeout")
                    entry["failure_kind"] = kind
                    routes_log.append(entry)
                    if kind in ("auth", "logic"):
                        outcome = "abort"  # 硬错误：不值得再试任何 GPT
                        break
                    # API 不稳是常态：退避后同模型再试；末次失败不必等，
                    # 直接换下一个 GPT slot；退避不越过段预算
                    if retry < GPT_RETRIES:
                        pause = min(
                            GPT_BACKOFF_SECONDS[min(retry - 1,
                                                    len(GPT_BACKOFF_SECONDS) - 1)],
                            max(0.0, gpt_deadline - time.monotonic()
                                - _min_call_seconds()))
                        if pause > 0:
                            time.sleep(pause)
                        continue
                    break  # 重试耗尽：exclude 该模型，换下一个 slot
                routes_log.append(entry)
                break  # ok / violated：内容层面已有结论，不再重试
            if outcome in ("ok", "violated", "abort"):
                break

        # ---- 段 2：fallback —— open_semantic 非 GPT 证据路由（判断重不降免费池）----
        if outcome not in ("ok", "violated"):
            for attempt in range(1, ATTEMPTS + 1):
                remaining_total = total_deadline - time.monotonic()
                if remaining_total < _min_call_seconds():
                    routes_log.append({"stage": "fallback", "outcome": "budget-exhausted",
                                       "detail": f"total {int(max(remaining_total, 0))}s left"})
                    outcome = "budget-exhausted"
                    break
                try:
                    routed = execution_route_args(exclude_models=tuple(failed_models),
                                                   task_class="open_semantic")
                except Exception as exc:
                    routes_log.append({"stage": "fallback", "outcome": "no-candidate",
                                       "detail": str(exc)[:140]})
                    result = {"status": "blocked",
                              "error": "GPT 推理路线与非 GPT 证据路由均不可用: "
                                       + str(exc)[:200]}
                    break
                model = routed[routed.index("--model") + 1] if "--model" in routed else ""
                provider = (routed[routed.index("--provider") + 1]
                            if "--provider" in routed else "")
                route_info = {"stage": "fallback-open_semantic", "model": model,
                              "provider": provider, "task_class": "open_semantic",
                              "reasoning": FALLBACK_REASONING, "attempt": attempt}
                outcome, parsed, error = _call_once(
                    routed, FALLBACK_REASONING,
                    call_timeout=_stage_call_timeout(total_deadline))
                entry = dict(route_info, outcome=outcome,
                             **({"error": error[:160]} if error else {}))
                if outcome in ("timeout", "failed"):
                    used = _read_usage_model() or model
                    if used:
                        _remember_failed(failed_models, used)
                    kind = (_classify_failure(error) if outcome == "failed"
                            else "timeout")
                    entry["failure_kind"] = kind
                    routes_log.append(entry)
                    if kind in ("auth", "logic"):
                        break
                    if attempt < ATTEMPTS:
                        continue
                    break
                routes_log.append(entry)
                break

        # ---- 结果处理 ----
        contract_dropped: list = []
        contract_passed_count = 0
        evidence_accepted_count = 0
        evidence_rejected: list = []
        ingested_count = 0
        if outcome == "ok" and parsed is not None:
            parsed = dict(parsed)
            contract_dropped = list(parsed.pop("_contract_dropped", None) or [])
            contract_passed_count = len(parsed.get("research_candidates") or [])
            # 契约通过 → 证据核验（2026-10-24 用户拍板：送生产的候选要过
            # 客观证据闸——arxiv 近邻必须在 G 盘论文库有 PDF 落盘，
            # full_text_checked=true 不再是自我声明）。
            accepted, evidence_rejected = verify_fulltext_evidence(
                parsed["research_candidates"])
            evidence_accepted_count = len(accepted)
            if evidence_rejected:
                try:
                    RAW_EVIDENCE.write_text(
                        (RAW_EVIDENCE.read_text(encoding="utf-8")
                         if RAW_EVIDENCE.is_file() else "")
                        + "\n<!-- evidence_rejected "
                        + time.strftime("%Y-%m-%dT%H:%M:%S")
                        + " -->\n" + json.dumps(evidence_rejected, ensure_ascii=False),
                        encoding="utf-8")
                except OSError:
                    pass
            if parsed["research_candidates"] and not accepted:
                result = {"status": "failed",
                          "error_kind": "evidence_gate",
                          "error": "all_candidates_rejected_by_evidence_gate",
                          "evidence_rejected": evidence_rejected}
            else:
                parsed = {**parsed, "research_candidates": accepted}
                # 候选先落 pending 再入库（崩溃安全）
                try:
                    PENDING_FILE.parent.mkdir(parents=True, exist_ok=True)
                    p_fd, temp = tempfile.mkstemp(prefix=".topic-pending-", suffix=".tmp", dir=str(PENDING_FILE.parent))
                    try:
                        with os.fdopen(p_fd, "w", encoding="utf-8") as fh:
                            json.dump(parsed, fh, ensure_ascii=False)
                            fh.flush()
                            os.fsync(fh.fileno())
                        os.replace(temp, PENDING_FILE)
                    finally:
                        if os.path.exists(temp):
                            try:
                                os.unlink(temp)
                            except OSError:
                                pass
                except OSError as exc:
                    result = {"status": "failed",
                              "error": f"pending write failed: {exc}"}
                else:
                    if parsed["research_candidates"]:
                        ingested = _ingest(parsed["research_candidates"])
                        result = {"status": "ok", "route": route_info,
                                  "ingestion": ingested,
                                  "candidate_count": len(parsed["research_candidates"]),
                                  **({"evidence_rejected": evidence_rejected}
                                     if evidence_rejected else {})}
                        if ingested.get("status") not in {"pending_approval", "auto_approved"}:
                            result["status"] = "failed"
                            result["error"] = f"ingest: {ingested.get('status')}"
                        else:
                            ingested_count = len(parsed["research_candidates"])
                            try:
                                PENDING_FILE.unlink()
                            except OSError:
                                pass
                    else:
                        result = {"status": "ok", "route": route_info,
                                  "candidate_count": 0,
                                  "no_candidate_reason": parsed.get("no_candidate_reason")}
                        try:
                            PENDING_FILE.unlink()
                        except OSError:
                            pass
        elif result.get("status") != "blocked":
            if outcome == "violated":
                result = {"status": "failed", "error_kind": "topic_contract",
                          "error": error}
            elif outcome == "abort":
                result = {"status": "failed", "error_kind": "route",
                          "error": f"gpt abort: {error}"}
            elif outcome == "budget-exhausted":
                # 双段都没能在预算内出结果——真实失败，落账可见（stats 里
                # error_kind=budget_exhausted），不是路由不可用（blocked）
                result = {"status": "failed", "error_kind": "budget_exhausted",
                          "error": "路由链预算耗尽：GPT 段与 fallback 段均未在预算内出结果"}
            elif outcome in ("timeout", "failed"):
                result = {"status": "failed",
                          **({"error_kind": "timeout"} if outcome == "timeout" else {}),
                          "error": error or outcome}
            else:
                result = {"status": "failed", "error": f"no result: {outcome or 'none'}"}
        if routes_log:
            result["routes"] = routes_log
        try:
            with open(usage_path, encoding="utf-8") as fh:
                usage = json.load(fh)
            if not isinstance(usage, dict):
                usage = {}
        except (OSError, ValueError):
            usage = {}
        status = str(result.get("status") or "failed")
        # last_session_id 供事件唤醒续会话（gemini-watch --wake → --session-id）
        session_id = str(usage.get("session_id") or "").strip() or last.get("last_session_id")
        brief_name_done, _ = _latest_topic_brief()
        funnel = {
            "raw": contract_passed_count + len(contract_dropped),
            "contract_passed": contract_passed_count,
            "contract_dropped": len(contract_dropped),
            "evidence_accepted": evidence_accepted_count,
            "evidence_rejected": len(evidence_rejected),
            "ingested": ingested_count,
        }
        health_state = {
            **last,
            "schema": "topic-proposal-health/v2",
            "last_attempt_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
            "last_attempt_status": status,
            "last_success": current if status == "ok" else None,
            "last_success_at": (time.strftime("%Y-%m-%dT%H:%M:%S")
                                 if status == "ok" else last.get("last_success_at")),
            "last_topic_brief": brief_name_done if status == "ok" else last.get("last_topic_brief"),
            "last_session_id": session_id,
            "error_kind": str(result.get("error_kind") or "") or None,
            "error": str(result.get("error") or "")[:500] or None,
            "route_attempts": routes_log[-12:],
            "candidate_count": int(result.get("candidate_count") or 0),
            "accepted_count": int(result.get("candidate_count") or 0),
            "last_funnel": funnel,
            # 本轮模型原文（覆盖式，见 _persist_raw_response）。始终显式写：
            # 本轮没起调用就写 0，不让上一轮的旧文件被当成本轮可重放的 raw。
            "raw_response_bytes": int(raw_slot.get("bytes") or 0),
            "raw_response_at": raw_slot.get("at"),
            "raw_response_path": str(RAW_RESPONSE),
            "replay_pending": PENDING_FILE.is_file(),
            "signals": current,
        }
        ingestion = result.get("ingestion") if isinstance(result.get("ingestion"), dict) else {}
        if ingestion.get("batch_id"):
            health_state["ingested_batch_ids"] = [ingestion.get("batch_id")]
        _write_state(health_state)
        _append_proposal_history({
            "at": dt.datetime.now().astimezone().isoformat(timespec="seconds"),
            "status": status,
            "wake": bool(wake),
            "duration_s": round(time.monotonic() - t0, 2),
            "topic_brief": brief_name_done or None,
            "funnel": funnel,
            **({"contract_dropped": contract_dropped} if contract_dropped else {}),
            **({"evidence_rejected": evidence_rejected} if evidence_rejected else {}),
            **({"no_candidate_reason": result.get("no_candidate_reason")}
               if result.get("no_candidate_reason") else {}),
            "error_kind": str(result.get("error_kind") or "") or None,
            "error": str(result.get("error") or "")[:300] or None,
            "route": route_info or None,
            "routes_count": len(routes_log),
            "batch_id": ingestion.get("batch_id") or None,
            "signals": current,
        })
        try:
            usage_ledger.record(
                "topic-proposal", usage, ok=status == "ok",
                error_kind=str(result.get("error_kind") or result.get("error") or "")[:80] or None,
                route={"args": route_info},
                # 2026-10-26：唤醒路径走 `hermes chat --resume`（CLI 没有 --usage-file），
                # 拿不到 usage；不落行 = 每次事件唤醒烧的模型成本在账本里完全隐形
                # （10-26 实测 08:24/13:21 两次唤醒零行）。force 落一条任务面行，
                # tokens 缺失如实标 usage_missing，唤醒不再隐身。
                force=bool(wake and not usage),
                extra={"signals": current, "routes": routes_log,
                       "wake": True if wake else None,
                       "usage_missing": True if (wake and not usage) else None})
        except Exception:
            pass
        return {**result, "signals": current,
                "usage": {k: usage.get(k) for k in ("model", "provider", "input_tokens",
                                                    "output_tokens") if usage.get(k) is not None},
                "replay": replay}
    finally:
        for path in (prompt_path, usage_path):
            try:
                os.unlink(path)
            except OSError:
                pass


def exit_code_for_result(result: dict) -> int:
    """将业务状态传给 cron；等待/跳过不是失败，业务失败必须可见。"""
    status = str((result or {}).get("status") or "failed")
    return 1 if status == "failed" else 0


if __name__ == "__main__":
    payload = run(wake="--wake" in sys.argv)
    print(json.dumps(payload, ensure_ascii=False))
    raise SystemExit(exit_code_for_result(payload))





