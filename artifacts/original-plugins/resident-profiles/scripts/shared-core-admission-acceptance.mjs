import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import { FederatedGraphStore } from "../dist/graph.js";

// Deterministic, isolated proof for the special shared-core user-knowledge
// admission lane. It does not access production graph data or raw chats.
const root = path.join("<DATA_ROOT>", `acceptance-shared-core-${new Date().toISOString().replace(/[:.]/g, "-")}`);
const stateRoot = path.join(root, "state");
const reportPath = path.join(root, "ACCEPTANCE.md");
let clock = new Date("2026-08-08T00:00:00.000Z");
const config = { stateRoot, legacyStateRoots: [], clock: () => clock };

const evidenceSource = {
  ref: "acceptance:shared-core-l1",
  summary: "Controlled direct user statement used only to verify shared-core admission.",
  origin: "historical_network",
  timeRange: "2026-08-08T00:00:00.000Z to 2026-08-08T00:05:00.000Z",
};
const proposalSource = {
  ref: "acceptance:shared-core-weaver",
  summary: "Controlled Weaver proposal derived from the bounded L1 evidence.",
  origin: "curator",
};
const common = {
  namespace: "shared:core",
  kind: "preference",
  assertion: "user_asserted",
  scope: "All front-end collaboration where a user-facing answer is delivered.",
  conditions: "The request does not specifically require code-level detail.",
  exceptions: "Give concrete technical detail when it is necessary to perform or verify the requested work.",
  confidence: 0.95,
  risk: "low",
  tags: ["agent:all", "domain:all", "acceptance"],
};

function expectRejected(label, operation) {
  assert.throws(operation, undefined, label);
}

fs.mkdirSync(root, { recursive: true });
let store;
try {
  store = new FederatedGraphStore(config);
  const evidence = store.retainEvidence("historical_importer", {
    ...common, statement: "Explain implemented work to the user in Chinese by stating practical effect, evidence, impact, and remaining risks instead of pasting large code blocks.", source: evidenceSource,
  }, "L1", "historical_network");

  const pending = store.createProposal("network_weaver", "node", {
    ...common, statement: "When explaining implemented work, use Chinese to state practical effect, evidence, impact, and remaining risks rather than large code blocks.", source: proposalSource,
  }, [evidence.id]);
  assert.equal(store.query("social", { query: "practical effect", scope: "core" }).nodes.length, 0, "a proposed shared fact must not be visible before review");
  assert.equal(store.contextSource("social").compilationInput.nodes.some((node) => node.statement.includes("practical effect")), false, "a proposed shared fact must not enter a Pack source");

  const decision = store.reviewProposal("network_validator", pending.id, "verified", {
    ref: "acceptance:shared-core-validator", summary: "Controlled independent Validator decision.",
  });
  assert.equal(decision.status, "accepted");
  const formal = store.db.prepare("SELECT namespace,kind,status FROM graph_nodes WHERE id=?").get(decision.formalId);
  assert.equal(formal?.namespace, "shared:core");
  assert.equal(formal?.kind, "preference");
  assert.equal(formal?.status, "verified");
  assert.equal(store.db.prepare("SELECT COUNT(*) AS count FROM graph_nodes WHERE namespace='shared:core'").get().count, 1, "shared knowledge must be stored once, not copied per Agent");

  const packs = [];
  for (const agentId of ["social", "operator", "docs"]) {
    const source = store.contextSource(agentId).compilationInput;
    assert.ok(source.nodes.some((node) => node.nodeId === decision.formalId), `${agentId} must receive the same relevant shared-core source node`);
    const result = store.publishContextPack("network_validator", agentId, {
      content: `Reviewed shared preference. Historical source time range: ${evidenceSource.timeRange}.`,
      sourceNodeIds: [decision.formalId],
      diffSummary: "Controlled shared-core admission acceptance.",
    });
    packs.push({ agentId, packId: result.packId, sourceNodeIds: store.inspectContextPack(agentId).sourceNodeIds });
  }
  assert.ok(packs.every((pack) => pack.sourceNodeIds.length === 1 && pack.sourceNodeIds[0] === decision.formalId), "all three Packs must cite the one formal shared node");

  const invalidSource = { ...evidenceSource, ref: "acceptance:invalid-l1" };
  const sensitiveEvidence = store.retainEvidence("historical_importer", {
    ...common, risk: "sensitive", statement: "Sensitive fixture that must never enter shared core.", source: invalidSource,
  }, "L1", "historical_network");
  expectRejected("sensitive shared evidence must be rejected", () => store.createProposal("network_weaver", "node", {
    ...common, statement: "Sensitive proposal.", source: proposalSource,
  }, [sensitiveEvidence.id]));
  const inferredEvidence = store.retainEvidence("historical_importer", {
    ...common, assertion: "inferred", statement: "Inferred fixture that must never enter shared core.", source: { ...invalidSource, ref: "acceptance:inferred-l1" },
  }, "L1", "historical_network");
  expectRejected("inferred shared evidence must be rejected", () => store.createProposal("network_weaver", "node", {
    ...common, statement: "Inferred proposal.", source: proposalSource,
  }, [inferredEvidence.id]));
  expectRejected("project facts cannot use the shared-core user lane", () => store.createProposal("network_weaver", "node", {
    ...common, kind: "project_fact", statement: "Project-only proposal.", source: proposalSource,
  }, [evidence.id]));
  expectRejected("a single-role tag cannot be passed off as shared knowledge", () => store.createProposal("network_weaver", "node", {
    ...common, tags: ["agent:social"], statement: "Private-domain proposal disguised as shared.", source: proposalSource,
  }, [evidence.id]));

  const expiring = store.createProposal("network_weaver", "node", {
    ...common, statement: "A valid-looking shared proposal deliberately left without a Validator decision.", source: proposalSource,
  }, [evidence.id]);
  clock = new Date(clock.getTime() + 49 * 60 * 60 * 1000);
  store.validationCheck();
  assert.equal(store.db.prepare("SELECT state FROM graph_proposals WHERE id=?").get(expiring.id).state, "expired", "unreviewed shared proposal must expire");
  assert.equal(store.db.prepare("SELECT COUNT(*) AS count FROM graph_nodes WHERE statement LIKE 'A valid-looking shared proposal%'").get().count, 0, "expired proposal must not create a formal node");

  fs.writeFileSync(reportPath, [
    "# Shared Core Admission Acceptance",
    "",
    `- Isolated state root: ${stateRoot}`,
    "- Used only synthetic, time-bounded L1 evidence; no production graph, ledger, raw chat, or external tool was accessed.",
    `- One retained evidence record -> Weaver proposal ${pending.id} -> Validator accepted formal shared-core node ${decision.formalId}.`,
    `- The same one node is cited by Social, Operator, and Docs Packs: ${packs.map((pack) => `${pack.agentId}:${pack.packId}`).join(", ")}.`,
    "- Rejected: sensitive evidence, inferred evidence, project_fact, and a single-role proposal.",
    `- Proposal ${expiring.id} expired after 48 hours and created no formal graph node or Pack source.`,
  ].join("\n"), "utf8");
  process.stdout.write(`${JSON.stringify({ status: "accepted", root, reportPath, formalId: decision.formalId, packs, expiredProposalId: expiring.id })}\n`);
} finally {
  store?.close();
}
