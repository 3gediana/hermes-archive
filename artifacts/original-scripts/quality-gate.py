#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Deterministic candidate gates, delivery evidence cards and feedback ledger."""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
from pathlib import Path
from typing import Any

SCHEMA = "research-quality-gate/v1"
LEDGER_SCHEMA = "research-learning-ledger/v1"
REVIEW_SCHEMA = "research-night-quality-review/v1"
SCORE_ALIASES = {
    "importance": "I", "novelty": "N", "frontier_connection": "F",
    "deliverable_2_3d": "D", "failure_information_gain": "V",
    "non_reproduction": "R",
}
SCORE_FIELDS = tuple(SCORE_ALIASES)
ERROR_CATEGORIES = {
    "tool", "data", "math", "experiment_design", "oom", "resource_use",
    "idle", "quality", "delivery",
}
STAGE_LABELS = {
    "hypothesis": "提出假设", "literature": "查阅文献", "literature_scan": "查阅文献",
    "screening": "选题核验", "candidate": "筛选候选", "design": "设计实验",
    "experiment": "运行实验", "parallel_experiment": "并行实验", "analysis": "分析结果",
    "verification_batch": "复核结果", "verify": "复核结果", "proof": "数学推导",
    "proof_check": "核验推导", "packaging": "整理交付", "writer": "整理结论",
    "write": "整理结论", "publish": "发布交付", "wrap": "窗口收尾",
    "orchestrate": "组合统筹", "portfolio": "组合统筹", "continuation": "续接工作",
    "stopped": "已停止", "completed": "已完成", "blocked": "暂时受阻", "ready": "准备推进",
}


def _text(value: Any) -> str:
    return str(value or "").strip()


def _number(value: Any, default: float = 0.0) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


_DELIVERY_WINDOW_KEYS = ("repository", "repo", "delivery", "delivery_window", "window")
_LONG_WINDOW_TOKENS = ("week", "周", "month", "月")


def _delivery_window_text(candidate: dict[str, Any]) -> str:
    """交付窗口文本：字符串原样返回；结构体取仓库产出窗口（repository 等键）。

    2026-11-01 实证（topic-proposal 13:05 topic_contract 失败，raw 14209B
    在盘）：选题官把 estimated_effort 写成结构体 {pilot, repository,
    formal_validation, compute}，旧逻辑 str(dict) 摊平后做子串匹配，
    formal_validation 的「1-2周」把交付窗口只有 5-8 天的候选误杀。合同
    两侧（提示词明示该结构、闸门按 repository 键检查）由此对齐。结构体
    里认不出交付键时保守拼回全部字符串值——宁可误报，不漏过真超长窗。
    """
    effort = candidate.get("estimated_effort")
    if isinstance(effort, dict):
        for key in _DELIVERY_WINDOW_KEYS:
            value = effort.get(key)
            if isinstance(value, str) and value.strip():
                return value
        return " ".join(str(v) for v in effort.values() if isinstance(v, str))
    return _text(effort) or _text(candidate.get("delivery_window"))


def score_candidate(candidate: dict[str, Any]) -> dict[str, Any]:
    """Score six evidence-backed dimensions, each 0..5; direction is a signal only."""
    raw = candidate.get("quality_score") if isinstance(candidate.get("quality_score"), dict) else {}
    scores = {
        field: max(0.0, min(5.0, _number(raw.get(field, raw.get(code)), 0.0)))
        for field, code in SCORE_ALIASES.items()
    }
    missing = [field for field, code in SCORE_ALIASES.items() if field not in raw and code not in raw]
    total = round(sum(scores.values()), 2)
    failures: list[str] = []
    if missing:
        failures.append("评分缺项：" + ",".join(SCORE_ALIASES[field] for field in missing))
    if any(scores[field] < 2 for field in SCORE_FIELDS):
        failures.append("每个维度至少 2/5")
    if total < 21:
        failures.append("总分至少 21/30")
    effort = _delivery_window_text(candidate).lower()
    if any(token in effort for token in _LONG_WINDOW_TOKENS):
        failures.append("交付窗口须为 2–3 天以内")
    if not _text(candidate.get("validation_path")):
        failures.append("缺少首个可验证路径")
    closest = candidate.get("closest_work")
    if not isinstance(closest, list) or len(closest) < 2:
        failures.append("至少列出两项近邻工作")
    return {
        "schema": SCHEMA, "scores": scores,
        "dimension_codes": {SCORE_ALIASES[key]: value for key, value in scores.items()},
        "total": total, "max": 30, "missing": missing,
        "user_direction_signal": bool(candidate.get("user_direction_signal")),
        "eligible": not failures, "gate": "pass" if not failures else "screening",
        "reasons": failures,
    }


def validate_candidate(candidate: Any) -> dict[str, Any]:
    if not isinstance(candidate, dict):
        return {"schema": SCHEMA, "eligible": False, "gate": "screening", "reasons": ["候选不是对象"]}
    result = score_candidate(candidate)
    candidate["quality_gate"] = result
    return result


def translate_stage(stage: Any) -> str:
    value = _text(stage).lower()
    return STAGE_LABELS.get(value, value or "当前步骤")


def user_summary(payload: dict[str, Any], *, stage: Any = "") -> dict[str, str]:
    """Create stable plain-language fields for a unit/project sidecar."""
    return {
        "plain_summary": _text(payload.get("plain_summary") or payload.get("summary") or payload.get("did")) or "这一步的研究说明尚未补齐。",
        "why_this": _text(payload.get("why_this") or payload.get("why_it_matters") or payload.get("why")) or "需要说明为什么值得做。",
        "what_to_watch": _text(payload.get("what_to_watch") or payload.get("acceptance_criteria") or payload.get("result")) or "记录可核验的结果或失败条件。",
        "next_after_this": _text(payload.get("next_after_this") or payload.get("next")) or "根据证据决定继续、重设计、转向或停止。",
        "stage_zh": translate_stage(stage or payload.get("stage") or payload.get("kind")),
    }


def write_summary_sidecar(directory: str | os.PathLike, payload: dict[str, Any], *, stage: Any = "") -> Path:
    root = Path(directory)
    root.mkdir(parents=True, exist_ok=True)
    path = root / "quality-summary.json"
    value = {"schema": "research-user-summary/v1",
             "updated_at": dt.datetime.now().astimezone().isoformat(timespec="seconds"),
             **user_summary(payload, stage=stage)}
    temp = path.with_suffix(".json.tmp")
    temp.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(temp, path)
    return path


def delivery_evidence_card(payload: dict[str, Any]) -> dict[str, Any]:
    """Normalize the user-facing evidence/claim/exclusion/next-step card."""
    return {
        "schema": "research-delivery-evidence-card/v1",
        "claim": _text(payload.get("claim") or payload.get("verdict")) or "尚无已确认结论",
        "evidence": payload.get("evidence") or payload.get("evidence_files") or payload.get("result_files") or [],
        "excluded": payload.get("excluded") or payload.get("what_was_ruled_out") or [],
        "next_step": _text(payload.get("next_step") or payload.get("next_after_this") or payload.get("next")),
        "stop_reason": _text(payload.get("stop_reason") or payload.get("stop_if_not_novel")),
    }


def _ledger_path(root: str | os.PathLike | None = None) -> Path:
    base = Path(root or os.environ.get("RESEARCH_ROOT", "."))
    return base / "_state" / "learning-ledger.jsonl"


def append_learning(error_category: str, correction: str, *, evidence: str = "",
                    project: str = "", stage: str = "", root: str | os.PathLike | None = None,
                    source: str = "quality-gate") -> dict[str, Any]:
    category = _text(error_category).lower().replace(" ", "_")
    if category not in ERROR_CATEGORIES:
        raise ValueError(f"error_category must be one of {sorted(ERROR_CATEGORIES)}")
    correction = _text(correction)
    if not correction:
        raise ValueError("correction is required")
    row = {
        "schema": LEDGER_SCHEMA, "at": dt.datetime.now().astimezone().isoformat(timespec="seconds"),
        "error_category": category, "correction": correction[:2000],
        "evidence": _text(evidence)[:2000], "project": _text(project),
        "stage": _text(stage), "source": _text(source) or "quality-gate",
    }
    path = _ledger_path(root)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8", newline="") as handle:
        handle.write(json.dumps(row, ensure_ascii=False) + "\n")
    return row


def read_learning(root: str | os.PathLike | None = None, limit: int = 200) -> list[dict[str, Any]]:
    try:
        lines = _ledger_path(root).read_text(encoding="utf-8", errors="replace").splitlines()[-limit:]
    except OSError:
        return []
    output = []
    for line in lines:
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict) and row.get("schema") == LEDGER_SCHEMA:
            output.append(row)
    return output


def coordinator_learning_digest(root: str | os.PathLike | None = None, limit: int = 20) -> list[str]:
    rows = read_learning(root, max(limit * 4, 80))
    counts: dict[str, int] = {}
    latest: dict[str, str] = {}
    for row in rows:
        category = _text(row.get("error_category"))
        counts[category] = counts.get(category, 0) + 1
        latest[category] = _text(row.get("correction"))
    return [f"{key}: {counts[key]} 次；最近修正：{latest[key]}" for key in sorted(counts)][:limit]


def _read_json(path: Path) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _negative_status(text: str, workflow: dict[str, Any]) -> bool:
    """Distinguish scientific negative/stop from one failed implementation stage."""
    lowered = text.lower()
    if any(token in lowered for token in ("falsified", "负结果", "未获支持", "screening-negative", "停止理由")):
        return True
    top_status = _text(workflow.get("status")).lower()
    if top_status in {"stopped", "archived", "screening-negative", "falsified"}:
        return True
    if _text(workflow.get("verdict")).lower() in {"falsified", "negative", "stopped"}:
        return True
    for stage in workflow.get("stages") or []:
        if not isinstance(stage, dict):
            continue
        result = stage.get("result") if isinstance(stage.get("result"), dict) else {}
        if _text(result.get("verdict")).lower() == "falsified":
            return True
    return False


def nightly_review(root: str | os.PathLike, *, date: str = "") -> dict[str, Any]:
    """Write a deterministic nightly report; negative outcomes need README, exclusions and next/stop."""
    base = Path(root)
    state = base / "_state"
    projects = []
    for folder in sorted(base.iterdir()) if base.is_dir() else []:
        if not folder.is_dir() or folder.name.startswith(("_", ".")):
            continue
        workflow = _read_json(folder / "workflow.json") or {}
        status_path = folder / "STATUS.md"
        status = status_path.read_text(encoding="utf-8", errors="replace") if status_path.is_file() else ""
        if not workflow and not status:
            continue
        negative = _negative_status(status, workflow)
        missing: list[str] = []
        if negative:
            readmes = [path for path in folder.rglob("README.md") if path.is_file()]
            note_files = [path for path in (folder / "notes").rglob("*") if path.is_file()] if (folder / "notes").is_dir() else []
            corpus = status + " " + " ".join(path.read_text(encoding="utf-8", errors="replace") for path in readmes + note_files)
            if not readmes:
                missing.append("README.md")
            if not any(path.name.lower() in {"retro.md", "failure-patterns.md", "negative-corner.md"} for path in note_files):
                missing.append("RETRO.md/FAILURE-PATTERNS.md")
            if not any(token in corpus.lower() for token in ("排除项", "排除", "ruled out", "ruled_out")):
                missing.append("README/RETRO 排除项")
            if not any(token in corpus.lower() for token in ("下一步", "停止理由", "stop reason", "next step", "停止")):
                missing.append("下一步或停止理由")
        projects.append({"project": folder.name, "negative": negative, "missing": missing,
                         "status": "pass" if not missing else "fail"})
    review_date = date or dt.datetime.now().astimezone().date().isoformat()
    result = {"schema": REVIEW_SCHEMA, "date": review_date,
              "created_at": dt.datetime.now().astimezone().isoformat(timespec="seconds"),
              "projects": projects, "learning": coordinator_learning_digest(base)}
    state.mkdir(parents=True, exist_ok=True)
    path = state / f"night-quality-review-{review_date}.json"
    temp = path.with_suffix(".json.tmp")
    temp.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(temp, path)
    return result


def _cli() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    score = sub.add_parser("score")
    score.add_argument("candidate_json")
    learn = sub.add_parser("learn")
    learn.add_argument("category", choices=sorted(ERROR_CATEGORIES))
    learn.add_argument("correction")
    learn.add_argument("--evidence", default="")
    learn.add_argument("--project", default="")
    learn.add_argument("--stage", default="")
    learn.add_argument("--root", default=None)
    review = sub.add_parser("nightly-review")
    review.add_argument("root")
    review.add_argument("--date", default="")
    args = parser.parse_args()
    if args.command == "score":
        print(json.dumps(validate_candidate(_read_json(Path(args.candidate_json))), ensure_ascii=False, indent=2))
    elif args.command == "learn":
        print(json.dumps(append_learning(args.category, args.correction, evidence=args.evidence,
                                         project=args.project, stage=args.stage, root=args.root), ensure_ascii=False))
    else:
        print(json.dumps(nightly_review(args.root, date=args.date), ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(_cli())


