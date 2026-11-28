import assert from "node:assert/strict";
import test from "node:test";
import { runJson, runProcess } from "./runtime.js";

test("runJson parses structured helper output asynchronously", async () => {
  const result = await runJson(process.execPath, ["-e", "process.stdout.write(JSON.stringify({ok:true,value:7}))"]);
  assert.deepEqual(result, { ok: true, value: 7 });
});

test("runJson fails closed on successful but unstructured helper output", async () => {
  await assert.rejects(
    runJson(process.execPath, ["-e", "process.stdout.write('not-json')"]),
    /invalid JSON/,
  );
});

test("runProcess enforces timeouts", async () => {
  await assert.rejects(
    runProcess(process.execPath, ["-e", "setTimeout(() => {}, 5000)"], { timeoutMs: 50 }),
    /timed out/,
  );
});
