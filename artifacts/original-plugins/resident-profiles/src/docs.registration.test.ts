import assert from "node:assert/strict";
import { mkdtemp, rm } from "node:fs/promises";
import { tmpdir } from "node:os";
import { join } from "node:path";
import test from "node:test";
import type { OpenClawPluginApi, OpenClawPluginToolFactory } from "openclaw/plugin-sdk/plugin-entry";
import plugin from "./index.js";

test("real plugin registerTool chain exposes docs and read-only graph query as native tools", async () => {
  const stateRoot = await mkdtemp(join(tmpdir(), "resident-docs-native-"));
  try {
    let factory: OpenClawPluginToolFactory | undefined;
    let registeredNames: string[] | undefined;
    const api = {
      pluginConfig: {
        stateRoot,
        python: "python-test",
      },
      registerTool(
        value: OpenClawPluginToolFactory,
        options: { names: string[] },
      ) {
        factory = value;
        registeredNames = options.names;
      },
    };

    if (!plugin.register) throw new Error("plugin register function is missing");
    plugin.register(api as unknown as OpenClawPluginApi);

    assert.equal(typeof factory, "function");
    assert.ok(registeredNames?.includes("docs_read"));
    assert.ok(registeredNames?.includes("docs_fill_template"));
    assert.ok(registeredNames?.includes("graph_query"));
    const registeredFactory = factory;
    assert.ok(registeredFactory);
    const tools = registeredFactory({
      agentId: "docs",
      workspaceDir: stateRoot,
      fsPolicy: { workspaceOnly: true },
      sessionKey: "agent:docs:test",
    }) as Array<Record<string, any>> | null | undefined;
    assert.ok(tools);
    const names = tools?.map((tool) => tool.name) ?? [];
  assert.deepEqual(names.slice(0, 3), ["docs_read", "docs_fill_template", "docs_inspect_template"]);
    assert.deepEqual(names.slice(3), ["graph_query", "graph_tool_guidance"]);
    for (const tool of tools ?? []) {
      assert.equal(typeof tool.execute, "function");
      assert.equal(typeof tool.description, "string");
      assert.equal(typeof tool.parameters, "object");
    }

    const graphQuery = tools?.find((tool) => tool.name === "graph_query");
    const graphResult = await graphQuery?.execute("query", { query: "invoice" });
    const graph = JSON.parse(graphResult.content[0].text);
    assert.deepEqual(graph.namespaces, ["private:docs", "shared:core"]);
    assert.deepEqual(graph.nodes, []);
    assert.deepEqual(
      (registeredFactory({ agentId: "main" }) as Array<{ name: string }>).map((tool) => tool.name),
      ["graph_status", "main_public_discussion_search"],
    );
    assert.deepEqual(((registeredFactory({ agentId: "fact_curator" }) as Array<{ name: string }> | null) ?? []).map((tool) => tool.name), []);
  } finally {
    await rm(stateRoot, { recursive: true, force: true });
  }
});
