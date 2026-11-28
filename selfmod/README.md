# selfmod — 自进化安全框架参考实现

`selfmod` 是从退役个人 agent 系统 **Hermes** 提炼出的“安全自修改能力层”：
agent 可以起草并应用对自身框架的修改，但每一次修改都必须穿过同一条
机器编排的窄门——**边界白名单 → 强制备份 → 应用修改 → 契约自检 → 失败自动回滚**。

它不是“让 agent 真正自主进化”的魔法。它解决的问题更朴素，也更真实：
**当 agent 确实需要改配置、改提示词、改脚本、改接口时，怎样让这件事可备份、
可验证、可回滚，并且不能顺手把安全机制自己改掉。**

---

## 目录

- [先说实话](#先说实话)
- [这是什么](#这是什么)
- [架构图](#架构图)
- [快速开始](#快速开始)
- [Python API](#python-api)
- [边界规则](#边界规则)
- [契约自检](#契约自检)
- [备份与回滚](#备份与回滚)
- [防自毁不变量](#防自毁不变量)
- [CLI](#cli)
- [设计哲学](#设计哲学)
- [从 Hermes 生产版提炼了什么](#从-hermes-生产版提炼了什么)
- [局限性](#局限性)
- [文件地图](#文件地图)

---

## 先说实话

三个月生产运行里，这套机制**从来没有抓到过一次真正意义上的“全自动自我改进”**。
所有进化本质上都是人在回路：人提出方向，agent 起草，人审阅，机器闸门保证
起草过程不把系统弄崩。

所以请把价值定位说清楚：

- 它让 **agent 起草修改** 变得安全；
- 它让 **人审阅前的试验** 不至于留下坏状态；
- 它把“agent 会不会一不小心改死自己”从提示词纪律变成结构闸门；
- 它**不证明** agent 已经能自主进化，也不应该被当成那种证据。

承认这一点不是贬低机制，而是把投资花在对的地方。防护栏的目的是让半自动改进
敢动手，不是给“全自动进化”的幻觉镀金。

---

## 这是什么

一句话：**给 agent 的写操作套一层强制事务纪律。**

没有这层门面时，agent 改框架通常是：

1. 看见一个文件；
2. 直接写；
3. 语法错了、配置坏了、接口 import 不了；
4. 更糟的是，坏文件里正好包括安全检查器自己。

`selfmod` 把写操作编排成：

1. **boundary**：这个路径允许碰吗？deny 优先，默认拒绝；
2. **backup**：修改前先建完整快照，备份失败就不许动手；
3. **apply**：真正执行 write / patch / delete / 自定义修改；
4. **contract**：文件存在吗？配置还能解析吗？接口还能 import 吗？自定义约束还成立吗？
5. **rollback**：任一环节失败，自动恢复到修改前状态。

它不依赖 Hermes，不依赖任何 CLI agent，也不依赖数据库。纯 Python 标准库，
文件系统就是台账。

---

## 架构图

```text
                    agent / 人 / 上层编排器
                              │
                              ▼
                    SafeModification.modify()
                              │
                              ▼
                ┌──────── boundary.py ────────┐
                │ root 内？                   │
                │ deny 命中？                 │
                │ allow 命中？                │
                │ 内置保护区？                │
                └─────────────┬───────────────┘
                              │ pass
                              ▼
                ┌──────── backup.py ──────────┐
                │ 修改前快照                  │
                │ 文件 / 目录 / 缺失状态       │
                │ sha256 + manifest           │
                │ 保留 N 代                   │
                └─────────────┬───────────────┘
                              │ snapshot ready
                              ▼
                       apply_change(root)
                    write / patch / delete / custom
                              │
                              ▼
                ┌──────── contract.py ────────┐
                │ file_exists                 │
                │ python_compile              │
                │ config_parse                │
                │ importable                  │
                │ custom callable             │
                └─────────────┬───────────────┘
                              │
                ┌─────────────┴───────────────┐
                │ pass                        │ fail
                ▼                             ▼
        修改保留，快照可回滚        rollback.py 自动恢复
                                      不留修改后中间态
```

---

## 快速开始

### 1. 环境

- Python **3.10+**；
- 纯标准库，**不需要 pip 安装任何依赖**；
- Windows / Linux / macOS 都可运行；路径大小写语义随操作系统调整。

### 2. 跑 demo

在包根目录：

```powershell
python examples/demo.py
```

demo 会验证三件事：

1. 修改 `system/**` 被边界拒绝，系统文件没有被碰；
2. 合法文件被改成坏 JSON，契约失败后自动恢复原文；
3. 合法文件被改成好 JSON，契约通过，修改保留。

最后还会做防自毁冒烟：即使白名单是 `**`，`selfmod/guard.py`、
`contracts.json`、`_selfmod_backups/` 仍然全部拒绝。

### 3. 最小 API 例子

```python
from selfmod import BoundaryRule, ContractItem, SafeModification

guard = SafeModification(
    "./my-agent-framework",
    rules=[
        BoundaryRule("deny", "system/**", "系统核心区只读"),
        BoundaryRule("allow", "agent/**", "允许进化区"),
    ],
    contracts=[
        ContractItem.config_parse("配置可解析", "agent/config.json", format="json"),
        ContractItem.importable("worker 接口", "agent.worker", attributes=["run"]),
    ],
)

report = guard.patch_file(
    "agent/config.json",
    old_string='"mode": "calm"',
    new_string='"mode": "careful"',
    reason="让 worker 更保守",
)

print(report.status)       # applied / rolled_back / rejected / ...
print(report.snapshot_id)  # 可用于 manual_rollback
```

`root` 由调用方传入；包内没有环境特异的绝对路径。

---

## Python API

### `SafeModification.modify_file()`

生产版 `arch_change` 的两种主模式都被保留，另加显式删除：

```python
guard.write_file("agent/config.json", "...\n", reason="重写配置")
guard.patch_file(
    "agent/config.json",
    old_string="old",
    new_string="new",
    reason="精确替换",
)
guard.delete_path("agent/obsolete.py", reason="退役旧模块")
```

语义：

- `write`：同目录临时文件 + `os.replace()` 原子替换；
- `patch`：`old_string` 必须恰好出现一次，否则不写入；
- `delete`：删除文件、符号链接或目录；仍受边界和备份保护。

注意：`write` 刻意不自动创建缺失父目录。原因是“目标文件不存在”的快照
无法表达“整条新建目录链也不存在”。如果允许自动建目录，契约失败后会留下
空目录这种中间态。要创建新目录树，请用 `modify()` 并把目录列入 `targets`。

### `SafeModification.modify()`

通用多目标修改：

```python
def apply(root):
    (root / "agent" / "worker.py").write_text("def run():\n    return 'ok'\n", encoding="utf-8")
    (root / "agent" / "config.json").write_text('{"mode":"careful"}\n', encoding="utf-8")

report = guard.modify(
    ["agent/worker.py", "agent/config.json"],
    apply,
    reason="同步更新 worker 与配置",
)
```

硬性约定：**所有会被 `apply` 碰到的目标都必须列入 `targets`**。
漏列就意味着漏备份，安全框架不可能靠猜知道你写了什么。这个约定不应该
交给 agent 自觉；上层编排器应当从修改计划里机器生成 targets。

### `SafeModification.manual_rollback()`

```python
rb = guard.manual_rollback(report.snapshot_id)
print(rb.ok)
```

回滚前会尽量再备份当前状态，因此回滚本身也留退路。若这份“回滚前安全备份”
失败，系统会记录 warning 并继续恢复——自动回滚的第一优先级是离开坏状态。

---

## 边界规则

边界规则是 root 相对的声明式 glob：

```python
BoundaryRule("deny", "system/**", "系统核心区")
BoundaryRule("allow", "agent/**", "可进化区")
BoundaryRule("allow", "plugins/**/*.py", "插件 Python 文件")
```

语义：

| 规则 | 含义 |
|---|---|
| `config.yaml` | 只匹配 root 下的 `config.yaml` |
| `agent/**` | 匹配 `agent` 本身和整棵子树 |
| `**/*.py` | 匹配任意深度的 `.py` 文件 |
| `**` | 匹配 root 内全部文件/子目录 |

关键纪律：

- 目标必须在 `root` 内；
- `deny` 永远压过 `allow`；
- 没有任何 `allow` 命中时默认拒绝；
- 不允许把整个 `root` 当修改目标；
- Windows 备用数据流路径（`file.txt:stream`）直接拒绝；
- 符号链接解析后逃出 `root` 的目标不能快照/修改。

也可以用 JSON 规则文件给 CLI 或外层系统消费：

```json
{
  "rules": [
    {"action": "deny", "pattern": "system/**", "reason": "系统核心区"},
    {"action": "allow", "pattern": "agent/**", "reason": "可进化区"}
  ]
}
```

规则文件被 `BoundaryPolicy.from_file()` 或 CLI 加载后，会自动进入保护区：
**定义边界的文件不能反过来被边界内的 agent 改掉。**

---

## 契约自检

### 内置契约类型

| kind | 检查什么 |
|---|---|
| `file_exists` | 文件存在且是普通文件 |
| `dir_exists` | 目录存在 |
| `python_compile` | Python 源码可编译（按 PEP263 识别编码） |
| `config_parse` | JSON / INI / TOML / YAML 配置可解析 |
| `importable` | 在全新 `python -I` 子进程中 import 模块，并检查关键属性 |
| `callable` | 调用方自定义检查函数 |

示例：

```python
contracts = [
    ContractItem.file_exists("配置存在", "agent/config.json"),
    ContractItem.config_parse("配置可解析", "agent/config.json", format="json"),
    ContractItem.python_compile("worker 可编译", "agent/worker.py"),
    ContractItem.importable("worker 接口", "agent.worker", attributes=["run"]),
]
```

自定义 callable 接收 `root`，返回值约定：

- `None` 或 `True`：通过；
- `False` 或字符串：失败；
- `(bool, detail)`：显式结果；
- `{"ok": bool, "detail": str}`：显式结果。

callable 在进程内执行，只应来自受信任的 Python 编排层；声明式 JSON 契约
 deliberately 不支持反序列化 callable。

### JSON 契约文件

```json
{
  "schema": "selfmod-contracts/v1",
  "name": "agent-framework-contracts",
  "contracts": [
    {"name": "配置存在", "kind": "file_exists", "path": "agent/config.json"},
    {"name": "配置可解析", "kind": "config_parse", "path": "agent/config.json", "format": "json"},
    {"name": "接口可 import", "kind": "importable", "module": "agent.worker", "attributes": ["run"]}
  ]
}
```

加载方式：

```python
guard = SafeModification(
    "./my-agent-framework",
    rules=[BoundaryRule("allow", "agent/**")],
    contract_files=["contracts.json"],
)
```

契约文件一旦加载，就自动成为不可修改保护区。原因很简单：
**如果 agent 能改掉“什么叫健康”的定义，自检就失去了意义。**

### YAML 的诚实说明

本包零依赖，而 YAML 不属于 Python 标准库。`config_parse(format="yaml")`
会在环境已有 PyYAML 时使用它；没有 PyYAML 时该项失败并明确说明原因。
如果你的框架核心是 YAML，请在运行环境安装 PyYAML，或注册自定义 YAML 契约。
本包不假装自己能用一百行代码写完 YAML。

---

## 备份与回滚

默认备份库：

```text
<root>/_selfmod_backups/
```

每次快照一个目录：

```text
_selfmod_backups/
└─ 20261128-225157-211564-be344fa0/
   ├─ manifest.json      # 修改前事实：目标、类型、sha256、是否存在、原因
   ├─ result.json        # modify() 结束后写入的编排结果
   └─ payload/
      └─ 0000            # 文件内容或目录树
```

特性：

- 文件级和目录级快照；
- “原来不存在”也是状态，回滚时会删除修改后新建物；
- 目录快照保留空目录和符号链接本身；
- `sha256` 指纹在恢复后重新验证；
- `keep_backups=N` 控制保留代数；
- 回滚前尽量再备份当前状态，回滚本身也可逆；
- 单文件恢复使用同目录临时文件 + `os.replace()`。

多目标/目录恢复没有操作系统级事务。工程承诺是：恢复前先验证 manifest、
payload、边界和指纹，把能拦的失败拦在动手前；恢复中逐项记录，不把失败
粉饰成全绿。

---

## 防自毁不变量

以下区域**永远不可修改**，即使调用方写了 `allow "**"` 也不行：

1. `selfmod` Python 包自身安装目录；
2. 备份库 `backup_root`；
3. 已加载的契约定义文件；
4. 调用方显式传入的 `protected_paths`；
5. 通过 `BoundaryPolicy.from_file()` 加载的规则文件。

这是本包的灵魂。它不是“默认配置”，没有 `force=True` 参数，也不接受
“这次我授权”的说法。调用方能授权的是普通文件，**不能授权安全机制自杀**。

同时要明白边界：这层保护约束的是通过 `selfmod` 发起的修改。它不能阻止
一个已经拥有裸 shell / 裸文件写入能力的 agent 绕过 API 直接写文件。见
[局限性](#局限性)。

---

## CLI

CLI 只暴露检查、备份、回滚三类动作；真正的修改编排入口留在 Python API。

### check

```powershell
python -m selfmod check `
  --root .\my-agent-framework `
  --target agent/config.json `
  --allow "agent/**" `
  --contracts .\contracts.json
```

退出码：

- `0`：边界和契约都通过；
- `1`：边界通过但契约失败；
- `2`：边界拒绝。

不传 `--allow` / `--deny` / `--rules` 时，边界语义是默认拒绝。

### backup

```powershell
python -m selfmod backup `
  --root .\my-agent-framework `
  --target agent/config.json `
  --reason "manual backup" `
  --keep 20
```

`--target` 可重复，用于把多个目标放进同一版本快照。

### rollback

```powershell
python -m selfmod rollback `
  --root .\my-agent-framework `
  --snapshot-id 20261128-225157-211564-be344fa0
```

默认回滚前再备份当前状态；`--no-safety-backup` 可关闭，但不建议。

---

## 设计哲学

### 1. 结构闸门优先于提示词纪律

“不要乱改”写在提示词里只是愿望。真正有效的，是让修改 API 在物理编排上
必须先过边界、先有备份、先跑契约。

### 2. 默认拒绝，显式白名单

安全边界不该靠“忘记禁止什么”维持，而该靠“只允许什么”维持。没有 allow
命中时拒绝，是新文件、新目录出现时的安全默认值。

### 3. 文件才是真相

快照、manifest、result、备份代数都在文件系统里。任何一层 agent 死掉，
人都能打开目录看懂发生了什么。

### 4. 修改前先证明有退路

备份失败不是“警告后继续”，而是修改取消。没有退路的变化不叫进化，叫赌博。

### 5. 自检是契约，不是感觉

“我觉得没坏”不算数。关键文件存在、配置可解析、接口能 import、自定义约束
仍成立，才是最低限度的活命证据。

### 6. 回滚是默认动作，不是事后补救

契约失败后系统不应停在坏状态等人来救。自动回滚是编排的一部分。

### 7. 半自动不是失败，是现实

agent 起草、人审阅，是当下更诚实的自进化形态。机器闸门让起草安全，
而不是替代人的方向判断。

---

## 从 Hermes 生产版提炼了什么

主要考古来源：

- `docs/02-system-integration-handoff.md`：系统集成能力任务交接，明确
  “改框架前必须深度了解、影响面评估、防自毁、备份回滚、边界”的设计要求；
- 生产插件 `resident-architect`：`arch_change` 已实现边界校验 → 备份 →
  write/patch → yaml/json/py/SOUL 简单自检 → 失败自动回滚；
- `integration-selftest.py`：把框架依赖变成一组可运行契约，而不是靠记忆；
- `reapply-hermes-patches.py`：源码区保护与补丁重放思想——源码禁区不乱碰，
  确需改动以可审计补丁形式存在；
- `nightly-resident-cycle.py` 与模型策略脚本：快照保留代数、原子写、
  回滚前再备份的工程习惯；
- `research-change-ledger.py`：改动要有证据链和 verdict，不靠口头完成。

本 clean-room 包做的泛化：

- 从 Hermes 专用路径中抽离，root 全部由调用方传入；
- 单文件备份泛化为文件/目录/多目标快照；
- 简单后缀自检泛化为可注册契约框架；
- 把“安全机制自身不可碰”提升为内置不变量；
- 增加独立 CLI 和可运行 demo。

---

## 局限性

必须诚实，尤其是安全包：

1. **它不是操作系统沙箱。** 拥有裸 shell、裸文件写入或任意 Python 执行能力的
   agent 可以绕过本库直接写文件。`selfmod` 保护的是“通过这层能力进行的修改”，
   不是替代 OS 权限、容器、只读挂载或用户隔离。
2. **防自毁不等于绝对不可破坏。** 硬链接、文件系统竞态、外部进程并发写入、
   人工直接篡改备份库，都不在纯用户态 Python 能完全防御的范围内。
3. **多目标回滚不是数据库事务。** 单文件恢复尽量原子；多文件/目录恢复在断电或
   崩溃时仍可能停在中间态，但每项都有审计和安全备份。
4. **契约只能检查你声明的契约。** 没声明的关键接口不会被 magically 知道；
   契约 callable 也应保持只读，否则“检查”本身会变成另一处修改面。
5. **YAML 依赖外部环境。** 标准库没有 YAML；本包不伪造完整 YAML 解析器。
6. **符号链接按保守策略处理。** 快照保存符号链接本身，解析逃出 root 的目标拒绝；
   Windows 上创建符号链接可能需要额外权限。
7. **它不能保证“改进是好的”。** 它只能保证坏到破坏契约的修改会被拦下并回滚。
   方向判断、价值判断、是否值得进化，仍然需要人。

---

## 文件地图

```text
selfmod/
├─ README.md                 # 本文
├─ selfmod/
│  ├─ __init__.py            # 公共 API 汇总
│  ├─ __main__.py            # python -m selfmod 入口
│  ├─ boundary.py            # 声明式边界：allow/deny/默认拒绝/内置保护区
│  ├─ backup.py              # 修改前强制快照：文件/目录/缺失状态，保留 N 代
│  ├─ rollback.py            # 按快照恢复，恢复前尽量再备份
│  ├─ contract.py            # 契约项注册、执行、报告、JSON 契约文件
│  ├─ guard.py               # SafeModification 编排门面与 write/patch/delete
│  └─ cli.py                 # check / backup / rollback CLI
└─ examples/
   └─ demo.py                # 三场景 + 防自毁冒烟
```

如果只想偷一个思想，偷这句就够了：

> **不要信任 agent 的自觉；把“安全地修改自己”做成一条它绕不过去的窄门。**
