// Hermes backend runner — drives the Hermes oneshot CLI.
// All resident backend prompts are executed under the Hermes runtime; no legacy
// CLI fallback or OpenClaw process is supported.
//
// Usage: export async function runBackendAgent({ stateRoot, agentId,
//   profile, sessionKey, message, timeoutSeconds, model, thinking })
//
// Implementation: writes the prompt to a file under <stateRoot>/backend-prompts/
// (auditability, mirrors backend-runner.mjs), then spawns
//   <python> <hermes-cli> -z <prompt> --model <model> [--provider <p>]
// with HERMES_HOME pointing at the Hermes data root. stdout is the final text;
// exit code 0 + non-empty stdout = success. HERMES_AGENT_ROLE is exported so the
// resident-graph plugin exposes the backend write tools (weaver/validator) and
// suppresses them everywhere else.

import { spawn } from "node:child_process";
import { randomUUID } from "node:crypto";
import fs from "node:fs";
import path from "node:path";
import { residentRoot } from "./runtime-paths.mjs";

// Resolution order (all overridable from the environment):
//   HERMES_PYTHON       -> python interpreter that runs the hermes CLI
//                          (default: the Hermes venv interpreter used by the
//                          gateway, falling back to `py -3.11`)
//   HERMES_CLI          -> path to the hermes launcher script
//   HERMES_ONESHOT_FILE -> oneshot-file launcher (prompt passed by file)
//   HERMES_HOME         -> data root for the oneshot agent
const HERMES_PYTHON =
  process.env.HERMES_PYTHON || "<DATA_ROOT>";
const HERMES_CLI = process.env.HERMES_CLI || "<DATA_ROOT>";
const HERMES_ONESHOT_FILE =
  process.env.HERMES_ONESHOT_FILE ||
  "<DATA_ROOT>";
const HERMES_HOME = process.env.HERMES_HOME || "<DATA_ROOT>";
if (process.env.RESIDENT_RUNTIME_FAMILY && process.env.RESIDENT_RUNTIME_FAMILY !== "hermes") {
  throw new Error(`unsupported resident runtime family: ${process.env.RESIDENT_RUNTIME_FAMILY}`);
}
for (const requiredPath of [HERMES_PYTHON, HERMES_ONESHOT_FILE]) {
  if (!fs.existsSync(requiredPath)) throw new Error(`Hermes runtime path missing: ${requiredPath}`);
}
const HERMES_BACKEND_PROVIDER = process.env.HERMES_BACKEND_PROVIDER?.trim();
const HERMES_BACKEND_MODEL = process.env.HERMES_BACKEND_MODEL?.trim();
let HERMES_ROLE_ROUTES = {};
try {
  HERMES_ROLE_ROUTES = JSON.parse(process.env.HERMES_ROLE_ROUTES_JSON || "{}");
} catch {
  HERMES_ROLE_ROUTES = {};
}

function run(command, args, options) {
  return new Promise((resolve, reject) => {
    const { timeoutMs, ...spawnOptions } = options;
    const child = spawn(command, args, { windowsHide: true, ...spawnOptions });
    let stdout = "";
    let stderr = "";
    let timedOut = false;
    const timer = timeoutMs ? setTimeout(() => {
      timedOut = true;
      child.kill();
    }, timeoutMs) : undefined;
    child.stdout.on("data", (chunk) => { stdout += chunk; });
    child.stderr.on("data", (chunk) => { stderr += chunk; });
    child.on("error", reject);
    child.on("close", (code, signal) => {
      if (timer) clearTimeout(timer);
      resolve({ code, signal, stdout, stderr, timedOut });
    });
  });
}

export async function runBackendAgent({ stateRoot, agentId, profile, role, sessionKey, message, timeoutSeconds = 900, model, thinking, provider, usageFile, toolsets, env: extraEnv }) {
  // Keep the exact audit trail in Hermes backend-prompts/ before the run starts.
  const promptDir = path.join(stateRoot, "backend-prompts");
  fs.mkdirSync(promptDir, { recursive: true });
  const promptPath = path.join(promptDir, `${Date.now()}-${process.pid}-${agentId}-${randomUUID()}.txt`);
  fs.writeFileSync(promptPath, message, "utf8");
  // Always request the native oneshot usage record.  Besides billing data it
  // contains the durable Hermes session id needed when the same Agent must
  // write a post-task brief later.  Keep the record beside the prompt for
  // audit/replay instead of guessing from timestamps or titles.
  const resolvedUsageFile = usageFile || path.join(
    promptDir,
    `${path.basename(promptPath, ".txt")}.usage.json`,
  );

  const frontendProfiles = new Set(["main", "social", "docs", "operator"]);
  const targetProfile = frontendProfiles.has(profile)
    ? profile
    : (frontendProfiles.has(agentId) ? agentId : "main");
  // Main is the root Hermes home; named residents use their own profile home.
  // HERMES_PROFILE is still set explicitly because resident-capability uses it
  // for artifact ownership even when a backend role is network_weaver or
  // network_validator rather than the frontend being processed.
  const targetHome = targetProfile === "main"
    ? HERMES_HOME
    : path.join(HERMES_HOME, "profiles", targetProfile);
  const env = {
    ...process.env,
    // 2026-10-12 builder（信号 node-e0e222ee）：调用方可透传额外 env（如
    // capability-audit 注入 HERMES_AUDIT_TOOLSETS，让 capability_audit 返回的
    // toolset_view.session_toolsets 是真数据）。放在 spread 之后，调用方优先。
    ...(extraEnv && typeof extraEnv === "object" ? extraEnv : {}),
    HERMES_HOME: targetHome,
    HERMES_AGENT_HOME: targetHome,
    HERMES_PROFILE: targetProfile === "main" ? "default" : targetProfile,
    // Backend-role marker: unlocks graph_list_open_feedback /
    // graph_resolve_feedback / graph_record_extraction_policy in the
    // resident-graph plugin (frontend sessions never set this).
    HERMES_AGENT_ROLE: agentId,
    // Non-interactive: auto-approve tool calls; clarify picks a default.
    HERMES_YOLO_MODE: "1",
    HERMES_ACCEPT_HOOKS: "1",
    // Backend roles write to the LIVE federated graph. The resident-graph
    // plugin's write helpers default GRAPH_WRITE_DB to the migration
    // isolation copy for frontend safety; backend agents (weaver/maintainer/
    // pack-compiler) must opt into production here or context_compiler_publish
    // silently writes a Pack to the wrong DB and the compiler reports
    // "did not publish a current replacement Pack".
    GRAPH_WRITE_DB: process.env.GRAPH_WRITE_DB ||
      path.join(residentRoot, "graph", "federated-graph.sqlite"),
  };

  // Prompt is passed by FILE, not argv: `hermes -z <prompt>` hits the Windows
  // 32,767-char command-line cap (ENAMETOOLONG) when the pack-compiler embeds
  // a ~40K-token graph packet. hermes-oneshot-file.py reads the prompt file
  // and calls hermes_cli.oneshot.run_oneshot with the same semantics.
  // NOTE: HERMES_PYTHON is the spawn command in run(); the args array must NOT
  // repeat it as the first element.
  // The nightly wrapper supplies one centrally managed backend route. It takes
  // precedence over caller hints so every scheduled backend role stays on the
  // configured provider after a provider migration.
  const roleRoute = HERMES_ROLE_ROUTES[role || agentId] || {};
  const selectedModel = roleRoute.model || HERMES_BACKEND_MODEL || model;
  const selectedProvider = roleRoute.provider || HERMES_BACKEND_PROVIDER || provider;
  const args = [HERMES_ONESHOT_FILE, promptPath];
  if (selectedModel) {
    args.push("--model", selectedModel);
  }
  if (selectedProvider) {
    args.push("--provider", selectedProvider);
  }
  // Explicit toolsets mirror the tool set used by the backend prompt. The
  // "graph" toolset IS valid: resident-graph/plugin.yaml declares
  // `contract.toolsets.graph: all-profiles` and provides context_compiler_publish,
  // graph_write_knowledge and the rest of the write surface. Dropping "graph"
  // silently removes those tools and the pack compiler then reports
  // "did not publish a current replacement Pack" because it never gets a
  // publish tool at all.
  // Weaver/maintainer use the configured default model (model.default).
  // Callers may override toolsets (e.g. capability-audit passes its per-role
  // set; maxim-curator passes capability-build for maxim_commit) — otherwise
  // the base set is used.
  args.push("--toolsets", toolsets || "graph,file,terminal,skills,memory,session_search");
  args.push("--usage-file", resolvedUsageFile);

  const result = await run(HERMES_PYTHON, args, { env, timeoutMs: (timeoutSeconds + 15) * 1_000 });
  if (result.code !== 0) {
    const reason = result.timedOut
      ? `timed out after ${timeoutSeconds} seconds`
      : `exited ${result.code ?? "unknown"}${result.signal ? ` (${result.signal})` : ""}`;
    throw new Error(`${agentId} ${reason}: ${String(result.stderr || result.stdout).replace(/\s+/g, " ").slice(0, 1_000)}`);
  }
  const text = String(result.stdout ?? "").trim();
  if (!text) {
    throw new Error(`${agentId} produced empty output (exit 0)`);
  }
  let usage = {};
  try {
    const raw = fs.readFileSync(resolvedUsageFile, "utf8");
    const parsed = JSON.parse(raw);
    if (parsed && typeof parsed === "object") usage = parsed;
  } catch {
    // The task result remains usable; callers can mark the missing session
    // evidence and fail closed before attempting a context-sensitive rewrite.
  }
  const sessionId = String(usage.session_id || "").trim() || null;
  return { runId: null, promptPath, usageFile: resolvedUsageFile, sessionId, usage, text };
}
