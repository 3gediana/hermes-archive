import assert from "node:assert/strict";
import { spawn } from "node:child_process";
import fs from "node:fs";
import path from "node:path";
import { FederatedGraphStore } from "../dist/graph.js";

// Real-model proof of the narrow shared-core lane. The only source is a
// synthetic L1 user statement; all state and model runtime files are isolated
// beneath D: and the disposable runtime has no external delivery route.
const pluginRoot = path.resolve(import.meta.dirname, "..");
const suffix = new Date().toISOString().replace(/[:.]/g, "-");
const stateRoot = path.join("<DATA_ROOT>", "acceptance-shared-core-factual-" + suffix);
const runtimePath = path.join(stateRoot, "resident.acceptance.json");
const reportPath = path.join(stateRoot, "ACCEPTANCE.md");
const dispatchPath = path.join(pluginRoot, "scripts", "curator-dispatch.mjs");
const gapId = "historical-gap:social:core.preferences";

function prepareRuntime() {
  const runtime = JSON.parse(fs.readFileSync(process.env.INTEGRATION_RESIDENT_CONFIG || "<DATA_ROOT>", "utf8").replace(/^\uFEFF/, ""));
  runtime.plugins = runtime.plugins || {};
  runtime.plugins.entries = runtime.plugins.entries || {};
  runtime.plugins.entries["resident-profiles"] = runtime.plugins.entries["resident-profiles"] || { enabled: true, config: {} };
  runtime.plugins.entries["resident-profiles"].config = Object.assign({}, runtime.plugins.entries["resident-profiles"].config || {}, { stateRoot, legacyStateRoots: [] });
  runtime.channels = {};
  runtime.bindings = [];
  fs.writeFileSync(runtimePath, JSON.stringify(runtime, null, 2) + "\n", "utf8");
}

function dispatch(role, args) {
  return new Promise((resolve, reject) => {
    const child = spawn("C:/Program Files/nodejs/node.exe", [dispatchPath, "--role", role, "--state-root", stateRoot].concat(args), {
      cwd: pluginRoot,
      windowsHide: true,
      env: Object.assign({}, process.env, {
        OPENCLAW_CONFIG_PATH: runtimePath,
        CURATOR_DISPATCH_LOCAL: "1",
        CURATOR_DISPATCH_DEBUG: "1",
        CURATOR_ACCEPTANCE_AGENT_TIMEOUT_SECONDS: "240",
      }),
    });
    let stdout = "";
    let stderr = "";
    child.stdout.setEncoding("utf8");
    child.stderr.setEncoding("utf8");
    child.stdout.on("data", (chunk) => { stdout += chunk; });
    child.stderr.on("data", (chunk) => { stderr += chunk; });
    child.once("error", reject);
    child.once("close", (code) => {
      if (code !== 0) return reject(new Error(role + " failed: " + (stderr.trim() || stdout.trim())));
      try { resolve(JSON.parse(stdout.trim())); }
      catch { reject(new Error(role + " returned non-JSON output: " + stdout.slice(0, 1000))); }
    });
  });
}

fs.mkdirSync(stateRoot, { recursive: true });
let store;
let passed = false;
try {
  prepareRuntime();
  store = new FederatedGraphStore({ stateRoot, legacyStateRoots: [] });
  const evidence = store.retainEvidence("historical_importer", {
    namespace: "shared:core",
    kind: "preference",
    assertion: "user_asserted",
    statement: "When describing work to the user, explain practical effect, evidence, impact, and remaining risks in Chinese instead of pasting large code blocks.",
    source: {
      ref: "acceptance:shared-core-l1",
      summary: "Controlled direct user preference for cross-Agent output behavior.",
      origin: "historical_network",
      timeRange: "2026-08-08T00:00:00.000Z to 2026-08-08T00:05:00.000Z",
    },
    scope: "All front-end collaboration where a user-facing answer is delivered.",
    conditions: "The request does not specifically require source-level detail.",
    exceptions: "Provide concrete technical detail when it is necessary to implement or verify the requested work.",
    confidence: 0.95,
    risk: "low",
    tags: ["historical_network", "l1", "agent:all", "domain:all", "acceptance"],
  }, "L1", "historical_network");
  const oldSession = store.packForSession("social", "agent:social:shared-core-old");
  store.close();
  store = undefined;

  const weaverRun = await dispatch("fact", ["--mode", "historical-gap", "--target", "social", "--gap", gapId]);
  store = new FederatedGraphStore({ stateRoot, legacyStateRoots: [] });
  const proposed = store.db.prepare("SELECT id,state,evidence_ids FROM graph_proposals WHERE namespace='shared:core' ORDER BY version,id").all();
  assert.ok(proposed.length > 0, "real Weaver created no shared-core proposal");
  assert.ok(proposed.every((row) => row.state === "proposed" && JSON.parse(row.evidence_ids).includes(evidence.id)), "Weaver proposal lacks the isolated evidence or was self-decided");
  store.close();
  store = undefined;

  const validatorRun = await dispatch("validator", ["--mode", "historical-gap", "--target", "social", "--gap", gapId]);
  const contextRuns = [];
  for (const agentId of ["social", "operator", "docs"]) contextRuns.push({ agentId, run: await dispatch("context", ["--target", agentId]) });
  store = new FederatedGraphStore({ stateRoot, legacyStateRoots: [] });
  const decided = store.db.prepare("SELECT id,state,formal_id FROM graph_proposals WHERE id IN (" + proposed.map(() => "?").join(",") + ")").all(...proposed.map((row) => row.id));
  assert.equal(decided.some((row) => row.state === "proposed"), false, "Validator left a supplied proposal unresolved");
  const formalIds = decided.filter((row) => row.state === "accepted").map((row) => row.formal_id);
  assert.ok(formalIds.length > 0, "Validator accepted no direct shared L1 proposal");
  assert.ok(formalIds.every((nodeId) => {
    const row = store.db.prepare("SELECT namespace,status FROM graph_nodes WHERE id=?").get(nodeId);
    return row && row.namespace === "shared:core" && (row.status === "verified" || row.status === "active");
  }), "accepted proposal did not create a reviewed shared-core node");
  const packs = ["social", "operator", "docs"].map((agentId) => ({ agentId, pack: store.inspectContextPack(agentId) }));
  assert.ok(packs.every(({ pack }) => pack.state === "current" && pack.sourceNodeIds.some((id) => formalIds.includes(id))), "three Packs did not reuse the same formal shared node");
  const oldAfter = store.packForSession("social", "agent:social:shared-core-old");
  const newSession = store.packForSession("social", "agent:social:shared-core-new");
  assert.equal(oldAfter.packId, oldSession.packId, "old session was silently changed");
  assert.notEqual(newSession.packId, oldSession.packId, "new session did not bind the new Pack");
  fs.writeFileSync(reportPath, [
    "# Real Model Shared Core Admission Acceptance",
    "",
    "- Isolated state root: " + stateRoot,
    "- One synthetic, time-bounded L1 direct user statement only; production graph, raw chats, runtime ledger, external channels, and business tools were not accessed.",
    "- Weaver run: " + (weaverRun.runId || "unknown") + "; proposals: " + proposed.map((row) => row.id).join(", ") + ".",
    "- Validator run: " + (validatorRun.runId || "unknown") + "; decisions: " + decided.map((row) => row.id + ":" + row.state + ":" + (row.formal_id || "none")).join(", ") + ".",
    "- Context runs: " + contextRuns.map(({ agentId, run }) => agentId + ":" + (run.runId || "unknown")).join(", ") + ".",
    "- Shared formal nodes: " + formalIds.join(", ") + "; Social, Operator and Docs cite the same reviewed node set.",
    "- Existing Social session stayed pinned; a new session bound the compiled Pack.",
    "",
  ].join("\n"), "utf8");
  passed = true;
  process.stdout.write(JSON.stringify({ status: "accepted", stateRoot, reportPath, weaverRun: weaverRun.runId, validatorRun: validatorRun.runId, formalIds, packs: packs.map(({ agentId, pack }) => ({ agentId, packId: pack.packId, sourceNodeIds: pack.sourceNodeIds })) }) + "\n");
} finally {
  store && store.close();
  if (fs.existsSync(runtimePath)) fs.writeFileSync(runtimePath, "{\n  \"retired\": true,\n  \"acceptanceOnly\": true\n}\n", "utf8");
  if (!passed && fs.existsSync(stateRoot)) fs.rmSync(stateRoot, { recursive: true, force: true });
}
