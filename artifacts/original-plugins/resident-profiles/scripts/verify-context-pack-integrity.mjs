import { DatabaseSync } from "node:sqlite";

// Deterministic quality gate for Pack publication and scheduled health checks.
// It does not judge prose or call a model; it rejects only source-integrity
// violations that must never reach a frontend prompt.
const dbPath = process.env.RESIDENT_GRAPH_DB ?? "<DATA_ROOT>";
const db = new DatabaseSync(dbPath, { readOnly: true });
const agents = ["social", "operator", "docs"];
const forbiddenKinds = new Set(["outcome", "pattern", "hypothesis", "validation_gate", "parameter_candidate"]);
const historicalOrigins = new Set(["historical_network", "raw_review", "direct_raw_qq", "curator"]);

function parse(value, fallback) {
  try { return value ? JSON.parse(value) : fallback; } catch { return fallback; }
}
function sourceHasHistoricalOrigin(row) {
  return parse(row.source, {}).origin === "historical_network";
}
function isFormalHistoricalKnowledge(row) {
  const source = parse(row.source, {});
  const tags = parse(row.tags, []);
  return ['verified', 'active'].includes(row.status)
    && tags.includes("historical_knowledge_formalized")
    && historicalOrigins.has(source.origin)
    && Boolean(source.timeRange)
    && source.historicalKnowledge?.currentState === false;
}

try {
  const reports = [];
  for (const agentId of agents) {
    const pack = db.prepare("SELECT * FROM graph_context_packs WHERE agent_id=? AND mode='default' AND scope_key='default' AND state='current' ORDER BY version DESC LIMIT 1").get(agentId);
    const errors = [];
    const warnings = [];
    if (!pack) {
      errors.push("no current default Pack");
      reports.push({ agentId, errors, warnings });
      continue;
    }
    const sourceIds = parse(pack.source_node_ids, []);
    if (!sourceIds.length) errors.push("current Pack has no audited source nodes");
    const rows = sourceIds.length
      ? db.prepare(`SELECT id,kind,status,source,tags FROM graph_nodes WHERE id IN (${sourceIds.map(() => "?").join(",")})`).all(...sourceIds)
      : [];
    if (rows.length !== sourceIds.length) errors.push("one or more source node IDs no longer exist");
    const byKind = {};
    for (const row of rows) {
      byKind[row.kind] = (byKind[row.kind] ?? 0) + 1;
      const tags = parse(row.tags, []);
      if (!['verified', 'active'].includes(row.status)) errors.push(`ineligible source state: ${row.id}:${row.status}`);
      if (tags.includes('historical_knowledge_formalized') && !isFormalHistoricalKnowledge(row))
        errors.push(`historical Pack source lacks verified historical provenance: ${row.id}`);
      if (tags.includes('historical_formalized') || tags.includes('legacy_formalization_reclassified'))
        errors.push(`legacy bulk-formalization source leaked into Pack: ${row.id}`);
      if (forbiddenKinds.has(row.kind)) errors.push(`non-Pack knowledge kind leaked into Pack: ${row.id}:${row.kind}`);
      if (sourceHasHistoricalOrigin(row) && !parse(row.source, {}).timeRange)
        errors.push(`historical source has no time range: ${row.id}`);
    }
    if (/\b(?:wxid_[A-Za-z0-9]+|graph:(?:node|edge)-[A-Za-z0-9-]+)\b/i.test(pack.content))
      errors.push("Pack content leaks raw source identifiers");
    if (Number(pack.token_estimate) > 40_000) errors.push("Pack exceeds 40K token hard cap");
    if (agentId === "social") {
      if (!byKind.contact_interaction) warnings.push("no verified contact-interaction source; Social relationship view is thin");
      if (!byKind.entity && !byKind.social_event) warnings.push("no verified entity or social-event source; Social identity view is thin");
    }
    if (agentId === "operator" && !byKind.device && !byKind.entity && !byKind.spec)
      warnings.push("no verified device, environment, or boundary source; Operator environment view is thin");
    if (agentId === "docs" && !byKind.document && !byKind.spec && !byKind.tool_knowledge)
      warnings.push("no verified document/spec/tool knowledge source; Docs view is thin");
    reports.push({ agentId, packId: pack.id, version: Number(pack.version), tokenEstimate: Number(pack.token_estimate), sourceCount: sourceIds.length, byKind, errors, warnings });
  }
  const errorCount = reports.reduce((total, report) => total + report.errors.length, 0);
  console.log(JSON.stringify({ status: errorCount ? "failed" : "ok", dbPath, reports }, null, 2));
  process.exitCode = errorCount ? 1 : 0;
} finally {
  db.close();
}
