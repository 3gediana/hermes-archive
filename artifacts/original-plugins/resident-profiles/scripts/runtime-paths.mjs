import path from "node:path";

// One resolver for the migrated resident network.  Environment variables are
// intentionally first so isolated acceptance runs can point at a throwaway
// root without changing production configuration.
function dataRootFromHome(home) {
  const normalized = String(home || "").trim().replace(/[\\/]+$/, "");
  if (!normalized) return "";
  const parts = normalized.split(/[\\/]+/);
  if (parts.length >= 2 && parts[parts.length - 2].toLowerCase() === "profiles") {
    return parts.slice(0, -2).join("/") || path.parse(normalized).root;
  }
  return normalized;
}

export const dataRoot = path.resolve(
  dataRootFromHome(process.env.INTEGRATION_HOME || process.env.HERMES_HOME || "<DATA_ROOT>"),
);
export const residentRoot = path.resolve(
  process.env.INTEGRATION_RESIDENT_ROOT || path.join(dataRoot, "resident-agents"),
);
export const runtimeConfigPath = path.resolve(
  process.env.INTEGRATION_RESIDENT_CONFIG || path.join(dataRoot, "plugins", "resident-profiles", "hermes-resident-runtime.json"),
);
export const agentRoot = path.join(residentRoot, "agents");
export const residentPluginRoot = path.resolve(
  process.env.INTEGRATION_RESIDENT_PLUGIN || path.join(dataRoot, "plugins", "resident-profiles"),
);

export function workspaceFor(agentId) {
  return agentId === "main" ? dataRoot : path.join(residentRoot, agentId, "workspace");
}

export function agentHomeFor(agentId) {
  return path.join(agentRoot, agentId, "agent");
}

export function statePath(...parts) {
  return path.join(residentRoot, ...parts);
}
