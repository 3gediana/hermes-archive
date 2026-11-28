import assert from "node:assert/strict";
import { spawn, spawnSync } from "node:child_process";
import fs from "node:fs";
import path from "node:path";
import { residentRoot, runtimeConfigPath, agentRoot } from "./runtime-paths.mjs";
import { FederatedGraphStore } from "../dist/graph.js";

const pluginRoot = path.resolve(import.meta.dirname, "..");
const productionConfigPath = runtimeConfigPath;
const acceptanceRoot = path.join(residentRoot, `acceptance-bridge-company-${new Date().toISOString().replace(/[:.]/g, "-")}`);
const acceptanceConfigPath = path.join(acceptanceRoot, "acceptance-openclaw.json");
const dispatcherPath = path.join(pluginRoot, "scripts", "curator-dispatch.mjs");
const nodePath = "C:/Program Files/nodejs/node.exe";
const reportPath = path.join(acceptanceRoot, "ACCEPTANCE.md");
const projectAccess = { social: ["project-a"], docs: ["project-a", "project-b"], operator: ["project-b"] };

function backendAgent(id, name, tool, description) {
  return {
    id, name, description,
    workspace: path.join(residentRoot, id.replace(/_/g, "-"), "workspace"),
    agentDir: path.join(agentRoot, id.replace(/_/g, "-"), "agent"),
    model: { primary: "opencode-go/deepseek-v4-flash", fallbacks: [] }, skills: [],
    tools: { profile: "full", allow: [tool, "session_status"] },
    subagents: { allowAgents: [], requireAgentId: true, delegationMode: "suggest" },
  };
}

function createAcceptanceRuntime() {
  const runtime = JSON.parse(fs.readFileSync(productionConfigPath, "utf8").replace(/^\uFEFF/, ""));
  runtime.plugins ??= {};
  runtime.plugins.entries ??= {};
  runtime.plugins.entries["resident-profiles"] ??= { enabled: true, config: {} };
  runtime.plugins.entries["resident-profiles"].config = {
    ...runtime.plugins.entries["resident-profiles"].config,
    stateRoot: acceptanceRoot,
    legacyStateRoots: [],
    projectAccess,
  };
  runtime.agents ??= {};
  runtime.agents.defaults ??= {};
  runtime.agents.defaults.skipBootstrap = true;
  const existing = Array.isArray(runtime.agents.list) ? runtime.agents.list : [];
  const isolatedRoleIds = new Set(["graph_validator", "context_compiler", "bridge_curator", "company_curator"]);
  const isolatedExisting = existing.map((agent) => isolatedRoleIds.has(agent.id)
    ? { ...agent, workspace: path.join(acceptanceRoot, "workspaces", agent.id), agentDir: path.join(acceptanceRoot, "agents", agent.id) }
    : agent);
  const additions = [
    backendAgent("bridge_curator", "Bridge Curator", "bridge_submit_record", "Isolated acceptance Bridge Curator."),
    backendAgent("company_curator", "Company Curator", "company_submit_pattern", "Isolated acceptance Company Curator."),
  ];
  runtime.agents.list = [...isolatedExisting.filter((agent) => !additions.some((addition) => addition.id === agent.id)), ...additions];
  fs.writeFileSync(acceptanceConfigPath, `${JSON.stringify(runtime, null, 2)}\n`, "utf8");
}

async function run(role, ...args) {
  const timeoutMs = 180_000;
  const agentTimeoutSeconds = Math.floor((timeoutMs - 15_000) / 1_000);
  const child = spawn(nodePath, [dispatcherPath, "--role", role, ...args], {
    cwd: pluginRoot,
    windowsHide: true,
    env: {
      ...process.env,
      OPENCLAW_CONFIG_PATH: acceptanceConfigPath,
      CURATOR_DISPATCH_LOCAL: "1",
      CURATOR_DISPATCH_DEBUG: "1",
      CURATOR_ACCEPTANCE_AGENT_TIMEOUT_SECONDS: String(agentTimeoutSeconds),
    },
  });
  let stdout = "";
  let stderr = "";
  child.stdout?.setEncoding("utf8");
  child.stderr?.setEncoding("utf8");
  child.stdout?.on("data", (chunk) => { stdout += chunk; });
  child.stderr?.on("data", (chunk) => { stderr += chunk; });
  const result = await new Promise((resolve, reject) => {
    let timedOut = false;
    const timeout = setTimeout(() => {
      timedOut = true;
      // Windows does not reliably terminate descendants when only the immediate
      // parent is killed.  This test-only process is the exact tree root.
      if (child.pid) spawnSync("taskkill", ["/PID", String(child.pid), "/T", "/F"], { windowsHide: true });
    }, timeoutMs);
    child.once("error", (error) => { clearTimeout(timeout); reject(error); });
    child.once("close", (status, signal) => {
      clearTimeout(timeout);
      resolve({ status, signal, timedOut });
    });
  });
  if (result.timedOut) throw new Error(`${role} dispatcher exceeded the isolated ${timeoutMs / 1_000}-second limit; its process tree was terminated`);
  if (result.status !== 0) throw new Error(`${role} dispatcher exited ${result.status}: ${stderr.trim() || stdout.trim()}`);
  const output = stdout.trim();
  try { return JSON.parse(output); } catch { throw new Error(`${role} dispatcher returned invalid JSON: ${output}`); }
}

function source(ref) {
  return { ref, summary: "Synthetic isolated acceptance evidence.", origin: "curator" };
}

function currentProjectNode(store, projectId) {
  return store.query("graph_admin", { query: "", scope: "project", projectId, includeInactive: true, limit: 50 }).nodes
    .find((node) => node.kind === "bridge_record" && ["verified", "active"].includes(node.status));
}

function currentCoreNode(store) {
  return store.query("graph_admin", { query: "", scope: "core", includeInactive: true, limit: 50 }).nodes
    .find((node) => node.kind === "company_pattern" && ["verified", "active"].includes(node.status));
}

fs.mkdirSync(acceptanceRoot, { recursive: true });
let store;
const evidence = [];
const runs = [];
let accepted = false;
try {
  createAcceptanceRuntime();
  store = new FederatedGraphStore({ stateRoot: acceptanceRoot, legacyStateRoots: [], projectAccess });
  const socialA = store.createCandidate("fact_curator", { namespace: "private:social", kind: "project_fact", statement: "Project A permits reuse only after a specific project grant and independent Social plus Docs evidence.", source: source("synthetic-social-a"), confidence: 0.9 });
  const docsA = store.createCandidate("fact_curator", { namespace: "private:docs", kind: "document", statement: "Project A documentation independently confirms the scoped project-grant requirement.", source: source("synthetic-docs-a"), confidence: 0.9 });
  const docsB = store.createCandidate("fact_curator", { namespace: "private:docs", kind: "project_fact", statement: "Project B permits reuse only after a specific project grant and independent Docs plus Operator evidence.", source: source("synthetic-docs-b"), confidence: 0.9 });
  const operatorB = store.createCandidate("fact_curator", { namespace: "private:operator", kind: "outcome", statement: "Project B operation independently confirms the scoped project-grant requirement.", source: source("synthetic-operator-b"), confidence: 0.9 });
  for (const node of [socialA, docsA, docsB, operatorB]) {
    store.reviewNode("graph_validator", node.id, "verified", source("synthetic-fixture-validator"));
    evidence.push(node.id);
  }
  store.manageProjectShare("main", { projectId: "project-a", nodeIds: [socialA.id, docsA.id], action: "grant", reason: "Synthetic isolated acceptance only." });
  store.manageProjectShare("main", { projectId: "project-b", nodeIds: [docsB.id, operatorB.id], action: "grant", reason: "Synthetic isolated acceptance only." });
  const oldPack = store.packForSession("social", "agent:social:acceptance-old-session");
  store.close();
  store = undefined;

  runs.push(await run("bridge", "--project", "project-a"));
  runs.push(await run("validator"));
  store = new FederatedGraphStore({ stateRoot: acceptanceRoot, legacyStateRoots: [], projectAccess });
  assert.ok(currentProjectNode(store, "project-a"), "Bridge plus Validator must publish a verified project A record");
  store.close();
  store = undefined;

  runs.push(await run("bridge", "--project", "project-b"));
  runs.push(await run("validator"));
  store = new FederatedGraphStore({ stateRoot: acceptanceRoot, legacyStateRoots: [], projectAccess });
  assert.ok(currentProjectNode(store, "project-b"), "Bridge plus Validator must publish a verified project B record");
  store.close();
  store = undefined;

  runs.push(await run("company"));
  runs.push(await run("validator"));
  store = new FederatedGraphStore({ stateRoot: acceptanceRoot, legacyStateRoots: [], projectAccess });
  const core = currentCoreNode(store);
  assert.ok(core, "Company plus Validator must publish a verified core pattern");
  assert.equal(store.query("social", { query: "Project B", scope: "project", projectId: "project-b" }).nodes.length, 0, "Social must not read Project B");
  assert.ok(store.query("docs", { query: "Project A", scope: "project", projectId: "project-a" }).nodes.length > 0, "Docs must read its authorized Project A record");
  assert.ok(store.query("operator", { query: "Project B", scope: "project", projectId: "project-b" }).nodes.length > 0, "Operator must read its authorized Project B record");
  store.close();
  store = undefined;

  runs.push(await run("context", "--target", "social"));
  store = new FederatedGraphStore({ stateRoot: acceptanceRoot, legacyStateRoots: [], projectAccess });
  const oldAfter = store.packForSession("social", "agent:social:acceptance-old-session");
  const newSession = store.packForSession("social", "agent:social:acceptance-new-session");
  assert.equal(oldAfter.packId, oldPack.packId, "existing sessions keep their fixed Pack");
  assert.notEqual(newSession.packId, oldPack.packId, "new sessions receive the newly compiled Pack");
  assert.ok(newSession.version > oldPack.version, "new session must receive a newer Context Pack");
  const report = [
    "# Bridge And Company Acceptance",
    "",
    `- State root: ${acceptanceRoot}`,
    "- Evidence: synthetic only; no personal chats, production runtime events, or production graph data were read or written.",
    `- Pre-verified fixture evidence: ${evidence.length} private records.`,
    `- Independent Agent runs: ${runs.map((item) => item.role).join(", ")}`,
    "- Verified: project A and B Bridge records, Company core pattern, project ACL isolation, and fixed old/new Context Pack behavior.",
    "- Temporary runtime config was overwritten with a retired marker after completion; it contains no retained credentials.",
    "",
  ].join("\n");
  fs.writeFileSync(reportPath, report, "utf8");
  accepted = true;
  process.stdout.write(`${JSON.stringify({ status: "accepted", acceptanceRoot, reportPath, runs: runs.map((item) => item.role) })}\n`);
} finally {
  store?.close();
  if (fs.existsSync(acceptanceConfigPath)) fs.writeFileSync(acceptanceConfigPath, "{\n  \"retired\": true\n}\n", "utf8");
  if (!accepted && fs.existsSync(acceptanceRoot)) fs.rmSync(acceptanceRoot, { recursive: true, force: true });
}
