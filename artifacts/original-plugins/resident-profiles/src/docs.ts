import * as fs from "node:fs";
import * as path from "node:path";
import type { OpenClawPluginToolContext } from "openclaw/plugin-sdk/plugin-entry";
import { runJson, type ProcessOptions } from "./runtime.js";
import { Type, ok, requireNewOutput, requireReadableFile, wrap } from "./tooling.js";

const DOCS_SCRIPT = "<DATA_ROOT>";
const MAX_OUTPUT_BYTES = 16 * 1024 * 1024;
const READ_TIMEOUT_MS = 300_000;
const FILL_TIMEOUT_MS = 180_000;
const READABLE_SUFFIXES = new Set([".docx", ".xlsx", ".xlsm", ".pptx", ".pdf"]);

export type RunJson = (
  command: string,
  args: string[],
  options?: ProcessOptions,
) => Promise<unknown>;

export type DocsConfig = {
  python: string;
  memorySearch?: { provider?: string; remote?: { baseUrl?: string; apiKey?: string } };
};

export type DocsDependencies = {
  runner?: RunJson;
  script?: string;
};

export type DocsTool = {
  name: string;
  label: string;
  description: string;
  parameters: Record<string, unknown>;
  execute(toolCallId: string, params: Record<string, unknown>, signal?: AbortSignal): Promise<unknown>;
};

function requiredString(value: unknown, name: string): string {
  if (typeof value !== "string" || !value.trim()) throw new Error(`${name} must be a non-empty string`);
  return value;
}

function assertReadableSuffix(file: string): void {
  if (!READABLE_SUFFIXES.has(path.extname(file).toLowerCase())) {
    throw new Error("supported formats: DOCX, XLSX/XLSM, PPTX, PDF");
  }
}

function assertDocx(file: string, name: string): void {
  if (path.extname(file).toLowerCase() !== ".docx") throw new Error(`${name} must be a DOCX file`);
}

function samePath(left: string, right: string): boolean {
  const normalize = (value: string) => path.resolve(value).replace(/[\\/]+$/, "").toLowerCase();
  return normalize(left) === normalize(right);
}

function missingOutputDirectories(input: string): string[] {
  const expanded = input.replace(/^~(?=$|[\\/])/, process.env.USERPROFILE || "");
  const missing: string[] = [];
  let current = path.dirname(path.resolve(expanded));
  while (!fs.existsSync(current)) {
    missing.push(current);
    const parent = path.dirname(current);
    if (parent === current) break;
    current = parent;
  }
  return missing;
}

function removeEmptyDirectories(directories: string[]): void {
  for (const directory of directories) {
    try { fs.rmdirSync(directory); }
    catch (error: any) {
      if (error?.code === "ENOENT") continue;
      break;
    }
  }
}

function stringValues(value: unknown): Record<string, string> {
  if (!value || typeof value !== "object" || Array.isArray(value)) throw new Error("values must be an object");
  const result: Record<string, string> = {};
  for (const [key, item] of Object.entries(value)) {
    if (typeof item !== "string") throw new Error(`template value ${key} must be a string`);
    result[key] = item;
  }
  return result;
}

export function createDocsTools(
  config: DocsConfig,
  context: OpenClawPluginToolContext,
  dependencies: DocsDependencies = {},
): DocsTool[] {
  const runner = dependencies.runner ?? runJson;
  const script = dependencies.script ?? DOCS_SCRIPT;

  const read = wrap({
    name: "docs_read",
    label: "Read office document",
    description: "Read DOCX, XLSX/XLSM, PPTX, or PDF. Workbook rows are bounded (default 1000 rows x 100 columns per sheet) and can target one sheet. Scanned PDF pages fall back to OCR when extracted text is sparse: a vision-model API (SiliconFlow PaddleOCR-VL) is used first and local RapidOCR only if the API is unavailable. PPTX is strictly read-only.",
    parameters: Type.Object({
      path: Type.String({ minLength: 1 }),
      ocr: Type.Optional(Type.Boolean()),
      max_pages: Type.Optional(Type.Integer({ minimum: 1, maximum: 1000 })),
      sheet: Type.Optional(Type.String({ minLength: 1 })),
      max_rows: Type.Optional(Type.Integer({ minimum: 1, maximum: 10000 })),
      max_columns: Type.Optional(Type.Integer({ minimum: 1, maximum: 1000 })),
    }),
    async execute(_id: string, params: Record<string, unknown>, signal?: AbortSignal) {
      const file = requireReadableFile(requiredString(params.path, "path"), context);
      assertReadableSuffix(file);
      const request: Record<string, unknown> = { action: "read", path: file };
      const memorySearch = config.memorySearch as { provider?: string; remote?: { baseUrl?: string; apiKey?: string } } | undefined;
      if (memorySearch?.remote?.apiKey) {
        request.ocr_api = { model: "PaddlePaddle/PaddleOCR-VL-1.5", base_url: memorySearch.remote.baseUrl, api_key: memorySearch.remote.apiKey };
      }
      if (params.ocr !== undefined) {
        if (typeof params.ocr !== "boolean") throw new Error("ocr must be a boolean");
        request.ocr = params.ocr;
      }
      if (params.max_pages !== undefined) {
        if (!Number.isInteger(params.max_pages) || Number(params.max_pages) < 1 || Number(params.max_pages) > 1000) {
          throw new Error("max_pages must be an integer between 1 and 1000");
        }
        request.max_pages = params.max_pages;
      }
      const isWorkbook = [".xlsx", ".xlsm"].includes(path.extname(file).toLowerCase());
      if (!isWorkbook && [params.sheet, params.max_rows, params.max_columns].some((value) => value !== undefined)) {
        throw new Error("sheet, max_rows, and max_columns are only available for XLSX/XLSM files");
      }
      if (params.sheet !== undefined) request.sheet = requiredString(params.sheet, "sheet");
      if (params.max_rows !== undefined) {
        if (!Number.isInteger(params.max_rows) || Number(params.max_rows) < 1 || Number(params.max_rows) > 10_000) {
          throw new Error("max_rows must be an integer between 1 and 10000");
        }
        request.max_rows = params.max_rows;
      }
      if (params.max_columns !== undefined) {
        if (!Number.isInteger(params.max_columns) || Number(params.max_columns) < 1 || Number(params.max_columns) > 1_000) {
          throw new Error("max_columns must be an integer between 1 and 1000");
        }
        request.max_columns = params.max_columns;
      }
      return ok(await runner(config.python, [script], {
        input: JSON.stringify(request),
        timeoutMs: READ_TIMEOUT_MS,
        maxOutputBytes: MAX_OUTPUT_BYTES,
        signal,
      }));
    },
  }) as DocsTool;

  const inspect = wrap({
    name: "docs_inspect_template",
    label: "Inspect DOCX form fields",
    description: "Read-only DOCX form inspection. Lists placeholders, content controls, merge fields, and conservative label-after-colon blank lines such as '姓名：____'. Use these exact keys before filling; it never edits the template.",
    parameters: Type.Object({
      path: Type.String({ minLength: 1 }),
    }),
    async execute(_id: string, params: Record<string, unknown>, signal?: AbortSignal) {
      const file = requireReadableFile(requiredString(params.path, "path"), context);
      assertDocx(file, "path");
      return ok(await runner(config.python, [script], {
        input: JSON.stringify({ action: "read", path: file, inspect_template: true }),
        timeoutMs: READ_TIMEOUT_MS,
        maxOutputBytes: MAX_OUTPUT_BYTES,
        signal,
      }));
    },
  }) as DocsTool;

  const fill = wrap({
    name: "docs_fill_template",
    label: "Fill DOCX template",
    description: "Fill a DOCX template while preserving unaffected run formatting. Supports split placeholders, hyperlinks, tables, headers/footers, fields, content controls, and exact label-after-colon blank lines. Automatically fits overlong blank-line values down to a bounded minimum and returns a layout audit; visual rendering is never claimed unless separately verified.",
    parameters: Type.Object({
      template: Type.String({ minLength: 1 }),
      output: Type.String({ minLength: 1 }),
      values: Type.Record(Type.String(), Type.String()),
      fit_text: Type.Optional(Type.Boolean()),
      min_font_pt: Type.Optional(Type.Number({ minimum: 6, maximum: 14 })),
    }),
    async execute(_id: string, params: Record<string, unknown>, signal?: AbortSignal) {
      const template = requireReadableFile(requiredString(params.template, "template"), context);
      const outputInput = requiredString(params.output, "output");
      assertDocx(template, "template");
      assertDocx(outputInput, "output");
      if (samePath(template, outputInput)) throw new Error("output must differ from template");
      const values = stringValues(params.values);
      if (params.fit_text !== undefined && typeof params.fit_text !== "boolean") throw new Error("fit_text must be a boolean");
      if (params.min_font_pt !== undefined && (typeof params.min_font_pt !== "number" || params.min_font_pt < 6 || params.min_font_pt > 14)) {
        throw new Error("min_font_pt must be a number between 6 and 14");
      }
      const missingDirectories = missingOutputDirectories(outputInput);
      const output = requireNewOutput(outputInput, context);
      try {
        return ok(await runner(config.python, [script], {
          input: JSON.stringify({
            action: "fill", template, output, values,
            fit_text: params.fit_text === undefined ? true : params.fit_text,
            min_font_pt: params.min_font_pt === undefined ? 8 : params.min_font_pt,
          }),
          timeoutMs: FILL_TIMEOUT_MS,
          maxOutputBytes: MAX_OUTPUT_BYTES,
          signal,
        }));
      } catch (error) {
        removeEmptyDirectories(missingDirectories);
        throw error;
      }
    },
  }) as DocsTool;

  // Keep the original read/fill order for callers that use the domain tool
  // list positionally; template inspection is an additive third tool.
  return [read, fill, inspect];
}
