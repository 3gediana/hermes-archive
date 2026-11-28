// Standalone graph query helper for the Hermes thin adapter.
// Reuses the query SQL / scoring logic from resident-profiles graph.ts
// (source: Hermes resident-profiles/src/graph.ts) — copied
// with attribution, NOT rewritten. This script opens the federated graph
// database READ-ONLY and returns compact JSON for graph_query/graph_status.
//
// Invocation: node graph_query.js   (JSON payload on stdin)
// Payload: { op: "query"|"status", query?, scope?, namespace?, project_id?,
//            limit?, include_inactive?, kind? }
// Output: single JSON object on stdout.

const { DatabaseSync } = require("node:sqlite");
const path = require("node:path");

function dataRootFromHome(home) {
  const normalized = String(home || "").trim().replace(/[\\/]+$/, "");
  if (!normalized) return "";
  const parts = normalized.split(/[\\/]+/);
  if (parts.length >= 2 && parts[parts.length - 2].toLowerCase() === "profiles") {
    return parts.slice(0, -2).join("/") || path.parse(normalized).root;
  }
  return normalized;
}

// Hermes multiplexes frontend turns under profiles/<name>, while the
// resident graph is shared by every profile.  Prefer the explicit integration
// contract, then normalize a profile home before deriving resident paths.
const dataRoot = dataRootFromHome(
  process.env.INTEGRATION_HOME || process.env.HERMES_HOME || "<DATA_ROOT>",
);
const residentRoot = process.env.INTEGRATION_RESIDENT_ROOT
  || path.join(dataRoot, "resident-agents");
const DB_PATH = process.env.INTEGRATION_GRAPH_DB
  || path.join(residentRoot, "graph", "federated-graph.sqlite");
// Permission model (mirrors graph.ts allowedNamespaces/scopedNamespaces):
// the Hermes caller is the "main" orchestrator. Default readable set is
// shared:core + the legacy shared user layer private:agent. A caller may
// explicitly opt into a private:social|operator|docs namespace or a
// shared:project:<id> namespace — read-only, never arbitrary SQL.
// 2026-10-23（P1-10）：researcher 查询→连边闭环需要显式白名单加
// research:domain|taste，否则图里 317 个 research 节点前台不可达。
const DEFAULT_NAMESPACES = ["shared:core", "private:agent"];
const EXPLICIT_NAMESPACES = ["shared:core", "private:agent", "private:social", "private:operator", "private:docs", "research:domain", "research:taste"];
const LIVE_STATUSES = new Set(["verified", "active", "disputed"]);
const ALL_STATUSES = ["verified", "active", "disputed", "expired", "superseded", "archived", "rejected"];
const NODE_KINDS = new Set([
  "user_fact", "preference", "goal", "entity", "social_event", "project_fact", "task", "document",
  "device", "tool_knowledge", "tool_guidance", "failure", "self_model", "spec", "strategy", "runtime_safety_rule", "parameter_candidate", "outcome",
  "evidence", "pattern", "hypothesis", "profile_candidate", "validation_gate", "contact_identity", "contact_interaction",
  "bridge_record", "company_pattern", "world_knowledge", "capability", "user_state",
  // research:domain 节点 kind（graph_write_knowledge research 分支）——
  // 缺了它们，带 kinds 过滤的 research 查询会被静默过滤成空。
  "paper", "gap", "direction", "method", "concept",
]);

// ---- copied from graph.ts (lexical helpers) --------------------------------
function normalized(value) {
  return String(value).normalize("NFKC").toLocaleLowerCase().replace(/[_-]+/g, " ").replace(/\s+/g, " ").trim();
}
function terms(value) {
  const chunks = normalized(value).match(/\p{Script=Han}+|[\p{L}\p{N}]+/gu) ?? [];
  const values = [];
  for (const chunk of chunks) {
    if (/\p{Script=Han}/u.test(chunk) && [...chunk].length > 1) {
      const characters = [...chunk];
      for (let index = 0; index < characters.length - 1; index += 1)
        values.push(`${characters[index]}${characters[index + 1]}`);
    } else {
      values.push(chunk);
    }
  }
  return [...new Set(values.filter((term) => term.length >= 2 || /[^\x00-\x7f]/.test(term)))].slice(0, 12);
}
function parseJson(value, fallback) {
  try { return JSON.parse(value); } catch { return fallback; }
}
function freshness(updatedAt) {
  const ageDays = Math.max(0, Math.floor((Date.now() - Date.parse(updatedAt)) / 86_400_000));
  return { ageDays, label: ageDays <= 7 ? "fresh" : ageDays <= 30 ? "recent" : ageDays <= 90 ? "aging" : "stale" };
}
function nodeProjection(row) {
  const source = parseJson(row.source, { ref: "unknown", summary: "unavailable" });
  return {
    id: row.id, namespace: row.namespace, kind: row.kind, statement: row.statement,
    aliases: parseJson(row.aliases, []), source,
    confidence: row.confidence, risk: row.risk, status: row.status,
    tags: parseJson(row.tags, []), updatedAt: row.updated_at,
    createdAt: row.created_at, version: row.version,
  };
}
function scoreNode(row, query, queryTerms) {
  let score = 0;
  const haystack = normalized(`${row.statement} ${row.aliases} ${row.tags}`);
  const queryNormalized = normalized(query);
  if (queryNormalized && haystack.includes(queryNormalized)) score += 6;
  for (const term of queryTerms) if (haystack.includes(term)) score += term.length >= 4 ? 2 : 1;
  score += row.confidence * 0.3;
  return score;
}

// ---- Embedding recall (unified-query semantics, phase 5 of
//      graph-memory-bge-embeddings plan) -------------------------------------
// The graph_embeddings table is populated by plugins/resident-graph/
// graph_embedding_index.js. We never auto-write on query; when the lexical
// result is thin we issue one embed call for the query, cosine-scan the
// in-memory vectors for the requested namespaces, and union the top
// semantic hits (deduped by id) into the returned set. Failure of the
// embedding API silently degrades to text-only recall.
//
// Env: GRAPH_EMBEDDING_API_KEY / OPENROUTER_API_KEY / OPENAI_API_KEY,
//      GRAPH_EMBEDDING_BASE_URL (default OpenRouter), GRAPH_EMBEDDING_MODEL
//      (default BAAI/bge-m3). Mirrors the indexer so one key configures both.
const EMBEDDING_API_KEY = process.env.GRAPH_EMBEDDING_API_KEY
  || process.env.OPENROUTER_API_KEY
  || process.env.OPENAI_API_KEY
  || "";
const EMBEDDING_BASE_URL = (process.env.GRAPH_EMBEDDING_BASE_URL
  || (process.env.OPENROUTER_API_KEY ? "https://openrouter.ai/api/v1" : "")
  || (process.env.OPENAI_API_KEY ? "https://api.openai.com/v1" : "")
  || "https://openrouter.ai/api/v1").replace(/\/+$/, "");
const EMBEDDING_MODEL = process.env.GRAPH_EMBEDDING_MODEL || "BAAI/bge-m3";
const MIN_SEMANTIC_SCORE = 0.56;

function decodeVector(buffer) {
  if (!buffer) return new Float32Array(0);
  const bytes = buffer instanceof Uint8Array ? buffer : new Uint8Array(buffer);
  const aligned = bytes.byteOffset % 4 === 0
    ? bytes
    : bytes.slice();
  return new Float32Array(aligned.buffer, aligned.byteOffset, Math.floor(aligned.byteLength / 4));
}
function cosineSimilarity(a, b) {
  if (!a.length || a.length !== b.length) return 0;
  let dot = 0, normA = 0, normB = 0;
  for (let i = 0; i < a.length; i += 1) {
    const av = a[i], bv = b[i];
    dot += av * bv; normA += av * av; normB += bv * bv;
  }
  if (normA === 0 || normB === 0) return 0;
  return dot / (Math.sqrt(normA) * Math.sqrt(normB));
}

async function embedQuery(text) {
  // 8s hard deadline — the embedding endpoint can hang (TCP accept but no
  // HTTP response body), which otherwise blocks the whole graph_query CLI
  // script indefinitely. With this guard, a stalled endpoint fails the
  // query (hard error) instead of degrading to lexical recall. 8s guarantees
  // graph_query returns well within any reasonable outer timeout.
  const ctrl = new AbortController();
  const timer = setTimeout(() => ctrl.abort(), 8000);
  let res;
  try {
    res = await fetch(`${EMBEDDING_BASE_URL}/embeddings`, {
      method: "POST",
      headers: {
        "content-type": "application/json",
        "authorization": `Bearer ${EMBEDDING_API_KEY}`,
      },
      body: JSON.stringify({ model: EMBEDDING_MODEL, input: text }),
      signal: ctrl.signal,
    });
  } finally {
    clearTimeout(timer);
  }
  if (!res.ok) {
    const body = await res.text().catch(() => "");
    throw new Error(`embedding HTTP ${res.status}: ${body.slice(0, 200)}`);
  }
  const json = await res.json();
  const vec = json?.data?.[0]?.embedding;
  if (!Array.isArray(vec) || !vec.length) throw new Error("embedding response missing data[0].embedding");
  return new Float32Array(vec);
}

function semanticQuery(db, namespaces, input, queryVector, limit) {
  // Mirrors src/graph.ts semanticQuery: pull every live, non-sensitive node in
  // the requested namespaces, join vectors, cosine-score, filter by
  // MIN_SEMANTIC_SCORE, sort desc. Cheap at the current graph size (~10k
  // nodes, bge-m3 1024-dim = ~40 MB max in memory for a full scan) and
  // keeps us dependency-free (no sqlite-vec extension required). The indexer
  // is responsible for pre-populating the vectors; this read path never
  // writes.
  const statuses = input.includeInactive ? ALL_STATUSES : [...LIVE_STATUSES];
  const placeholders = namespaces.map(() => "?").join(",");
  const statusPlaceholders = statuses.map(() => "?").join(",");
  const kinds = (input.kinds ?? []).filter((kind) => NODE_KINDS.has(kind));
  const kindClause = kinds.length ? ` AND kind IN (${kinds.map(() => "?").join(",")})` : "";
  const args = [...namespaces, ...statuses, ...kinds];
  const rows = db.prepare(`SELECT * FROM graph_nodes WHERE namespace IN (${placeholders}) AND status IN (${statusPlaceholders})${kindClause}`).all(...args)
    .filter((row) => row.risk !== "sensitive");
  const embeddings = rows.length
    ? db.prepare(`SELECT node_id, vector FROM graph_embeddings WHERE node_id IN (${rows.map(() => "?").join(",")})`).all(...rows.map((row) => row.id))
    : [];
  const vectors = new Map(embeddings.map((entry) => [entry.node_id, decodeVector(entry.vector)]));
  const queryTerms = terms(input.query);
  const matching = rows.map((row) => {
    const semantic = vectors.get(row.id) ? cosineSimilarity(queryVector, vectors.get(row.id)) : undefined;
    const lexical = queryTerms.length
      ? queryTerms.filter((term) => normalized(`${row.statement} ${row.aliases} ${row.tags}`).includes(term)).length / queryTerms.length
      : 0;
    const score = semantic === undefined ? lexical * 0.15 + row.confidence * 0.05 : semantic * 0.8 + lexical * 0.15 + row.confidence * 0.05;
    return { row, semantic, lexical, score };
  }).filter((item) => item.semantic === undefined ? item.lexical >= 0.5 : item.semantic >= MIN_SEMANTIC_SCORE)
    .sort((a, b) => b.score - a.score || b.row.confidence - a.row.confidence || b.row.updated_at.localeCompare(a.row.updated_at) || a.row.namespace.localeCompare(b.row.namespace) || a.row.id.localeCompare(b.row.id));
  const page = matching.slice(0, limit);
  return {
    model: EMBEDDING_MODEL,
    minimum_semantic_score: MIN_SEMANTIC_SCORE,
    pending_index_count: Math.max(0, rows.length - embeddings.length),
    nodes: page.map((item) => ({ ...nodeProjection(item.row), score: Number(item.score.toFixed(4)), semantic_score: item.semantic === undefined ? undefined : Number(item.semantic.toFixed(4)), lexical_score: Number(item.lexical.toFixed(4)), freshness: freshness(item.row.updated_at) })),
  };
}

function resolveNamespaces(payload) {
  const scope = payload.scope ?? "all_visible";
  const explicit = payload.namespace;
  if (explicit) {
    if (!EXPLICIT_NAMESPACES.includes(explicit))
      throw new Error(`invalid graph namespace: ${explicit}`);
    return [explicit];
  }
  if (scope === "core")
    return DEFAULT_NAMESPACES;
  if (scope === "own")
    return ["shared:core"];
  if (scope === "project") {
    if (!payload.project_id)
      throw new Error("project scope requires project_id");
    return [`shared:project:${payload.project_id}`];
  }
  return DEFAULT_NAMESPACES;
}

function openDb() {
  const db = new DatabaseSync(DB_PATH, { readOnly: true, timeout: 8000 });
  db.exec("PRAGMA query_only = ON; PRAGMA busy_timeout = 8000;");
  return db;
}

async function runQuery(payload) {
  const db = openDb();
  try {
    const namespaces = resolveNamespaces(payload);
    const limit = Math.max(1, Math.min(Number(payload.limit ?? 12), 50));
    const placeholders = namespaces.map(() => "?").join(",");
    const statuses = payload.include_inactive ? ALL_STATUSES : [...LIVE_STATUSES];
    const statusPlaceholders = statuses.map(() => "?").join(",");
    const kinds = (payload.kinds ?? []).filter((kind) => NODE_KINDS.has(kind));
    const kindClause = kinds.length ? ` AND kind IN (${kinds.map(() => "?").join(",")})` : "";
    const rows = db.prepare(`SELECT * FROM graph_nodes WHERE namespace IN (${placeholders}) AND status IN (${statusPlaceholders})${kindClause}`).all(...namespaces, ...statuses, ...kinds);
    const query = String(payload.query ?? "").trim();
    const queryTerms = terms(query);
    const scored = rows
      .filter((row) => row.risk !== "sensitive")
      .map((row) => ({ row, score: scoreNode(row, query, queryTerms), lexical: scoreNode(row, query, queryTerms) }))
      .filter((item) => !query || item.score > 0)
      .sort((a, b) => b.score - a.score || b.row.confidence - a.row.confidence || b.row.updated_at.localeCompare(a.row.updated_at) || a.row.namespace.localeCompare(b.row.namespace) || a.row.id.localeCompare(b.row.id));
    // fresh_first (resident-graph 2026-04-28 #A): when the caller asks for a
    // recency view and no lexical query is filtering the set, promote the most
    // recently-updated live nodes so a current user correction/outcome wins a
    // top slot over a higher-confidence older fact. The slice preserves the
    // source-side diversity rule: same statement head (first 80 chars) only once,
    // so near-duplicate "today" nodes (same event recorded multiple times)
    // cannot waste slots meant for distinct knowledge.
    let pool = scored;
    if (payload.fresh_first === true && !query) {
      // Guard: a corrupted updated_at (e.g. "feedback...") sorts after every ISO
      // timestamp lexicographically and would steal the top slot — non-ISO values
      // sink to the bottom instead.
      const recencyKey = (row) => (/^\d{4}-\d{2}-\d{2}/.test(row.updated_at || "") ? row.updated_at : "");
      const seenHeads = new Set();
      pool = scored
        .slice()
        .sort((a, b) => recencyKey(b.row).localeCompare(recencyKey(a.row)) || b.row.confidence - a.row.confidence)
        .filter((item) => {
          const head = normalized(item.row.statement).slice(0, 80);
          if (seenHeads.has(head)) return false;
          seenHeads.add(head);
          return true;
        });
    }
    const page = pool.slice(0, limit);
    const base = {
      ok: true,
      recall: "lexical",
      as_of_seq: Number(db.prepare("SELECT COALESCE(MAX(seq),0) AS seq FROM graph_events").get().seq),
      namespaces,
      count: page.length,
      nodes: page.map((item) => ({ ...nodeProjection(item.row), score: Number(item.score.toFixed(4)), semantic_score: null, lexical_score: Number(item.lexical.toFixed(4)), freshness: freshness(item.row.updated_at) })),
    };
    // unifiedQuery semantics (faithful port of graph.ts): only supplement with
    // the embedding index when the lexical result is thin (<3 hits or top score
    // < 2), the caller did not opt out (semantic: false), and an embedding
    // provider is configured. API failure degrades to lexical, never errors.
    const topScore = base.nodes.length ? Number(base.nodes[0].score ?? 0) : 0;
    const textThin = base.nodes.length < 3 || topScore < 2;
    const queryText = query.trim().slice(0, 2_000);
    const embeddable = Boolean(EMBEDDING_API_KEY && EMBEDDING_BASE_URL && EMBEDDING_MODEL) && Boolean(queryText);
    if (payload.semantic === false || !textThin || !embeddable) {
      return base;
    }
    let semantic;
    try {
      const queryVector = await embedQuery(queryText);
      semantic = semanticQuery(db, namespaces, { query: queryText, kinds: payload.kinds, includeInactive: payload.include_inactive }, queryVector, limit);
    } catch (error) {
      return { ...base, semantic_error: error instanceof Error ? error.message : String(error) };
    }
    const seen = new Set(base.nodes.map((node) => node.id));
    const extra = semantic.nodes.filter((node) => !seen.has(node.id)).slice(0, Math.max(0, limit - base.nodes.length));
    return {
      ...base,
      nodes: [...base.nodes, ...extra],
      count: base.nodes.length + extra.length,
      recall: "lexical+semantic",
      semantic: { model: semantic.model, minimum_semantic_score: semantic.minimum_semantic_score, pending_index_count: semantic.pending_index_count },
    };
  } finally {
    db.close();
  }
}

function runStatus(db) {
  const nodeRows = db.prepare("SELECT namespace, COUNT(*) AS count FROM graph_nodes GROUP BY namespace ORDER BY namespace").all();
  const edgeRows = db.prepare("SELECT namespace, COUNT(*) AS count FROM graph_edges GROUP BY namespace ORDER BY namespace").all();
  const live = Number(db.prepare("SELECT COUNT(*) AS count FROM graph_nodes WHERE status IN ('verified','active','disputed')").get().count);
  const packCount = Number(db.prepare("SELECT COUNT(*) AS count FROM graph_context_packs WHERE state='current'").get().count);
  return {
    ok: true,
    database_path: DB_PATH,
    as_of_seq: Number(db.prepare("SELECT COALESCE(MAX(seq),0) AS seq FROM graph_events").get().seq),
    nodes: { total: nodeRows.reduce((sum, row) => sum + Number(row.count), 0), live, by_namespace: Object.fromEntries(nodeRows.map((row) => [row.namespace, Number(row.count)])) },
    edges: { total: edgeRows.reduce((sum, row) => sum + Number(row.count), 0), by_namespace: Object.fromEntries(edgeRows.map((row) => [row.namespace, Number(row.count)])) },
    context_packs: { current: packCount },
  };
}

function runNeighborhood(payload) {
  const startId = String(payload.node_id ?? "").trim();
  if (!startId) throw new Error("node_id is required for neighborhood query");
  const hops = Math.max(1, Math.min(Number(payload.hops ?? 1), 2));
  const db = openDb();
  try {
    const namespaces = resolveNamespaces(payload);
    const placeholders = namespaces.map(() => "?").join(",");
    const start = db.prepare(`SELECT * FROM graph_nodes WHERE id = ? AND namespace IN (${placeholders})`).get(startId, ...namespaces);
    if (!start) throw new Error(`node not found in allowed namespaces: ${startId}`);
    const visited = new Set([startId]);
    let frontier = [startId];
    const allEdges = [];
    for (let hop = 0; hop < hops && frontier.length; hop += 1) {
      const fp = frontier.map(() => "?").join(",");
      const edges = db.prepare(
        `SELECT * FROM graph_edges WHERE namespace IN (${placeholders}) AND (from_id IN (${fp}) OR to_id IN (${fp}))`
      ).all(...namespaces, ...frontier, ...frontier);
      const next = [];
      for (const edge of edges) {
        allEdges.push(edge);
        for (const end of [edge.from_id, edge.to_id]) {
          if (!visited.has(end)) { visited.add(end); next.push(end); }
        }
      }
      frontier = next;
    }
    const ids = [...visited];
    const idPlaceholders = ids.map(() => "?").join(",");
    const nodeRows = db.prepare(`SELECT * FROM graph_nodes WHERE id IN (${idPlaceholders}) AND namespace IN (${placeholders})`).all(...ids, ...namespaces);
    return {
      ok: true,
      start: nodeProjection(start),
      hops,
      nodes: nodeRows.map(nodeProjection),
      edges: allEdges.map((edge) => ({
        id: edge.id, namespace: edge.namespace, type: edge.type,
        from_id: edge.from_id, to_id: edge.to_id, direction: edge.direction,
        confidence: edge.confidence, reason: edge.reason,
        status: edge.status, updatedAt: edge.updated_at,
      })),
    };
  } finally {
    db.close();
  }
}

async function main() {
  const chunks = [];
  for await (const chunk of process.stdin) chunks.push(chunk);
  const payload = chunks.length ? JSON.parse(Buffer.concat(chunks).toString("utf8")) : {};
  if (payload.op === "status") {
    const db = openDb();
    try { return runStatus(db); } finally { db.close(); }
  }
  if (payload.op === "neighborhood" || payload.node_id) return runNeighborhood(payload);
  return await runQuery(payload);
}

main().then((out) => {
  process.stdout.write(JSON.stringify(out));
}).catch((error) => {
  process.stdout.write(JSON.stringify({ ok: false, error: error instanceof Error ? error.message : String(error) }));
  process.exit(1);
});
