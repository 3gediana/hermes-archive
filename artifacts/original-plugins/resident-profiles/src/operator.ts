import { spawn } from "node:child_process";
import { existsSync } from "node:fs";
import { lstat, open, readFile, realpath, stat } from "node:fs/promises";
import { tmpdir } from "node:os";
import { isAbsolute, extname, relative, resolve } from "node:path";
import { runProcess, type ProcessOptions, type ProcessResult } from "./runtime.js";

/** The small subset of an OpenClaw tool result that this module emits. */
export type TextContent = { type: "text"; text: string };
export type ImageContent = { type: "image"; data: string; mimeType: string };
export type ToolContent = TextContent | ImageContent;

export interface OperatorToolResult<T = unknown> {
  content: ToolContent[];
  details: T;
  isError?: boolean;
}

export type CommandOptions = ProcessOptions;
export type CommandOutput = ProcessResult;

export type AsyncCommandRunner =
  (command: string, args: string[], options?: CommandOptions) => Promise<CommandOutput | string | unknown>;

export interface FetchLike {
  (input: string | URL, init?: RequestInit): Promise<Response>;
}

export interface OperatorOptions {
  /** Injectable async command runner. Defaults to the shared non-blocking runtime runner. */
  runner?: AsyncCommandRunner;
  /** Injectable fetch implementation for tests and for controlled Gateway networking. */
  fetchImpl?: FetchLike;
  /** Injectable browser launcher. It must only start Chrome; it must not stop/restart/uninstall anything. */
  startChrome?: (signal?: AbortSignal) => Promise<void>;
  computerExecutable?: string;
  webbridgeExecutable?: string;
  statusUrl?: string;
  commandUrl?: string;
  chromeCandidates?: string[];
  timeoutMs?: number;
  readyTimeoutMs?: number;
  pollIntervalMs?: number;
  /** Maximum decoded image size accepted from native or file-backed image results. */
  maxImageBytes?: number;
  /** Injectable default-output root for tests; production defaults to the OS temporary directory. */
  webbridgeTempRoot?: string;
  /** OpenClaw CLI entry point used for the paired-node surface. */
  nodeCliExecutable?: string;
}

export interface OperatorTool {
  name: string;
  label: string;
  description: string;
  parameters: Record<string, unknown>;
  execute: (toolCallId: string, params: Record<string, unknown>, signal?: AbortSignal) => Promise<OperatorToolResult>;
}

const DEFAULT_COMPUTER = "<DATA_ROOT>";
const DEFAULT_OPENCLAW_CLI = "<DATA_ROOT>";
const MAX_OUTPUT = 16 * 1024 * 1024;
const MAX_IMAGE_BYTES = 64 * 1024 * 1024;
const COMPUTER_TOOLS = [
  "list_apps", "get_app_state", "click", "perform_secondary_action", "scroll",
  "drag", "type_text", "press_key", "set_value",
] as const;
const NODE_ACTIONS = ["status", "describe", "invoke"] as const;
const NODE_TARGET = /^[A-Za-z0-9_.:@-]{1,200}$/;
const NODE_COMMAND = /^[A-Za-z][A-Za-z0-9_.:-]{0,120}$/;

function asError(value: unknown): Error {
  return value instanceof Error ? value : new Error(String(value));
}

function isObject(value: unknown): value is Record<string, unknown> {
  return !!value && typeof value === "object" && !Array.isArray(value);
}

function throwIfAborted(signal?: AbortSignal): void {
  if (signal?.aborted) throw signal.reason instanceof Error ? signal.reason : new Error("operation aborted");
}

function parseCommandOutput(raw: CommandOutput | string | unknown): unknown {
  if (typeof raw === "string") {
    const text = raw.trim();
    if (!text) return { ok: true };
    try { return JSON.parse(text); } catch { throw new Error("open-computer-use returned invalid JSON"); }
  }
  if (raw && typeof raw === "object" && "stdout" in raw) {
    const output = raw as Partial<CommandOutput>;
    const status = typeof output.status === "number" ? output.status : 0;
    const stdout = typeof output.stdout === "string" ? output.stdout.trim() : "";
    const stderr = typeof output.stderr === "string" ? output.stderr.trim() : "";
    if (status !== 0) throw new Error(stderr || stdout || `command exited ${status}`);
    if (!stdout) return { ok: true };
    try { return JSON.parse(stdout); } catch { throw new Error("open-computer-use returned invalid JSON"); }
  }
  return raw;
}

function mimeFromPath(filePath: string): string {
  switch (extname(filePath).toLowerCase()) {
    case ".jpg": case ".jpeg": return "image/jpeg";
    case ".webp": return "image/webp";
    case ".gif": return "image/gif";
    case ".bmp": return "image/bmp";
    case ".avif": return "image/avif";
    default: return "image/png";
  }
}

async function localFile(rawPath: unknown, expectedSize: unknown, maxBytes: number, signal?: AbortSignal) {
  throwIfAborted(signal);
  if (typeof rawPath !== "string" || !rawPath.trim()) throw new Error("file path is missing");
  // Never accept URLs or relative paths as browser-produced file payloads.
  if (!isAbsolute(rawPath) || /^[a-z]+:\/\//i.test(rawPath)) throw new Error("file path must be an absolute local path");
  const absolute = resolve(rawPath);
  const entry = await lstat(absolute);
  if (entry.isSymbolicLink()) throw new Error("file path must not be a symbolic link");
  const canonical = await realpath(absolute);
  const info = await stat(canonical);
  if (!info.isFile()) throw new Error("file path is not a regular file");
  if (info.size <= 0) throw new Error("file is empty");
  if (info.size > maxBytes) throw new Error(`file exceeds ${maxBytes} bytes`);
  if (expectedSize !== undefined && (!Number.isSafeInteger(expectedSize) || expectedSize !== info.size)) {
    throw new Error("reported file size does not match the local file");
  }
  return { absolute, canonical, size: info.size };
}

function assertImageSignature(prefix: Uint8Array, mimeType: string): void {
  const ascii = Buffer.from(prefix).toString("ascii");
  const hex = Buffer.from(prefix).toString("hex");
  const mime = mimeType.toLowerCase();
  const valid = mime === "image/png" ? hex.startsWith("89504e470d0a1a0a")
    : mime === "image/jpeg" || mime === "image/jpg" ? hex.startsWith("ffd8ff")
      : mime === "image/gif" ? ascii.startsWith("GIF87a") || ascii.startsWith("GIF89a")
        : mime === "image/webp" ? ascii.startsWith("RIFF") && ascii.slice(8, 12) === "WEBP"
          : mime === "image/bmp" ? ascii.startsWith("BM")
            : mime === "image/avif" ? ascii.slice(4, 8) === "ftyp" && ["avif", "avis"].includes(ascii.slice(8, 12))
              : false;
  if (!valid) throw new Error(`image bytes do not match ${mimeType}`);
}

async function imageFromPath(rawPath: unknown, mimeType: unknown, signal?: AbortSignal, expectedSize?: unknown, maxImageBytes = MAX_IMAGE_BYTES) {
  const file = await localFile(rawPath, expectedSize, maxImageBytes, signal);
  const bytes = await readFile(file.canonical);
  const mime = typeof mimeType === "string" && /^image\/[a-z0-9.+-]+$/i.test(mimeType) ? mimeType : mimeFromPath(file.absolute);
  assertImageSignature(bytes.subarray(0, 16), mime);
  return { content: { type: "image", data: bytes.toString("base64"), mimeType: mime } as ImageContent, canonical: file.canonical };
}

function isContentBlock(value: unknown): value is Record<string, unknown> {
  return !!value && typeof value === "object";
}

function withoutMediaContent(value: unknown): unknown {
  if (!isObject(value)) return value;
  const { content: _content, ...metadata } = value;
  return metadata;
}

function decodedBase64Bytes(value: string): number {
  const padding = value.endsWith("==") ? 2 : value.endsWith("=") ? 1 : 0;
  return (value.length / 4) * 3 - padding;
}

async function normalizeContent(value: unknown, signal?: AbortSignal, maxImageBytes = MAX_IMAGE_BYTES): Promise<ToolContent[]> {
  if (!Array.isArray(value)) return [];
  const content: ToolContent[] = [];
  for (const block of value) {
    if (!isContentBlock(block) || typeof block.type !== "string") throw new Error("invalid tool content block");
    if (block.type === "text") {
      if (typeof block.text !== "string") throw new Error("invalid text content block");
      content.push({ type: "text", text: block.text });
      continue;
    }
    if (block.type === "image") {
      if (typeof block.data !== "string" || !block.data || !/^[A-Za-z0-9+/]+={0,2}$/.test(block.data) || block.data.length % 4 !== 0) throw new Error("invalid image content data");
      if (typeof block.mimeType !== "string" || !/^image\//i.test(block.mimeType)) throw new Error("invalid image mimeType");
      if (decodedBase64Bytes(block.data) > maxImageBytes) throw new Error(`decoded image exceeds ${maxImageBytes} bytes`);
      assertImageSignature(Buffer.from(block.data.slice(0, 32), "base64"), block.mimeType);
      content.push({ type: "image", data: block.data, mimeType: block.mimeType });
      continue;
    }
    throw new Error(`unsupported tool content block type: ${block.type}`);
  }
  return content;
}

/** Convert native CLI/HTTP output to OpenClaw's native text/image content blocks. */
export async function toAgentToolResult(raw: unknown, signal?: AbortSignal, maxImageBytes = MAX_IMAGE_BYTES): Promise<OperatorToolResult> {
  throwIfAborted(signal);
  const parsed = parseCommandOutput(raw);
  if (typeof parsed === "string") return { content: [{ type: "text", text: parsed }], details: parsed };
  if (!parsed || typeof parsed !== "object") {
    return { content: [{ type: "text", text: String(parsed) }], details: parsed };
  }

  const object = parsed as Record<string, unknown>;
  const rawContent = object.content;
  let content = await normalizeContent(rawContent, signal, maxImageBytes);
  // Kimi screenshot/save_as_pdf deliberately return a local path, not base64.
  // Convert only image payloads; PDFs and other files remain structured details.
  const pathValue = object.path;
  const mimeValue = object.mimeType;
  if (content.length === 0 && typeof pathValue === "string" && (typeof mimeValue !== "string" || /^image\//i.test(mimeValue))) {
    if (typeof mimeValue === "string" && !/^image\//i.test(mimeValue)) {
      // A PDF (or another non-image file) is not model image content.
      content = [];
    } else {
      content = [(await imageFromPath(pathValue, mimeValue, signal, undefined, maxImageBytes)).content];
    }
  }

  if (content.length === 0) {
    if (typeof object.text === "string") content = [{ type: "text", text: object.text }];
    else content = [{ type: "text", text: JSON.stringify(parsed) }];
  }
  const details = withoutMediaContent(object.details === undefined ? parsed : object.details);
  const result: OperatorToolResult = { content, details };
  if (object.isError === true) result.isError = true;
  return result;
}

export function operatorTools(options: OperatorOptions = {}): OperatorTool[] {
  const runner = options.runner ?? runProcess;
  const fetchImpl = options.fetchImpl ?? fetch;
  const computerExecutable = options.computerExecutable ?? DEFAULT_COMPUTER;
  const nodeCliExecutable = options.nodeCliExecutable ?? DEFAULT_OPENCLAW_CLI;
  const timeoutMs = options.timeoutMs ?? 120_000;
  const maxImageBytes = options.maxImageBytes ?? MAX_IMAGE_BYTES;
  const observedApps = new Set<string>();
  let checkedNodeStatus = false;
  const describedNodes = new Set<string>();
  const preflightNode = async (node: string, command: string | undefined, signal?: AbortSignal) => {
    if (!checkedNodeStatus) {
      const statusRaw = await runner(process.execPath, [nodeCliExecutable, "nodes", "status", "--json", "--timeout", "10000"], { timeoutMs: 15_000, signal, maxOutputBytes: MAX_OUTPUT });
      const status = await toAgentToolResult(statusRaw, signal, maxImageBytes);
      const details = isObject(status.details) ? status.details : {};
      const nodes = Array.isArray(details.nodes) ? details.nodes : [];
      const selected = nodes.find((entry) => isObject(entry) && (entry.nodeId === node || entry.displayName === node));
      if (!isObject(selected) || selected.connected !== true || selected.approvalState !== "approved") {
        throw new Error("selected Android node is not currently connected and approved");
      }
      checkedNodeStatus = true;
    }
    if (!describedNodes.has(node)) {
      const describeRaw = await runner(process.execPath, [nodeCliExecutable, "nodes", "describe", "--node", node, "--json", "--timeout", "10000"], { timeoutMs: 15_000, signal, maxOutputBytes: MAX_OUTPUT });
      const description = await toAgentToolResult(describeRaw, signal, maxImageBytes);
      const details = isObject(description.details) ? description.details : {};
      if (details.connected !== true || details.approvalState !== "approved") {
        throw new Error("selected Android node is not currently connected and approved");
      }
      if (command && (!Array.isArray(details.commands) || !details.commands.includes(command))) {
        throw new Error(`Android node has not declared command: ${command}`);
      }
      describedNodes.add(node);
    }
  };
  if (!Number.isSafeInteger(maxImageBytes) || maxImageBytes <= 0) throw new Error("maxImageBytes must be a positive safe integer");

  const computer: OperatorTool = {
    name: "operator_computer",
    label: "Windows computer",
    description: "Use the signed-in Windows desktop through the native Computer Use CLI. Available tools: list_apps, get_app_state, click, perform_secondary_action, scroll, drag, type_text, press_key, set_value. Call list_apps or get_app_state first; get_app_state is required before interacting with an app in the current turn.",
    parameters: {
      type: "object", additionalProperties: false,
      properties: {
        tool: { type: "string", enum: [...COMPUTER_TOOLS] },
        args: { type: "object", additionalProperties: {}, description: "Arguments for the selected Computer Use tool; app is required for every tool except list_apps." },
      },
      required: ["tool"],
    },
    async execute(_id, params, signal) {
      if (typeof params.tool !== "string" || !COMPUTER_TOOLS.includes(params.tool as typeof COMPUTER_TOOLS[number])) throw new Error(`unsupported Computer Use tool: ${String(params.tool)}`);
      if (params.args !== undefined && !isObject(params.args)) throw new Error("args must be an object");
      const args = params.args ?? {};
      if (params.tool !== "list_apps" && (typeof args.app !== "string" || !args.app.trim())) throw new Error(`${params.tool} requires args.app`);
      if (params.tool !== "list_apps" && params.tool !== "get_app_state" && !observedApps.has(String(args.app))) {
        throw new Error("get_app_state must succeed for this app before an interaction in the current turn");
      }
      const result = await runner(computerExecutable, ["call", params.tool, "--args", JSON.stringify(params.args ?? {})], { timeoutMs, signal, maxOutputBytes: MAX_OUTPUT });
      if (params.tool === "get_app_state") observedApps.add(String(args.app));
      return toAgentToolResult(result, signal, maxImageBytes);
    },
  };

  const androidNode: OperatorTool = {
    name: "operator_android_node",
    label: "Paired Android node",
    description: "Inspect or use an already paired Android node through the local OpenClaw gateway. Status and describe are read-only. Before an invoke, the tool deterministically checks current status and the selected node's declared commands in the same tool call when needed. This tool cannot pair, approve, remove, rename, or broaden a node's permissions.",
    parameters: {
      type: "object", additionalProperties: false,
      properties: {
        action: { type: "string", enum: [...NODE_ACTIONS] },
        node: { type: "string", minLength: 1, maxLength: 200, description: "Exact paired-node name, ID, or IP. Required for describe and invoke." },
        command: { type: "string", minLength: 1, maxLength: 121, description: "A command declared by the immediately preceding describe result. Required for invoke." },
        params: { type: "object", additionalProperties: {}, description: "JSON object accepted by the declared node command. Required only when that command needs parameters." },
      },
      required: ["action"],
    },
    async execute(toolCallId, params, signal) {
      if (typeof params.action !== "string" || !(NODE_ACTIONS as readonly string[]).includes(params.action)) {
        throw new Error(`unsupported paired-node action: ${String(params.action)}`);
      }
      if (params.node !== undefined && (typeof params.node !== "string" || !NODE_TARGET.test(params.node))) {
        throw new Error("node must be an exact paired-node name, ID, or IP");
      }
      if (params.command !== undefined && (typeof params.command !== "string" || !NODE_COMMAND.test(params.command))) {
        throw new Error("command must be a declared node command name");
      }
      if (params.params !== undefined && !isObject(params.params)) throw new Error("params must be an object");
      const base = [nodeCliExecutable, "nodes"];
      if (params.action === "status") {
        const result = await runner(process.execPath, [...base, "status", "--json", "--timeout", "10000"], { timeoutMs: 15_000, signal, maxOutputBytes: MAX_OUTPUT });
        checkedNodeStatus = true;
        return toAgentToolResult(result, signal, maxImageBytes);
      }
      const node = params.node as string | undefined;
      if (!node) throw new Error(`${params.action} requires node`);
      if (params.action === "describe") {
        if (!checkedNodeStatus) {
          const result = await runner(process.execPath, [...base, "status", "--json", "--timeout", "10000"], { timeoutMs: 15_000, signal, maxOutputBytes: MAX_OUTPUT });
          await toAgentToolResult(result, signal, maxImageBytes);
          checkedNodeStatus = true;
        }
        const result = await runner(process.execPath, [...base, "describe", "--node", node, "--json", "--timeout", "10000"], { timeoutMs: 15_000, signal, maxOutputBytes: MAX_OUTPUT });
        describedNodes.add(node);
        return toAgentToolResult(result, signal, maxImageBytes);
      }
      const command = params.command as string | undefined;
      if (!command) throw new Error("invoke requires command");
      await preflightNode(node, command, signal);
      const result = await runner(process.execPath, [...base, "invoke", "--node", node, "--command", command, "--params", JSON.stringify(params.params ?? {}), "--idempotency-key", toolCallId, "--json", "--timeout", "30000", "--invoke-timeout", "15000"], { timeoutMs, signal, maxOutputBytes: MAX_OUTPUT });
      return toAgentToolResult(result, signal, maxImageBytes);
    },
  };

  return [computer, androidNode];
}
