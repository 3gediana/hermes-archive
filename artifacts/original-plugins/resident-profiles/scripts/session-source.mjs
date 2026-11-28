import { createHash } from "node:crypto";
import fs from "node:fs";
import path from "node:path";
import { activeAgentProfiles, discoverAgentProfiles } from "../dist/agent-profiles.js";
import { agentHomeFor, runtimeConfigPath } from "./runtime-paths.mjs";

export const SESSION_PACKET_SCHEMA = "session-weaver-work-packet/v1";
const SESSION_FILE = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\.jsonl$/i;
const EVALUATION_SESSION = /(?:^|[:._-])(?:acceptance|behavior[-_]?eval|eval|test|benchmark|fixture)(?:$|[:._-])/i;
const AUTOMATION_SESSION_TITLE = /(?:extract reusable|process frontend session|process session as session weaver|process session timeline|summarize reusable|summarize session timeline|session weaver|pack compiler|context pack|revise existing context pack|revise context pack|network maintainer|resident network|maintain knowledge graph|maintain post-admission|maintain social_|居民网络|夜间自主探索|夜间探索|能力自审|能力自测|自审能力|补 skill|补缺口|蒸馏网络|蒸馏准则|蒸馏并体检|用户近况蒸馏器|用户近况蒸馏|周度顾问|nightly builder|后台建造者|reply with exactly|reply exactly ok|exact ok reply)/i;
const AUTOMATION_SESSION_KEY = /(?:session-weaver|pack-compiler|network-weaver|network[_-]validator|maxim-curator|capability-audit|nightly-resident|nightly-builder|explore-(?:main|social|docs|operator))/i;
const CORRECTION_SIGNAL = /(?:\b(?:no|not that|wrong|instead|do not|don't|should not|actually|correction)\b|\u4e0d\u5bf9|\u4e0d\u662f|\u4e0d\u5e94\u8be5|\u4e0d\u8981|\u522b\u518d|\u9519\u8bef|\u6539\u6210|\u91cd\u65b0|\u7ea0\u6b63|\u6211\u8bf4\u7684\u662f|\u4f60.*(?:\u9519|\u6ca1\u61c2))/i;
// 2026-10-12 builder 修复（洞察 node-04ad6951 第二失真「isError 无源加工」）。
// 旧逻辑用 ERROR_SIGNAL 正则去匹配 eventText()——而 eventText() 会把 toolCall 的
// arguments 整段 JSON 序列化后拼进文本，于是「一次把 job 参数写进工具调用」这种
// 完全正常的中文/英文词（无效/失败/拒绝/未找到/exception…）就让整个事件被打上
// isError=true。实测：非源自带 error 的 234 个事件里 78 个（33.3%）被误判，
// weaver 把 ok:true/success:true 的正常负载判成失败并展开人工核对。
// 修法：isError 只透传源侧的显式错误信号（record.isError / message.isError /
// message.stopReason === "error" / toolResult 块自带 isError），不再做关键词推断。
// 关键词只降级为「疑似」提示（见下方 errorSignalHint），供人复核，不改变事件判定。
const ERROR_SIGNAL = /(?:\b(?:error|failed|failure|exception|timeout|invalid|denied|rejected|not found)\b|\u9519\u8bef|\u5931\u8d25|\u5f02\u5e38|\u8d85\u65f6|\u65e0\u6548|\u62d2\u7edd|\u672a\u627e\u5230)/i;
const SECRET_KEY = /(?:password|passwd|secret|token|cookie|authorization|api[_-]?key|access[_-]?key|client[_-]?secret|session[_-]?(?:key|token)|credential|private[_-]?key)/i;
const INLINE_SECRETS = [
  { kind: "bearer-token", pattern: /(Bearer\s+)([A-Za-z0-9._~+\/-]{12,})/gi },
  { kind: "api-key", pattern: /\b((?:sk|tvly|ntn)_[A-Za-z0-9_-]{12,})\b/gi },
  { kind: "api-key", pattern: /\b((?:sk|tvly|ntn)-[A-Za-z0-9_-]{12,})\b/gi },
  { kind: "credential-assignment", pattern: /\b((?:api[_-]?key|token|password|cookie|authorization)\s*[:=]\s*["']?)([^\s"',;}]{8,})/gi },
];

function sha256(value) {
  return createHash("sha256").update(value).digest("hex");
}

function cleanText(value, maximum = 16_000) {
  return typeof value === "string" ? value.replace(/\u0000/g, "").slice(0, maximum) : "";
}

function redaction(kind, value, sourcePath, redactions) {
  const length = typeof value === "string" ? value.length : JSON.stringify(value ?? null).length;
  redactions.push({ kind, sourcePath, present: true, length });
  return `[REDACTED:${kind}; present=true; length=${length}]`;
}

function redactString(value, sourcePath, redactions) {
  let result = cleanText(value);
  for (const { kind, pattern } of INLINE_SECRETS) {
    result = result.replace(pattern, (...args) => {
      const match = args[0];
      const firstCapture = args[1];
      const secret = args[2] ?? args[1] ?? match;
      redactions.push({ kind, sourcePath, present: true, length: String(secret).length });
      return kind === "bearer-token" || kind === "credential-assignment"
        ? `${firstCapture}[REDACTED:${kind}; present=true; length=${String(secret).length}]`
        : `[REDACTED:${kind}; present=true; length=${String(secret).length}]`;
    });
  }
  return result;
}

function redactValue(value, sourcePath, redactions) {
  if (typeof value === "string") return redactString(value, sourcePath, redactions);
  if (value === null || typeof value !== "object") return value;
  if (Array.isArray(value)) return value.map((item, index) => redactValue(item, `${sourcePath}[${index}]`, redactions));
  const result = {};
  for (const [key, item] of Object.entries(value)) {
    const fieldPath = `${sourcePath}.${key}`;
    result[key] = SECRET_KEY.test(key)
      ? redaction(key.toLowerCase(), item, fieldPath, redactions)
      : redactValue(item, fieldPath, redactions);
  }
  return result;
}

function contentBlocks(content, sourcePath, redactions) {
  if (typeof content === "string") return [{ type: "text", value: redactString(content, sourcePath, redactions) }];
  if (!Array.isArray(content)) return [{ type: "data", value: redactValue(content, sourcePath, redactions) }];
  return content.map((part, index) => {
    const blockPath = `${sourcePath}[${index}]`;
    if (!part || typeof part !== "object") return { type: "data", value: redactValue(part, blockPath, redactions) };
    // 2026-10-12 builder 修复（洞察 node-04ad6951「packet 两类失真」）。
    // Hermes 会话 JSONL 里 text 块正文写在 value 键，少数旧存档写在 text 键。
    // 旧代码只读 part.text，于是本机 143987/169989 个 text 块（84.7%）正文在
    // packet 里被置成空串——weaver 每窗都看到「文本块全空」并回源全文核验，
    // 回源从例外校验变成每窗固定成本。修法：两键都读，value 优先、text 兜底；
    // 都为空时保留空串（源侧本来就空，不再伪装）。
    if (part.type === "text") {
      const raw = part.value ?? part.text ?? "";
      return { type: "text", value: redactString(raw, `${blockPath}.text`, redactions) };
    }
    if (part.type === "toolCall") return {
      type: "tool_call",
      callId: cleanText(part.id, 300),
      tool: cleanText(part.name, 300),
      arguments: redactValue(part.arguments ?? {}, `${blockPath}.arguments`, redactions),
    };
    if (part.type === "thinking") return {
      type: "reasoning",
      // Internal chain-of-thought is not needed for durable learning. Keep its
      // existence and exact source location without turning it into evidence.
      omitted: true,
      // 同洞察：thinking 块正文同样在 value 键，旧代码读 part.thinking 恒得
      // undefined → characterCount 记 0。characterCount 是 weaver 判断「这个
      // 会话有没有真实推理量」的唯一量化位，不能恒 0。
      characterCount: cleanText(part.value ?? part.thinking ?? "").length,
    };
    return { type: cleanText(part.type, 80) || "data", value: redactValue(part, blockPath, redactions) };
  });
}

function eventText(blocks) {
  return blocks.map((block) => {
    if (typeof block.value === "string") return block.value;
    if (block.type === "tool_call") return `${block.tool} ${JSON.stringify(block.arguments)}`;
    return JSON.stringify(block.value ?? "");
  }).join("\n");
}

function parseSessionFile(filePath, agentId, indexRecord) {
  const raw = fs.readFileSync(filePath, "utf8");
  const lines = raw.split(/\r?\n/);
  const events = [];
  let sessionHeader = {};
  for (let offset = 0; offset < lines.length; offset += 1) {
    const line = lines[offset];
    if (!line.trim()) continue;
    let record;
    try { record = JSON.parse(line); } catch { continue; }
    if (record?.type === "session") {
      sessionHeader = record;
      continue;
    }
    if (record?.type !== "message" || !record.message) continue;
    const redactions = [];
    const role = cleanText(record.message.role, 60) || "unknown";
    const blocks = contentBlocks(record.message.content, `line:${offset + 1}.message.content`, redactions);
    const text = eventText(blocks);
    // 透传源侧显式错误，不再用 ERROR_SIGNAL 推断（推断把 toolCall 参数序列化
    // 里的正常词汇误判为错误，见上方 ERROR_SIGNAL 注释与 node-04ad6951）。
    const nativeError = record.isError === true
      || record.message.isError === true
      || record.message.stopReason === "error"
      || (Array.isArray(record.message.content)
        && record.message.content.some((part) => part && typeof part === "object" && part.type === "toolResult" && part.isError === true));
    const errorSignalHint = nativeError ? null : (ERROR_SIGNAL.test(text) ? "keyword" : null);
    const isError = nativeError;
    events.push({
      eventId: cleanText(record.id, 300) || `line-${offset + 1}`,
      sourceRef: `hermes-session:${agentId}:${path.basename(filePath, ".jsonl")}#line:${offset + 1}`,
      line: offset + 1,
      timestamp: record.timestamp ?? record.message.timestamp ?? null,
      role,
      parentId: cleanText(record.parentId, 300) || null,
      stopReason: cleanText(record.message.stopReason, 120) || null,
      isError,
      errorSignalHint,
      blocks,
      redactions,
    });
  }
  return {
    raw,
    rawLines: lines,
    sessionId: cleanText(sessionHeader.id, 120) || path.basename(filePath, ".jsonl"),
    createdAt: sessionHeader.timestamp ?? null,
    sessionKey: indexRecord?.sessionKey ?? null,
    events,
  };
}

function annotateCorrectionChains(events) {
  const correctionIndexes = [];
  for (let index = 0; index < events.length; index += 1) {
    const event = events[index];
    const text = eventText(event.blocks);
    if (event.role === "user" && CORRECTION_SIGNAL.test(text)) correctionIndexes.push(index);
  }
  for (let ordinal = 0; ordinal < correctionIndexes.length; ordinal += 1) {
    const correctionIndex = correctionIndexes[ordinal];
    const start = Math.max(0, correctionIndex - 3);
    const nextUser = events.findIndex((event, index) => index > correctionIndex && event.role === "user");
    const end = nextUser === -1 ? events.length - 1 : nextUser - 1;
    const chainId = `correction-${ordinal + 1}`;
    for (let index = start; index <= end; index += 1) {
      const event = events[index];
      event.correctionChain = {
        id: chainId,
        stage: index < correctionIndex ? "before-correction" : index === correctionIndex ? "user-correction" : "corrected-follow-through",
      };
    }
  }
  for (const event of events) {
    event.presentation = event.isError || event.correctionChain ? "expanded" : "normal";
  }
}

function sessionIndex(sessionDir) {
  const entries = new Map();
  const indexPath = path.join(sessionDir, "sessions.json");
  try {
    const parsed = JSON.parse(fs.readFileSync(indexPath, "utf8"));
    for (const [sessionKey, value] of Object.entries(parsed ?? {})) {
      const file = typeof value?.sessionFile === "string" ? path.basename(value.sessionFile) : "";
      if (file) entries.set(file, { sessionKey, status: value.status ?? null, createdAt: value.createdAt ?? null, updatedAt: value.updatedAt ?? value.lastActivityAt ?? null });
    }
  } catch { /* a missing index never blocks the actual transcript source */ }
  return entries;
}

// Internal Hermes JSONL wire index; the format remains compatible with the
// historical transcript parser but its runtime owner is Hermes.
function isAutomationSession(indexed, title) {
  const key = String(indexed?.sessionKey ?? "");
  if (AUTOMATION_SESSION_KEY.test(key)) return true;
  return AUTOMATION_SESSION_TITLE.test(String(indexed?.title ?? title ?? ""));
}

function sessionHeader(filePath) {
  let handle;
  try {
    handle = fs.openSync(filePath, "r");
    const buffer = Buffer.alloc(64 * 1024);
    const length = fs.readSync(handle, buffer, 0, buffer.length, 0);
    const lines = buffer.toString("utf8", 0, length).split(/\r?\n/);
    for (const line of lines) {
      if (!line.trim()) continue;
      try {
        const record = JSON.parse(line);
        if (record?.type === "session") return record;
      } catch { /* the first chunk may contain a partial or non-JSON line */ }
      break;
    }
  } catch { /* unreadable sessions are excluded by the caller */ }
  finally { if (handle !== undefined) fs.closeSync(handle); }
  return null;
}

function sessionHeaderTimestamp(filePath) {
  return sessionHeader(filePath)?.timestamp ?? null;
}

function roleContract(workspace) {
  for (const filename of ["AGENTS.md", "AGENT.md", "Agent.md", "agent.md"]) {
    const candidate = path.join(workspace, filename);
    try {
      if (fs.statSync(candidate).isFile()) {
        const content = fs.readFileSync(candidate, "utf8");
        return { path: candidate, fingerprint: sha256(content), content: cleanText(content, 80_000) };
      }
    } catch { /* configured Agent can have no contract during bootstrap */ }
  }
  return { path: null, fingerprint: null, content: null };
}

function agentContext(agent) {
  const allowedTools = [...new Set([
    ...(Array.isArray(agent.tools?.allow) ? agent.tools.allow : []),
    ...(Array.isArray(agent.tools?.alsoAllow) ? agent.tools.alsoAllow : []),
  ])].filter((tool) => typeof tool === "string").sort();
  return {
    id: agent.id,
    name: cleanText(agent.name, 200) || agent.id,
    description: cleanText(agent.description, 2_000),
    model: redactValue(agent.model ?? null, "agent.model", []),
    workspace: cleanText(agent.workspace, 1_000),
    allowedTools,
    roleContract: roleContract(cleanText(agent.workspace, 1_000)),
  };
}

function runtimeSnapshot(runtime, agents) {
  const plugin = runtime.plugins?.entries?.["resident-profiles"]?.config ?? {};
  return {
    configurationSource: runtimeConfigPath,
    runtimeVersion: cleanText(runtime.meta?.lastTouchedVersion, 120) || null,
    defaults: redactValue({
      model: runtime.agents?.defaults?.model ?? null,
      thinkingDefault: runtime.agents?.defaults?.thinkingDefault ?? null,
      compaction: runtime.agents?.defaults?.compaction ?? null,
      maxConcurrent: runtime.agents?.defaults?.maxConcurrent ?? null,
      subagents: runtime.agents?.defaults?.subagents ?? null,
    }, "runtime.agents.defaults", []),
    residentPlugin: redactValue({
      stateRoot: plugin.stateRoot ?? null,
      legacyStateRoots: plugin.legacyStateRoots ?? null,
      projectAccess: plugin.projectAccess ?? null,
    }, "runtime.plugins.resident-profiles", []),
    enabledAgentRegistry: agents.map((agent) => ({
      id: agent.id,
      name: agent.agentContext.name,
      description: agent.agentContext.description,
      model: agent.agentContext.model,
      allowedTools: agent.agentContext.allowedTools,
      roleContractPath: agent.agentContext.roleContract.path,
      roleContractFingerprint: agent.agentContext.roleContract.fingerprint,
    })),
  };
}

export function readRuntime(configPath = process.env.INTEGRATION_RESIDENT_CONFIG ?? runtimeConfigPath) {
  return JSON.parse(fs.readFileSync(configPath, "utf8").replace(/^\uFEFF/, ""));
}

export function enabledFrontendAgents(runtime) {
  const configured = new Map((runtime.agents?.list ?? []).filter((entry) => entry?.id).map((entry) => [entry.id, entry]));
  const active = activeAgentProfiles(discoverAgentProfiles(runtime.agents?.list)).map((profile) => profile.id);
  const ids = [...new Set(["main", ...active])].filter((id) => configured.has(id));
  const agents = ids.map((id) => {
    const agent = configured.get(id);
    const agentRoot = typeof agent.agentDir === "string" && agent.agentDir
      ? path.dirname(agent.agentDir)
      : path.dirname(agentHomeFor(id));
    return { id, sessionDir: path.join(agentRoot, "sessions"), agentContext: agentContext(agent) };
  });
  const snapshot = runtimeSnapshot(runtime, agents);
  return agents.map((agent) => ({ ...agent, runtimeSnapshot: snapshot }));
}

export function listEnabledFrontendSessions(runtime, options = {}) {
  const minimumCreatedAt = typeof options.minimumCreatedAt === "string" ? Date.parse(options.minimumCreatedAt) : NaN;
  if (Number.isNaN(minimumCreatedAt) && options.minimumCreatedAt !== undefined) throw new Error("minimumCreatedAt must be an ISO timestamp");
  const sessions = [];
  for (const agent of enabledFrontendAgents(runtime)) {
    if (!fs.existsSync(agent.sessionDir)) continue;
    const index = sessionIndex(agent.sessionDir);
    for (const entry of fs.readdirSync(agent.sessionDir, { withFileTypes: true })) {
      if (!entry.isFile() || !SESSION_FILE.test(entry.name)) continue;
      const indexed = index.get(entry.name);
      const filePath = path.join(agent.sessionDir, entry.name);
      const header = sessionHeader(filePath);
      if (indexed?.sessionKey && EVALUATION_SESSION.test(indexed.sessionKey)) continue;
      if (isAutomationSession(indexed, header?.title)) continue;
      if (!Number.isNaN(minimumCreatedAt)) {
        const createdAt = indexed?.createdAt ?? sessionHeaderTimestamp(filePath);
        const createdMs = typeof createdAt === "string" ? Date.parse(createdAt) : NaN;
        if (Number.isNaN(createdMs) || createdMs < minimumCreatedAt) continue;
      }
      sessions.push({ agentId: agent.id, filePath, indexRecord: indexed ?? null });
    }
  }
  return sessions.sort((left, right) => left.agentId.localeCompare(right.agentId) || left.filePath.localeCompare(right.filePath));
}

function prefixFingerprint(rawLines, throughLine) {
  return sha256(rawLines.slice(0, Math.max(0, throughLine)).join("\n"));
}

function packetFromParsed(parsed, session, cursor = {}, options = {}) {
  annotateCorrectionChains(parsed.events);
  const fullFingerprint = sha256(parsed.raw);
  const previousLine = Number(cursor.lastProcessedLine ?? 0);
  const appendOnly = previousLine > 0 && previousLine <= parsed.rawLines.length
    && cursor.prefixFingerprint === prefixFingerprint(parsed.rawLines, previousLine);
  const firstChangedLine = appendOnly ? previousLine + 1 : 1;
  const changed = parsed.events.filter((event) => event.line >= firstChangedLine);
  const maxEvents = Number.isInteger(options.maxEvents) && options.maxEvents > 0 ? options.maxEvents : 0;
  const contextEvents = Number.isInteger(options.contextEvents) && options.contextEvents >= 0 ? options.contextEvents : 12;
  const changedWindow = maxEvents && changed.length > maxEvents ? changed.slice(0, maxEvents) : changed;
  const hasMore = changedWindow.length < changed.length;
  const lastProcessedLine = hasMore
    ? changedWindow.at(-1)?.line ?? previousLine
    : parsed.rawLines.length;
  const timeline = hasMore || previousLine > 0 && changed.length > 0
    ? [...parsed.events.filter((event) => event.line < firstChangedLine).slice(-contextEvents), ...changedWindow]
    : parsed.events;
  const sessionId = parsed.sessionId;
  const packet = {
    schema: SESSION_PACKET_SCHEMA,
    generatedAt: new Date().toISOString(),
    source: {
      kind: "hermes-session-jsonl",
      agentId: session.agentId,
      sessionId,
      sessionKey: parsed.sessionKey,
      sourceFile: session.filePath,
      fullContentFingerprint: fullFingerprint,
      messageCount: parsed.events.length,
      createdAt: parsed.createdAt,
    },
    agentContext: session.agentContext,
    runtimeConfiguration: session.runtimeSnapshot,
    cursor: {
      previousProcessedLine: previousLine || null,
      firstChangedLine,
      changeKind: previousLine === 0 ? "new-session" : appendOnly ? "append" : "rewritten-session",
      lastProcessedLine,
      lastProcessedMessageRef: changedWindow.at(-1)?.sourceRef ?? (previousLine ? cursor.lastProcessedMessageRef ?? null : null),
      chunked: hasMore,
    },
    // Small sessions keep the complete timeline. Large sessions use a
    // contiguous changed window plus a short continuity tail; the cursor is
    // advanced only after this window is successfully woven.
    timeline,
    changedEventRefs: changedWindow.map((event) => event.sourceRef),
    semanticContinuity: {
      beforeChanged: parsed.events.filter((event) => event.line < firstChangedLine).slice(-12).map((event) => event.sourceRef),
      correctionChains: parsed.events.filter((event) => event.correctionChain?.stage === "user-correction").map((event) => ({ id: event.correctionChain.id, sourceRef: event.sourceRef })),
    },
    extractionFocus: [
      "long-lived user facts, preferences, goals, time-bounded status and output requirements",
      "people, aliases, groups, relationships, interaction history, attitude and relationship changes",
      "projects, documents, devices, environment, permissions and capability boundaries",
      "collaboration specifications, frustration triggers, explicit corrections, correct replacement behavior and positive signals",
      "tool lessons with situation, purpose, parameter binding, preconditions, failure mechanism, correction, corrected call, result, stop condition and alternative path",
    ],
  };
  const nextCursor = {
    agentId: session.agentId,
    sessionId,
    sourceFile: session.filePath,
    sessionKey: parsed.sessionKey,
    lastProcessedLine,
    lastProcessedMessageRef: changedWindow.at(-1)?.sourceRef ?? (previousLine ? cursor.lastProcessedMessageRef ?? null : null),
    messageCount: parsed.events.length,
    // A partial chunk must not look complete on the next run, otherwise the
    // remaining tail would be silently skipped.
    fullContentFingerprint: hasMore ? null : fullFingerprint,
    prefixFingerprint: prefixFingerprint(parsed.rawLines, lastProcessedLine),
    processedAt: new Date().toISOString(),
  };
  return { packet, nextCursor, fullFingerprint, changedEventCount: changedWindow.length, hasMore, totalChangedEventCount: changed.length };
}

export function prepareSession(session, cursor = {}, options = {}) {
  const parsed = parseSessionFile(session.filePath, session.agentId, session.indexRecord);
  const fullFingerprint = sha256(parsed.raw);
  if (cursor.fullContentFingerprint === fullFingerprint) return { unchanged: true, fullFingerprint, sessionId: parsed.sessionId };
  if (!parsed.events.length) {
    const nextCursor = {
      agentId: session.agentId,
      sessionId: parsed.sessionId,
      sourceFile: session.filePath,
      sessionKey: parsed.sessionKey,
      lastProcessedLine: parsed.rawLines.length,
      lastProcessedMessageRef: null,
      messageCount: 0,
      fullContentFingerprint: fullFingerprint,
      prefixFingerprint: prefixFingerprint(parsed.rawLines, parsed.rawLines.length),
      processedAt: new Date().toISOString(),
    };
    return { unchanged: false, empty: true, fullFingerprint, sessionId: parsed.sessionId, nextCursor };
  }
  return { unchanged: false, ...packetFromParsed(parsed, session, cursor, options) };
}

function externalizeLongToolOutputs(packet, expansionDir) {
  fs.mkdirSync(expansionDir, { recursive: true });
  const expansions = [];
  for (const event of packet.timeline) {
    const defaultExpanded = event.presentation === "expanded";
    if (event.role !== "toolResult" || event.isError || defaultExpanded) continue;
    for (let index = 0; index < event.blocks.length; index += 1) {
      const block = event.blocks[index];
      const serial = typeof block.value === "string" ? block.value : JSON.stringify(block.value ?? null);
      if (serial.length <= 2_400) continue;
      const id = `${event.eventId}-block-${index + 1}`.replace(/[^A-Za-z0-9_.-]/g, "_");
      const filePath = path.join(expansionDir, `${id}.json`);
      const expansion = {
        schema: "session-weaver-expansion/v1",
        sourceRef: event.sourceRef,
        eventId: event.eventId,
        blockIndex: index,
        content: block.value,
      };
      fs.writeFileSync(filePath, `${JSON.stringify(expansion, null, 2)}\n`, "utf8");
      const digest = sha256(JSON.stringify(expansion));
      block.preview = serial.slice(0, 700);
      delete block.value;
      block.presentation = "collapsed";
      block.expand = { filePath, sha256: digest, characterCount: serial.length, sourceRef: event.sourceRef };
      expansions.push(block.expand);
    }
  }
  packet.expansions = {
    policy: "Only long successful tool output is collapsed. Errors and correction chains remain inline.",
    items: expansions,
  };
}

export function writePreparedPacket(prepared, stateRoot) {
  const packet = structuredClone(prepared.packet);
  const stamp = new Date().toISOString().replace(/[:.]/g, "-");
  const baseDir = path.join(stateRoot, "session-work-packets", stamp, packet.source.agentId);
  const expansionDir = path.join(baseDir, `${packet.source.sessionId}.expansions`);
  externalizeLongToolOutputs(packet, expansionDir);
  const packetPath = path.join(baseDir, `${packet.source.sessionId}-${prepared.fullFingerprint.slice(0, 16)}.json`);
  fs.mkdirSync(baseDir, { recursive: true });
  fs.writeFileSync(packetPath, `${JSON.stringify(packet, null, 2)}\n`, "utf8");
  return { packetPath, packet };
}

export function readCursorState(statePath) {
  try {
    const parsed = JSON.parse(fs.readFileSync(statePath, "utf8"));
    return parsed?.schema === "session-weaver-cursors/v1" ? parsed : { schema: "session-weaver-cursors/v1", sessions: {} };
  } catch {
    return { schema: "session-weaver-cursors/v1", sessions: {} };
  }
}

export function saveCursorState(statePath, state) {
  fs.mkdirSync(path.dirname(statePath), { recursive: true });
  const temporary = `${statePath}.${process.pid}.tmp`;
  fs.writeFileSync(temporary, `${JSON.stringify(state, null, 2)}\n`, "utf8");
  fs.renameSync(temporary, statePath);
}
