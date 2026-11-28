# 最小课题手工跑通指南

这份指南只做一件事：不用任何额外脚手架，手工搭一个课题目录，让驱动器完成**一个 tick**。
它适合验证目录结构、配置路径、worker CLI 和交接门控是否都接上了。

---

## 1. 先理解示例状态机

`workflow.example.json` 的链式依赖是：

```text
scout → design → execute → verify → write
```

初始状态：

| 阶段 | 状态 | 含义 |
|---|---|---|
| `scout` | `done` | 侦察已完成 |
| `design` | `ready` | 下一个 tick 会被硬派 |
| `execute` | `pending` | 等 `design` done 后自动 promote |
| `verify` | `pending` | 等 `execute` done 后自动 promote |
| `write` | `blocked` | 示例把它当“人工放行门” |

注意：`nightshift.workflow.promote_pending()` 只会把 `pending` 提升为 `ready`，
**不会自动解除 `blocked`**。因此这个示例跑到 `verify` 完成后会停在 `write`，
等白天人工确认后把 `write` 改成 `pending` 或 `ready`。如果你想要五阶段全自动演示，
把 `write` 的初始状态也改成 `pending` 即可。

---

## 2. 搭最小课题（严格使用本文约定的相对配置命令）

下面命令假设你在 Windows PowerShell 中操作，并且包就在：

```text
D:\hermes-archive\nightshift
```

进入 `examples` 目录，创建课题并放入状态机：

```powershell
Set-Location D:\hermes-archive\nightshift\examples
New-Item -ItemType Directory -Force .\research\mini-hello | Out-Null
Copy-Item .\workflow.example.json .\research\mini-hello\workflow.json -Force
```

因为当前目录切到了 `examples`，Python 默认找不到上一级的 `nightshift` 包；
本包没有安装步骤，所以临时把包根放进 `PYTHONPATH`：

```powershell
$env:PYTHONPATH = 'D:\hermes-archive\nightshift'
```

现在运行单 tick：

```powershell
python -m nightshift.driver --config ../config.example.yaml --once
```

这里有两个相对路径，方向不要搞反：

- `../config.example.yaml` 相对当前目录 `examples`，指向包根的配置文件；
- 配置里的 `research_root: ./research` 相对**启动 python 时的当前目录**，
  所以这里指向 `D:\hermes-archive\nightshift\examples\research`。

驱动器会扫描到：

```text
D:\hermes-archive\nightshift\examples\research\mini-hello\workflow.json
```

然后派发 `design` 阶段。

---

## 3. 更常用的包根运行法

如果你不想设置 `PYTHONPATH`，也可以直接在包根运行。这时课题目录应放在包根的
`research\` 下，而不是 `examples\research\` 下：

```powershell
Set-Location D:\hermes-archive\nightshift
New-Item -ItemType Directory -Force .\research\mini-hello | Out-Null
Copy-Item .\examples\workflow.example.json .\research\mini-hello\workflow.json -Force
python -m nightshift.driver --config .\config.example.yaml --once
```

两种跑法选一个就好。别把两套 `research` 混起来；排障时先确认日志里的绝对路径。

---

## 4. 跑通需要真实 worker CLI

示例配置使用：

```yaml
worker_runtime: claude
```

所以系统 `PATH` 里必须有 `claude` CLI。没有的话，台账里会出现类似：

```text
[worker-done] {"ok": false, "reason": "spawn-failed:..."}
```

这代表驱动器本身已经跑到了“派工人”这一步，但没有 agent 可执行。
要换运行时，把配置里的 `worker_runtime` 改成 `codex`、`hermes` 或 `aider`，
并确保对应 CLI 已安装、已登录、能在非交互模式退出。

---

## 5. 成功的标志

一个真实单元成功后，你应该看到类似台账行：

```text
[dispatch] {"project":"mini-hello","stage":"design"}
[worker-done] {"ok":true,...}
[gate-passed] {"project":"mini-hello","stage":"design"}
[advance] {"stage":"design","ok":true,"promoted":["execute"]}
[shift-end] {"units":1,...}
```

台账位置取决于你从哪里启动：

- 从 `examples` 跑：`examples\research\_state\night-production.jsonl`
- 从包根跑：`research\_state\night-production.jsonl`

同时 `mini-hello\workflow.json` 里应发生：

```text
design: ready → done
execute: pending → ready
```

---

## 6. 没有 CLI 时的“离线 plumbing 演练”

如果你只想验证目录、配置和门控文件流，不调用真实模型，可以手工预写一份合规交接草稿。
先创建目录：

```powershell
New-Item -ItemType Directory -Force .\research\mini-hello\notes\handoff-staging | Out-Null
```

把下面内容写入 `.\research\mini-hello\notes\handoff-staging\design.md`：

```markdown
## stage: design

## status: done

## summary:
离线 plumbing 演练：未执行真实研究，只验证交接门控与 workflow 推进。
设计上采用最小五阶段链式依赖，下一步 execute 可读取本文件确认演练边界。

## evidence:
- 本交接单路径：notes/handoff-staging/design.md:1-30。
- 状态机文件：workflow.json:1-32。

## artifacts:
- workflow.json
- notes/handoff-staging/design.md

## decisions:
本次只验证管线文件流，不做出真实研究决策。

## open_questions:
无

## next_stage_hint:
execute 阶段若被真实 worker 接管，应先删除或覆盖本演练交接中的人工预写痕迹，再按课题目标执行。

## info_need:
需要安装并登录一种受支持的 CLI worker，才能进行真实夜间研究。

## spent:
手工预写约 5 分钟；未调用模型。
```

**先确认你不会真的调用模型。** 如果 `claude` 已在 `PATH` 且已登录，直接运行下面命令会
启动真实 worker。只有当你确认 `claude` 不在 `PATH`（或愿意承担一次真实调用）时，才跑：

```powershell
python -m nightshift.driver --config ../config.example.yaml --once
```

更稳的离线做法是不改示例配置本身，而是在 `examples` 下复制一份配置，把
`worker_runtime` 改成一个你确认未安装的内置运行时（很多人机器上没有 `aider`，但请先自查）：

```powershell
Copy-Item ..\config.example.yaml .\nightshift-offline.yaml
# 用编辑器把 nightshift-offline.yaml 里的 worker_runtime 改成确认缺失的 runtime
python -m nightshift.driver --config ./nightshift-offline.yaml --once
```

worker spawn 失败后，门控仍会校验磁盘上已有的草稿；校验通过时 workflow 仍会推进。
**这只是 plumbing 演练，不是正常生产语义。**
正常夜里不应该由人预先替 worker 写交接；这里利用的是参考实现“只看最终落盘交接单”的简化行为。

也可以单独调用门控检查结构：

```powershell
python -m nightshift.gate --root .\research --project mini-hello --stage design
```

独立 gate 通过后会复制到 `notes\handoff\design.md` 并发出 `unit.ready` 文件事件；
但它不负责推进 `workflow.json`。推进状态机是 driver 的职责。

---

## 7. 排障顺序

1. **找不到包**：确认 `PYTHONPATH` 指向包根，或直接在包根运行。
2. **没有 dispatch**：确认当前目录下的 `research\mini-hello\workflow.json` 真存在。
3. **一直 noop**：确认 `design` 是 `ready`；`pending` 只有在依赖全部 `done` 后才会提升。
4. **spawn-failed**：worker CLI 不在 `PATH`，或未安装。
5. **gate-blocked**：按台账里的 `missing-field` / `empty-field` / `artifact-not-found` 逐条修。
6. **write 不动**：示例故意把它放在 `blocked`；人工评审后改回 `pending` 或 `ready`。
