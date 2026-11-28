import { createHash } from "node:crypto";
import * as fs from "node:fs";
import * as path from "node:path";

export type AgentProfileState = "active" | "deferred" | "background";

export type AgentProfile = {
  id: string;
  name: string;
  summary: string;
  tools: string[];
  domains: string[];
  state: AgentProfileState;
  roleContractPath?: string;
  roleContractFingerprint?: string;
  roleContractAvailable: boolean;
  fingerprint: string;
};

const ID = /^[A-Za-z0-9_.:-]{1,120}$/;
const BACKGROUND_IDS = new Set([
  "network_weaver",
  "network_validator",
  // Retired role IDs stay classified as background while historical runs and
  // audit records exist. They are no longer configured as runnable agents.
  "fact_curator",
  "relation_curator",
  "tool_curator",
  "graph_validator",
  "context_compiler",
  "graph_steward",
  "bridge_curator",
  "company_curator",
]);
// Android is a capability area of Operator, not an independently routable
// frontline role. Historical Android state remains on disk for audit only.
const RETIRED_FRONTEND_IDS = new Set(["android"]);
const DOMAIN_PREFIXES: Array<[string, string]> = [
  ["social_", "social"],
  ["operator_", "operator"],
  ["docs_", "docs"],
  ["android_", "operator"],
];
const DOMAIN_CUES: Array<[string, RegExp]> = [
  ["social", /\b(social|wechat|weixin|qq|telegram|contact|group|relationship)\b/i],
  ["operator", /\b(operator|device|computer|desktop|browser|webbridge|automation|android|phone|mobile|paired node)\b/i],
  ["docs", /\b(docs?|document|spec|project|file|spreadsheet|presentation)\b/i],
];

const DEFAULTS: Array<Omit<AgentProfile, "fingerprint">> = [
  {
    id: "main",
    name: "Main Orchestrator",
    summary: "Configured user-facing orchestrator that delegates bounded work to the resident specialists and owns final delivery.",
    tools: ["graph_admin_query", "graph_status", "graph_quality_metrics"],
    domains: ["coordination", "shared"],
    state: "active",
    roleContractAvailable: true,
  },
  {
    id: "social",
    name: "Social Resident",
    summary: "Configured social archive and relationship specialist.",
    tools: ["social_wechat", "social_qq", "social_telegram", "social_media"],
    domains: ["social"],
    state: "active",
    roleContractAvailable: true,
  },
  {
    id: "operator",
    name: "Operator Resident",
    summary: "Configured local device and computer-operation specialist.",
    tools: ["operator_computer", "operator_webbridge", "operator_android_node"],
    domains: ["operator"],
    state: "active",
    roleContractAvailable: true,
  },
  {
    id: "docs",
    name: "Documents Resident",
    summary: "Configured document and specification specialist.",
    tools: ["docs_read", "docs_fill_template", "docs_inspect_template"],
    domains: ["docs"],
    state: "active",
    roleContractAvailable: true,
  },
];

function clean(value: unknown, maximum: number): string {
  return typeof value === "string"
    ? value.replace(/[\u0000-\u001f\u007f]+/g, " ").replace(/\s+/g, " ").trim().slice(0, maximum)
    : "";
}

function toolsFrom(value: unknown): string[] {
  if (!value || typeof value !== "object" || Array.isArray(value)) return [];
  const tools = value as { allow?: unknown; alsoAllow?: unknown };
  const values = [...(Array.isArray(tools.allow) ? tools.allow : []), ...(Array.isArray(tools.alsoAllow) ? tools.alsoAllow : [])];
  return [...new Set(values.filter((tool): tool is string => typeof tool === "string" && /^[A-Za-z0-9_.:-]{1,120}$/.test(tool)))].sort();
}

function domainsFrom(tools: string[], roleMetadata: string): string[] {
  const domains = new Set<string>();
  for (const tool of tools) {
    for (const [prefix, domain] of DOMAIN_PREFIXES) {
      if (tool.startsWith(prefix)) domains.add(domain);
    }
  }
  // Configuration metadata can make a useful baseline more specific, but it
  // never grants a tool, shared namespace, or write permission.
  for (const [domain, cue] of DOMAIN_CUES) {
    if (cue.test(roleMetadata)) domains.add(domain);
  }
  return [...domains].sort();
}

function roleContract(workspace: string): Pick<AgentProfile, "roleContractPath" | "roleContractFingerprint" | "roleContractAvailable"> {
  if (!workspace) return { roleContractAvailable: false };
  for (const filename of ["AGENTS.md", "AGENT.md", "Agent.md", "agent.md"]) {
    const candidate = path.join(workspace, filename);
    try {
      if (!fs.statSync(candidate).isFile()) continue;
      return {
        roleContractPath: candidate,
        roleContractFingerprint: createHash("sha256").update(fs.readFileSync(candidate)).digest("hex"),
        roleContractAvailable: true,
      };
    } catch { /* an unavailable contract leaves the profile deferred */ }
  }
  return { roleContractAvailable: false };
}

function stateFor(id: string, summary: string, hasRoleContract: boolean): AgentProfileState {
  const normalized = `${id} ${summary}`.toLowerCase();
  // Main is a frontline coordinator, not a background maintenance role. It
  // deliberately has no private:main namespace, but it still needs the shared
  // user/spec Pack and the same profile-driven prompt lifecycle as residents.
  if (id === "main") return hasRoleContract ? "active" : "deferred";
  if (RETIRED_FRONTEND_IDS.has(id)) return "deferred";
  if (BACKGROUND_IDS.has(id) || /\b(background|curator|validator|compiler|steward|eval|test)\b/.test(normalized)) return "background";
  if (/\b(reserved|unbound|disabled|not connected)\b/.test(normalized)) return "deferred";
  return hasRoleContract ? "active" : "deferred";
}

function fingerprint(profile: Omit<AgentProfile, "fingerprint">): string {
  return createHash("sha256").update(JSON.stringify(profile)).digest("hex");
}

function complete(profile: Omit<AgentProfile, "fingerprint">): AgentProfile {
  return { ...profile, fingerprint: fingerprint(profile) };
}

export function discoverAgentProfiles(value: unknown): AgentProfile[] {
  const list = Array.isArray(value)
    ? value
    : value && typeof value === "object" && Array.isArray((value as { list?: unknown }).list)
      ? (value as { list: unknown[] }).list
      : [];
  const profiles: AgentProfile[] = [];
  const seen = new Set<string>();
  for (const candidate of list) {
    if (!candidate || typeof candidate !== "object" || Array.isArray(candidate)) continue;
    const agent = candidate as { id?: unknown; name?: unknown; description?: unknown; workspace?: unknown; tools?: unknown };
    const id = clean(agent.id, 120);
    if (!ID.test(id) || seen.has(id)) continue;
    seen.add(id);
    const summary = clean(agent.description, 600);
    const tools = toolsFrom(agent.tools);
    const contract = roleContract(clean(agent.workspace, 1_000));
    profiles.push(complete({
      id,
      name: clean(agent.name, 160) || id,
      summary: summary || "No stable role summary is configured.",
      tools,
      domains: domainsFrom(tools, `${id} ${clean(agent.name, 160)} ${summary}`),
      state: stateFor(id, summary, contract.roleContractAvailable),
      ...contract,
    }));
  }
  if (!profiles.length) return DEFAULTS.map(complete);
  return profiles.sort((left, right) => left.id.localeCompare(right.id));
}

export function activeAgentProfiles(profiles: AgentProfile[] | undefined): AgentProfile[] {
  return (profiles ?? DEFAULTS.map(complete)).filter((profile) => profile.state === "active");
}

export function profileForAgent(profiles: AgentProfile[] | undefined, agentId: string): AgentProfile | undefined {
  return activeAgentProfiles(profiles).find((profile) => profile.id === agentId);
}

export function profilePackContent(profile: AgentProfile): string {
  return [
    `<agent-context-pack agent="${profile.id}" source="empty-graph-baseline" trust="system">`,
    "No reviewed graph context is currently active for this Agent.",
    "The stable role, permitted tools, and operating rules are defined by the Agent's AGENTS.md and runtime policy, not by this Pack.",
    `Visible graph entry points: private:${profile.id} and shared:core when authorized by the current task.`,
    "Use graph_query only when a concrete object, relationship, conflict, or historical evidence is needed.",
    "</agent-context-pack>",
  ].join("\n");
}
