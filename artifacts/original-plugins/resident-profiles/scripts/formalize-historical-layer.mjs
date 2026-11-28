import { randomUUID } from "node:crypto";
import fs from "node:fs";
import path from "node:path";
import { residentRoot } from "./runtime-paths.mjs";
import { DatabaseSync } from "node:sqlite";

// Historical L1-L5 material is a durable evidence layer. `--promote --apply`
// admits the already formalized historical records as verified *historical*
// knowledge: they may be selected for Context Packs, but they never become a
// claim about current state. Their retained time range and provenance remain
// mandatory. The legacy reclassification repair remains available as `--apply`
// without `--promote`.
const dbPath = process.env.RESIDENT_GRAPH_DB ?? path.join(residentRoot, "graph", "federated-graph.sqlite");
const dryRun = !process.argv.includes("--apply") && !process.argv.includes("--rollback");
const promoteHistorical = process.argv.includes("--promote");
const rollbackBatch = process.argv.includes("--rollback") ? process.argv[process.argv.indexOf("--rollback") + 1] : undefined;
const db = new DatabaseSync(dbPath);

function json(value) { return JSON.stringify(value ?? null); }
function parse(value, fallback) {
  try { return value ? JSON.parse(value) : fallback; } catch { return fallback; }
}
function addTag(value, tag) {
  const tags = Array.isArray(value) ? value : [];
  return [...new Set([...tags, tag])].filter((item) => typeof item === "string" && item.length <= 160);
}
function now() { return new Date().toISOString(); }

db.exec(`
  CREATE TABLE IF NOT EXISTS graph_historical_formalization_repairs (
    batch_id TEXT NOT NULL,
    node_id TEXT NOT NULL,
    prior_status TEXT NOT NULL,
    prior_source TEXT NOT NULL,
    prior_conditions TEXT NOT NULL,
    prior_tags TEXT NOT NULL,
    prior_version INTEGER NOT NULL,
    prior_evidence_formal_node_id TEXT,
    repaired_at TEXT NOT NULL,
    PRIMARY KEY(batch_id, node_id)
  );
  CREATE TABLE IF NOT EXISTS graph_historical_formalization_pack_repairs (
    batch_id TEXT NOT NULL,
    pack_id TEXT NOT NULL,
    prior_state TEXT NOT NULL,
    repaired_at TEXT NOT NULL,
    PRIMARY KEY(batch_id, pack_id)
  );
  CREATE TABLE IF NOT EXISTS graph_historical_knowledge_formalizations (
    batch_id TEXT NOT NULL,
    node_id TEXT NOT NULL,
    prior_status TEXT NOT NULL,
    prior_source TEXT NOT NULL,
    prior_conditions TEXT NOT NULL,
    prior_tags TEXT NOT NULL,
    prior_version INTEGER NOT NULL,
    prior_evidence_state TEXT,
    prior_evidence_formal_node_id TEXT,
    formalized_at TEXT NOT NULL,
    PRIMARY KEY(batch_id, node_id)
  );
  CREATE TABLE IF NOT EXISTS graph_historical_knowledge_formalization_links (
    batch_id TEXT NOT NULL,
    formal_id TEXT NOT NULL,
    evidence_id TEXT NOT NULL,
    PRIMARY KEY(batch_id, formal_id, evidence_id)
  );
  CREATE TABLE IF NOT EXISTS graph_historical_knowledge_formalization_pack_repairs (
    batch_id TEXT NOT NULL,
    pack_id TEXT NOT NULL,
    prior_state TEXT NOT NULL,
    formalized_at TEXT NOT NULL,
    PRIMARY KEY(batch_id, pack_id)
  );
`);

if (rollbackBatch) {
  const knowledgeRows = db.prepare("SELECT * FROM graph_historical_knowledge_formalizations WHERE batch_id=? ORDER BY node_id").all(rollbackBatch);
  if (knowledgeRows.length) {
    const packs = db.prepare("SELECT * FROM graph_historical_knowledge_formalization_pack_repairs WHERE batch_id=? ORDER BY pack_id").all(rollbackBatch);
    const historicalIds = new Set(knowledgeRows.map((row) => row.node_id));
    const newerPacks = db.prepare("SELECT id,state,source_node_ids FROM graph_context_packs WHERE state='current'").all()
      .filter((pack) => parse(pack.source_node_ids, []).some((id) => historicalIds.has(id)));
    const timestamp = now();
    const tx = db.prepare("BEGIN IMMEDIATE");
    try {
      tx.run();
      const event = db.prepare("INSERT INTO graph_events(event_id,occurred_at,actor,event_type,namespace,entity_kind,entity_id,payload) VALUES(?,?,?,?,?,?,?,?)");
      const result = event.run(`evt-${randomUUID()}`, timestamp, "historical_importer", "historical.knowledge.formalization_rolled_back", null, "knowledge_batch", rollbackBatch, json({ nodeCount: knowledgeRows.length, packCount: packs.length, newerPackCount: newerPacks.length, reason: "explicit rollback" }));
      const seq = Number(result.lastInsertRowid);
      const restoreNode = db.prepare("UPDATE graph_nodes SET status=?,source=?,conditions=?,tags=?,updated_at=?,version=? WHERE id=?");
      const restoreEvidence = db.prepare("UPDATE graph_evidence_records SET state=?,formal_node_id=?,updated_at=?,version=? WHERE id=?");
      for (const row of knowledgeRows) {
        restoreNode.run(row.prior_status, row.prior_source, row.prior_conditions, row.prior_tags, timestamp, seq, row.node_id);
        if (row.prior_evidence_state !== null)
          restoreEvidence.run(row.prior_evidence_state, row.prior_evidence_formal_node_id || null, timestamp, seq, row.node_id);
      }
      for (const pack of newerPacks) db.prepare("UPDATE graph_context_packs SET state='superseded' WHERE id=? AND state='current'").run(pack.id);
      db.prepare("DELETE FROM graph_historical_knowledge_formalization_links WHERE batch_id=?").run(rollbackBatch);
      for (const row of packs) db.prepare("UPDATE graph_context_packs SET state=? WHERE id=?").run(row.prior_state, row.pack_id);
      db.prepare("INSERT INTO graph_meta(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value").run(`historical:knowledge:rollback:${rollbackBatch}`, json({ seq, nodeCount: knowledgeRows.length, packCount: packs.length, rolledBackAt: timestamp }));
      db.prepare("COMMIT").run();
      console.log(JSON.stringify({ status: "rolled_back", mode: "historical_knowledge", dbPath, batchId: rollbackBatch, restoredNodes: knowledgeRows.length, supersededNewerPacks: newerPacks.length, restoredPacks: packs.length, seq, completedAt: timestamp }));
    } catch (error) {
      try { db.prepare("ROLLBACK").run(); } catch { /* preserve original error */ }
      throw error;
    } finally { db.close(); }
    process.exit(0);
  }
  const rows = db.prepare("SELECT * FROM graph_historical_formalization_repairs WHERE batch_id=? ORDER BY node_id").all(rollbackBatch);
  const packs = db.prepare("SELECT * FROM graph_historical_formalization_pack_repairs WHERE batch_id=? ORDER BY pack_id").all(rollbackBatch);
  if (!rows.length && !packs.length) throw new Error(`historical formalization repair batch not found: ${rollbackBatch}`);
  const timestamp = now();
  const event = db.prepare("INSERT INTO graph_events(event_id,occurred_at,actor,event_type,namespace,entity_kind,entity_id,payload) VALUES(?,?,?,?,?,?,?,?)");
  const tx = db.prepare("BEGIN IMMEDIATE");
  try {
    tx.run();
    const result = event.run(`evt-${randomUUID()}`, timestamp, "historical_importer", "historical.knowledge.reclassification_rolled_back", null, "knowledge_batch", rollbackBatch, json({ nodeCount: rows.length, packCount: packs.length, reason: "explicit rollback" }));
    const seq = Number(result.lastInsertRowid);
    const restoreNode = db.prepare("UPDATE graph_nodes SET status=?,source=?,conditions=?,tags=?,updated_at=?,version=? WHERE id=?");
    const restoreEvidence = db.prepare("UPDATE graph_evidence_records SET formal_node_id=?,updated_at=?,version=? WHERE id=?");
    for (const row of rows) {
      restoreNode.run(row.prior_status, row.prior_source, row.prior_conditions, row.prior_tags, timestamp, seq, row.node_id);
      restoreEvidence.run(row.prior_evidence_formal_node_id || null, timestamp, seq, row.node_id);
    }
    const restorePack = db.prepare("UPDATE graph_context_packs SET state=? WHERE id=?");
    for (const row of packs) restorePack.run(row.prior_state, row.pack_id);
    db.prepare("INSERT INTO graph_meta(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value").run(`historical:formalization:rollback:${rollbackBatch}`, json({ seq, nodeCount: rows.length, packCount: packs.length, rolledBackAt: timestamp }));
    db.prepare("COMMIT").run();
    console.log(JSON.stringify({ status: "rolled_back", dbPath, batchId: rollbackBatch, restoredNodes: rows.length, restoredPacks: packs.length, seq, completedAt: timestamp }));
  } catch (error) {
    try { db.prepare("ROLLBACK").run(); } catch { /* preserve original error */ }
    throw error;
  } finally { db.close(); }
  process.exit(0);
}

if (promoteHistorical) {
  const packKinds = new Set([
    "user_fact", "preference", "goal", "entity", "social_event", "project_fact", "task", "document",
    "device", "tool_knowledge", "tool_guidance", "failure", "self_model", "spec", "strategy",
    "contact_identity", "contact_interaction", "agent_spec", "background", "emotion_trigger", "positive_signal",
  ]);
  const trustedOrigins = new Set(["historical_network", "raw_review", "direct_raw_qq", "curator"]);
  // The first formalization pass deliberately kept these records archived.
  // This pass is the explicit, reversible admission requested for the
  // historical knowledge layer; it never sweeps arbitrary archived records.
  const rows = db.prepare("SELECT * FROM graph_nodes WHERE status='archived' AND tags LIKE '%historical_knowledge_formalized%' ORDER BY version ASC,id ASC").all()
    .filter((row) => packKinds.has(row.kind) && trustedOrigins.has(String(parse(row.source, {}).origin ?? "")) && Boolean(parse(row.source, {}).timeRange));
  const byNamespace = {};
  const byKind = {};
  const byLayer = {};
  for (const row of rows) {
    byNamespace[row.namespace] = (byNamespace[row.namespace] ?? 0) + 1;
    byKind[row.kind] = (byKind[row.kind] ?? 0) + 1;
    const layer = parse(row.tags, []).find((tag) => /^l[1-5]$/i.test(String(tag)))?.toUpperCase() ?? "HISTORY";
    byLayer[layer] = (byLayer[layer] ?? 0) + 1;
  }
  const preview = {
    dbPath,
    dryRun,
    mode: "historical_knowledge",
    formalizableNodes: rows.length,
    byNamespace,
    byKind,
    byLayer,
    excluded: "outcomes, patterns, hypotheses, profile candidates, validation gates, legacy tool telemetry, and records without a historical time range remain archived-only evidence",
    action: "admit bounded formalized historical knowledge as verified historical Pack evidence; it remains non-current and time-bounded",
    reversible: true,
  };
  if (dryRun) {
    console.log(JSON.stringify(preview));
    db.close();
    process.exit(0);
  }
  if (!rows.length) {
    console.log(JSON.stringify({ status: "unchanged", ...preview }));
    db.close();
    process.exit(0);
  }
  const timestamp = now();
  const batchId = `historical-knowledge-${randomUUID()}`;
  const backupDir = path.join(path.dirname(dbPath), "backups");
  fs.mkdirSync(backupDir, { recursive: true });
  const backupPath = path.join(backupDir, `federated-graph-before-${batchId}.sqlite`);
  db.exec(`VACUUM INTO '${backupPath.replaceAll("'", "''")}'`);
  const tx = db.prepare("BEGIN IMMEDIATE");
  try {
    tx.run();
    const event = db.prepare("INSERT INTO graph_events(event_id,occurred_at,actor,event_type,namespace,entity_kind,entity_id,payload) VALUES(?,?,?,?,?,?,?,?)");
    const result = event.run(`evt-${randomUUID()}`, timestamp, "historical_importer", "historical.knowledge.admitted", null, "knowledge_batch", batchId, json({ ...preview, status: "verified_historical_pack_knowledge" }));
    const seq = Number(result.lastInsertRowid);
    const saveNode = db.prepare("INSERT INTO graph_historical_knowledge_formalizations(batch_id,node_id,prior_status,prior_source,prior_conditions,prior_tags,prior_version,prior_evidence_state,prior_evidence_formal_node_id,formalized_at) VALUES(?,?,?,?,?,?,?,?,?,?)");
    const savePack = db.prepare("INSERT INTO graph_historical_knowledge_formalization_pack_repairs(batch_id,pack_id,prior_state,formalized_at) VALUES(?,?,?,?)");
    const updateNode = db.prepare("UPDATE graph_nodes SET status='verified',source=?,conditions=?,tags=?,updated_at=?,version=? WHERE id=? AND status='archived'");
    // Admission verifies the historical record as Pack-addressable historical
    // knowledge. It is never a Validator assertion about present reality.
    const updateEvidence = db.prepare("UPDATE graph_evidence_records SET state='retained',formal_node_id=?,updated_at=?,version=? WHERE id=?");
    const linkFormal = db.prepare("INSERT OR IGNORE INTO graph_formal_evidence_links(formal_type,formal_id,evidence_id,proposal_id,created_at,version) VALUES('node',?,?,?,?,?)");
    const linkBatch = db.prepare("INSERT OR IGNORE INTO graph_historical_knowledge_formalization_links(batch_id,formal_id,evidence_id) VALUES(?,?,?)");
    for (const row of rows) {
      const evidence = db.prepare("SELECT state,formal_node_id FROM graph_evidence_records WHERE id=?").get(row.id);
      if (!evidence) throw new Error(`historical formalization is missing evidence record for ${row.id}`);
      const priorTags = parse(row.tags, []);
      const layer = priorTags.find((tag) => /^l[1-5]$/i.test(String(tag)))?.toUpperCase() ?? "HISTORY";
      const tags = [...new Set(priorTags
        .filter((tag) => !["historical_formalized", "legacy_formalization_reclassified"].includes(String(tag)))
        .concat(["historical_knowledge", "historical_knowledge_formalized", "historical_pack_knowledge", `historical_admission:${batchId}`]))];
      const priorHistorical = parse(row.source, {}).historicalKnowledge ?? {};
      const source = { ...parse(row.source, {}), historicalKnowledge: { ...priorHistorical, batchId, admittedAt: timestamp, layer, currentState: false, packEligible: true } };
      const conditions = [...new Set([row.conditions, "Verified historical knowledge: this is not a claim about current state.", "Retain the historical time range and query fresh evidence before acting on a current-state question."].filter(Boolean))].join("; ");
      saveNode.run(batchId, row.id, row.status, row.source || "{}", row.conditions || "", row.tags || "[]", Number(row.version), evidence.state ?? null, evidence.formal_node_id ?? null, timestamp);
      updateNode.run(json(source), conditions, json(tags), timestamp, seq, row.id);
      updateEvidence.run(row.id, timestamp, seq, row.id);
      linkFormal.run(row.id, row.id, `historical-knowledge:${batchId}`, timestamp, seq);
      linkBatch.run(batchId, row.id, row.id);
    }
    for (const pack of db.prepare("SELECT id,state FROM graph_context_packs WHERE state='current'").all()) savePack.run(batchId, pack.id, pack.state, timestamp);
    db.prepare("INSERT INTO graph_meta(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value")
      .run("historical:knowledge:last-formalization", json({ batchId, seq, formalized: rows.length, backupPath, completedAt: timestamp, byNamespace, byKind, byLayer }));
    db.prepare("COMMIT").run();
    console.log(JSON.stringify({ status: "admitted", ...preview, batchId, seq, admitted: rows.length, backupPath, completedAt: timestamp }));
  } catch (error) {
    try { db.prepare("ROLLBACK").run(); } catch { /* preserve original error */ }
    throw error;
  } finally { db.close(); }
  process.exit(0);
}

const rows = db.prepare("SELECT * FROM graph_nodes WHERE status='active' AND tags LIKE '%historical_formalized%' ORDER BY version ASC, id ASC").all();
const currentPacks = db.prepare("SELECT id,agent_id,state,source_node_ids FROM graph_context_packs WHERE state='current'").all();
const historicalIds = new Set(rows.map((row) => row.id));
const invalidPacks = currentPacks.filter((pack) => parse(pack.source_node_ids, []).some((id) => historicalIds.has(id)));
const byLayer = {};
for (const row of rows) {
  const tags = parse(row.tags, []);
  const layer = tags.find((tag) => /^l[1-5]$/i.test(String(tag)))?.toUpperCase() ?? "LEGACY";
  byLayer[layer] = (byLayer[layer] ?? 0) + 1;
}
const preview = {
  dbPath,
  dryRun,
  legacyBulkActiveNodes: rows.length,
  byLayer,
  currentPacksReferencingLegacyNodes: invalidPacks.map((pack) => ({ id: pack.id, agentId: pack.agent_id })),
  action: "active historical bulk migration -> archived retained historical evidence; current Packs referencing it -> superseded",
  reversible: true,
};
if (dryRun) {
  console.log(JSON.stringify(preview));
  db.close();
  process.exit(0);
}

const timestamp = now();
const batchId = `historical-reclassify-${randomUUID()}`;
const tx = db.prepare("BEGIN IMMEDIATE");
try {
  tx.run();
  const event = db.prepare("INSERT INTO graph_events(event_id,occurred_at,actor,event_type,namespace,entity_kind,entity_id,payload) VALUES(?,?,?,?,?,?,?,?)");
  const result = event.run(`evt-${randomUUID()}`, timestamp, "historical_importer", "historical.knowledge.reclassified", null, "knowledge_batch", batchId, json({ ...preview, status: "retained_evidence" }));
  const seq = Number(result.lastInsertRowid);
  const saveRepair = db.prepare("INSERT INTO graph_historical_formalization_repairs(batch_id,node_id,prior_status,prior_source,prior_conditions,prior_tags,prior_version,prior_evidence_formal_node_id,repaired_at) VALUES(?,?,?,?,?,?,?,?,?)");
  const savePack = db.prepare("INSERT INTO graph_historical_formalization_pack_repairs(batch_id,pack_id,prior_state,repaired_at) VALUES(?,?,?,?)");
  const updateNode = db.prepare("UPDATE graph_nodes SET status='archived',source=?,conditions=?,tags=?,updated_at=?,version=? WHERE id=? AND status='active'");
  const updateEvidence = db.prepare("UPDATE graph_evidence_records SET formal_node_id=NULL,updated_at=?,version=? WHERE id=? AND formal_node_id=?");
  for (const row of rows) {
    const source = parse(row.source, {});
    const tags = addTag(addTag(parse(row.tags, []), "historical_knowledge"), "legacy_formalization_reclassified");
    const conditions = [row.conditions, "historical evidence layer; not current state; requires Validator admission before Pack use"].filter(Boolean).join("; ");
    const evidence = db.prepare("SELECT formal_node_id FROM graph_evidence_records WHERE id=?").get(row.id);
    saveRepair.run(batchId, row.id, row.status, row.source || "{}", row.conditions || "", row.tags || "[]", Number(row.version), evidence?.formal_node_id || null, timestamp);
    updateNode.run(json(source), conditions, json(tags), timestamp, seq, row.id);
    if (evidence?.formal_node_id === row.id) updateEvidence.run(timestamp, seq, row.id, row.id);
  }
  const supersedePack = db.prepare("UPDATE graph_context_packs SET state='superseded' WHERE id=? AND state='current'");
  for (const pack of invalidPacks) {
    savePack.run(batchId, pack.id, pack.state, timestamp);
    supersedePack.run(pack.id);
  }
  db.prepare("INSERT INTO graph_meta(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value").run("historical:formalization:last-reclassification", json({ batchId, seq, reclassified: rows.length, supersededPacks: invalidPacks.length, completedAt: timestamp }));
  db.prepare("COMMIT").run();
  console.log(JSON.stringify({ status: "reclassified", ...preview, batchId, seq, reclassified: rows.length, supersededPacks: invalidPacks.length, completedAt: timestamp }));
} catch (error) {
  try { db.prepare("ROLLBACK").run(); } catch { /* preserve original error */ }
  throw error;
} finally { db.close(); }
