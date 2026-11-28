# lifecycles — 记忆/轨迹生命周期参考实现

`lifecycles` 是从退役个人 agent 系统 **Hermes** 提炼出的“记忆怎么生老病死”参考实现。
它不解决“记忆该存进哪个数据库”，也不假装模型能可靠整理自己的历史；它只管三件更基础、
更容易爆胎的事：

```text
收割 harvest   原始会话轨迹 → 紧凑事实索引（零模型成本，纯解析）
蒸馏 distill   事实索引 → 失败模式/画像/需求（一次有界 LLM 调用，模型由调用方注入）
清理 prune     7 天删原始、90 天压索引（纯 mtime/TTL 清扫，无状态）
```

核心纪律：**每段独立推进依据、可重复运行、单段失败不污染其他段。**
记忆系统不爆胎的关键不是存储结构，是生命周期纪律。

---

## 目录

- [快速开始](#快速开始)
- [工作区布局](#工作区布局)
- [输入轨迹格式](#输入轨迹格式)
- [事实索引与蒸馏产物](#事实索引与蒸馏产物)
- [三段生命周期怎么推进](#三段生命周期怎么推进)
- [幂等性与失败独立性](#幂等性与失败独立性)
- [与 Hermes 生产原版的差异](#与-hermes-生产原版的差异)
- [诚实的局限](#诚实的局限)
- [文件地图](#文件地图)

---

## 快速开始

### 1. 环境

- Python **3.10+**；
- 纯标准库，**零 pip 依赖**；
- 所有目录由调用方传入，包内没有任何写死的绝对路径。

### 2. 跑端到端 demo

在本目录运行：

```powershell
Set-Location D:\hermes-archive\lifecycles
python examples/demo.py
```

demo 会重建 `examples/demo_workspace/`，造 4 个假会话文件（JSONL + Markdown），然后依次：

1. harvest：把 5 次运行压成事实索引；
2. distill：用一个**确定性假 callable**演示依赖注入缝，写出失败模式/画像/需求；
3. prune：删除 8 天前的原始文件，并压掉 100 天前的索引行；
4. 再跑一遍 harvest/distill，展示重复运行不重复入库。

`demo_llm` 不是模型。真实使用时，你只需要提供一个同样签名的 callable：

```python
def my_llm(prompt: str):
    # 在这里调用你的 OpenAI / Anthropic / 本地模型 / 其他服务。
    # 返回 JSON 字符串，或者直接返回已解析的 dict。
    return '{"failure_patterns": [], "portrait": [], "demands": []}'
```

然后：

```python
from lifecycles import run_distill

result = run_distill(r"path\to\workspace", llm=my_llm)
```

### 3. CLI 三子命令

```powershell
python -m lifecycles harvest --root .\my-workspace
python -m lifecycles distill --root .\my-workspace
python -m lifecycles prune   --root .\my-workspace
```

`distill` 不传 `--llm` 时不会假装自己有模型：它只把待蒸馏批次写到
`state/distill-batch-latest.json`，返回 `pending`，并且**不推进水位线**。

如果要从 CLI 注入 callable，使用 `module:function`：

```powershell
python -m lifecycles distill --root .\my-workspace --llm my_provider:complete
```

`my_provider.py` 必须在 Python 可 import 的位置（例如当前目录或 `PYTHONPATH`）。
包只规定 callable 契约，不绑定任何 provider。

常用参数：

```powershell
python -m lifecycles harvest --root .\my-workspace --dry-run
python -m lifecycles harvest --root .\my-workspace --exclude-profile trajectory-cycle
python -m lifecycles distill --root .\my-workspace --max-facts 60
python -m lifecycles prune --root .\my-workspace --raw-ttl-days 7 --index-ttl-days 90 --dry-run
```

CLI 退出码继承生产 cron 的 fail-open 纪律：`ok/skipped/pending/dry_run` 和分段业务错误
默认都返回 `0`，错误细节只在 JSON 输出里表达，避免一个独立任务的失败用退出码挡住其他任务。
在子命令后加 `--strict` 时，业务错误返回 `1`；CLI 边界捕获到的内部异常返回 `2`。

---

## 工作区布局

`--root` 是生命周期工作区根目录。标准布局：

```text
my-workspace/
├─ trajectories/                     # 输入：原始会话轨迹（调用方写入）
│  ├─ research-run-20261120-...jsonl
│  ├─ operator-run-20261120-...json
│  └─ notes-run-20261121-...md
│
└─ state/                            # 输出：生命周期产物与状态
   ├─ trajectory-index.jsonl         # harvest 的紧凑事实索引（append-only）
   ├─ harvest-watermark.json         # harvest 独占水位线
   ├─ distill-batch-latest.json      # 最新待蒸馏批次（含 prompt，便于审计）
   ├─ distillations.jsonl            # distill 的规范化蒸馏产物，按 distill_id upsert
   └─ distill-watermark.json         # distill 独占水位线
```

`prune` 不写 `state/`。它的“水位线”是每次运行时重新计算的：

```text
raw_cutoff   = now - raw_ttl_days
index_cutoff = now - index_ttl_days
```

所以 prune 不存在“昨天写坏游标，今天不敢清扫”的失败模式。

---

## 输入轨迹格式

### 1. 推荐：ShareGPT JSONL

每行一次运行：

```json
{"timestamp":"2026-11-20T21:00:00Z","model":"small","completed":false,"conversations":[{"from":"human","value":"查资料"},{"from":"gpt","value":"<tool_call>{\"name\":\"search_web\",\"arguments\":{}}</tool_call>"},{"from":"tool","value":"<tool_response>{\"name\":\"search_web\",\"content\":\"{\\\"status\\\":\\\"error\\\",\\\"exit_code\\\":1}\"}</tool_response>"}]}
```

harvest 会解析：

- assistant/gpt 回合里的 `<tool_call>{...}</tool_call>`；
- tool 回合里的 `<tool_response>{...}</tool_response>`；
- 工具结果里的结构化失败：`success=false`、`status=error/failed/timeout`、非零退出码；
- 文本窗口里的明确失败事件：traceback、exception、timeout、403/404/429/5xx 等。

### 2. JSON

`.json` 支持几种常见形状：

- 单个对象：`{"conversations": [...]}` 或 `{"messages": [...]}`；
- 包装对象：`{"entries": [...]}` / `{"trajectory": [...]}` / `{"sessions": [...]}`；
- 裸消息数组：`[{"role":"assistant", "content":"...", "tool_calls":[...]}]`；
- 误命名为 `.json` 的 JSONL。

结构化消息里的 `tool_calls` / `toolCalls` 也会被计数。

### 3. Markdown

Markdown 是兼容入口，不是完整会话格式。推荐形状：

```markdown
timestamp: 2026-11-20T21:00:00Z
model: small
completed: false

## human
再查一次资料。

## assistant
<tool_call>{"name":"search_web","arguments":{}}</tool_call>

## tool
<tool_response>{"name":"search_web","content":"{\"status\":\"error\",\"exit_code\":1}"}</tool_response>
```

解析器识别 `## user/human/assistant/gpt/tool/system` 这类角色标题。
对无结构散文，它不会假装能恢复工具边界，只会把它当成一次普通会话。

### 4. 文件名与 profile

推荐文件名：

```text
<profile>-run-<时间戳>-<pid>-<随机后缀>.jsonl
```

解析规则优先找 `-run-` 边界，因此 `research-notes-run-...` 的 profile 是
`research-notes`。没有 `-run-` 时退回第一个连字符；完全没有连字符时 profile 为 `default`。

---

## 事实索引与蒸馏产物

### 1. 事实索引 schema

`state/trajectory-index.jsonl` 每行是一次运行的紧凑事实。核心字段忠于生产版：

| 字段 | 含义 |
|---|---|
| `fact_id` | 文件名 + 行号 + entry 内容的稳定 hash |
| `file` / `line` | 证据位置 |
| `profile` / `run_id` | 运行归属 |
| `ts` | 会话时间戳 |
| `model` | 运行使用的模型名 |
| `completed` | 会话是否完成 |
| `turns` | 会话回合数 |
| `tool_calls` | 工具调用总数 |
| `tool_counts` | `{工具名: 次数}` |
| `failures` | 最多 8 条 `{tool, snippet}` 失败证据 |
| `source_format` | 独立包新增：`sharegpt-jsonl/json/markdown` 等解析来源 |

`fact_id` 用来去重：同一个文件重跑 harvest，不会把同一行事实重复追加。

### 2. 待蒸馏批次

`prepare_batch()` / CLI 产出的批次形状：

```json
{
  "schema": "lifecycles.distill_batch/v1",
  "batch_id": "...",
  "created_at": "...",
  "fact_count": 5,
  "signal_count": 5,
  "selected_count": 5,
  "dropped_by_count": 0,
  "dropped_by_chars": 0,
  "dropped_by_bound": 0,
  "max_facts": 60,
  "max_fact_chars": 14000,
  "fact_ids": ["..."],
  "facts": [{"file":"...","profile":"...","tool_counts":{},"failures":[]}],
  "prompt": "……完整 prompt……",
  "prompt_chars": 12345
}
```

批次是蒸馏段的唯一输入契约：它让“模型到底看到了什么”可审计。

### 3. 蒸馏产物

`state/distillations.jsonl` 保存规范化后的三类信号：

- `failure_pattern`：重复失败模式；
- `portrait`：profile 行为画像；
- `demand`：能力缺口/需求信号。

每条记录带稳定 `distill_id`、生产版风格的 `statement/kind/tags/scope/confidence`，以及
`evidence/profiles/batches/support_count`。重复得到同一个语义结果时会 upsert/合并证据，
不会无限复制同一条“记忆”。

---

## 三段生命周期怎么推进

### harvest：先落索引，再推进水位线

harvest 独占 `state/harvest-watermark.json`：

```json
{
  "processed": {
    "research-run-...jsonl": {"size": 1234, "sha256": "..."}
  },
  "last_run": {"new_runs": 2, "at": "..."}
}
```

推进顺序很重要：

1. 扫描并解析文件；
2. 新事实追加进 `trajectory-index.jsonl`；
3. 只有追加成功，才把文件指纹写入 harvest 水位线。

索引追加失败时水位线不动，下次重试。单个坏文件只会进入 `errors`，不会阻止其他文件入库。
prune 删除原始文件后，harvest 下次运行会从 `processed` 里自愈清理不存在的文件名。

### distill：先落蒸馏产物，再推进水位线

distill 独占 `state/distill-watermark.json`。独立包使用 **fact_id 游标**：

- 已进入过成功批次的 `fact_id` 不再进入下一批；
- 迟到的旧行只要没被蒸馏过，仍会进入；
- prune 压掉旧索引后，对应 ID 会从游标中清掉，状态随索引窗口有界。

每次运行最多调用一次 `llm(prompt)`。模型异常、输出不是 JSON、产物写盘失败，
都不会推进水位线。反过来，只有蒸馏产物已经落盘，才记录这些事实已经蒸馏。

### prune：无状态 TTL 清扫

默认规则：

- 原始 `.jsonl/.json/.md/.markdown` 文件 mtime 超过 7 天：删除，**不管有没有收割成功**；
- 索引行 `ts` 超过 90 天：从索引中压掉；
- 坏索引行会在压缩重写时被清掉；
- prune 不写任何状态文件。

“未解析文件超过保留期也删”是有意的残酷设计：原始轨迹是消耗品，不是神圣备份。
一个 7 天都解析不了的文件不是待办工作，是磁盘风险。

---

## 幂等性与失败独立性

### 幂等性

重复运行应该观察到：

- harvest 第二轮：`new_files=0, new_runs=0`，索引内容不变；
- distill 第二轮：`status=skipped, reason=no_facts`，不再调用 LLM；
- prune 第二轮：没有新的删除对象，索引行数稳定。

即使进程在奇怪的位置死掉，恢复顺序也偏向“重试”而不是“丢数据”：
产物没落盘就不推进水位线；重复产物靠 `fact_id` / `distill_id` 去重吸收。

### 失败独立性

三段只共享一个契约：`trajectory-index.jsonl`。它们不共享可变游标。

| 失败点 | 影响 | 不影响 |
|---|---|---|
| 某个原始文件坏掉 | 该文件留在 harvest 重试集合 | 其他文件继续入库 |
| 索引追加失败 | harvest 水位线不推进 | distill/prune 不读 harvest 状态，不受污染 |
| LLM 超时/报错/输出非 JSON | distill 返回 error，不推进 distill 水位线 | harvest 继续收割，prune 继续清扫 |
| distillations 写盘失败 | distill 不推进水位线 | harvest/prune 正常 |
| prune 删除失败 | 单文件错误记入 `errors` | harvest/distill 的游标不受写 |

这就是“记忆系统不爆胎”的核心：**贵的东西（模型）不能挡住便宜但必须永远可用的东西（压缩与清扫）。**

---

## 与 Hermes 生产原版的差异

1. **没有图谱数据库。**生产版把蒸馏结果写入 sqlite 的 `private:agent` namespace；
   独立包写成 `distillations.jsonl`，是否进图谱/向量库/任务系统由调用方决定。
2. **distill 游标从时间重叠窗口改为 fact_id 集合。**生产版用“上次时间 - 1 天重叠”
   兜补索引旧行，并靠图谱 statement 去重吸收重复；独立包用 fact_id 更精确地避免
   空重叠窗口反复烧模型费。产物仍然有 `distill_id` 去重，兜底写盘成功但水位线失败
   这类极端顺序。
3. **harvest 指纹从 size 改为 size+sha256。**触摸文件不会触发重跑；同尺寸内容变化也能发现。
4. **去掉环境特定防御。**生产版里的 Hermes oneshot、free-pool 路由、cron fail-open、
   特定 profile 硬编码都不属于独立包。需要排除某类自运行时，用 `--exclude-profile`。
5. **Markdown 是新增兼容层。**生产主线只消费 ShareGPT JSONL；独立包支持 Markdown，
   但它是启发式解析，不是通用 transcript 格式。

---

## 诚实的局限

### 1. 蒸馏质量主要取决于 prompt 工程和模型，不取决于这个包

包能做的是结构纪律：有界输入、一次调用、返回解析、确定性落盘、失败不重试。
它不能保证模型真的看出了“重复失败模式”，也不能判断画像是不是废话。
如果 prompt 烂、事实太少、模型爱总结套话，输出就会烂。生命周期管理只能保证
坏输出不污染状态机，不能保证输出有智慧。

### 2. 事实索引是有意的信息损失

索引只保留工具序列、失败 snippet、回合数、模型和完成状态；它丢掉完整对话、
推理过程、上下文因果关系和大部分成功输出。失败 snippet 最多保留头 160 字符 +
尾 320 字符，且每次运行最多 8 条。这样做是为了让蒸馏输入便宜、稳定、可审计；
代价是有些根因永远榨不出来。需要完整证据时，只能在 prune 前回看原始轨迹。

### 3. “收割零模型成本”是生死线，不是洁癖

如果 harvest 依赖模型：

- 模型停一天，原始轨迹就堆积一天；
- prune 不认识“还没被模型看过”这种例外，7 天一到照样删；
- 索引停摆会让 distill 无米下锅，生命周期从第一段开始连锁坏死；
- 成本会按最噪声的原始流量计费，而不是按少量有价值事实计费。

所以收割必须是纯解析：永远可用、永远便宜、失败原因可机械重试。模型只属于蒸馏，
而蒸馏坏掉不应该挡住收割和清理。

### 4. prune 很残酷

mtime 可能因备份恢复、文件拷贝、时钟错误而变化；prune 不管这些语义。
它按文件系统时间清扫。想要长期保留原始会话，就不要放在 `trajectories/` 里等死，
应该在 7 天内复制到别的归档系统。

### 5. 单次蒸馏有硬上界

默认最多取 60 条有信号事实，prompt 中事实 JSON 最多 14000 字符。
字符预算按**完整事实行**应用：宁可少放几行，也不把半截 JSON 喂给模型，
更不会把模型没看到的 fact_id 写进水位线。 backlog 会在多次运行中逐步追上；
但如果新事实持续洪水式涌入，最老的事实可能长期饥饿。这是有意取舍：
不让无人值守任务产生无界 prompt 和无界费用。

### 6. 密钥擦除只是 best-effort

harvest 对失败 snippet 做常见 token/key-value 正则擦除，但这不是安全边界。
真正的脱敏应该发生在采集端；不要把高权限密钥、私人数据、生产 secret 随便喂进轨迹。

### 7. 这不是记忆检索系统

没有向量检索、没有图谱查询、没有注入预算、没有纠错闭环。它只负责生命周期。
“怎么用记忆”应该由另一个系统决定。

---

## 文件地图

```text
lifecycles/
├─ README.md
├─ lifecycles/
│  ├─ __init__.py          # 包说明与公共 API
│  ├─ __main__.py          # python -m lifecycles 入口
│  ├─ layout.py            # root 下的标准相对布局
│  ├─ watermark.py         # 原子写、JSONL、独立水位线底座
│  ├─ harvest.py           # 收割器：纯解析，零模型
│  ├─ distill.py           # 蒸馏器：prompt 模板、批次、callable 注入、返回解析
│  ├─ prune.py             # 清理器：mtime/TTL 清扫，无状态
│  └─ cli.py               # harvest/distill/prune 三子命令
└─ examples/
   ├─ demo.py              # 端到端演示
   └─ demo_workspace/       # 运行 demo 后生成；可随时删除
```

最后提醒：**不要把生命周期包改成“又一个智能整理器”。**它的价值恰恰在于大部分时间很笨、
很便宜、很可预测；智能只被关进蒸馏那一次有界调用里。
