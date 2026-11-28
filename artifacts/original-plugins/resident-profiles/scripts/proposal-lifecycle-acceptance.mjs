import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import { FederatedGraphStore } from "../dist/graph.js";

// Deterministic, disposable proof for the three-layer admission lifecycle.
// It reads no production data and leaves a compact audit report on D:.
const root = path.join("<DATA_ROOT>", "acceptance-proposal-lifecycle-" + new Date().toISOString().replace(/[:.]/g, "-"));
const stateRoot = path.join(root, "state");
const legacyRoot = path.join(root, "legacy");
const reportPath = path.join(root, "ACCEPTANCE.md");
let clock = new Date("2026-08-08T00:00:00.000Z");
const config = { stateRoot, legacyStateRoots: [legacyRoot], clock: () => clock };

fs.mkdirSync(path.join(legacyRoot, "social", "memory"), { recursive: true });
fs.writeFileSync(path.join(legacyRoot, "social", "memory", "nodes.json"), JSON.stringify([{
  id: "legacy-social-source",
  kind: "preference",
  statement: "Legacy source says the user prefers concise Chinese explanations.",
  source: { ref: "legacy:test", summary: "controlled legacy source" },
  confidence: 0.7,
}]), "utf8");
fs.writeFileSync(path.join(legacyRoot, "social", "memory", "edges.json"), "[]", "utf8");

let store;
try {
  store = new FederatedGraphStore(config);
  const evidence = store.db.prepare("SELECT id,state FROM graph_evidence_records WHERE namespace='private:social'").all();
  assert.equal(evidence.length, 1, "legacy source must be retained as evidence");
  assert.equal(evidence[0].state, "retained");
  assert.equal(store.db.prepare("SELECT COUNT(*) AS n FROM graph_nodes WHERE status='candidate'").get().n, 0, "legacy source must not recreate a formal candidate node");
  assert.equal(store.query("social", { query: "concise Chinese explanations" }).nodes.length, 0, "retained evidence must not enter frontend graph_query");

  const expired = store.createProposal("network_weaver", "node", {
    namespace: "private:social", kind: "preference", statement: "A proposal that deliberately receives no Validator decision.",
    assertion: "observed", source: { ref: "acceptance:expiry", summary: "controlled proposal lifecycle fixture", origin: "curator" },
    confidence: 0.6,
  }, [evidence[0].id]);
  clock = new Date(clock.getTime() + 49 * 60 * 60 * 1000);
  const expiry = store.validationCheck();
  assert.equal(expiry.expiredProposalCount, 1, "overdue proposal must reach an explicit terminal state");
  assert.equal(store.db.prepare("SELECT state FROM graph_proposals WHERE id=?").get(expired.id).state, "expired");
  assert.equal(store.db.prepare("SELECT COUNT(*) AS n FROM graph_nodes").get().n, 0, "expiry must not create a formal graph record");

  const accepted = store.createProposal("network_weaver", "node", {
    namespace: "private:social", kind: "preference", statement: "A role-relevant evidence-backed proposal that receives a Validator decision.",
    assertion: "observed", source: { ref: "acceptance:accepted", summary: "controlled proposal lifecycle fixture", origin: "curator" },
    confidence: 0.8,
  }, [evidence[0].id]);
  const decision = store.reviewProposal("network_validator", accepted.id, "verified", {
    ref: "acceptance:validator", summary: "Controlled independent Validator decision.",
  });
  assert.equal(decision.status, "accepted");
  assert.equal(store.db.prepare("SELECT status FROM graph_nodes WHERE id=?").get(decision.formalId).status, "verified");
  assert.equal(store.db.prepare("SELECT COUNT(*) AS n FROM graph_formal_evidence_links WHERE proposal_id=?").get(accepted.id).n, 1, "accepted formal record must retain its evidence link");

  fs.writeFileSync(reportPath, [
    "# Proposal Lifecycle Acceptance",
    "",
    "- Isolated state root: " + stateRoot,
    "- Legacy source was retained as evidence, created no formal candidate node, and remained invisible to frontend graph_query.",
    "- Overdue proposal: " + expired.id + " -> expired after 48 hours; no formal record created.",
    "- Independently reviewed proposal: " + accepted.id + " -> accepted formal record " + decision.formalId + " with one evidence link.",
  ].join("\\n"), "utf8");
  process.stdout.write(JSON.stringify({ status: "accepted", root, reportPath, expiredProposalId: expired.id, acceptedProposalId: accepted.id, formalId: decision.formalId }) + "\\n");
} finally {
  store?.close();
}
