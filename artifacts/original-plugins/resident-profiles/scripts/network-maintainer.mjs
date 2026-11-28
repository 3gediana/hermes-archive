import fs from "node:fs";
import path from "node:path";
import { createHash } from "node:crypto";
import { discoverAgentProfiles } from "../dist/agent-profiles.js";
import { embeddingConfigFromMemorySearch } from "../dist/embedding.js";
import { FederatedGraphStore } from "../dist/graph.js";
import { runBackendAgent } from "./backend-runner-hermes.mjs";
import { residentRoot, runtimeConfigPath } from "./runtime-paths.mjs";

const options = new Map();
for (let index = 0; index < process.argv.length; index += 1) if (process.argv[index].startsWith("--")) options.set(process.argv[index].slice(2), process.argv[index + 1]);
const configPath = options.get("config") ?? process.env.INTEGRATION_RESIDENT_CONFIG ?? runtimeConfigPath;
const runtime = JSON.parse(fs.readFileSync(configPath, "utf8").replace(/^\uFEFF/, ""));
const plugin = runtime.plugins?.entries?.["resident-profiles"]?.config ?? {};
const stateRoot = options.get("state-root") ?? process.env.STATE_ROOT ?? plugin.stateRoot ?? residentRoot;
const dryRun = options.has("dry-run");
const boundedInteger = (value, fallback, minimum, maximum) => {
  const parsed = Number(value);
  return Number.isFinite(parsed) ? Math.min(maximum, Math.max(minimum, Math.trunc(parsed))) : fallback;
};
const maxPasses = boundedInteger(options.get("max-passes"), 1, 1, 3);
const pageSize = boundedInteger(options.get("page-size"), 64, 1, 64);
const store = new FederatedGraphStore({ stateRoot, legacyStateRoots: plugin.legacyStateRoots ?? [], projectAccess: plugin.projectAccess, embedding: embeddingConfigFromMemorySearch(runtime.agents?.defaults?.memorySearch), agentProfiles: discoverAgentProfiles(runtime.agents?.list) });

const packetDir = path.join(stateRoot, "network-maintainer-packets");
fs.mkdirSync(packetDir, { recursive: true });
const results = [];
const packetFingerprint = (packet) => createHash("sha256")
  .update(JSON.stringify((packet.items ?? []).map((item) => [item.id ?? "", item.namespace ?? "", item.category ?? "", item.entityIds ?? [], item.status ?? ""])))
  .digest("hex");
try {
  let stopReason = "queue_empty";
  let previousFingerprint;
  for (let pass = 1; pass <= maxPasses; pass += 1) {
    const packet = store.maintenancePacket(pageSize);
    if (!packet.fire || !packet.items?.length) { stopReason = "queue_empty"; break; }
    const fingerprint = packetFingerprint(packet);
    if (fingerprint === previousFingerprint) { stopReason = "repeated_packet_without_progress"; break; }
    const packetPath = path.join(packetDir, `${Date.now()}-${pass}.json`);
    fs.writeFileSync(packetPath, `${JSON.stringify({ schema: "network-maintainer-packet/v3", generatedAt: new Date().toISOString(), source: { kind: "post-admission-maintenance" }, ...packet }, null, 2)}\n`, "utf8");
    if (dryRun) { results.push({ pass, status: "prepared", packetPath, items: packet.items.length }); stopReason = "dry_run_single_page"; break; }
    const message = [
      "You are Network Maintainer. This is post-admission work only: fresh Session Weaver knowledge is already active in the formal graph.",
      "Use graph_maintenance_packet if you need a fresh bounded view, then use graph_maintain for every actionable supplied item. Merge only concrete duplicates in one namespace; preserve source evidence and competing claims. Mark incorrect, stale, or contradicted nodes and edges with the appropriate status. Do not rescan sessions, create unrelated knowledge, compile a Pack, or recreate proposal/validator stages.",
      `<maintenance-packet>${fs.readFileSync(packetPath, "utf8")}</maintenance-packet>`,
    ].join("\n\n");
    const outcome = await runBackendAgent({ stateRoot, agentId: "network_validator", role: "network-maintainer", sessionKey: `agent:network_validator:network-maintainer:${Date.now()}`, message, timeoutSeconds: 1_200, thinking: "high" });
    results.push({
      pass,
      status: "maintained",
      packetPath,
      items: packet.items.length,
      runId: outcome.runId,
      maintenanceSummary: String(outcome.text ?? outcome.summary ?? "").slice(-1800),
      maintainedItems: packet.items.map((item) => ({
        kind: item.kind ?? item.category ?? null,
        status: item.status ?? null,
        entityCount: Array.isArray(item.entityIds) ? item.entityIds.length : 0,
      })),
    });
    previousFingerprint = fingerprint;
    const after = store.maintenancePacket(pageSize);
    if (!after.fire || !after.items?.length) { stopReason = "queue_empty"; break; }
    if (packetFingerprint(after) === fingerprint) { stopReason = "no_progress_after_maintenance"; break; }
  }
  let embeddingIndex;
  if (!dryRun) {
    // Keep the semantic index in step with freshly maintained knowledge so a
    // unified graph_query can recall new nodes without a manual indexing run.
    let last;
    let indexedTotal = 0;
    for (let batch = 0; batch < 40; batch += 1) {
      last = await store.indexPendingEmbeddings(256);
      indexedTotal += last.indexed;
      if (!last.remaining) break;
    }
    embeddingIndex = { indexed: indexedTotal, remaining: last?.remaining ?? 0 };
  }
  process.stdout.write(`${JSON.stringify({ status: "ok", role: "network-maintainer", pageSize, maxPasses, passes: results.length, stopReason, results, embeddingIndex })}\n`);
} finally {
  store.close();
}
