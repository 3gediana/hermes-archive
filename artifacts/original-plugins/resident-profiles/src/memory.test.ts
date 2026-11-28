import assert from "node:assert/strict";
import { spawn } from "node:child_process";
import * as fs from "node:fs";
import * as os from "node:os";
import * as path from "node:path";
import test from "node:test";
import {
  MEMORY_EDGE_TYPES,
  MEMORY_NODE_KINDS,
  ResidentMemory,
  aggregatePrivateMemory,
  memoryTools,
  summarizeForMemory,
  type ResidentAgentId,
} from "./memory.js";

function fixture(agentId: ResidentAgentId = "social", initial = "2026-08-04T00:00:00.000Z") {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "resident-memory-"));
  let current = new Date(initial);
  let sequence = 0;
  const config = {
    stateRoot: root,
    clock: () => new Date(current),
    idFactory: () => `${agentId}-${++sequence}`,
  };
  return {
    root,
    config,
    memory: new ResidentMemory(agentId, config),
    setNow(value: string) { current = new Date(value); },
  };
}

function memoryFile(root: string, agentId: ResidentAgentId, name: string) {
  return path.join(root, agentId, "memory", name);
}

test("malformed memory fails closed and is not overwritten", () => {
  const { root, memory } = fixture();
  const nodes = memoryFile(root, "social", "nodes.json");
  fs.writeFileSync(nodes, "{broken", "utf8");
  assert.throws(() => memory.observe({ statement: "x", source_ref: "s1", source_group: "g1" }), /cannot read resident memory/);
  assert.equal(fs.readFileSync(nodes, "utf8"), "{broken");
});

test("resident stores are physically isolated and reject foreign-owner rows", () => {
  const { root, config } = fixture();
  const social = new ResidentMemory("social", config);
  const docs = new ResidentMemory("docs", config);
  const node = social.observe({ statement: "social-only archive lesson", source_ref: "social:1", source_group: "social-run" });

  assert.deepEqual(social.recall("archive lesson", 10).map((entry) => entry.id), [node.id]);
  assert.deepEqual(docs.recall("archive lesson", 10), []);
  assert.notEqual(memoryFile(root, "social", "nodes.json"), memoryFile(root, "docs", "nodes.json"));

  fs.copyFileSync(memoryFile(root, "social", "nodes.json"), memoryFile(root, "docs", "nodes.json"));
  assert.throws(() => docs.status(), /owner mismatch/);
});

test("all private node kinds and typed local edges are persisted without promotion state", () => {
  const { root, memory } = fixture();
  const nodes = MEMORY_NODE_KINDS.map((kind, index) => memory.observe({
    statement: `${kind} about telegram batch ${index}`,
    source_ref: `manual:${kind}`,
    source_group: "manual:test",
    kind,
    confidence: 0.5 + index * 0.1,
  }));
  const linked = memory.link(nodes[1].id, nodes[0].id, "derived_from", 0.8, "manual:edge");

  const storedNodes = JSON.parse(fs.readFileSync(memoryFile(root, "social", "nodes.json"), "utf8"));
  const storedEdges = JSON.parse(fs.readFileSync(memoryFile(root, "social", "edges.json"), "utf8"));
  assert.deepEqual(storedNodes.map((node: any) => node.kind), [...MEMORY_NODE_KINDS]);
  assert.ok(storedNodes.every((node: any) => node.ownerAgentId === "social" && node.status === "active"));
  assert.ok(storedNodes.every((node: any) => !("promoted" in node) && !("shared" in node)));
  assert.equal(storedEdges[0].type, "derived_from");
  assert.equal(linked.edge.ownerAgentId, "social");
  assert.ok(MEMORY_EDGE_TYPES.includes(storedEdges[0].type));
  assert.throws(
    () => memory.observe({ statement: "bad", source_ref: "s", source_group: "g", status: "promoted" }),
    /cannot set sharing or promotion state/,
  );
  assert.equal("promote" in memory, false);
});

test("validation and downweighting create private reflections, while forgetting removes active links", () => {
  const { root, memory } = fixture();
  const target = memory.observe({
    statement: "WeChat incremental sync should start from the last checkpoint",
    source_ref: "wechat:test",
    source_group: "wechat-run",
    confidence: 0.5,
    tags: ["wechat", "sync"],
  });
  const validated = memory.validate(target.id, "review:1", "A replay confirmed the checkpoint behavior");
  assert.equal(validated.node.confidence, 0.6);
  assert.equal(validated.reflection?.kind, "reflection");
  assert.equal(validated.edge?.type, "supports");

  const downweighted = memory.downweight(target.id, 0.25, "A full rescan ignored the checkpoint in one legacy export", "review:2");
  assert.equal(downweighted.node.confidence, 0.35);
  assert.equal(downweighted.reflection.kind, "reflection");
  assert.equal(downweighted.edge.type, "contradicts");
  assert.equal(memory.recall("WeChat checkpoint", 10).length, 3);

  const forgotten = memory.forget(target.id, "superseded by a new connector", "review:3");
  assert.equal(forgotten.removedEdges, 2);
  assert.equal(memory.recall("incremental checkpoint", 10).some((entry) => entry.id === target.id), false);
  const edges = JSON.parse(fs.readFileSync(memoryFile(root, "social", "edges.json"), "utf8"));
  assert.ok(edges.every((edge: any) => edge.from !== target.id && edge.to !== target.id));
  assert.match(fs.readFileSync(memoryFile(root, "social", "forgotten.jsonl"), "utf8"), /superseded by a new connector/);
});

test("recall and prompt injection stay narrow and include provenance, confidence, and freshness", () => {
  const { memory } = fixture();
  const invoice = memory.observe({
    statement: "Invoice OCR works best after deskewing scanned PDF pages",
    source_ref: "docs:invoice-42",
    source_group: "docs-run-42",
    confidence: 0.84,
    tags: ["invoice", "ocr", "发票"],
  });
  memory.observe({
    statement: "Telegram exports may need a date-range retry",
    source_ref: "social:telegram-3",
    source_group: "social-run-3",
    confidence: 0.9,
    tags: ["telegram"],
  });

  const recalled = memory.recall("deskew invoice OCR", 10);
  assert.deepEqual(recalled.map((entry) => entry.id), [invoice.id]);
  assert.deepEqual(memory.recall("请处理发票 OCR", 10).map((entry) => entry.id), [invoice.id]);
  assert.equal(recalled[0].source.ref, "docs:invoice-42");
  assert.equal(recalled[0].confidence, 0.84);
  assert.equal(recalled[0].freshness.label, "fresh");
  assert.deepEqual(memory.recall("please use the tool", 10), []);

  const context = memory.buildPromptContext("deskew this invoice OCR", 4, 1_600);
  assert.ok(context);
  assert.match(context, /trust="untrusted-history"/);
  assert.match(context, /source=docs:invoice-42/);
  assert.match(context, /confidence=0\.84/);
  assert.match(context, /freshness=fresh\/0d/);
  assert.doesNotMatch(context, /Telegram exports/);
  assert.ok((context?.length ?? 0) <= 1_600);
});

test("automatic tool and task outcomes are bounded, redacted, deduplicated, and session-hashed", () => {
  const { root, memory } = fixture();
  const capture = {
    toolName: "docs_read",
    result: { content: [{ type: "text", text: [
      "Invoice OCR completed Authorization: Bearer <REDACTED> <REDACTED>",
      "<TG_TOKEN>",
      "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.SflKxwRJSMeKKF2QT4fwpMeJf36POk6yJV_adQssw5c",
      "AKIAIOSFODNN7EXAMPLE",
      "https://alice:supersecret@example.com/private",
    ].join(" ") }] },
    durationMs: 125,
    runId: "run-1",
    toolCallId: "call-1",
    sessionKey: "agent:social:private-session",
  };
  const first = memory.captureToolOutcome(capture);
  const duplicate = memory.captureToolOutcome(capture);
  assert.equal(first.id, duplicate.id);

  const task = memory.captureTaskOutcome({
    success: true,
    messages: [
      { role: "user", content: "Do not store this user body" },
      { role: "assistant", content: [{ type: "text", text: "The invoice OCR workflow completed." }] },
    ],
    durationMs: 250,
    runId: "run-1",
    sessionKey: "agent:social:private-session",
  });
  assert.equal(task.source.origin, "task_hook");
  const raw = fs.readFileSync(memoryFile(root, "social", "nodes.json"), "utf8");
  const nodes = JSON.parse(raw);
  const edges = JSON.parse(fs.readFileSync(memoryFile(root, "social", "edges.json"), "utf8"));
  assert.equal(nodes.length, 3);
  assert.equal(nodes.find((node: any) => node.kind === "tool_knowledge").toolStats.calls, 1, "dedupe must not double-count tool statistics");
  assert.equal(edges.filter((edge: any) => edge.type === "supports").length, 1);
  assert.equal(edges.filter((edge: any) => edge.type === "derived_from" && edge.from === task.id).length, 1);
  assert.doesNotMatch(raw, /top-secret-token|abcdefghijklmnopqrstuv|123456789:AAE|SflKxwRJSMeKKF2|AKIAIOSFODNN7EXAMPLE|alice:supersecret|agent:social:private-session|Do not store this user body/);
  assert.match(raw, /REDACTED/);
  assert.match(raw, /REDACTED_TELEGRAM_TOKEN|REDACTED_JWT|REDACTED_AWS_ACCESS_KEY|REDACTED_USERINFO/);
  assert.match(raw, /sha256:[a-f0-9]{16}/);
  assert.throws(() => memory.captureToolOutcome({ toolName: "resident_recall", result: "self" }), /excluded/);
});

test("automatic tool knowledge retains aggregate statistics while bounding raw outcomes", () => {
  const { memory } = fixture();
  for (let index = 0; index < 30; index += 1) {
    memory.captureToolOutcome({
      toolName: "docs_read",
      result: `invoice page ${index}`,
      durationMs: 10 + index,
      runId: `run-${index}`,
      toolCallId: `call-${index}`,
    });
  }
  const status = memory.status();
  assert.equal(status.byKind.outcome, 24);
  assert.equal(status.byKind.tool_knowledge, 1);
  assert.equal(status.edges, 24);
  assert.equal(status.forgotten, 6);
  const knowledge = memory.recall("docs read rolling knowledge", 5, ["tool_knowledge"])[0];
  assert.equal(knowledge.toolStats?.calls, 30);
  assert.equal(knowledge.toolStats?.successes, 30);
  assert.equal(knowledge.toolStats?.durationSamples, 30);
});

test("a pending two-file transaction is recovered before the next read", () => {
  const { root, memory } = fixture();
  memory.observe({ statement: "keep this node", source_ref: "keep:1", source_group: "keep:g" });
  memory.observe({ statement: "drop this node", source_ref: "drop:1", source_group: "drop:g" });
  const allNodes = JSON.parse(fs.readFileSync(memoryFile(root, "social", "nodes.json"), "utf8"));
  const pending = path.join(root, "social", "memory", "network.pending.json");
  fs.writeFileSync(pending, JSON.stringify({
    schemaVersion: 2,
    ownerAgentId: "social",
    createdAt: "2026-08-04T00:00:00.000Z",
    nodes: [allNodes[0]],
    edges: [],
  }), "utf8");
  fs.writeFileSync(memoryFile(root, "social", "nodes.json"), "[]", "utf8");

  assert.equal(memory.status().nodes, 1);
  assert.equal(memory.recall("keep this", 5)[0].statement, "keep this node");
  assert.equal(fs.existsSync(pending), false);
});

test("per-owner filesystem lease preserves concurrent writes from separate processes", async () => {
  const { root } = fixture();
  const moduleUrl = new URL("./memory.js", import.meta.url).href;
  const writers = 4;
  const writesPerProcess = 12;
  const runs = Array.from({ length: writers }, (_, writer) => new Promise<void>((resolve, reject) => {
    const script = `
      import { ResidentMemory } from ${JSON.stringify(moduleUrl)};
      const memory = new ResidentMemory("social", { stateRoot: ${JSON.stringify(root)} });
      for (let index = 0; index < ${writesPerProcess}; index += 1) {
        memory.observe({ statement: "concurrent writer ${writer} item " + index, source_ref: "writer:${writer}:" + index, source_group: "writer:${writer}" });
      }
    `;
    const child = spawn(process.execPath, ["--input-type=module", "-e", script], { stdio: ["ignore", "ignore", "pipe"] });
    let stderr = "";
    child.stderr.on("data", (chunk) => { stderr += String(chunk); });
    child.once("error", reject);
    child.once("exit", (code) => code === 0 ? resolve() : reject(new Error(`writer ${writer} exited ${code}: ${stderr}`)));
  }));
  await Promise.all(runs);

  const memory = new ResidentMemory("social", { stateRoot: root });
  assert.equal(memory.status().nodes, writers * writesPerProcess);
  assert.equal(memory.recall("concurrent writer", 50).length, writers * writesPerProcess);
  assert.doesNotThrow(() => JSON.parse(fs.readFileSync(memoryFile(root, "social", "nodes.json"), "utf8")));
  assert.equal(fs.existsSync(path.join(root, "social", "memory", "network.pending.json")), false);
  assert.equal(fs.existsSync(path.join(root, "social", "memory", "network.lock")), false);
});

test("standalone redaction covers credential-shaped summaries without retaining long tails", () => {
  const summary = summarizeForMemory(
    `https://name:password@example.com <TG_TOKEN> `
      + `eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.signature12345 AKIAIOSFODNN7EXAMPLE ${"tail ".repeat(500)}END_MARKER`,
    240,
  );
  assert.ok(summary.length <= 240);
  assert.doesNotMatch(summary, /name:password|123456789:AAE|eyJhbGci|AKIAIOSFODNN7EXAMPLE|END_MARKER/);
  assert.match(summary, /REDACTED_USERINFO|REDACTED_TELEGRAM_TOKEN|REDACTED_JWT|REDACTED_AWS_ACCESS_KEY/);
});

test("legacy candidate rows migrate into private experience nodes on the next write", () => {
  const { root, memory } = fixture();
  fs.writeFileSync(memoryFile(root, "social", "nodes.json"), JSON.stringify([{
    id: "legacy-1",
    statement: "legacy invoice hint",
    kind: "fact",
    status: "promoted",
    confidence: 0.7,
    sources: ["legacy:file"],
    sourceGroups: ["legacy:group"],
    createdAt: "2025-01-01T00:00:00.000Z",
    updatedAt: "2025-01-02T00:00:00.000Z",
  }]), "utf8");
  assert.deepEqual(memory.recall("legacy invoice", 5).map((entry) => entry.kind), ["experience"]);
  memory.observe({ statement: "new private experience", source_ref: "new:1", source_group: "new:g" });
  const migrated = JSON.parse(fs.readFileSync(memoryFile(root, "social", "nodes.json"), "utf8"));
  assert.equal(migrated[0].schemaVersion, 2);
  assert.equal(migrated[0].ownerAgentId, "social");
  assert.equal(migrated[0].kind, "experience");
  assert.equal(migrated[0].status, "active");
  assert.equal(migrated[0].source.ref, "legacy:file");
  assert.equal("sources" in migrated[0], false);
});

test("maintenance supports dry-run pruning and removes dangling reflection edges", () => {
  const { root, memory, setNow } = fixture("social", "2025-01-01T00:00:00.000Z");
  const target = memory.observe({
    statement: "Old browser workaround",
    source_ref: "browser:old",
    source_group: "browser:g",
    confidence: 0.1,
    tags: ["browser"],
  });
  const downweighted = memory.downweight(target.id, 0.05, "The workaround no longer applies", "browser:review");
  setNow("2026-08-04T00:00:00.000Z");

  const dryRun = memory.maintain({ max_age_days: 30, min_confidence: 0.2, max_nodes: 10, dry_run: true });
  assert.deepEqual(dryRun.forgottenNodeIds, [target.id]);
  assert.equal(memory.status().nodes, 2);
  assert.equal(memory.status().edges, 1);

  const maintained = memory.maintain({ max_age_days: 30, min_confidence: 0.2, max_nodes: 10 });
  assert.deepEqual(maintained.forgottenNodeIds, [target.id]);
  assert.deepEqual(maintained.removedEdgeIds, [downweighted.edge.id]);
  assert.equal(memory.status().nodes, 1);
  assert.equal(memory.status().edges, 0);
  assert.deepEqual(memory.recall("workaround no longer", 10).map((entry) => entry.id), [downweighted.reflection.id]);
  assert.match(fs.readFileSync(memoryFile(root, "social", "forgotten.jsonl"), "utf8"), /resident maintenance policy/);
});

test("main and curator aggregation is bounded, read-only, and explicitly non-shareable", () => {
  const { root, config } = fixture();
  new ResidentMemory("social", config).observe({ statement: "Invoice delivery through chat succeeded", source_ref: "social:i", source_group: "social:g", tags: ["invoice"] });
  new ResidentMemory("docs", config).observe({ statement: "Invoice OCR requires deskew", source_ref: "docs:i", source_group: "docs:g", tags: ["invoice"] });
  new ResidentMemory("operator", config).observe({ statement: "Browser login needed a retry", source_ref: "operator:b", source_group: "operator:g", tags: ["browser"] });
  const before = fs.readFileSync(memoryFile(root, "docs", "nodes.json"), "utf8");

  const aggregate = aggregatePrivateMemory("main", config, "invoice", ["social", "docs", "operator"], 10);
  assert.equal(aggregate.privacy.readOnly, true);
  assert.equal(aggregate.privacy.automaticallyShared, false);
  assert.equal(aggregate.privacy.promotionAuthorized, false);
  assert.deepEqual(new Set(aggregate.results.map((entry) => entry.ownerAgentId)), new Set(["social", "docs"]));
  assert.equal(fs.readFileSync(memoryFile(root, "docs", "nodes.json"), "utf8"), before);
  assert.throws(() => aggregatePrivateMemory("social" as any, config, "invoice"), /restricted/);
});

test("native resident memory surface exposes private maintenance but no promotion tool", () => {
  const { root } = fixture();
  const names = memoryTools("social", { stateRoot: root }).map((tool) => (tool as any).name as string);
  assert.deepEqual(names, [
    "resident_observe",
    "resident_recall",
    "resident_validate",
    "resident_downweight",
    "resident_link",
    "resident_forget",
    "resident_maintain",
    "resident_status",
  ]);
  assert.equal(names.some((name) => /promote|share|user_fact/.test(name)), false);
});
