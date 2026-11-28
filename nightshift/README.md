# nightshift — 夜班自主研究管线参考实现

`nightshift` 是从退役个人 agent 系统 **Hermes** 提炼出的“夜班自主研究管线” clean-room
参考实现：夜间由纯脚本驱动器派发工作单元给 CLI agent 工人（claude code / codex / hermes /
aider 等），工人按十字段契约写交接单，机器门控校验通过后推进 `workflow.json` 状态机。
它不是复刻原系统的全部代码，而是三个月生产实战沉淀出的架构结晶：把最容易被遗忘、
最难被审计、最容易烧钱的自主 agent 循环，压缩成一套可读、可跑、可改造的文件状态系统。

---

## 目录

- [这是什么](#这是什么)
- [架构图](#架构图)
- [快速开始](#快速开始)
- [课题目录与状态文件](#课题目录与状态文件)
- [配置](#配置)
- [设计哲学六条](#设计哲学六条)
- [与生产原版的差异](#与生产原版的差异)
- [局限性](#局限性)
- [文件地图](#文件地图)

---

## 这是什么

一句话：**让 agent 在夜间做研究，但不相信 agent 的记忆、口头汇报和自我感动；只相信落盘文件、
机器门控和可复盘台账。**

夜班循环的最小单位是“课题 + 阶段”：

1. 每个课题目录有一个 `workflow.json`，声明阶段依赖；
2. driver 每个 tick 找一个 `ready` 阶段；
3. 把阶段指令交给一个 CLI agent worker；
4. worker 必须写 `notes/handoff-staging/<stage>.md`；
5. 门控检查十字段、空字段和 artifact 存在性；
6. 门控通过才推进 `workflow.json`。

系统不追求“看起来很智能”的长时自主。它追求的是：**失败可定位、进展可续班、成本可审计、
人类早上能接管。**

---

## 架构图

```text
                    cron / Windows 任务计划程序
                    （每 N 分钟唤醒一个 tick）
                                  │
                                  ▼
┌──────────────────────────── nightshift.driver ────────────────────────────┐
│                                                                           │
│  ① 开班检查                                                               │
│     _state/control.json: paused? ended_today?                             │
│     provider_probe_url 可配置 ──► L2：通道退避重试                         │
│                                                                           │
│  ② 选单元                                                                 │
│     扫描 research_root/*/workflow.json                                    │
│     依赖满足的 pending → ready（脚本预计算事实）                            │
│     找到第一个 ready 阶段；没有则 noop 计数                                │
│        │                                                                  │
│        ▼                                                                  │
│  ③ 派工人                                                                 │
│     assemble_unit_prompt()                                                │
│        │                                                                  │
│        ▼                                                                  │
│     CLI worker: claude / codex / hermes / aider                           │
│        │        到预算不硬杀；timeout-detached 留给磁盘状态判断             │
│        ▼                                                                  │
│     notes/handoff-staging/<stage>.md                                      │
│        │                                                                  │
│        ▼                                                                  │
│  ④ L1：交接门控 gate.validate()                                           │
│     十字段齐全？非空？stage 匹配？artifacts 每个路径存在？                   │
│        │ pass                              │ fail                         │
│        ▼                                  ▼                               │
│  ⑤ 推进 workflow.json                     gate-blocked 台账，不推进         │
│     stage → done；下游 pending → ready                                    │
│                                                                           │
└───────────────────────────────────────────────────────────────────────────┘
                                  │
                                  ▼
                  文件台账：_state/night-production.jsonl
                  文件事件：_state/file-events/（独立 gate CLI 路径）
                                  │
                                  ▼
                     L3：白天复盘（不在本包内自动运行）
                     人或另一个 agent 读台账、看负结果、调优先级、
                     解除 blocked、修 prompt、决定要不要重试。
```

三层看护的位置：

- **L1 交接门控**：单元边界的结构校验。它不知道研究对不对，但知道交接是不是完整、
  artifact 是不是幻影。
- **L2 退避重试**：provider 抖动不等同于整班失败；短暂失败用退避吸收，工人超时也不硬杀。
  参考实现保留了探活退避和 timeout-detached 纪律，更复杂的重试编排留给外层。
- **L3 复盘**：白天看台账和交接，做语义判断。机器门控挡结构问题，复盘挡方向错误。

> 实现细节提醒：`python -m nightshift.gate` 独立路径在通过后会复制交接单到
> `notes/handoff/` 并发出 `unit.ready` 文件事件；但 `driver.py` 当前主循环只调用
> `gate.validate()`，通过后直接推进 workflow，没有执行复制正式位和发事件两步。
> 这是 clean-room 骨架留下的接缝，见[局限性](#局限性)。

---

## 快速开始

### 1. 环境

- Python **3.10+**（源码使用了 `str | None` 这类类型语法）；
- 纯标准库，**不需要 pip 安装任何依赖**；
- `pyyaml` 可选：装了它，`driver.load_config()` 会走真正的 YAML 解析；
  没装也能跑内置的轻量解析器。

可选安装：

```powershell
python -m pip install pyyaml
```

内置解析器有意保持简单：支持扁平 `key: value` 和一层嵌套，**不剥离行内注释**。
所以示例配置里的注释全部独立成行；自己改配置时也建议这样做。

### 2. 复制配置

在包根目录：

```powershell
Set-Location D:\hermes-archive\nightshift
Copy-Item .\config.example.yaml .\my-nightshift.yaml
```

默认 `research_root: ./research` 指向“启动 python 时的当前目录”下的 `research`。
如果你从包根启动，就是：

```text
D:\hermes-archive\nightshift\research
```

正式使用时建议把 `my-nightshift.yaml` 里的 `research_root` 改成明确的绝对路径，
避免相对路径随 cwd 漂移。

### 3. 搭一个课题

```powershell
New-Item -ItemType Directory -Force .\research\mini-hello | Out-Null
Copy-Item .\examples\workflow.example.json .\research\mini-hello\workflow.json -Force
```

示例状态机是：

```text
scout(done) → design(ready) → execute(pending) → verify(pending) → write(blocked)
```

第一个 tick 会派 `design`。

### 4. 单 tick 试跑

```powershell
python -m nightshift.driver --config .\my-nightshift.yaml --once
```

`--once` 最多执行一个工作单元。真正跑通还需要：

- 配置里的 `worker_runtime` 对应 CLI 已安装并在 `PATH`；
- CLI 已登录/授权，能以非交互方式运行；
- worker 能按提示写交接单。

更细的目录搭建、相对路径解释和无 CLI plumbing 演练见：
[`examples/README-mini.md`](examples/README-mini.md)。

---

## 课题目录与状态文件

典型布局：

```text
research_root/
├─ _state/
│  ├─ night-production.jsonl     # driver 台账：dispatch/worker-done/gate/advance/noop
│  ├─ noop-count.json            # 连续空转计数
│  ├─ control.json               # 可选人工总控：paused / ended_today
│  ├─ handoff-gate.jsonl         # 独立 gate CLI 台账
│  └─ file-events/               # 独立 gate CLI 发出的文件事件
│
└─ mini-hello/
   ├─ workflow.json              # 阶段依赖状态机
   ├─ notes/
   │  ├─ handoff-staging/        # worker 写草稿的位置
   │  └─ handoff/                # 独立 gate 通过后的正式位置
   ├─ data/
   ├─ results/
   └─ logs/
```

`workflow.json` 最小形状：

```json
{
  "stages": {
    "scout": {"status": "done", "deps": []},
    "design": {"status": "ready", "deps": ["scout"]},
    "execute": {"status": "pending", "deps": ["design"]}
  }
}
```

状态词：

```text
pending / ready / running / done / failed / blocked
```

参考实现里有一个必须记住的语义差异：

- `pending` 会在依赖全部 `done` 后自动变 `ready`；
- `blocked` **不会**自动解除；它适合表示人工冻结、外部审批或等待白天决策。

人工总控 `_state/control.json` 示例：

```json
{"paused": true}
```

或：

```json
{"ended_today": true}
```

driver 开班读到这两个标志会直接跳过本班。

---

## 配置

`driver.py` 实际读取 7 个键。完整注释版见 [`config.example.yaml`](config.example.yaml)。

| 键 | 默认值 | 含义 |
|---|---:|---|
| `research_root` | 无，必填 | 课题根目录；扫描其一级子目录中的 `workflow.json` |
| `unit_budget_sec` | `5400` | 单个工作单元 wall-clock 预算，默认 90 分钟 |
| `shift_budget_sec` | `10800` | 一个夜班总预算，默认 3 小时 |
| `worker_runtime` | `claude` | 工人运行时：`claude` / `codex` / `hermes` / `aider` |
| `worker_profile` | 空；hermes 空值落 `main` | worker profile；当前内置模板只有 hermes 使用 |
| `provider_probe_url` | 空，不探测 | 开班前 HTTP 探活；任何 HTTP 应答都算通道通 |
| `noop_breaker` | `3` | 连续空转达到 N 次后本班收工 |

内置命令模板在 `nightshift/workers.py` 的 `make_worker_cmd()`。要接自研 runtime，
可以直接改模板，或把 `workers.py` 当作适配层参考。

---

## 设计哲学六条

### 1. 文件即状态

凡是不能落盘的状态都不是状态。单元之间不靠对话记忆，只靠三类文件交接：

- 交接单：内容；
- 文件事件：信号；
- `workflow.json`：依赖关系。

进程死了，状态还在；机器重启了，台账还在；换了一个 worker，上下文还能读回来。

### 2. 信号门

下游不应该因为“上游进程好像结束了”就开始，而应该因为看到了明确信号才开始。
文件事件的意义是把“发生了某件事”变成可审计事实：谁、哪个课题、哪个阶段、什么时间。

这也避免多 agent 系统退化成互相传话：没有落盘信号，就当作没发生。

### 3. 交接门控

交接点必须有机器校验的闸门。门控至少回答：

- 十个字段齐不齐；
- 空白字段有没有显式写“无”；
- 阶段 id 是否匹配；
- artifact 路径是否真实存在。

没有门控的 multi-agent 是传话游戏；有门控，才可能形成可验收流水线。

### 4. 空转熔断

没有 ready 单元时，不应该为了制造“在工作”的幻觉而硬派统筹、硬聊、硬烧模型。
参考实现连续 noop 达到阈值就收工。

空转不是免费等待；它会把预算、注意力和日志信噪比一起烧掉。

### 5. 不硬杀工人

工人写到一半被杀，往往比慢更糟：交接单残缺、文件半写、门控必退、整班白烧。
所以参考实现到预算不 `kill()`，而是标记 `timeout-detached`，让后续判断磁盘上的真实状态。

这不是纵容超时，而是把“进程控制”与“成果验收”分开。

### 6. 脚本预计算事实，不预计算结论

脚本适合计算确定性事实：

- 依赖是否全部 done；
- artifact 是否存在；
- 字段是否为空；
- noop 计数是否超阈值。

脚本不应该替模型或人下研究结论：

- 哪个假设更有前途；
- 失败是噪声还是路线错误；
- 是否值得重试。

事实交给脚本，判断交给 worker 和白天复盘。越界混合两者，是自主系统最难维护的根源之一。

---

## 与生产原版的差异

必须诚实说明：**这不是 Hermes 生产版的完整迁移，也不是 drop-in replacement。**

生产版 `night-production.py` 约 6885 行，其中大约 90% 是在特定机器、特定账号、
特定 provider、特定 CLI 行为上长出来的防御补丁：登录态漂移、进程僵尸、路径异常、
网络抖动、CLI 输出格式变化、手工接管痕迹、各种“只有那台机器会遇到”的边缘情况。
这些补丁对原作者的生产环境有价值，但对迁移者主要是噪音。

本包做的是 clean-room 参考实现，保留架构骨架：

- tick 驱动器；
- workflow.json 阶段依赖；
- 文件即状态；
- CLI worker 适配层；
- 十字段交接契约；
- artifact 存在性门控；
- noop 熔断；
- provider 探活与退避思想；
- 超时不硬杀工人的纪律。

有意省略或留给使用者的部分：

- 生产环境的看板/队列层；
- 更复杂的优先级与统筹策略；
- 自动复盘、自动修 prompt、自动解除 blocked；
- 针对具体 CLI/provider 的补丁；
- 凭据管理、权限隔离和多机调度；
- 事件消费守护进程；
- 完整监控、报警和成本核算。

另外两个常被误以为“已经自动接上”的点：

- `prompts/worker-base.md` 和 `prompts/handoff-contract.md` 是参考模板；
  `driver.assemble_unit_prompt()` 目前只注入精简版交接要求，不会自动读取这两个 markdown。
- `assemble_unit_prompt()` 支持 `info_needs` 参数，但当前 `run_unit()` 传的是空列表；
  累计信息需求的收集与回注还没有接线。

---

## 局限性

这些短板不藏在脚注里，直接写清：

1. **单元构造失败会退化为空转。** 如果 workflow 写错、课题缺文件、依赖关系永远不满足，
   或外层单元构造逻辑失败，driver 往往只能看到“没有 ready 单元”，于是表现为 noop；
   连续几次后熔断。它不会自动告诉你“这是构造错误”还是“真的没活”，排障要读
   `workflow.json` 和 `_state/night-production.jsonl`。

2. **推进靠 cron / 任务计划程序，不靠事件驱动。** 包里有文件事件原语，但没有随包提供
   常驻 watcher。driver 只在被调度器唤醒时扫描状态；事件写入了也不会即时触发下一轮。

3. **driver 主循环没有执行完整 gate CLI 副作用。** 独立 `python -m nightshift.gate`
   通过后会复制正式交接并发 `unit.ready`；driver 内联调用的是 `gate.validate()`，
   只做校验，随后推进 workflow。需要完整事件流的部署应补一层编排或改造 driver。

4. **交接草稿没有新鲜度/作者令牌校验。** 如果上一班留下了同名 `notes/handoff-staging/<stage>.md`，
   而当前 worker 没有覆盖它，门控可能把旧草稿当成本班成果。生产使用时应加时间戳、
   unit id 或清理策略。

5. **worker 退出码不是验收标准。** driver 会记录 `worker-done`，但最终看的是磁盘交接单。
   这允许“非零退出但留下有效负结果”的工人通过，也意味着“退出码 0 但没写交接”不会推进。
   这是有意的取舍，同时要求门控和复盘更严格。

6. **`blocked` 不会自动解除。** 它适合人工冻结；如果把普通依赖等待也写成 `blocked`，
   管线会永久停住。普通等待应写 `pending`。

7. **内置 worker 模板很薄。** 只覆盖 claude/codex/hermes/aider 的常见非交互用法；
   参数、权限、沙箱和登录态都需要按本机环境校准。

8. **没有沙箱。** CLI worker 拿到的权限取决于你启动它的系统用户和 CLI 自身权限。
   别把夜班跑在含高权限凭据、不可牺牲数据的目录里。

---

## 文件地图

| 路径 | 作用 |
|---|---|
| [`nightshift/state.py`](nightshift/state.py) | 原子写 JSON、JSONL 台账、文件事件、水位线 |
| [`nightshift/workflow.py`](nightshift/workflow.py) | `workflow.json` 读取、依赖 promote、ready 选择、状态推进 |
| [`nightshift/workers.py`](nightshift/workers.py) | CLI worker 适配、超时 detach、provider 探活退避 |
| [`nightshift/gate.py`](nightshift/gate.py) | 十字段交接解析与门控；独立 CLI 可复制正式位、发事件 |
| [`nightshift/driver.py`](nightshift/driver.py) | 夜班 tick 主循环：开班检查、选单元、派工人、门控、推进 |
| [`config.example.yaml`](config.example.yaml) | 7 个配置键的完整注释示例 |
| [`prompts/handoff-contract.md`](prompts/handoff-contract.md) | 交接单十字段契约：填什么、为什么、常见错误 |
| [`prompts/worker-base.md`](prompts/worker-base.md) | 工人基础人设模板：文件即状态、预算纪律、负结果 |
| [`examples/workflow.example.json`](examples/workflow.example.json) | scout→design→execute→verify→write 示例状态机 |
| [`examples/README-mini.md`](examples/README-mini.md) | 手工搭最小课题并 `--once` 试跑 |

---

## 最后一条使用建议

先把它当**参考实现**读，再把它当**脚手架**改。不要试图原样复制 Hermes 的生产复杂度；
那些复杂度属于一套已经退役的系统。真正值得带走的是：

> 状态落盘、交接有门、失败诚实、没活就睡。
