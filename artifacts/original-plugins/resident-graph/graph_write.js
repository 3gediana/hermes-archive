// Standalone graph WRITE helper for the Hermes thin adapter.
// Reuses the write SQL / admission logic from resident-profiles graph.ts
// (source: Hermes resident-profiles/src/graph.ts) — copied
// with attribution, NOT rewritten. This script opens the federated graph
// database READ-WRITE and applies one bounded write for the nightly
// orchestrator (Session Weaver / Network Maintainer roles).
//
// Invocation: node graph_write.js   (JSON payload on stdin)
// Payload: { op: "write_knowledge"|"write_relation"|"maintain"|"record_policy"|"resolve_feedback", ... }
// Output: single JSON object on stdout.
//
// Safety model (mirrors graph.ts assertActorCanWrite + writeSession* +
// maintainGraph):
//   - Node writes are allowed ONLY into private:agent | private:social |
//     private:operator | private:docs | shared:core | research:domain |
//     research:taste (assertWriteNamespace). No other namespace is ever written.
//   - Edge writes (makeEdge, used by write_relation) additionally allow exactly
//     research:domain: assertWriteRelationNamespace = private:* (existing
//     behavior) OR research:domain (2026-10-23 research graph edges, proposal 5).
//     research:taste relations are deliberately NOT opened.
//   - write_knowledge / write_relation act as network_weaver; maintain acts
//     as network_validator; record_policy / resolve_feedback act as
//     network_weaver. The caller cannot impersonate another actor.
//   - statement / rule / source_ref are validated non-empty; kind/status/type
//     are validated against the fixed allowlists copied from graph.ts.
//   - write_knowledge is idempotent by default: an existing verified/active
//     node with the same namespace+kind+statement is returned untouched
//     (duplicate key matches maintenancePacket()'s GROUP BY namespace,kind,
//     lower(statement)). Use "force": true to bypass.
//   - The DB path comes ONLY from the GRAPH_WRITE_DB environment variable.
//     The default is the MIGRATION ISOLATION COPY (<DATA_ROOT>
//     graph-write-test.sqlite) — never the live federated graph. Writing to
//     the production database requires an explicit GRAPH_WRITE_DB override
//     pointing at the Hermes resident graph path
//     (dual-track safety: production writes are opt-in only).
//
// Copied from graph.ts: lexicography (text/optionalText/summary/list/json/
// parseJson/clamp/redacted/normalized/sourceEvidenceRefs), makeNode/
// makeEdge/makeEvidence/insertNode/insertEdge/insertEvidence/
// markNodeIndexesDirty, assertSharedSessionKnowledge, assertMechanismEvidence,
// writeSessionKnowledge/writeSessionRelation/maintainGraph/
// recordExtractionPolicy/resolveFeedback, event/bumpNamespace/setMeta,
// transaction semantics (BEGIN IMMEDIATE / COMMIT / ROLLBACK).

const { DatabaseSync } = require("node:sqlite");
const { createHash, randomUUID } = require("node:crypto");
const path = require("node:path");
const { pathToFileURL } = require("node:url");
const fs = require("node:fs");

// The default is the migration ISOLATION COPY — never the live federated
// graph. Production writes require an explicit GRAPH_WRITE_DB override.
const DB_PATH = process.env.GRAPH_WRITE_DB || "<DATA_ROOT>";

// ---- copied from graph.ts (constants) -------------------------------------
const NODE_KINDS = new Set([
  "user_fact", "preference", "goal", "entity", "social_event", "project_fact", "task", "document",
  "device", "tool_knowledge", "tool_guidance", "failure", "self_model", "spec", "strategy", "runtime_safety_rule", "parameter_candidate", "outcome",
  "evidence", "pattern", "hypothesis", "profile_candidate", "validation_gate", "contact_identity", "contact_interaction",
  "bridge_record", "company_pattern", "world_knowledge", "user_state",
  // 2026-10-21: research 领域图谱（以领域为中心，见 handoff/research-graph-design）。
  // 领域层：paper/direction/gap/method/concept；品味层：taste/decision/correction。
  "paper", "direction", "gap", "method", "concept", "taste", "decision", "correction",
]);
// 2026-10-24 图谱智能化：研究领域节点参与实体解析（statement 注册进别名索引、
// 写入时按别名/语句归并）——同一篇论文换个措辞重写不再长出重复节点。
const RESEARCH_DOMAIN_KINDS = new Set(["paper", "direction", "gap", "method", "concept"]);
const EDGE_TYPES = new Set([
  "supports", "contradicts", "derived_from", "caused_by", "applies_to", "supersedes", "related_to",
  "alias_of", "member_of", "depends_on", "uses_tool", "evidence_for", "evidence_against", "shares_mechanism",
  // 2026-10-21: research 论文关系边（链接论文之间的知识）。
  "cites", "extends", "contrasts", "same-problem",
]);
const STATUSES = new Set([
  "candidate", "verified", "active", "disputed", "suspended", "superseded", "expired", "refuted", "archived", "forgotten",
]);
// network_validator may only apply these reviewed states (assertActorCanWrite).
const VALIDATOR_STATUSES = new Set(["verified", "active", "refuted", "disputed", "superseded", "expired"]);
const LIVE_STATUSES = new Set(["verified", "active", "disputed"]);
const SHARED_CORE_USER_KINDS = new Set(["user_fact", "preference", "goal", "spec", "strategy", "runtime_safety_rule", "user_state"]);
// Hermes write surface: owning private namespaces + shared:core only.
// 2026-10-21: research 领域图谱（以领域为中心：论文网络+品味层，
// 与四居民的以人为中心图谱互不污染）。见 handoff/research-graph-design。
const WRITE_NAMESPACES = ["private:agent", "private:social", "private:operator", "private:docs", "shared:core", "research:domain", "research:taste"];
const MAX_TEXT = 4_000;
const STABILITY_TAGS = ["stable", "durable", "stability:explicit", "stability:repeated"];
// ---- end copied from graph.ts ---------------------------------------------

// ---- copied from graph.ts (lexical helpers) --------------------------------
function nowIso() { return new Date().toISOString(); }
function id(prefix) { return `${prefix}-${randomUUID()}`; }
function clamp(value, fallback = 0.5) {
  const number = typeof value === "number" && Number.isFinite(value) ? value : fallback;
  return Math.min(1, Math.max(0, number));
}
function text(value, name, maximum = MAX_TEXT) {
  if (typeof value !== "string" || !value.trim())
    throw new Error(`${name} is required`);
  const clean = value.replace(/[\u0000-\u001f\u007f]+/g, " ").replace(/\s+/g, " ").trim();
  if (clean.length > maximum)
    throw new Error(`${name} must be at most ${maximum} characters`);
  return clean;
}
function optionalText(value, maximum = MAX_TEXT) {
  if (typeof value !== "string" || !value.trim())
    return "";
  return value.replace(/[\u0000-\u001f\u007f]+/g, " ").replace(/\s+/g, " ").trim().slice(0, maximum);
}
function list(value, maximum = 32, itemMaximum = 160) {
  if (!Array.isArray(value))
    return [];
  // 2026-11-03（信号 node-ebcb8098）：JSON 里未加引号的数值/布尔过去被静默丢弃——
  // agent 经直连脚本/weaver 传 aliases:[2604.10560] 时整项消失，节点别名全空。先
  // String() 收编再过滤，数据不再静默丢失；float 字面量损失（尾部零）在 Python
  // 入口层（_handle_graph_write_knowledge）已警告兜底，这里保证不丢项。
  const coerced = value.map((item) =>
    typeof item === "number" && Number.isFinite(item) ? String(item) : item);
  return [...new Set(coerced.filter((item) => typeof item === "string" && Boolean(item.trim()))
    .map((item) => optionalText(item, itemMaximum)).filter(Boolean))].slice(0, maximum);
}
function json(value) { return JSON.stringify(value ?? null); }
function parseJson(value, fallback) {
  try { return JSON.parse(value); } catch { return fallback; }
}
function redacted(value) {
  return value
    .replace(/\beyJ[A-Za-z0-9_-]{5,}\.[A-Za-z0-9_-]{5,}\.[A-Za-z0-9_-]{5,}\b/g, "[REDACTED_JWT]")
    .replace(/\b\d{6,12}:[A-Za-z0-9_-]{30,}\b/g, "[REDACTED_TELEGRAM_TOKEN]")
    .replace(/\b(authorization|api[_-]?key|access[_-]?token|refresh[_-]?token|password|passwd|secret|cookie)\b\s*[:=]\s*["']?[^\s,"'};]+/gi, "$1=[REDACTED]")
    .replace(/([?&](?:access_?token|api_?key|secret|password)=)[^&\s]+/gi, "$1[REDACTED]");
}
function summary(value, maximum = 800) {
  const candidate = typeof value === "string" ? value : JSON.stringify(value);
  return optionalText(redacted(candidate ?? "no result"), maximum) || "no result";
}
function normalized(value) { return String(value).normalize("NFKC").toLocaleLowerCase().replace(/[_-]+/g, " ").replace(/\s+/g, " ").trim(); }
function sourceEventSequences(ref) { return new Set([...String(ref).matchAll(/\bseq\s*(\d+)\b/gi)].map((match) => match[1])); }
function sourceEvidenceRefs(value) {
  if (!Array.isArray(value)) return [];
  const seen = new Set();
  const result = [];
  for (const entry of value) {
    if (!entry || typeof entry !== "object") continue;
    const sourceRef = optionalText(entry.sourceRef, 500);
    const messageId = optionalText(entry.messageId, 240);
    if (!sourceRef && !messageId) continue;
    const key = `${sourceRef}\u0000${messageId}`;
    if (seen.has(key)) continue;
    seen.add(key);
    result.push({ ...(sourceRef ? { sourceRef } : {}), ...(messageId ? { messageId } : {}) });
    if (result.length >= 24) break;
  }
  return result;
}
// ---- end copied from graph.ts ---------------------------------------------

function nodeProjection(row) {
  // 2026-11-03（node-ebcb8098 同族）：writeKnowledge 新写路径（graph_write.js:506）
  // 传的是 makeNode 产物（aliases/source/tags 已是对象/数组），旧实现一律按 DB 行
  // 的 JSON 字符串 parseJson，导致工具回包 aliases 恒为 []、source 恒为 unknown——
  // 别名实际已落库但调用方看到「没保存」。双形状兼容：数组/对象直接用，字符串才 parse。
  const source = typeof row.source === "string"
    ? parseJson(row.source, { ref: "unknown", summary: "unavailable" })
    : (row.source && typeof row.source === "object" ? row.source : { ref: "unknown", summary: "unavailable" });
  return {
    id: row.id, namespace: row.namespace, kind: row.kind, statement: row.statement,
    aliases: Array.isArray(row.aliases) ? row.aliases : parseJson(row.aliases, []), assertion: row.assertion, source,
    scope: row.scope || undefined, conditions: row.conditions || undefined, exceptions: row.exceptions || undefined,
    confidence: row.confidence, risk: row.risk, visibility: row.visibility, status: row.status,
    tags: Array.isArray(row.tags) ? row.tags : parseJson(row.tags, []), evidenceNodeIds: Array.isArray(row.evidenceNodeIds) ? row.evidenceNodeIds : parseJson(row.evidence_ids, []),
    createdAt: row.createdAt ?? row.created_at, updatedAt: row.updatedAt ?? row.updated_at, version: row.version,
  };
}
function edgeProjection(row) {
  return {
    id: row.id, namespace: row.namespace, from: row.from_id, to: row.to_id, type: row.type,
    source: parseJson(row.source, { ref: "unknown", summary: "unavailable" }), scope: row.scope || undefined,
    mechanism: row.mechanism || undefined,
    conditions: row.conditions || undefined, exceptions: row.exceptions || undefined, confidence: row.confidence,
    status: row.status, evidenceNodeIds: parseJson(row.evidence_ids, []),
    createdAt: row.created_at, updatedAt: row.updated_at, version: row.version,
  };
}

// ---- copied from graph.ts (store write internals) --------------------------

// assertNamespace restricted to the Hermes write surface. Unbounded writes are
// impossible: any other namespace throws before any SQL runs.
function assertWriteNamespace(namespace) {
  if (!WRITE_NAMESPACES.includes(namespace))
    throw new Error(`invalid graph write namespace: ${namespace}`);
}
function assertWritePrivate(namespace) {
  if (!namespace.startsWith("private:") || !WRITE_NAMESPACES.includes(namespace))
    throw new Error(`invalid private graph write namespace: ${namespace}`);
}
// Edge writes stay in the owning private namespace (existing behavior) but may
// also target the research domain graph (2026-10-23, proposal 5): an edge in
// research:domain links two research:domain nodes (insertEdge still enforces
// same-namespace + existing endpoints). assertWritePrivate itself is untouched
// so other write paths keep the stricter predicate.
function assertWriteRelationNamespace(namespace) {
  if (namespace === "research:domain")
    return;
  assertWritePrivate(namespace);
}

// graph.ts: assertSharedSessionKnowledge (shared:core admission).
function assertSharedSessionKnowledge(input) {
  if (input.namespace !== "shared:core" || !SHARED_CORE_USER_KINDS.has(input.kind))
    throw new Error("shared session knowledge must be a durable user fact, preference, goal, spec, strategy, or user_state");
  // user_state（每晚蒸馏的近况层）是推断产物，允许 inferred；其余仍须用户直接断言。
  if (input.kind !== "user_state" && input.assertion !== "user_asserted")
    throw new Error("shared session knowledge requires a direct user assertion");
  if ((input.risk ?? "medium") !== "low")
    throw new Error("shared session knowledge accepts only low-risk knowledge");
  if (!optionalText(input.scope, 500) || !optionalText(input.conditions, 800) || !optionalText(input.exceptions, 800))
    throw new Error("shared session knowledge requires explicit scope, conditions, and exceptions");
  if (!optionalText(input.source?.timeRange, 500) || !optionalText(input.source?.sessionRef, 300) || !optionalText(input.source?.messageRange, 500))
    throw new Error("shared session knowledge requires a time-bounded session and direct-message provenance");
  const tags = list(input.tags, 32, 80).map((tag) => normalized(String(tag)));
  const agents = new Set(tags.filter((tag) => tag.startsWith("agent:")));
  const domains = new Set(tags.filter((tag) => tag.startsWith("domain:")));
  const crossRole = agents.has("agent:all") || agents.size >= 2 || domains.has("domain:all") || domains.size >= 2;
  if (!crossRole)
    throw new Error("shared session knowledge must declare relevance to all or at least two frontend roles");
  if (!tags.some((tag) => STABILITY_TAGS.includes(tag)))
    throw new Error("shared session knowledge must be explicitly marked stable or durable");
}

// graph.ts: makeNode (with Hermes-side namespace restriction).
function makeNode(input, forcedStatus) {
  assertWriteNamespace(input.namespace);
  if (!NODE_KINDS.has(input.kind))
    throw new Error("invalid graph node kind");
  const status = forcedStatus ?? input.status ?? "candidate";
  if (!STATUSES.has(status))
    throw new Error("invalid graph node status");
  const timestamp = nowIso();
  const evidenceRefs = sourceEvidenceRefs(input.source?.evidenceRefs);
  const timeRange = optionalText(input.source?.timeRange, 500);
  const source = {
    ref: text(input.source?.ref, "source ref", 500), summary: summary(input.source?.summary, 1_000),
    ...(optionalText(input.source?.locator, 500) ? { locator: optionalText(input.source?.locator, 500) } : {}),
    ...(timeRange ? { timeRange } : {}),
    ...(evidenceRefs.length ? { evidenceRefs } : {}),
    ...(optionalText(input.source?.sessionRef, 300) ? { sessionRef: optionalText(input.source?.sessionRef, 300) } : {}),
    ...(optionalText(input.source?.sessionFingerprint, 300) ? { sessionFingerprint: optionalText(input.source?.sessionFingerprint, 300) } : {}),
    ...(optionalText(input.source?.messageRange, 500) ? { messageRange: optionalText(input.source?.messageRange, 500) } : {}),
    ...(optionalText(input.source?.callRange, 500) ? { callRange: optionalText(input.source?.callRange, 500) } : {}),
    ...(optionalText(input.source?.outputRange, 500) ? { outputRange: optionalText(input.source?.outputRange, 500) } : {}),
    ...(input.source?.toolContext && typeof input.source.toolContext === "object" ? { toolContext: input.source.toolContext } : {}),
    recordedAt: input.source?.recordedAt ?? timestamp, origin: input.source?.origin ?? "curator",
  };
  return {
    id: id("node"), namespace: input.namespace, kind: input.kind, statement: text(input.statement, "statement"),
    aliases: list(input.aliases), assertion: input.assertion ?? "inferred", source, scope: optionalText(input.scope, 500),
    conditions: optionalText(input.conditions, 800), exceptions: optionalText(input.exceptions, 800), confidence: clamp(input.confidence),
    risk: ["low", "medium", "high", "sensitive"].includes(input.risk ?? "medium") ? input.risk ?? "medium" : "medium",
    visibility: input.visibility ?? (input.namespace.startsWith("private:") ? "private" : "core"),
    status, tags: list(input.tags), evidenceNodeIds: list(input.evidenceNodeIds, 32, 120), createdAt: timestamp, updatedAt: timestamp,
  };
}

// graph.ts: makeEdge (private namespaces + research:domain for research edges).
function makeEdge(input, forcedStatus) {
  assertWriteRelationNamespace(input.namespace);
  if (!EDGE_TYPES.has(input.type))
    throw new Error("invalid graph edge type");
  const status = forcedStatus ?? input.status ?? "candidate";
  if (!STATUSES.has(status))
    throw new Error("invalid graph edge status");
  const timestamp = nowIso();
  const evidenceRefs = sourceEvidenceRefs(input.source?.evidenceRefs);
  const timeRange = optionalText(input.source?.timeRange, 500);
  return {
    id: id("edge"), namespace: input.namespace, from: text(input.from, "edge from", 200), to: text(input.to, "edge to", 200),
    type: input.type, source: { ref: text(input.source?.ref, "source ref", 500), summary: summary(input.source?.summary, 1_000), ...(optionalText(input.source?.locator, 500) ? { locator: optionalText(input.source?.locator, 500) } : {}), ...(timeRange ? { timeRange } : {}), ...(evidenceRefs.length ? { evidenceRefs } : {}), ...(optionalText(input.source?.sessionRef, 300) ? { sessionRef: optionalText(input.source?.sessionRef, 300) } : {}), ...(optionalText(input.source?.sessionFingerprint, 300) ? { sessionFingerprint: optionalText(input.source?.sessionFingerprint, 300) } : {}), ...(optionalText(input.source?.messageRange, 500) ? { messageRange: optionalText(input.source?.messageRange, 500) } : {}), ...(optionalText(input.source?.callRange, 500) ? { callRange: optionalText(input.source?.callRange, 500) } : {}), ...(optionalText(input.source?.outputRange, 500) ? { outputRange: optionalText(input.source?.outputRange, 500) } : {}), recordedAt: input.source?.recordedAt ?? timestamp, origin: input.source?.origin ?? "curator" },
    mechanism: optionalText(input.mechanism, 800),
    scope: optionalText(input.scope, 500), conditions: optionalText(input.conditions, 800), exceptions: optionalText(input.exceptions, 800),
    confidence: clamp(input.confidence), status, evidenceNodeIds: list(input.evidenceNodeIds, 32, 120), createdAt: timestamp, updatedAt: timestamp,
  };
}

// graph.ts: makeEvidence.
function makeEvidence(input, sourceLayer = "L1", sourceKind = "runtime", forcedId = undefined) {
  const canonical = makeNode(input, "archived");
  return {
    ...canonical, id: forcedId ?? id("evidence"), evidenceIds: list(input.evidenceIds ?? input.evidenceNodeIds, 64, 200),
    sourceLayer: optionalText(sourceLayer, 40) || "L1", sourceKind: optionalText(sourceKind, 80) || "runtime",
    state: ["retained", "reviewed", "superseded", "expired", "refuted", "archived", "redacted"].includes(input.evidenceState) ? input.evidenceState : "retained",
    formalNodeId: optionalText(input.formalNodeId, 200) || undefined,
  };
}

// graph.ts: insertNode.
function insertNode(db, node, version) {
  db.prepare(`INSERT INTO graph_nodes(id,namespace,kind,statement,aliases,assertion,source,scope,conditions,exceptions,confidence,risk,visibility,status,tags,evidence_ids,created_at,updated_at,version)
    VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)`).run(node.id, node.namespace, node.kind, node.statement, json(node.aliases), node.assertion, json(node.source), node.scope, node.conditions, node.exceptions, node.confidence, node.risk, node.visibility, node.status, json(node.tags), json(node.evidenceNodeIds), node.createdAt, node.updatedAt, version);
  db.prepare("INSERT INTO graph_nodes_fts(id,text,aliases) VALUES(?,?,?)").run(node.id, node.statement, node.aliases.join(" "));
  markNodeIndexesDirty(db, node, version, "node-created");
}

// graph.ts: markNodeIndexesDirty.
function markNodeIndexesDirty(db, node, version, reason) {
  db.prepare("DELETE FROM graph_entity_aliases WHERE node_id=?").run(node.id);
  // 2026-10-24：研究领域节点也把 statement 注册进别名索引——实体解析与
  // link_to 的 title 解析都靠这张表（原先只有 entity/contact_identity）。
  const aliases = [...new Set([...(node.aliases ?? []), ...(["entity", "contact_identity"].includes(node.kind) || RESEARCH_DOMAIN_KINDS.has(node.kind) ? [node.statement] : [])].map((value) => optionalText(value, 160)).filter(Boolean))];
  const insertAlias = db.prepare("INSERT OR REPLACE INTO graph_entity_aliases(namespace,alias_normalized,node_id,alias,updated_at) VALUES(?,?,?,?,?)");
  for (const alias of aliases) insertAlias.run(node.namespace, normalized(alias), node.id, alias, node.updatedAt);
  db.prepare(`INSERT INTO graph_index_queue(node_id,namespace,entity_dirty,alias_dirty,semantic_dirty,reason,queued_at,updated_at,indexed_at)
    VALUES(?,?,?,?,?,?,?,?,NULL) ON CONFLICT(node_id) DO UPDATE SET namespace=excluded.namespace,entity_dirty=1,alias_dirty=1,semantic_dirty=1,reason=excluded.reason,updated_at=excluded.updated_at,indexed_at=NULL`)
    .run(node.id, node.namespace, 1, 1, 1, optionalText(reason, 240) || "graph-change", node.updatedAt, node.updatedAt);
}

// graph.ts: markExistingNodeIndexesDirty.
function markExistingNodeIndexesDirty(db, nodeId, reason) {
  const row = db.prepare("SELECT * FROM graph_nodes WHERE id=?").get(nodeId);
  if (!row) throw new Error("graph node not found");
  markNodeIndexesDirty(db, nodeProjection(row), Number(row.version), reason);
}

// graph.ts: insertEvidence.
function insertEvidence(db, evidence, version) {
  db.prepare(`INSERT INTO graph_evidence_records(id,namespace,kind,statement,aliases,assertion,source,scope,conditions,exceptions,confidence,risk,visibility,tags,evidence_ids,source_layer,source_kind,state,formal_node_id,created_at,updated_at,version)
    VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)`).run(
    evidence.id, evidence.namespace, evidence.kind, evidence.statement, json(evidence.aliases), evidence.assertion, json(evidence.source),
    evidence.scope, evidence.conditions, evidence.exceptions, evidence.confidence, evidence.risk, evidence.visibility, json(evidence.tags),
    json(evidence.evidenceIds), evidence.sourceLayer, evidence.sourceKind, evidence.state, evidence.formalNodeId ?? null, evidence.createdAt, evidence.updatedAt, version,
  );
}

// graph.ts: insertEdge.
function insertEdge(db, edge, version) {
  const endpoints = db.prepare("SELECT id, namespace FROM graph_nodes WHERE id IN (?,?)").all(edge.from, edge.to);
  if (endpoints.length !== 2)
    throw new Error("edge endpoints must exist before linking");
  if (endpoints.some((item) => item.namespace !== edge.namespace))
    throw new Error("cross-namespace edges require a reviewed bridge record; direct edges must stay in one namespace");
  db.prepare(`INSERT INTO graph_edges(id,namespace,from_id,to_id,type,source,mechanism,scope,conditions,exceptions,confidence,status,evidence_ids,created_at,updated_at,version)
    VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)`).run(edge.id, edge.namespace, edge.from, edge.to, edge.type, json(edge.source), edge.mechanism, edge.scope, edge.conditions, edge.exceptions, edge.confidence, edge.status, json(edge.evidenceNodeIds), edge.createdAt, edge.updatedAt, version);
  for (const nodeId of [edge.from, edge.to]) markExistingNodeIndexesDirty(db, nodeId, "relationship-changed");
}

// graph.ts: assertMechanismEvidence.
function assertMechanismEvidence(db, edge) {
  if (edge.type !== "shares_mechanism")
    return;
  const cited = [...new Set(edge.evidenceNodeIds ?? [])];
  const recordRows = cited.length
    ? db.prepare(`SELECT id, formal_node_id FROM graph_evidence_records WHERE id IN (${cited.map(() => "?").join(",")})`).all(...cited)
    : [];
  const recordToNode = new Map(recordRows.map((row) => [row.id, row.formal_node_id ?? row.id]));
  const evidenceIds = [...new Set(cited.map((cid) => recordToNode.get(cid) ?? cid))];
  if (evidenceIds.length < 2 || !evidenceIds.includes(edge.from) || !evidenceIds.includes(edge.to)) {
    throw new Error("shares_mechanism requires both endpoint IDs in evidence_node_ids");
  }
  const rows = db.prepare(`SELECT id, namespace, source FROM graph_nodes WHERE id IN (${evidenceIds.map(() => "?").join(",")})`).all(...evidenceIds);
  if (rows.length !== evidenceIds.length || rows.some((row) => row.namespace !== edge.namespace))
    throw new Error("shares_mechanism evidence must be existing nodes in the relation namespace");
  const sources = rows.map((row) => parseJson(row.source, { ref: "", summary: "" }).ref).filter(Boolean);
  const independentSources = new Set(sources);
  if (independentSources.size < 2)
    throw new Error("shares_mechanism requires at least two independently sourced records");
  const endpointSources = [edge.from, edge.to].map((endpointId) => rows.find((row) => row.id === endpointId)?.source ?? "").map((raw) => parseJson(raw, { ref: "", summary: "" }).ref);
  const [firstEvents, secondEvents] = endpointSources.map(sourceEventSequences);
  if (firstEvents.size && secondEvents.size) {
    const firstHasIndependentEvent = [...firstEvents].some((event) => !secondEvents.has(event));
    const secondHasIndependentEvent = [...secondEvents].some((event) => !firstEvents.has(event));
    if (!firstHasIndependentEvent || !secondHasIndependentEvent)
      throw new Error("shares_mechanism cannot reuse the same runtime events as independent evidence");
  }
  const mechanism = text(edge.mechanism, "shares_mechanism mechanism", 800);
  if (/\b(?:semantic|embedding|vector|cosine|similarity)\b|语义|向量|相似度/i.test(mechanism)) {
    throw new Error("shares_mechanism must describe a causal process, not semantic or embedding similarity");
  }
}

// graph.ts: transaction + event + meta helpers.
function transaction(db, operation) {
  db.exec("BEGIN IMMEDIATE");
  try {
    const result = operation();
    db.exec("COMMIT");
    return result;
  } catch (error) {
    try { db.exec("ROLLBACK"); } catch { /* keep original error */ }
    throw error;
  }
}
function event(db, actor, eventType, namespace, entityKind, entityId, payload) {
  const occurredAt = nowIso();
  const eventId = id("evt");
  const result = db.prepare("INSERT INTO graph_events(event_id, occurred_at, actor, event_type, namespace, entity_kind, entity_id, payload) VALUES(?,?,?,?,?,?,?,?)")
    .run(eventId, occurredAt, actor, eventType, namespace, entityKind, entityId, json(payload));
  return Number(result.lastInsertRowid);
}
function setMeta(db, key, value) {
  db.prepare("INSERT INTO graph_meta(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value").run(key, value);
}
function bumpNamespace(db, namespace, seq) {
  setMeta(db, `namespace:${namespace}:version`, String(seq));
}
// ---- end copied from graph.ts ---------------------------------------------

// ---- operations ------------------------------------------------------------

// 2026-11-07 builder（需求 node-ec00b6f9）：arXiv id 前缀变体展开——节点别名常写
// 「arXiv:2610.33565」，link_to/归并传入裸 id「2610.33565」时 normalized() 不折叠
// 前缀，别名索引查不中。裸 id 与带前缀形态互相补全，版本后缀（v2）剥离后匹配。
function arxivAliasVariants(hint) {
  const m = String(hint || "").trim().match(/^(?:arxiv:)?(\d{4}\.\d{4,5})(?:v\d+)?$/i);
  if (!m) return [];
  const seen = new Set([normalized(hint)]);
  return [`arXiv:${m[1]}`, m[1]]
    .map((v) => normalized(v))
    .filter((v) => !seen.has(v) && (seen.add(v), true));
}

// 2026-10-24 图谱智能化：研究领域节点的实体解析——同一实体（同 kind）换措辞
// 重写时按别名索引或精确语句归并到既有节点，不长重复节点。
function resolveExistingNode(db, input, namespace) {
  const statementKey = text(input.statement, "statement").toLocaleLowerCase();
  const exact = db.prepare("SELECT id FROM graph_nodes WHERE namespace=? AND kind=? AND lower(statement)=? AND status IN ('verified','active') ORDER BY updated_at DESC, id ASC LIMIT 1")
    .get(namespace, input.kind, statementKey);
  if (exact) return { id: exact.id, by: "statement" };
  if (namespace === "research:domain") {
    for (const alias of list(input.aliases)) {
      const candidates = [normalized(alias), ...arxivAliasVariants(alias)];
      let row = null;
      for (const cand of candidates) {
        row = db.prepare("SELECT node_id FROM graph_entity_aliases WHERE namespace=? AND alias_normalized=? ORDER BY updated_at DESC LIMIT 1")
          .get(namespace, cand);
        if (row) break;
      }
      if (!row) continue;
      const node = db.prepare("SELECT id, kind, status FROM graph_nodes WHERE id=?").get(row.node_id);
      if (node && node.status in LIVE_STATUSES_WRAPPER && node.kind === input.kind)
        return { id: node.id, by: `alias:${alias}` };
    }
  }
  return null;
}
// LIVE_STATUSES membership helper (Set.has via object wrapper for sqlite row).
const LIVE_STATUSES_WRAPPER = { verified: true, active: true, disputed: true };

// 2026-10-24 图谱智能化：link_to——一次 write_knowledge 同时连边。调用方给
// [{node_id | title, type?, why?}]；目标按 id → 别名索引 → 精确语句解析；
// 解析不到的记 unresolved（不失败——部分连边好于全部拒绝）；同向同类型活跃
// 边已存在则幂等跳过。仅 research:domain 开放（品味层不开关系面）。
function applyResearchLinks(db, node, linksRaw, sourceRef) {
  if (!Array.isArray(linksRaw) || !linksRaw.length) return undefined;
  const created = [], unresolved = [];
  if (node.namespace !== "research:domain")
    return { created, unresolved, skipped: "link_to 仅 research:domain 开放" };
  for (const raw of linksRaw.slice(0, 16)) {
    if (!raw || typeof raw !== "object") continue;
    const type = EDGE_TYPES.has(raw.type) ? raw.type : "related_to";
    const why = optionalText(raw.why, 400);
    let targetId = optionalText(raw.node_id, 200);
    let resolvedBy = targetId ? "id" : "";
    if (!targetId) {
      const hint = optionalText(raw.title ?? raw.alias, 400);
      if (!hint) { unresolved.push({ hint: "", reason: "no node_id/title" }); continue; }
      let row = db.prepare("SELECT node_id FROM graph_entity_aliases WHERE namespace=? AND alias_normalized=? ORDER BY updated_at DESC LIMIT 1")
        .get(node.namespace, normalized(hint));
      if (!row) {
        // 2026-11-07 builder（需求 node-ec00b6f9）：裸 arXiv id 试 arXiv:/arxiv: 前缀变体
        for (const cand of arxivAliasVariants(hint)) {
          row = db.prepare("SELECT node_id FROM graph_entity_aliases WHERE namespace=? AND alias_normalized=? ORDER BY updated_at DESC LIMIT 1")
            .get(node.namespace, cand);
          if (row) { resolvedBy = "alias:arxiv-prefix"; break; }
        }
      }
      if (row) {
        if (!resolvedBy) resolvedBy = "alias";
        targetId = row.node_id;
      } else {
        row = db.prepare("SELECT id FROM graph_nodes WHERE namespace=? AND kind<>'evidence' AND lower(statement)=? AND status IN ('verified','active') LIMIT 1")
          .get(node.namespace, hint.toLocaleLowerCase());
        if (row) { targetId = row.id; resolvedBy = "statement"; }
      }
    }
    if (!targetId) { unresolved.push({ hint: optionalText(raw.title ?? raw.alias ?? raw.node_id, 200), reason: "node not found" }); continue; }
    if (targetId === node.id) continue;
    const dup = db.prepare("SELECT id FROM graph_edges WHERE from_id=? AND to_id=? AND type=? AND status IN ('verified','active') LIMIT 1")
      .get(node.id, targetId, type);
    if (dup) { created.push({ to: targetId, type, resolvedBy, deduped: true }); continue; }
    try {
      const edge = makeEdge({
        namespace: node.namespace, from: node.id, to: targetId, type,
        source: { ref: sourceRef, summary: why || "write_knowledge link_to" },
        mechanism: why, confidence: 0.8,
      }, "active");
      transaction(db, () => {
        const seq = event(db, "network_weaver", "session.edge.written", edge.namespace, "edge", edge.id, { source: edge.source, type: edge.type, via: "link_to" });
        insertEdge(db, edge, seq);
        bumpNamespace(db, edge.namespace, seq);
      });
      created.push({ to: targetId, type, resolvedBy, edgeId: edge.id });
    } catch (error) {
      unresolved.push({ hint: targetId, reason: error instanceof Error ? error.message : String(error) });
    }
  }
  return { created, unresolved };
}

// graph.ts: writeSessionKnowledge — one durable node + session evidence.
function writeKnowledge(db, input) {
  const namespace = input.namespace;
  assertWriteNamespace(namespace);
  if (namespace === "shared:core")
    assertSharedSessionKnowledge(input);
  // 实体解析（2026-10-24）：精确语句 → 研究域别名索引。归并到既有节点时
  // 不长重复节点，但 link_to 仍然应用（补边是增量，不是重复）。
  if (!input.force) {
    const existing = resolveExistingNode(db, input, namespace);
    if (existing) {
      const row = db.prepare("SELECT * FROM graph_nodes WHERE id=?").get(existing.id);
      const links = applyResearchLinks(db, nodeProjection(row), input.link_to, input.source?.ref);
      return { ok: true, alreadyExists: true, resolvedBy: existing.by, node: nodeProjection(row), ...(links ? { links } : {}) };
    }
  }
  const evidence = makeEvidence({ ...input, evidenceIds: [] }, "session", "session_weaver");
  const node = makeNode({ ...input, evidenceNodeIds: [...new Set([...list(input.evidenceNodeIds, 32, 120), evidence.id])] }, "active");
  evidence.formalNodeId = node.id;
  const result = transaction(db, () => {
    const evidenceSeq = event(db, "network_weaver", "session.evidence.retained", node.namespace, "evidence", evidence.id, { source: evidence.source, sourceKind: "session_weaver" });
    insertEvidence(db, evidence, evidenceSeq);
    const nodeSeq = event(db, "network_weaver", "session.node.written", node.namespace, "node", node.id, { evidenceId: evidence.id, source: node.source, kind: node.kind });
    insertNode(db, node, nodeSeq);
    db.prepare("INSERT OR IGNORE INTO graph_formal_evidence_links(formal_type,formal_id,evidence_id,proposal_id,created_at,version) VALUES(?,?,?,?,?,?)")
      .run("node", node.id, evidence.id, null, node.updatedAt, nodeSeq);
    db.prepare("UPDATE graph_evidence_records SET state='reviewed', formal_node_id=?, updated_at=?, version=? WHERE id=?")
      .run(node.id, node.updatedAt, nodeSeq, evidence.id);
    bumpNamespace(db, node.namespace, nodeSeq);
    return { ...nodeProjection({ ...node, version: nodeSeq }), evidenceId: evidence.id, seq: nodeSeq, immediatelyQueryable: true, maintenance: "asynchronous" };
  });
  const links = applyResearchLinks(db, result, input.link_to, input.source?.ref);
  return { ok: true, alreadyExists: false, node: result, ...(links ? { links } : {}) };
}

// graph.ts: writeSessionRelation — one edge + session evidence inside a
// private namespace or the research domain graph (research:domain, 2026-10-23).
function writeRelation(db, input) {
  const namespace = input.namespace;
  assertWriteRelationNamespace(namespace);
  const evidence = makeEvidence({ namespace, kind: "evidence", statement: input.evidenceStatement ?? "Session evidence for a relationship.", source: input.source, scope: input.scope, conditions: input.conditions, exceptions: input.exceptions, confidence: input.confidence, risk: input.risk ?? "medium", tags: input.tags, evidenceIds: [] }, "session", "session_weaver");
  const edge = makeEdge({ ...input, evidenceNodeIds: [...new Set([...list(input.evidenceNodeIds, 32, 120), evidence.id])] }, "active");
  if (edge.type === "shares_mechanism") assertMechanismEvidence(db, edge);
  const result = transaction(db, () => {
    const evidenceSeq = event(db, "network_weaver", "session.evidence.retained", edge.namespace, "evidence", evidence.id, { source: evidence.source, sourceKind: "session_weaver" });
    insertEvidence(db, evidence, evidenceSeq);
    const edgeSeq = event(db, "network_weaver", "session.edge.written", edge.namespace, "edge", edge.id, { evidenceId: evidence.id, source: edge.source, type: edge.type });
    insertEdge(db, edge, edgeSeq);
    db.prepare("INSERT OR IGNORE INTO graph_formal_evidence_links(formal_type,formal_id,evidence_id,proposal_id,created_at,version) VALUES(?,?,?,?,?,?)")
      .run("edge", edge.id, evidence.id, null, edge.updatedAt, edgeSeq);
    db.prepare("UPDATE graph_evidence_records SET state='reviewed', formal_node_id=?, updated_at=?, version=? WHERE id=?")
      .run(edge.id, edge.updatedAt, edgeSeq, evidence.id);
    bumpNamespace(db, edge.namespace, edgeSeq);
    return { ...edgeProjection({ ...edge, version: edgeSeq }), evidenceId: evidence.id, seq: edgeSeq, immediatelyQueryable: true, maintenance: "asynchronous" };
  });
  return { ok: true, edge: result };
}

// graph.ts: maintainGraph — merge_nodes / set_node_status / set_edge_status.
function maintain(db, input) {
  const action = text(input.action, "maintenance action", 80);
  const source = input.source && typeof input.source === "object" ? input.source : { ref: "system:network-maintainer", summary: "Post-admission graph maintenance" };
  if (action === "merge_nodes") {
    const primaryId = text(input.primaryNodeId, "primary node id", 200);
    const duplicateIds = [...new Set(list(input.duplicateNodeIds, 32, 200).filter((nodeId) => nodeId !== primaryId))];
    if (!duplicateIds.length) throw new Error("merge_nodes requires duplicate node ids");
    return transaction(db, () => {
      const primary = db.prepare("SELECT * FROM graph_nodes WHERE id=?").get(primaryId);
      if (!primary) throw new Error("graph node not found");
      assertWriteNamespace(primary.namespace);
      const duplicates = duplicateIds.map((nodeId) => {
        const row = db.prepare("SELECT * FROM graph_nodes WHERE id=?").get(nodeId);
        if (!row) throw new Error("graph node not found");
        return row;
      });
      if (duplicates.some((node) => node.namespace !== primary.namespace)) throw new Error("maintenance can merge only nodes inside one namespace");
      const aliases = new Set(parseJson(primary.aliases, []));
      for (const duplicate of duplicates) { for (const alias of parseJson(duplicate.aliases, [])) aliases.add(alias); if (["entity", "contact_identity"].includes(duplicate.kind)) aliases.add(duplicate.statement); }
      const mergedAliases = [...aliases].map((value) => optionalText(value, 160)).filter(Boolean).slice(0, 64);
      const timestamp = nowIso();
      const seq = event(db, "network_validator", "maintenance.nodes_merged", primary.namespace, "node", primary.id, { duplicateNodeIds: duplicateIds, source, detail: optionalText(input.detail, 1200) });
      db.prepare("UPDATE graph_nodes SET aliases=?,updated_at=?,version=? WHERE id=?").run(json(mergedAliases), timestamp, seq, primary.id);
      db.prepare("DELETE FROM graph_nodes_fts WHERE id=?").run(primary.id);
      db.prepare("INSERT INTO graph_nodes_fts(id,text,aliases) VALUES(?,?,?)").run(primary.id, primary.statement, mergedAliases.join(" "));
      for (const duplicate of duplicates) {
        const edge = makeEdge({ namespace: primary.namespace, from: duplicate.id, to: primary.id, type: "supersedes", source, scope: "Post-admission duplicate consolidation", conditions: "Same namespace and concrete duplicate", exceptions: "Original evidence remains linked to the superseded record", confidence: 1 }, "verified");
        insertEdge(db, edge, seq);
        db.prepare("UPDATE graph_nodes SET status='superseded',updated_at=?,version=? WHERE id=?").run(timestamp, seq, duplicate.id);
      }
      markExistingNodeIndexesDirty(db, primary.id, "maintenance-merge");
      bumpNamespace(db, primary.namespace, seq);
      return { ok: true, action, primaryNodeId: primary.id, duplicateNodeIds: duplicateIds, seq };
    });
  }
  if (action === "set_node_status") {
    const nodeId = text(input.nodeId, "node id", 200);
    const status = text(input.status, "node status", 80);
    if (!STATUSES.has(status)) throw new Error("invalid node status");
    return transaction(db, () => {
      const node = db.prepare("SELECT * FROM graph_nodes WHERE id=?").get(nodeId);
      if (!node) throw new Error("graph node not found");
      assertWriteNamespace(node.namespace);
      const seq = event(db, "network_validator", "maintenance.node_status", node.namespace, "node", node.id, { status, source, detail: optionalText(input.detail, 1200) });
      db.prepare("UPDATE graph_nodes SET status=?,updated_at=?,version=? WHERE id=?").run(status, nowIso(), seq, node.id);
      markExistingNodeIndexesDirty(db, node.id, "maintenance-status");
      bumpNamespace(db, node.namespace, seq);
      return { ok: true, action, nodeId: node.id, status, seq };
    });
  }
  if (action === "set_edge_status") {
    const edgeId = text(input.edgeId, "edge id", 200);
    const status = text(input.status, "edge status", 80);
    if (!STATUSES.has(status)) throw new Error("invalid edge status");
    return transaction(db, () => {
      const edge = db.prepare("SELECT * FROM graph_edges WHERE id=?").get(edgeId);
      if (!edge) throw new Error("graph edge not found");
      assertWriteNamespace(edge.namespace);
      const seq = event(db, "network_validator", "maintenance.edge_status", edge.namespace, "edge", edge.id, { status, source, detail: optionalText(input.detail, 1200) });
      db.prepare("UPDATE graph_edges SET status=?,updated_at=?,version=? WHERE id=?").run(status, nowIso(), seq, edge.id);
      bumpNamespace(db, edge.namespace, seq);
      return { ok: true, action, edgeId: edge.id, status, seq };
    });
  }
  throw new Error("unsupported maintenance action");
}

// graph.ts: recordExtractionPolicy — durable rule, upserted by rule text.
function recordPolicy(db, input) {
  const rule = text(input.rule, "rule", 800);
  const kind = optionalText(input.kind, 120) || "extraction";
  const sourceRef = text(input.sourceRef, "source_ref", 500);
  const existing = db.prepare("SELECT policy_id, version, status FROM graph_extraction_policies WHERE rule=?").get(rule);
  const policyId = existing?.policy_id ?? `policy-${randomUUID()}`;
  const occurredAt = nowIso();
  if (existing) {
    db.prepare("UPDATE graph_extraction_policies SET kind=?, source_ref=?, updated_at=?, status='active', version=version+1 WHERE policy_id=?").run(kind, sourceRef, occurredAt, policyId);
  } else {
    db.prepare("INSERT INTO graph_extraction_policies(policy_id, rule, kind, source_ref, created_at, updated_at, status, version) VALUES(?,?,?,?,?,?,?,1)").run(policyId, rule, kind, sourceRef, occurredAt, occurredAt, "active");
  }
  event(db, "network_weaver", "extraction_policy_recorded", null, "policy", policyId, { rule, kind, sourceRef, version: (existing?.version ?? 0) + 1 });
  return { ok: true, policyId, rule, kind, sourceRef, status: "active", version: (existing?.version ?? 0) + 1, recordedAt: occurredAt };
}

// graph.ts: consolidatePolicies — retire duplicate extraction policies that a
// maintenance agent identified as re-statements of one rule. Retired rows stay
// in the table (evidence) but drop out of runPolicies()' status='active' view.
function consolidatePolicies(db, input) {
  const ids = (input.policyIds ?? []).map((id) => text(id, "policy id", 200)).filter(Boolean);
  if (!ids.length) return { ok: false, error: "policy_ids is required (non-empty)" };
  const occurredAt = nowIso();
  let retired = 0;
  for (const id of ids) {
    const row = db.prepare("SELECT status FROM graph_extraction_policies WHERE policy_id=?").get(id);
    if (!row) continue;
    if (row.status === "active") {
      db.prepare("UPDATE graph_extraction_policies SET status='retired', updated_at=? WHERE policy_id=?").run(occurredAt, id);
      retired += 1;
    }
  }
  event(db, "network_weaver", "extraction_policy_consolidated", null, "policy", ids.join(","), { policyIds: ids, retired, at: occurredAt });
  return { ok: true, retired, policyIds: ids };
}

// graph.ts: submitFeedback — Main submits user feedback to the backend queue.
function submitFeedback(db, input) {
  const feedback = text(input.feedback, "feedback", 1_200);
  const kind = optionalText(input.kind, 120) || "extraction";
  const sessionRef = text(input.sessionRef, "session_ref", 200);
  const feedbackId = `feedback-${randomUUID()}`;
  const occurredAt = nowIso();
  db.prepare("INSERT INTO graph_user_feedback(feedback_id, agent_id, feedback, kind, session_ref, status, created_at, updated_at) VALUES(?,?,?,?,?,?,?,?)")
    .run(feedbackId, "main", feedback, kind, sessionRef, "open", occurredAt, occurredAt);
  event(db, "main", "user_feedback.submitted", null, "feedback", feedbackId, { feedback, kind, sessionRef });
  return { ok: true, feedbackId, feedback, kind, status: "open", submittedAt: occurredAt };
}

// graph.ts: resolveFeedback — mark one open feedback item done.
function resolveFeedback(db, feedbackId) {
  const idValue = text(feedbackId, "feedback id", 200);
  const row = db.prepare("SELECT feedback_id, status FROM graph_user_feedback WHERE feedback_id=?").get(idValue);
  if (!row)
    throw new Error("feedback not found");
  if (row.status !== "open")
    return { ok: true, feedbackId: row.feedback_id, status: row.status };
  const occurredAt = nowIso();
  db.prepare("UPDATE graph_user_feedback SET status='done', updated_at=? WHERE feedback_id=?").run(occurredAt, idValue);
  event(db, "network_weaver", "user_feedback.resolved", null, "feedback", idValue, {});
  return { ok: true, feedbackId: idValue, status: "done", resolvedAt: occurredAt };
}

function hermesDataRoot() {
  const integrationHome = String(process.env.INTEGRATION_HOME || "").trim();
  if (integrationHome) return integrationHome;
  const home = String(process.env.HERMES_HOME || "").trim();
  if (!home) return "<DATA_ROOT>";
  const normalized = home.replace(/[\\/]+$/, "").replace(/\\/g, "/");
  const parts = normalized.split("/");
  if (parts.length >= 2 && parts[parts.length - 2].toLowerCase() === "profiles")
    return parts.slice(0, -2).join("/") || ".";
  return normalized;
}

// ---- context_compiler_publish (canonical resident-profiles store) -----------
// The active Hermes resident-profiles runtime owns the source-view fingerprint,
// role filtering, provenance binding and Pack freshness semantics.  The
// resident-graph adapter must delegate publication to that canonical writer;
// keeping a second SQL implementation here silently omits `sourceView` from
// version_vector and makes every Pack look source-integrity-invalid forever.
let canonicalGraphModulePromise;
async function publishPackCanonical(input) {
  if (!canonicalGraphModulePromise) {
    const modulePath = path.resolve(
      process.env.INTEGRATION_RESIDENT_PLUGIN ||
      path.join(hermesDataRoot(), "plugins", "resident-profiles"),
      "dist", "graph.js",
    );
    canonicalGraphModulePromise = import(pathToFileURL(modulePath).href);
  }
  const { FederatedGraphStore } = await canonicalGraphModulePromise;
  const profileModulePath = path.resolve(
    process.env.INTEGRATION_RESIDENT_PLUGIN ||
    path.join(hermesDataRoot(), "plugins", "resident-profiles"),
    "dist", "agent-profiles.js",
  );
  const { discoverAgentProfiles } = await import(pathToFileURL(profileModulePath).href);
  const runtimePath = process.env.INTEGRATION_RESIDENT_CONFIG ||
    path.join(hermesDataRoot(), "plugins", "resident-profiles", "hermes-resident-runtime.json");
  const runtime = JSON.parse(fs.readFileSync(runtimePath, "utf8").replace(/^\uFEFF/, ""));
  const residentConfig = runtime.plugins?.entries?.["resident-profiles"]?.config ?? {};
  const agents = runtime.agents?.list ?? [];
  const configuredWriteDb = String(process.env.GRAPH_WRITE_DB || "").trim();
  const targetDbPath = path.normalize(configuredWriteDb);
  const targetStateRoot = configuredWriteDb && path.basename(targetDbPath).toLowerCase() === "federated-graph.sqlite"
    ? path.dirname(path.dirname(targetDbPath))
    : path.resolve(process.env.STATE_ROOT || residentConfig.stateRoot || hermesDataRoot());
  const store = new FederatedGraphStore({
    stateRoot: targetStateRoot,
    legacyStateRoots: residentConfig.legacyStateRoots ?? [],
    projectAccess: residentConfig.projectAccess,
    agentProfiles: discoverAgentProfiles(agents),
    initializePacks: false,
  });
  try {
    return store.publishContextPack("network_validator", input.agentId, {
      mode: input.mode,
      scopeKey: input.scopeKey,
      content: input.content,
      expiresInHours: input.expiresInHours,
      diffSummary: input.diffSummary,
    });
  } finally {
    store.close();
  }
}

// ---- legacy SQL publisher retained below for isolated historical reference --
const PERSISTENT_PACK_EXPIRY = "9999-12-31T23:59:59.999Z";
const FRONTEND_AGENT_IDS = ["main", "social", "operator", "docs"];
const PACK_ELIGIBLE_STATUSES = ["verified", "active"];

function tokenEstimate(value) {
  // graph.ts: Math.ceil(value.length / 2.5)
  return Math.ceil(value.length / 2.5);
}

// graph.ts: hasSharedUserLayer — legacy global-user layer present?
function hasSharedUserLayer(db) {
  return Boolean(db.prepare("SELECT 1 AS present FROM graph_nodes WHERE namespace='private:agent' AND status IN ('verified','active') LIMIT 1").get()?.present);
}

// graph.ts: contextNodeAppliesToAgent — agent:/domain: tag filtering.
function contextNodeAppliesToAgent(node, agentId, profileDomains) {
  const tags = Array.isArray(node.tags) ? node.tags.map(String) : [];
  const explicitAgents = tags.filter((tag) => tag.startsWith("agent:"));
  const explicitDomains = tags.filter((tag) => tag.startsWith("domain:"));
  if (explicitAgents.length && !explicitAgents.includes("agent:all") && !explicitAgents.includes(`agent:${normalized(agentId)}`))
    return false;
  if (explicitDomains.length && !explicitDomains.includes("domain:all")
    && !explicitDomains.some((tag) => (profileDomains || []).includes(tag.slice("domain:".length))))
    return false;
  return true;
}

// graph.ts: contextNamespaceVersionForAgent — pack-relevant version of one
// namespace for one agent (node/edge versions after eligibility filtering).
function contextNamespaceVersionForAgent(db, agentId, namespace, profileDomains) {
  const rows = db.prepare("SELECT * FROM graph_nodes WHERE namespace=? AND status IN ('verified','active')").all(namespace)
    .map((row) => nodeProjection(row))
    .filter((node) => PACK_ELIGIBLE_STATUSES.includes(node.status))
    .filter((node) => contextNodeAppliesToAgent(node, agentId, profileDomains));
  const nodeVersion = Math.max(0, ...rows.map((node) => Number(node.version ?? 0)));
  const nodeIds = rows.map((node) => node.id);
  if (!nodeIds.length)
    return nodeVersion;
  const edgeVersion = Number(db.prepare(`SELECT COALESCE(MAX(version), 0) AS version FROM graph_edges WHERE namespace=? AND status IN ('verified','active') AND from_id IN (${nodeIds.map(() => "?").join(",")}) AND to_id IN (${nodeIds.map(() => "?").join(",")})`).get(namespace, ...nodeIds, ...nodeIds).version);
  return Math.max(nodeVersion, edgeVersion);
}

function profileDomainsFor(db, agentId) {
  // graph.ts frontendProfile: main -> builtin ["coordination"]; others read
  // graph_agent_profiles.domains.
  if (agentId === "main")
    return ["coordination"];
  const row = db.prepare("SELECT domains FROM graph_agent_profiles WHERE agent_id=?").get(agentId);
  return parseJson(row?.domains, []);
}

function publishPack(db, input) {
  const agentId = text(input.agentId, "agent id", 120);
  if (!FRONTEND_AGENT_IDS.includes(agentId))
    throw new Error(`unknown, deferred, or background frontend agent: ${agentId}`);
  const mode = optionalText(input.mode, 120) || "default";
  const scopeKey = optionalText(input.scopeKey, 160) || "default";
  // graph.ts allowedNamespaces (no project scopes configured here):
  //   main              -> private:agent (if shared user layer) + shared:core
  //   other frontends   -> private:<agent> + private:agent (if present) + shared:core
  const allowed = [];
  if (agentId !== "main")
    allowed.push(`private:${agentId}`);
  if (hasSharedUserLayer(db))
    allowed.push("private:agent");
  allowed.push("shared:core");
  const authoredContent = text(input.content, "context pack content", 100_000)
    .replace(/\s*<graph-evidence-handles>[\s\S]*?<\/graph-evidence-handles>\s*/gi, "\n")
    .trim();
  if (/\b(?:wxid_[A-Za-z0-9]+|graph:(?:node|edge)-[A-Za-z0-9-]+)\b/i.test(authoredContent))
    throw new Error("context pack content must not expose raw source identifiers or graph handles");
  // When source_node_ids are omitted, choose from the complete authorized
  // network view using the same role-kind lens as contextSource(). Namespace
  // is an access boundary, not a relevance ranking. New/changed-node priority
  // is supplied to the compiler in sourceChanges; this writer only binds the
  // deterministic eligible source set used by the role view.
  const ids = list(input.sourceNodeIds, 120, 200);
  if (!ids.length) {
    const profileDomains = profileDomainsFor(db, agentId);
    const placeholders = allowed.map(() => "?").join(",");
    const kindPriority = agentId === "social"
      ? `CASE kind WHEN 'contact_identity' THEN 0 WHEN 'contact_interaction' THEN 1 WHEN 'social_event' THEN 2 WHEN 'entity' THEN 3 WHEN 'user_fact' THEN 4 WHEN 'preference' THEN 5 WHEN 'tool_knowledge' THEN 6 WHEN 'tool_guidance' THEN 6 WHEN 'failure' THEN 6 WHEN 'spec' THEN 7 WHEN 'strategy' THEN 7 WHEN 'self_model' THEN 8 ELSE 9 END`
      : agentId === "operator"
        ? `CASE kind WHEN 'device' THEN 0 WHEN 'tool_guidance' THEN 1 WHEN 'tool_knowledge' THEN 1 WHEN 'failure' THEN 1 WHEN 'spec' THEN 2 WHEN 'strategy' THEN 2 WHEN 'project_fact' THEN 3 WHEN 'user_fact' THEN 4 WHEN 'preference' THEN 4 WHEN 'self_model' THEN 5 ELSE 6 END`
        : agentId === "docs"
          ? `CASE kind WHEN 'document' THEN 0 WHEN 'tool_guidance' THEN 1 WHEN 'tool_knowledge' THEN 1 WHEN 'failure' THEN 1 WHEN 'project_fact' THEN 2 WHEN 'task' THEN 2 WHEN 'goal' THEN 2 WHEN 'spec' THEN 3 WHEN 'strategy' THEN 3 WHEN 'user_fact' THEN 4 WHEN 'preference' THEN 4 WHEN 'self_model' THEN 5 ELSE 6 END`
          : `CASE kind WHEN 'user_fact' THEN 0 WHEN 'preference' THEN 0 WHEN 'goal' THEN 0 WHEN 'strategy' THEN 0 WHEN 'spec' THEN 0 WHEN 'tool_knowledge' THEN 1 WHEN 'tool_guidance' THEN 1 WHEN 'failure' THEN 1 WHEN 'self_model' THEN 2 ELSE 3 END`;
    const eligible = db.prepare(`SELECT * FROM graph_nodes WHERE namespace IN (${placeholders}) AND status IN ('verified','active') ORDER BY ${kindPriority}, confidence DESC, updated_at DESC, id ASC`).all(...allowed)
      .map((row) => nodeProjection(row))
      .filter((node) => PACK_ELIGIBLE_STATUSES.includes(node.status))
      .filter((node) => contextNodeAppliesToAgent(node, agentId, profileDomains))
      .filter((node) => !["historical_network", "raw_review"].includes(String(node.source?.origin ?? "")) || Boolean(optionalText(node.source?.timeRange, 500)))
      .map((node) => node.id);
    ids.push(...eligible.slice(0, 200));
  }
  if (ids.length) {
    const rows = db.prepare(`SELECT * FROM graph_nodes WHERE id IN (${ids.map(() => "?").join(",")})`).all(...ids);
    if (rows.length !== ids.length || rows.some((row) => !allowed.includes(row.namespace) || !PACK_ELIGIBLE_STATUSES.includes(row.status)))
      throw new Error("context pack may cite only current approved or formalized historical knowledge nodes in the authorized namespaces");
  }
  const tokenCount = tokenEstimate(authoredContent);
  if (tokenCount > 40_000)
    throw new Error("context pack exceeds the 40K token budget");
  // graph.ts contextCheck().graphVersionVector — per-namespace pack-relevant
  // versions (with agent/domain tag filtering) plus the agent profile version.
  const profileDomains = profileDomainsFor(db, agentId);
  const graphVersionVector = {};
  for (const ns of allowed)
    graphVersionVector[ns] = contextNamespaceVersionForAgent(db, agentId, ns, profileDomains);
  const profileRow = db.prepare("SELECT profile_version FROM graph_agent_profiles WHERE agent_id=?").get(agentId);
  graphVersionVector[`profile:${agentId}`] = Number(profileRow?.profile_version ?? 0);
  // Durable default Packs never expire; scoped Packs may.
  const durableDefaultPack = mode === "default" && scopeKey === "default";
  const requestedHours = !durableDefaultPack && Number.isInteger(input.expiresInHours)
    ? Math.min(30 * 24, Math.max(1, Math.trunc(input.expiresInHours)))
    : undefined;
  const expiresAt = requestedHours ? new Date(Date.now() + requestedHours * 3_600_000).toISOString() : PERSISTENT_PACK_EXPIRY;
  return transaction(db, () => {
    const current = db.prepare("SELECT version FROM graph_context_packs WHERE agent_id=? AND mode=? AND scope_key=? AND state='current' ORDER BY version DESC LIMIT 1").get(agentId, mode, scopeKey);
    const latest = db.prepare("SELECT COALESCE(MAX(version), -1) AS version FROM graph_context_packs WHERE agent_id=? AND mode=? AND scope_key=?").get(agentId, mode, scopeKey);
    const version = Number(latest.version) + 1;
    const packId = id("pack");
    if (current)
      db.prepare("UPDATE graph_context_packs SET state='superseded' WHERE agent_id=? AND mode=? AND scope_key=? AND state='current'").run(agentId, mode, scopeKey);
    const seq = event(db, "network_validator", "pack.published", null, "pack", packId, { agentId, mode, scopeKey, version, sourceNodeIds: ids, tokenCount });
    db.prepare("INSERT INTO graph_context_packs(id,agent_id,mode,scope_key,version,content,source_node_ids,version_vector,token_estimate,created_at,expires_at,state,diff_summary) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)")
      .run(packId, agentId, mode, scopeKey, version, authoredContent, json(ids), json(graphVersionVector), tokenCount, nowIso(), expiresAt, "current", optionalText(input.diffSummary, 1_000));
    return { packId, version, graphVersionVector, tokenEstimate: tokenCount, expiresAt, seq };
  });
}

// graph_write review_pack — backend weaver/validator writes its assessment of
// the CURRENT Pack's entries (what to keep / update / remove and why) into
// graph_meta (key "pack_review:<agentId>:<mode>:<scopeKey>"). pack-compiler.mjs
// reads this marker set on the next compile and hands it to the compiler so
// the revision is driven by the backend's discrimination, not a blind rewrite.
// The review is advisory: the compiler still judges against the graph source.
function reviewPack(db, input) {
  const agentId = text(input.agentId, "agent id", 120);
  if (!FRONTEND_AGENT_IDS.includes(agentId))
    throw new Error(`unknown, deferred, or background frontend agent: ${agentId}`);
  const mode = optionalText(input.mode, 120) || "default";
  const scopeKey = optionalText(input.scopeKey, 160) || "default";
  const reviewer = optionalText(input.reviewer, 120) || "network_weaver";
  // Entries arrive as an object array (list() is string-only, so map directly).
  const rawEntries = Array.isArray(input.entries) ? input.entries.slice(0, 100) : [];
  const entries = rawEntries.map((entry) => ({
    ref: text(entry?.ref ?? entry?.section ?? entry?.id, "entry reference", 200),
    verdict: optionalText(entry?.verdict, 40) || "keep", // keep | update | remove
    reason: optionalText(entry?.reason, 600) || "",
    confidence: Number.isFinite(Number(entry?.confidence)) ? Math.min(1, Math.max(0, Number(entry.confidence))) : 0.7,
  })).filter((entry) => entry.ref);
  const key = `pack_review:${agentId}:${mode}:${scopeKey}`;
  const record = { reviewer, reviewedAt: nowIso(), entries };
  const seq = event(db, reviewer, "pack.reviewed", null, "pack", agentId, { mode, scopeKey, entryCount: entries.length });
  setMeta(db, key, JSON.stringify(record));
  return { ok: true, agentId, mode, scopeKey, reviewed: entries.length, seq, key };
}

// ---- dispatch --------------------------------------------------------------

async function main() {
  let payload;
  try {
    const raw = fs.readFileSync(0, "utf8").trim();
    payload = JSON.parse(raw || "{}");
  } catch (error) {
    process.stdout.write(JSON.stringify({ ok: false, error: `invalid payload: ${error.message}` }));
    return;
  }
  const op = payload.op;
  if (!op) {
    process.stdout.write(JSON.stringify({ ok: false, error: "op is required: write_knowledge|write_relation|maintain|record_policy|submit_feedback|resolve_feedback|publish|consolidate_policies" }));
    return;
  }
  let db;
  try {
    db = new DatabaseSync(path.normalize(DB_PATH));
    db.exec("PRAGMA busy_timeout = 5000; PRAGMA foreign_keys = ON;");
    let result;
    switch (op) {
      case "write_knowledge": {
        const targetScope = payload.target_scope ?? "agent";
        let namespace;
        if (targetScope === "shared_core") {
          if (payload.target_agent_id) throw new Error("shared_core session knowledge must not name a private target agent");
          namespace = "shared:core";
        } else {
          const targetAgentId = text(payload.target_agent_id, "target agent id", 120);
          if (targetAgentId === "main") {
            // Main 自我层：所有 agent 共享的 [框架认知]/[需求] 命名空间（graph_query namespace 枚举无 private:main）。
            namespace = "private:agent";
          } else if (targetAgentId === "research") {
            // 2026-10-21: research 领域图谱——领域类 kind 进 research:domain，
            // 品味类 kind 进 research:taste（与四居民的以人为中心图谱隔离）。
            const domainKinds = new Set(["paper", "direction", "gap", "method", "concept"]);
            namespace = domainKinds.has(payload.kind) ? "research:domain" : "research:taste";
          } else if (!["social", "operator", "docs"].includes(targetAgentId))
            throw new Error(`unknown frontend agent for graph write: ${targetAgentId}`);
          else namespace = `private:${targetAgentId}`;
        }
        result = writeKnowledge(db, {
          namespace, kind: payload.kind, statement: payload.statement, aliases: payload.aliases, assertion: payload.assertion,
          source: { ref: payload.source?.ref, summary: payload.source?.summary, locator: payload.source?.locator, timeRange: payload.source?.time_range, sessionRef: payload.source?.session_ref, sessionFingerprint: payload.source?.session_fingerprint, messageRange: payload.source?.message_range, callRange: payload.source?.call_range, outputRange: payload.source?.output_range, origin: "curator" },
          scope: payload.scope, conditions: payload.conditions, exceptions: payload.exceptions, confidence: payload.confidence,
          risk: payload.risk, tags: payload.tags, evidenceNodeIds: payload.evidence_node_ids, force: payload.force === true,
          link_to: payload.link_to,
        });
        break;
      }
      case "write_relation": {
        const targetAgentId = text(payload.target_agent_id, "target agent id", 120);
        // 2026-10-23 (proposal 5): research relations land in the research domain
        // graph (same namespace convention as research-graph-hygiene.js); all
        // other agents keep their existing private/main namespace mapping and the
        // unknown-agent error is unchanged.
        let relationNamespace;
        if (targetAgentId === "main") {
          relationNamespace = "private:agent";
        } else if (targetAgentId === "research") {
          relationNamespace = "research:domain";
        } else if (["social", "operator", "docs"].includes(targetAgentId)) {
          relationNamespace = `private:${targetAgentId}`;
        } else {
          throw new Error(`unknown frontend agent for graph write: ${targetAgentId}`);
        }
        result = writeRelation(db, {
          namespace: relationNamespace, from: payload.from_id, to: payload.to_id, type: payload.type,
          evidenceStatement: payload.evidence_statement,
          source: { ref: payload.source?.ref, summary: payload.source?.summary, locator: payload.source?.locator, timeRange: payload.source?.time_range, sessionRef: payload.source?.session_ref, sessionFingerprint: payload.source?.session_fingerprint, messageRange: payload.source?.message_range, callRange: payload.source?.call_range, outputRange: payload.source?.output_range, origin: "curator" },
          mechanism: payload.mechanism, scope: payload.scope, conditions: payload.conditions, exceptions: payload.exceptions,
          confidence: payload.confidence, risk: payload.risk, tags: payload.tags, evidenceNodeIds: payload.evidence_node_ids,
        });
        break;
      }
      case "maintain":
        result = maintain(db, {
          action: payload.action, primaryNodeId: payload.primary_node_id, duplicateNodeIds: payload.duplicate_node_ids,
          nodeId: payload.node_id, edgeId: payload.edge_id, status: payload.status, detail: payload.detail, source: payload.source,
        });
        break;
      case "record_policy":
        result = recordPolicy(db, { rule: payload.rule, kind: payload.kind, sourceRef: payload.source_ref });
        break;
      case "consolidate_policies":
        result = consolidatePolicies(db, { policyIds: payload.policy_ids });
        break;
      case "submit_feedback":
        result = submitFeedback(db, { feedback: payload.feedback, kind: payload.kind, sessionRef: payload.session_ref });
        break;
      case "resolve_feedback":
        result = resolveFeedback(db, payload.feedback_id);
        break;
      case "publish":
        result = await publishPackCanonical({
          agentId: payload.agent_id, mode: payload.mode, scopeKey: payload.scope_key,
          content: payload.content, expiresInHours: payload.expires_in_hours, diffSummary: payload.diff_summary,
        });
        break;
      case "review_pack":
        result = reviewPack(db, {
          agentId: payload.agent_id, mode: payload.mode, scopeKey: payload.scope_key,
          entries: payload.entries, reviewer: payload.reviewer,
        });
        break;
      default:
        throw new Error(`unknown op: ${op}`);
    }
    process.stdout.write(JSON.stringify(result));
  } catch (error) {
    process.stdout.write(JSON.stringify({ ok: false, error: error instanceof Error ? error.message : String(error) }));
  } finally {
    if (db) db.close();
  }
}

main().catch((error) => {
  process.stdout.write(JSON.stringify({ ok: false, error: error instanceof Error ? error.message : String(error) }));
});
