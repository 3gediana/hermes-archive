import fs from "node:fs";
import path from "node:path";
import { discoverAgentProfiles } from "../dist/agent-profiles.js";
import { embeddingConfigFromMemorySearch } from "../dist/embedding.js";
import { FederatedGraphStore } from "../dist/graph.js";
import { residentRoot, runtimeConfigPath } from "./runtime-paths.mjs";

const options = new Map();
for (let index = 0; index < process.argv.length; index += 1) {
  const key = process.argv[index];
  if (key.startsWith("--")) options.set(key.slice(2), process.argv[index + 1]);
}

const configPath = options.get("config") ?? process.env.INTEGRATION_RESIDENT_CONFIG ?? runtimeConfigPath;
const runtime = JSON.parse(fs.readFileSync(configPath, "utf8").replace(/^\uFEFF/, ""));
const plugin = runtime.plugins?.entries?.["resident-profiles"]?.config ?? {};
const stateRoot = plugin.stateRoot ?? residentRoot;
const output = options.get("output") ?? path.join(stateRoot, "reports", "context-pack-audit.md");
const profiles = discoverAgentProfiles(runtime.agents?.list);
const store = new FederatedGraphStore({
  stateRoot,
  legacyStateRoots: plugin.legacyStateRoots ?? [],
  projectAccess: plugin.projectAccess,
  embedding: embeddingConfigFromMemorySearch(runtime.agents?.defaults?.memorySearch),
  agentProfiles: profiles,
  initializePacks: false,
});

function line(value = "") { lines.push(value); }
function safeText(value) { return String(value ?? "").replace(/```/g, "``\\`"); }

const lines = [];
line("# Agent Context Pack Audit");
line();
line(`Generated: ${new Date().toISOString()}`);
line(`Graph sequence: ${store.currentSeq()}`);
line("This report is local and read-only. It contains Pack text plus compact reviewed graph sources; it never exports raw chat transcripts.");

for (const profile of profiles) {
  line();
  line(`## ${profile.id}`);
  line();
  line(`- Profile state: ${profile.state}`);
  line(`- Domains: ${profile.domains.join(", ") || "none declared"}`);
  line(`- AGENTS.md: ${profile.roleContractPath ?? "missing"}`);
  line(`- Role contract fingerprint: ${profile.roleContractFingerprint ?? "missing"}`);
  if (profile.state !== "active") continue;
  const pack = store.inspectContextPack(profile.id);
  line(`- Pack: ${pack.packId ?? "absent"}, version ${pack.version ?? "-"}, state ${pack.state}`);
  line(`- Capacity: ${pack.tokenEstimate ?? 0} estimated tokens; expires ${pack.expiresAt ?? "-"}`);
  line(`- Graph version vector: \`${JSON.stringify(pack.graphVersionVector ?? {})}\``);
  line(`- Change summary: ${pack.diffSummary || "initial baseline"}`);
  line();
  line("### Actual Injected Prompt");
  line();
  line("```text");
  line(safeText(pack.content || "<no persisted Pack>"));
  line("```");
  line();
  line("### Reviewed Graph Sources");
  line();
  if (!pack.sourceNodes?.length) {
    line("No reviewed source nodes are in this baseline Pack yet.");
  } else {
    for (const node of pack.sourceNodes) {
      line(`- \`${node.id}\` | ${node.kind} | ${node.status} | confidence ${node.confidence}: ${safeText(node.statement)}`);
      if (node.scope || node.conditions || node.exceptions) line(`  Scope: ${safeText(node.scope || "-")}; conditions: ${safeText(node.conditions || "-")}; exceptions: ${safeText(node.exceptions || "-")}`);
    }
  }
}

try {
  fs.mkdirSync(path.dirname(output), { recursive: true });
  fs.writeFileSync(output, `${lines.join("\n")}\n`, "utf8");
  process.stdout.write(`${JSON.stringify({ status: "written", output, activeAgents: profiles.filter((profile) => profile.state === "active").map((profile) => profile.id) })}\n`);
} finally {
  store.close();
}
