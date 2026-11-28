import fs from "node:fs";
import path from "node:path";
import { randomUUID } from "node:crypto";
import { DatabaseSync } from "node:sqlite";

const apply = process.argv.includes("--apply");
const stateRoot = process.env.RESIDENT_STATE_ROOT ?? "<DATA_ROOT>";
const graphPath = path.join(stateRoot, "graph", "federated-graph.sqlite");
if (!fs.existsSync(graphPath)) throw new Error(`formal graph not found: ${graphPath}`);

const db = new DatabaseSync(graphPath, { readOnly: !apply });
const nodeRows = db.prepare("SELECT id, namespace FROM graph_nodes WHERE source LIKE '%openclaw-session:%'").all();
const edgeRows = db.prepare("SELECT id, namespace FROM graph_edges WHERE source LIKE '%openclaw-session:%'").all();
const evidenceRows = db.prepare("SELECT id, namespace FROM graph_evidence_records WHERE source LIKE '%openclaw-session:%'").all();
const evidenceRelationRows = db.prepare("SELECT id, namespace FROM graph_evidence_relations WHERE source LIKE '%openclaw-session:%'").all();
const nodeIds = new Set(nodeRows.map((row) => row.id));
const edgeIds = new Set(edgeRows.map((row) => row.id));
const affectedPacks = db.prepare("SELECT id, agent_id, state, source_node_ids FROM graph_context_packs WHERE state IN ('current','fallback')").all()
  .filter((row) => {
    try { return (JSON.parse(row.source_node_ids ?? "[]") ?? []).some((id) => nodeIds.has(id)); } catch { return false; }
  });

const summary = {
  graphPath,
  apply,
  nodes: nodeRows.length,
  edges: edgeRows.length,
  evidence: evidenceRows.length,
  evidenceRelations: evidenceRelationRows.length,
  affectedPacks: affectedPacks.map((row) => ({ id: row.id, agentId: row.agent_id, state: row.state })),
  effect: "Archive all formal records sourced from openclaw-session, preserve the rows and evidence for audit, remove their embeddings, and supersede Packs that referenced them.",
};

if (!apply) {
  process.stdout.write(`${JSON.stringify(summary)}\n`);
  db.close();
  process.exit(0);
}

const stamp = new Date().toISOString().replace(/[:.]/g, "-");
const backupPath = `${graphPath}.before-session-quarantine-${stamp}.sqlite`;
db.close();
fs.copyFileSync(graphPath, backupPath);
const writable = new DatabaseSync(graphPath);
try {
  writable.exec("BEGIN IMMEDIATE");
  const now = new Date().toISOString();
  const event = writable.prepare("INSERT INTO graph_events(event_id,occurred_at,actor,event_type,namespace,entity_kind,entity_id,payload) VALUES(?,?,?,?,?,?,?,?)")
    .run(`evt-session-quarantine-${randomUUID()}`, now, "production_safety", "session_records.quarantined", null, "batch", `session-quarantine-${stamp}`, JSON.stringify({
      reason: "All existing OpenClaw Agent sessions predate explicit production activation and are development/acceptance material.",
      nodes: [...nodeIds], edges: [...edgeIds], evidence: evidenceRows.map((row) => row.id), evidenceRelations: evidenceRelationRows.map((row) => row.id),
    }));
  const seq = Number(event.lastInsertRowid);
  const updateNodes = writable.prepare("UPDATE graph_nodes SET status='archived', updated_at=?, version=? WHERE id=? AND source LIKE '%openclaw-session:%'");
  for (const row of nodeRows) updateNodes.run(now, seq, row.id);
  const updateEdges = writable.prepare("UPDATE graph_edges SET status='archived', updated_at=?, version=? WHERE id=? AND source LIKE '%openclaw-session:%'");
  for (const row of edgeRows) updateEdges.run(now, seq, row.id);
  const updateEvidence = writable.prepare("UPDATE graph_evidence_records SET state='archived', formal_node_id=NULL, updated_at=?, version=? WHERE id=? AND source LIKE '%openclaw-session:%'");
  for (const row of evidenceRows) updateEvidence.run(now, seq, row.id);
  const updateEvidenceRelations = writable.prepare("UPDATE graph_evidence_relations SET state='archived', updated_at=?, version=? WHERE id=? AND source LIKE '%openclaw-session:%'");
  for (const row of evidenceRelationRows) updateEvidenceRelations.run(now, seq, row.id);
  const deleteEmbedding = writable.prepare("DELETE FROM graph_embeddings WHERE node_id=?");
  for (const id of nodeIds) deleteEmbedding.run(id);
  try {
    const deleteFts = writable.prepare("DELETE FROM graph_nodes_fts WHERE id=?");
    for (const id of nodeIds) deleteFts.run(id);
  } catch { /* FTS is optional on older graph copies. */ }
  const supersedePack = writable.prepare("UPDATE graph_context_packs SET state='superseded', expires_at=?, diff_summary=? WHERE id=? AND state IN ('current','fallback')");
  for (const pack of affectedPacks) supersedePack.run(now, "Superseded after pre-activation session records were quarantined.", pack.id);
  const namespaces = new Set([...nodeRows, ...edgeRows].map((row) => row.namespace));
  const setMeta = writable.prepare("INSERT INTO graph_meta(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value");
  for (const namespace of namespaces) setMeta.run(`namespace:${namespace}:version`, String(seq));
  writable.exec("COMMIT");
  process.stdout.write(`${JSON.stringify({ ...summary, status: "applied", backupPath, eventSeq: seq })}\n`);
} catch (error) {
  try { writable.exec("ROLLBACK"); } catch { /* preserve original error */ }
  throw error;
} finally { writable.close(); }
