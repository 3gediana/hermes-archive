import { createHash } from "node:crypto";
import fs from "node:fs";
import path from "node:path";

const args = process.argv.slice(2);
const valueFor = (name) => {
  const index = args.indexOf(name);
  return index >= 0 ? args[index + 1] : undefined;
};
const valuesFor = (name) => args.flatMap((value, index) => value === name && args[index + 1] ? [args[index + 1]] : []);
const root = path.resolve(valueFor("--historical-root") ?? "<DATA_ROOT>");
const sourceRef = valueFor("--source-ref");
const messageIds = valuesFor("--message-id");
const output = valueFor("--output");
const before = Math.min(8, Math.max(0, Number(valueFor("--before") ?? 3)));
const after = Math.min(8, Math.max(0, Number(valueFor("--after") ?? 3)));

if (!sourceRef?.startsWith("wechat://session/")) throw new Error("currently only wechat://session source_ref is supported");
if (!messageIds.length) throw new Error("at least one --message-id is required");
if (!messageIds.every((value) => /^localId:\d+;sortSeq:\d+;ordinal:\d+$/.test(value))) throw new Error("message-id must use the historical localId;sortSeq;ordinal format");
if (output && !path.resolve(output).toLowerCase().startsWith(path.resolve("<DATA_ROOT>").toLowerCase())) throw new Error("evidence packets must be written under <DATA_ROOT>");

const inputDir = path.join(root, "l1-social", "input", "wechat_direct");
if (!fs.existsSync(inputDir)) throw new Error(`historical WeChat input directory is missing: ${inputDir}`);
let record;
let sourceFile;
for (const name of fs.readdirSync(inputDir).filter((entry) => entry.endsWith(".jsonl")).sort()) {
  const candidate = path.join(inputDir, name);
  for (const line of fs.readFileSync(candidate, "utf8").split(/\r?\n/)) {
    if (!line.trim()) continue;
    const parsed = JSON.parse(line);
    if (parsed.sourceRef === sourceRef) {
      record = parsed;
      sourceFile = candidate;
      break;
    }
  }
  if (record) break;
}
if (!record) throw new Error(`historical source_ref was not found in L1-social input: ${sourceRef}`);

const indexes = messageIds.map((messageId) => record.messages.findIndex((message) => message.messageId === messageId));
if (indexes.some((index) => index < 0)) throw new Error("at least one requested message is absent from the historical source slice");
const selected = new Map();
for (const index of indexes) {
  for (let cursor = Math.max(0, index - before); cursor <= Math.min(record.messages.length - 1, index + after); cursor += 1) {
    const message = record.messages[cursor];
    selected.set(message.messageId, {
      messageId: message.messageId, timestamp: message.timestamp, timestampUnix: message.timestampUnix,
      authorRole: message.authorRole, messageType: message.messageType, text: message.text,
      evidenceEligible: Boolean(message.evidenceEligible), contextOnly: Boolean(message.contextOnly),
      selectedAsEvidence: messageIds.includes(message.messageId),
    });
  }
}
const messages = [...selected.values()].sort((left, right) => left.timestampUnix - right.timestampUnix || left.messageId.localeCompare(right.messageId));
const packet = {
  schema: "historical-evidence-packet/v1",
  generatedAt: new Date().toISOString(),
  source: {
    kind: "historical_l1_input", source: record.source, sourceRef: record.sourceRef, sessionId: record.sessionId,
    recordId: record.recordId, sourceFile: path.relative(root, sourceFile).replace(/\\/g, "/"),
    temporalStatus: "historical_evidence_not_current_state",
    currentArchiveAvailability: "unknown_or_not_present; this packet does not claim current chat coverage",
  },
  requestedEvidence: messageIds,
  window: { before, after, totalMessages: messages.length },
  messages,
  constraints: "This is a bounded historical evidence window. It may support narrow L1 statements only. Do not infer an identity, personality, present state, external action, or broad relationship from omitted context.",
};
packet.digest = createHash("sha256").update(JSON.stringify(packet)).digest("hex");
if (output) {
  fs.mkdirSync(path.dirname(path.resolve(output)), { recursive: true });
  fs.writeFileSync(path.resolve(output), `${JSON.stringify(packet, null, 2)}\n`, "utf8");
  process.stdout.write(`${JSON.stringify({ status: "written", output: path.resolve(output), source: packet.source, requestedEvidence: messageIds, messageCount: messages.length, digest: packet.digest })}\n`);
} else {
  process.stdout.write(`${JSON.stringify(packet)}\n`);
}
