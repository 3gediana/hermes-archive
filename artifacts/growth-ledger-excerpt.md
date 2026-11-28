# 成长日志节选（GROWTH.md excerpt）

> 原文 1498 行，记录了一个 agent 系统三个月的自我发展台账。
> 这里是头部统计 + 随机 25 条标本。注意每条都带日期和归属——时效纪律的实际执行。

## 头部统计（退役前一天自动生成）

# Agent 成长日志 (Growth Ledger)

> 生成于 2026-11-28 21:10 · 记录 agent 自主学习与能力拓展的历史，不主动推送。

- 自造工具: **1** | 主动了解的世界知识: **200** | 识别的能力缺口: **0**（缺口登记通道曾于 9/25 迁移中断，9/29 已恢复；历史补齐记录仍在累计） | 已补缺口: **200** | 行为准则(L3-L5): **79**
- 各 agent 自建技能: **487** 个
- 隐含需求洞察: **0** 条待建（从行为模式推断，builder 验证后建造）| 已满足 **22** 条
- Context Pack 同步：5 个 agent 当前包在位，最近编译 2026-11-27T17:17


## 自造工具

- `2026-08-14 15:14` [main] hn_search：Search Hacker News posts directly via the official Algolia API (hn.algolia.com). Searches the HN forum itself, not the general web. Supports story/comment/show_hn/ask_hn tags, relevance/date sorting, points & comment-count filters, and time windows.

## 主动了解的世界（按 agent）

## 随机标本 25 条

- `2026-10-27 16:37` [main] 浏览器交互兜底缺失：本场工具面无 browser/bb_* 时，edge-headless-dom 只能读 DOM/截图（明确不覆盖交互），web-structured-extraction 的登录态
- `2026-11-28 12:14` OpenRLHF 项目 2026 版本线（Ray-based Agentic RL 框架）：OpenRLHF/OpenRLHF：自述为 "An Easy-to-use, Scalable and Hi
- `2026-11-24 13:56` Documenso open-source e-signature platform 2026 releases compliance：Documenso（开源 DocuSign 替代，电子签署平台，
- `2026-11-24 17:09` [main] 任何可能阻塞超过前台超时上限的进程/命令（模型训练、批量实验、大规模构建、大目录/归档/日志遍历扫描、交互式审批询问、实验探针）发起前先选执行模式：后台运行（background+完成通知/心跳轮询）或分段+断点续跑，不得前台同步等待撞超时。扫描类命令最容易被低估——「只是读一下
- `2026-11-19 14:49` 跨层元素身份抽象层统一可行性（CDP/a11y ref、UIA AutomationId-RuntimeId、视觉bbox、Midscene locate）2026-11 资料核验：【截至 2026-
- `2026-11-22 14:38` agent-desktop 1.3.1 Windows 只读实测与 open-computer-use 本机 0.3.1 对 npmjs 1.1.5 版本差距 2026-11-22 核验：【截至 20
- `2026-11-14 02:34` 视频预测嵌入作为 VLA 视觉表征的缺失维度：2026-02-13 arXiv:2602.11832 论证：VLM 视觉骨干（CLIP/SigLIP）和图像自监督（DINOv2）在任务相关时序动态和策
- `2026-11-25 02:36` NAVSIM 公开基线权重的构成与可复用边界（截至 2026-11-25）：截至 2026-11-25，NAVSIM 训练/评测生态的可复用权重分布很窄：官方只用 autonomousvision/n
- `2026-11-25 16:14` [main] 对结构未知的任何外部输入写查询/解析/处理/调用代码前，先做一次输入契约探测再写正式代码：数据侧——库用 .schema 或 PRAGMA table_info 拿真实列集，JSON 先试运行打印顶层 keys/类型，输入文件先验存在性、可读性与编码有效性（UTF-8/chard
- `2026-11-15 13:35` Typst 0.15：Typst（typst/typst，Apache-2.0，Rust，57,204★，截至 2026-11-15）是新一代标记式排版编译器，定位为 LaTeX/Pandoc 的替代
- `2026-10-25 16:26` [main] 本 profile 无任何批量图片压缩/缩放/格式统一技能：windows-screenshot-capture 的 PNG 截图与 modern-image-decode-light 解出的无损 P
- `2026-11-05 16:41` [main] read_file 只能读 PDF 文本层，表格会被打散；operator 名下此前没有 PDF 表格结构化提取能力（docs/social 的同类能力未标共享，不依赖）
- `2026-11-17 14:17` AI 生成 PPT 导出保真度对比：原生可编辑结构 vs 图片化 PPTX（Gamma/SlidesAI/Presentations.ai/BeautifulAI/Marp/Slidev）：AI 生成
- `2026-10-31 16:43` [main] 受限会话（自审/单查询后台）没有 delegation/resident_dispatch/cronjob 工具面时，main 缺少成文的 CLI 派活路径，容易把「本场没这个工具」误判成「任务干不了
- `2026-11-17 14:17` [main] 用户登记好奇问题“AI 生成 PPT 导出是原生可编辑结构还是图片化 PPTX”，此前无可复用的判定标准与验证流程
- `2026-11-24 13:43` PaddleOCR 3.7 中文合成退化扫描件基线（CER/幻觉比/置信度三联实测 2026-11-24）：本机 PaddleOCR 3.7.0 中文合成退化扫描件基线（2026-11-24 夜，do
- `2026-11-24 13:43` Univer 开源 Office SDK v1.6.1（Apache-2.0 核心 + 商业 Server/AI SDK）：Univer（dream-num/univer）开源 Office SDK 
- `2026-11-17 14:11` four_engine 四引擎 PDF 结构保真度对比脚本：2026-11-17 完成：<path> 由 py
- `2026-11-15 02:39` 反事实安全 RL 伤害率形式化：反事实伤害率可作为可估计量写进效用函数，两阶段算法保证 regret 上界和伤害控制（来源：http<path>）
- `2026-11-26 14:47` chrome-devtools-mcp 版本落后与 v1.14.0 新特性（2026-11）：ChromeDevTools/chrome-devtools-mcp（Chrome DevTools fo
- `2026-11-09 16:00` [main] 无 terminal 会话无法 len()/wc -m，字数区间硬约束（750 条量表每档 94-134 字、讲稿 ≥1000 字）此前只能靠肉眼或干脆不验；全库仅 data-source-doc-r
- `2026-10-29 18:17` [main] 技能/文档/图谱里的命令按字面跑常失败：本机有 5 个 Python 解释器但依赖只在默认解释器里；soffice/qpdf 已安装却不在 PATH（which 不到）；rapidocr 等包全机器缺
- `2026-11-24 13:55` Paperless-ngx open-source document management system OCR archive：已主动了解（5 条来源）
- `2026-11-03 16:15` [main] operator 落盘/调用 python 脚本时反复撞解释器选择坑（hermes venv 依赖全缺、PYTHONPATH 绕法、<path> 路径），29 个技能各自零散记录绕法，
- `2026-11-17 02:40` Pointing-VLA VLA 接口：Pointing-VLA（arXiv:2608.23138，2026-08-24）指出 VLA 模型的空间落地通过自回归文本坐标或不透明 action toke
