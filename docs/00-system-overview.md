# Hermes 系统全局架构（退役时快照 · 2026-11）

> 本文是考古地图：整个系统怎么咬合。基于退役时（2026-11-28）的生产状态整理。
> 阅读顺序建议：本文 → 01（研究管线形状）→ 02（自进化交接）→ 03/04（专题）。

---

## 一句话架构

**一个 Python 网关（gateway）托举多个独立人格（profile），共享一套插件系统与联邦知识图谱，
67 个 cron 岗驱动昼夜两条生产线，用 Telegram 作为用户入口。**

```
用户（手机 Telegram）
    │
    ▼
┌─ Gateway（Windows 笔记本常驻，登录自启）───────────────┐
│  telegram-multiplex → 路由到对应 profile               │
│                                                       │
│  ┌─ main（协调员"小龙虾"）                            │
│  │   任务框架/委派/验收/连续性——不亲自干专家活          │
│  ├─ social（归档专员）QQ/微信/Telegram 归档查询        │
│  ├─ docs（文档专员）Office/PDF                        │
│  ├─ operator（操作专员）桌面/浏览器/安卓               │
│  ├─ research（研究专员）白天复盘+编排                  │
│  └─ lab-scout/planner/executor/verifier/writer/+1     │
│      夜班实验室六工人（各一个 profile）                 │
│                                                       │
│  共享层：                                              │
│  ├─ 25 个插件（图谱/派发/能力/浏览器桥/模型池…)         │
│  ├─ federated-graph.sqlite（唯一长期认知源）            │
│  ├─ cron/jobs.json（67 岗唯一任务表）                  │
│  └─ 447 个运维/业务脚本                                │
└───────────────────────────────────────────────────────┘
    │
    ▼
模型层：stepfun（主）/ volc-ark（备）/ DeepSeek（备胎池）/ 免费池（杂活）
    │
    ▼
展示层：Joplin 云端（腾讯云）——研究产出/日报/审批都推到这里给用户看
```

## 关键机制索引

| 机制 | 本质 | 详见 |
|---|---|---|
| profile 隔离 | 每个 agent 独立 HERMES_HOME/SOUL/config/cron/skills；social/docs/operator 物理隔离，main 只读有界投影 | personas/ |
| SOUL.md 人格契约 | 角色+P0红线+P1规范+满意/不满意信号——改行为=改这里 | personas/ |
| 联邦图谱 | sqlite 单库多 namespace；shared:core 用户模型、private:agent 跨agent自我层、private:* 领域私有 | 04 |
| pre_llm_call 注入 | 每轮 LLM 调用前拼入：执行纪律+agent上下文包+用户模型投影+能力地图 | 04 |
| cron 调度 | 唯一任务表；子进程 env 清空（脚本自载 secrets）；脚本 containment 校验；no_agent 纯脚本岗 | 03 |
| 后台 weaver | HERMES_AGENT_ROLE=network_weaver 时后台工具可见；夜间从会话提炼画像 | 04 |
| 夜班生产线 | night-production.py 纯脚本驱动器，烧模型的是工人会话 | 01 |
| 交接门控 | 10 字段校验+产物存在性核验，不过退回改，3 次升级 | 01 |
| 自进化框架 | 备份/回滚/边界白名单 + 契约自检（21+47+24+18+25…项）| 02 |
| 模型池轮换 | openrouter-rotator 付费池+付费榜+fallback 链 | plugins |

## 数据布局（退役时真实体积）

```
D:\hermes-data\        68.4 GB（数据根：配置/插件/脚本/cron/会话/轨迹/语料/备份）
├─ profiles/            3.9 GB（12 个人格的家）
├─ tools/               2.3 GB（QQ/微信外部工具及各自 venv）
├─ experiments/         2.3 GB
├─ resident-agents/     2.2 GB
├─ archives/            2.2 GB
├─ migration/           1.6 GB（历史迁移材料）
├─ research/            1.2 GB（研究管线全部课题）
├─ scripts/             1.2 GB（447 个脚本）
├─ backups/             1.1 GB
├─ state-snapshots/     1.0 GB
└─ （其余 40+ GB 在更深层：sessions/cache/trajectories/语料等生成物）
```

**教训直接刻在体积里**：68 GB 中真正构成"系统"的（配置/插件/脚本/文档）不到 3 GB，
其余全是运行生成物。一个系统的数据膨胀速度可以轻易超过它的价值增长速度。

## 云上部分（腾讯云 4c/3.6G）

- Joplin server（产出展示，sqlite 后端）
- hermes-jk-gateway + weixin profile（云上镜像网关，零 cron——纯交互接入）
- miniflux + rsshub + headless chrome（RSS 基础设施）
- 退役时资源：内存仅剩 258Mi free，磁盘 79%——云上也是满的

## 入口协议（Telegram multiplex）

用户在 Telegram 一个 bot 里说话，multiplex 层按前缀/上下文路由到对应 profile。
设计意图是"一个入口多个专家"，实际效果见 RETROSPECTIVE——用户更多时候
根本不开口。
