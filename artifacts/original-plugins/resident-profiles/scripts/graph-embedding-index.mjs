import fs from "node:fs";
import { embeddingConfigFromMemorySearch } from "../dist/embedding.js";
import { FederatedGraphStore } from "../dist/graph.js";
import { residentRoot, runtimeConfigPath } from "./runtime-paths.mjs";

const args = process.argv.slice(2);
const limitPosition = args.indexOf("--limit");
const requestedLimit = limitPosition >= 0 ? Number(args[limitPosition + 1]) : 64;
const limit = Number.isInteger(requestedLimit) && requestedLimit > 0 ? Math.min(requestedLimit, 256) : 64;
const configPath = process.env.INTEGRATION_RESIDENT_CONFIG || runtimeConfigPath;
const runtime = JSON.parse(fs.readFileSync(configPath, "utf8").replace(/^\uFEFF/, ""));
const plugin = runtime.plugins?.entries?.["resident-profiles"]?.config ?? {};
const embedding = embeddingConfigFromMemorySearch(runtime.agents?.defaults?.memorySearch);

if (!embedding) throw new Error("the configured memory embedding provider is unavailable");
const store = new FederatedGraphStore({
  stateRoot: plugin.stateRoot ?? residentRoot,
  legacyStateRoots: plugin.legacyStateRoots ?? [],
  projectAccess: plugin.projectAccess,
  embedding,
});
try {
  const result = args.includes("--status") ? store.embeddingStatus() : await store.indexPendingEmbeddings(limit);
  process.stdout.write(`${JSON.stringify(result)}\n`);
} finally {
  store.close();
}
