import assert from "node:assert/strict";
import * as fs from "node:fs";
import { mkdtemp, rm } from "node:fs/promises";
import { tmpdir } from "node:os";
import { join } from "node:path";
import test from "node:test";
import type { OpenClawPluginApi, OpenClawPluginToolFactory } from "openclaw/plugin-sdk/plugin-entry";
import { FederatedGraphStore } from "./graph.js";
import plugin, { ALL_TOOL_NAMES } from "./index.js";

type Hook = (...args: any[]) => any;

function fakeApi(stateRoot: string, agentList?: unknown[]) {
  let factory: OpenClawPluginToolFactory | undefined;
  let registeredNames: string[] = [];
  const hooks = new Map<string, Hook>();
  const warnings: string[] = [];
  const api = {
    pluginConfig: { stateRoot, python: "python-test", legacyStateRoots: [], sqliteJournalMode: "delete" },
    config: agentList ? { agents: { list: agentList } } : undefined,
    registerTool(value: OpenClawPluginToolFactory, options: { names: string[] }) { factory = value; registeredNames = options.names; },
    on(name: string, handler: Hook) { hooks.set(name, handler); },
    logger: { warn(message: string) { warnings.push(message); } },
  };
  return { api: api as unknown as OpenClawPluginApi, factory: () => factory, registeredNames: () => registeredNames, hooks, warnings };
}

test("native registration gives frontend agents read-only graph access and separates curator roles", async () => {
  const stateRoot = await mkdtemp(join(tmpdir(), "resident-native-registration-"));
  try {
    const fake = fakeApi(stateRoot);
    if (!plugin.register) throw new Error("plugin register function is missing");
    plugin.register(fake.api);
    const factory = fake.factory();
    assert.ok(factory);
    const namesFor = (agentId: string, context: Record<string, unknown> = {}) => {
      const tools = factory?.({ agentId, ...context }) ?? [];
      return (Array.isArray(tools) ? tools : [tools]).map((tool) => tool.name);
    };
    assert.deepEqual(namesFor("main"), ["graph_status", "main_public_discussion_search"]);
    assert.deepEqual(namesFor("main", { senderIsOwner: true }).slice(0, 6), ["graph_admin_query", "graph_status", "graph_embedding_status", "graph_quality_metrics", "graph_embedding_index", "graph_inspect_node"]);
    assert.deepEqual(namesFor("network_weaver"), ["curator_runtime_events", "graph_query", "graph_list_open_feedback", "graph_resolve_feedback", "graph_record_extraction_policy", "graph_write_session_knowledge", "graph_write_session_relation"]);
    assert.deepEqual(namesFor("network_validator"), ["curator_runtime_events", "graph_maintain", "graph_maintenance_packet", "context_compiler_check", "context_compiler_source", "context_compiler_publish"]);
    for (const retiredRole of ["fact_curator", "relation_curator", "tool_curator", "graph_validator", "context_compiler", "bridge_curator", "company_curator"]) {
      assert.deepEqual(namesFor(retiredRole), []);
    }
    assert.deepEqual(namesFor("unknown"), []);
    assert.deepEqual(namesFor("social").slice(0, 3), ["social_wechat", "social_qq", "social_telegram"]);
    assert.deepEqual(namesFor("operator").slice(0, 2), ["operator_computer", "operator_android_node"]);
    assert.deepEqual(namesFor("docs").slice(0, 3), ["docs_read", "docs_fill_template", "docs_inspect_template"]);
    for (const agentId of ["social", "operator", "docs"]) {
      assert.deepEqual(namesFor(agentId).slice(-2), ["graph_query", "graph_tool_guidance"]);
      assert.equal(namesFor(agentId).some((name) => name.startsWith("resident_")), false);
    }
    assert.deepEqual(fake.registeredNames(), ALL_TOOL_NAMES);
    assert.deepEqual([...fake.hooks.keys()].sort(), ["before_tool_call", "after_tool_call", "agent_end", "before_prompt_build"].sort());
  } finally { await rm(stateRoot, { recursive: true, force: true }); }
});

test("a configured future Agent receives only graph_query after its own AGENTS.md exists", async () => {
  const evalRoot = "<DATA_ROOT>";
  fs.mkdirSync(evalRoot, { recursive: true });
  const stateRoot = await mkdtemp(join(evalRoot, "profile-registration-"));
  const workspace = join(stateRoot, "research-workspace");
  try {
    fs.mkdirSync(workspace, { recursive: true });
    fs.writeFileSync(join(workspace, "AGENTS.md"), "# Research\n\nFind and assess public evidence.\n", "utf8");
    const fake = fakeApi(stateRoot, [
      { id: "research", name: "Research", description: "Research specialist.", workspace, tools: { allow: ["research_lookup", "session_status"] } },
      { id: "test_probe", name: "Test probe", description: "Background test probe.", workspace, tools: { allow: ["research_lookup"] } },
      { id: "missing_contract", name: "Missing contract", description: "Needs a role contract.", workspace: join(stateRoot, "missing"), tools: { allow: ["anything"] } },
    ]);
    if (!plugin.register) throw new Error("plugin register function is missing");
    plugin.register(fake.api);
    const factory = fake.factory();
    const namesFor = (agentId: string) => {
      const result = factory?.({ agentId }) ?? [];
      return (Array.isArray(result) ? result : [result]).map((tool: any) => tool.name);
    };
    assert.deepEqual(namesFor("research"), ["graph_query"]);
    assert.deepEqual(namesFor("test_probe"), []);
    assert.deepEqual(namesFor("missing_contract"), []);
  } finally { await rm(stateRoot, { recursive: true, force: true, maxRetries: 3, retryDelay: 100 }); }
});

test("manifest tool contract exactly matches native registration", () => {
  const manifest = JSON.parse(fs.readFileSync(join(process.cwd(), "openclaw.plugin.json"), "utf8"));
  assert.deepEqual(manifest.contracts.tools, ALL_TOOL_NAMES);
  assert.match(manifest.description, /federated cognitive graph/i);
});

test("hooks append a redacted event ledger and bind a fixed fallback Context Pack", async () => {
  const evalRoot = "<DATA_ROOT>";
  fs.mkdirSync(evalRoot, { recursive: true });
  const stateRoot = await mkdtemp(join(evalRoot, "resident-native-hooks-"));
  try {
    const fake = fakeApi(stateRoot);
    if (!plugin.register) throw new Error("plugin register function is missing");
    plugin.register(fake.api);
    const afterTool = fake.hooks.get("after_tool_call");
    const agentEnd = fake.hooks.get("agent_end");
    const beforePrompt = fake.hooks.get("before_prompt_build");
    const beforeTool = fake.hooks.get("before_tool_call");
    assert.ok(afterTool && agentEnd && beforePrompt && beforeTool);
    assert.equal(beforeTool?.({ toolName: "graph_review_proposal", params: {} }, { agentId: "network_validator", sessionKey: "agent:network_validator:eval-graph-write" })?.block, true);
    assert.equal(beforeTool?.({ toolName: "historical_gap_proposal_packet", params: {} }, { agentId: "network_validator", sessionKey: "agent:network_validator:eval-graph-read" }), undefined);
    const evalBeforeAnyProductionEvent = await beforePrompt?.({ prompt: "evaluation only", messages: [] }, { agentId: "social", sessionKey: "agent:social:test-empty-pack-isolation" });
    assert.match(evalBeforeAnyProductionEvent?.prependContext ?? "", /agent-context-pack agent="social" source="empty-graph-baseline"/);
    const emptyEvalState = new FederatedGraphStore({ stateRoot, legacyStateRoots: [], sqliteJournalMode: "delete", initializePacks: false });
    assert.equal(emptyEvalState.contextPackCount("social"), 0, "an eval-only prompt cannot initialize a persisted Pack");
    assert.equal(emptyEvalState.sessionPackBindingCount("social"), 0);
    emptyEvalState.close();
    afterTool?.({ toolName: "docs_read", result: { content: [{ type: "text", text: `Invoice OCR password=hunter2 ${"long-body ".repeat(500)}END_OF_LONG_BODY` }] }, runId: "run-social-1", durationMs: 90 }, { agentId: "social", sessionKey: "agent:social:session-1" });
    afterTool?.({ toolName: "graph_query", result: "self-result" }, { agentId: "social" });
    agentEnd?.({ runId: "run-social-1", messages: [{ role: "assistant", content: "Invoice workflow delivered the searchable PDF" }], success: true, durationMs: 200 }, { agentId: "social", sessionKey: "agent:social:session-1" });
    const store = new FederatedGraphStore({ stateRoot, legacyStateRoots: [], sqliteJournalMode: "delete" });
    const ledger = store.runtimeBatch("social", 0, 10);
    store.close();
    assert.equal(ledger.events.length, 2);
    assert.doesNotMatch(JSON.stringify(ledger.events), /hunter2|END_OF_LONG_BODY/);
    assert.match(JSON.stringify(ledger.events), /password=\[REDACTED\]/);
    afterTool?.({ toolName: "social_qq", result: { ok: true }, runId: "run-eval", durationMs: 1 }, { agentId: "social", sessionKey: "agent:social:eval-tool-contract" });
    agentEnd?.({ runId: "run-eval", messages: [{ role: "assistant", content: "evaluation complete" }], success: true, durationMs: 1 }, { agentId: "social", sessionKey: "agent:social:eval-tool-contract" });
    const afterEvaluation = new FederatedGraphStore({ stateRoot, legacyStateRoots: [], sqliteJournalMode: "delete" });
    assert.equal(afterEvaluation.runtimeBatch("social", 0, 10).events.length, 2);
    const baselinePackCount = afterEvaluation.contextPackCount("social");
    assert.equal(baselinePackCount, 1, "the profile registry may initialize a Pack independently of evaluation traffic");
    assert.equal(afterEvaluation.sessionPackBindingCount("social"), 0);
    afterEvaluation.close();
    afterTool?.({ toolName: "social_qq", result: { ok: true }, runId: "run-acceptance", durationMs: 1 }, { agentId: "social", sessionKey: "agent:social:acceptance-tool-contract" });
    const afterAcceptance = new FederatedGraphStore({ stateRoot, legacyStateRoots: [], sqliteJournalMode: "delete" });
    assert.equal(afterAcceptance.runtimeBatch("social", 0, 10).events.length, 2, "acceptance probes must not enter the Curator ledger");
    afterAcceptance.close();
    const evaluationPrompt = await beforePrompt?.({ prompt: "evaluation only", messages: [] }, { agentId: "social", sessionKey: "agent:social:test-pack-isolation" });
    assert.match(evaluationPrompt?.prependContext ?? "", /agent-context-pack agent="social" source="empty-graph-baseline"/);
    const afterEvaluationPrompt = new FederatedGraphStore({ stateRoot, legacyStateRoots: [], sqliteJournalMode: "delete" });
    assert.equal(afterEvaluationPrompt.contextPackCount("social"), baselinePackCount, "evaluation prompt build must not change the profile-initialized Pack");
    assert.equal(afterEvaluationPrompt.sessionPackBindingCount("social"), 0, "evaluation prompt build must not bind a session Pack");
    afterEvaluationPrompt.close();
    const injected = await beforePrompt?.({ prompt: "Use invoice OCR", messages: [] }, { agentId: "social", sessionKey: "agent:social:session-1" });
    assert.match(injected?.prependContext ?? "", /agent-context-pack agent="social" source="empty-graph-baseline"/);
    assert.match(injected?.prependContext ?? "", /graph_query/);
    const sameSession = await beforePrompt?.({ prompt: "different task", messages: [] }, { agentId: "social", sessionKey: "agent:social:session-1" });
    assert.equal(sameSession?.prependContext, injected?.prependContext);
    const afterRealPrompt = new FederatedGraphStore({ stateRoot, legacyStateRoots: [], sqliteJournalMode: "delete" });
    assert.equal(afterRealPrompt.contextPackCount("social"), 1);
    assert.equal(afterRealPrompt.sessionPackBindingCount("social"), 1);
    afterRealPrompt.close();
  } finally {
    // node:sqlite can retain a native Windows file handle until this test
    // process exits. The isolated test runner removes this exact directory
    // from a separate process after assertions complete.
  }
});

test("Social sync auditing uses the normalized operation envelope when the host omits tool params", async () => {
  const stateRoot = await mkdtemp(join(tmpdir(), "resident-social-sync-audit-"));
  try {
    const fake = fakeApi(stateRoot);
    if (!plugin.register) throw new Error("plugin register function is missing");
    plugin.register(fake.api);
    const afterTool = fake.hooks.get("after_tool_call");
    assert.ok(afterTool);
    afterTool?.({
      toolName: "social_qq",
      result: {
        content: [],
        details: {
          ok: true,
          operation: {
            source: "qq",
            query_scope: { action: "sync-target", target: "qq-group-synthetic" },
            sync_scope: { mode: "targeted", target: "qq-group-synthetic", account_wide: false },
            wrote: false,
            freshness: "stale",
            sync_state_stale: false,
            archive_updated_at: "2026-08-07T00:00:00.000Z",
            failure_stage: undefined,
          },
        },
      },
      durationMs: 42,
    }, { agentId: "social", sessionKey: "agent:social:real-sync-audit" });
    const store = new FederatedGraphStore({ stateRoot, legacyStateRoots: [] });
    try {
      const status = store.syncStatus("qq", "qq-group-synthetic");
      assert.deepEqual(status, {
        source: "qq", targetRef: "qq-group-synthetic", mode: "targeted_sync", wrote: false,
        lastSyncedAt: status?.lastSyncedAt,
        cursorAfter: undefined, archiveUpdatedAt: "2026-08-07T00:00:00.000Z", stale: true,
        freshness: "stale", durationMs: 42, failureStage: undefined,
      });
    } finally { store.close(); }
  } finally { await rm(stateRoot, { recursive: true, force: true }); }
});
