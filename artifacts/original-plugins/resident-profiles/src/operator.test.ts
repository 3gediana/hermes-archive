import assert from "node:assert/strict";
import { mkdtemp, rm, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import { join } from "node:path";
import test from "node:test";
import plugin from "./index.js";
import { operatorTools, toAgentToolResult, type AsyncCommandRunner, type FetchLike } from "./operator.js";

const PNG_BYTES = Buffer.from("89504e470d0a1a0a0000000d49484452", "hex");
const PNG_BASE64 = PNG_BYTES.toString("base64");

function jsonResponse(value: unknown, status = 200) {
  return new Response(JSON.stringify(value), { status, headers: { "content-type": "application/json" } });
}

test("computer preserves native image blocks and forwards cancellation", async () => {
  let invocation: { command: string; args: string[]; signal?: AbortSignal; maxOutputBytes?: number } | undefined;
  const runner: AsyncCommandRunner = async (command, args, options) => {
    invocation = { command, args, signal: options?.signal, maxOutputBytes: options?.maxOutputBytes };
    return { stdout: JSON.stringify({ content: [
      { type: "text", text: "captured" },
      { type: "image", data: PNG_BASE64, mimeType: "image/png" },
    ], details: { hwnd: 42 } }), stderr: "", status: 0 };
  };
  const controller = new AbortController();
  const result = await operatorTools({ runner })[0].execute("call-1", { tool: "get_app_state", args: { app: "Telegram" } }, controller.signal);
  assert.equal(invocation?.command.endsWith("open-computer-use.exe"), true);
  assert.deepEqual(invocation?.args, ["call", "get_app_state", "--args", '{"app":"Telegram"}']);
  assert.equal(invocation?.signal, controller.signal);
  assert.equal(invocation?.maxOutputBytes, 16 * 1024 * 1024);
  assert.deepEqual(result.content[1], { type: "image", data: PNG_BASE64, mimeType: "image/png" });
});

test("computer rejects oversized decoded base64 images", async () => {
  const runner: AsyncCommandRunner = async () => ({
    stdout: JSON.stringify({ content: [{ type: "image", data: "aW1hZ2U=", mimeType: "image/png" }] }),
    stderr: "", status: 0,
  });
  await assert.rejects(
    () => operatorTools({ runner, maxImageBytes: 4 })[0].execute("large", { tool: "get_app_state", args: { app: "Telegram" } }),
    /decoded image exceeds 4 bytes/,
  );
});

test("native result rejects malformed content", async () => {
  await assert.rejects(
    () => toAgentToolResult({ content: [{ type: "image", data: "", mimeType: "image/png" }] }),
    /invalid image content data/,
  );
});

test("native result details omit media content by default", async () => {
  const result = await toAgentToolResult({
    content: [{ type: "image", data: PNG_BASE64, mimeType: "image/png" }],
    isError: false,
    operation: "screenshot",
  });
  assert.deepEqual(result.details, { isError: false, operation: "screenshot" });
});

test("registerTool routes native operator tools only to the operator leaf", async () => {
  const root = await mkdtemp(join(tmpdir(), "resident-register-"));
  try {
    let factory: ((context: { agentId?: string }) => Array<{ name: string }> | null) | undefined;
    let names: string[] = [];
    (plugin.register as (api: any) => void)({
      pluginConfig: { stateRoot: root },
      registerTool(value: typeof factory, metadata: { names?: string[] }) {
        factory = value;
        names = metadata.names ?? [];
      },
    });
    assert.equal(typeof factory, "function");
    assert.deepEqual(
      factory!({ agentId: "main" })?.map((tool) => tool.name),
      ["graph_status", "main_public_discussion_search"],
    );
    for (const agentId of ["social", "docs"]) {
      assert.equal(factory!({ agentId })?.some((tool) => tool.name.startsWith("operator_")), false);
    }
    assert.deepEqual(factory!({ agentId: "operator" })?.filter((tool) => tool.name.startsWith("operator_")).map((tool) => tool.name), ["operator_computer", "operator_android_node"]);
    assert.equal(names.includes("operator_computer"), true);
    assert.equal(names.includes("operator_android_node"), true);
    assert.equal(names.includes("operator_webbridge"), false, "Kimi WebBridge was removed in favor of the ChromeDevTools MCP");
  } finally { await rm(root, { recursive: true, force: true }); }
});

test("effectful operator actions run after their required observation", async () => {
  const computer = operatorTools({ runner: async () => ({ stdout: "{}", stderr: "", status: 0 }) })[0];
  await computer.execute("observe", { tool: "get_app_state", args: { app: "Telegram" } });
  await computer.execute("click", { tool: "click", args: { app: "Telegram", element_index: "1" } });
});
