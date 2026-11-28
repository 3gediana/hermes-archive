import { spawn, type ChildProcessWithoutNullStreams } from "node:child_process";

export type ProcessOptions = {
  cwd?: string;
  input?: string;
  timeoutMs?: number;
  signal?: AbortSignal;
  maxOutputBytes?: number;
};

export type ProcessResult = {
  stdout: string;
  stderr: string;
  status: number;
};

function killTree(child: ChildProcessWithoutNullStreams) {
  if (!child.pid) return;
  if (process.platform === "win32") {
    const killer = spawn("taskkill", ["/pid", String(child.pid), "/T", "/F"], {
      windowsHide: true,
      stdio: "ignore",
    });
    killer.unref();
  } else {
    child.kill("SIGKILL");
  }
}

/**
 * Run a local helper without blocking the Gateway event loop.
 * The helper is deliberately small and injectable callers can mock it in tests.
 */
export function runProcess(command: string, args: string[], options: ProcessOptions = {}): Promise<ProcessResult> {
  const timeoutMs = options.timeoutMs ?? 120_000;
  const maxOutputBytes = options.maxOutputBytes ?? 16 * 1024 * 1024;
  return new Promise((resolve, reject) => {
    const child = spawn(command, args, {
      cwd: options.cwd,
      windowsHide: true,
      stdio: ["pipe", "pipe", "pipe"],
    });
    let stdout = "";
    let stderr = "";
    let settled = false;
    let timedOut = false;
    let aborted = false;
    const timer = setTimeout(() => {
      timedOut = true;
      killTree(child);
    }, timeoutMs);
    const finish = (error?: Error, status = child.exitCode ?? -1) => {
      if (settled) return;
      settled = true;
      clearTimeout(timer);
      if (error) reject(error);
      else resolve({ stdout, stderr, status });
    };
    const onAbort = () => {
      aborted = true;
      killTree(child);
    };
    if (options.signal) {
      if (options.signal.aborted) onAbort();
      else options.signal.addEventListener("abort", onAbort, { once: true });
    }
    const append = (kind: "stdout" | "stderr", chunk: Buffer) => {
      const next = kind === "stdout" ? stdout + chunk.toString("utf8") : stderr + chunk.toString("utf8");
      if (Buffer.byteLength(next, "utf8") > maxOutputBytes) {
        killTree(child);
        finish(new Error(`${command} exceeded the ${maxOutputBytes}-byte output limit`));
        return;
      }
      if (kind === "stdout") stdout = next;
      else stderr = next;
    };
    child.stdout.on("data", (chunk: Buffer) => append("stdout", chunk));
    child.stderr.on("data", (chunk: Buffer) => append("stderr", chunk));
    child.once("error", (error) => finish(error));
    child.once("close", (status) => {
      if (timedOut) return finish(new Error(`${command} timed out after ${timeoutMs}ms`));
      if (aborted) return finish(new Error(`${command} was aborted`));
      finish(undefined, status ?? -1);
    });
    if (options.input !== undefined) child.stdin.end(options.input);
    else child.stdin.end();
  });
}

export async function runJson(command: string, args: string[], options: ProcessOptions = {}): Promise<unknown> {
  const result = await runProcess(command, args, options);
  const stdout = result.stdout.trim();
  const stderr = result.stderr.trim();
  if (result.status !== 0) throw new Error(stderr || stdout || `${command} exited ${result.status}`);
  if (!stdout) return { ok: true };
  try { return JSON.parse(stdout); }
  catch { throw new Error(`${command} returned invalid JSON; refusing to treat unstructured output as success`); }
}
