import assert from "node:assert/strict";
import { mkdtemp, mkdir, rm, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import { dirname, join } from "node:path";
import test from "node:test";
import { FederatedGraphStore } from "./graph.js";

async function writeJsonl(file: string, rows: unknown[]) {
  await mkdir(dirname(file), { recursive: true });
  await writeFile(file, rows.map((row) => JSON.stringify(row)).join("\n") + "\n", "utf8");
}

test("historical L1-L5 import remains retained evidence and never enters the formal graph or a Pack", async () => {
  const stateRoot = await mkdtemp(join(tmpdir(), "historical-evidence-state-"));
  const sourceRoot = await mkdtemp(join(tmpdir(), "historical-evidence-source-"));
  const projection = join(sourceRoot, "network", "reviewed-v10-evidence-first");
  let store: FederatedGraphStore | undefined;
  try {
    await writeJsonl(join(projection, "evidence", "L1-social-evidence.jsonl"), [{
      id: "social-l1-1", layer: "L1-social", domain: "social_timeline", source: "wechat_direct",
      kind: "user_fact", statement: "Sans directly stated a social boundary.", attribution: "sans_direct", confidence: 0.8,
    }]);
    await writeJsonl(join(projection, "stages", "L2-agent-spec.jsonl"), [{
      id: "l2-1", stage: "sourced-L2-semantic-v1", partition: "agent_spec",
      candidateStatements: "The user repeatedly requires narrow, reversible scope.",
    }]);
    await writeJsonl(join(projection, "stages", "L3-agent-spec.jsonl"), [{
      id: "l3-1", stage: "sourced-L3-mechanism-v1", partition: "agent_spec",
      mechanismStatement: "The repeated scope rule may reduce accidental external impact.",
    }]);
    await writeJsonl(join(projection, "stages", "L4-web-profile.jsonl"), [{
      id: "l4-1", stage: "sourced-L4", partition: "web_profile", description: "Candidate user working-style description.",
    }]);
    await writeJsonl(join(projection, "stages", "L5-agent-spec.jsonl"), [{
      id: "l5-1", stage: "sourced-L5", partition: "agent_spec", rule: "Keep a proposal inactive until its validation gate passes.",
    }]);

    store = new FederatedGraphStore({ stateRoot, legacyStateRoots: [], initializePacks: false });
    const preview = store.importHistoricalNetwork(sourceRoot, { dryRun: true });
    assert.equal(preview.parsed, 5);
    const first = store.importHistoricalNetwork(sourceRoot);
    assert.equal(first.imported, 5);
    assert.equal(store.db.prepare("SELECT COUNT(*) AS count FROM graph_evidence_records").get()?.count, 5);
    assert.equal(store.db.prepare("SELECT COUNT(*) AS count FROM graph_nodes").get()?.count, 0, "historical evidence must not create formal graph nodes");
    assert.equal(store.contextSource("social").compilationInput.nodes.length, 0, "retained evidence must not enter a Pack");

    const gaps = store.reconcileHistoricalGapRegister("social").gaps;
    const socialPreferenceGap = gaps.find((gap) => gap.gapType === "social.preferences_boundaries");
    assert.equal(socialPreferenceGap?.state, "awaiting_weaving");
    assert.equal(socialPreferenceGap?.evidence.evidence.historical, 1);
    const packet = store.historicalGapPacket("social", 0, 8, socialPreferenceGap?.gapId);
    assert.equal(packet.evidence.length, 1);
    assert.equal(packet.evidence[0]?.historicalStage, "L1");
    assert.match(packet.constraints, /retained evidence/);

    const repeat = store.importHistoricalNetwork(sourceRoot);
    assert.equal(repeat.imported, 0);
    assert.equal(repeat.skipped, 5);
  } finally {
    store?.close();
    await rm(stateRoot, { recursive: true, force: true });
    await rm(sourceRoot, { recursive: true, force: true });
  }
});

test("historical evidence provenance backfill repairs evidence-first rows from existing source snapshots only", async () => {
  const stateRoot = await mkdtemp(join(tmpdir(), "historical-provenance-state-"));
  const sourceRoot = await mkdtemp(join(tmpdir(), "historical-provenance-source-"));
  const projection = join(sourceRoot, "network", "reviewed-v10-evidence-first");
  let store: FederatedGraphStore | undefined;
  try {
    await writeJsonl(join(projection, "evidence", "L1-web-evidence.jsonl"), [{
      id: "web-l1-1", layer: "L1", domain: "web_ai_dialogue", candidateKind: "communication_preference",
      statement: "The user requested Chinese answers for this bounded web session.",
      scope: "One web session.", exclusions: "Does not imply every task uses the same format.",
      evidence: { source: "fixture", sessionId: "session-1", userMessageIndices: [2] },
    }]);
    await writeJsonl(join(sourceRoot, "source-snapshots", "sourced-v1", "web-ai", "fixture.jsonl"), [{
      source: "fixture", session_id: "session-1", start_iso: "2026-01-02T03:04:05.000Z", end_ts: 1767326706,
    }]);
    store = new FederatedGraphStore({ stateRoot, legacyStateRoots: [], initializePacks: false });
    assert.equal(store.importHistoricalNetwork(sourceRoot).imported, 1);
    const imported = store.db.prepare("SELECT id,source FROM graph_evidence_records").get() as { id: string; source: string } | undefined;
    assert.ok(imported);
    assert.match(JSON.parse(imported.source).timeRange, /2026-01-02T03:04:05.000Z/);

    // Simulate an already-imported pre-fix evidence row whose source range was
    // omitted. The repair may only merge metadata found in the existing source
    // snapshot; it creates no formal graph record.
    store.db.prepare("UPDATE graph_evidence_records SET source=? WHERE id=?").run(JSON.stringify({ ref: "historical:evidence/L1-web-evidence.jsonl#web-l1-1", summary: "legacy source", origin: "historical_network" }), imported.id);
    const preview = store.backfillHistoricalSourceProvenance(sourceRoot, { dryRun: true });
    assert.equal(preview.enriched, 1);
    assert.equal(store.backfillHistoricalSourceProvenance(sourceRoot).enriched, 1);
    const repairedRow = store.db.prepare("SELECT source FROM graph_evidence_records WHERE id=?").get(imported.id) as { source: string } | undefined;
    assert.ok(repairedRow);
    const repaired = JSON.parse(repairedRow.source);
    assert.match(repaired.timeRange, /2026-01-02T03:04:05.000Z/);
    const formalCount = store.db.prepare("SELECT COUNT(*) AS count FROM graph_nodes").get() as { count: number } | undefined;
    assert.equal(formalCount?.count, 0);
  } finally {
    store?.close();
    await rm(stateRoot, { recursive: true, force: true });
    await rm(sourceRoot, { recursive: true, force: true });
  }
});

test("only a Validator-accepted proposal creates a formal fact and makes it Pack-eligible", async () => {
  const stateRoot = await mkdtemp(join(tmpdir(), "proposal-formalization-state-"));
  let store: FederatedGraphStore | undefined;
  try {
    store = new FederatedGraphStore({ stateRoot, legacyStateRoots: [], initializePacks: false });
    const evidence = store.retainEvidence("network_weaver", {
      namespace: "private:social", kind: "user_fact", assertion: "user_asserted",
      statement: "The user asked that social queries default to the narrow current object.",
      source: { ref: "historical:test-social-boundary", summary: "Bounded direct historical user statement.", origin: "historical_network", timeRange: "2026-01-01T00:00:00.000Z" },
      scope: "Social queries", conditions: "A current explicit object exists", exceptions: "Explicit all-account authorization", confidence: 0.9,
    }, "L1", "historical_network");
    const proposal = store.createProposal("network_weaver", "node", {
      namespace: "private:social", kind: "user_fact", assertion: "user_asserted",
      statement: "For a social query, bind a default to the current explicit object rather than widening its scope.",
      source: { ref: "weaver:test-social-boundary", summary: "Narrow role-relevant proposal from cited L1 evidence.", origin: "curator" },
      scope: "Social query scope", conditions: "The user did not explicitly authorize a broader account-wide scope", exceptions: "Explicit all-account authorization", confidence: 0.85,
    }, [evidence.id]);

    assert.equal(store.db.prepare("SELECT COUNT(*) AS count FROM graph_nodes").get()?.count, 0, "a proposal is not a formal node");
    assert.equal(store.contextSource("social").compilationInput.nodes.length, 0, "a pending proposal is not Pack input");
    const gap = store.reconcileHistoricalGapRegister("social").gaps.find((entry) => entry.gapType === "social.preferences_boundaries");
    assert.equal(gap?.state, "awaiting_validation");
    const validation = store.historicalGapValidationPacket("social", gap!.gapId);
    assert.deepEqual(validation.proposals.map((entry) => entry.id), [proposal.id]);
    assert.deepEqual(validation.supportingEvidence.map((entry) => entry.id), [evidence.id]);

    const decision = store.reviewProposal("network_validator", proposal.id, "verified", {
      ref: "validator:test-social-boundary", summary: "L1 provenance, scope, conditions and exception are sufficient for this low-risk factual rule.",
    }, "Accepted as a scoped social preference.");
    assert.equal(decision.status, "accepted");
    assert.ok(decision.formalId);
    assert.equal(store.db.prepare("SELECT state FROM graph_proposals WHERE id=?").get(proposal.id)?.state, "accepted");
    assert.equal(store.db.prepare("SELECT status FROM graph_nodes WHERE id=?").get(decision.formalId)?.status, "verified");
    assert.equal(store.db.prepare("SELECT COUNT(*) AS count FROM graph_formal_evidence_links WHERE formal_id=? AND evidence_id=?").get(decision.formalId, evidence.id)?.count, 1);
    assert.equal(store.contextSource("social").compilationInput.nodes.some((node: any) => node.nodeId === decision.formalId), true);
  } finally {
    store?.close();
    await rm(stateRoot, { recursive: true, force: true });
  }
});

test("a rejected or suspended proposal never creates a formal node, edge, embedding, or Pack source", async () => {
  const stateRoot = await mkdtemp(join(tmpdir(), "proposal-rejection-state-"));
  let store: FederatedGraphStore | undefined;
  try {
    store = new FederatedGraphStore({ stateRoot, legacyStateRoots: [], initializePacks: false });
    const evidence = store.retainEvidence("network_weaver", {
      namespace: "private:docs", kind: "spec", assertion: "observed",
      statement: "One historical message mentioned a document formatting preference.",
      source: { ref: "historical:test-insufficient", summary: "Single bounded observation.", origin: "historical_network", timeRange: "2026-01-01T00:00:00.000Z" },
      scope: "One historical document", confidence: 0.3,
    }, "L1", "historical_network");
    const proposal = store.createProposal("network_weaver", "node", {
      namespace: "private:docs", kind: "preference", assertion: "inferred",
      statement: "Always use a particular document formatting style.",
      source: { ref: "weaver:test-insufficient", summary: "Over-broad proposal from one observation.", origin: "curator" },
      scope: "All documents", confidence: 0.3,
    }, [evidence.id]);
    store.reviewProposal("network_validator", proposal.id, "suspended", {
      ref: "validator:test-insufficient", summary: "One observation does not establish a durable global preference.",
    }, "Insufficient evidence and over-broad scope.");
    assert.equal(store.db.prepare("SELECT COUNT(*) AS count FROM graph_nodes").get()?.count, 0);
    assert.equal(store.db.prepare("SELECT COUNT(*) AS count FROM graph_edges").get()?.count, 0);
    assert.equal(store.db.prepare("SELECT COUNT(*) AS count FROM graph_embeddings").get()?.count, 0);
    assert.equal(store.contextSource("docs").compilationInput.nodes.length, 0);
    assert.equal(store.db.prepare("SELECT state FROM graph_proposals WHERE id=?").get(proposal.id)?.state, "suspended");
  } finally {
    store?.close();
    await rm(stateRoot, { recursive: true, force: true });
  }
});

test("raw-review imports are retained evidence, idempotent, and reject secrets", async () => {
  const stateRoot = await mkdtemp(join(tmpdir(), "raw-review-evidence-state-"));
  const sourceRoot = await mkdtemp(join(tmpdir(), "raw-review-evidence-source-"));
  const reviewFile = join(sourceRoot, "review.json");
  let store: FederatedGraphStore | undefined;
  try {
    await writeFile(reviewFile, "{}", "utf8");
    store = new FederatedGraphStore({ stateRoot, legacyStateRoots: [], initializePacks: false });
    const entry = {
      recordId: "review:1", namespace: "private:operator", kind: "spec", assertion: "user_asserted",
      statement: "The user requires a bounded dry-run before a production change.",
      source: { ref: "raw-agent:session-a#user:3", summary: "Direct user requirement in the reviewed raw session.", locator: "session-a:record:19" },
      scope: "Production configuration changes", conditions: "A change can affect persistent state", exceptions: "Read-only inspection", confidence: 0.8,
    };
    assert.equal(store.importRawReviewCandidates(reviewFile, [entry]).imported, 1);
    assert.equal(store.importRawReviewCandidates(reviewFile, [entry]).skipped, 1);
    assert.deepEqual(store.rawReviewImportStatus(reviewFile).records, [{ namespace: "private:operator", state: "retained_evidence", count: 1 }]);
    assert.equal(store.db.prepare("SELECT COUNT(*) AS count FROM graph_nodes").get()?.count, 0);
    const unsafe = store.importRawReviewCandidates(reviewFile, [{ ...entry, recordId: "unsafe", statement: "api_key=<REDACTED>" }]);
    assert.equal(unsafe.imported, 0);
    assert.equal(unsafe.failures[0]?.reason, "sensitive_material_rejected");
  } finally {
    store?.close();
    await rm(stateRoot, { recursive: true, force: true });
    await rm(sourceRoot, { recursive: true, force: true });
  }
});
