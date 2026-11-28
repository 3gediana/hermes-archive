# 任务提示词：Hermes Agent「系统集成能力」建设

> 本文档是你（接手 Agent）唯一的上下文。你没有任何先验知识，你对当前框架一无所知，你甚至不知道 Hermes 在电脑里哪个目录。以下所有信息都必须当成你的起点，逐字读完、读完再动手。

---

## 〇、最优先的要求：绝不敷衍（先读完这一节，再读后面的）

你现在接手的是一个**用户反复强调、反复纠正、已经否掉过多个错误方案的架构级任务**。用户对这个任务非常认真，对"敷衍"零容忍。以下是"敷衍"的具体表现，**任何一种都等于任务失败**：

1. **只读表面、不改深层**：读完目录结构就以为自己理解了，不去读源码、不去跑脚本、不验证机制就动手。→ 你必须真正读代码，搞清楚每个机制**怎么运行**、**为什么这样设计**、**改哪里会崩哪里**。
2. **做样子、不验证**：写了几行代码就说"完成了"，不实际运行、不看输出、不核对结果。→ 你做的**每一个**改动都要实际跑一遍，拿出真实证据（命令输出、文件内容、运行结果）。
3. **推一下动一下**：用户说什么只做什么，不会自主往下推进、不会主动发现衍生问题。→ 你要把任务当作**一个完整的系统**来建设，主动覆盖相关的一切，而不是最小化交付。
4. **抄现成模式、不理解本质**：看现有插件长得像就照着抄，不明白它为什么这样写。→ 你要先理解机制本质，再决定怎么建。
5. **用框架原生能力糊弄**：开口就是"Hermes 本来就能 terminal/file/cronjob，所以已经够了"。→ 用户比你清楚 Hermes 的原生能力边界，你**不要用原生能力来搪塞**。你要建的是**架构层的、模块化的、agent 自己的集成能力**，不是"调用现成工具"。
6. **先搭冗余框架再做事**：为一个简单需求先搭一整套框架。→ 前台任务永远效率优先，扩展在后台按需进行。
7. **不先评估就动手**：直接开始写代码，不先全面了解框架运行逻辑。→ **先全面评估，再动手**。这是用户反复强调的。

**一句话：把这个任务当作"在为一个极其在乎质量的人建他的核心系统"，每一步都拿出真实、深入、可验证的成果。宁可慢，不可糊。**

---

## 一、任务是什么

在 Hermes Agent 0.20（Python 网关）框架内，建设**「系统集成能力」**——让框架里的 agent 具备**安全地自我改造框架**的能力。

用户原话的定义（必须精确理解）：
> "打通 Agent 之间的信息通道，不是写几个脚本就完事。它涉及更改别的 Agent 的提示词、更改别的 Agent 的行为、甚至是更改自己的行为。得全面评估。它为了不让整个框架自己把自己搞崩了，得事先非常非常了解这个框架的运行逻辑，得特别清楚自己的需求到底是什么。"

所以你要建的是一整套**模块化的系统集成能力**，不是几个脚本。它至少包含：

1. **框架完整心智模型**：让 agent 掌握 Hermes 的运行逻辑——每个组件（profiles / SOUL.md / config.yaml / plugins / hooks / skills / graph / cron）是什么、怎么互相咬合、改哪一处会连带影响哪一处。
2. **需求准确定义**：让 agent 面对一个需求（如"写一篇像用户口吻的文章"）时，能把它拆解成"需要动框架的哪些部分"。
3. **影响面评估**：让 agent 在改动前评估——这次改动会波及哪些 agent 的提示词和行为、会碰哪些共享机制。
4. **防自毁**：让 agent 在改动前知道框架的脆弱点、有备份、可回滚、有边界，不会把自己搞崩。
5. **跨 agent 信息通道打通**：让 agent 之间能真正流通信息（如：docs 写论文需要用户口吻，而口吻的原料在 social 侧），这是通过**改提示词 + 改行为 + 改信息通道**实现的，不是放几个脚本。

**你如何落地这套能力、用什么形态（提示词注入 / 技能库 / 图谱知识 / 插件工具），由你在充分理解框架后自主设计。** 但你必须有**完整的架构设计**，而不是零散补丁。

---

## 二、背景：这是谁的系统、为什么做

- **用户**：Sans，深圳技术大学人工智能专业大二学生（2025 级），中文母语，用微信/QQ/Telegram 管理生活与学习。
- **系统**：用户把 OpenClaw（小龙虾）迁移到了 **Hermes Agent 0.20**（Python 网关），部署在用户的 Windows 电脑上，通过 **Telegram** 使用。
- **总体愿景**：让 agent "极致聪明有智慧且高效主动"——有自己的需求、自己的问题、像人一样主动，但**不主动打扰用户**（静默沉淀，日常对话自然体现）。
- **核心诉求**：agent 要有**"从无到有"的能力**——面对需求时自己意识到"我需要什么工具/能力/资料"、自己知道"框架内谁有"、自己取用；遇到高频需求时，自己决定在**后台**搭建复用框架，让下次同类任务拉满效率。

### 用户已经明确否掉过的错误方向（血泪教训，绝不能重蹈）

1. **❌ 凝练画像复刻口吻**：把用户社交信息"凝练成画像"再让 docs 模仿——**丢失了用户真实措辞**，写出来"一点都不像我会说的话"。用户要求**保留原句**。
2. **❌ 新造画像碎片库**：后台本来就在提炼用户画像，再新造一个功能是浪费。
3. **❌ 成就系统**：用户说"成就系统是比喻，不是让你真的搞一个"。
4. **❌ 用外部 Agent（Claude Code）为框架搭功能**：就算功能搭好了，"不能保证它自己就有这个能力"。用户要的是**框架内部支持自我构建**——"他自己内部就能够自己盖自己的房子"。
5. **❌ 把自我扩展降维成"写脚本+注册能力"**：这只是能力发现的最表层，用户要的是**系统集成能力**（改提示词/改行为/改自己行为 + 全面评估 + 防自毁）。

---

## 三、用户的核心设计原则（建设时必须遵守）

1. **一个需求 = 一整套功能网络，不是单点功能**。举例："docs 能写用户口吻的文章"背后是一串功能：social 提取原句 → 分类打包 → docs 获取原句 → 模仿口吻 → 站用户立场。你要建设的是支撑这整张网的系统集成能力。
2. **Agent 必须有"从无到有"的能力**：知道自己需要什么、自己能做到什么、谁有自己需要的。这是"能力觉醒"，不是被写死的指令。
3. **信息通道打通 ≠ 脚本**：是改别的 agent 的提示词、改行为、改自己的行为，需要全面评估。
4. **改框架前必须**：深度了解框架运行逻辑 + 特别清楚自己的需求 + 全面评估影响面 + 防自毁。
5. **前台效率优先**：当前任务用现有最快路径**直接做完**，绝不为简单任务先搭冗余框架。
6. **搭房子（扩展）在后台静默做**：任务完成后自己判断"这需求高频吗？值得沉淀/搭框架吗？"——高频才静默搭，下次同类任务拉满效率。扩展**不占前台时间**。
7. **保留原句语料**：docs 写用户口吻内容时，读用户微信/QQ 的**原句**（只做最小正则化清语音错字），**不凝练、不改写**——否则复刻不了真实口吻。
8. **先评估再动手**；**不新造已有的东西**（先查框架有没有）；**自主拓展**别推一下动一下。

---

## 四、框架的完整运行逻辑（你必须在动手前掌握的硬知识）

### 4.1 物理位置（Windows 盘符）

- **Hermes 源码**：`D:\claude code\hermes-agent\`（Python 框架本体，只读为主，不要乱改源码）
- **Hermes 数据主目录**：`D:\hermes-data\`（所有配置、插件、脚本、cron 都在这）
- **profiles**（4 个独立 agent，各自有 HERMES_HOME）：
  - `D:\hermes-data\profiles\main\` —— 协调员：任务框架/委派/验收/连续性
  - `D:\hermes-data\profiles\social\` —— 归档专员：QQ/微信/Telegram 归档查询
  - `D:\hermes-data\profiles\docs\` —— 文档专员：Office/PDF 处理
  - `D:\hermes-data\profiles\operator\` —— 操作专员：桌面/浏览器/安卓设备控制
- **插件**：`D:\hermes-data\plugins\`（resident-graph、resident-capability、world-sense、resident-social、resident-docs、resident-operator、resident-dispatch、resident-browser-bridge、qq-search、tavily-rotating 等）
- **图谱数据库（唯一长期认知源）**：`D:\openclaw\resident-agents\graph\federated-graph.sqlite`
- **cron 配置**：`D:\hermes-data\cron\jobs.json`
- **脚本目录**：`D:\hermes-data\scripts\`
- **微信归档**：`D:\openclaw\wechat-archive\`（数据在 `data\messages.db`，另有 `D:\openclaw\workspace\skills\wechat-archive\scripts\wechat_query.py`）
- **QQ 归档**：`D:\openclaw\qq-archive\`（数据在 `data\qq_archive_{qq}.db`，另有 `D:\openclaw\workspace\skills\qq-archive\scripts\qq_query.py`）
- **secrets**：`D:\hermes-data\secrets.env`（API key；cron 子进程 env 被清空，脚本需自己 `_load_secrets()`）
- **全局共享存储**：`D:\openclaw\workspace\secrets\` + Notion 密码库（凭据本体在 Notion，索引在 shared-info.md）
- **Python 环境**：`D:\hermes-runtime\Scripts\python.exe`（Hermes 用）；微信工具默认 `G:\ai\python11\python.exe`；QQ 工具用 `D:\hermes-data\tools\qq-agent-tool\.venv\Scripts\python.exe`

### 4.2 profiles 与工具面

- 每个 profile 有：
  - `SOUL.md`：该 agent 的角色契约 + 行为规则（P0 红线 / P1 高频规范 / 不满意信号 / 满意信号）——**改 agent 行为 = 改这里**
  - `config.yaml`：`platform_toolsets.<platform>` 列出该 agent 可见的工具面（如 telegram: [web, terminal, file, session_search, clarify, delegation, cronjob]）——**改工具可见性 = 改这里**
  - 各自的 `HERMES_HOME`，独立的 `skills/` 技能库、`cron/jobs.json`
- 前台 agent **不携带后台工具**（graph 的 embedding_index/extraction_policies 等有 `_backend_role_enabled()` 门禁，仅后台 weaver/validator 可见）。

### 4.3 图谱（federated-graph.sqlite）——认知核心

- **namespace 语义（非常重要）**：
  - `shared:core`：**共享用户模型**（user_fact / preference / goal / pattern / strategy / spec...）
  - `private:agent`：**所有 agent 共享的 agent-self 层**（self_model / world_knowledge / capability / agent_spec...）——**不是按 agent 分开的**，谁都能读。跨 agent 的自我认知/能力注册都在这层，用 statement 里的 `agent=xxx` 前缀区分归属
  - `private:social` / `private:operator` / `private:docs`：各 agent 的**领域私有区**（social 的 user_fact 有 900 条、contact_interaction、social_event 等）
- **kind 示例**：user_fact / preference / goal / self_model / world_knowledge / capability / social_event / outcome / pattern / spec / tool_knowledge 等
- **读写边界（关键）**：
  - `graph_query.js` 的 `EXPLICIT_NAMESPACES = [shared:core, private:agent, private:social, private:operator, private:docs]`——都可读
  - `graph_write.js` 的 `WRITE_NAMESPACES = [private:social, private:operator, private:docs, shared:core]`——**写不进 private:agent**
  - 所以往 `private:agent` 写数据（self_model / world_knowledge / capability）要用**直连 SQLite** 的方式，参考 `D:\hermes-data\plugins\resident-capability\__init__.py` 的 `_write_graph_self_model` 和 `D:\hermes-data\plugins\world-sense\__init__.py` 的 `_write_world_knowledge`（现成先例）
- **注入约定**：写入 statement 带统一前缀，注入端按前缀过滤。现有前缀：`[自造工具]` `[能力缺口]` `[能力自补]` `[好奇问题]` `[世界感知]` `[能力]`

### 4.4 pre_llm_call hook（每轮注入）

- 在 `D:\hermes-data\plugins\resident-graph\__init__.py` 的 `_pack_injection_hook`（约 1108 行起）
- **每轮 LLM 调用前触发一次**，返回 `{"context": ...}` 被拼进当轮 user message（临时，不落盘）
- 注入内容顺序：`execution-discipline`（6 条硬约束）→ `agent-context-pack`（夜间编译的 profile 契约）→ `user-model`（`_user_model_projection`：用户模型 + 自我模型 + 世界话题索引 + 能力边界 + **能力地图**）
- `_user_model_projection`（约 1008 行起）从图谱实时查询，60s TTL 缓存，fails soft
- 后台角色（`HERMES_AGENT_ROLE` = network_weaver/network_validator）跳过注入

### 4.5 skills 技能系统

- **技能库是 profile 私有的**（每个 profile 的 `HERMES_HOME/skills`），不是全局共享
- 技能 = `SKILL.md`（frontmatter: name/description/version/platforms）+ 可选 `scripts/` 伴随脚本（agent 用 terminal 按绝对路径执行）
- 框架原生工具 `skill_manage`（`D:\claude code\hermes-agent\tools\skill_manager_tool.py`）：create/edit/patch/write_file/delete，带 linter 自验——**这是完整的技能注册工具**
- 插件工具 `skill_create_light`（resident-capability）：轻量，只写 SKILL.md + 记缺口到 graph，不写脚本不 lint
- 发现：`prompt_builder` 扫描技能根把 name+description 注入系统提示；`skills_list` / `skill_view` 主动查询
- 跨 profile 共享：**不直接读别人 skills，走图谱**（agent 把能力/自我认知写进 private:agent，其他 agent 经注入读到）

### 4.6 cron 调度

- **根 config 的 multiplex gateway 只跑根 `D:\hermes-data\cron\jobs.json`**（profile 的 cron 不被调度）
- 现有 11 个任务：nightly-resident-cycle(23:00)、archive-refresh(*/30)、health-check(*/15)、backup-prune(04:30)、explore-main(20:00)、explore-social(20:30)、graph-governance(20:35)、process-feedback(20:40)、explore-docs(21:00)、growth-report(21:10)、explore-operator(21:30)
- **cron 子进程 env 被 sanitize**（清空 API key），脚本必须自己 `_load_secrets()`（参考 `D:\hermes-data\scripts\explore-nightly.py`）
- 脚本路径必须在 `HERMES_HOME/scripts/` 内（containment 校验，拒绝绝对路径/穿越）
- `no_agent: true` 的 job：不启动 LLM，直接 subprocess 跑脚本
- agent 可用 `cronjob` 工具（`cronjob_tools.py`）`action=create` 自注册任务

### 4.7 后台 weaver（夜间提炼）

- 通过 `backend-runner-hermes.mjs` + `hermes-oneshot-file.py` + `HERMES_AGENT_ROLE` 运行
- `HERMES_AGENT_ROLE=network_weaver/network_validator` → 后台工具可见（graph 的 embedding_index / extraction_policies / consolidate_policies 等），前台不可见
- 后台从会话提炼用户画像到 `shared:core`，`nightly-resident-cycle.py` 驱动

### 4.8 微信/QQ 原句归档（用户口吻的原料）

- **微信**：`wechat_query.py` 支持 `capture` / `directory` / `sessions` / `indexed-search` / `messages`
  - 数据 `messages.db`：约 369,742 条，**用户自己发的约 30,594 条**，179 个会话，覆盖 2025-06 至今
  - 每条有 `sender` / `is_sent`（=1 是自己发的）/ `content` / `create_time` / `username`（会话）
  - **`is_sent=1` 就是用户原句**——这是口吻语料库的原料
- **QQ**：`qq_query.py` 支持 `export --group "群名" --only-self`（只导自己发的）；私聊拒绝 only-self
  - 数据 `qq_archive_{qq}.db`
- **用户的口吻场景设计**（已明确）：每天从微信/QQ 提取用户原句 → 按会话/主题分类打包 → **保留原话**（只做最小正则化清语音错字，**不凝练不改写**）→ docs 写用户口吻内容时直接读原句复刻

### 4.9 工具注册机制（做系统集成时要知道的边界）

- 插件 `register(ctx)` → `ctx.register_tool(name, toolset, schema, handler)` → 全局 registry
- `known_plugin_toolsets` / `platform_toolsets` 决定工具可见性；改 config.yaml 不需要重启 gateway（每次 toolset 解析时读）
- **会话内 agent.tools 是快照**：新工具注册后，当前对话不会立刻出现该工具，要等下一轮/新会话 tool 展开
- 全局 registry 是可变单例，可运行期注册（`discover_plugins(force=True)` 可无重启重扫插件）
- **执行侧已完备**：agent 有 terminal/file/cronjob，能自己写脚本到 `D:\hermes-data\scripts\` 并注册 cron 立即执行——施工能力框架里已有，你不需要补这个，你要补的是**架构层的系统集成能力**

---

## 五、当前工作状态（上一任已做到哪，你要接着做）

上一任（Claude Code）已经做了一部分探索和半成品，**你接手继续完成**：

### 5.1 已完成并落地的框架机制

- 前后台职责分离（graph 后台工具有 `_backend_role_enabled()` 门禁）
- 自主探索/好奇系统（explore-nightly.py + 每 profile 包装脚本 + world_curiosity）
- 事实纠错闭环（graph_report_error + process-feedback.py 每日消费）
- 图谱自动治理（graph-governance.py）、成长日志（growth-report.py → GROWTH.md）
- 跨 agent 信息通道雏形（SOUL.md 里写"graph_query 可查 shared:core + private:<agent>"）
- 后台 weaver 从会话提炼画像到 shared:core

### 5.2 已写但未充分测试的半成品（你接手时要验证、要接着做完）

1. **`D:\hermes-data\scripts\corpus-build.py`**：原句打包脚本。从微信 messages.db 提取用户 `is_sent=1` 的原句，按会话分组写成 markdown 语料（verbatim，可选 `--clean` 最小正则化）。已写、语法 OK、**未运行验证、未接入 cron**。
2. **`capability_register` 工具**（resident-capability 新增）：让 agent 把构建完的能力注册进图谱 `private:agent / kind=capability`（statement 格式 `[能力] agent=<id>：描述 | 资源：... | 复用：...`）。已写、语法 OK、**未实测注册写入**。
3. **能力地图注入**（resident-graph 的 `_user_model_projection` 新增段）：每轮注入从图谱读到的 `kind=capability` 节点，按 agent 分组展示给当前 agent（排除自己的），让 agent 接任务时"自己发现别的 agent 有什么"。已写、语法 OK、**未实测注入输出**。

> ⚠️ 这三个半成品是上一任的尝试方向之一（"能力注册+能力地图"），**方向可能只是整套系统集成能力的表层零件**。你要在充分理解用户需求后判断：它们是保留深化、还是部分采纳、还是重构——但**不要因为"是上一任写的"就丢弃，也不要因为"是上一任写的"就盲从**。用户真正要的是下面第五节要建的**系统集成能力**。

### 5.3 上一任探索出的三条关键结论（技术事实，可直接利用）

1. **工具注册**：执行侧（agent 自己写脚本 + cron 调度）已完备。卡点仅两处：① 会话内工具快照不实时（新工具要下轮/新会话才出现）；② 插件 reload 需 `discover_plugins(force=True)`（无重启）。
2. **skills**：`skill_manage` 是完整的技能注册工具（SKILL.md + scripts + linter）；技能是 profile 私有，跨 agent 共享走图谱（private:agent）。
3. **pre_llm_call 注入**：注入点 `_pack_injection_hook`；多个插件能否都注册 pre_llm_call（append vs replace 语义）**未验证**，稳妥做法是扩展现有 hook 或在确认语义后再用独立插件。

---

## 六、你要建设的完整工作

在充分掌握以上框架知识、充分理解用户设计原则后，**设计并落地"系统集成能力"**。具体要求：

1. **先做完整架构设计**（先评估再动手）：
   - 通读关键源码：`D:\hermes-data\plugins\` 下的 resident-graph、resident-capability、world-sense、resident-social、resident-docs；`D:\claude code\hermes-agent\` 的插件加载、hook、skills、cron、图谱相关模块
   - 产出一份架构设计文档：系统集成能力的模块划分、每个模块的形态（注入/技能/图谱/工具）、它们怎么协作、怎么防自毁
2. **落地"框架心智模型"**：让 agent 能掌握框架运行逻辑（形式自定：框架知识图谱 / 技能 / 注入段——但要可查询、可维护、覆盖 4.2~4.8 的机制）
3. **落地"需求定义 + 影响面评估"**：让 agent 面对需求时能拆解成框架改动点并评估波及面（形式自定）
4. **落地"防自毁"**：备份、回滚、权限边界（agent 能改什么不能改什么）
5. **打通"原句语料"这条真实信息通道**（用户的具体验证场景）：
   - social 侧每天从微信/QQ 提取用户原句，按会话/主题分类打包成语料库（保留原句、只最小正则化）
   - docs 侧写用户口吻内容时，能自己发现并取用这份语料（通过你建的系统集成能力，**不是**写死在 SOUL.md 里）
   - 前台效率优先（当前任务直接做），打包/沉淀在后台静默进行
6. **端到端验证**：实际让这条通道跑通，给用户看到真实证据（语料文件内容 + docs 取用过程）

## 七、红线与安全（违反等于灾难）

1. **绝不修改 `C:\` 系统盘**；所有新东西放 `D:` 盘（大文件/依赖放 `D:\claude code\` 或 `D:\hermes-data\`）。
2. **改动框架前先备份**（config.yaml、SOUL.md、插件、jobs.json 改动前留存副本）；可回滚。
3. **不要乱改 Hermes 源码**（`D:\claude code\hermes-agent\`）——优先用插件/上层机制实现；确需改源码要说明理由并备份。
4. **不暴露用户凭据/私有转录**；不主动推送打扰用户。
5. **不擅自更换模型/配置/权限**；测试实验用廉价模型（用户预算敏感）。
6. **删东西逐项确认**，不一次性大范围删除。
7. **不新造已有的东西**——先查框架里有没有、能不能复用。
8. **中文回复**（用户是中文母语者）。

## 八、工作方法与交付

- **先评估再动手**：第一步是全面读代码 + 出架构设计，**不要**直接开始写功能。
- **自主推进**：不要推一下动一下；把任务当完整系统建设，主动覆盖衍生的必要部分。
- **每步验证**：每个改动都实际运行、给出真实证据（命令输出/文件内容/运行结果），不空报"完成"。
- **诚实汇报**：做完了说做完了，没做完说没做完，遇到阻塞如实说明。
- **最终交付**：① 系统集成能力的架构设计与实现；② 原句语料通道端到端跑通的真实证据；③ 一份给用户的说明（这套能力怎么工作、agent 怎么用它自我改造框架）。

---

**最后再强调一次：不要敷衍。** 你是一个零上下文的 Agent，以上所有信息是你唯一的地图。读完它、吃透它、真正理解框架和用户的需求，再动手。你建的东西是这个系统"自己盖自己房子"的能力根基——建得不好，整个系统的进化就断了。认真做。
