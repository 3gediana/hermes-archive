"""driver.py — 夜班驱动器（clean-room 参考实现）。

忠实于 Hermes 生产版 night-production.py（6885 行）的架构规格，
但只保留通用骨架：原版的 90% 篇幅是特定环境的防御补丁，
迁移包留下的是任何人都能读懂、能跑的 10%。

一个 tick 的生命周期：
  开班检查 → 选 1 个单元 → 组装指令 → 派给工人 → 等它跑完 → 交接门控 → 下一轮

用法：
  python -m nightshift.driver --config nightshift.yaml
  python -m nightshift.driver --config nightshift.yaml --once   # 单 tick（试跑）
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
import time

from . import workflow as W
from .gate import validate as gate_validate
from .state import append_jsonl, atomic_write_json, read_json
from .workers import backoff_probe, make_worker_cmd, run_cli_worker


def load_config(path: str) -> dict:
    """轻量 yaml——只支持本包需要的扁平 key: value 与一层嵌套，
    避免拖 pyyaml 依赖。生产环境你可以换正式 yaml。"""
    cfg = {}
    try:
        import yaml  # type: ignore
        with open(path, encoding="utf-8") as f:
            return yaml.safe_load(f)
    except ImportError:
        pass
    cur = None
    with open(path, encoding="utf-8") as f:
        for line in f:
            if not line.strip() or line.strip().startswith("#"):
                continue
            if not line.startswith(" ") and ":" in line:
                k, _, v = line.partition(":")
                k = k.strip()
                v = v.strip()
                if v:
                    cfg[k] = v
                else:
                    cfg[k] = {}
                    cur = k
            elif cur and ":" in line:
                k, _, v = line.strip().partition(":")
                cfg[cur][k.strip()] = v.strip()
    return cfg


def assemble_unit_prompt(project_dir: str, stage: str, info_needs: list[str]) -> str:
    """组装单元指令：阶段契约 + 交接格式要求 + 累计需求。
    生产纪律：只讲"按格式写交接"，不替工人做判断。"""
    parts = [
        f"你是夜班工人，当前阶段: {stage}。",
        f"工作目录: {project_dir}（所有产物落在这里，用相对路径引用）",
        "",
        "## 交接契约（必须严格遵守）",
        "完工后把交接单写到 notes/handoff-staging/%s.md，十个字段一个不能少:" % stage,
        "stage / status / summary / evidence / artifacts / decisions /",
        "open_questions / next_stage_hint / info_need / spent",
        "没有内容的字段写'无'，不要留空。artifacts 里每个路径必须真实存在。",
        "",
    ]
    if info_needs:
        parts.append("## 累计信息需求（优先回应）")
        parts += [f"- {n}" for n in info_needs[-10:]]
    return "\n".join(parts)


class Driver:
    def __init__(self, cfg: dict):
        self.cfg = cfg
        self.root = os.path.abspath(cfg["research_root"])
        self.state_dir = os.path.join(self.root, "_state")
        self.unit_budget = int(cfg.get("unit_budget_sec", 90 * 60))
        self.shift_budget = int(cfg.get("shift_budget_sec", 3 * 3600))
        self.runtime = cfg.get("worker_runtime", "claude")
        self.provider_url = cfg.get("provider_probe_url", "")
        self.max_noop = int(cfg.get("noop_breaker", 3))
        os.makedirs(self.state_dir, exist_ok=True)

    def log(self, kind: str, **kw):
        append_jsonl(os.path.join(self.state_dir, "night-production.jsonl"), {"kind": kind, **kw})
        print(f"[{kind}]", json.dumps(kw, ensure_ascii=False)[:160], flush=True)

    # ── 开班检查 ──────────────────────────────────────────
    def shift_open(self) -> tuple[bool, str]:
        ctl = read_json(os.path.join(self.state_dir, "control.json"), {})
        if ctl.get("paused"):
            return False, "总控台暂停"
        if ctl.get("ended_today"):
            return False, "今晚已收工"
        return True, ""

    # ── 选单元 ────────────────────────────────────────────
    def pick_unit(self) -> tuple[str, str] | None:
        """优先级：①有 ready 阶段硬派 ②(None→统筹)。生产版还有看板/队列层，
        迁移包简化为纯 workflow 驱动——队列层照 workflow.json 加字段即可。"""
        for project in W.scan_projects(self.root):
            wf = W.load_workflow(self.root, project)
            if not wf:
                continue
            promoted = W.promote_pending(wf)
            if promoted:
                atomic_write_json(os.path.join(self.root, project, "workflow.json"), wf)
                self.log("promote", project=project, stages=promoted)
            stage = W.next_ready_stage(wf)
            if stage:
                return project, stage
        return None

    def noop_blocked(self) -> bool:
        """空转熔断：连续 noop ≥ N 次本班跳过——不硬烧模型。"""
        st = read_json(os.path.join(self.state_dir, "noop-count.json"), {"count": 0})
        return st.get("count", 0) >= self.max_noop

    def bump_noop(self, found: bool):
        path = os.path.join(self.state_dir, "noop-count.json")
        st = read_json(path, {"count": 0})
        atomic_write_json(path, {"count": 0 if found else st.get("count", 0) + 1})

    # ── 一个单元 ──────────────────────────────────────────
    def run_unit(self, project: str, stage: str) -> bool:
        project_dir = os.path.join(self.root, project)
        prompt = assemble_unit_prompt(project_dir, stage, [])
        fd, prompt_file = tempfile.mkstemp(suffix=".md", prefix="unit-")
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(prompt)
        self.log("dispatch", project=project, stage=stage)

        cmd = make_worker_cmd(self.runtime, self.cfg.get("worker_profile"))
        result = run_cli_worker(cmd, prompt_file, self.unit_budget, cwd=project_dir)
        os.unlink(prompt_file)
        self.log("worker-done", project=project, stage=stage, **result.to_dict())

        # 交接门控：草稿在哪、过不过、过则进正式位+发事件+推进 workflow
        problems = gate_validate(self.root, project, stage,
                                 self._read_draft(project_dir, stage))
        if problems:
            self.log("gate-blocked", project=project, stage=stage, problems=problems[:5])
            return False
        self.log("gate-passed", project=project, stage=stage)
        adv = W.advance(self.root, project, stage, ok=True)
        self.log("advance", project=project, **(adv or {}))
        return True

    @staticmethod
    def _read_draft(project_dir: str, stage: str) -> str:
        for cand in (os.path.join(project_dir, "notes", "handoff-staging", f"{stage}.md"),
                     os.path.join(project_dir, f"{stage}.md")):
            if os.path.exists(cand):
                return open(cand, encoding="utf-8").read()
        return ""

    # ── 主循环 ────────────────────────────────────────────
    def run(self, once: bool = False) -> int:
        ok, reason = self.shift_open()
        if not ok:
            self.log("shift-skip", reason=reason)
            return 0
        if self.provider_url and not backoff_probe(self.provider_url, retries=(10,), log=print):
            self.log("provider-down")
            return 1

        t0 = time.time()
        units_done = 0
        while time.time() - t0 < self.shift_budget:
            if self.noop_blocked():
                self.log("noop-breaker", note="连续空转达上限，本班收工")
                break
            unit = self.pick_unit()
            if not unit:
                self.bump_noop(found=False)
                self.log("noop")
                break  # 迁移包纪律：没活就退班，不等——下一个 tick 再来
            self.bump_noop(found=True)
            project, stage = unit
            self.run_unit(project, stage)
            units_done += 1
            if once:
                break
        self.log("shift-end", units=units_done, elapsed=round(time.time() - t0))
        return 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--config", required=True)
    ap.add_argument("--once", action="store_true")
    args = ap.parse_args(argv)
    cfg = load_config(args.config)
    return Driver(cfg).run(once=args.once)


if __name__ == "__main__":
    sys.exit(main())
