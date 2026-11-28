# Hermes 退役系统原始生产脚本（考古标本）

这个目录收录的是 Hermes 退役系统里最有参考价值的**原始生产脚本快照**。它们是考古标本，不是可运行代码：

- 不要在这个目录里执行它们；它们引用已退役的目录、服务、cron、模型池、图谱数据库和 Joplin 环境。
- 没有做移植、现代化或接口修复；除敏感信息替换外，尽量保留当时的真实形状，包括历史注释、事故复盘、临时修补和已经过时的设计假设。
- 行数按复制前源文件统计；脱敏只替换字符串内容，不删行，因此行数全部保持不变。
- `night-production.py` 本体未收录：6885 行且环境耦合过深。下面先摘录其开头注释中的生产总纲，作为理解其余脚本的地图。

## 总纲：`night-production.py` 的夜间生产闸门链规格（原文摘录）

> 架构（适配 hermes cron script 14400s 硬超时）：不是单个 8 小时进程，而是 **连续班次 + 15 分钟探活**——cron（`5,20,35,50 0-7 * * *`）每 15 分钟唤起本脚本，单次 driver 在自己的 3 小时预算内连续派发「工作单元」（hermes oneshot agent 会话，单元默认上限 90 分钟；能在一次 checkpoint 内跑完的不切交接）。单元间以文件为状态（课题目录 `STATUS.md` / `DECISIONS.md` + `research/_state/night-queue.json`），任何一层死掉下一个 15 分钟探活自动接续——文件就是状态。
>
> 闸门链（全部通过才派发）：
>
> 1. 外层模式 = `autonomous-research-production`（`source ∈ {response-skill, manual}`，未过期）——只有他激活；`NIGHT_PRODUCTION_FORCE=1` 可绕过（仅供监督下的试点，强制 `publish=local-only` 并打 pilot 标记）。
> 2. 时间窗 `00:00-08:00`（`NIGHT_WINDOW_IGNORE=1` 试点绕过）。
> 3. 单实例锁（PID 心跳，崩溃残留 15 分钟自动回收）。
> 4. provider 通道探测（真实端点，任何 HTTP 应答都算活着）；**失败不退让整班**，而是走退避型心跳重试（见 `_recover_channel_with_backoff`）——2026-10-25 用户拍板「出错了密集让它重新恢复，但间隔越来越长；不行就收手，等下个节点」。
>
> 恢复两层（启动失败不等下一班整点，但也绝不固定频率死磕）：
>
> - A. 退避型心跳（tick 内）：班次起不来 → 按 `1min → 3min → 5min → 7min` 越试越长，合计约 16 分钟；期间锁持续心跳、用户总开关随时能打断；到点仍不好就收手。
> - B. 15 分钟看门狗探活（`5,20,35,50 0-7 * * *`）：下一个节点，A 收手后由它接。
>
> 单元契约：stdout 最后一行 JSON
>
> ```json
> {"status":"ok|blocked|failed","project":"...","stage":"...","artifacts":[],"commits":[],"next_units":[{"project":"...","instruction":"...","estimate_min":0}],"notes":"..."}
> ```
>
> 驱动器解析后把 `next_units` 回填队列（去重、上限 20），循环到 tick 预算尽。窗口剩余 `<40` 分钟时改派收尾单元（checkpoint / commit / push / 写恢复点，不开新实验）。
>
> 所有状态在 `research/_state/` 下；日志 `research/_state/night-production.jsonl`。被闸门拦下 = 正常等待（exit 0，不惊动 cron 监控）。

这套总纲的关键词是：**文件就是状态、闸门失败不等于系统失败、可恢复事实必须先落盘、所有自动性都要有人授权边界**。

## 脱敏说明

执行的替换：

- Windows `D:` 绝对路径 → `<DATA_ROOT>`；实现时按真实路径 token 边界匹配，保留后面的命令参数，避免把 `python <path> --flag` 这类考古信息一起吃掉的。
- Linux `/opt/hermes...` → `<OPT_PATH>`
- 手机号 → `<PHONE>`
- IP 地址 → `<IP>`，但保留 `127.0.0.1`
- 疑似密钥 / token / key → `<REDACTED>`
- QQ 邮箱 → `<EMAIL>`；上下文明确的 6–11 位数字 ID → `<NUMERIC_ID>`

本批文件里没有命中手机号、非 loopback IP、疑似密钥、QQ 邮箱或上下文数字 ID。两个看似长数字但不是身份信息的例子被保留：`20261023`（事故文档日期编号）和 `524288`（raw 输出字节上限）。这符合“不要破坏代码逻辑结构”的要求。

下表计数列顺序为：`win/opt/phone/ip/secret/email/num`，最后一列是总替换数。

| 文件 | 行数 | 替换计数（win/opt/phone/ip/secret/email/num） | 总数 |
|---|---:|---:|---:|
| `research-handoff-gate.py` | 279 | 0/0/0/0/0/0/0 | 0 |
| `research-workflow.py` | 1027 | 0/0/0/0/0/0/0 | 0 |
| `topic-proposal.py` | 1472 | 7/0/0/0/0/0/0 | 7 |
| `research-topic-famine.py` | 437 | 0/0/0/0/0/0/0 | 0 |
| `night-parallel.py` | 809 | 0/0/0/0/0/0/0 | 0 |
| `joplin-approval-sync.py` | 482 | 1/0/0/0/0/0/0 | 1 |
| `explore-nightly.py` | 1529 | 16/0/0/0/0/0/0 | 16 |
| `trajectory-harvest.py` | 14 | 0/0/0/0/0/0/0 | 0 |
| `trajectory-distill.py` | 15 | 0/0/0/0/0/0/0 | 0 |
| `trajectory-prune.py` | 14 | 0/0/0/0/0/0/0 | 0 |
| `trajectory-cycle.py` | 917 | 0/0/0/0/0/0/0 | 0 |
| `trajectory_capture.py` | 135 | 1/0/0/0/0/0/0 | 1 |
| `outer-mode.py` | 275 | 1/0/0/0/0/0/0 | 1 |
| `night-preflight.py` | 417 | 0/0/0/0/0/0/0 | 0 |
| `file-events.py` | 490 | 1/0/0/0/0/0/0 | 1 |
| `graph-governance.py` | 173 | 0/0/0/0/0/0/0 | 0 |
| `quality-gate.py` | 306 | 0/0/0/0/0/0/0 | 0 |
| `research-topic-admission.py` | 402 | 0/0/0/0/0/0/0 | 0 |
| `model_routing.py` | 630 | 0/0/0/0/0/0/0 | 0 |
| `task-checkpoint.py` | 239 | 1/0/0/0/0/0/0 | 1 |

合计 28 处替换，全部是 Windows 绝对路径。

## 第一梯队：生产主线必读

### `research-handoff-gate.py`（279 行）

交接门控。节点写完 handoff 草稿后，本脚本按统一契约检查字段、拒绝空占位、可选地只补空字段，再原子发布到正式 `notes/handoff/`，记 JSONL 台账，并通过 `unit.ready` 文件事件触发下一轮。设计亮点是“门控即续派”：格式错误在节点还在场时立刻退回，不让缺字段跨 agent 漂流；`artifacts` 必须真实存在，防止口头产物；通过后才发事件，交接质量与调度触发被绑成一个原子语义。

### `research-workflow.py`（1027 行）

轻量 workflow 引擎，也是研究阶段、结果、反馈的唯一文件层状态。它把 `workflow.json` 当作事实源：模板实例化、依赖解锁、角色/推理档位解析、结果契约校验、幂等回执、后续阶段派生、父阶段闭合、空壳阶段收敛、`needs_user` 死锁修复都在这里。最值得读的是大量由真实夜班事故反向写进代码的机械规则：自由文本状态归一化、科学结果必须有 metrics/verdict/reproduction/真实文件、redesign 与阶段数硬上限、wake=user 不再做粘性封锁。它不是通用 DAG 框架，而是一套“防 agent 自欺”的科研生产状态机。

### `topic-proposal.py`（1472 行）

定时选题官。前半是巨大的选题协议提示词，后半是把协议落到机械闸的生产代码：本地信号快照没变化就跳过，课题/审批积压触发背压，候选必须通过创新、价值、问题形态、quality-gate、近邻全文 PDF 等一道道客观检查；候选先写 pending 再 ingest，崩溃后下一轮先补账。模型调用链也很有参考价值：GPT 推理路线优先但总预算分段，失败模型排除、退避、超时整树杀、fallback 到非 GPT 证据路由，且每次模型原文覆盖落盘供重放。它体现了 Hermes 后期的一个重要原则：判断可以交给强模型，但放行必须由可审计的机械证据门决定。

### `research-topic-famine.py`（437 行）

题荒自愈脚本，完全无 LLM。它先直接测量组合供给（未停课题 ready 阶段的估时和活跃课题数），再做两层恢复：T1 取上一轮选题官原始响应，把只因缺 PDF 被拒的候选自动补齐全文证据并重放入库；T2 从已收口课题的 `NEGATIVE-CORNER.md` / `RETRO.md` 抽“替代方向”，写成题引而不是伪造候选。最有特色的是中文公共子串覆盖率死线闸：用实测阈值防止把已经判死的同一问题重新立项。它是“系统发现自己没题可做时，不靠聊天式补救，而用已有失败资产机械回血”的样本。

### `night-parallel.py`（809 行）

夜间资源 broker：主车道继续跑 GPU/主任务，另开一个有界 CPU 准备车道。它按阶段 kind 和资源声明区分 CPU/GPU，排除终态项目、暂停项目、blocked 次数过高的阶段；用短锁、marker 锁、项目 claim、PID ledger 防止主/并行 lane 重复派同一课题。worker 的结果不直接算完结，而是发布 `unit.receipt` 文件事件，等主驱动消费后才清槽；另维护 `scheduler-board.json` 投影给外部观察。Windows 细节也很珍贵：`CREATE_BREAKAWAY_FROM_JOB` 被拒时回退到 `CREATE_NEW_PROCESS_GROUP | CREATE_NO_WINDOW`，这是生产环境真实踩出来的兼容层。

### `joplin-approval-sync.py`（482 行）

手机审批的零模型旁路同步。它拉取 Joplin 手机端勾选、按提案家族分流、发布待审批 Markdown、清理已决定笔记，并在研究候选获批后尝试唤醒夜班。亮点全在“旁路系统的失败纪律”：子进程显式 `stdin=DEVNULL` 避免 Node readline 继承坏 fd；`joplin sync` 返回 0 还不够，输出里的认证错误/Last error 也算失败；EBADF、SQLite busy、同步进行中按瞬时竞态短退避重试；每条 proposal 有稳定 id，内容 hash 未变就跳过重复投递。后半还记录了 Joplin 研究链路被用户叫停后的 env 退役闸，是“老通道不能一把全停，因为还有杂事审批”的现实折中。

### `explore-nightly.py`（1529 行）

夜间自主探索主脚本。它按 main/social/docs/operator/research 不同 profile 生成不同探索 prompt，加载 secrets 后 spawn oneshot，并把“搜什么”从硬编码改成选题管线生成的 retrieval plan。工程设计上，它把一次夜探拆成探索、入库/水位、continuation、简报四个显式阶段：research 首发可走 bounded 免费池，失败后排模型并落 paid 证据路由；事件门只在源状态变化后放行，但有 outbox 欠账时不得 skip；探索结果先落 durable outbox，确认后才推水位；简报失败写持久 retry，下一轮即使事件门 skip 也先补投。整个文件是“无人值守 agent 生产链怎样避免静默丢产物”的密集案例库。

## 轨迹 / 记忆生命周期

### `trajectory-harvest.py`（14 行）

harvest 阶段的 cron 薄封装。它存在的原因很实际：cron script 字段不能携带参数，所以用 14 行 wrapper 调 `trajectory-cycle.py --stage harvest`。真正设计不在 wrapper 本身，而在它体现的运行约束：调度系统只认脚本路径时，把参数化阶段入口拆成稳定小脚本，比复制三份实现更可维护。

### `trajectory-distill.py`（15 行）

distill 阶段的 cron 薄封装，调 `trajectory-cycle.py --stage distill`。注释明确说明 distill 只做一个 bounded free-pool pass，把失败模式、画像、需求写进 `private:agent`，并拥有自己的 cursor。它是读取共享 index 的消费者，不碰原始轨迹，也不拥有 harvest 水位。

### `trajectory-prune.py`（14 行）

prune 阶段的 cron 薄封装，调 `trajectory-cycle.py --stage prune`。它代表生命周期末端：原始轨迹只是消耗品，超过保留期按 mtime 删除；压缩后的 index 才是耐久记录。wrapper 本身不持状态。

### `trajectory-cycle.py`（917 行）

三个薄封装背后的真正实现：harvest → distill → prune 的解耦生命周期。harvest 零模型解析 ShareGPT JSONL，把工具序列、失败、模型、完成状态压成 append-only index，并机械抽取 failure/automation/observation candidates；distill 只用一次 bounded 免费模型从紧凑事实中提炼三类信号，写图谱时由脚本确定性落库且 statement 级去重；prune 不持状态，只按保留期删除 raw trajectories 并压缩旧 index。核心设计是三个阶段只共享 append-only index，各自有独立 watermark/cursor/无状态，任何一环失败都不会污染另一环；重跑安全、幂等、失败对 cron 噪声纪律 fail-open。

### `trajectory_capture.py`（135 行）

轨迹采集的上游开关。它不改 Hermes 核心，而是在 oneshot 入口运行时安装两件小事：给每次后台运行生成 `HERMES_RUN_ID` 和 per-profile/per-run JSONL 路径；monkeypatch session persistence 的 trajectory writer，并强制 `AIAgent(save_trajectories=True)`。工具返回里可能回显密钥，因此落盘前做 best-effort token/key-value scrub。最重要契约是 fail-open：采集永远不能弄坏生产 run，任何 patch 失败都静默退回“不采集”。

## 其他有独特设计价值的生产脚本

### `outer-mode.py`（275 行）

外层授权模式管理，对应总纲闸门链的第一门。稳定定义在 YAML，快速状态在 JSON，模式有来源、note、TTL 和历史台账；默认回落到 co-research。关键结构闸门是防自激活：夜间生产单元携带 `NIGHT_UNIT=1` 时禁止设置 `autonomous-research-production`，`script` 来源也不能激活该模式。它把“agent 可以自己干活”与“agent 不能给自己授权”拆开，是整个无人值守系统的安全根。

### `night-preflight.py`（417 行）

夜班起飞前体检。每项检查都来自真实事故：workflow 引用未注册角色、夜计划指向不可派阶段、配置文件半写坏、付费池健康模型不足、gateway/cron ticker 死掉、磁盘余量不足；后续又加供给下限、契约 lint、陈旧暂停守卫和主车道授权检查。它只在晚间检查“即将被 dispatcher 读取的明日计划”，而不是最新文件，体现对时间语义的事故级修正。结果写稳定 JSON、heartbeat 和 AGENDA 一行，失败 exit 1，适合 cron 监控。

### `file-events.py`（490 行）

最小文件事件协议。目录只有 `inbox/ processing/ processed/ deadletter/` 四态，publish 先写临时文件再 `os.replace` 原子落 inbox，claim 用原子 rename 天然互斥，重复 event_id 跨所有阶段幂等；崩溃后 `recover_processing()` 把滞留事件 attempt+1 重投，超限进 deadletter。还包含轮询 watcher、损坏文件隔离和 expectation 心跳：预期事件超时未出现就发 `help.missing_predecessor`。这是 night-production 单元回执、handoff 续派、并行 worker 收据的共同底座，证明文件系统足以承载一个朴素但可恢复的任务队列。

### `graph-governance.py`（173 行）

图谱治理脚本，设计极其保守：重复节点只归档不删除，陈旧 superseded 节点在无活边引用且超过 90 天后软 tombstone，低置信“已主动了解”占位在更丰富记录出现后 supersede。最值得注意的是矛盾降级功能被**故意关闭**——作者意识到“大一/大二”这类历史阶段不是矛盾，而是用户成长时间线，朴素关键词启发式会销毁真实历史。这个“宁可不做也不误删”的决策，是自动记忆治理里很重要的边界意识。

### `quality-gate.py`（306 行）

确定性候选质量门与学习台账。候选六维评分（重要性、新意、前沿连接、2–3 天交付、失败信息增益、非复现）每维至少 2、总分至少 21；交付窗口对字符串和结构体分别解释，避免误杀。除候选打分外，它还生成用户可读 summary sidecar、交付证据卡，并把错误类别/修正写进 `learning-ledger.jsonl`；`nightly_review` 对负结果项目机械检查 README、RETRO/FAILURE-PATTERNS、排除项、下一步或停止理由。它是“模型产出必须先过无模型合同”的典型实现。

### `research-topic-admission.py`（402 行）

fail-closed 的新颖性/适配/首里程碑准入闸，明确不使用模型判断。它要求 admission.json 里至少两条近邻且每条 `full_text_checked=true`，还要求可审计 evidence receipt：多查询多渠道 search_log、带 source/locator/observation/quote 的 evidence_ledger、前后引用追踪、claim→evidence 映射和不确定性清单。贡献类型、非增量论证、真实 benchmark/模型路径、toy-only 风险、用户兴趣证据、stop_if_not_novel、已接受首里程碑及真实文件都必须齐。筛查最多两次；合同形状错误不消耗科学筛查次数，显式 terminal decision 不被计次逻辑覆盖。这是科研选题从“模型说新”走向“证据可复核”的关键脚本。

### `model_routing.py`（630 行）

共享 provider/model 路由层。短期角色仍可读 provider registry，长期 tool-execution 角色必须在派发时查询 live catalog；paid 执行候选要求非 GPT、chat+tools、auto_ready、rotation_available、未冷却/未下架，并且优先来自用户近 7 天真实交互使用证据或付费池 leaderboard。`task_class=bounded` 允许边界清楚的定时任务先走健康免费池，判断重任务保持 open_semantic paid 证据路由；GPT 推理路线独立从中央注册表选择 default_model，不自动降档到其他昂贵型号。它把成本、质量证据、实时健康、用户授权偏好放进同一个 fail-closed 路由策略，是理解夜间生产模型选择的钥匙。

### `task-checkpoint.py`（239 行）

长任务断点登记中心，继续贯彻“文件就是状态”。`init/update/get/list/complete/cancel` 生命周期清晰；重复 init 幂等不重置，输入文件用 mtime+size 指纹对账，变化则自动 superseded，TTL 过期只标记不删除，complete 必须带真实存在的 artifact。它服务的不是某个单一任务，而是一种恢复哲学：新会话第一件事读断点，败了知道败在哪，下一步不重复已完成工作，完成不能靠口头声明。

## 推荐阅读顺序

1. 先读本 README 的“总纲”，理解夜间生产的授权、时间窗、锁、provider 恢复和单元契约。
2. 再读 `outer-mode.py` → `night-preflight.py` → `file-events.py`，看闸门、体检和事件底座。
3. 然后读 `research-workflow.py` → `research-handoff-gate.py` → `night-parallel.py`，看文件状态机怎样被派发和续接。
4. 选题链读 `explore-nightly.py` → `topic-proposal.py` → `research-topic-famine.py` → `research-topic-admission.py` → `quality-gate.py`。
5. 记忆链读 `trajectory_capture.py` → 三个薄 wrapper → `trajectory-cycle.py` → `graph-governance.py`。
6. 最后读 `model_routing.py` 和 `task-checkpoint.py`，补齐模型成本/健康路由与长任务恢复两块。
