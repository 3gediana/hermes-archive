import fs from "node:fs";
import path from "node:path";
import { DatabaseSync } from "node:sqlite";
import { discoverAgentProfiles } from "../dist/agent-profiles.js";
import { embeddingConfigFromMemorySearch } from "../dist/embedding.js";
import { FederatedGraphStore } from "../dist/graph.js";
import { runBackendAgent } from "./backend-runner-hermes.mjs";
import { toolsForAgent } from "../dist/index.js";
import { enabledFrontendAgents, readRuntime } from "./session-source.mjs";
import { residentRoot, runtimeConfigPath } from "./runtime-paths.mjs";

const options = new Map();
for (let index = 0; index < process.argv.length; index += 1) if (process.argv[index].startsWith("--")) options.set(process.argv[index].slice(2), process.argv[index + 1]);
const configPath = options.get("config") ?? process.env.INTEGRATION_RESIDENT_CONFIG ?? runtimeConfigPath;
const runtime = readRuntime(configPath);
const plugin = runtime.plugins?.entries?.["resident-profiles"]?.config ?? {};
const stateRoot = options.get("state-root") ?? process.env.STATE_ROOT ?? plugin.stateRoot ?? residentRoot;
const dryRun = options.has("dry-run");
const store = new FederatedGraphStore({ stateRoot, legacyStateRoots: plugin.legacyStateRoots ?? [], projectAccess: plugin.projectAccess, embedding: embeddingConfigFromMemorySearch(runtime.agents?.defaults?.memorySearch), agentProfiles: discoverAgentProfiles(runtime.agents?.list) });
const packetDir = path.join(stateRoot, "pack-compiler-packets");
fs.mkdirSync(packetDir, { recursive: true });
const results = [];

// Read-only handle for the current Pack row (node:sqlite; same DB the store
// writes). Needed to give the compiler the CURRENT Pack for targeted revision
// and to diff graph changes since the last compile.
function readCurrentPack(agentId) {
  const db = new DatabaseSync(path.join(stateRoot, "graph", "federated-graph.sqlite"), { readOnly: true });
  try {
    return db.prepare("SELECT * FROM graph_context_packs WHERE agent_id=? AND mode='default' AND scope_key='default' AND state='current' ORDER BY version DESC LIMIT 1").get(agentId) ?? null;
  } finally {
    db.close();
  }
}

// Backend weaver/validator assessment of the CURRENT Pack's entries
// (graph_review_pack -> graph_meta "pack_review:<agent>:<mode>:<scope>").
// Read here and injected so the compile is driven by the backend's
// discrimination of keep/update/remove, not a blind rewrite.
function readPackReview(agentId) {
  const db = new DatabaseSync(path.join(stateRoot, "graph", "federated-graph.sqlite"), { readOnly: true });
  try {
    const row = db.prepare("SELECT value FROM graph_meta WHERE key=?").get(`pack_review:${agentId}:default:default`);
    if (!row) return null;
    try { return JSON.parse(row.value); } catch { return null; }
  } finally {
    db.close();
  }
}

// Mark which compiled-source nodes are NEW or CHANGED relative to the current
// Pack: not previously cited = new; cited but updated after the Pack was
// published = changed. The compiler must see these markers so it revises the
// existing Pack instead of silently rewriting (or dropping) it.
function diffSourceAgainstPack(nodes, currentRow) {
  if (!currentRow) {
    return { added: nodes, changed: [], previousPack: null };
  }
  let previousIds;
  try { previousIds = new Set(JSON.parse(currentRow.source_node_ids ?? "[]")); } catch { previousIds = new Set(); }
  let previousCreated;
  try { previousCreated = Date.parse(currentRow.created_at ?? ""); } catch { previousCreated = NaN; }
  const added = [];
  const changed = [];
  for (const node of nodes) {
    const cited = previousIds.has(node.nodeId);
    const updated = !Number.isNaN(previousCreated) && Date.parse(node.updatedAt ?? "") > previousCreated;
    if (!cited) added.push(node);
    else if (updated) changed.push(node);
  }
  return { added, changed, previousPack: { packId: currentRow.id, version: currentRow.version, content: currentRow.content } };
}
try {
  for (const { id: agentId } of enabledFrontendAgents(runtime)) {
    try {
    const check = store.contextCheck(agentId);
    if (!check.fire) { results.push({ agentId, status: "skipped", currentPackId: check.currentPackId ?? null, auditReason: check.auditReason ?? "no_formal_change", triggerReasons: check.triggerReasons ?? [] }); continue; }
    const source = store.contextSource(agentId);
    const toolSurface = (toolsForAgent(agentId, {
      stateRoot,
      legacyStateRoots: plugin.legacyStateRoots ?? [],
      projectAccess: plugin.projectAccess,
      agentProfiles: discoverAgentProfiles(runtime.agents?.list),
      python: plugin.python ?? process.env.RESIDENT_PYTHON ??
        "<DATA_ROOT>",
    }) ?? []).map((tool) => ({ name: tool?.name, description: String(tool?.description ?? "").slice(0, 700) }));
    const packet = { schema: "pack-compiler-packet/v1", generatedAt: new Date().toISOString(), agentId, toolSurface, source: { kind: "formal-graph-context", ...check }, ...source };
    // Incremental compile: give the compiler the CURRENT Pack plus a marker of
    // what changed in the graph since it was published, so it REVISES the
    // existing Pack in place (keeping valid content, pruning stale/contradictory
    // material) instead of rewriting from scratch every night.
    const currentPackRow = readCurrentPack(agentId);
    const changes = diffSourceAgainstPack(source.compilationInput?.nodes ?? [], currentPackRow);
    const packReview = readPackReview(agentId);
    packet.currentPack = changes.previousPack;
    packet.sourceChanges = { added: changes.added.map((n) => ({ nodeId: n.nodeId, kind: n.kind, statement: n.statement, updatedAt: n.updatedAt })), changed: changes.changed.map((n) => ({ nodeId: n.nodeId, kind: n.kind, statement: n.statement, updatedAt: n.updatedAt })) };
    const packetPath = path.join(packetDir, `${Date.now()}-${agentId}.json`);
    fs.writeFileSync(packetPath, `${JSON.stringify(packet, null, 2)}\n`, "utf8");
    if (dryRun) { results.push({ agentId, status: "prepared", packetPath, currentPack: currentPackRow?.id ?? null, addedNodes: packet.sourceChanges.added.length, changedNodes: packet.sourceChanges.changed.length }); continue; }
    const previousPackId = check.currentPackId;
    const currentPackSection = currentPackRow
      ? `<current-pack pack-id="${currentPackRow.id}" version="${currentPackRow.version}">\n${currentPackRow.content}\n</current-pack>`
      : `<current-pack>（首次编译，无现有 Pack）</current-pack>`;
    const changesSection = [
      "<source-changes>",
      `# 新增节点（${packet.sourceChanges.added.length}）— 上版 Pack 未引用、本次须纳入`,
      ...packet.sourceChanges.added.slice(0, 200).map((n) => `- [new] ${n.kind} :: ${String(n.statement).slice(0, 300)}`),
      `# 变更节点（${packet.sourceChanges.changed.length}）— 上版 Pack 已引用但内容已更新，须核对修订`,
      ...packet.sourceChanges.changed.slice(0, 100).map((n) => `- [changed] ${n.kind} :: ${String(n.statement).slice(0, 300)}`),
      "</source-changes>",
    ].join("\n");
    const reviewSection = packReview?.entries?.length
      ? [
          "<pack-reviews>",
          "# 后台编织者对现有 Pack 条目的辨别意见（keep=保留 / update=更新 / remove=删除）",
          ...packReview.entries.map((e) => `- [${e.verdict}] ${e.ref} :: ${e.reason || ""}（置信度 ${Math.round((e.confidence ?? 0.7) * 100)}%）`),
          "这些意见是建议，不是命令：对照 <pack-source> 图源判断后采纳。remove 的条目若无图源支持则删除；update 的条目核对图源后更新；keep 的条目保留。",
          "</pack-reviews>",
        ].join("\n")
      : "";
    const message = [
      "You are Pack Compiler. Revise the EXISTING Context Pack for this enabled frontend Agent, using the supplied current formal graph source as the authoritative truth. You do not decide facts, rescan sessions, repair the graph or run external tools.",
      "Your job is TARGETED REVISION, not a rewrite and not an append-only grow: start from <current-pack> and adjust it in place against the <pack-source> graph view. Keep every item that is still supported and useful. Update items whose facts changed. DELETE items that are contradicted by the source, outdated, superseded, or no longer used by this Agent's role. The goal is a Pack that is accurate, current, and complete — never longer than it needs to be.",
      "Pay special attention to <source-changes>: the added nodes must be integrated into the right sections; the changed nodes must be reconciled against whatever the current Pack says (if the Pack already carries the newer fact, no change needed).",
      "First establish the Agent's role profile from its role contract (AGENTS.md) and the supplied tool surface: whom it serves, what it executes day to day, what it needs from context. Then judge the existing Pack's content against that profile and the graph source.",
      "For a social-role Agent the relationship world is the core deliverable: keep the complete reviewed contact directory and every group, person, entity, alias and relationship timeline — each person's identity, their relationship to the user, relationship state (active/historical/unresolved), confidence, and time span. Do not omit any reviewed relationship. Do not compress away people to save space.",
      "Collaboration specs are behavioural rules, not statements of preference. For every behavioural rule write: (1) the concrete trigger signals that must switch the Agent into that rule, (2) the immediate action it must take, (3) the stopping condition. Include the user's dissatisfaction signals extracted from the source material (rushing or urging, repeating the same correction, rhetorical questions like '我不是说了吗', shortened or abrupt replies, silence, pointing out the same issue twice) and the concrete corrective action the Agent must take the moment any signal appears. Order behavioural rules by priority: the most frequently violated and most costly rules first. Every rule must trace to source evidence with its date or confidence; never invent a rule.",
      "Write the Pack in Chinese. Structure it with clear sections. The 10000-token limit is an upper bound, not a compression target: keep the Pack as complete as the source material justifies, including the full relationship network where one exists.",
      "The Pack is role-specific, not a generic user profile. For docs/operator/social, the target Agent's own private namespace is mandatory primary evidence, shared:core is a bounded secondary layer, and private:agent is only a small cross-agent supplement. Do not publish a Pack dominated by private:agent self_model/world_knowledge/agent_spec. Preserve the target role's own domain records, tool knowledge, devices/documents/relationships, failures, projects, and role-specific constraints whenever they are in the supplied source. Main is the only frontend that may use a broad shared-user lens.",
      "For the target role, include the supplied role-private evidence before generic shared evidence: docs must retain document/project/tool knowledge and document-specific constraints; operator must retain devices, environment, tool guidance, failures, and operational boundaries; social must retain contact identities, contact interactions, entities, social events, archive/tool knowledge, and relationship ambiguity guards. If the role-private source is present but the draft does not use it, revise the draft before publishing.",
      // 2026-10-21: research 领域图谱编译段（以领域为中心，不是用户画像）。
      // research 的图谱是 research:domain（论文/方向/缺口/方法/概念+边）+
      // research:taste（品味/决策/纠正）——与四居民的以人为中心图谱互不污染。
      // 见 handoff/research-graph-design-20261021.md。
      "For a research-role Agent the DOMAIN KNOWLEDGE NETWORK is the core deliverable, NOT a user profile. Compile from research:domain and research:taste namespaces only — do NOT publish interests, world knowledge, social records, or private:agent self_model content. The Pack must answer three questions: (1) what does this research landscape look like — papers with their method/result/relations (walk the edges: cites/extends/contrasts/same-problem), directions with their gap maps; (2) where are the gaps — the negative space, what has been tried and failed; (3) what does this user consider worth pursuing — the taste layer (judged worth-doing or not, with reasons). Structure the Pack with sections: 研究方向全景 / 论文关系网络（按方向分组，带边关系）/ 缺口地图 / 品味与决策层 / 可用工具清单. Keep every paper node with its arxiv id and relations; do not compress away the edge structure — the relations ARE the knowledge. The 10000-token limit is an upper bound: prioritize the taste layer and the most recent/most-relevant papers over exhaustive coverage. STALENESS RULE (user directive 2026-10-21): every item you render must carry its date (YYYY-MM-DD, from the node updated_at); items older than 7 days must be suffixed with 「存疑·可能已被外部进展超越」 — the user works with other agents in parallel, so asserting stale state as current is worse than admitting uncertainty.",
      "Call context_compiler_publish exactly once with the complete revised Pack. This is a complete replacement of the stored Pack (the store keeps one current version), but the CONTENT must be the targeted revision described above — identical where nothing changed, updated where the source changed, removed where stale or contradictory. Do not pass sourceNodeIds or any graph/node IDs to context_compiler_publish; the host automatically binds the current approved source packet and rejects model-supplied IDs that are not in the authorized source set.",
      "Before publishing, if you identified entries that are stale, contradictory, or no longer used, ALSO record them via graph_review_pack (one call with the keep/update/remove list) so the backend's discrimination is persisted for the next compile.",
      currentPackSection,
      changesSection,
      reviewSection,
      `<pack-source>${fs.readFileSync(packetPath, "utf8")}</pack-source>`,
    ].join("\n\n");
    const outcome = await runBackendAgent({ stateRoot, agentId: "network_validator", profile: agentId, role: "pack-compiler", sessionKey: `agent:network_validator:pack-compiler:${agentId}:${Date.now()}`, message, timeoutSeconds: 1_200, thinking: "high" });
    const after = store.contextCheck(agentId);
    if (after.fire || !after.currentPackId || after.currentPackId === previousPackId) throw new Error(`Pack Compiler did not publish a current replacement Pack for ${agentId}`);
    results.push({ agentId, status: "compiled", packetPath, packId: after.currentPackId, runId: outcome.runId, auditReason: check.auditReason ?? "formal_source_change", triggerReasons: check.triggerReasons ?? [] });
    } catch (err) {
      // Publishing is a replacement, so a failed compiler call must never
      // remove the previous current Pack. Keep the failure visible and record
      // which version remains available for the next nightly retry.
      let retainedPackId = null;
      let retainedPackVersion = null;
      try {
        const retained = readCurrentPack(agentId);
        retainedPackId = retained?.id ?? null;
        retainedPackVersion = retained?.version ?? null;
      } catch { /* the original compiler error is the useful diagnostic */ }
      results.push({ agentId, status: "failed", retainedPackId, retainedPackVersion, error: String(err?.message || err).slice(0, 400) });
    }
  }
  const failedCount = results.filter((r) => r.status === "failed").length;
  process.stdout.write(`${JSON.stringify({ status: failedCount ? "partial" : "ok", role: "pack-compiler", results })}\n`);
} finally {
  store.close();
}
