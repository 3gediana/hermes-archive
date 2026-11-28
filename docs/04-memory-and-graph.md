# 联邦知识图谱与记忆体系

> 一个 agent 系统怎么记住事情——以及为什么记忆比想象中便宜、保鲜比想象中贵。

---

## 架构：一个 sqlite，多个 namespace

**核心设计**：单一 sqlite 文件（federated-graph.sqlite），用 namespace 做联邦分区。

| namespace | 内容 | 谁读谁写 |
|---|---|---|
| `shared:core` | 共享用户模型（user_fact/preference/goal/pattern/strategy） | 后台 weaver 写，全员可读 |
| `private:agent` | **跨 agent 共享的自我层**（self_model/capability/world_knowledge）——不按 agent 分，用 statement 前缀 `agent=xxx` 区分归属 | 直连 SQLite 写（有意绕过 graph_write 白名单），全员可读 |
| `private:social` / `private:operator` / `private:docs` | 领域私有区（social 的 user_fact 就有 900 条） | 本领域 agent 读写，main 只读有界投影 |

**关键决策**：自我认知层不隔离。设计理由——任何 agent 接任务时应该能
"自己发现别的 agent 会什么"（能力地图），所以能力注册全在共享自我层。
这是多 agent 知识管理里少见的联邦式取舍，事实证明概念正确、用量不足。

## 注入：pre_llm_call 每轮拼装

每轮 LLM 调用前，hook 拼入三类内容（临时当轮、不落盘）：

```
execution-discipline   6 条硬约束（时效纪律/证据纪律等）
agent-context-pack     夜间编译的 profile 契约包（各 agent 当前身份与任务背景）
user-model             实时投影：用户模型 + 自我模型 + 世界话题索引 + 能力边界 + 能力地图
```

60 秒 TTL 缓存、fails soft（图谱挂了不阻塞对话）、后台角色跳过注入。
**这是"让 agent 始终知道自己是谁、用户是谁、队友会什么"的实现机制。**

## 记忆的三段式生命周期（值得偷的设计）

```
trajectory-harvest   收割：原始轨迹 → 紧凑事实索引（零模型成本，纯解析）
trajectory-distill   蒸馏：事实索引 → 失败模式/画像/需求（免费池一次有界调用）
trajectory-prune     清理：7 天删原始、90 天压索引（纯 mtime 清扫，无状态）
```

每段独立水位线、可重复运行、单段失败不污染其他段。
**记忆系统不爆胎的关键不是存储结构，是生命周期纪律。**

## 纠错闭环

agent 发现图谱里有错 → `graph_report_error` → `process-feedback.py` 每日消费 →
修正落盘。记忆的权威性问题（错了怎么办）有正式答案，虽然实际用量很小。

## 诚实评价

- **设计上领先于当时主流**：2026 年下半年多数个人 agent 还在用"对话历史+向量库"
  二元记忆，这套东西有 namespace 治理、生命周期、纠错闭环、注入预算控制
- **规模上严重过剩**：800+ 节点服务一个每周零对话的用户
- **核心教训**：记忆系统的价格不是存储（sqlite 才几个 MB），是**保鲜**——
  每条记忆都在腐败，保鲜机制的复杂度随节点数超线性增长。
  用不上的记忆不是资产是负债，因为它会被当成事实引用
