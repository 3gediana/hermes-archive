import assert from "node:assert/strict";
import test from "node:test";
import {
  buildQqInvocation,
  buildMediaInvocation,
  buildTelegramInvocation,
  buildWechatInvocation,
  createSocialTools,
  type AsyncCommandRunner,
} from "./social.js";
import { Type } from "./tooling.js";

const WECHAT = "<DATA_ROOT>";
const QQ = "<DATA_ROOT>";

test("WeChat search uses the D: archive wrapper and opaque entityRef filter", () => {
  const invocation = buildWechatInvocation({
    action: "search", query: "parking", target: "wechat:entity/abc", limit: 25,
  }, "python.exe");
  assert.equal(invocation.command, "python.exe");
  assert.deepEqual(invocation.args, [
    WECHAT, "indexed-search", "parking", "--chat", "wechat:entity/abc", "--mode", "fuzzy", "--limit", "25",
  ]);
});

test("WeChat contacts query the D: directory before limiting and never pass source IDs", () => {
  assert.deepEqual(buildWechatInvocation({ action: "contacts", query: "Alice", limit: 10 }, "python.exe").args, [
    WECHAT, "directory", "Alice", "--limit", "10",
  ]);
  assert.deepEqual(buildWechatInvocation({ action: "contacts", groups: true, limit: 10 }, "python.exe").args, [
    WECHAT, "directory", "--entity-type", "group", "--limit", "10",
  ]);
});

test("WeChat foreground schema stays small and advertises directory-first routing", () => {
  assert.deepEqual(buildWechatInvocation({ action: "status" }, "python.exe").args, [WECHAT, "status"]);
  assert.deepEqual(buildWechatInvocation({ action: "health" }, "python.exe").args, [WECHAT, "health"]);
  const tools = createSocialTools({ python: "python.exe" }, { Type, run: async () => ({ ok: true }) });
  const wechat = tools.find((tool) => tool.name === "social_wechat");
  assert.ok(wechat);
  assert.match(wechat.description, /use directory only for ambiguity/);
  assert.match(wechat.description, /scope=local_archive/);
  assert.doesNotMatch(wechat.description, /capture\/refresh/);
});

test("WeChat messages and capture use the production wrapper contract", () => {
  assert.deepEqual(buildWechatInvocation({
    action: "messages", target: "wechat:entity/abc", after: "7", start: "100", end: "200",
  }, "python.exe").args, [
    WECHAT, "messages", "wechat:entity/abc", "--limit", "100",
    "--after", "7", "--start", "100", "--end", "200",
  ]);
  assert.throws(() => buildWechatInvocation({ action: "capture" }, "python.exe"), /capture requires confirm_incremental=true/);
  assert.deepEqual(buildWechatInvocation({ action: "capture", confirm_incremental: true }, "python.exe").args, [WECHAT, "capture"]);
  assert.throws(() => buildWechatInvocation({ action: "refresh" }, "python.exe"), /refresh requires confirm_incremental=true/);
  assert.deepEqual(buildWechatInvocation({ action: "refresh", confirm_incremental: true }, "python.exe").args, [WECHAT, "refresh"]);
});

test("QQ search uses the production wrapper rather than direct core RPC", () => {
  const invocation = buildQqInvocation({
    action: "search", query: "parking", group: "project", after: "2026-08-01", limit: 20,
  });
  assert.equal(invocation.command, "<DATA_ROOT>");
  assert.deepEqual(invocation.args, [
    QQ, "search", "--query", "parking", "--group", "project",
    "--after", "2026-08-01", "--limit", "20",
  ]);
  assert.equal(invocation.options.input, undefined);
});

test("QQ semantic search requires explicit external-embedding consent and stays scoped", () => {
  assert.throws(() => buildQqInvocation({ action: "semantic_search", query: "same failure", group: "project" }), /confirm_embedding=true/);
  assert.throws(() => buildQqInvocation({ action: "semantic_search", query: "same failure", confirm_embedding: true }), /requires one explicit object/);
  assert.deepEqual(buildQqInvocation({ action: "semantic_search", query: "same failure", group: "project", confirm_embedding: true, limit: 12 }).args, [
    QQ, "semantic_search", "--query", "same failure", "--group", "project", "--limit", "12", "--allow-external-embedding",
  ]);
});

test("QQ target sync is guarded while account-wide refresh is not exposed", () => {
  assert.throws(() => buildQqInvocation({ action: "refresh" }), /unsupported QQ action/);
  assert.throws(() => buildQqInvocation({ action: "sync-target", group: "AI Infra" }), /sync-target requires confirm_incremental=true/);
  assert.throws(() => buildQqInvocation({ action: "sync-target", confirm_incremental: true }), /exactly one explicit group or contact/);
  assert.deepEqual(buildQqInvocation({ action: "sync-target", group: "AI Infra", confirm_incremental: true }).args, [
    QQ, "sync-target", "--group", "AI Infra", "--limit", "100", "--confirm-target-sync", "--timeout", "300",
  ]);
  assert.throws(() => buildQqInvocation({ action: "hydrate_group" }), /hydrate_group group is required/);
  assert.throws(() => buildQqInvocation({ action: "latest" }), /latest requires exactly one explicit group or contact/);
  assert.deepEqual(buildQqInvocation({ action: "latest", object: "qq-group-opaque" }).args, [
    QQ, "latest", "--group", "qq-group-opaque", "--limit", "20",
  ]);
  assert.throws(() => buildQqInvocation({ action: "recent", limit: 3 }), /recent requires one explicit group or contact/);
  assert.deepEqual(buildQqInvocation({ action: "recent", contact: "qq-c2c-opaque", limit: 3 }).args, [
    QQ, "recent", "--contact", "qq-c2c-opaque", "--limit", "3",
  ]);
});

test("QQ sync result separates archive content from sync-state writes", async () => {
  const run: AsyncCommandRunner = async () => ({
    ok: true,
    archiveContentWritten: false,
    syncStateWritten: true,
    archiveStale: true,
    syncStateStale: false,
    archiveUpdatedAt: "2026-08-06T13:54:01+08:00",
    failureStage: null,
  });
  const tools = createSocialTools({ python: "python.exe" }, { Type, run, formatResult: (value) => value });
  const qq = tools.find((tool) => tool.name === "social_qq");
  assert.ok(qq);
  const result = await qq.execute("call-qq-sync", {
    action: "sync-target", group: "qq-group-opaque", confirm_incremental: true,
  }) as any;
  assert.equal(result.operation.wrote, false);
  assert.equal(result.operation.sync_state_written, true);
  assert.equal(result.operation.stale, true);
  assert.equal(result.operation.freshness, "stale");
  assert.equal(result.operation.sync_state_stale, false);
  assert.equal(result.operation.archive_updated_at, "2026-08-06T13:54:01+08:00");
  assert.equal(result.operation.failure_stage, undefined);
});

test("QQ hydrate_group remains a local read rather than a refresh", async () => {
  const run: AsyncCommandRunner = async () => ({ ok: true, messageCount: 1 });
  const tools = createSocialTools({ python: "python.exe" }, { Type, run, formatResult: (value) => value });
  const qq = tools.find((tool) => tool.name === "social_qq");
  assert.ok(qq);
  const result = await qq.execute("call-qq-hydrate", { action: "hydrate_group", group: "qq-group-opaque" }) as any;
  assert.equal(result.operation.local_read_only, true);
  assert.equal(result.operation.wrote, false);
  assert.equal(result.operation.sync_scope, undefined);
});

test("Social query scope, object, and time range are explicit and safe by default", () => {
  assert.deepEqual(buildTelegramInvocation({ action: "messages", object: "-100123", time_start: "2026-08-01", time_end: "2026-08-02" }, "python.exe").args, [
    "<DATA_ROOT>", "messages", "-100123", "--limit", "100", "--start", "2026-08-01", "--end", "2026-08-02",
  ]);
  assert.throws(() => buildTelegramInvocation({ action: "search", query: "AI Infra" }, "python.exe"), /requires one explicit object/);
  assert.deepEqual(buildTelegramInvocation({ action: "search", query: "AI Infra", scope: "local_archive", time_start: "2026-08-01" }, "python.exe").args, [
    "<DATA_ROOT>", "search", "AI Infra", "--limit", "30", "--start", "2026-08-01",
  ]);
  assert.deepEqual(buildQqInvocation({ action: "search", query: "AI Infra", object: "qq-group-opaque", time_start: "2026-08-01", time_end: "2026-08-02" }).args, [
    QQ, "search", "--query", "AI Infra", "--group", "qq-group-opaque", "--after", "2026-08-01", "--before", "2026-08-02", "--limit", "30",
  ]);
});

test("QQ contacts can list the full human-readable directory without a number", () => {
  assert.deepEqual(buildQqInvocation({ action: "contacts" }).args, [QQ, "contacts"]);
  assert.deepEqual(buildQqInvocation({ action: "contacts", query: "Alice" }).args, [QQ, "contacts", "--query", "Alice"]);
});

test("QQ tool makes directory-first contact routing explicit", () => {
  const tools = createSocialTools({ python: "python.exe" }, { Type, run: async () => ({ ok: true }) });
  const qq = tools.find((tool) => tool.name === "social_qq");
  assert.ok(qq);
  assert.match(qq.description, /Resolve a group with groups or a contact with contacts/);
  assert.match(qq.description, /Use latest for newest readable messages/);
  assert.match(qq.description, /no account-wide refresh/);
});

test("Telegram search uses one positional query and never duplicates --query", () => {
  const invocation = buildTelegramInvocation({
    action: "search", query: "meeting", target: "-100123",
    start: "2026-08-01", end: "2026-08-02", limit: 30,
  }, "python.exe");
  assert.deepEqual(invocation.args, [
    "<DATA_ROOT>",
    "search", "meeting", "--chat", "-100123", "--limit", "30",
    "--start", "2026-08-01", "--end", "2026-08-02",
  ]);
});

test("Telegram sessions and guarded sync-target match the real CLI", () => {
  assert.deepEqual(buildTelegramInvocation({
    action: "sessions", query: "project", groups: true, limit: 15,
  }, "python.exe").args, [
    "<DATA_ROOT>",
    "sessions", "--query", "project", "--groups", "--limit", "15",
  ]);
  assert.throws(() => buildTelegramInvocation({ action: "sync-target", target: "-100123" }, "python.exe"), /confirm_incremental=true/);
});

test("chat-returning actions enforce bounded limits and output caps", () => {
  assert.throws(() => buildWechatInvocation({ action: "sessions", limit: 201 }, "python.exe"), /sessions limit must be an integer from 1 to 200/);
  assert.throws(() => buildQqInvocation({ action: "search", query: "x", scope: "local_archive", limit: 201 }), /search limit must be an integer from 1 to 200/);
  assert.throws(() => buildTelegramInvocation({ action: "messages", target: "1", limit: 501 }, "python.exe"), /messages limit must be an integer from 1 to 500/);
  const wechat = buildWechatInvocation({ action: "contacts" }, "python.exe");
  assert.equal(wechat.options.maxOutputBytes, 2 * 1024 * 1024);
  const qq = buildQqInvocation({ action: "recent", contact: "qq-c2c-opaque" });
  assert.deepEqual(qq.args.slice(-2), ["--limit", "50"]);
});

test("media export is explicit, conversation-scoped, and type-scoped", () => {
  assert.deepEqual(buildMediaInvocation({ action: "export", platform: "wechat", conversation: "wechat:entity/abc", kind: "image", time_start: "2026-08-01", limit: 2 }, "python.exe").args, [
    "<DATA_ROOT>", "wechat-images", "wechat:entity/abc", "--kind", "image", "--limit", "2", "--since", "2026-08-01",
  ]);
  assert.deepEqual(buildMediaInvocation({ action: "export", platform: "qq", conversation: "qq-group-1102504490", kind: "audio" }, "python.exe").args, [
    "<DATA_ROOT>", "qq-media", "qq-group-1102504490", "--kind", "audio", "--limit", "10",
  ]);
  assert.throws(() => buildMediaInvocation({ action: "export", platform: "wechat", kind: "image" }, "python.exe"), /social_media conversation/);
  assert.throws(() => buildMediaInvocation({ action: "export", platform: "wechat", conversation: "x", kind: "video", limit: 51 }, "python.exe"), /social_media limit/);
});

test("tool execution injects the async runner and forwards cancellation", async () => {
  const calls: Array<{ command: string; args: string[]; signal?: AbortSignal; timeoutMs?: number; maxOutputBytes?: number }> = [];
  const run: AsyncCommandRunner = async (command, args, options) => {
    calls.push({ command, args, signal: options?.signal, timeoutMs: options?.timeoutMs, maxOutputBytes: options?.maxOutputBytes });
    return { ok: true };
  };
  const tools = createSocialTools({ python: "python.exe" }, { Type, run, formatResult: (value) => value });
  const telegram = tools.find((tool) => tool.name === "social_telegram");
  assert.ok(telegram);
  const controller = new AbortController();
  const result = await telegram.execute("call-1", { action: "status" }, controller.signal) as any;
  assert.equal(result.ok, true);
  assert.equal(result.operation.source, "telegram");
  assert.equal(result.operation.wrote, false);
  assert.equal(result.operation.stale, null);
  assert.equal(result.operation.freshness, "unknown");
  assert.deepEqual(result.data, { ok: true });
  assert.equal(calls.length, 1);
  assert.equal(calls[0].signal, controller.signal);
  assert.equal(calls[0].timeoutMs, 120_000);
  assert.equal(calls[0].maxOutputBytes, 2 * 1024 * 1024);
});
