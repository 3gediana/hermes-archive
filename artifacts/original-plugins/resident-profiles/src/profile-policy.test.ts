import assert from "node:assert/strict";
import * as fs from "node:fs";
import * as path from "node:path";
import { runInNewContext } from "node:vm";
import test from "node:test";

type Agent = { id: string; tools?: { profile?: string; allow?: string[]; deny?: string[] }; model?: { primary?: string; fallbacks?: string[] } };

function policy(): any {
  const target = process.env.INTEGRATION_RESIDENT_CONFIG || "<DATA_ROOT>";
  return JSON.parse(fs.readFileSync(path.resolve(target), "utf8").replace(/^\uFEFF/, ""));
}

test("frontend agents expose domain tools plus graph_query, never long-term graph writes", () => {
  const config = policy();
  const agents = new Map<string, Agent>(config.agents.list.map((agent: Agent) => [agent.id, agent]));
  for (const id of ["social", "operator", "docs"]) {
    const agent = agents.get(id);
    assert.ok(agent);
    assert.equal(agent.tools?.allow?.includes("graph_query"), true);
    assert.equal(agent.tools?.allow?.includes("graph_tool_guidance"), true);
    assert.equal(agent.tools?.allow?.includes("graph_semantic_query"), false);
    assert.equal((agent.tools?.allow ?? []).some((name) => name.startsWith("resident_")), false);
    for (const forbidden of ["graph_admin_query", "graph_manage_node", "curator_submit_candidate", "graph_review_node", "context_compiler_publish"]) assert.equal(agent.tools?.allow?.includes(forbidden), false);
  }
});

test("only Main receives the read-only graph quality report", () => {
  const config = policy();
  const agents = new Map<string, Agent>(config.agents.list.map((agent: Agent) => [agent.id, agent]));
  const main = agents.get("main") as Agent & { tools?: { alsoAllow?: string[] } };
  assert.equal(main.tools?.alsoAllow?.includes("graph_quality_metrics"), true);
  for (const id of ["social", "operator", "docs", "network_weaver", "network_validator"]) {
    const agent = agents.get(id);
    assert.equal(agent?.tools?.allow?.includes("graph_quality_metrics"), false, `${id} must not receive graph_quality_metrics`);
  }
});

test("frontend residents keep a narrow domain tool surface and cannot delegate", () => {
  const config = policy();
  const agents = new Map<string, Agent & { subagents?: { allowAgents?: string[] } }>(config.agents.list.map((agent: Agent) => [agent.id, agent]));
  const domainTools = {
    social: ["social_wechat", "social_qq", "social_telegram", "social_media"],
    operator: ["operator_computer", "operator_android_node"],
    docs: ["docs_read", "docs_fill_template", "docs_inspect_template"],
  } as const;
  for (const [id, domain] of Object.entries(domainTools)) {
    const agent = agents.get(id);
    for (const tool of domain) assert.equal(agent?.tools?.allow?.includes(tool), true, `${id} must expose ${tool}`);
    for (const tool of ["graph_query", "graph_tool_guidance", "session_status"]) assert.equal(agent?.tools?.allow?.includes(tool), true, `${id} must expose ${tool}`);
    assert.deepEqual(Array.from(agent?.subagents?.allowAgents ?? []), []);
  }
});

test("backend roles are minimal and each role has one narrow responsibility", () => {
  const config = policy();
  const agents = new Map<string, Agent>(config.agents.list.map((agent: Agent) => [agent.id, agent]));
  const expected: Record<string, string[]> = {
    network_weaver: ["graph_query", "graph_write_session_knowledge"],
    network_validator: ["graph_maintenance_packet", "graph_maintain", "context_compiler_check", "context_compiler_publish"],
  };
  for (const [id, tools] of Object.entries(expected)) {
    const agent = agents.get(id);
    assert.ok(agent, `missing ${id}`);
    for (const tool of tools) assert.equal(agent.tools?.allow?.includes(tool), true, `${id} must expose ${tool}`);
    for (const forbidden of ["social_qq", "social_wechat", "social_telegram", "operator_computer", "docs_read", "message"]) {
      assert.equal(agent.tools?.allow?.includes(forbidden), false, `${id} may not use ${forbidden}`);
    }
  }
});

test("Android remains unbound and the graph uses the Hermes resident root", () => {
  const config = policy();
  const android = config.agents.list.find((agent: Agent) => agent.id === "android");
  assert.equal(android, undefined);
  const resident = config.plugins.entries["resident-profiles"].config;
  assert.equal(resident.stateRoot, "<DATA_ROOT>");
  assert.deepEqual([...resident.legacyStateRoots], []);
});
