import assert from "node:assert/strict";
import { spawn } from "node:child_process";
import fs from "node:fs";
import path from "node:path";
import { residentRoot, runtimeConfigPath } from "./runtime-paths.mjs";
import { FederatedGraphStore } from "../dist/graph.js";

// This is a real-model acceptance proof, but every artifact is isolated under
// D:. It deliberately begins with retained L1 evidence, not a pre-created
// graph node: Weaver must propose, Validator must decide, and Context Compiler
// must independently publish a Pack.
const pluginRoot = path.resolve(import.meta.dirname, "..");
const productionConfigPath = runtimeConfigPath;
const stateRoot = path.join(residentRoot, `acceptance-factual-pack-${new Date().toISOString().replace(/[:.]/g, "-")}`);
const runtimePath = path.join(stateRoot, "openclaw.acceptance.json");
const dispatcherPath = path.join(pluginRoot, "scripts", "curator-dispatch.mjs");
const nodePath = "C:/Program Files/nodejs/node.exe";
const reportPath = path.join(stateRoot, "ACCEPTANCE.md");

function writeAcceptanceRuntime() {
  const runtime = JSON.parse(fs.readFileSync(productionConfigPath, "utf8"));
  runtime.plugins ??= {};
  runtime.plugins.entries ??= {};
  runtime.plugins.entries["resident-profiles"] ??= { enabled: true, config: {} };
  runtime.plugins.entries["resident-profiles"].config = {
    ...(runtime.plugins.entries["resident-profiles"].config ?? {}),
    stateRoot,
    legacyStateRoots: [],
  };
  // The isolated backend has no transport route and cannot deliver anything.
  runtime.channels = {};
  runtime.bindings = [];
  fs.writeFileSync(runtimePath, `${JSON.stringify(runtime, null, 2)}\n`, "utf8");
}

async function dispatch(role, args = []) {
  const child = spawn(nodePath, [dispatcherPath, "--role", role, "--state-root", stateRoot, ...args], {
    cwd: pluginRoot,
    windowsHide: true,
    env: {
      ...process.env,
      OPENCLAW_CONFIG_PATH: runtimePath,
      CURATOR_DISPATCH_LOCAL: "1",
      CURATOR_DISPATCH_DEBUG: "1",
      CURATOR_ACCEPTANCE_AGENT_TIMEOUT_SECONDS: "180",
    },
  });
  let stdout = "";
  let stderr = "";
  child.stdout.setEncoding("utf8");
  child.stderr.setEncoding("utf8");
  child.stdout.on("data", (chunk) => { stdout += chunk; });
  child.stderr.on("data", (chunk) => { stderr += chunk; });
  const exit = await new Promise((resolve, reject) => {
    child.once("error", reject);
    child.once("close", (code, signal) => resolve({ code, signal }));
  });
  if (exit.code !== 0) throw new Error(`${role} failed: ${stderr.trim() || stdout.trim()}`);
  try { return JSON.parse(stdout.trim()); }
  catch { throw new Error(`${role} returned non-JSON output: ${stdout.slice(0, 1000)}`); }
}

fs.mkdirSync(stateRoot, { recursive: true });
let store;
let accepted = false;
try {
  writeAcceptanceRuntime();
  store = new FederatedGraphStore({ stateRoot, legacyStateRoots: [] });
  const oldSession = store.packForSession("docs", "agent:docs:acceptance-old");
  const source = {
    ref: "acceptance:historical-l1-docs",
    summary: "Controlled isolated acceptance fixture: direct user requirements for a school document workflow.",
    origin: "historical_network",
    timeRange: "2026-08-08T00:00:00.000Z to 2026-08-08T00:05:00.000Z",
  };
  const evidence = [
    store.retainEvidence("historical_importer", {
      namespace: "private:docs", kind: "spec", assertion: "user_asserted", confidence: 0.9, source,
      statement: "For school-issued DOCX forms, inspect the template before filling and preserve tables, field layout, colon-following values, and underline blanks.",
      scope: "School document templates",
      conditions: "A DOCX template contains structured form content.",
      exceptions: "Do not claim visual rendering was checked unless a renderer was actually used.",
      tags: ["historical_network", "l1", "acceptance"],
    }, "L1", "historical_network"),
    store.retainEvidence("historical_importer", {
      namespace: "private:docs", kind: "preference", assertion: "user_asserted", confidence: 0.9, source,
      statement: "Document output should remain comfortable to read: when a bounded blank area would overflow, report the layout risk and use only the explicitly allowed text-fitting option.",
      scope: "School document templates",
      conditions: "The requested text is longer than a template field can comfortably contain.",
      exceptions: "Never silently alter unrelated template formatting or state visual success without inspection.",
      tags: ["historical_network", "l1", "acceptance"],
    }, "L1", "historical_network"),
  ];
  assert.equal(store.db.prepare("SELECT COUNT(*) AS count FROM graph_nodes").get()?.count, 0, "retained L1 evidence must not pre-create formal nodes");
  store.close();
  store = undefined;

  const weaverRun = await dispatch("fact", ["--mode", "historical-gap", "--target", "docs", "--gap", "historical-gap:docs:docs.documents_specs"]);
  store = new FederatedGraphStore({ stateRoot, legacyStateRoots: [] });
  const proposed = store.db.prepare("SELECT id,evidence_ids,state FROM graph_proposals WHERE namespace=? ORDER BY version ASC,id ASC").all("private:docs");
  assert.ok(proposed.length > 0, "real Weaver must turn direct Docs L1 evidence into at least one admission proposal");
  assert.ok(proposed.every((proposal) => JSON.parse(proposal.evidence_ids || "[]").some((id) => evidence.some((item) => item.id === id))), "every Weaver proposal must cite isolated retained L1 evidence");
  assert.ok(proposed.every((proposal) => proposal.state === "proposed"), "Weaver must not promote or decide its own proposal");
  store.close();
  store = undefined;

  const validatorRun = await dispatch("validator");
  const contextRun = await dispatch("context", ["--target", "docs"]);

  store = new FederatedGraphStore({ stateRoot, legacyStateRoots: [] });
  const pending = store.proposalPending(proposed.map((proposal) => proposal.id));
  assert.equal(pending.length, 0, "real Validator must leave no supplied admission proposal unresolved");
  const decided = store.db.prepare("SELECT id,state,formal_id FROM graph_proposals WHERE id IN (" + proposed.map(() => "?").join(",") + ") ORDER BY id ASC").all(...proposed.map((proposal) => proposal.id));
  const acceptedProposals = decided.filter((proposal) => proposal.state === "accepted");
  assert.ok(acceptedProposals.length > 0, "at least one direct Docs L1 proposal must be accepted for the Docs Pack");
  const formal = acceptedProposals.map((proposal) => store.db.prepare("SELECT id,status FROM graph_nodes WHERE id=?").get(proposal.formal_id));
  assert.ok(formal.every((node) => node?.status === "verified" || node?.status === "active"), "accepted proposals must create reviewed formal graph nodes");
  const inspected = store.inspectContextPack("docs");
  assert.equal(inspected.state, "current", "real Context Compiler must publish a current Docs Pack");
  assert.ok(inspected.sourceNodeIds.some((id) => acceptedProposals.some((proposal) => proposal.formal_id === id)), "new Pack must cite a formal node created by an accepted proposal");
  const oldAfter = store.packForSession("docs", "agent:docs:acceptance-old");
  const newSession = store.packForSession("docs", "agent:docs:acceptance-new");
  assert.equal(oldAfter.packId, oldSession.packId, "old session must retain its original Pack");
  assert.notEqual(newSession.packId, oldSession.packId, "new session must bind the new factual Pack");
  assert.ok(Number(newSession.version) > Number(oldSession.version), "new session must receive a later Pack version");

  fs.writeFileSync(reportPath, [
    "# Factual Context Pack Acceptance",
    "",
    `- Isolated state root: ${stateRoot}`,
    "- Evidence: two synthetic, time-bounded Docs L1 records only; no real chats, production graph data, runtime ledger events, or external tools were accessed.",
    `- Real Network Weaver run: ${weaverRun.runId ?? "unknown"}`,
    `- Weaver admission proposals: ${proposed.map((proposal) => proposal.id).join(", ")}`,
    `- Real Network Validator run: ${validatorRun.runId ?? "unknown"}`,
    `- Real Context Compiler run: ${contextRun.runId ?? "unknown"}`,
    `- Proposal terminal states: ${decided.map((proposal) => `${proposal.id}:${proposal.state}`).join(", ")}`,
    `- Published Docs Pack: ${inspected.packId} v${inspected.version}, sources=${inspected.sourceNodeIds.length}, estimatedTokens=${inspected.tokenEstimate}.`,
    "- Verified session behavior: existing Docs session remained on its fallback Pack; a new Docs session bound the newly published factual Pack.",
    "",
  ].join("\n"), "utf8");
  accepted = true;
  process.stdout.write(`${JSON.stringify({ status: "accepted", stateRoot, reportPath, weaverRun: weaverRun.runId, validatorRun: validatorRun.runId, proposals: decided, pack: { id: inspected.packId, version: inspected.version, sources: inspected.sourceNodeIds.length } })}\n`);
} finally {
  store?.close();
  // Retire the disposable runtime configuration without discarding the graph
  // or report, which are retained as audit evidence on D:.
  if (fs.existsSync(runtimePath)) fs.writeFileSync(runtimePath, `{\n  "retired": true,\n  "acceptanceOnly": true\n}\n`, "utf8");
  if (!accepted && fs.existsSync(stateRoot)) fs.rmSync(stateRoot, { recursive: true, force: true });
}
