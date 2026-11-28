import * as fs from "node:fs";
import * as path from "node:path";

export const OPTIONAL = Symbol("optional-schema");
export type Json = Record<string, any>;
export type Schema = Record<string | symbol, any>;
export const Type = {
  String: (options: Json = {}): Schema => ({ type: "string", ...options }),
  Integer: (options: Json = {}): Schema => ({ type: "integer", ...options }),
  Number: (options: Json = {}): Schema => ({ type: "number", ...options }),
  Boolean: (options: Json = {}): Schema => ({ type: "boolean", ...options }),
  Unknown: (): Schema => ({}),
  Literal: (value: string | number | boolean): Schema => ({ const: value, type: typeof value }),
  Union: (schemas: Schema[]): Schema => ({ anyOf: schemas }),
  Array: (items: Schema, options: Json = {}): Schema => ({ type: "array", items, ...options }),
  Record: (_keys: Schema, values: Schema): Schema => ({ type: "object", additionalProperties: values }),
  Optional: (schema: Schema): Schema => ({ ...schema, [OPTIONAL]: true }),
  Object: (properties: Record<string, Schema>, options: Json = {}): Schema => {
    const clean: Record<string, Schema> = {};
    const required: string[] = [];
    for (const [name, schema] of Object.entries(properties)) {
      const { [OPTIONAL]: optional, ...rest } = schema;
      clean[name] = rest;
      if (!optional) required.push(name);
    }
    return { type: "object", properties: clean, required, additionalProperties: false, ...options };
  },
};

export type ToolContext = {
  workspaceDir?: string;
  fsPolicy?: { workspaceOnly: boolean };
};

export function ok(value: unknown) {
  return { content: [{ type: "text" as const, text: JSON.stringify(value, null, 2) }], details: value };
}

export type ToolFailureDetails = {
  code: string;
  message: string;
  retryable: boolean;
  remediation: string;
};

export class ResidentToolError extends Error {
  constructor(
    message: string,
    readonly code: string,
    readonly retryable = false,
    readonly remediation = "Correct the request using the tool schema before retrying.",
  ) {
    super(message);
    this.name = "ResidentToolError";
  }
}

function classifyFailure(error: unknown): ToolFailureDetails {
  const message = error instanceof Error ? error.message : String(error);
  if (error instanceof ResidentToolError) {
    return { code: error.code, message, retryable: error.retryable, remediation: error.remediation };
  }
  const explicitCode = error && typeof error === "object" && "code" in error && typeof error.code === "string"
    ? error.code.toLowerCase().replace(/[^a-z0-9_]+/g, "_")
    : undefined;
  if (/aborted|cancelled/i.test(message)) {
    return { code: explicitCode ?? "cancelled", message, retryable: false, remediation: "Retry only if the owner still wants the operation." };
  }
  if (/timed out|timeout/i.test(message)) {
    return { code: explicitCode ?? "timeout", message, retryable: true, remediation: "Retry once with a narrower scope or a longer bounded timeout." };
  }
  if (/invalid json|protocol|non-object payload|invalid .* envelope/i.test(message)) {
    return { code: explicitCode ?? "protocol_error", message, retryable: true, remediation: "Check the local helper version and health, then retry once." };
  }
  if (/transport|http 5\d\d|connection|connect|unavailable|did not become ready/i.test(message)) {
    return { code: explicitCode ?? "transport_unavailable", message, retryable: true, remediation: "Verify the local daemon is healthy, then retry one read-only call." };
  }
  return {
    code: explicitCode ?? "invalid_request",
    message,
    retryable: false,
    remediation: "Correct the request using the declared action and parameter schema before retrying.",
  };
}

export function failure(error: unknown) {
  const details = classifyFailure(error);
  const payload = { ok: false, error: details };
  return { isError: true, content: [{ type: "text" as const, text: JSON.stringify(payload, null, 2) }], details: payload };
}

export function wrap(definition: Record<string, unknown> & { execute: (id: string, params: any, signal?: AbortSignal) => unknown }) {
  return {
    ...definition,
    async execute(id: string, params: any, signal?: AbortSignal) {
      try { return await definition.execute(id, params, signal); }
      catch (error) { return failure(error); }
    },
  };
}

function normalized(target: string) { return path.resolve(target).replace(/[\\/]+$/, "").toLowerCase(); }
function inside(root: string, target: string) {
  const r = normalized(root);
  const t = normalized(target);
  return t === r || t.startsWith(`${r}${path.sep}`);
}

function lstatExists(target: string) {
  try { fs.lstatSync(target); return true; }
  catch (error: any) {
    if (error?.code === "ENOENT") return false;
    throw error;
  }
}

function resolveThroughNearestExisting(target: string) {
  let ancestor = target;
  while (!lstatExists(ancestor)) {
    const parent = path.dirname(ancestor);
    if (parent === ancestor) throw new Error(`cannot resolve an existing ancestor for ${target}`);
    ancestor = parent;
  }
  const stat = fs.lstatSync(ancestor);
  if (stat.isSymbolicLink()) {
    try { return path.resolve(fs.realpathSync(ancestor), path.relative(ancestor, target)); }
    catch { throw new Error(`path traverses an unresolved symbolic link: ${ancestor}`); }
  }
  return path.resolve(fs.realpathSync(ancestor), path.relative(ancestor, target));
}

export function resolveAuthorizedPath(input: string, ctx: ToolContext, mode: "read" | "write"): string {
  if (typeof input !== "string" || !input.trim()) throw new Error("path must be a non-empty string");
  const target = path.resolve(input.replace(/^~(?=$|[\\/])/, process.env.USERPROFILE || ""));
  if (!ctx.fsPolicy?.workspaceOnly) return target;
  if (!ctx.workspaceDir) throw new Error("workspace-only filesystem policy has no workspace directory");
  const root = resolveThroughNearestExisting(path.resolve(ctx.workspaceDir));
  const candidate = resolveThroughNearestExisting(target);
  if (!inside(root, candidate)) throw new Error(`${mode} path is outside the agent workspace`);
  return target;
}

export function requireReadableFile(input: string, ctx: ToolContext): string {
  const target = resolveAuthorizedPath(input, ctx, "read");
  if (!fs.existsSync(target) || !fs.statSync(target).isFile()) throw new Error(`file not found: ${target}`);
  return target;
}

export function requireNewOutput(input: string, ctx: ToolContext): string {
  const target = resolveAuthorizedPath(input, ctx, "write");
  if (lstatExists(target)) throw new Error(`refusing to overwrite existing output: ${target}`);
  const parent = path.dirname(target);
  if (!fs.existsSync(parent)) fs.mkdirSync(parent, { recursive: true });
  if (!fs.statSync(parent).isDirectory()) throw new Error(`output parent is not a directory: ${parent}`);
  return target;
}
