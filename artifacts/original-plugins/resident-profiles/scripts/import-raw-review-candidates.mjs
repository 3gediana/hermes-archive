import crypto from "node:crypto";
import fs from "node:fs";
import path from "node:path";
import { discoverAgentProfiles } from "../dist/agent-profiles.js";
import { embeddingConfigFromMemorySearch } from "../dist/embedding.js";
import { FederatedGraphStore, GRAPH_NODE_KINDS } from "../dist/graph.js";

const args = process.argv.slice(2);
const reviews = [];
const ledgers = [];
const supersedeReviews = [];
const includedAgentSources = new Set();
const valueFor = (name) => {
  const index = args.indexOf(name);
  return index >= 0 ? args[index + 1] : undefined;
};
for (let index = 0; index < args.length; index += 1)
  if (args[index] === "--review" && args[index + 1]) reviews.push(args[index + 1]);
for (let index = 0; index < args.length; index += 1)
  if (args[index] === "--ledger" && args[index + 1]) ledgers.push(args[index + 1]);
for (let index = 0; index < args.length; index += 1)
  if (args[index] === "--supersede-review" && args[index + 1]) supersedeReviews.push(args[index + 1]);
for (let index = 0; index < args.length; index += 1)
  if (args[index] === "--include-agent-source" && args[index + 1]) includedAgentSources.add(args[index + 1]);
if (!reviews.length && !ledgers.length) throw new Error("at least one --review or --ledger file is required");
if (supersedeReviews.length && reviews.length !== 1)
  throw new Error("--supersede-review requires exactly one replacement --review file per invocation");

const runtimePath = process.env.INTEGRATION_RESIDENT_CONFIG ?? "<DATA_ROOT>";
const runtime = JSON.parse(fs.readFileSync(runtimePath, "utf8"));
const plugin = runtime.plugins?.entries?.["resident-profiles"]?.config ?? {};
const stateRoot = valueFor("--state-root") ?? plugin.stateRoot ?? "<DATA_ROOT>";
const apply = args.includes("--apply");
const nodeKinds = new Set(GRAPH_NODE_KINDS);
const digest = (value) => crypto.createHash("sha256").update(value).digest("hex").slice(0, 20);
const clean = (value, maximum = 800) => typeof value === "string" ? value.replace(/[\u0000-\u001f\u007f]+/g, " ").replace(/\s+/g, " ").trim().slice(0, maximum) : "";
const confidence = (value) => {
  if (typeof value === "number" && Number.isFinite(value)) return Math.max(0, Math.min(1, value));
  const label = clean(value, 40).toLowerCase();
  if (["high", "strong", "高"].includes(label)) return 0.65;
  if (["medium", "moderate", "中"].includes(label)) return 0.5;
  if (["low", "weak", "低"].includes(label)) return 0.35;
  return 0.45;
};
const candidateKind = (value) => {
  const type = clean(value, 120).toLowerCase();
  if (nodeKinds.has(type) && !["bridge_record", "company_pattern"].includes(type)) return type;
  if (/goal|objective|target/.test(type)) return "goal";
  if (/project/.test(type)) return "project_fact";
  if (/preference|feedback|collaboration|authorization|boundary|workflow|tool|norm/.test(type)) return "spec";
  if (/profile|pattern|style/.test(type)) return "profile_candidate";
  if (/^(?:observation|direct_fact)$/.test(type)) return "social_event";
  if (/relation|relationship|event/.test(type)) return "social_event";
  if (/entity|identity|person|contact|group/.test(type)) return "entity";
  if (/ability|capability|learning/.test(type)) return "self_model";
  return "user_fact";
};
const namespaceFor = (value, fallback) => {
  const selected = clean(value, 120).toLowerCase();
  return ["social", "operator", "docs"].includes(selected) ? `private:${selected}` : fallback;
};
const assertionFor = (value, direct = false) => /^(?:user_asserted|explicit_user|direct)$/i.test(clean(value, 80)) || direct ? "user_asserted" : "observed";
const isoFrom = (range) => typeof range === "string" ? range : range?.start ?? range?.from ?? range?.observedAt ?? range?.time;
const historicalCondition = (value) => clean(value, 800) || "Historical raw-chat evidence only; it does not establish current state, authorization, or a production action.";
const historicalException = (value) => clean(value, 800) || "Revalidate when scope, project, tools, or time context differ.";

function agentCandidate(review, file, entry, index) {
  const schema = String(review.schema ?? "");
  const evidence = entry.evidence ?? {};
  const reference = Array.isArray(entry.sourceReferences) ? entry.sourceReferences[0] ?? {} : {};
  const sourceFiles = Array.isArray(entry.sourceReferences)
    ? [...new Set(entry.sourceReferences.filter((item) => item && typeof item === "object").map((item) => clean(item.file, 120)).filter(Boolean))]
    : [];
  const source = clean(
    evidence.source
      ?? entry.source
      ?? review.source
      ?? review.partition?.source
      ?? sourceFiles.map((item) => item.replace(/\.jsonl$/i, "")).join("+"),
    120,
  ).replace(/^codex-full$/i, "codex") || "agent";
  const sessionId = clean(
    evidence.sessionId
      ?? evidence.sourceSessionId
      ?? entry.sessionId
      ?? entry.sourceSessionId
      ?? reference.sessionId
      ?? reference.sourceSessionId
      ?? "unknown-session",
    160,
  );
  const userIndexes = [
    ...(Array.isArray(evidence.userMessageOrdinals) ? evidence.userMessageOrdinals : []),
    evidence.userMessageOrdinal,
    evidence.userMessageIndex,
    entry.userMessageIndex,
    ...(Array.isArray(reference.userMessageIndices) ? reference.userMessageIndices : []),
  ].filter((value, position, values) => value !== undefined && value !== null && values.indexOf(value) === position);
  const recordIndexes = [
    ...(Array.isArray(evidence.recordIndices) ? evidence.recordIndices : []),
    evidence.recordIndex,
    entry.recordIndex,
  ].filter((value, position, values) => value !== undefined && value !== null && values.indexOf(value) === position);
  const userIndex = userIndexes.length ? userIndexes.join(",") : "unknown";
  const locator = clean(`source=${source}; session=${sessionId}; user_message=${userIndex}; record=${recordIndexes.join(",") || "unknown"}; review=${path.basename(file)}; candidate=${index + 1}`, 500);
  const statement = clean(entry.statement ?? entry.claim, 4_000);
  return {
    recordId: `candidate:${index + 1}:${digest(statement)}`,
    namespace: namespaceFor(entry.namespace, "private:operator"),
    kind: candidateKind(entry.candidateType ?? entry.category),
    statement,
    assertion: assertionFor(entry.assertion ?? entry.claimMode, entry.directlyStated === true),
    source: {
      ref: `raw-agent:${source}:${sessionId}#user:${userIndex}`,
      summary: `Historical raw Agent review candidate from ${source}; not yet validated.`,
      locator,
      recordedAt: isoFrom(evidence.timeRange ?? evidence.time ?? entry.timeRange ?? entry.time ?? reference.timeRange ?? reference.time),
    },
    scope: clean(entry.scope ?? entry.scopeAndExceptions, 500),
    conditions: historicalCondition(entry.conditions),
    exceptions: historicalException(entry.exceptions ?? entry.counterevidence ?? entry.counterEvidence ?? entry.counterevidenceOrReviewCondition),
    confidence: confidence(entry.confidence),
    risk: "medium",
    tags: ["raw_agent_review", schema, clean(entry.candidateType ?? entry.category, 80)].filter(Boolean),
  };
}

function socialCandidates(review, file) {
  const schema = String(review.schema ?? "");
  const result = [];
  for (const session of review.sessions ?? []) {
    const sessionId = clean(session.sourceId ?? session.entityRef ?? session.sourceSessionId, 160) || "unknown-session";
    const items = Array.isArray(session.candidateEvidence) ? session.candidateEvidence : [];
    for (let index = 0; index < items.length; index += 1) {
      const entry = items[index];
      const firstRef = Array.isArray(entry.sourceRefs) ? entry.sourceRefs[0] ?? {} : {};
      const statement = clean(entry.claim ?? entry.statement, 4_000);
      result.push({
        recordId: `session:${sessionId}:candidate:${index + 1}:${digest(statement)}`,
        namespace: "private:social",
        kind: candidateKind(entry.kind),
        statement,
        assertion: assertionFor(entry.assertion),
        source: {
          ref: `raw-social:${sessionId}#${clean(firstRef.messageId ?? firstRef.sourceRef ?? "evidence", 240)}`,
          summary: "Historical private-chat review candidate; not yet validated.",
          locator: clean(`session=${sessionId}; review=${path.basename(file)}; candidate=${index + 1}`, 500),
          recordedAt: isoFrom(entry.timeRange) ?? session.firstTimestamp,
        },
        scope: clean(entry.scope, 500),
        conditions: historicalCondition(),
        exceptions: historicalException(entry.counterevidenceOrReviewCondition),
        confidence: confidence(entry.confidence),
        risk: "high",
        tags: ["raw_social_review", schema, clean(entry.kind, 80)].filter(Boolean),
      });
    }
  }
  return result;
}

function qqCandidateEvidence(review, file) {
  const result = [];
  for (const session of review.candidateEvidence ?? []) {
    const sessionId = clean(session.sourceSessionId, 160) || "unknown-session";
    for (let index = 0; index < (session.claims ?? []).length; index += 1) {
      const claim = session.claims[index];
      const refs = Array.isArray(claim.sourceRefs) ? claim.sourceRefs : [];
      const messageIds = refs.map((ref) => clean(ref?.msg_id, 120)).filter(Boolean);
      const statement = clean(claim.claim, 4_000);
      const assertion = /inference|hypothesis/i.test(clean(claim.assertion, 120)) ? "inferred" : "observed";
      result.push({
        recordId: `qq:${sessionId}:candidate:${index + 1}:${digest(statement)}`,
        namespace: "private:social",
        kind: candidateKind(claim.kind),
        statement,
        assertion,
        source: {
          ref: `raw-social:qq:${sessionId}#msg:${messageIds.join(",") || "evidence"}`,
          summary: "Historical private QQ review candidate; not yet validated.",
          locator: clean(`session=${sessionId}; messages=${messageIds.join(",") || "unknown"}; review=${path.basename(file)}; candidate=${index + 1}`, 500),
          recordedAt: isoFrom(claim.timeRange),
        },
        scope: clean(claim.scope, 500),
        conditions: historicalCondition(),
        exceptions: historicalException(claim.counterevidenceOrReviewCondition),
        confidence: confidence(claim.confidence),
        risk: "high",
        tags: ["raw_social_review", "qq_private_candidate_evidence", clean(claim.kind, 80)].filter(Boolean),
      });
    }
  }
  return result;
}

function normalizeReview(file) {
  const review = JSON.parse(fs.readFileSync(file, "utf8").replace(/^\uFEFF/, ""));
  const schema = String(review.schema ?? "");
  if (schema.startsWith("raw-agent-")) {
    const entries = (review.candidates ?? []).filter((entry) => {
      if (!includedAgentSources.size || !Array.isArray(entry.sourceReferences)) return true;
      const sources = entry.sourceReferences.filter((item) => item && typeof item === "object").map((item) => clean(item.file, 120));
      return sources.some((source) => includedAgentSources.has(source));
    });
    return { schema, candidates: entries.map((entry, index) => agentCandidate(review, file, entry, index)) };
  }
  if (/^(?:wechat|qq|telegram)-.*-review\/v\d+$/.test(schema))
    return { schema, candidates: socialCandidates(review, file) };
  if (Array.isArray(review.candidateEvidence))
    return { schema: schema || "qq-private-candidate-evidence/v1", candidates: qqCandidateEvidence(review, file) };
  throw new Error(`unsupported raw review schema: ${schema || "missing"}`);
}

function ledgerCandidates(file) {
  const entries = fs.readFileSync(file, "utf8").split(/\r?\n/).filter(Boolean).map((line) => JSON.parse(line));
  const candidates = [];
  for (const entry of entries) {
    if (!["candidate", "open"].includes(entry.status) || !Array.isArray(entry.targetNamespaces)) continue;
    for (const target of entry.targetNamespaces) {
      const namespace = clean(target, 120);
      if (!namespace.startsWith("private:")) continue;
      const statement = clean(entry.statement, 4000);
      candidates.push({
        recordId: `ledger:${clean(entry.id, 160)}:${namespace}`,
        namespace,
        kind: candidateKind(entry.kind),
        statement,
        assertion: assertionFor(entry.assertion, /^user_confirmed/.test(clean(entry.assertion, 80))),
        source: {
          ref: `raw-social-user-confirmation:${clean(entry.id, 160)}`,
          summary: "Direct user confirmation captured during raw social-history reconciliation.",
          locator: clean((entry.sourceRefs ?? []).join(", "), 500),
          recordedAt: isoFrom(entry.timeRange) ?? entry.recordedAt,
        },
        scope: clean(entry.scope, 500),
        conditions: historicalCondition(),
        exceptions: historicalException(),
        confidence: confidence(entry.confidence),
        risk: clean(entry.risk, 40) || "high",
        tags: ["raw_social_user_confirmation", clean(entry.kind, 80)].filter(Boolean),
      });
    }
  }
  return { schema: "raw-social-user-confirmations/v1", candidates };
}

const store = new FederatedGraphStore({
  stateRoot,
  legacyStateRoots: plugin.legacyStateRoots ?? [],
  projectAccess: plugin.projectAccess,
  embedding: embeddingConfigFromMemorySearch(runtime.agents?.defaults?.memorySearch),
  agentProfiles: discoverAgentProfiles(runtime.agents?.list),
  initializePacks: false,
});
try {
  const results = reviews.map((reviewPath) => {
    const file = path.resolve(reviewPath);
    const normalized = normalizeReview(file);
    const result = { review: file, schema: normalized.schema, ...store.importRawReviewCandidates(file, normalized.candidates, { dryRun: !apply }) };
    if (apply && !result.failures.length && supersedeReviews.length)
      result.replacedSources = supersedeReviews.map((sourceFile) => store.supersedeRawReviewSource(sourceFile, file));
    return result;
  });
  for (const ledgerPath of ledgers) {
    const file = path.resolve(ledgerPath);
    const normalized = ledgerCandidates(file);
    results.push({ ledger: file, schema: normalized.schema, ...store.importRawReviewCandidates(file, normalized.candidates, { dryRun: !apply }) });
  }
  process.stdout.write(`${JSON.stringify({ status: apply ? "imported_candidates" : "dry_run", stateRoot, results }, null, 2)}\n`);
} finally {
  store.close();
}
