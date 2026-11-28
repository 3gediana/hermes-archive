import assert from "node:assert/strict";
import { spawn } from "node:child_process";
import fs from "node:fs";
import path from "node:path";
import { pathToFileURL } from "node:url";

const dist = path.resolve("dist/index.js");
if (!fs.existsSync(dist)) throw new Error(`build output is missing: ${dist}`);
const plugin = await import(pathToFileURL(dist).href);
const graphModule = await import(pathToFileURL(path.resolve("dist/graph.js")).href);
const evalRoot = "<DATA_ROOT>";
fs.mkdirSync(evalRoot, { recursive: true });
const root = fs.mkdtempSync(path.join(evalRoot, "eval-smoke-"));
const config = {
  stateRoot: root,
  legacyStateRoots: [],
  python: "python-test",
  projectAccess: { social: ["smoke-project-a"], docs: ["smoke-project-a", "smoke-project-b"], operator: ["smoke-project-b"] },
};

const expect = (condition, message) => assert.equal(Boolean(condition), true, message);
const names = (agent, context = {}) => (plugin.toolsForAgent(agent, config, context) ?? []).map((tool) => tool.name);
const source = (ref) => ({ ref, summary: "Synthetic smoke evidence.", origin: "curator" });
function cleanupAfterExit(target) {
  const cleanup = "const fs=require('node:fs');const target=process.argv[1];setTimeout(()=>fs.rmSync(target,{recursive:true,force:true,maxRetries:5,retryDelay:100}),500);";
  spawn(process.execPath, ["-e", cleanup, target], { detached: true, stdio: "ignore", windowsHide: true }).unref();
}

try {
  const socialTools = names("social");
  const operatorTools = names("operator");
  const docsTools = names("docs");
  expect(socialTools.includes("social_wechat") && socialTools.includes("graph_query") && !socialTools.includes("curator_submit_candidate"), "Social must be business-read plus graph-read only");
  expect(operatorTools.includes("operator_computer") && operatorTools.includes("graph_query") && !operatorTools.includes("social_wechat"), "Operator domain isolation failed");
  expect(docsTools.includes("docs_read") && !docsTools.includes("operator_computer") && !docsTools.includes("curator_submit_candidate"), "Docs domain isolation failed");
  assert.deepEqual(names("bridge_curator"), ["bridge_submit_record"]);
  assert.deepEqual(names("company_curator"), ["company_submit_pattern"]);
  expect(names("main", { senderIsOwner: true }).includes("graph_manage_project_share"), "user administrator share authorization is missing");

  const store = new graphModule.FederatedGraphStore(config);
  const socialA = store.createCandidate("fact_curator", { namespace: "private:social", kind: "project_fact", statement: "Project A requires explicit authorization.", source: source("social-a"), confidence: 0.9 });
  const docsA = store.createCandidate("fact_curator", { namespace: "private:docs", kind: "document", statement: "Project A documentation confirms authorization.", source: source("docs-a"), confidence: 0.9 });
  const docsB = store.createCandidate("fact_curator", { namespace: "private:docs", kind: "project_fact", statement: "Project B requires explicit authorization.", source: source("docs-b"), confidence: 0.9 });
  const operatorB = store.createCandidate("fact_curator", { namespace: "private:operator", kind: "outcome", statement: "Project B operation confirms authorization.", source: source("operator-b"), confidence: 0.9 });
  for (const node of [socialA, docsA, docsB, operatorB]) store.reviewNode("graph_validator", node.id, "verified", source("validator"));
  assert.throws(() => store.createCandidate("fact_curator", { namespace: "shared:core", kind: "company_pattern", statement: "Unsafe direct sharing.", source: source("unsafe") }), /only Bridge and Company/);
  store.manageProjectShare("main", { projectId: "smoke-project-a", nodeIds: [socialA.id, docsA.id], action: "grant", reason: "Synthetic smoke only." });
  store.manageProjectShare("main", { projectId: "smoke-project-b", nodeIds: [docsB.id, operatorB.id], action: "grant", reason: "Synthetic smoke only." });
  const bridgeA = store.createCandidate("bridge_curator", { namespace: "shared:project:smoke-project-a", kind: "bridge_record", statement: "Project A uses approved cross-domain evidence.", source: source("bridge-a"), scope: "smoke-project-a", conditions: "Both authorized participants agree.", exceptions: "No private transcript is shared.", confidence: 0.8, evidenceNodeIds: [socialA.id, docsA.id] });
  const bridgeB = store.createCandidate("bridge_curator", { namespace: "shared:project:smoke-project-b", kind: "bridge_record", statement: "Project B uses approved cross-domain evidence.", source: source("bridge-b"), scope: "smoke-project-b", conditions: "Both authorized participants agree.", exceptions: "No private transcript is shared.", confidence: 0.8, evidenceNodeIds: [docsB.id, operatorB.id] });
  const review = store.validationPacket();
  assert.equal(review.supporting_evidence.nodes.length, 4, "Validator must receive cited evidence nodes");
  assert.equal(review.supporting_evidence.project_share_grants.length, 4, "Validator must receive project grants");
  store.reviewNode("graph_validator", bridgeA.id, "verified", source("bridge-review-a"));
  store.reviewNode("graph_validator", bridgeB.id, "verified", source("bridge-review-b"));
  const core = store.createCandidate("company_curator", { namespace: "shared:core", kind: "company_pattern", statement: "Reusable sharing requires evidence and authorization.", source: source("company"), scope: "configured projects", conditions: "Two reviewed projects support the pattern.", exceptions: "Semantic similarity alone is insufficient.", confidence: 0.8, evidenceNodeIds: [bridgeA.id, bridgeB.id] });
  store.reviewNode("graph_validator", core.id, "verified", source("company-review"));
  expect(store.query("social", { query: "Project B", scope: "project", projectId: "smoke-project-b" }).nodes.length === 0, "unauthorized project must not leak to Social");
  expect(store.query("docs", { query: "Project A", scope: "project", projectId: "smoke-project-a" }).nodes.some((node) => node.id === bridgeA.id), "authorized project evidence is missing");
  expect(store.query("social", { query: "authorization", scope: "own" }).nodes.some((node) => node.id === socialA.id), "own-domain retrieval missed expected evidence");
  const oldPack = store.packForSession("social", "agent:social:smoke-old");
  const published = store.publishContextPack("context_compiler", "social", { content: "<agent-context-pack>Use approved Project A context only.</agent-context-pack>", sourceNodeIds: [socialA.id, bridgeA.id, core.id], diffSummary: "Synthetic smoke Pack." });
  assert.equal(store.packForSession("social", "agent:social:smoke-old").packId, oldPack.packId, "old session Pack changed in place");
  assert.equal(store.packForSession("social", "agent:social:smoke-new").packId, published.packId, "new session did not receive new Pack");
  store.close();

  const handlers = new Map();
  plugin.default.register({ pluginConfig: config, registerTool() {}, on(name, handler) { handlers.set(name, handler); }, logger: { warn(message) { throw new Error(message); } } });
  await handlers.get("after_tool_call")?.({ toolName: "social_wechat", result: { ok: true }, runId: "smoke-test", durationMs: 1 }, { agentId: "social", sessionKey: "agent:social:test-smoke-isolation" });
  const isolated = new graphModule.FederatedGraphStore(config);
  assert.equal(isolated.runtimeBatch("social", 0, 10).events.length, 0, "test session entered the Curator ledger");
  assert.equal(isolated.sessionPackBindingCount("social"), 2, "test session created a Context Pack binding");
  isolated.close();

  console.log(JSON.stringify({
    ok: true,
    checks: { frontendReadOnly: true, roleIsolation: true, projectAcl: true, bridgeAndCompany: true, validatorEvidence: true, fixedContextPacks: true, testIsolation: true },
    metrics: {
      synthetic_retrieval_accuracy: "2/2",
      scope_expansion_error_rate: "0/1",
      unauthorized_shared_write_acceptance: "0/1",
      in_flight_pack_mutation_rate: "0/1",
      test_session_ledger_leak_rate: "0/1",
      notes: "Synthetic safety gate only. Production correction, rollback, growth, and model-cost rates require live denominators and are reported as unknown until events exist.",
    },
  }));
} finally {
  cleanupAfterExit(root);
}
