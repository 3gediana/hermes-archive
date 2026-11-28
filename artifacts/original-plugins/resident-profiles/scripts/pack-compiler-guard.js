import { spawnSync } from "node:child_process";
import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { discoverAgentProfiles } from "../dist/agent-profiles.js";
import { embeddingConfigFromMemorySearch } from "../dist/embedding.js";
import { FederatedGraphStore } from "../dist/graph.js";
import { enabledFrontendAgents, readRuntime } from "./session-source.mjs";
import { residentRoot, runtimeConfigPath } from "./runtime-paths.mjs";

const pluginDir = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");
const forwarded = process.argv.slice(2);
const options = new Map();
for (let index = 0; index < forwarded.length; index += 1) {
  if (forwarded[index].startsWith("--")) options.set(forwarded[index].slice(2), forwarded[index + 1]);
}
const configPath = options.get("config") ?? process.env.INTEGRATION_RESIDENT_CONFIG ?? runtimeConfigPath;
const runtime = readRuntime(configPath);
const plugin = runtime.plugins?.entries?.["resident-profiles"]?.config ?? {};
const stateRoot = options.get("state-root") ?? process.env.STATE_ROOT ?? plugin.stateRoot ?? residentRoot;
const force = forwarded.includes("--force");
const store = new FederatedGraphStore({
  stateRoot,
  legacyStateRoots: plugin.legacyStateRoots ?? [],
  projectAccess: plugin.projectAccess,
  embedding: embeddingConfigFromMemorySearch(runtime.agents?.defaults?.memorySearch),
  agentProfiles: discoverAgentProfiles(runtime.agents?.list),
});

function auditResult(agentId, check) {
  const changes = check.sourceChanges ?? {};
  const compactChanges = (key) => {
    const values = Array.isArray(changes[key]) ? changes[key] : [];
    return { count: values.length, samples: values.slice(0, 3) };
  };
  return {
    agentId,
    status: check.fire ? "triggered" : "skipped",
    currentPackId: check.currentPackId ?? null,
    auditReason: check.auditReason ?? (check.fire ? "triggered" : "no_formal_change"),
    triggerReasons: check.triggerReasons ?? [],
    sourceViewFingerprint: check.sourceViewFingerprint ?? null,
    previousSourceViewFingerprint: check.previousSourceViewFingerprint ?? null,
    sourceChanges: {
      addedNodes: compactChanges("addedNodes"),
      changedNodes: compactChanges("changedNodes"),
      removedNodes: compactChanges("removedNodes"),
      addedEdges: compactChanges("addedEdges"),
      changedEdges: compactChanges("changedEdges"),
      removedEdges: compactChanges("removedEdges"),
      totalChanges: Number(changes.totalChanges ?? 0),
    },
  };
}

try {
  const audits = [];
  for (const { id: agentId } of enabledFrontendAgents(runtime)) {
    if (options.get("agent") && agentId !== options.get("agent")) continue;
    try {
      audits.push(auditResult(agentId, store.contextCheck(agentId)));
    } catch (error) {
      audits.push({ agentId, status: "failed", auditReason: "context_check_failed", error: String(error?.message ?? error).slice(0, 500) });
    }
  }
  const failed = audits.filter((entry) => entry.status === "failed");
  if (failed.length) {
    process.stdout.write(`${JSON.stringify({ status: "failed", role: "pack-compiler", modelStarted: false, audits })}\n`);
    process.exitCode = 1;
  } else if (!force && !audits.some((entry) => entry.status === "triggered")) {
    process.stdout.write(`${JSON.stringify({ status: "ok", role: "pack-compiler", modelStarted: false, reason: "all_agents_source_unchanged", results: audits })}\n`);
    process.exitCode = 0;
  } else if (forwarded.includes("--dry-run")) {
    process.stdout.write(`${JSON.stringify({ status: "ok", role: "pack-compiler", modelStarted: false, dryRun: true, reason: "one_or_more_agents_source_changed", results: audits })}\n`);
    process.exitCode = 0;
  } else {
    store.close();
    const child = spawnSync(process.execPath, [path.join(pluginDir, "scripts", "pack-compiler-runtime.js"), ...forwarded], {
      cwd: pluginDir,
      env: { ...process.env, STATE_ROOT: stateRoot },
      encoding: "utf8",
      timeout: 28_800_000,
      maxBuffer: 4_000_000,
      windowsHide: true,
    });
    const stdout = String(child.stdout ?? "").trim();
    const lines = stdout.split(/\r?\n/).filter(Boolean);
    let compiler;
    try { compiler = lines.length ? JSON.parse(lines.at(-1)) : undefined; } catch { compiler = { status: "failed", raw: stdout.slice(-10_000) }; }
    const status = child.error || child.status !== 0
      ? "partial"
      : compiler?.status === "partial" ? "partial" : compiler?.status === "ok" ? "ok" : "failed";
    process.stdout.write(`${JSON.stringify({ status, role: "pack-compiler", modelStarted: !forwarded.includes("--dry-run"), dryRun: forwarded.includes("--dry-run"), audits, compiler, childExitCode: child.status, error: child.error?.message })}\n`);
    process.exitCode = status === "ok" ? 0 : 1;
  }
} finally {
  try { store.close(); } catch { /* preserve the compiler result */ }
}
