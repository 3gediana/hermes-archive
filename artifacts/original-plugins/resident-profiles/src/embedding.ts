import { createHash } from "node:crypto";

export type EmbeddingConfig = {
  model: string;
  baseUrl: string;
  apiKey: string;
  batchSize: number;
};

type OpenAiEmbeddingResponse = {
  data?: Array<{ index?: number; embedding?: unknown }>;
};

function configuredText(value: unknown) {
  return typeof value === "string" && value.trim() ? value.trim() : undefined;
}

/**
 * Reuse the already configured OpenAI-compatible memory embedding provider.
 * The plugin receives this at runtime, so credentials are never copied into
 * plugin files or the graph database.
 */
export function embeddingConfigFromMemorySearch(value: unknown): EmbeddingConfig | undefined {
  if (!value || typeof value !== "object" || Array.isArray(value)) return undefined;
  const config = value as Record<string, unknown>;
  const remote = config.remote && typeof config.remote === "object" && !Array.isArray(config.remote)
    ? config.remote as Record<string, unknown>
    : undefined;
  const model = configuredText(config.model);
  const baseUrl = configuredText(remote?.baseUrl)?.replace(/\/+$/, "");
  const apiKey = configuredText(remote?.apiKey);
  if (!model || !baseUrl || !apiKey) return undefined;
  return { model, baseUrl, apiKey, batchSize: 32 };
}

export function vectorHash(value: string) {
  return createHash("sha256").update(value).digest("hex");
}

export function encodeVector(vector: Float32Array) {
  return Buffer.from(vector.buffer, vector.byteOffset, vector.byteLength);
}

export function decodeVector(value: unknown) {
  const bytes = Buffer.isBuffer(value) ? value : value instanceof Uint8Array ? Buffer.from(value) : undefined;
  if (!bytes || bytes.byteLength === 0 || bytes.byteLength % Float32Array.BYTES_PER_ELEMENT !== 0) return undefined;
  return new Float32Array(bytes.buffer.slice(bytes.byteOffset, bytes.byteOffset + bytes.byteLength));
}

export function cosineSimilarity(left: Float32Array, right: Float32Array) {
  if (left.length === 0 || left.length !== right.length) return undefined;
  let dot = 0;
  let leftMagnitude = 0;
  let rightMagnitude = 0;
  for (let index = 0; index < left.length; index += 1) {
    dot += left[index] * right[index];
    leftMagnitude += left[index] * left[index];
    rightMagnitude += right[index] * right[index];
  }
  if (leftMagnitude === 0 || rightMagnitude === 0) return undefined;
  return dot / Math.sqrt(leftMagnitude * rightMagnitude);
}

export async function embedTexts(config: EmbeddingConfig, values: string[], signal?: AbortSignal) {
  if (!values.length) return [] as Float32Array[];
  const response = await fetch(`${config.baseUrl}/embeddings`, {
    method: "POST",
    headers: { Authorization: `Bearer ${config.apiKey}`, "Content-Type": "application/json" },
    body: JSON.stringify({ model: config.model, input: values }),
    signal,
  });
  if (!response.ok) throw new Error(`embedding provider returned HTTP ${response.status}`);
  const payload = await response.json() as OpenAiEmbeddingResponse;
  if (!Array.isArray(payload.data) || payload.data.length !== values.length) throw new Error("embedding provider returned an incomplete batch");
  const vectors = payload.data
    .map((entry, index) => ({ index: Number.isInteger(entry.index) ? Number(entry.index) : index, embedding: entry.embedding }))
    .sort((left, right) => left.index - right.index)
    .map((entry) => {
      if (!Array.isArray(entry.embedding) || !entry.embedding.length || entry.embedding.some((value) => typeof value !== "number" || !Number.isFinite(value))) {
        throw new Error("embedding provider returned an invalid vector");
      }
      return Float32Array.from(entry.embedding as number[]);
    });
  const dimensions = vectors[0]?.length ?? 0;
  if (!dimensions || vectors.some((vector) => vector.length !== dimensions)) throw new Error("embedding provider returned inconsistent vector dimensions");
  return vectors;
}
