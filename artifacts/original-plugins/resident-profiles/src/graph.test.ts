// @ts-nocheck
import assert from "node:assert/strict";
import * as fs from "node:fs";
import { mkdtemp, rm } from "node:fs/promises";
import { tmpdir } from "node:os";
import { join } from "node:path";
import test from "node:test";
import { FederatedGraphStore, GRAPH_EDGE_TYPES } from "./graph.js";
import { discoverAgentProfiles } from "./agent-profiles.js";

test("federated graph preserves isolation, review states, corrections, and fixed Context Packs", async () => {
  const stateRoot = await mkdtemp(join(tmpdir(), "federated-graph-"));
  const legacyRoot = await mkdtemp(join(tmpdir(), "legacy-graph-"));
  let store: FederatedGraphStore | undefined;
  try {
    const legacyMemory = join(legacyRoot, "social", "memory");
    fs.mkdirSync(legacyMemory, { recursive: true });
    fs.writeFileSync(join(legacyMemory, "nodes.json"), JSON.stringify([{ id: "legacy-rule", kind: "tool_knowledge", statement: "hydrate_group refreshes QQ", confidence: 0.8, source: { ref: "legacy", group: "legacy" } }]), "utf8");
    fs.writeFileSync(join(legacyMemory, "edges.json"), "[]", "utf8");
    store = new FederatedGraphStore({ stateRoot, legacyStateRoots: [legacyRoot], projectAccess: { social: ["ai-infra"] } });
    const graph = store;
    const imported = store.query("social", { query: "hydrate" });
    assert.equal(imported.nodes.length, 0, "legacy records are imported as candidates and cannot influence a frontend");
    const candidate = store.createCandidate("network_weaver", {
      namespace: "private:social", kind: "strategy", statement: "hydrate_group is a read-only local archive query and never synchronizes QQ.",
      assertion: "observed", source: { ref: "<DATA_ROOT>", summary: "The implementation opens the local archive and calls query_recent." },
      scope: "QQ group history", confidence: 0.95, tags: ["qq", "hydrate_group", "read_only"],
    });
    const reviewed = store.reviewProposal("network_validator", candidate.id, "active", { ref: "source-code", summary: "Verified against the implementation and regression test." });
    const nodeId = reviewed.formalId;
    const social = store.query("social", { object: "hydrate_group", scope: "own", timeBasis: "updated", relationshipDepth: 1 });
    assert.equal(social.nodes.length, 1);
    assert.equal(store.query("operator", { query: "hydrate_group" }).nodes.length, 0, "private Social knowledge cannot leak to Operator");
    assert.equal(store.query("main", { query: "hydrate_group" }).nodes.length, 0, "Main cannot read private Social knowledge without user administration");
    const operatorCandidate = store.createCandidate("network_weaver", {
      namespace: "private:operator", kind: "tool_knowledge", statement: "Operator-local tool capability candidate.", source: { ref: "test", summary: "must not bridge directly" },
    });
    const crossEdge = graph.createCandidateEdge("network_weaver", {
      namespace: "private:social", from: nodeId, to: operatorCandidate.id, type: "related_to", source: { ref: "test", summary: "must fail" },
    });
    assert.throws(() => store.reviewProposal("network_validator", crossEdge.id, "active", { ref: "test", summary: "must fail" }), /cross-namespace edges|edge endpoints/);
    const check = store.contextCheck("social");
    assert.equal(check.fire, true);
    const published = store.publishContextPack("context_compiler", "social", {
      content: "<agent-context-pack>Use hydrate_group only as a local read. Verify freshness before answering.</agent-context-pack>",
      sourceNodeIds: [nodeId], diffSummary: "Initial verified QQ guidance.",
    });
    const first = store.packForSession("social", "agent:social:fixed");
    assert.equal(first.packId, published.packId);
    store.manageNode("main", nodeId, "correct", "User clarified that only the current AI Infra group should be synchronized.", {
      statement: "A requested default incremental sync applies only to the explicitly named AI Infra group, never the whole QQ account.",
      source: { ref: "user-correction", summary: "User corrected the intended scope." },
    });
    const sameSession = store.packForSession("social", "agent:social:fixed");
    assert.equal(sameSession.packId, first.packId, "an in-flight session keeps its Pack version");
    const history = store.inspectNode(nodeId);
    assert.equal(history.node.status, "superseded");
    assert.ok(history.history.some((event) => event.type === "node.corrected"));
  } finally {
    store?.close();
    await rm(stateRoot, { recursive: true, force: true });
    await rm(legacyRoot, { recursive: true, force: true });
  }
});

    test("a session binds a persisted fallback Pack before compilation and refreshes it after v1 is published", async () => {
  const stateRoot = await mkdtemp(join(tmpdir(), "federated-pack-binding-"));
  let store: FederatedGraphStore | undefined;
  try {
    store = new FederatedGraphStore({ stateRoot, legacyStateRoots: [] });
    const oldSession = store.packForSession("social", "agent:social:before-compile");
    assert.equal(oldSession.version, 0);
    assert.notEqual(oldSession.packId, "fallback", "the fallback Pack is a stored, auditable version");
    const baseline = store.query("social", { query: "", limit: 1 });
    const candidate = store.createCandidate("network_weaver", {
      namespace: "private:social", kind: "strategy", statement: "The named group is the only default incremental synchronization target.",
      source: { ref: "acceptance-event", summary: "Controlled acceptance evidence." }, confidence: 0.95,
    });
    const reviewed = store.reviewProposal("network_validator", candidate.id, "verified", { ref: "acceptance-validation", summary: "Approved for the Social Context Pack." });
    const nodeId = reviewed.formalId;
    assert.throws(() => store.publishContextPack("context_compiler", "social", {
      content: "<agent-context-pack>Empty-source Pack must not replace approved evidence.</agent-context-pack>", sourceNodeIds: [], diffSummary: "Rejected empty-source publication.",
    }), /must cite at least one approved source node/);
    const hostBound = store.publishContextPack("context_compiler", "social", {
      content: "<agent-context-pack agent=\"social\">The host binds the approved evidence packet without requiring the compiler to echo opaque source IDs.</agent-context-pack>", diffSummary: "Host-bound source provenance.",
    });
    assert.deepEqual(store.inspectContextPack("social").sourceNodeIds, [nodeId]);
    assert.equal(hostBound.version, 1);
    const published = store.publishContextPack("context_compiler", "social", {
      content: "<agent-context-pack agent=\"social\">Keep default incremental synchronization scoped to the explicitly named group.</agent-context-pack>",
      sourceNodeIds: [nodeId], diffSummary: "Added verified target-scope guidance.",
    });
    const oldSessionAfterPublish = store.packForSession("social", "agent:social:before-compile");
    const newSession = store.packForSession("social", "agent:social:after-compile");
    assert.equal(oldSessionAfterPublish.packId, published.packId, "an in-flight session refreshes to the latest compiled Pack");
    assert.equal(newSession.packId, published.packId, "the next session receives the compiled Pack");
    assert.equal(newSession.version, 2);
    assert.ok(baseline.as_of_seq < store.query("social", { query: "", limit: 1 }).as_of_seq);
  } finally { store?.close(); await rm(stateRoot, { recursive: true, force: true }); }
});

test("Context Pack compilation contract preserves the exact time range of historical evidence", async () => {
  const stateRoot = await mkdtemp(join(tmpdir(), "federated-pack-time-range-"));
  let store: FederatedGraphStore | undefined;
  try {
    store = new FederatedGraphStore({ stateRoot, legacyStateRoots: [] });
    const candidate = store.createCandidate("network_weaver", {
      namespace: "private:social", kind: "entity", statement: "A historical contact fact has a bounded observation window.",
      source: { ref: "historical:evidence/L1-social-evidence.jsonl#fixture", summary: "Historical L1 fixture.", origin: "historical_network", timeRange: "2025-01-01T00:00:00.000Z to 2025-01-02T00:00:00.000Z" },
    });
    const reviewed = store.reviewProposal("network_validator", candidate.id, "verified", { ref: "test:review", summary: "Verified historical fixture." });
    const nodeId = reviewed.formalId;
    assert.match(store.contextSource("social").compilationInput.constraints, /historical time range/, "the compiler contract requires preserving the exact historical time range");
    const published = store.publishContextPack("context_compiler", "social", {
      content: "<agent-context-pack>Historical contact fact observed during 2025-01-01T00:00:00.000Z to 2025-01-02T00:00:00.000Z.</agent-context-pack>", sourceNodeIds: [nodeId], diffSummary: "Historical fact with preserved time range.",
    });
    assert.ok(published.packId);
  } finally { store?.close(); await rm(stateRoot, { recursive: true, force: true }); }
});

test("quality metrics expose auditable counters and never invent missing quality rates", async () => {
  const stateRoot = await mkdtemp(join(tmpdir(), "federated-quality-metrics-"));
  let store: FederatedGraphStore | undefined;
  try {
    store = new FederatedGraphStore({ stateRoot, legacyStateRoots: [] });
    const candidate = store.createCandidate("network_weaver", {
      namespace: "private:social", kind: "strategy", statement: "A narrow test candidate for metrics.",
      source: { ref: "metrics-fixture", summary: "Synthetic metrics fixture." }, confidence: 0.7,
    });
    store.captureRuntimeEvent("social", "task_completed", { sessionKey: "agent:social:metrics-visible", success: true });
    store.captureRuntimeEvent("social", "task_completed", { sessionKey: "agent:social:test-metrics-excluded", success: true });
    store.excludeRuntimeSessions(["agent:social:test-metrics-excluded"]);
        const metrics = store.qualityMetrics();
        assert.equal(metrics.graph.candidate_nodes, 0, "new work never enters candidate status after proposal migration");
        assert.equal(metrics.graph.current_candidate_nodes, 0);
        assert.equal(metrics.graph.quarantined_preactivation_candidate_nodes, 0);
    assert.equal(metrics.runtime_ledger.curator_visible_events, 1);
    assert.equal(metrics.runtime_ledger.excluded_session_refs, 1);
    assert.equal(metrics.rates.retrieval_accuracy.status, "unknown");
    assert.equal(metrics.rates.scope_expansion_error_rate.value, null);
    assert.match(metrics.interpretation, /unknown rates intentionally remain unreported/i);
    assert.equal(metrics.semantic_index.queryBehavior, "semantic recall returns non-sensitive evidence candidates; it never creates or changes relations");
    assert.ok(candidate.id);
  } finally { store?.close(); await rm(stateRoot, { recursive: true, force: true }); }
});

test("only reviewed graph evidence invalidates a Context Pack; the runtime ledger and candidates wait for curation", async () => {
  const stateRoot = await mkdtemp(join(tmpdir(), "federated-pack-invalidation-"));
  let store: FederatedGraphStore | undefined;
  try {
    store = new FederatedGraphStore({ stateRoot, legacyStateRoots: [] });
    const initial = store.createCandidate("network_weaver", {
      namespace: "private:social", kind: "strategy", statement: "Verified scope guidance.", source: { ref: "verified-source", summary: "Controlled evidence." }, confidence: 0.9,
    });
    const initialReviewed = store.reviewProposal("network_validator", initial.id, "verified", { ref: "review", summary: "Approved." });
    const initialNodeId = initialReviewed.formalId;
    store.publishContextPack("context_compiler", "social", {
      content: "<agent-context-pack>Verified scope guidance.</agent-context-pack>", sourceNodeIds: [initialNodeId], diffSummary: "Initial Pack.",
    });
    assert.equal(store.contextCheck("social").fire, false);
    store.captureRuntimeEvent("social", "task_completed", { sessionKey: "agent:social:ledger-only", success: true });
    assert.equal(store.contextCheck("social").fire, false, "a front-end ledger event must not rewrite a Pack");
    const pending = store.createCandidate("network_weaver", {
      namespace: "private:social", kind: "preference", statement: "Unreviewed candidate.", source: { ref: "pending-source", summary: "Proposal only." }, confidence: 0.5,
    });
    assert.equal(store.contextCheck("social").fire, false, "a candidate must await validation");
    store.reviewProposal("network_validator", pending.id, "disputed", { ref: "review", summary: "Keep as an unresolved conflict." });
    assert.equal(store.contextCheck("social").fire, false, "a disputed conflict must not become Pack evidence");
  } finally { store?.close(); await rm(stateRoot, { recursive: true, force: true }); }
});

test("the persisted fallback Pack prevents an empty graph from repeatedly starting the Context Compiler", async () => {
  const stateRoot = await mkdtemp(join(tmpdir(), "federated-empty-context-"));
  let store: FederatedGraphStore | undefined;
  try {
    store = new FederatedGraphStore({ stateRoot, legacyStateRoots: [] });
    const empty = store.contextCheck("social");
    assert.equal(empty.fire, false);
    assert.equal(empty.baselineOnly, true);
    const candidate = store.createCandidate("network_weaver", {
      namespace: "private:social", kind: "preference", statement: "Unreviewed evidence cannot enter a Pack.", source: { ref: "candidate", summary: "Proposal only." }, confidence: 0.6,
    });
    assert.equal(store.contextCheck("social").fire, false);
    store.reviewProposal("network_validator", candidate.id, "verified", { ref: "review", summary: "Approved." });
    assert.equal(store.contextCheck("social").fire, true);
  } finally { store?.close(); await rm(stateRoot, { recursive: true, force: true }); }
});

test("a deterministic baseline Pack can be initialized without a frontend session or a model", async () => {
  const stateRoot = await mkdtemp(join(tmpdir(), "federated-baseline-pack-"));
  let store: FederatedGraphStore | undefined;
  try {
    store = new FederatedGraphStore({ stateRoot, legacyStateRoots: [] });
    const baseline = store.fallbackPack("docs");
    assert.equal(baseline.version, 0);
    assert.ok(baseline.packId.startsWith("pack-"));
    assert.equal(store.contextPackCount("docs"), 1);
    assert.equal(store.contextCheck("docs").baselineOnly, true);
  } finally { store?.close(); await rm(stateRoot, { recursive: true, force: true }); }
});

test("a discovered Agent receives an isolated profile-derived Pack and a later profile change cannot alter an existing session", async () => {
  const evalRoot = "<DATA_ROOT>";
  fs.mkdirSync(evalRoot, { recursive: true });
  const stateRoot = await mkdtemp(join(evalRoot, "profile-registry-"));
  let store: FederatedGraphStore | undefined;
  try {
    const workspace = join(stateRoot, "research-workspace");
    fs.mkdirSync(workspace, { recursive: true });
    fs.writeFileSync(join(workspace, "AGENTS.md"), "# Research Resident\n\nResearches public project evidence and source quality.\n", "utf8");
    const firstProfiles = discoverAgentProfiles([{
      id: "research",
      name: "Research Resident",
      description: "Researches project and web evidence for the current task.",
      workspace,
      tools: { allow: ["research_lookup", "session_status"] },
    }, {
      id: "test_helper",
      name: "Test Helper",
      description: "Background test helper; it must not receive a production Pack.",
      workspace,
      tools: { allow: ["research_lookup"] },
    }]);
    store = new FederatedGraphStore({ stateRoot, legacyStateRoots: [], agentProfiles: firstProfiles });
    const profiles = store.profileRegistryStatus();
    assert.deepEqual(profiles.filter((profile) => profile.agentId !== "main").map((profile) => `${profile.agentId}:${profile.state}`), ["research:active", "test_helper:background"]);
    const baseline = store.packForSession("research", "agent:research:profile-before-review");
    assert.equal(baseline.version, 0);
    assert.match(baseline.content, /No reviewed graph context/);
    assert.doesNotMatch(baseline.content, /Research Resident|research_lookup/);
    assert.deepEqual(store.allowedNamespaces("research"), ["private:research", "shared:core"]);
    assert.throws(() => store!.packForSession("test_helper", "agent:test_helper:no-pack"), /unknown, deferred, or background frontend agent/);
    assert.throws(() => store!.toolGuidance("research", { toolName: "social_qq" }), /own domain tools/);

    const candidate = store.createCandidate("network_weaver", {
      namespace: "private:research", kind: "project_fact", statement: "The current research project accepts public sources only.",
      source: { ref: "profile-registry-fixture", summary: "Controlled acceptance evidence." }, confidence: 0.9,
    });
    const reviewed = store.reviewProposal("network_validator", candidate.id, "verified", { ref: "profile-registry-review", summary: "Approved fixture." });
    const nodeId = reviewed.formalId;
    assert.match(store.contextSource("research").compilationInput.roleContract.content, /Researches public project evidence/);
    const compiled = store.publishContextPack("context_compiler", "research", {
      content: "<agent-context-pack agent=\"research\">Use public sources only for the current research project.</agent-context-pack>",
      sourceNodeIds: [nodeId], diffSummary: "Added reviewed project scope.",
    });
    const inspected = store.inspectContextPack("research");
    assert.match(inspected.content, /Use public sources only/, "the compiled Pack content is stored verbatim without opaque handles");
    assert.deepEqual(inspected.sourceNodeIds, [nodeId]);
    assert.deepEqual(inspected.sourceNodes.map((node) => node.id), [nodeId]);
    assert.equal(store.packForSession("research", "agent:research:profile-before-review").packId, compiled.packId, "an in-flight session refreshes to the latest compiled Pack");
    assert.equal(store.packForSession("research", "agent:research:profile-after-review").packId, compiled.packId);
    store.close();
    store = undefined;

    fs.writeFileSync(join(workspace, "AGENTS.md"), "# Research Resident\n\nResearches project evidence, source quality, and evidence conflicts.\n", "utf8");
    const changedProfiles = discoverAgentProfiles([{
      id: "research",
      name: "Research Resident",
      description: "Researches project evidence, source quality, and evidence conflicts for the current task.",
      workspace,
      tools: { allow: ["research_lookup", "research_citations", "session_status"] },
    }]);
    store = new FederatedGraphStore({ stateRoot, legacyStateRoots: [], agentProfiles: changedProfiles });
    assert.equal(store.contextCheck("research").profileChanged, true);
    assert.equal(store.packForSession("research", "agent:research:profile-before-review").packId, compiled.packId, "an in-flight session refreshes to the compiled Pack, not the older fallback");
    const afterProfileChange = store.publishContextPack("context_compiler", "research", {
      content: "<agent-context-pack agent=\"research\">Retain the public-source project boundary.</agent-context-pack>",
      sourceNodeIds: [nodeId], diffSummary: "Recompiled after the role contract changed.",
    });
    assert.equal(afterProfileChange.version, 3, "a newer fallback cannot collide with the next compiled Pack version");
    assert.equal(store.query("research", { query: "public sources", scope: "own" }).nodes.length, 1);
  } finally {
    store?.close();
    await rm(stateRoot, { recursive: true, force: true });
  }
});

test("Context Compiler receives only compact durable evidence with connected relationships", async () => {
  const stateRoot = await mkdtemp(join(tmpdir(), "federated-context-source-"));
  let store: FederatedGraphStore | undefined;
  try {
    store = new FederatedGraphStore({ stateRoot, legacyStateRoots: [] });
    const source = { ref: "context-source-fixture", summary: "A deliberately long source summary. ".repeat(40) };
    const durable = store.createCandidate("network_weaver", {
      namespace: "private:social", kind: "strategy", statement: "A named default synchronization target stays scoped to that named group. ".repeat(40), source, confidence: 0.9,
    });
    const peer = store.createCandidate("network_weaver", {
      namespace: "private:social", kind: "strategy", statement: "A read-only lookup never proves a synchronization completed.", source, confidence: 0.8,
    });
    const rawOutcome = store.createCandidate("network_weaver", {
      namespace: "private:social", kind: "outcome", statement: "Task completed successfully: raw model chain-of-thought and tool payload. ".repeat(40), source, confidence: 0.95,
    });
    const durableReviewed = store.reviewProposal("network_validator", durable.id, "verified", { ref: "context-source-review", summary: "Approved fixture." });
    const peerReviewed = store.reviewProposal("network_validator", peer.id, "verified", { ref: "context-source-review", summary: "Approved fixture." });
    store.reviewProposal("network_validator", rawOutcome.id, "verified", { ref: "context-source-review", summary: "Approved fixture." });
    const durableId = durableReviewed.formalId;
    const peerId = peerReviewed.formalId;
    store.createCandidateEdge("network_weaver", { namespace: "private:social", from: durableId, to: peerId, type: "supports", source, confidence: 0.8 });
    const disconnected = store.createCandidate("network_weaver", {
      namespace: "private:social", kind: "outcome", statement: "Another raw event.", source, confidence: 0.6,
    });
    const disconnectedReviewed = store.reviewProposal("network_validator", disconnected.id, "verified", { ref: "context-source-review", summary: "Approved fixture." });
    const disconnectedId = disconnectedReviewed.formalId;
    const edgeProposal = store.createCandidateEdge("network_weaver", { namespace: "private:social", from: durableId, to: peerId, type: "supports", source, confidence: 0.8 });
    const edgeReviewed = store.reviewProposal("network_validator", edgeProposal.id, "verified", { ref: "context-source-review", summary: "Approved fixture." });
    const edgeId = edgeReviewed.formalId;
    const disconnectedEdgeProposal = store.createCandidateEdge("network_weaver", { namespace: "private:social", from: durableId, to: disconnectedId, type: "supports", source, confidence: 0.7 });
    const disconnectedEdgeReviewed = store.reviewProposal("network_validator", disconnectedEdgeProposal.id, "verified", { ref: "context-source-review", summary: "Approved fixture." });
    const disconnectedEdgeId = disconnectedEdgeReviewed.formalId;

    const compilation = store.contextSource("social").compilationInput;
    assert.deepEqual(compilation.nodes.map((node) => node.nodeId).sort(), [durableId, peerId].sort());
    assert.equal(compilation.nodes.some((node) => node.kind === "outcome"), false);
    assert.ok(compilation.nodes.every((node) => node.statement.length <= 700 && node.source.summary.length <= 320));
    const selected = new Set(compilation.nodes.map((node) => node.nodeId));
    assert.ok(compilation.relationships.every((relationship) => selected.has(relationship.from) && selected.has(relationship.to)));
    assert.equal(compilation.relationships.some((relationship) => relationship.edgeId === disconnectedEdgeId), false);
    assert.equal(compilation.relationships.some((relationship) => relationship.edgeId === edgeId), true);
  } finally { store?.close(); await rm(stateRoot, { recursive: true, force: true }); }
});

test("Context source excludes legacy tool knowledge outside the Agent's declared tool surface", async () => {
  const evalRoot = "<DATA_ROOT>";
  fs.mkdirSync(evalRoot, { recursive: true });
  const stateRoot = await mkdtemp(join(evalRoot, "context-tool-scope-"));
  let store: FederatedGraphStore | undefined;
  try {
    store = new FederatedGraphStore({ stateRoot, legacyStateRoots: [] });
    const source = { ref: "scope-fixture", summary: "Controlled reviewed evidence." };
    const socialTool = store.createCandidate("network_weaver", {
      namespace: "private:social", kind: "tool_knowledge", statement: "social_qq supports a resolved target sync.",
      source: { ref: "tool-knowledge:social_qq", summary: source.summary }, confidence: 0.9,
    });
    const unrelatedTool = store.createCandidate("network_weaver", {
      namespace: "private:social", kind: "tool_knowledge", statement: "exec can inspect an old database schema.",
      source: { ref: "tool-knowledge:exec", summary: source.summary }, confidence: 0.9,
    });
    store.reviewProposal("network_validator", socialTool.id, "verified", source);
    store.reviewProposal("network_validator", unrelatedTool.id, "verified", source);
    const nodes = store.contextSource("social").compilationInput.nodes.map((node) => node.nodeId);
    assert.deepEqual(nodes, [], "tool knowledge and guidance are served only through graph_tool_guidance, never the Pack");
  } finally { store?.close(); await rm(stateRoot, { recursive: true, force: true }); }
});

test("tool guidance is short, evidence-backed, and limited to the caller's domain", async () => {
  const stateRoot = await mkdtemp(join(tmpdir(), "federated-tool-guidance-"));
  let store: FederatedGraphStore | undefined;
  try {
    store = new FederatedGraphStore({ stateRoot, legacyStateRoots: [] });
    const source = { ref: "tool-guidance-fixture", summary: "Controlled reviewed guidance." };
    const qqGuidance = store.createCandidate("network_weaver", {
      namespace: "private:social", kind: "tool_guidance", statement: "Use sync-target only for one explicitly resolved group or contact; it does not authorize an account-wide refresh.",
      source, scope: "social_qq sync-target", conditions: "Explicit target and confirmation required", exceptions: "A separate all-account maintenance job is outside the foreground tool.", tags: ["social_qq", "sync-target"], confidence: 0.9,
    });
    const qqFailure = store.createCandidate("network_weaver", {
      namespace: "private:social", kind: "failure", statement: "Do not report a read-only hydrate_group result as a successful refresh.", source, tags: ["social_qq", "hydrate_group"], confidence: 0.8,
    });
    const wechatGuidance = store.createCandidate("network_weaver", {
      namespace: "private:social", kind: "tool_guidance", statement: "WeChat guidance must not appear in QQ guidance.", source, tags: ["social_wechat"], confidence: 0.9,
    });
    const qqGuidanceReviewed = store.reviewProposal("network_validator", qqGuidance.id, "verified", source);
    const qqFailureReviewed = store.reviewProposal("network_validator", qqFailure.id, "verified", source);
    store.reviewProposal("network_validator", wechatGuidance.id, "verified", source);

    const overlay = store.toolGuidance("social", { toolName: "social_qq", action: "sync-target" });
    assert.equal(overlay.advisory_only, true);
    assert.equal(overlay.entries.length, 2);
    assert.deepEqual(overlay.entries.map((entry) => entry.node_id), [qqGuidanceReviewed.formalId, qqFailureReviewed.formalId]);
    assert.ok(overlay.entries.every((entry) => entry.advice.length <= 560));
    assert.match(overlay.contract_policy, /cannot change tool names/i);
    assert.throws(() => store?.toolGuidance("docs", { toolName: "social_qq" }), /own domain tools/);
  } finally { store?.close(); await rm(stateRoot, { recursive: true, force: true }); }
});

test("structural pattern review stages bounded non-semantic evidence and a reviewable mechanism edge", async () => {
  const stateRoot = await mkdtemp(join(tmpdir(), "federated-pattern-review-"));
  let store: FederatedGraphStore | undefined;
  try {
    store = new FederatedGraphStore({ stateRoot, legacyStateRoots: [] });
    const first = store.createCandidate("network_weaver", {
      namespace: "private:social", kind: "failure", statement: "The Aurora task failed because the assistant broadened a named group into an account-wide operation.",
      source: { ref: "project-aurora", summary: "Controlled first project evidence." }, scope: "Aurora", conditions: "Named group only", exceptions: "Explicit all-account authorization", confidence: 0.8,
    });
    const second = store.createCandidate("network_weaver", {
      namespace: "private:social", kind: "failure", statement: "The Borealis task became unacceptable after the assistant treated a local exception as a global default.",
      source: { ref: "project-borealis", summary: "Controlled second project evidence." }, scope: "Borealis", conditions: "Local exception only", exceptions: "Explicit global policy", confidence: 0.8,
    });
    const firstReviewed = store.reviewProposal("network_validator", first.id, "active", { ref: "structural-pattern", summary: "Accepted episode fixture." });
    const secondReviewed = store.reviewProposal("network_validator", second.id, "active", { ref: "structural-pattern", summary: "Accepted episode fixture." });
    const firstId = firstReviewed.formalId;
    const secondId = secondReviewed.formalId;
    const packet = store.structuralPatternPacket("social", 0, 18);
    assert.equal(packet.nodes.length, 2);
    assert.match(packet.selectionMethod, /does not use embeddings, semantic similarity, or lexical similarity/i);
    assert.match(packet.constraints, /common causal mechanism/i);
    assert.match(packet.constraints, /causal episode/i);
    assert.equal(GRAPH_EDGE_TYPES.includes("shares_mechanism"), true);
    const missingEndpointEdge = store.createCandidateEdge("network_weaver", {
      namespace: "private:social", from: firstId, to: secondId, type: "shares_mechanism",
      source: { ref: "structural-pattern packet", summary: "Missing independent evidence IDs." }, evidenceNodeIds: [secondId], confidence: 0.7,
    });
    assert.throws(() => store.reviewProposal("network_validator", missingEndpointEdge.id, "verified", { ref: "structural-pattern", summary: "must fail" }), /requires both endpoint IDs in evidence_node_ids/);
    const repeatedOne = store.createCandidate("network_weaver", {
      namespace: "private:social", kind: "failure", statement: "Repeated event evidence one.", source: { ref: "runtime-ledger seq 20 + seq 21", summary: "First derived observation." }, confidence: 0.7,
    });
    const repeatedTwo = store.createCandidate("network_weaver", {
      namespace: "private:social", kind: "failure", statement: "Repeated event evidence two.", source: { ref: "runtime-ledger seq 20 + seq 21 resultSummary", summary: "Second derived observation." }, confidence: 0.7,
    });
    const repeatedOneReviewed = store.reviewProposal("network_validator", repeatedOne.id, "active", { ref: "structural-pattern", summary: "Accepted repeated fixture." });
    const repeatedTwoReviewed = store.reviewProposal("network_validator", repeatedTwo.id, "active", { ref: "structural-pattern", summary: "Accepted repeated fixture." });
    const repeatedEdge = store.createCandidateEdge("network_weaver", {
      namespace: "private:social", from: repeatedOneReviewed.formalId, to: repeatedTwoReviewed.formalId, type: "shares_mechanism",
      source: { ref: "structural-pattern packet", summary: "Same runtime events are not independent." }, evidenceNodeIds: [repeatedOneReviewed.formalId, repeatedTwoReviewed.formalId], confidence: 0.7,
    });
    assert.throws(() => store.reviewProposal("network_validator", repeatedEdge.id, "verified", { ref: "structural-pattern", summary: "must fail" }), /cannot reuse the same runtime events as independent evidence/);
    const edge = store.createCandidateEdge("network_weaver", {
      namespace: "private:social", from: firstId, to: secondId, type: "shares_mechanism",
      source: { ref: "structural-pattern packet", summary: "Mechanism: both failures are caused by expanding a local scope into a global one." },
      mechanism: "The assistant expands a locally scoped instruction into a global default without explicit authorization.",
      scope: "Cross-project agent behavior", conditions: "Both records are independently sourced", exceptions: "A later record may show an explicit global authorization", evidenceNodeIds: [firstId, secondId], confidence: 0.7,
    });
    assert.equal(edge.mechanism, "The assistant expands a locally scoped instruction into a global default without explicit authorization.");
    const vectorEdge = store.createCandidateEdge("network_weaver", {
      namespace: "private:social", from: firstId, to: secondId, type: "shares_mechanism",
      source: { ref: "structural-pattern packet", summary: "Incorrect vector-only rationale." },
      mechanism: "Their embedding similarity is high.",
      scope: "Cross-project agent behavior", conditions: "Both records are independently sourced", exceptions: "A later record may show an explicit global authorization", evidenceNodeIds: [firstId, secondId], confidence: 0.7,
    });
    assert.throws(() => store.reviewProposal("network_validator", vectorEdge.id, "verified", { ref: "structural-pattern", summary: "must fail" }), /causal process, not semantic or embedding similarity/);
    const edgeReviewed = store.reviewProposal("network_validator", edge.id, "verified", { ref: "structural-pattern packet", summary: "Approved mechanism fixture." });
    assert.ok(edgeReviewed.formalId, "a valid mechanism edge is accepted");
    const validatorPage = store.validationPacket(10);
    assert.equal(validatorPage.proposals.some((proposal) => proposal.id === edge.id), false, "the accepted mechanism relation is no longer a pending proposal");
    assert.equal(validatorPage.proposals.some((proposal) => proposal.id === missingEndpointEdge.id), true, "unreviewed proposals stay visible in the same bounded pass");
  } finally { store?.close(); await rm(stateRoot, { recursive: true, force: true }); }
});

test("Validator packets page candidate nodes and edges without treating an unchanged backlog as complete", async () => {
  const stateRoot = await mkdtemp(join(tmpdir(), "federated-validator-pages-"));
  let store: FederatedGraphStore | undefined;
  try {
    store = new FederatedGraphStore({ stateRoot, legacyStateRoots: [] });
    const source = { ref: "validator-page-test", summary: "Bounded candidate fixture." };
    const first = store.createCandidate("network_weaver", { namespace: "private:social", kind: "user_fact", statement: "First candidate.", source, confidence: 0.6 });
    const second = store.createCandidate("network_weaver", { namespace: "private:social", kind: "user_fact", statement: "Second candidate.", source, confidence: 0.6 });
    const third = store.createCandidate("network_weaver", { namespace: "private:social", kind: "user_fact", statement: "Third candidate.", source, confidence: 0.6 });
    const edge = store.createCandidateEdge("network_weaver", { namespace: "private:social", from: first.id, to: second.id, type: "related_to", source, confidence: 0.6 });
    const firstPage = store.validationPacket(2);
    assert.equal(firstPage.proposals.length, 2);
    assert.ok(firstPage.next_cursor);
    assert.equal(firstPage.complete, false);
    const firstIds = new Set(firstPage.proposals.map((entry) => entry.id));
    const secondPage = store.validationPacket(2, firstPage.next_cursor);
    assert.equal(secondPage.proposals.length, 2);
    assert.equal(secondPage.complete, true);
    const secondIds = secondPage.proposals.map((entry) => entry.id);
    assert.equal(secondIds.some((id) => firstIds.has(id)), false);
    assert.equal(new Set([...firstIds, ...secondIds]).size, 4);
    assert.equal(secondIds.includes(third.id) || secondIds.includes(edge.id), true);
    const pending = store.validationPending([...firstPage.proposals.map((entry) => ({ id: entry.id, type: "node" as const })), ...firstPage.proposals.map((entry) => ({ id: entry.id, type: "edge" as const }))]);
    assert.equal(pending.length, 2);
    const node = firstPage.proposals[0];
    if (node) store.reviewProposal("network_validator", node.id, "suspended", { ref: "validator-page-test", summary: "Insufficient evidence is a reversible review result." });
    assert.equal(store.validationPending([{ id: node!.id, type: "node" }]).length, 0);
  } finally { store?.close(); await rm(stateRoot, { recursive: true, force: true }); }
});

test("validation activation defers pre-existing candidates without deleting their audit history", async () => {
  const stateRoot = await mkdtemp(join(tmpdir(), "federated-validation-baseline-"));
  let store: FederatedGraphStore | undefined;
  try {
    store = new FederatedGraphStore({ stateRoot, legacyStateRoots: [] });
    const source = { ref: "old-candidate", summary: "Pre-activation candidate fixture." };
    const old = store.createCandidate("network_weaver", { namespace: "private:social", kind: "user_fact", statement: "Old candidate stays auditable.", source, confidence: 0.5 });
    const baseline = store.baselineValidationQueue("main", "Activate Curator only for future evidence after isolated acceptance.");
    assert.equal(baseline.deferredNodes, 0, "new work never enters candidate status; proposals are the only review inbox");
    assert.equal(store.validationCheck().fire, true, "pre-baseline proposals remain reviewable after activation");
    assert.equal(store.validationCheck().proposalCount, 1);
    const fresh = store.createCandidate("network_weaver", { namespace: "private:social", kind: "user_fact", statement: "New candidate enters the active queue.", source: { ref: "new-candidate", summary: "Post-activation candidate fixture." }, confidence: 0.7 });
    const check = store.validationCheck();
    assert.equal(check.fire, true);
    assert.equal(check.proposalCount, 2);
    assert.equal(store.validationPacket().proposals.some((proposal) => proposal.id === fresh.id), true, "post-activation proposals appear in the review queue");
  } finally { store?.close(); await rm(stateRoot, { recursive: true, force: true }); }
});

test("embedding indexing reports the actual remaining reviewed evidence after a bounded batch", async () => {
  const stateRoot = await mkdtemp(join(tmpdir(), "federated-embedding-pages-"));
  const originalFetch = globalThis.fetch;
  const embeddedInputs: string[] = [];
  let store: FederatedGraphStore | undefined;
  try {
    globalThis.fetch = async (_input, init) => {
      const body = JSON.parse(String(init?.body)) as { input: string[] };
      embeddedInputs.push(...body.input);
      return new Response(JSON.stringify({ data: body.input.map((_text, index) => ({ index, embedding: [1, 0, 0] })) }), { status: 200, headers: { "content-type": "application/json" } });
    };
    store = new FederatedGraphStore({ stateRoot, legacyStateRoots: [], embedding: { model: "test-embedding", baseUrl: "https://embedding.test", apiKey: "test-key", batchSize: 8 } });
    const source = { ref: "embedding-page-test", summary: "Reviewed fixture." };
    for (const statement of ["First embedding evidence.", "Second embedding evidence.", "Third embedding evidence."]) {
      const candidate = store.createCandidate("network_weaver", { namespace: "private:social", kind: "tool_knowledge", statement, source, confidence: 0.8 });
      store.reviewProposal("network_validator", candidate.id, "verified", source);
    }
    const sensitive = store.createCandidate("network_weaver", { namespace: "private:social", kind: "user_fact", statement: "Sensitive embedding fixture must stay local.", source, risk: "sensitive", confidence: 0.8 });
    store.reviewProposal("network_validator", sensitive.id, "verified", source);
    const first = await store.indexPendingEmbeddings(2);
    assert.deepEqual(first, { indexed: 2, remaining: 1, purgedSensitive: 0, model: "test-embedding", dimensions: 3 });
    assert.deepEqual(store.embeddingStatus(), { enabled: true, model: "test-embedding", indexed: 2, pending: 1, indexScope: "reviewed non-sensitive graph nodes only", retainedSensitive: 0, queryBehavior: "semantic recall returns non-sensitive evidence candidates; it never creates or changes relations" });
    const second = await store.indexPendingEmbeddings(2);
    assert.deepEqual(second, { indexed: 1, remaining: 0, purgedSensitive: 0, model: "test-embedding", dimensions: 3 });
    assert.equal(embeddedInputs.some((text) => text.includes("Sensitive embedding fixture")), false, "sensitive graph content must never be sent to the embedding provider");
  } finally {
    globalThis.fetch = originalFetch;
    store?.close();
    await rm(stateRoot, { recursive: true, force: true });
  }
});

test("semantic recall suppresses weak vector candidates and never creates a relation", async () => {
  const stateRoot = await mkdtemp(join(tmpdir(), "federated-semantic-threshold-"));
  const originalFetch = globalThis.fetch;
  let store: FederatedGraphStore | undefined;
  try {
    globalThis.fetch = async (_input, init) => {
      const body = JSON.parse(String(init?.body)) as { input: string[] };
      const vectors = body.input.map((text) => text === "recall local read" ? [1, 0] : text.includes("Strong semantic fixture") ? [1, 0] : [0.55, 0.835]);
      return new Response(JSON.stringify({ data: vectors.map((embedding, index) => ({ index, embedding })) }), { status: 200, headers: { "content-type": "application/json" } });
    };
    store = new FederatedGraphStore({ stateRoot, legacyStateRoots: [], embedding: { model: "test-embedding", baseUrl: "https://embedding.test", apiKey: "test-key", batchSize: 8 } });
    const source = { ref: "semantic-threshold-test", summary: "Reviewed fixture." };
    const strong = store.createCandidate("network_weaver", { namespace: "private:social", kind: "tool_knowledge", statement: "Strong semantic fixture: local read only.", source, confidence: 0.8 });
    const weak = store.createCandidate("network_weaver", { namespace: "private:social", kind: "tool_knowledge", statement: "Weak semantic fixture: unrelated topic.", source, confidence: 0.8 });
    const strongReviewed = store.reviewProposal("network_validator", strong.id, "verified", source);
    store.reviewProposal("network_validator", weak.id, "verified", source);
    await store.indexPendingEmbeddings();
    const beforeEdges = store.query("social", { scope: "own", includeInactive: true, relationshipDepth: 1 }).edges.length;
    const result = await store.semanticQuery("social", { query: "recall local read", scope: "own", limit: 10 });
    assert.deepEqual(result.nodes.map((node) => node.id), [strongReviewed.formalId]);
    assert.equal(result.minimum_semantic_score, 0.56);
    assert.equal(result.evidence_only, true);
    assert.equal(store.query("social", { scope: "own", includeInactive: true, relationshipDepth: 1 }).edges.length, beforeEdges);
  } finally {
    globalThis.fetch = originalFetch;
    store?.close();
    await rm(stateRoot, { recursive: true, force: true });
  }
});

test("graph query applies object, namespace, time, confidence, and pagination constraints before projection", async () => {
  const stateRoot = await mkdtemp(join(tmpdir(), "federated-query-"));
  let store: FederatedGraphStore | undefined;
  try {
    store = new FederatedGraphStore({ stateRoot, legacyStateRoots: [], projectAccess: { social: ["ai-infra"], docs: ["ai-infra"] } });
    const graph = store;
    const socialOne = store.createCandidate("network_weaver", { namespace: "private:social", kind: "project_fact", statement: "AI Infra group uses a pinned vLLM version.", source: { ref: "test-social-1", summary: "structured tool result" }, confidence: 0.9 });
    const docsOne = store.createCandidate("network_weaver", { namespace: "private:docs", kind: "document", statement: "AI Infra project document records the pinned vLLM version.", source: { ref: "test-docs-1", summary: "document evidence" }, confidence: 0.9 });
    const socialTwo = store.createCandidate("network_weaver", { namespace: "private:social", kind: "project_fact", statement: "AI Infra group chose a weekly benchmark review.", source: { ref: "test-social-2", summary: "structured tool result" }, confidence: 0.8 });
    const docsTwo = store.createCandidate("network_weaver", { namespace: "private:docs", kind: "document", statement: "AI Infra project document records the benchmark cadence.", source: { ref: "test-docs-2", summary: "document evidence" }, confidence: 0.8 });
    const reviewedIds: string[] = [];
    for (const node of [socialOne, docsOne, socialTwo, docsTwo]) reviewedIds.push(store.reviewProposal("network_validator", node.id, "active", { ref: "test", summary: "validated" }).formalId);
    const [socialOneId, docsOneId, socialTwoId, docsTwoId] = reviewedIds;
    store.manageProjectShare("main", { projectId: "ai-infra", nodeIds: [socialOneId, docsOneId, socialTwoId, docsTwoId], action: "grant", reason: "Controlled project-query acceptance." });
    const first = store.createCandidate("bridge_curator", { namespace: "shared:project:ai-infra", kind: "bridge_record", statement: "AI Infra project uses a pinned vLLM version.", source: { ref: "bridge:test-1", summary: "de-identified project bridge" }, scope: "AI Infra project", conditions: "Only the configured project participants may read it.", exceptions: "Does not expose private group history.", confidence: 0.9, evidenceNodeIds: [socialOneId, docsOneId] });
    const second = store.createCandidate("bridge_curator", { namespace: "shared:project:ai-infra", kind: "bridge_record", statement: "AI Infra project uses a weekly benchmark review.", source: { ref: "bridge:test-2", summary: "de-identified project bridge" }, scope: "AI Infra project", conditions: "Only the configured project participants may read it.", exceptions: "Does not expose private group history.", confidence: 0.8, evidenceNodeIds: [socialTwoId, docsTwoId] });
    const firstReviewed = store.reviewProposal("network_validator", first.id, "active", { ref: "test", summary: "validated" });
    store.reviewProposal("network_validator", second.id, "active", { ref: "test", summary: "validated" });
    const page = store.query("social", { object: "AI Infra", scope: "project", projectId: "ai-infra", timeStart: "2020-01-01T00:00:00Z", timeEnd: "2030-01-01T00:00:00Z", timeBasis: "updated", minimumConfidence: 0.7, limit: 1 });
    assert.deepEqual(page.namespaces, ["shared:project:ai-infra"]);
    assert.equal(page.nodes.length, 1);
    assert.equal(page.nodes[0].id, firstReviewed.formalId);
    assert.equal(page.next_cursor, "1");
    assert.throws(() => graph.query("social", { query: "AI Infra", scope: "project" }), /project scope requires project_id/);
  } finally { store?.close(); await rm(stateRoot, { recursive: true, force: true }); }
});

test("shared project and core records require explicit grants, independent reviewed evidence, and dedicated Curators", async () => {
  const stateRoot = await mkdtemp(join(tmpdir(), "federated-bridge-company-"));
  let store: FederatedGraphStore | undefined;
  const source = (ref: string) => ({ ref, summary: "Controlled cross-agent acceptance evidence.", origin: "curator" as const });
  try {
    store = new FederatedGraphStore({
      stateRoot, legacyStateRoots: [],
      projectAccess: { social: ["project-a"], docs: ["project-a", "project-b"], operator: ["project-b"] },
    });
    const graph = store;
    const socialA = graph.createCandidate("network_weaver", { namespace: "private:social", kind: "project_fact", statement: "Project A has a scoped evidence rule.", source: source("social-a"), confidence: 0.9 });
    const docsA = graph.createCandidate("network_weaver", { namespace: "private:docs", kind: "document", statement: "Project A document confirms the scoped evidence rule.", source: source("docs-a"), confidence: 0.9 });
    const docsB = graph.createCandidate("network_weaver", { namespace: "private:docs", kind: "project_fact", statement: "Project B has a scoped evidence rule.", source: source("docs-b"), confidence: 0.9 });
    const operatorB = graph.createCandidate("network_weaver", { namespace: "private:operator", kind: "outcome", statement: "Project B operation confirms the scoped evidence rule.", source: source("operator-b"), confidence: 0.9 });
    const sensitive = graph.createCandidate("network_weaver", { namespace: "private:social", kind: "user_fact", statement: "Sensitive private fixture.", source: source("sensitive"), risk: "sensitive", confidence: 0.9 });
    const reviewedMap: Record<string, string> = {};
    for (const node of [socialA, docsA, docsB, operatorB, sensitive]) reviewedMap[node.id] = graph.reviewProposal("network_validator", node.id, "verified", source("validator")).formalId;
    const socialAId = reviewedMap[socialA.id], docsAId = reviewedMap[docsA.id], docsBId = reviewedMap[docsB.id], operatorBId = reviewedMap[operatorB.id], sensitiveId = reviewedMap[sensitive.id];
    const socialAEvidence = socialA.evidenceIds![0], docsAEvidence = docsA.evidenceIds![0], docsBEvidence = docsB.evidenceIds![0], operatorBEvidence = operatorB.evidenceIds![0];

    assert.throws(() => graph.createCandidate("network_weaver", { namespace: "shared:core", kind: "company_pattern", statement: "Unsafe direct promotion.", source: source("unsafe") }), /only Bridge and Company Curators/);
    assert.throws(() => graph.manageProjectShare("main", { projectId: "project-a", nodeIds: [sensitiveId], action: "grant", reason: "must fail" }), /sensitive/);
    assert.throws(() => graph.createCandidate("bridge_curator", { namespace: "shared:project:project-a", kind: "bridge_record", statement: "Ungrantable bridge.", source: source("bridge-fail"), scope: "project-a", conditions: "configured participants", exceptions: "no private source", evidenceNodeIds: [socialAId, docsAId] }), /share grant/);

    graph.manageProjectShare("main", { projectId: "project-a", nodeIds: [socialAId, docsAId], action: "grant", reason: "Controlled acceptance grant." });
    graph.manageProjectShare("main", { projectId: "project-b", nodeIds: [docsBId, operatorBId], action: "grant", reason: "Controlled acceptance grant." });
    const projectPacket = graph.bridgePacket("project-a");
    assert.equal(projectPacket.records.length, 2);
    assert.equal(projectPacket.records[0].source.ref.startsWith("approved-evidence:"), true, "Bridge receives a sanitized work packet rather than the original private source reference");

    const bridgeA = graph.createCandidate("bridge_curator", { namespace: "shared:project:project-a", kind: "bridge_record", statement: "Project A shares a scoped evidence rule across its authorized domains.", source: source("bridge-a"), scope: "project-a", conditions: "Both configured participants and an active grant are required.", exceptions: "No private transcript or sensitive record is shared.", confidence: 0.8, evidenceNodeIds: [socialAId, docsAId] });
    const bridgeB = graph.createCandidate("bridge_curator", { namespace: "shared:project:project-b", kind: "bridge_record", statement: "Project B shares a scoped evidence rule across its authorized domains.", source: source("bridge-b"), scope: "project-b", conditions: "Both configured participants and an active grant are required.", exceptions: "No private transcript or sensitive record is shared.", confidence: 0.8, evidenceNodeIds: [docsBId, operatorBId] });
    const validationPacket = graph.validationPacket();
    assert.deepEqual(validationPacket.supportingEvidence.map((node) => node.id).sort(), [socialAEvidence, docsAEvidence, docsBEvidence, operatorBEvidence].sort(), "Validator receives bounded projections for every cited bridge-evidence node");
    assert.deepEqual(validationPacket.supportingEvidence.map((node) => node.formalNodeId).filter(Boolean).sort(), [socialAId, docsAId, docsBId, operatorBId].sort(), "Validator also receives the relevant project-share authorization state");
    const bridgeAReviewed = graph.reviewProposal("network_validator", bridgeA.id, "verified", source("bridge-validator-a"));
    const bridgeBReviewed = graph.reviewProposal("network_validator", bridgeB.id, "verified", source("bridge-validator-b"));

    const corePacket = graph.companyPacket();
    assert.deepEqual(corePacket.records.map((record) => record.id).sort(), [bridgeAReviewed.formalId, bridgeBReviewed.formalId].sort());
    const core = graph.createCandidate("company_curator", { namespace: "shared:core", kind: "company_pattern", statement: "Across projects, shared context requires explicit authorization and independent cross-domain evidence before it can become reusable knowledge.", source: source("company-pattern"), scope: "Configured shared projects only.", conditions: "At least two independently reviewed project bridge records support the mechanism.", exceptions: "A single project, semantic similarity, or an unapproved private node is insufficient.", confidence: 0.8, evidenceNodeIds: [bridgeAReviewed.formalId, bridgeBReviewed.formalId] });
    const coreReviewed = graph.reviewProposal("network_validator", core.id, "verified", source("company-validator"));

    assert.equal(graph.query("social", { query: "Project B", scope: "project", projectId: "project-b" }).nodes.length, 0, "a frontend cannot read a project it is not configured for");
    assert.equal(graph.query("docs", { query: "Project A", scope: "project", projectId: "project-a" }).nodes.some((node) => node.id === bridgeAReviewed.formalId), true);
    assert.equal(graph.query("operator", { query: "Project B", scope: "project", projectId: "project-b" }).nodes.some((node) => node.id === bridgeBReviewed.formalId), true);
    assert.equal(graph.query("social", { query: "explicit authorization", scope: "core" }).nodes.some((node) => node.id === coreReviewed.formalId), true);
  } finally { store?.close(); await rm(stateRoot, { recursive: true, force: true }); }
});
