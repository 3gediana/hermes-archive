# fedgraph — Hermes 联邦知识图谱参考实现

`fedgraph` 是从退役个人 agent 系统 **Hermes** 提炼出的联邦知识图谱 clean-room 包：
一个 sqlite 文件、多个 namespace、每轮 LLM 调用前注入用户/自我模型、后台 weaver
候选台账、以及“报错 → 消费 → 更正/驳斥”的纠错闭环。

它不是生产数据的复制。这里保留的是架构与纪律：**schema 可以继承，真实用户内容一个字
也不继承。** 包内所有示例都是虚构数据。

---

## 目录

- [这是什么](#这是什么)
- [设计哲学](#设计哲学)
- [架构图](#架构图)
- [快速开始](#快速开始)
- [核心概念](#核心概念)
- [API 速查](#api-速查)
- [与生产原版的差异](#与生产原版的差异)
- [局限性（诚实版）](#局限性诚实版)
- [文件地图](#文件地图)

---

## 这是什么

一句话：**给一组 agent 一个可审计、可纠错、有边界的长期记忆层。**

它解决的不是“把聊天记录存起来”，而是四个更硬的问题：

1. **谁有权读写什么记忆**——用 namespace 做联邦分区；
2. **agent 每轮怎么记得用户和自己**——`pre_llm_call` 注入执行纪律、上下文包、用户模型投影；
3. **后台提炼怎么不污染事实层**——weaver 只能先写候选，接受后才成为节点；
4. **记忆错了怎么办**——feedback 台账驱动正式更正或驳斥，旧证据不删除。

纯 Python 标准库：`sqlite3` / `dataclasses` / `json` 等，**运行时零 pip 依赖**。
数据库路径永远由调用方传入；包内没有任何环境硬编码路径。

---

## 设计哲学

### 1. 单文件事实源，namespace 做联邦

所有正式知识都在一个 sqlite 文件里。分区不是拆数据库，而是拆责任边界：

| namespace | 内容 | 读写纪律 |
|---|---|---|
| `shared:core` | 共享用户模型：`user_fact` / `preference` / `goal` / `pattern` / `strategy` | 后台 weaver 或明确用户陈述写入，全员可读 |
| `private:agent` | 跨 agent 共享自我层：`self_model` / `capability` / `world_knowledge` | 全员可读；归属不拆库，用 statement 里的 `agent=<id>` 前缀区分 |
| `private:<name>` | 领域私有区，如 `private:docs` | 先注册 namespace，再由对应领域 agent 读写 |

`shared:core` 不是垃圾桶。写入必须满足：

- 节点类型限于五类用户模型；
- `user_fact` / `preference` / `goal` / `strategy` 必须是 `user_asserted`
  （纠错闭环产生的 `user_corrected` 除外）；
- 只能低风险；
- 必须给 `scope` / `conditions` / `exceptions`；
- 必须有 `source.ref` 来源；
- tags 必须声明跨角色相关性（`agent:all` 或至少两个 `agent:`/`domain:`）；
- tags 必须带 `stable` / `durable` / `stability:*`。

这条入门闸是生产系统用事故换来的：**共享层每多一条烂知识，之后每轮注入都在替它缴税。**

### 2. 注入是投影，不是复制

每轮 LLM 调用前拼装三块临时文本：

```text
execution-discipline   执行纪律硬约束
agent-context-pack     当前 profile 的契约包（由调用方/夜间编译器发布）
user-model             用户模型 + 自我模型 + 世界话题索引 + 能力地图
```

它有三条生产级纪律：

- **60 秒 TTL 缓存**：避免每轮重复扫库；新写入最迟约一分钟进入投影；
- **fails soft**：图谱坏了最多失去记忆增强，绝不能阻塞基础对话；
- **后台角色跳过**：`weaver` / `validator` / `network_*` 默认返回空注入，后台任务上下文由调用方自己的任务包提供。

### 3. 候选不是事实

后台 weaver 的输入是会话文本，输出应该由调用方自己的 LLM 产生。本包不做语义提炼、
不内置模型、不假装能判断真伪。它只提供机械闭环：

```text
session text → extraction job → caller LLM → candidates → accept/reject → formal node
```

候选台账默认**不保存会话原文**，只保存 `session_ref` 和 sha256 指纹。

### 4. 记忆可以错，但不能没有纠错程序

纠错闭环：

```text
report_error(node, reason, correct_statement?)
  → node.status = disputed
  → graph_user_feedback(open)
  → consume_feedback()
      有 correct_statement：写正确版本 + supersedes 边 + 旧节点 superseded
      无 correct_statement：旧节点 refuted
  → feedback = done
```

旧记录不删除。删除会让审计链变成“系统从未错过”的假历史。

---

## 架构图

```text
                         ┌──────────────────────────────┐
                         │ caller LLM / nightly compiler│
                         │ （不属于本包）                │
                         └─────────────┬────────────────┘
                                       │
              extraction job / context pack / correction review
                                       │
┌──────────────────────────────────────▼──────────────────────────────────────┐
│                              federated graph.sqlite                         │
│                                                                              │
│  graph_namespaces   注册边界：shared:core / private:agent / private:<name>    │
│  graph_nodes        正式节点：用户模型、自我模型、能力、世界知识              │
│  graph_edges        证据边：supports/contradicts/supersedes/...               │
│  graph_context_packs 当前 profile 契约包                                      │
│  graph_weaver_candidates pending/rejected/accepted 候选台账                   │
│  graph_user_feedback open/done 纠错台账                                       │
│  graph_events       只增不改事件流水；node/edge version = event seq           │
└──────────────────────────────────────────────────────────────────────────────┘
          ▲                                  │                              ▲
          │                                  │                              │
   weaver accept/reject              pre_llm_call 注入                feedback consume
          │                                  │                              │
          │                                  ▼                              │
          │                  execution-discipline + pack + user-model       │
          │                                  │                              │
          └──────────── 候选先落台账，接受后才写正式节点 ────────────────────┘
```

---

## 快速开始

### 1. 环境

- Python **3.10+**；
- 运行时纯标准库，**不需要安装任何第三方包**。

直接在源码树运行：

```powershell
python examples/demo.py
```

或指定数据库位置：

```powershell
python examples/demo.py --db .\demo-graph.sqlite
```

如需安装成本地包：

```powershell
python -m pip install .
```

`pyproject.toml` 的 `dependencies` 为空；安装只涉及 Python 打包后端，运行时无依赖。

### 2. 最小使用示例

```python
from fedgraph import FederatedGraph, InjectionAssembler, initialize_database

DB = "./memory.sqlite"   # 路径由调用方决定
initialize_database(DB)

with FederatedGraph(DB) as graph:
    fact = graph.add_node(
        namespace="shared:core",
        kind="preference",
        statement="示例用户偏好先结论后细节",
        assertion="user_asserted",
        source={"ref": "demo:session", "summary": "用户直接陈述"},
        scope="所有实质回答",
        conditions="用户没有另行指定格式",
        exceptions="用户明确要求完整过程时",
        tags=["stable", "agent:all"],
        confidence=0.9,
    )

    graph.register_capability(
        agent_id="main",
        name="会议摘要",
        description="压缩会议记录为决策/行动项/风险",
        scope="shared",
        shared_with=["docs"],
        resource="./skills/meeting-summary.md",
        reuse="整理会议记录时",
    )

    graph.publish_context_pack(
        agent_id="main",
        content="## 身份\nmain 是示例协调 agent。",
    )

assembler = InjectionAssembler(DB, ttl_seconds=60)
text = assembler.pre_llm_call("main", budget_chars=5000)
print(text)
```

---

## 核心概念

### 节点类型

本包刻意只保留八种核心类型：

| kind | 所在层 | 含义 |
|---|---|---|
| `user_fact` | `shared:core` / 私有区 | 用户事实 |
| `preference` | `shared:core` / 私有区 | 用户偏好 |
| `goal` | `shared:core` / 私有区 | 用户目标 |
| `pattern` | `shared:core` / 私有区 | 稳定行为/协作模式，可推断 |
| `strategy` | `shared:core` / 私有区 | 与用户协作的策略 |
| `self_model` | `private:agent` / 私有区 | agent 自我认知、缺口、准则 |
| `capability` | `private:agent` | 已建造且可复用的能力 |
| `world_knowledge` | `private:agent` / 私有区 | agent 学到的世界知识 |

在 `private:agent` 中，`self_model` 与 `capability` 的 statement 必须带
`agent=<id>` 前缀。能力注册使用生产版格式：

```text
[能力] agent=main 【会议摘要】：把长会议记录压缩成... | 范围：shared | 共享给：main,docs | 资源：... | 复用：...
```

能力地图注入采用两级渐进披露：48 小时内的新能力展示详情，成熟能力只展示一行索引；
需要详情时再按名称查询图谱。

### 状态机

常用状态：

- `active` / `verified`：可作为权威知识；
- `disputed`：被用户纠错，保留为证据但注入层不作为权威；
- `superseded`：已被新事实取代；
- `refuted`：后台确认错误且无替代版本；
- `archived` / `forgotten` / `retired`：退出 live 视图但保留审计。

默认查询沿用生产语义，把 `verified/active/disputed` 视为 live evidence；
但注入投影会排除 `disputed`，避免把已被用户否定的旧事实继续当事实讲。

### 事件台账

每次写入都先追加 `graph_events`：

```text
seq / event_id / occurred_at / actor / event_type / namespace / entity_kind / entity_id / payload
```

节点与边的 `version` 就是对应事件 `seq`。这让“这条知识什么时候、由谁、为什么进来”
永远可回答。台账只增不改。

### 查询

`FederatedGraph.query()` 是确定性词面召回：

- 中文连续串切 bigram；
- 英文/数字按 token；
- 完整短语命中加权；
- confidence 提供轻微 tie-break；
- 默认排除 `risk='sensitive'`；
- 默认范围为 `shared:core + private:agent`。

它不包含 embedding。原因不是 embedding 不好，而是本包的硬约束是**零依赖、clone 即可跑**。
需要语义召回时，应在上层加自己的向量索引，而不是把外部服务偷偷塞进来。

---

## API 速查

### 建库与 namespace

```python
from fedgraph import initialize_database, FederatedGraph

initialize_database("./memory.sqlite")
with FederatedGraph("./memory.sqlite") as graph:
    graph.create_namespace("private:docs", owner="docs", description="文档领域")
    print([ns.name for ns in graph.list_namespaces()])
```

`shared:core` 与 `private:agent` 初始化时自动注册；其他私有区必须显式注册。

### 写节点 / 查询

```python
node = graph.add_node(namespace="shared:core", kind="goal", statement="...", ...)
nodes = graph.query("关键词", kinds=["goal"], limit=10)
core = graph.read_namespace("shared:core")
```

`add_node()` 默认按 `namespace + kind + statement` 精确幂等；需要强制重复写时传
`force=True`。

### 写边

```python
edge = graph.add_edge(
    namespace="shared:core",
    from_id=old.id,
    to_id=new.id,
    type="supersedes",
    evidence_statement="用户在 session-2 明确更正了旧事实",
)
```

边必须给出 `evidence_statement`，端点必须已存在且在同一 namespace。

### 能力注册

```python
graph.register_capability(
    agent_id="main",
    name="数据清洗",
    description="把 CSV 异常列报告成可修复清单",
    scope="shared",
    shared_with=["operator"],
    resource="./skills/csv-clean.md",
    reuse="处理表格质量问题时",
)
```

同一 `agent+name` 重复注册是更新，不会制造重复节点；`retire_capability()` 退出能力地图。

### 注入

```python
from fedgraph import InjectionAssembler

assembler = InjectionAssembler("./memory.sqlite", ttl_seconds=60)
text = assembler.pre_llm_call("main", budget_chars=5000)
```

也有函数式入口：

```python
from fedgraph import pre_llm_call
text = pre_llm_call("./memory.sqlite", "main", budget_chars=5000)
```

函数式入口在模块内复用 assembler，因此同一进程里 TTL 缓存有效。

### weaver

```python
from fedgraph import build_extraction_job, persist_candidates, accept_candidate

job = build_extraction_job(session_text, session_ref="session-001")
# 把 job 交给你的 LLM；本包不调用模型。
llm_output = call_your_llm(job)
result = persist_candidates("./memory.sqlite", job, llm_output)
accepted = accept_candidate("./memory.sqlite", result["candidate_ids"][0])
```

`persist_candidates()` 只写候选台账；`accept_candidate()` 才会经过图谱准入校验写正式节点。
默认不保存 LLM 原始输出，除非显式 `store_raw_response=True`。

### 纠错闭环

```python
from fedgraph import report_error, consume_feedback

report_error(
    "./memory.sqlite",
    node_id=fact.id,
    reason="用户说这条事实已过期",
    correct_statement="新的正确事实",
    session_ref="session-002",
)
summary = consume_feedback("./memory.sqlite")
```

`consume_feedback(dry_run=True)` 可先看计划动作，不改库。

---

## 与生产原版的差异

这是参考实现，不是 Hermes 生产版的全量复制。主要差异：

1. **节点类型收窄**：生产图有社交、设备、文档、研究论文、运行时规则等几十类；
   本包只保留题目要求的八种核心类型，避免把领域复杂性伪装成通用基础。
2. **召回简化**：生产版有 FTS、bge-m3 embedding、语义索引队列；本包只有零依赖词面召回。
3. **证据链简化**：生产版有 evidence records、formal links、proposals、历史迁移表；
   本包保留 `source` JSON、`evidence_ids`、事件台账和 supersedes 边，不复制整条形式化流水线。
4. **Context Pack 只是承载结构**：生产版有夜间 pack compiler、角色 profile、版本向量与 source-view
   完整性校验；本包只提供 `publish_context_pack()` / `current_context_pack()`，编译策略归调用方。
5. **weaver 不做提炼**：生产版后台有真实 LLM agent；本包只定义 job 契约和候选台账。
6. **反馈消费是确定性的**：生产版后端 agent 会语义复核；本包按 `correct_statement`
   机械执行更正/驳斥。接入不可信反馈源时，调用方必须先审。
7. **执行纪律是 clean-room 改写**：保留“重试上限、证据边界、能力复用、纠错闭环”的精神，
   不包含生产系统特定工具名、路径或平台规则。
8. **无生产数据**：没有复制任何真实用户事实、偏好、对话、人物、项目或秘密。

---

## 局限性（诚实版）

这些限制不是实现偷懒，而是原系统三个月生产实践留下的真实教训：

1. **生产用量不足**。这套设计在概念上领先：namespace 治理、注入预算、候选台账、纠错闭环
   都齐全；但真实使用频率不足以证明每一条复杂机制都物有所值。概念正确 ≠ 值得维护。
2. **记忆保鲜比存储贵**。sqlite 文件只有几 MB，真正昂贵的是每条记忆都在腐败：
   事实会过期、偏好会变化、能力会退役、世界会更新。保鲜机制的复杂度随节点数超线性增长。
3. **800+ 节点服务一个每周零对话用户，是反面教材。** 用不上的记忆不是资产，是负债，
   因为它会被当成事实引用。宁可少而准，不要多而旧。
4. **60 秒 TTL 意味着短暂陈旧**。刚写入的知识最迟约一分钟才进入投影；这是拿新鲜度换
   每轮成本。需要强一致时可以 `assembler.clear_cache()` 或把 `ttl_seconds=0`。
5. **词面召回会漏**。中文 bigram 对短句有效，但无法理解同义改写；没有 embedding 是本包
   零依赖取舍的直接代价。
6. **sqlite 是单写者模型**。WAL 能支撑“多读单写”的个人 agent 网络，但不是高并发服务数据库。
7. **namespace 是纪律，不是加密边界**。同机调用方只要能打开 sqlite 文件就能读全部内容；
   `risk='sensitive'` 只是默认查询过滤，不是访问控制或加密。
8. **自动纠错信任 correct_statement**。本包没有语义验证能力；恶意或错误反馈会机械污染图谱。
   生产使用前应接调用方自己的审查层。
9. **没有生命周期治理**。生产系统还有重复合并、过期归档、原始轨迹收割/蒸馏/清理；
   本包只保留核心图谱与纠错闭环。长期运行必须自行补保鲜机制，否则图谱会再次变成负债。
10. **不是向量数据库，也不是通用知识图谱平台**。它服务的是“小型个人 agent 网络的可审计记忆”
    这个窄场景；不要把它硬推给百万节点或公共多租户场景。

---

## 文件地图

```text
fedgraph/
  __init__.py     版本与公共导出
  schema.py       sqlite schema、默认 namespace、初始化
  graph.py        namespace/节点/边 CRUD、白名单校验、能力注册、Context Pack
  inject.py       pre_llm_call 注入装配、预算控制、60s TTL、fails soft
  weaver.py       extraction job 契约、候选台账、accept/reject
  feedback.py     report_error / open 队列 / consume 更正闭环
examples/
  demo.py         端到端演示（虚构数据）
```

运行验证：

```powershell
python examples/demo.py
python -m compileall fedgraph examples
```
