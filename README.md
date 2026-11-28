# Hermes Archive — 一个个人 Agent 系统的完整遗体与解剖报告

> **English TL;DR**: This is the complete archive of "Hermes", a personal AI agent system
> built and run in production for ~3 months (Sep–Nov 2026) by a single undergraduate student.
> At its peak: **12 agent profiles, 67 cron jobs, 25 plugins, 487 self-built skills,
> a federated knowledge graph, a fully autonomous nightly research laboratory, and a
> self-modification framework with anti-self-destruct guardrails** — all running on a
> Windows laptop and a small cloud VPS. It was retired not because it broke, but because
> the builder finally admitted a hard truth: **he built the cathedral but never worshipped in it.**
> This repo preserves everything worth learning from the experiment — the architecture,
> the prompts, the 67 production cron jobs, and an honest retrospective on what actually
> worked and what was pure over-engineering.

---

## 这是什么

Hermes 是一个**网关型个人 Agent 系统**——用户的设想是：手机上通过 Telegram 随口一句话，
agent 就能干活；人不在的时候，它自己推进科研任务。为此在 Hermes 0.20（Python 网关框架）
之上建造了一整套上层建筑：

| 层 | 规模 | 状态 |
|---|---|---|
| Agent 居民 | 12 个 profile（main 协调员 + social/docs/operator/research 专员 + 6 个 lab 工人 + concierge） | 完整保留 |
| 定时任务 | **67 个 cron 岗**（59 运行 / 8 暂停），覆盖科研、生活、运维、自我进化 | 完整解剖 |
| 插件系统 | 25 个插件（图谱/派发/能力注册/浏览器桥/多平台栈） | 架构提炼 |
| 知识图谱 | federated namespaces（shared:core / private:agent / private:*），800+ 节点 | 设计文档 |
| 自建技能 | **487 个 agent 自建 skill**（GROWTH.md 台账） | 统计留存 |
| 研究管线 | 无人值守夜班实验室：6 个 lab-* 工人角色 + 交接门控 + 三层看护 | 完整文档 |
| 自进化框架 | agent 安全修改自身框架的能力（含防自毁边界） | 设计文档 |

**运行时长**：2026-09 至 2026-11，约 3 个月真实生产运行（不是玩具 demo）。
**数据规模**：68 GB 数据根（会话/轨迹/语料/备份/快照）。

## 为什么退役（诚实版）

**建造时间远远超过使用时间。**

- 设计初衷是"真正帮我干活"，实际使用却是"做一些杂事，还经常干不好"
- 退役前一周，用户与系统的对话次数是 **零**
- 手机端原生 agent + 电脑端 agent 的直连架构（DSH 方案）出现后，"用聊天软件当中转站"
  这个 Hermes 的核心存在理由消失了——新架构能更专注地完成一件任务
- 大厂 personal agent 的生态集成度碾压个人手搓
- 68 GB 数据占着固态硬盘，开机自启吃着系统资源，59 个定时任务大部分"没有实质性作用"

**但这不是失败**——这是一个本科生能造出的最复杂的个人 agent 系统之一，
其中的架构思考（无论是正面的还是负面的教训）都值得被完整保存。

## 仓库地图

```
⭐ 四个可运行迁移包（纯标准库零依赖，拉下来就能用）：

nightshift/                        夜班自主研究管线：选单元→派工人→交接门控→状态推进
fedgraph/                          联邦知识图谱：sqlite 单库多 namespace + 注入装配 + 纠错闭环
lifecycles/                        记忆生命周期：收割(零成本)→蒸馏(一次调用)→清理(纯清扫)，独立水位线
selfmod/                           自进化安全框架：边界白名单+强制备份+契约自检+失败自动回滚+防自毁

docs/
  00-system-overview.md            全局架构总览（新写：整个系统怎么咬合）
  01-research-architecture-overview.md   研究管线一页看懂（原文）
  02-system-integration-handoff.md       自进化任务交接 prompt（原文，本站最珍贵文档之一）
  03-cron-orchestration.md         67 岗调度的解剖学
  04-memory-and-graph.md           联邦知识图谱设计
  05-retro-design-decisions.md     关键设计决策回顾

personas/                          人格契约原文（SOUL.md 系列）
  soul-main.md                     协调员"小龙虾"（含时效纪律等真实生产规则）
  soul-research.md                 研究专员（494 行，深度工程化的科研人格）
  soul-social.md / soul-docs.md / soul-operator.md

artifacts/
  cron-jobs.sanitized.json         67 个生产 cron 岗的完整标本（脱敏）
  growth-ledger-excerpt.md         成长日志节选：一个 agent 系统的自我发展台账
  original-scripts/                原始生产脚本标本（20 个/10062 行，脱敏考古用）
  original-plugins/                居民插件群标本（25 个插件完整源码+深度索引）

RETROSPECTIVE.md                   复盘：什么有效、什么是过度工程、给后来者的教训
```

## 想用而不只是看？

四个包各自独立、可单独使用、也可组合成完整系统：

| 你要什么 | 拿哪个 |
|---|---|
| 睡觉时让 agent 推进科研课题 | `nightshift/` |
| 给你的 agent 系统加长期记忆与知识治理 | `fedgraph/` + `lifecycles/` |
| 让 agent 能安全修改自身框架（防自毁） | `selfmod/` |
| 偷设计思想 | `docs/` + `artifacts/original-plugins/` 的深度索引 |

全部纯标准库零依赖，runtime 无关——工人可以是 claude code / codex / aider / 任何 CLI agent。

## 三分钟速览：最值得关注的三样东西

1. **`docs/02-system-integration-handoff.md`** —— 一份给"零上下文接手 agent"的交接 prompt。
   它展示了一种极致的 agent 任务工程：如何防止 agent 敷衍、如何传承血泪教训、
   如何要求"先评估再动手"。即使用部分设计过时，这份文档作为 **agent 交接工程的标本**仍然是一流的。

2. **研究管线的"无对话记忆"设计**（`docs/01`）——夜班单元之间不靠对话记忆，
   只靠交接单 + 文件事件 + workflow.json 三样东西交接。这是对长任务链 agent 系统
   最诚实的工程回答：**凡是不能落盘的状态都不是状态**。

3. **`RETROSPECTIVE.md`** —— 建造者的诚实复盘。哪些设计经住了生产考验，
   哪些是"听起来美"的过度工程，以及终极问题：**为什么精心设计的 personal agent
   敌不过"能专注干好一件事"的简单架构**。

## 使用建议

- 想偷设计：直接读 `docs/` 和 `personas/`，里面每一条规则都是用真实事故换来的
- 想警醒自己别过度工程：先读 `RETROSPECTIVE.md`
- 想研究 agent 提示词工程：`soul-research.md` 494 行是本站最深的一份人格契约
- 一切内容按原样保留（中文原文），这是真实生产系统的样子，不是教学简化版

## License

MIT — 拿走任何对你有用的东西。如果这套系统的教训让你少造一座没人朝拜的教堂，它的使命就完成了。
