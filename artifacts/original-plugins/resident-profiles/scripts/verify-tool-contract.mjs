import fs from "node:fs";
import path from "node:path";
import { fileURLToPath, pathToFileURL } from "node:url";

const root = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");
const manifestPath = path.join(root, "openclaw.plugin.json");
const manifest = JSON.parse(fs.readFileSync(manifestPath, "utf8"));
const declared = new Set(manifest.contracts?.tools ?? []);
const plugin = await import(pathToFileURL(path.join(root, "dist", "index.js")).href);
const expected = new Set(plugin.ALL_TOOL_NAMES ?? []);
const missingFromManifest = [...expected].filter((name) => !declared.has(name)).sort();
if (missingFromManifest.length) {
  throw new Error(`plugin contract is missing tool declarations: ${missingFromManifest.join(", ")}`);
}

const config = {
  stateRoot: "<DATA_ROOT>",
  legacyStateRoots: [],
  python: "<DATA_ROOT>",
};
const contexts = [
  ["main", { oneShotCliRun: true, senderIsOwner: true }],
  ["social", {}],
  ["operator", {}],
  ["docs", {}],
  ["network_weaver", {}],
  ["network_validator", {}],
];
const surfaced = new Set();
const undeclared = [];
for (const [agentId, context] of contexts) {
  const tools = plugin.toolsForAgent(agentId, config, context);
  for (const tool of tools ?? []) {
    const name = tool?.name;
    if (typeof name !== "string") continue;
    surfaced.add(name);
    if (!declared.has(name)) undeclared.push(`${agentId}:${name}`);
  }
}
if (undeclared.length) {
  throw new Error(`runtime tool surface is not declared in openclaw.plugin.json: ${undeclared.join(", ")}`);
}

// A tool can be present in the plugin and still be invisible to an Agent when
// the host's per-Agent allow list is stale. Check the deployed policy as part
// of the contract so build success cannot mask that runtime registration gap.
const deployedConfigPath = process.env.INTEGRATION_RESIDENT_CONFIG || "<DATA_ROOT>";
if (fs.existsSync(deployedConfigPath)) {
  const deployedConfig = JSON.parse(fs.readFileSync(deployedConfigPath, "utf8").replace(/^\uFEFF/, ""));
  const configuredAgents = new Map((deployedConfig.agents?.list ?? []).map((agent) => [agent.id, agent]));
  const policyGaps = [];
  const requiredPolicy = {
    social: ["social_wechat", "social_qq", "social_telegram", "social_media", "graph_query", "graph_tool_guidance", "session_status"],
    operator: ["operator_computer", "operator_android_node", "graph_query", "graph_tool_guidance", "session_status"],
    docs: ["docs_read", "docs_fill_template", "docs_inspect_template", "graph_query", "graph_tool_guidance", "session_status"],
    network_weaver: ["graph_query", "graph_write_session_knowledge", "graph_write_session_relation", "graph_record_extraction_policy", "graph_list_open_feedback", "graph_resolve_feedback", "session_status"],
    network_validator: ["graph_maintenance_packet", "graph_maintain", "context_compiler_check", "context_compiler_source", "context_compiler_publish", "session_status"],
  };
  for (const [agentId] of contexts) {
    const configured = configuredAgents.get(agentId);
    if (!configured) continue;
    const allow = new Set(configured.tools?.allow ?? []);
    for (const name of requiredPolicy[agentId] ?? []) {
      if (!allow.has(name)) policyGaps.push(`${agentId}:${name}`);
    }
  }
  if (policyGaps.length) {
    throw new Error(`deployed Agent tool policy hides registered tools: ${policyGaps.join(", ")}`);
  }
}
console.log(JSON.stringify({
  status: "ok",
  declared: declared.size,
  expected: expected.size,
  surfaced: surfaced.size,
  agents: contexts.map(([agentId]) => agentId),
}));
