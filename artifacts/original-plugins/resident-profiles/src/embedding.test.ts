import assert from "node:assert/strict";
import test from "node:test";
import { cosineSimilarity, decodeVector, embeddingConfigFromMemorySearch, encodeVector, vectorHash } from "./embedding.js";

test("embedding helpers reuse the configured memory provider without persisting credentials", () => {
  const config = embeddingConfigFromMemorySearch({
    model: "BAAI/bge-m3",
    remote: { baseUrl: "https://api.example.test/v1/", apiKey: "test-key" },
  });
  assert.deepEqual(config, { model: "BAAI/bge-m3", baseUrl: "https://api.example.test/v1", apiKey: "test-key", batchSize: 32 });
  assert.equal(embeddingConfigFromMemorySearch({ model: "BAAI/bge-m3" }), undefined);
  assert.equal(vectorHash("same graph evidence"), vectorHash("same graph evidence"));
});

test("vector storage round-trips and similarity never manufactures a relation", () => {
  const source = Float32Array.from([0.5, 0.5, 0.5]);
  const restored = decodeVector(encodeVector(source));
  assert.deepEqual([...restored ?? []], [...source]);
  assert.equal(cosineSimilarity(source, Float32Array.from([1, 1, 1])), 1);
  assert.equal(cosineSimilarity(source, Float32Array.from([1, 1])), undefined);
});
