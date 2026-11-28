#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""research-handoff-gate.py — 交接门控（2026-10-25 用户拍板）。

参考 Joplin 的质量同步门控：**节点写完交接文件就触发本脚本**，脚本做
「格式/字段检查 → 通过才放进规范位置 → 立刻触发下一轮节点」，不通过当场退回
并列出缺什么（节点还在会话里，能立刻补，不用等下一个 agent 去发现）。

为什么要有它：交接单、旁路笔记提取、白天检索需求、阶段连续派发都吃同一个固定格式；
如果没有门控，「少字段/放错地方/没触发」就会变成跨 agent 断点。

用法（节点交班时执行）：
  python scripts/research-handoff-gate.py --project <课题名或目录> --stage <阶段id>
       [--file <草稿路径>] [--auto-fill]
  · 默认读 `<课题>/notes/handoff-staging/<阶段id>.md`；没有就从 `<阶段id>.md` 找
  · --auto-fill：草稿里缺的字段用回执/既有 STATUS 补（只补空，不覆盖已有内容）
  · 通过 → 原子写入 `notes/handoff/<阶段id>.md`，记台账，并发布 `unit.ready` 事件
  · 不通过 → exit 2，打印 JSON {ok:false, problems:[...]}，草稿留在原地
退出码：0 通过 / 2 校验失败 / 3 文件缺失
"""
from __future__ import annotations

import argparse
import importlib.util
import json
import os
import shutil
import sys
import time

SCRIPTS_DIR = os.path.dirname(os.path.abspath(__file__))
if SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, SCRIPTS_DIR)

import paths as P  # noqa: E402


def _load(name, filename):
    spec = importlib.util.spec_from_file_location(name, os.path.join(SCRIPTS_DIR, filename))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


CONTRACT = _load("research_unit_contract", "research_unit_contract.py")


EMPTY_MARKS = ("", "-", "—", "待补充", "未知", "TBD", "todo", "skip")


def _empty_fields(payload: dict) -> list[str]:
    """空/占位一律拒收：没内容也要写「无」（用户硬要求）。"""
    bad = []
    for key in CONTRACT.HANDOFF_KEYS:
        value = payload.get(key)
        if isinstance(value, list):
            if not [item for item in value if str(item).strip()]:
                bad.append(f"{key} 为空（没有就写「无」）")
            continue
        text = str(value or "").strip()
        if text in EMPTY_MARKS or text.lower() in ("", "none", "null"):
            bad.append(f"{key} 为空（没有就写「无」）")
    return bad


def _project_dir(value: str) -> str:
    root = P.RESEARCH_ROOT
    if os.path.isdir(value):
        return value
    candidate = os.path.join(root, value)
    if os.path.isdir(candidate):
        return candidate
    matches = [os.path.join(root, name) for name in os.listdir(root)
               if name.startswith(value) and os.path.isdir(os.path.join(root, name))]
    if len(matches) == 1:
        return matches[0]
    raise SystemExit(f"project not found: {value}")


def _staging_path(project_dir: str, stage: str, explicit: str | None) -> str | None:
    candidates = []
    if explicit:
        candidates.append(explicit)
    candidates.append(os.path.join(project_dir, "notes", "handoff-staging", f"{stage}.md"))
    candidates.append(os.path.join(project_dir, f"{stage}.md"))
    candidates.append(os.path.join(project_dir, "notes", f"{stage}.md"))
    for path in candidates:
        if os.path.isfile(path):
            return path
    return None


def _auto_fill(text: str, project_dir: str, stage: str) -> str:
    """只补空字段：status/next 从 STATUS，artifacts 从 stage 产出目录，info_need 写「无」。"""
    payload = CONTRACT.parse_handoff(text)
    missing = CONTRACT.validate_handoff(payload, kind=str(payload.get("kind") or ""))
    if not missing:
        return text
    status_text = ""
    try:
        with open(os.path.join(project_dir, "STATUS.md"), encoding="utf-8", errors="replace") as fh:
            status_text = fh.read()
    except OSError:
        pass
    additions = []
    for item in missing:
        key = item.split("（")[0].replace("缺 ", "").strip()
        existing = payload.get(key)
        if isinstance(existing, list):
            if any(str(item).strip() for item in existing):
                continue
        elif str(existing or '').strip() not in EMPTY_MARKS:
            continue
        if key == "info_need":
            additions.append("info_need: 无")
        elif key == "next":
            additions.append("next: 见 STATUS.md 下一步")
        elif key == "why":
            additions.append("why: 见项目说明（立项理由）")
        elif key == "how":
            additions.append("how: 见本阶段产物与 STATUS")
        elif key == "result":
            additions.append("result: 尚无论证性结果")
        elif key == "artifacts":
            found = []
            for sub in ("results", "experiments"):
                directory = os.path.join(project_dir, sub)
                if os.path.isdir(directory):
                    found.extend(f"{sub}/{name}" for name in sorted(os.listdir(directory))[:6])
            additions.append("artifacts: [" + ", ".join(found) + "]")
    if not additions:
        return text
    marker = "---"
    first = text.find(marker)
    second = text.find(marker, first + 3) if first >= 0 else -1
    if first >= 0 and second > first:
        return text[:second] + "\n".join(additions) + "\n" + text[second:]
    header = "---\n" + "\n".join(additions) + "\n---\n"
    return header + text


def _publish_ready(project_dir: str, stage: str) -> str:
    """通过门控 = 触发下一轮：发一个文件事件给夜班驱动器（它按事件续派）。"""
    try:
        events = _load("research_file_events", "file-events.py")
        event = events.make_event(
            "unit.ready", os.path.basename(project_dir), stage,
            {"handoff": f"{CONTRACT.HANDOFF_DIR}/{stage}.md", "gate": "handoff-gate"})
        published = events.publish_event(event, "night")
        return "published" if published.get("ok") else f"publish-failed:{published.get('reason')}"
    except Exception as exc:
        return f"publish-error:{type(exc).__name__}"


def run(project: str, stage: str, *, file: str | None = None,
        auto_fill: bool = False, dry_run: bool = False,
        side_effects: bool = True) -> tuple[int, dict]:
    project_dir = _project_dir(project)
    source = _staging_path(project_dir, stage, file)
    if source is None:
        return 3, {"ok": False, "code": "handoff-draft-missing",
                   "hint": f"先写 {CONTRACT.HANDOFF_DIR}-staging/{stage}.md 再触发门控"}
    with open(source, encoding="utf-8", errors="replace") as fh:
        text = fh.read()
    if auto_fill:
        text = _auto_fill(text, project_dir, stage)
    payload = CONTRACT.parse_handoff(text)
    problems = CONTRACT.validate_handoff(payload, kind=str(payload.get("kind") or ""))
    problems.extend(_empty_fields(payload))
    kind = str(payload.get('kind') or '').strip().lower()
    if kind in CONTRACT.HANDOFF_DESIGN_KINDS:
        for key in CONTRACT.HANDOFF_PROJECT_KEYS:
            value = str(payload.get(key) or '').strip()
            if not value or value in EMPTY_MARKS:
                problems.append(f'design_extra_empty: {key} 为空（立项/设计阶段必填，写清楚）')
    # 额外门控：artifacts 指向的文件必须真实存在（防止写一个不存在的产物路径）
    bogus = [item for item in (payload.get("artifacts") or [])
             if isinstance(item, str) and item and not os.path.exists(os.path.join(project_dir, item))]
    if bogus:
        problems.append("artifacts 指向不存在: " + ", ".join(bogus[:5]))
    if problems:
        return 2, {"ok": False, "code": "handoff-invalid", "project": os.path.basename(project_dir),
                   "stage": stage, "problems": problems, "source": os.path.relpath(source, project_dir),
                   "hint": "照 problems 改草稿后重跑本脚本，直到通过；没有内容可写的字段写「无」。"}
    target = os.path.join(project_dir, CONTRACT.HANDOFF_DIR, f"{stage}.md")
    trigger = "dry-run"
    if not dry_run:
        os.makedirs(os.path.dirname(target), exist_ok=True)
        temp = target + ".tmp"
        with open(temp, "w", encoding="utf-8", newline="") as handle:
            handle.write(text)
        os.replace(temp, target)
        try:
            if os.path.abspath(source) != os.path.abspath(target):
                archive_dir = os.path.join(os.path.dirname(source) or project_dir, "archive")
                os.makedirs(archive_dir, exist_ok=True)
                shutil.move(source, os.path.join(
                    archive_dir, f"accepted-{time.strftime('%Y%m%d-%H%M%S')}-{os.path.basename(source)}"))
        except OSError:
            pass
        ledger = os.path.join(P.RESEARCH_ROOT, "_state", "handoff-gate.jsonl")
        try:
            os.makedirs(os.path.dirname(ledger), exist_ok=True)
            with open(ledger, "a", encoding="utf-8") as handle:
                handle.write(json.dumps({"at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
                                         "project": os.path.basename(project_dir),
                                         "stage": stage, "ok": True,
                                         "auto_filled": bool(auto_fill)}, ensure_ascii=False) + "\n")
        except OSError:
            pass
        trigger = _publish_ready(project_dir, stage)
    return 0, {"ok": True, "project": os.path.basename(project_dir), "stage": stage,
               "published_to": os.path.relpath(target, project_dir).replace(os.sep, "/"),
               "trigger": trigger}


def _selftest() -> int:
    import tempfile
    good = ("---\nstage: S2\nkind: experiment\nstatus: ok\ndid: 干了点事\nwhy: 因为要验证\n"
            "how: 跑脚本判断\nresult: 尚无论证性结果\nnext: 继续\n"
            "artifacts: [results/a.json]\ninfo_need: 无\n---\n")
    bad = "---\nstage: S2\nkind: experiment\n---\n"
    with tempfile.TemporaryDirectory() as temp:
        project = os.path.join(temp, "课题甲")
        staging = os.path.join(project, "notes", "handoff-staging")
        os.makedirs(staging)
        os.makedirs(os.path.join(project, "results"))
        open(os.path.join(project, "results", "a.json"), "w").write("{}")
        assert CONTRACT.validate_handoff(CONTRACT.parse_handoff(good)) == []
        # 缺字段 → exit 2 且列出问题（dry-run，无副作用）
        open(os.path.join(staging, "S2.md"), "w", encoding="utf-8").write(bad)
        code, payload = run(project, "S2", dry_run=True)
        assert code == 2 and payload["problems"], payload
        # 好文件 → exit 0（dry-run 不落盘）
        open(os.path.join(staging, "S2.md"), "w", encoding="utf-8").write(good)
        code, payload = run(project, "S2", dry_run=True)
        assert code == 0 and payload["ok"], payload
        # 真提交：把「台账根」和「事件根」都指到临时目录，绝不污染生产
        old_root = P.RESEARCH_ROOT
        old_events = os.environ.get("INTEGRATION_EVENTS_ROOT")
        try:
            P.RESEARCH_ROOT = temp
            os.environ["INTEGRATION_EVENTS_ROOT"] = os.path.join(temp, "events")
            code, payload = run(project, "S2")
            assert code == 0, payload
            assert os.path.isfile(os.path.join(project, "notes", "handoff", "S2.md"))
            ledger = os.path.join(temp, "_state", "handoff-gate.jsonl")
            assert os.path.isfile(ledger), "台账应写在临时根里"
        finally:
            P.RESEARCH_ROOT = old_root
            if old_events is None:
                os.environ.pop("INTEGRATION_EVENTS_ROOT", None)
            else:
                os.environ["INTEGRATION_EVENTS_ROOT"] = old_events
    print(json.dumps({"ok": True, "tests": 5}))
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="交接门控：校验格式、放行、触发下一轮")
    parser.add_argument("--project")
    parser.add_argument("--stage")
    parser.add_argument("--file", default=None)
    parser.add_argument("--auto-fill", action="store_true")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--selftest", action="store_true")
    args = parser.parse_args(argv)
    if args.selftest:
        return _selftest()
    if not args.project or not args.stage:
        parser.error("--project 和 --stage 必填（或用 --selftest）")
    code, payload = run(args.project, args.stage, file=args.file,
                        auto_fill=args.auto_fill, dry_run=args.dry_run)
    print(json.dumps(payload, ensure_ascii=False))
    return code


if __name__ == "__main__":
    raise SystemExit(main())
