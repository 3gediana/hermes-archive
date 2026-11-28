import crypto from "node:crypto";
import fs from "node:fs";
import path from "node:path";
import { discoverAgentProfiles } from "../dist/agent-profiles.js";
import { embeddingConfigFromMemorySearch } from "../dist/embedding.js";
import { FederatedGraphStore } from "../dist/graph.js";

const stateRoot = "<DATA_ROOT>";
const backfillRoot = "<DATA_ROOT>";
const outputPath = path.join(backfillRoot, "agent-raw-evidence-import.json");
const sources = [
  { file: path.join(backfillRoot, "opencode-high-value", "high-value-episodes.jsonl"), source: "opencode-high-value" },
  { file: path.join(backfillRoot, "opencode-kimi", "evidence.jsonl"), source: "opencode-kimi" },
  { file: path.join(backfillRoot, "hermes-openclaw-devin", "evidence.jsonl"), source: "hermes-openclaw-devin" },
];

const runtime = JSON.parse(fs.readFileSync(process.env.INTEGRATION_RESIDENT_CONFIG || "<DATA_ROOT>", "utf8").replace(/^\uFEFF/, ""));
const digest = (value) => crypto.createHash("sha256").update(value).digest("hex").slice(0, 24);
const clean = (value, maximum = 800) => String(value ?? "").replace(/[\u0000-\u001f\u007f]+/g, " ").replace(/\s+/g, " ").trim().slice(0, maximum);
const numericConfidence = (value) => {
  if (typeof value === "number" && Number.isFinite(value)) return Math.max(0, Math.min(1, value));
  if (String(value).toLowerCase() === "high") return 0.75;
  if (String(value).toLowerCase() === "medium") return 0.55;
  return 0.45;
};
const kindFor = (type) => {
  const value = clean(type, 120).toLowerCase();
  if (/goal|objective/.test(value)) return "goal";
  if (/praise|positive|anger|emotion|background/.test(value)) return "profile_candidate";
  if (/project/.test(value)) return "project_fact";
  if (/preference|correction|requirement|constraint|workflow|tool|spec|feedback|permission|role/.test(value)) return "spec";
  return "user_fact";
};
const direct = (value) => value !== "inferred";

function readJsonl(file) {
  return fs.readFileSync(file, "utf8").split(/\r?\n/).filter(Boolean).map((line) => JSON.parse(line));
}

const candidates = [];
for (const input of sources) {
  for (const entry of readJsonl(input.file)) {
    const statement = clean(entry.statement ?? entry.candidate, 4000);
    if (!statement) continue;
    const platform = clean(entry.platform ?? input.source, 100);
    const sessionId = clean(entry.session_id ?? "unknown-session", 160);
    const ordinal = clean(entry.message_ordinal ?? entry.ordinal ?? entry.time_or_message_ordinal ?? "unknown", 240);
    const sourceFile = clean(entry.source_file ?? entry.source_path ?? input.file, 400);
    const timestamp = clean(entry.timestamp ?? "", 80);
    const evidenceType = clean(entry.evidence_type ?? "direct_raw_agent_fact", 120);
    candidates.push({
      recordId: `agent-raw:${input.source}:${digest(`${platform}|${sessionId}|${ordinal}|${statement}`)}`,
      namespace: "shared:core",
      kind: kindFor(evidenceType),
      statement,
      assertion: direct(entry.assertion) ? "user_asserted" : "inferred",
      source: {
        ref: `raw-agent:${platform}:${sessionId}#${ordinal}`,
        summary: `Direct user-authored evidence from the ${platform} raw Agent-history backfill.`,
        locator: clean(`${sourceFile}; session=${sessionId}; message=${ordinal}`, 500),
        recordedAt: /^\d{4}-\d{2}-\d{2}T/.test(timestamp) ? timestamp : undefined,
      },
      scope: clean(entry.scope, 500),
      conditions: clean(entry.conditions ?? "Historical evidence is scoped to the recorded task or context.", 800),
      exceptions: clean(entry.exceptions ?? entry.uncertainty ?? "Reconcile against newer explicit user statements before using this as an active rule.", 800),
      confidence: numericConfidence(entry.confidence),
      risk: "medium",
      tags: ["raw_agent_backfill", input.source, platform.toLowerCase(), evidenceType].map((tag) => clean(tag, 80)).filter(Boolean),
    });
  }
}

fs.writeFileSync(outputPath, `${JSON.stringify({
  schema: "agent-raw-evidence-import/v1",
  createdAt: new Date().toISOString(),
  sources: sources.map((source) => source.file),
  candidateCount: candidates.length,
}, null, 2)}\n`, "utf8");

const store = new FederatedGraphStore({
  stateRoot,
  legacyStateRoots: runtime.plugins?.entries?.["resident-profiles"]?.config?.legacyStateRoots ?? [],
  projectAccess: runtime.plugins?.entries?.["resident-profiles"]?.config?.projectAccess,
  embedding: embeddingConfigFromMemorySearch(runtime.agents?.defaults?.memorySearch),
  agentProfiles: discoverAgentProfiles(runtime.agents?.list),
  initializePacks: false,
});
try {
  const result = store.importRawReviewCandidates(outputPath, candidates, { dryRun: false });
  process.stdout.write(`${JSON.stringify({ source: outputPath, candidateCount: candidates.length, result }, null, 2)}\n`);
} finally {
  store.close();
}
