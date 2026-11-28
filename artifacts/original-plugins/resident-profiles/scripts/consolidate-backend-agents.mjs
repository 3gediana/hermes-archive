import fs from "node:fs";
import path from "node:path";
import { residentRoot, runtimeConfigPath, agentRoot } from "./runtime-paths.mjs";

const options = new Map();
for (let index = 0; index < process.argv.length; index += 1) {
  const key = process.argv[index];
  if (key.startsWith("--")) options.set(key.slice(2), process.argv[index + 1]);
}

const configPath = options.get("config") ?? runtimeConfigPath;
const apply = options.has("apply");
const retiredIds = new Set([
  "fact_curator", "relation_curator", "tool_curator", "graph_validator",
  "context_compiler", "graph_steward", "bridge_curator", "company_curator",
]);
const deniedBusinessTools = [
  "social_wechat", "social_qq", "social_telegram", "operator_computer", "operator_webbridge",
  "docs_read", "docs_fill_template", "graph_query", "graph_tool_guidance",
  "graph_admin_query", "graph_status", "graph_embedding_status", "graph_embedding_index",
  "graph_quality_metrics", "graph_inspect_node",
  "resident_observe", "resident_recall", "resident_validate", "resident_downweight", "resident_link",
  "resident_forget", "resident_maintain", "resident_status", "mind_observe", "mind_candidate",
  "mind_validate", "mind_promote", "mind_position", "mind_challenge", "mind_recall", "mind_trace",
  "mind_reflections", "mind_diff", "mind_forget", "mind_status", "mind_import_legacy",
  "mind_link_candidate", "mind_link_validate", "mind_link_list", "mind_project", "mind_familiar_context",
  "graph_tend", "graph_link", "graph_finish_review", "work_begin", "work_checkpoint", "work_complete",
  "work_status", "work_maintain", "orchestration_begin", "orchestration_add", "orchestration_ready",
  "orchestration_dispatch", "orchestration_result", "orchestration_retry", "orchestration_status",
];

function backend(id, name, description, workspace, agentDir, allow) {
  return {
    id, name, description, workspace, agentDir,
    model: { primary: "opencode-go/deepseek-v4-flash", fallbacks: [] },
    skills: [],
    tools: { profile: "full", allow, deny: deniedBusinessTools.filter((tool) => !allow.includes(tool)) },
    subagents: { allowAgents: [], requireAgentId: true, delegationMode: "suggest" },
  };
}

const weaver = backend(
  "network_weaver", "Network Weaver",
  "Active Session Weaver. It reads complete enabled-Agent sessions, uses graph_query when the supplied session packet leaves an identity, relationship, project, or existing experience unclear, and writes durable session knowledge directly to the formal graph. It never uses proposal or validator admission gates.",
  path.join(residentRoot, "network-weaver", "workspace"),
  path.join(agentRoot, "network-weaver", "agent"),
  ["graph_query", "graph_write_session_knowledge", "graph_write_session_relation", "session_status"],
);
const validator = backend(
  "network_validator", "Network Maintainer and Pack Compiler",
  "Active post-write maintainer and Pack compiler. It repairs duplicates, stale states, and contradictory edges asynchronously, then compiles complete role-specific Pack replacements from the formal graph. It does not rescan raw sessions and is not an admission validator.",
  path.join(residentRoot, "network-validator", "workspace"),
  path.join(agentRoot, "network-validator", "agent"),
  ["graph_maintenance_packet", "graph_maintain", "context_compiler_check", "context_compiler_source", "context_compiler_publish", "session_status"],
);

const source = JSON.parse(fs.readFileSync(configPath, "utf8").replace(/^\uFEFF/, ""));
if (!Array.isArray(source.agents?.list)) throw new Error("agents.list is missing from runtime config");
const original = source.agents.list;
const retained = original.filter((agent) => !retiredIds.has(agent?.id) && agent?.id !== "network_weaver" && agent?.id !== "network_validator");
const removed = original.filter((agent) => retiredIds.has(agent?.id)).map((agent) => agent.id);
const next = [...retained, weaver, validator];
const changed = JSON.stringify(original) !== JSON.stringify(next);
const result = { configPath, apply, changed, removed, retainedAgentIds: retained.map((agent) => agent.id), backendAgentIds: [weaver.id, validator.id] };

if (apply && changed) {
  const backupPath = `${configPath}.before-two-backend-agents-20260807.json`;
  if (!fs.existsSync(backupPath)) fs.copyFileSync(configPath, backupPath);
  source.agents.list = next;
  const temp = `${configPath}.${process.pid}.tmp`;
  fs.writeFileSync(temp, `${JSON.stringify(source, null, 2)}\n`, "utf8");
  fs.renameSync(temp, configPath);
  result.backupPath = backupPath;
}

process.stdout.write(`${JSON.stringify(result)}\n`);
