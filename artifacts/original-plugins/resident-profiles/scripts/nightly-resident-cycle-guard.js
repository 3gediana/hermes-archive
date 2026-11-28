import { spawnSync } from "node:child_process";
import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { readRuntime } from "./session-source.mjs";
import { residentRoot, runtimeConfigPath } from "./runtime-paths.mjs";

const node = process.execPath;
const cwd = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");
const forwarded = process.argv.slice(2);
const options = new Map();
for (let index = 0; index < forwarded.length; index += 1) {
  if (forwarded[index].startsWith("--")) options.set(forwarded[index].slice(2), forwarded[index + 1]);
}
const configPath = options.get("config") ?? process.env.INTEGRATION_RESIDENT_CONFIG ?? runtimeConfigPath;
const runtime = readRuntime(configPath);
const activation = runtime.plugins?.entries?.["resident-profiles"]?.config?.sessionWeaver ?? {};
if (activation.enabled !== true || typeof activation.activatedAt !== "string" || Number.isNaN(Date.parse(activation.activatedAt))) {
  process.stdout.write(`${JSON.stringify({ status: "paused", cycle: "nightly-resident-cycle", reason: "production_activation_missing", configPath })}\n`);
  process.exit(0);
}
const stateRootArgIndex = forwarded.indexOf("--state-root");
const stateRoot = (stateRootArgIndex >= 0 ? forwarded[stateRootArgIndex + 1] : undefined)
  || process.env.STATE_ROOT
  || runtime.plugins?.entries?.["resident-profiles"]?.config?.stateRoot
  || residentRoot;
const runtimeIdentity = { framework: "hermes", runner: "hermes-oneshot", stateRoot, runtimeConfig: configPath };
const nonFailureStatuses = new Set(["ok", "current", "skipped", "dry-run", "prepared", "disabled", "paused"]);
const optionalRoles = new Set(["capability-audit"]);

function parseOutput(output) {
  const lines = String(output ?? "").trim().split(/\r?\n/).filter(Boolean);
  if (!lines.length) return undefined;
  try { return JSON.parse(lines.at(-1)); } catch { return { raw: lines.at(-1).slice(0, 10_000) }; }
}

function runStep(role, script, args = forwarded) {
  const result = spawnSync(node, [script, ...args], {
    cwd,
    env: { ...process.env, STATE_ROOT: stateRoot },
    encoding: "utf8",
    timeout: 28_800_000,
    maxBuffer: 4_000_000,
    windowsHide: true,
  });
  const output = parseOutput(result.stdout);
  if (result.error || result.status !== 0) {
    return {
      role,
      exitCode: result.status,
      outcome: output,
      outcomeStatus: "failed",
      error: `${role} failed: ${String(result.stderr || result.error?.message || result.stdout || "").replace(/\s+/g, " ").slice(0, 2_000)}`,
    };
  }
  const outcomeStatus = output && typeof output === "object"
    ? String(output.status ?? (output.raw ? "failed" : "ok"))
    : "failed";
  return { role, exitCode: result.status, outcome: output, outcomeStatus };
}

const outcomes = [runStep("session-weaver", "scripts/session-weaver.mjs")];
outcomes.push(runStep("maxim-curator", "scripts/maxim-curator.mjs"));
const weaving = outcomes[0].outcome ?? {};
const wovenCount = Array.isArray(weaving.results)
  ? weaving.results.filter((entry) => entry?.status === "woven").length
  : 0;
if (wovenCount > 0)
  outcomes.push(runStep("capability-audit", "scripts/capability-audit.mjs"));
// Network Maintainer must run on quiet nights too: its own formal graph changes
// are a valid Pack trigger even when Session Weaver wrote nothing new.
outcomes.push(runStep("network-maintainer", "scripts/network-maintainer.mjs"));
// This local gate is deliberately a separate process. It does not create a
// packet or start an LLM when every Agent's final source view is unchanged.
outcomes.push(runStep("pack-compiler", "scripts/pack-compiler-guard.js"));
const failed = outcomes.filter((entry) => !optionalRoles.has(entry.role) && !nonFailureStatuses.has(entry.outcomeStatus));
for (const entry of outcomes) {
  if (optionalRoles.has(entry.role) && entry.outcomeStatus === "failed") entry.outcomeStatus = "warning";
}
const reason = wovenCount === 0
  ? (Number(weaving.selected ?? 0) === 0 ? "no_new_production_sessions" : "no_successful_session_writes")
  : "production_session_writes_checked";
process.stdout.write(`${JSON.stringify({ ...runtimeIdentity, status: failed.length ? "partial" : "ok", cycle: "nightly-resident-cycle", reason, wovenCount, outcomes })}\n`);
process.exit(failed.length ? 1 : 0);
