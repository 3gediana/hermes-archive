"""gate.py — 交接门控。

提炼自 Hermes 生产版 research-handoff-gate.py（279 行，三个月实战）。
核心思想：节点写完交接文件就触发校验，通过才放进规范位置并发布 unit.ready 事件；
不通过当场退回并列出缺什么——交接点必须有机器校验的闸门，
没有闸门的 multi-agent 就是传话游戏。

用法：
  python -m nightshift.gate --root <research_root> --project <课题> --stage <阶段id> [--auto-fill]
退出码：0 通过 / 2 校验失败 / 3 文件缺失
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys

from .state import atomic_write_json, append_jsonl, emit_event, read_json

# 十个必填字段——生产版契约。空值必须写"无"而不是留空，
# 因为"空"分不清是"没填"还是"确认无"。
REQUIRED_FIELDS = [
    "stage", "status", "summary", "evidence", "artifacts",
    "decisions", "open_questions", "next_stage_hint", "info_need", "spent",
]

STAGE_RE = re.compile(r"^#{1,3}\s*(?:\[)?\s*(stage|status|summary|evidence|artifacts|decisions|open_questions|next_stage_hint|info_need|spent)\s*(?:\])?\s*[:：]", re.I | re.M)


def parse_handoff(text: str) -> dict:
    """把交接单 markdown 解析成字段 dict。宽容格式：字段名可以用
    ## 标题或 **粗体** 或普通行内 `字段: 内容`。"""
    fields = {}
    cur, buf = None, []
    for line in text.splitlines():
        m = re.match(r"^(?:#{1,4}\s*|\*\*)?(stage|status|summary|evidence|artifacts|decisions|open_questions|next_stage_hint|info_need|spent)(?:\*\*)?\s*[:：]\s*(.*)$", line.strip(), re.I)
        if m:
            if cur:
                fields[cur] = "\n".join(buf).strip()
            cur = m.group(1).lower()
            buf = [m.group(2)] if m.group(2) else []
        elif cur:
            buf.append(line)
    if cur:
        fields[cur] = "\n".join(buf).strip()
    return fields


def validate(root: str, project: str, stage: str, text: str) -> list[str]:
    """校验交接单。返回问题清单（空 = 通过）。"""
    problems = []
    fields = parse_handoff(text)
    for f in REQUIRED_FIELDS:
        if f not in fields:
            problems.append(f"missing-field:{f}")
        elif not fields[f].strip():
            problems.append(f"empty-field:{f}（无内容请写'无'，不要留空）")
    if fields.get("stage") and stage not in fields["stage"]:
        problems.append(f"stage-mismatch: 单子里写 {fields['stage']!r}，派发的是 {stage!r}")
    # 产物存在性核验——evidence 不能只是"我跑了"，artifact 必须真实存在
    art = fields.get("artifacts", "")
    for line in art.splitlines():
        line = line.strip().strip("-* ").strip()
        if not line or line in ("无", "none", "None"):
            continue
        cand = line if os.path.isabs(line) else os.path.join(root, project, line)
        if not os.path.exists(cand):
            problems.append(f"artifact-not-found:{line[:60]}")
    return problems


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--root", required=True, help="research 根目录")
    ap.add_argument("--project", required=True)
    ap.add_argument("--stage", required=True)
    ap.add_argument("--file", default=None)
    ap.add_argument("--auto-fill", action="store_true")
    args = ap.parse_args(argv)

    proj_dir = os.path.join(args.root, args.project)
    draft = args.file or os.path.join(proj_dir, "notes", "handoff-staging", f"{args.stage}.md")
    if not os.path.exists(draft):
        alt = os.path.join(proj_dir, f"{args.stage}.md")
        draft = alt if os.path.exists(alt) else draft
    if not os.path.exists(draft):
        print(json.dumps({"ok": False, "problems": [f"draft-missing:{draft}"]}, ensure_ascii=False))
        return 3

    text = open(draft, encoding="utf-8").read()
    problems = validate(args.root, args.project, args.stage, text)
    state_dir = os.path.join(args.root, "_state")
    ledger = os.path.join(state_dir, "handoff-gate.jsonl")

    if problems:
        append_jsonl(ledger, {"project": args.project, "stage": args.stage, "ok": False, "problems": problems})
        print(json.dumps({"ok": False, "problems": problems}, ensure_ascii=False))
        return 2

    dest = os.path.join(proj_dir, "notes", "handoff", f"{args.stage}.md")
    os.makedirs(os.path.dirname(dest), exist_ok=True)
    tmp = dest + ".tmp"
    with open(draft, encoding="utf-8") as f:
        content = f.read()
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(content)
    os.replace(tmp, dest)

    append_jsonl(ledger, {"project": args.project, "stage": args.stage, "ok": True})
    emit_event(os.path.join(state_dir, "file-events"), "unit.ready",
               {"project": args.project, "stage": args.stage, "handoff": os.path.relpath(dest, args.root)})
    print(json.dumps({"ok": True, "dest": dest}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
