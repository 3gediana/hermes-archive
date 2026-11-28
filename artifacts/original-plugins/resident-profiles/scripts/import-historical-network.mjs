import fs from "node:fs";
import { discoverAgentProfiles } from "../dist/agent-profiles.js";
import { embeddingConfigFromMemorySearch } from "../dist/embedding.js";
import { FederatedGraphStore } from "../dist/graph.js";

const args = process.argv.slice(2);
const valueFor = (name) => {
  const index = args.indexOf(name);
  return index >= 0 ? args[index + 1] : undefined;
};
const runtimePath = process.env.INTEGRATION_RESIDENT_CONFIG ?? "<DATA_ROOT>";
const runtime = JSON.parse(fs.readFileSync(runtimePath, "utf8"));
const plugin = runtime.plugins?.entries?.["resident-profiles"]?.config ?? {};
const sourceRoot = valueFor("--source-root") ?? "<DATA_ROOT>";
const stateRoot = valueFor("--state-root") ?? plugin.stateRoot ?? "<DATA_ROOT>";
const limit = Number(valueFor("--limit"));
const apply = args.includes("--apply");

const store = new FederatedGraphStore({
  stateRoot,
  legacyStateRoots: plugin.legacyStateRoots ?? [],
  projectAccess: plugin.projectAccess,
  embedding: embeddingConfigFromMemorySearch(runtime.agents?.defaults?.memorySearch),
  agentProfiles: discoverAgentProfiles(runtime.agents?.list),
  initializePacks: false,
});

try {
  const result = store.importHistoricalNetwork(sourceRoot, {
    dryRun: !apply,
    ...(Number.isInteger(limit) && limit > 0 ? { limit } : {}),
  });
  process.stdout.write(`${JSON.stringify({ status: apply ? "imported_candidates" : "dry_run", stateRoot, ...result })}\n`);
} finally {
  store.close();
}
