// capability-audit.mjs — each frontend agent reflects on its own capability
// gaps and closes them with lightweight skills (no MCP, on-demand load).
//
// This is the "sense of need" (需求感) driver: every night each agent asks
// itself "what can't I do yet, and what's the lightest way to fix it?" and
// persists SKILL.md fixes. The audit uses each profile's own toolset (web for
// research, capability for the audit tools) so no single agent accumulates
// every tool.
//
// Output: { status: "ok", role: "capability-audit", audited: [...] }

import { runBackendAgent } from "./backend-runner-hermes.mjs";
import fs from "node:fs";
import { residentRoot } from "./runtime-paths.mjs";

const stateRoot = process.env.STATE_ROOT || residentRoot;
const FRONTEND = ["main", "social", "docs", "operator"];

// Each agent audits itself with its own toolsets: capability (the audit tools)
// + web (to research a gap fix) + file (to write skills). This keeps tool
// allocation aligned with the agent's role — no dumping everything on main.
const TOOLSETS_BY_AGENT = {
  main: "capability,web,file,terminal,skills",
  social: "capability,web,file",
  docs: "capability,web,file",
  operator: "capability,web,file,terminal",
};

// main/operator sweep much larger surfaces; at the flat 600s both kept
// timing out nightly, which turned the whole resident cycle "partial".
const TIMEOUTS_BY_AGENT = { main: 1200, operator: 900 };

const AUDIT_PROMPT = `你正在做一次能力自审。这不是用户要求的任务，是你自己主动的自我提升。

请按以下步骤：
1. 调用 capability_audit 查看你当前的工具集。返回里的 toolset_view 已把「本场真实
   toolset」与「profile 全量声明」分开列好（session_toolsets / declared_but_not_in_session）。
   判断缺口只能以 session_toolsets 为准；declared_but_not_in_session 是本场没开通、
   不代表你永久没有，不要把它报成能力缺失，也不必再自己探测一遍真实工具面。
2. 诚实反思：基于你的能力定位，你有哪 1-2 个具体的能力缺口？
   ——不是泛泛的"更聪明"，而是可补的：如"我不能直接读 PDF 表格"、
   "我不会批量转文档格式"、"我不能直接查某个 API"。
3. 对每个缺口，想一个**最轻**的解法：优先用 skill（写一段流程指令）、
   或现成 CLI、或开源工具。**绝不引入 MCP**（太重，占进程）。
4. 对确实值得补的缺口，用 skill_create_light 沉淀成一个 SKILL.md。
   ——只沉淀真正反复用到、值得沉淀的；一次性琐事不要沉淀。
5. 输出一句话总结：你发现了什么缺口、补了什么。

约束：
- 一次自查最多补 2 个 skill，宁缺毋滥。
- 已经沉淀过、图谱里有记录的缺口不要重复补。
- 你是在主动变强，不是应付任务。`;

async function main() {
  // Each audit is profile-local: it reads one tool surface and writes only
  // that profile's skill/self-model records. Run them concurrently; the graph
  // backend serializes individual writes, while one slow resident no longer
  // holds up the other audits.
  async function auditOne(agent) {
    try {
      const outcome = await runBackendAgent({
        stateRoot,
        agentId: agent,
        profile: agent,
        role: "capability-audit",
        sessionKey: `agent:${agent}:capability-audit:${Date.now()}`,
        message: `${AUDIT_PROMPT}\n\n本次自审的明确归属是 agent_id=${agent}。调用 skill_create_light 时必须显式传 agent_id=${agent}，不得省略或改写成 main。`,
        timeoutSeconds: TIMEOUTS_BY_AGENT[agent] || 600,
        toolsets: TOOLSETS_BY_AGENT[agent] || "capability,web,file",
        // 2026-10-12 builder（信号 node-e0e222ee）：把本场真实申请的 toolset 透传给
        // capability_audit，让它返回的 toolset_view.session_toolsets 是真数据而不是
        // 空壳。否则 agent 每次自审都要重新探测一遍真实工具面。
        env: { ...process.env, HERMES_AUDIT_TOOLSETS: TOOLSETS_BY_AGENT[agent] || "capability,web,file" },
      });
      const text = String(outcome?.text || outcome?.result || outcome?.answer || outcome?.content || outcome || "");
      const ok = outcome?.ok !== false && !/failed|error/i.test(text.slice(0, 200));
      return { agent, status: ok ? "audited" : "failed", summary: text.slice(0, 300) };
    } catch (err) {
      return { agent, status: "failed", error: String(err?.message || err).slice(0, 200) };
    }
  }
  const results = await Promise.all(FRONTEND.map(auditOne));
  const failed = results.filter((r) => r.status === "failed");
  process.stdout.write(JSON.stringify({ status: failed.length ? "partial" : "ok", role: "capability-audit", audited: results }) + "\n");
  process.exit(failed.length ? 1 : 0);
}

main().catch((err) => {
  process.stdout.write(JSON.stringify({ status: "error", role: "capability-audit", error: String(err) }) + "\n");
  process.exit(1);
});
