import assert from "node:assert/strict";
import { mkdtemp, rm, symlink, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import { join, resolve } from "node:path";
import test from "node:test";
import { createDocsTools, type RunJson } from "./docs.js";

type Call = { command: string; args: string[]; options: Parameters<RunJson>[2] };

function resultText(result: unknown): string {
  const value = result as { content?: Array<{ text?: string }> };
  return value.content?.[0]?.text ?? "";
}

test("docs_read authorizes the workspace path before invoking the shared async runner", async () => {
  const workspace = await mkdtemp(join(tmpdir(), "resident-docs-workspace-"));
  try {
    const source = join(workspace, "source.pdf");
    await writeFile(source, "%PDF-test");
    const calls: Call[] = [];
    const runner: RunJson = async (command, args, options) => {
      calls.push({ command, args, options });
      return { ok: true, kind: "pdf" };
    };
    const controller = new AbortController();
    const read = createDocsTools(
      { python: "python-test" },
      { workspaceDir: workspace, fsPolicy: { workspaceOnly: true } },
      { runner, script: "docs-test.py" },
    )[0];

    const result = await read.execute("read-1", { path: source, ocr: true, max_pages: 3 }, controller.signal);

    assert.equal(calls.length, 1);
    assert.equal(calls[0].command, "python-test");
    assert.deepEqual(calls[0].args, ["docs-test.py"]);
    assert.equal(calls[0].options?.signal, controller.signal);
    assert.equal(calls[0].options?.timeoutMs, 300_000);
    assert.deepEqual(JSON.parse(calls[0].options?.input ?? ""), {
      action: "read", path: resolve(source), ocr: true, max_pages: 3,
    });
    assert.deepEqual(JSON.parse(resultText(result)), { ok: true, kind: "pdf" });
  } finally {
    await rm(workspace, { recursive: true, force: true });
  }
});

test("workspace-only docs tools reject read and write escapes before Python starts", async () => {
  const workspace = await mkdtemp(join(tmpdir(), "resident-docs-workspace-"));
  const outside = await mkdtemp(join(tmpdir(), "resident-docs-outside-"));
  try {
    const insideTemplate = join(workspace, "template.docx");
    const outsideTemplate = join(outside, "outside.docx");
    await writeFile(insideTemplate, "template");
    await writeFile(outsideTemplate, "outside");
    let calls = 0;
    const runner: RunJson = async () => { calls += 1; return { ok: true }; };
    const [read, fill] = createDocsTools(
      { python: "python-test" },
      { workspaceDir: workspace, fsPolicy: { workspaceOnly: true } },
      { runner },
    );

    const readResult = await read.execute("read-outside", { path: outsideTemplate });
    const fillResult = await fill.execute("write-outside", {
      template: insideTemplate,
      output: join(outside, "new.docx"),
      values: {},
    });

    assert.equal(calls, 0);
    assert.equal((readResult as { isError?: boolean }).isError, true);
    assert.match(resultText(readResult), /outside the agent workspace/);
    assert.equal((fillResult as { isError?: boolean }).isError, true);
    assert.match(resultText(fillResult), /outside the agent workspace/);
  } finally {
    await rm(workspace, { recursive: true, force: true });
    await rm(outside, { recursive: true, force: true });
  }
});

test("workspace-only output rejects symlink escapes and never launches Python", async (t) => {
  const workspace = await mkdtemp(join(tmpdir(), "resident-docs-workspace-"));
  const outside = await mkdtemp(join(tmpdir(), "resident-docs-outside-"));
  try {
    const template = join(workspace, "template.docx");
    const linked = join(workspace, "linked");
    await writeFile(template, "template");
    try {
      await symlink(outside, linked, "junction");
    } catch (error) {
      t.skip(`junction creation unavailable: ${String(error)}`);
      return;
    }
    let calls = 0;
    const runner: RunJson = async () => { calls += 1; return { ok: true }; };
    const fill = createDocsTools(
      { python: "python-test" },
      { workspaceDir: workspace, fsPolicy: { workspaceOnly: true } },
      { runner },
    )[1];

    const result = await fill.execute("write-symlink", {
      template,
      output: join(linked, "nested", "new.docx"),
      values: {},
    });

    assert.equal(calls, 0);
    assert.equal((result as { isError?: boolean }).isError, true);
    assert.match(resultText(result), /outside the agent workspace/);
  } finally {
    await rm(workspace, { recursive: true, force: true });
    await rm(outside, { recursive: true, force: true });
  }
});

test("docs_fill_template requires a distinct non-existing output and forwards validated paths", async () => {
  const workspace = await mkdtemp(join(tmpdir(), "resident-docs-workspace-"));
  try {
    const template = join(workspace, "template.docx");
    const existing = join(workspace, "existing.docx");
    const output = join(workspace, "nested", "filled.docx");
    await writeFile(template, "template");
    await writeFile(existing, "existing");
    const calls: Call[] = [];
    const runner: RunJson = async (command, args, options) => {
      calls.push({ command, args, options });
      return { ok: true, output };
    };
    const fill = createDocsTools(
      { python: "python-test" },
      { workspaceDir: workspace, fsPolicy: { workspaceOnly: true } },
      { runner, script: "docs-test.py" },
    )[1];

    const sameResult = await fill.execute("same", { template, output: template, values: {} });
    const existingResult = await fill.execute("existing", { template, output: existing, values: {} });
    const result = await fill.execute("fill", { template, output, values: { name: "Alice" } });

    assert.equal((sameResult as { isError?: boolean }).isError, true);
    assert.match(resultText(sameResult), /output must differ from template/);
    assert.equal((existingResult as { isError?: boolean }).isError, true);
    assert.match(resultText(existingResult), /refusing to overwrite existing output/);
    assert.equal(calls.length, 1);
    assert.equal(calls[0].options?.timeoutMs, 180_000);
    assert.deepEqual(JSON.parse(calls[0].options?.input ?? ""), {
      action: "fill", template: resolve(template), output: resolve(output), values: { name: "Alice" }, fit_text: true, min_font_pt: 8,
    });
    assert.deepEqual(JSON.parse(resultText(result)), { ok: true, output });
  } finally {
    await rm(workspace, { recursive: true, force: true });
  }
});

test("PPTX remains read-only and unsupported formats are rejected", async () => {
  const workspace = await mkdtemp(join(tmpdir(), "resident-docs-workspace-"));
  try {
    const presentation = join(workspace, "slides.pptx");
    const text = join(workspace, "notes.txt");
    await writeFile(presentation, "pptx");
    await writeFile(text, "text");
    const inputs: Array<Record<string, unknown>> = [];
    const runner: RunJson = async (_command, _args, options) => {
      inputs.push(JSON.parse(options?.input ?? ""));
      return { ok: true, kind: "pptx-read-only" };
    };
    const read = createDocsTools(
      { python: "python-test" },
      { workspaceDir: workspace, fsPolicy: { workspaceOnly: true } },
      { runner },
    )[0];

    const result = await read.execute("pptx", { path: presentation });
    const rejected = await read.execute("text", { path: text });

    assert.deepEqual(inputs, [{ action: "read", path: resolve(presentation) }]);
    assert.deepEqual(JSON.parse(resultText(result)), { ok: true, kind: "pptx-read-only" });
    assert.equal((rejected as { isError?: boolean }).isError, true);
    assert.match(resultText(rejected), /supported formats/);
  } finally {
    await rm(workspace, { recursive: true, force: true });
  }
});

test("workbook controls are validated and forwarded without enabling unbounded output", async () => {
  const workspace = await mkdtemp(join(tmpdir(), "resident-docs-workspace-"));
  try {
    const workbook = join(workspace, "records.xlsx");
    const pdf = join(workspace, "records.pdf");
    await writeFile(workbook, "xlsx");
    await writeFile(pdf, "pdf");
    const inputs: Array<Record<string, unknown>> = [];
    const runner: RunJson = async (_command, _args, options) => {
      inputs.push(JSON.parse(options?.input ?? ""));
      return { ok: true, kind: "workbook" };
    };
    const read = createDocsTools(
      { python: "python-test" },
      { workspaceDir: workspace, fsPolicy: { workspaceOnly: true } },
      { runner },
    )[0];

    const result = await read.execute("sheet", {
      path: workbook,
      sheet: "明细",
      max_rows: 250,
      max_columns: 20,
    });
    const tooManyRows = await read.execute("rows", { path: workbook, max_rows: 10_001 });
    const wrongKind = await read.execute("pdf-sheet", { path: pdf, sheet: "明细" });

    assert.deepEqual(inputs, [{
      action: "read",
      path: resolve(workbook),
      sheet: "明细",
      max_rows: 250,
      max_columns: 20,
    }]);
    assert.deepEqual(JSON.parse(resultText(result)), { ok: true, kind: "workbook" });
    assert.equal((tooManyRows as { isError?: boolean }).isError, true);
    assert.match(resultText(tooManyRows), /max_rows must be an integer between 1 and 10000/);
    assert.equal((wrongKind as { isError?: boolean }).isError, true);
    assert.match(resultText(wrongKind), /only available for XLSX\/XLSM/);
  } finally {
    await rm(workspace, { recursive: true, force: true });
  }
});

test("failed template helper removes empty output directories created by the wrapper", async () => {
  const workspace = await mkdtemp(join(tmpdir(), "resident-docs-workspace-"));
  try {
    const template = join(workspace, "template.docx");
    const firstCreated = join(workspace, "generated");
    const outputParent = join(firstCreated, "nested");
    const output = join(outputParent, "filled.docx");
    await writeFile(template, "template");
    const runner: RunJson = async () => { throw new Error("helper failed"); };
    const fill = createDocsTools(
      { python: "python-test" },
      { workspaceDir: workspace, fsPolicy: { workspaceOnly: true } },
      { runner },
    )[1];

    const result = await fill.execute("fill-failure", { template, output, values: { 姓名: "张三" } });

    assert.equal((result as { isError?: boolean }).isError, true);
    assert.match(resultText(result), /helper failed/);
    await assert.rejects(() => import("node:fs/promises").then(({ stat }) => stat(outputParent)), { code: "ENOENT" });
    await assert.rejects(() => import("node:fs/promises").then(({ stat }) => stat(firstCreated)), { code: "ENOENT" });
  } finally {
    await rm(workspace, { recursive: true, force: true });
  }
});
