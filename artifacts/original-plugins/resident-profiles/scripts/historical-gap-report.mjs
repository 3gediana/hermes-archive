import fs from "node:fs";
import { discoverAgentProfiles } from "../dist/agent-profiles.js";
import { embeddingConfigFromMemorySearch } from "../dist/embedding.js";
import { FederatedGraphStore } from "../dist/graph.js";

const options = new Map();
for (let index = 0; index < process.argv.length; index += 1) {
  const key = process.argv[index];
  if (key.startsWith("--")) options.set(key.slice(2), process.argv[index + 1]);
}
const apply = options.has("apply");
const requestedAgent = options.get("agent");
const configPath = options.get("config") ?? process.env.INTEGRATION_RESIDENT_CONFIG ?? "<DATA_ROOT>";
const runtime = JSON.parse(fs.readFileSync(configPath, "utf8").replace(/^\uFEFF/, ""));
const plugin = runtime.plugins?.entries?.["resident-profiles"]?.config ?? {};
const stateRoot = options.get("state-root") ?? plugin.stateRoot ?? "<DATA_ROOT>";
const store = new FederatedGraphStore({
  stateRoot,
  legacyStateRoots: plugin.legacyStateRoots ?? [],
  projectAccess: plugin.projectAccess,
  embedding: embeddingConfigFromMemorySearch(runtime.agents?.defaults?.memorySearch),
  agentProfiles: discoverAgentProfiles(runtime.agents?.list),
});

try {
  const agents = requestedAgent ? [requestedAgent] : store.frontendAgentIds();
  for (const agentId of agents) {
    if (!store.frontendAgentIds().includes(agentId)) throw new Error(`unknown active frontend Agent: ${agentId}`);
  }
  const reports = apply
    ? agents.map((agentId) => store.reconcileHistoricalGapRegister(agentId))
    : agents.map((agentId) => store.historicalGapRegister(agentId));
  process.stdout.write(`${JSON.stringify({
    status: apply ? "reconciled" : "read_only",
    stateRoot,
    agents,
    reports,
    next: apply ? "Use a dedicated historical-gap Fact Curator dispatch only for gaps in awaiting_curation state." : "Run again with --apply to persist the deterministic gap register. This does not import chats or promote facts.",
  }, null, 2)}\n`);
} finally {
  store.close();
}
