import fs from "node:fs";
import path from "node:path";
import { DatabaseSync } from "node:sqlite";
import { discoverAgentProfiles } from "../dist/agent-profiles.js";
import { embeddingConfigFromMemorySearch } from "../dist/embedding.js";
import { FederatedGraphStore } from "../dist/graph.js";
import { runBackendAgent } from "./backend-runner-hermes.mjs";
import { enabledFrontendAgents, readRuntime } from "./session-source.mjs";
import { residentRoot, runtimeConfigPath } from "./runtime-paths.mjs";

const options = new Map();
for (let index = 0; index < process.argv.length; index += 1) {
  if (process.argv[index].startsWith("--")) options.set(process.argv[index].slice(2), process.argv[index + 1]);
}
const configPath = options.get("config") ?? process.env.INTEGRATION_RESIDENT_CONFIG ?? runtimeConfigPath;
const runtime = readRuntime(configPath);
const plugin = runtime.plugins?.entries?.["resident-profiles"]?.config ?? {};
const stateRoot = options.get("state-root") ?? process.env.STATE_ROOT ?? plugin.stateRoot ?? residentRoot;
const dryRun = options.has("dry-run");
const force = options.has("force");
const requestedAgent = options.get("agent");
const frontendAgentIds = new Set(["main", "social", "docs", "operator"]);
if (requestedAgent && !frontendAgentIds.has(requestedAgent))
  throw new Error(`--agent must be one of ${[...frontendAgentIds].join(", ")}`);
const store = new FederatedGraphStore({
  stateRoot,
  legacyStateRoots: plugin.legacyStateRoots ?? [],
  projectAccess: plugin.projectAccess,
  embedding: embeddingConfigFromMemorySearch(runtime.agents?.defaults?.memorySearch),
  agentProfiles: discoverAgentProfiles(runtime.agents?.list),
});
const packetDir = path.join(stateRoot, "pack-compiler-packets");
if (!dryRun) fs.mkdirSync(packetDir, { recursive: true });
const results = [];

function readCurrentPack(agentId) {
  const db = new DatabaseSync(path.join(stateRoot, "graph", "federated-graph.sqlite"), { readOnly: true });
  try {
    return db.prepare("SELECT * FROM graph_context_packs WHERE agent_id=? AND mode='default' AND scope_key='default' AND state='current' ORDER BY version DESC LIMIT 1").get(agentId) ?? null;
  } finally {
    db.close();
  }
}

function compactChanges(changes) {
  const compact = (key) => {
    const values = Array.isArray(changes?.[key]) ? changes[key] : [];
    return { count: values.length, samples: values.slice(0, 3) };
  };
  return {
    addedNodes: compact("addedNodes"),
    changedNodes: compact("changedNodes"),
    removedNodes: compact("removedNodes"),
    addedEdges: compact("addedEdges"),
    changedEdges: compact("changedEdges"),
    removedEdges: compact("removedEdges"),
    totalChanges: Number(changes?.totalChanges ?? 0),
  };
}

function sourceDiff(source, currentRow) {
  const view = source?.sourceView ?? {};
  const nodes = source?.fullSourceView?.nodes ?? source?.compilationInput?.nodes ?? [];
  const edges = source?.fullSourceView?.relationships ?? source?.compilationInput?.relationships ?? [];
  const nodeById = new Map(nodes.map((entry) => [String(entry.nodeId), entry]));
  const edgeById = new Map(edges.map((entry) => [String(entry.edgeId), entry]));
  let previous;
  if (currentRow) {
    try {
      const vector = JSON.parse(currentRow.version_vector ?? "{}");
      previous = vector?.sourceView && typeof vector.sourceView === "object" ? vector.sourceView : undefined;
    } catch {
      previous = undefined;
    }
  }
  const compare = (before, after, records, idKey) => {
    const oldMap = before && typeof before === "object" ? before : {};
    const newMap = after && typeof after === "object" ? after : {};
    const addedIds = Object.keys(newMap).filter((id) => !Object.prototype.hasOwnProperty.call(oldMap, id)).sort();
    const changedIds = Object.keys(newMap).filter((id) => Object.prototype.hasOwnProperty.call(oldMap, id) && oldMap[id] !== newMap[id]).sort();
    const removedIds = Object.keys(oldMap).filter((id) => !Object.prototype.hasOwnProperty.call(newMap, id)).sort();
    return {
      added: addedIds.map((id) => records.get(id) ?? { [idKey]: id }),
      changed: changedIds.map((id) => records.get(id) ?? { [idKey]: id }),
      removed: removedIds,
    };
  };
  const nodeDiff = compare(previous?.nodeSignatures, view.nodeSignatures, nodeById, "nodeId");
  const edgeDiff = compare(previous?.edgeSignatures, view.edgeSignatures, edgeById, "edgeId");
  return {
    addedNodes: nodeDiff.added,
    changedNodes: nodeDiff.changed,
    removedNodes: nodeDiff.removed,
    addedEdges: edgeDiff.added,
    changedEdges: edgeDiff.changed,
    removedEdges: edgeDiff.removed,
    totalChanges: nodeDiff.added.length + nodeDiff.changed.length + nodeDiff.removed.length
      + edgeDiff.added.length + edgeDiff.changed.length + edgeDiff.removed.length,
    previousPack: currentRow ? { packId: currentRow.id, version: currentRow.version, content: currentRow.content } : null,
  };
}

const nodeSummary = (node) => ({
  nodeId: node.nodeId,
  kind: node.kind,
  namespace: node.namespace,
  status: node.status,
  statement: String(node.statement ?? "").slice(0, 700),
});
const edgeSummary = (edge) => ({
  edgeId: edge.edgeId,
  namespace: edge.namespace,
  from: edge.from,
  to: edge.to,
  type: edge.type,
  status: edge.status,
});
const redactModelText = (value) => String(value ?? "")
  .replace(/\bwxid_[A-Za-z0-9]+\b/gi, "[REDACTED_CONTACT_ID]")
  .replace(/\b(?:node|edge|pack|proposal|evidence)-[A-Za-z0-9_-]{8,}\b/gi, "[REDACTED_GRAPH_HANDLE]")
  .replace(/\b[0-9a-f]{8}-[0-9a-f]{4}-[1-5][0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}\b/gi, "[REDACTED_UUID]")
  .replace(/\b(?:\d{1,3}\.){3}\d{1,3}(?::\d+)?\b/g, "[REDACTED_NETWORK_ADDRESS]");
const redactModelValue = (value) => {
  if (typeof value === "string") return redactModelText(value);
  if (Array.isArray(value)) return value.map(redactModelValue);
  if (value && typeof value === "object") return Object.fromEntries(Object.entries(value).map(([key, child]) => [key, redactModelValue(child)]));
  return value;
};
const modelNode = (node) => {
  const { nodeId, updatedAt, evidenceNodeIds, ...safe } = node ?? {};
  const source = safe.source && typeof safe.source === "object" ? safe.source : {};
  const { ref, locator, recordedAt, ...safeSource } = source;
  return redactModelValue({ ...safe, source: safeSource });
};
const modelEdge = (edge, nodesById) => {
  const { edgeId, from, to, updatedAt, ...safe } = edge ?? {};
  const source = safe.source && typeof safe.source === "object" ? safe.source : {};
  const { ref, locator, recordedAt, ...safeSource } = source;
  const fromNode = nodesById.get(String(from));
  const toNode = nodesById.get(String(to));
  return redactModelValue({
    ...safe,
    source: safeSource,
    fromStatement: fromNode?.statement,
    toStatement: toNode?.statement,
  });
};
const modelChanges = (diff, source) => {
  const nodesById = new Map((source?.fullSourceView?.nodes ?? source?.compilationInput?.nodes ?? []).map((node) => [String(node.nodeId), node]));
  return {
    addedNodes: diff.addedNodes.map(modelNode),
    changedNodes: diff.changedNodes.map(modelNode),
    removedNodeCount: diff.removedNodes.length,
    addedEdges: diff.addedEdges.map((edge) => modelEdge(edge, nodesById)),
    changedEdges: diff.changedEdges.map((edge) => modelEdge(edge, nodesById)),
    removedEdgeCount: diff.removedEdges.length,
  };
};
const PACK_NODE_KINDS = new Set([
  "user_fact", "preference", "goal", "entity", "social_event", "project_fact", "task", "document", "device",
  "spec", "strategy", "contact_identity", "contact_interaction",
]);
const INTERNAL_SOURCE_ORIGINS = new Set(["arch-learn", "capability-touch", "framework-improvement", "world-sense"]);
const INTERNAL_TAGS = new Set(["framework_knowledge", "usage", "world_sense", "self_evolved", "demand", "curiosity"]);
const INTERNAL_PREFIX = /^(?:\[框架认知\]|\[能力使用\]|\[需求|\[好奇|\[framework_improvement\])/i;
const INTERNAL_SPEC_TEXT = /(?:graph[_ -]?context|context pack|pack compiler|session weaver|network validator|network maintainer|graph_index_queue|platform_toolsets|known_builtin_toolsets|provider[-_ ]sync|resident[-_ ]graph|resident[-_ ]profiles|curator[-_ ]dispatch|openclaw.*(?:迁移|旧版|runtime)|(?:编制|编译)链)/i;
const ROLE_SUMMARIES = {
  main: "Main 需要稳定的用户事实、偏好、目标、项目脉络和跨角色协作重点。",
  social: "Social 需要当前仍有用的联系人、实体、关系和交互时间线。",
  docs: "Docs 需要文档、项目、课程和格式相关的稳定事实与要求。",
  operator: "Operator 需要设备、环境、项目和操作边界相关的稳定事实。",
};
function packSourceNodeAllowed(node, agentId) {
  const namespace = String(node?.namespace ?? "");
  if (namespace === "private:agent") return false;
  if (agentId === "main" ? namespace !== "shared:core" : !new Set(["shared:core", `private:${agentId}`]).has(namespace)) return false;
  const kind = String(node?.kind ?? "");
  if (!PACK_NODE_KINDS.has(kind)) return false;
  const tags = Array.isArray(node?.tags) ? node.tags.map((tag) => String(tag).toLowerCase()) : [];
  const source = node?.source && typeof node.source === "object" ? node.source : {};
  if (INTERNAL_SOURCE_ORIGINS.has(String(source.origin ?? "").toLowerCase())) return false;
  if (tags.some((tag) => INTERNAL_TAGS.has(tag))) return false;
  const statement = String(node?.statement ?? "");
  if (INTERNAL_PREFIX.test(statement)) return false;
  if ((kind === "spec" || kind === "strategy") && INTERNAL_SPEC_TEXT.test(statement)) return false;
  return true;
}
function modelPacketSource(source, agentId) {
  const input = source?.compilationInput ?? {};
  const projectedNodes = input.nodes ?? [];
  const nodeIds = projectedNodes.map((node) => String(node.nodeId ?? "")).filter(Boolean);
  const metadata = new Map();
  if (nodeIds.length) {
    const rows = store.db.prepare(`SELECT id,namespace,kind,status,source,tags,statement FROM graph_nodes WHERE id IN (${nodeIds.map(() => "?").join(",")})`).all(...nodeIds);
    for (const row of rows) metadata.set(String(row.id), row);
  }
  const candidates = projectedNodes.filter((node) => {
    const full = metadata.get(String(node.nodeId));
    return full && packSourceNodeAllowed({ ...node, namespace: full.namespace, kind: full.kind, status: full.status, source: JSON.parse(full.source || "{}"), tags: JSON.parse(full.tags || "[]"), statement: full.statement }, agentId);
  });
  const nodes = candidates.map(modelNode);
  const includedIds = new Set(candidates.map((node) => String(node.nodeId)));
  const nodesById = new Map(candidates.map((node) => [String(node.nodeId), node]));
  const relationships = (input.relationships ?? [])
    .filter((edge) => includedIds.has(String(edge.from)) && includedIds.has(String(edge.to)))
    .map((edge) => modelEdge(edge, nodesById));
  return redactModelValue({
    role: agentId,
    roleNeed: ROLE_SUMMARIES[agentId] ?? "只保留当前角色真正需要的稳定上下文。",
    nodes,
    relationships,
    constraints: "只从这些当前正式知识中做语义编译。保留当前仍有用的事实、偏好、目标、项目脉络和已证实关系；合并重复记录，按时间修正冲突，用简洁自然的中文重写。把纠正表达为新的正确做法或当前事实。删去旧做法、负面回声、历史反例、解释性辩护、内部实现和一次性过程。运行时工具、参数、入口和说明由 Hermes 工具面单独提供，不属于 Pack。",
  });
}

function sourceChangesForPrompt(diff) {
  return {
    addedNodes: diff.addedNodes.map(nodeSummary),
    changedNodes: diff.changedNodes.map(nodeSummary),
    removedNodes: diff.removedNodes,
    addedEdges: diff.addedEdges.map(edgeSummary),
    changedEdges: diff.changedEdges.map(edgeSummary),
    removedEdges: diff.removedEdges,
    totalChanges: Number(diff.totalChanges ?? (
      diff.addedNodes.length + diff.changedNodes.length + diff.removedNodes.length
      + diff.addedEdges.length + diff.changedEdges.length + diff.removedEdges.length
    )),
  };
}

try {
  for (const { id: agentId } of enabledFrontendAgents(runtime)) {
    if (requestedAgent && agentId !== requestedAgent) continue;
    try {
      const check = store.contextCheck(agentId);
      if (!force && !check.fire) {
        results.push({ agentId, status: "skipped", currentPackId: check.currentPackId ?? null, auditReason: check.auditReason ?? "no_formal_change", triggerReasons: check.triggerReasons ?? [], sourceChanges: compactChanges(check.sourceChanges) });
        continue;
      }
      const source = store.contextSource(agentId);
      const currentPackRow = force ? null : readCurrentPack(agentId);
      const diff = force
        ? { addedNodes: source?.fullSourceView?.nodes ?? source?.compilationInput?.nodes ?? [], changedNodes: [], removedNodes: [], addedEdges: source?.fullSourceView?.relationships ?? source?.compilationInput?.relationships ?? [], changedEdges: [], removedEdges: [], totalChanges: 0, previousPack: null }
        : sourceDiff(source, currentPackRow);
      const packet = {
        schema: "pack-compiler-packet/v3",
        generatedAt: new Date().toISOString(),
        agentId,
        source: { kind: "formal-graph-context", ...check },
        sourceChanges: force ? { mode: "full_rebuild", sourceCount: diff.addedNodes.length, relationshipCount: diff.addedEdges.length } : sourceChangesForPrompt(diff),
        ...source,
      };
      const audit = {
        agentId,
        auditReason: check.auditReason ?? "formal_source_change",
        triggerReasons: check.triggerReasons ?? [],
        sourceViewFingerprint: check.sourceViewFingerprint ?? null,
        previousSourceViewFingerprint: check.previousSourceViewFingerprint ?? null,
        sourceChanges: compactChanges(sourceChangesForPrompt(diff)),
      };
      if (dryRun) {
        results.push({ ...audit, status: "would_compile", currentPackId: currentPackRow?.id ?? null });
        continue;
      }
      const packetPath = path.join(packetDir, `${Date.now()}-${agentId}.json`);
      fs.writeFileSync(packetPath, `${JSON.stringify(packet, null, 2)}\n`, "utf8");
      const modelSource = modelPacketSource(source, agentId);
      const modelSourceJson = JSON.stringify(modelSource);
      const opaqueValue = /\b(?:wxid_[A-Za-z0-9]+|(?:node|edge|pack|proposal|evidence)-[A-Za-z0-9_-]{8,})\b|\b[0-9a-f]{8}-[0-9a-f]{4}-[1-5][0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}\b/i;
      if (opaqueValue.test(modelSourceJson))
        throw new Error("model compiler input contains an opaque graph/source handle");
      const message = [
        "You are the LLM Pack Compiler. Perform semantic selection, deduplication, conflict resolution, compression, and natural Chinese rewriting. This is not mechanical concatenation.",
        "Build one complete current role-specific Context Pack from <pack-source>. Keep only stable, useful user facts, preferences, goals, project context, and evidence-backed role relationships.",
        "The runtime already supplies the current tools and their schemas separately. Never put tool names, parameters, entry points, manuals, implementation paths, availability notes, or tool statistics into the Pack.",
        "Use positive minimal wording. When the source reflects a correction, keep only the resulting correct fact or action. Do not mention the discarded alternative, the prohibition, the previous mistake, why it was removed, or a historical counterexample.",
        "Drop one-off task progress, background maintenance, capability counters, demands, curiosity items, internal implementation details, stale history, and explanatory disclaimers. Keep a boundary only when it changes the Agent's action, and state it as one short action rule.",
        "完成语义编译后，必须调用 context_compiler_publish 一次，把完整 Pack 正文发布到目标 Agent。调用参数使用 agent_id=目标 Agent、content=你编译出的 Pack 正文、diff_summary=简短说明；不要传 sourceNodeIds 或任何图谱 ID。工具调用完成后无需再输出解释。",
        "Output only the Pack prose in Chinese as the content passed to context_compiler_publish. Do not output a preface, changelog, audit report, tool list, source IDs, archive locators, credentials, internal paths, or compiler commentary.",
        `<pack-source>${modelSourceJson}</pack-source>`,
      ].join("\n\n");
      const outcome = await runBackendAgent({
        stateRoot,
        agentId: "network_validator",
        profile: "main",
        role: "pack-compiler",
        sessionKey: `agent:network_validator:pack-compiler:${agentId}:${Date.now()}`,
        message,
        timeoutSeconds: 1_200,
        thinking: "high",
        toolsets: "graph,file,terminal,skills,memory,session_search",
      });
      const after = store.contextCheck(agentId);
      if (after.fire || !after.currentPackId || after.currentPackId === check.currentPackId)
        throw new Error(`Pack Compiler did not publish a current replacement Pack for ${agentId}`);
      results.push({
        ...audit,
        status: "compiled",
        packetPath,
        packId: after.currentPackId,
        runId: outcome.runId,
        compileSummary: String(outcome.text ?? outcome.summary ?? "").slice(-1800),
        retainedPreviousPack: Boolean(currentPackRow?.id),
        changeSummary: {
          added: diff.addedNodes.length,
          changed: diff.changedNodes.length,
          removed: diff.removedNodes.length,
          addedEdges: diff.addedEdges.length,
          changedEdges: diff.changedEdges.length,
          removedEdges: diff.removedEdges.length,
        },
      });
    } catch (error) {
      let retainedPackId = null;
      let retainedPackVersion = null;
      try {
        const retained = readCurrentPack(agentId);
        retainedPackId = retained?.id ?? null;
        retainedPackVersion = retained?.version ?? null;
      } catch {
        // Keep the original compiler error as the useful diagnostic.
      }
      results.push({ agentId, status: "failed", retainedPackId, retainedPackVersion, error: String(error?.message ?? error).slice(0, 500) });
    }
  }
  const failedCount = results.filter((entry) => entry.status === "failed").length;
  process.stdout.write(`${JSON.stringify({ status: failedCount ? "partial" : "ok", role: "pack-compiler", modelStarted: !dryRun, results })}\n`);
} finally {
  store.close();
}
