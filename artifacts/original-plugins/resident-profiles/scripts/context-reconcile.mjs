import { spawnSync } from "node:child_process";
import fs from "node:fs";
import { discoverAgentProfiles } from "../dist/agent-profiles.js";
import { embeddingConfigFromMemorySearch } from "../dist/embedding.js";
import { FederatedGraphStore } from "../dist/graph.js";
import { residentRoot, runtimeConfigPath } from "./runtime-paths.mjs";

throw new Error("context-reconcile.mjs is retired; Pack compilation is owned by the active nightly-resident-cycle.mjs");

const configPath = process.env.INTEGRATION_RESIDENT_CONFIG ?? runtimeConfigPath;
const runtime = JSON.parse(fs.readFileSync(configPath, "utf8").replace(/^\uFEFF/, ""));
const plugin = runtime.plugins?.entries?.["resident-profiles"]?.config ?? {};
const stateRoot = plugin.stateRoot ?? residentRoot;
const store = new FederatedGraphStore({
  stateRoot,
  legacyStateRoots: plugin.legacyStateRoots ?? [],
  projectAccess: plugin.projectAccess,
  embedding: embeddingConfigFromMemorySearch(runtime.agents?.defaults?.memorySearch),
  agentProfiles: discoverAgentProfiles(runtime.agents?.list),
  initializePacks: false,
});

let checks;
try {
  checks = store.frontendAgentIds().map((agentId) => ({ agentId, check: store.contextCheck(agentId) }));
} finally {
  store.close();
}

const due = checks.filter(({ check }) => check.fire).map(({ agentId }) => agentId);
if (!due.length) {
  process.stdout.write(`${JSON.stringify({ status: "skipped", reason: "all active Agent Context Packs are current", checks: checks.map(({ agentId, check }) => ({ agentId, currentPackId: check.currentPackId, baselineOnly: check.baselineOnly })) })}\n`);
} else {
  const outcomes = [];
  for (const agentId of due) {
      // Each child starts its own context_compiler session. This reconciler is
      // deterministic orchestration only; it never shares one model turn.
      const result = spawnSync(process.execPath, ["scripts/curator-dispatch.mjs", "--role", "context", "--target", agentId], {
        cwd: "<DATA_ROOT>",
        encoding: "utf8",
        timeout: 330_000,
        windowsHide: true,
        maxBuffer: 128_000,
        env: process.env,
      });
      const output = String(result.stdout ?? "").trim();
      outcomes.push({ agentId, exitCode: result.status, output: output ? JSON.parse(output) : undefined });
      if (result.error || result.status !== 0)
        throw new Error(`Context reconciliation failed for ${agentId}`);
  }
  process.stdout.write(`${JSON.stringify({ status: "reconciled", outcomes })}\n`);
}
