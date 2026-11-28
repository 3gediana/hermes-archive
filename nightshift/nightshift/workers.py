"""workers.py — agent 运行时适配层。

夜班驱动器不关心工人是什么——只要是"给个 prompt 文件，跑完退出"的 CLI。
适配器模式让你插任何 agent runtime：claude code / codex / aider / hermes / 自研。

生产版教训：
  - 等待方式用行内排空 + proc.wait，**不硬杀**，到顶就 detach——
    工人写到一半被杀 = 交接单残缺 = 门控必退 = 白烧
  - provider 探活失败走退避（1/3/5/7 分钟），不整班退让
"""
from __future__ import annotations

import json
import subprocess
import sys
import time


class WorkerResult:
    def __init__(self, ok: bool, reason: str = "", elapsed: float = 0.0, detached: bool = False):
        self.ok = ok
        self.reason = reason
        self.elapsed = elapsed
        self.detached = detached

    def to_dict(self):
        return {"ok": self.ok, "reason": self.reason, "elapsed": round(self.elapsed, 1), "detached": self.detached}


def run_cli_worker(cmd_template: list[str], prompt_file: str, timeout_sec: int,
                   env: dict | None = None, cwd: str | None = None) -> WorkerResult:
    """通用 CLI 工人：模板命令里 {prompt_file} 会被替换。
    例：["claude", "-p", "{prompt_file}", "--dangerously-skip-permissions"]
    到顶不硬杀——detach 让它跑完，状态留给下一个 tick 判断。"""
    cmd = [part.replace("{prompt_file}", prompt_file) for part in cmd_template]
    t0 = time.time()
    try:
        proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                env=env, cwd=cwd)
    except (OSError, FileNotFoundError) as exc:
        return WorkerResult(False, f"spawn-failed:{exc}")
    try:
        proc.wait(timeout=timeout_sec)
        elapsed = time.time() - t0
        if proc.returncode == 0:
            return WorkerResult(True, elapsed=elapsed)
        return WorkerResult(False, f"exit-{proc.returncode}", elapsed)
    except subprocess.TimeoutExpired:
        # 生产纪律：不杀。它还在写文件，杀了更糟。标记 detach 让门控自己判断交接单。
        return WorkerResult(False, "timeout-detached", time.time() - t0, detached=True)


def probe_endpoint(url: str, timeout: float = 8.0) -> bool:
    """provider 通道探测：任何 HTTP 应答都算活着（哪怕 4xx——说明通道通）。"""
    import urllib.request
    import urllib.error
    try:
        urllib.request.urlopen(url, timeout=timeout)
        return True
    except urllib.error.HTTPError:
        return True
    except Exception:
        return False


def backoff_probe(url: str, retries: tuple = (60, 180, 300, 420), log=print) -> bool:
    """退避型心跳重试。失败不退让整班——这是生产版用事故换来的纪律。"""
    if probe_endpoint(url):
        return True
    for wait in retries:
        log(f"[probe] 通道未通，{wait}s 后重试")
        time.sleep(wait)
        if probe_endpoint(url):
            return True
    return False


def make_worker_cmd(runtime: str, profile: str | None = None) -> list[str]:
    """内置几款运行时的命令模板。{prompt_file} 占位符会被替换。"""
    templates = {
        # claude code CLI：打印模式跑文件
        "claude": ["claude", "-p", "{prompt_file}", "--dangerously-skip-permissions"],
        # codex CLI
        "codex": ["codex", "exec", "{prompt_file}"],
        # hermes oneshot（原生生态）
        "hermes": ["hermes", "--profile", profile or "main", "oneshot", "--file", "{prompt_file}"],
        # aider 非交互
        "aider": ["aider", "--message-file", "{prompt_file}", "--yes", "--no-auto-commits"],
    }
    return templates.get(runtime, templates["claude"])
