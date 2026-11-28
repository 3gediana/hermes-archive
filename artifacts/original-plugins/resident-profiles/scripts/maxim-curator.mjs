// maxim-curator.mjs — nightly L3-L5 growth distillation, owned by the
// resident network (sibling of capability-audit which covers L2 gaps).
//
// Reads the network's own sedimentation (failure/pattern/outcome) plus raw
// [领悟] insight signals recorded by frontend agents, applies the four growth
// gates (source-real / behavioral-delta / testable / non-obvious — see
// system-integration knowledge/growth-model.md), and commits distilled
// [准则] maxims via maxim_commit. Also reviews active maxims nightly
// (revise/retire) so maxims are a living set, not a hoard.
//
// Runs once (maxims are shared self_model, not per-agent), unconditionally
// after session-weaver: even on nights with no freshly woven sessions the
// curator still drains the [领悟] queue and re-checks active maxims.
//
// Output: { status: "ok"|"partial"|"error", role: "maxim-curator", ... }

import { runBackendAgent } from "./backend-runner-hermes.mjs";
import { residentRoot } from "./runtime-paths.mjs";

const stateRoot = process.env.STATE_ROOT || residentRoot;

const CURATOR_PROMPT = `你是居民网络的成长蒸馏者（maxim-curator）。这不是用户任务，是网络自己在夜间主动成长。

背景：网络每晚把 session 沉积成 failure/pattern/outcome 摩擦节点；前台 agent 被纠正或顿悟时也会记 [领悟] 信号。
你的唯一职责：把这些原料蒸馏成 [准则]（行为准则），并体检已有的 [准则]。L0-L2（信息/知识/能力）不归你管——
capability-audit 已处理 L2。你只做 L3 判断 / L4 自知 / L5 品味。

按以下步骤做：
1. 用 graph_query 读三类原料：
   a) [领悟] 开信号（kind=self_model，statement 以「[领悟] 」开头，不是「[领悟·」）
   b) 活跃 [准则]（kind=self_model，statement 以「[准则] 」开头）
   c) 近 2 天新增的 failure/pattern/outcome 节点（网络沉积的摩擦）
2. 对每条 [领悟] 和每条值得消化的摩擦，过四闸门（全过才可蒸馏，宁缺毋滥）：
   ①来源真实：挂具体 session/用户原话/失败命令；②行为差异可陈述：以前X→以后Y，写不出的不是准则是感想；
   ③可检验：下次同类场景能对照；④非显而易见：「要认真」这类口号永不过。
   每晚最多蒸馏 2 条新准则——领悟可以很多，准则必须很少。
3. 蒸馏合格的：用 maxim_commit 落准则（action=commit，带 lesson+origin+change+level，L3/L4/L5），
   并把来源 [领悟] 的 node_id 放进 insight_id，让它标记为已蒸馏。
4. 没过闸的 [领悟]：用 maxim_commit action=dispose + node_id 把它标记为攒着，等以后同类频次够了再蒸馏。
5. 体检活跃 [准则]：被新证据推翻的 retire（maxim_commit action=retire+node_id），需精炼的 revise。
   只增不除是囤积不是成长。没有要动的就明确说「体检通过」。
6. 最后只输出一个 JSON（不要多余文字）：
{"distilled":[{"maxim":"<准则行为指令>","level":"L3|L4|L5","source":"<来源事件/session>"}],
 "disposed":[{"insight_id":"<节点id>"}],
 "reviewed":[{"maxim_id":"<准则节点id>","action":"keep|revise|retire"}]}

约束：别硬凑，没有就没有；输出 JSON 之外一个字都不要。`;

const TOOLSETS = "graph,capability-build,file,terminal,skills,memory,session_search";

// 2026-09-29: timeout 900→1800 and env-overridable. The 900s cap killed the
// curator on 2026-09-28 AFTER it had already committed all four maxims
// (graph nodes at 01:32, process killed at 01:45) — the run succeeded, the
// verdict just never landed, so the night was recorded as an error.
const CURATOR_TIMEOUT_SECONDS = Math.max(300, Number(process.env.RESIDENT_CURATOR_TIMEOUT_SECONDS) || 1800);

async function main() {
  const dryRun = process.argv.includes("--dry-run");
  const promptPath = `${stateRoot}/backend-prompts/${Date.now()}-${process.pid}-maxim-curator.txt`;
  if (dryRun) {
    const fs = (await import("node:fs")).default;
    fs.mkdirSync(`${stateRoot}/backend-prompts`, { recursive: true });
    fs.writeFileSync(promptPath, CURATOR_PROMPT, "utf8");
    process.stdout.write(JSON.stringify({ status: "dry-run", role: "maxim-curator", promptPath, promptChars: CURATOR_PROMPT.length }) + "\n");
    process.exit(0);
  }
  try {
    const outcome = await runBackendAgent({
      stateRoot,
      agentId: "maxim-curator",
      role: "maxim-curator",
      sessionKey: `agent:maxim-curator:${Date.now()}`,
      message: CURATOR_PROMPT,
      timeoutSeconds: CURATOR_TIMEOUT_SECONDS,
      toolsets: TOOLSETS,
    });
    const text = String(outcome?.text || "");
    const ok = outcome?.ok !== false && text.trim().length > 0;
    process.stdout.write(JSON.stringify({ status: ok ? "ok" : "partial", role: "maxim-curator", summary: text.slice(0, 400) }) + "\n");
    process.exit(ok ? 0 : 1);
  } catch (err) {
    process.stdout.write(JSON.stringify({ status: "error", role: "maxim-curator", error: String(err?.message || err).slice(0, 400) }) + "\n");
    process.exit(1);
  }
}

main().catch((err) => {
  process.stdout.write(JSON.stringify({ status: "error", role: "maxim-curator", error: String(err) }) + "\n");
  process.exit(1);
});
