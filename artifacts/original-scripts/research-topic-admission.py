# -*- coding: utf-8 -*-
"""Fail-closed novelty, fit, and first-milestone admission gate.

The validator is deliberately model-free. Candidate screening may write the
schema, but no project is formal/active until this module accepts it.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

CONTRIBUTION_TYPES = {
    "new_mechanism", "new_theory", "new_measurement",
    "new_phenomenon", "new_systematic_finding",
}
USER_FIT_EVIDENCE_TYPES = {
    "direct_user_preference", "taste_document", "recent_conversation", "active_project",
}
MAX_SCREENING_ATTEMPTS = 2
TERMINAL_DECISIONS = {"rejected", "screening-negative", "stopped", "archived"}
TOY_MARKERS = ("synthetic only", "toy only", "synthetic toy", "合成玩具", "仅合成", "只有合成", "自造小网络")
INCREMENTAL_MARKERS = (
    "only a hyperparameter sweep", "only a parameter sweep", "just a hyperparameter sweep",
    "仅超参数扫描", "只是超参数扫描", "换模型", "换数据集", "换指标", "小改已有方法",
)
EVIDENCE_STATUSES = {"supported", "refuted", "unknown"}
EVIDENCE_KINDS = {
    "full_text", "abstract", "metadata", "citation_backward", "citation_forward",
    "repository", "benchmark", "conversation", "project_record",
}


def _validate_evidence_receipt(payload: dict[str, Any], closest: list[Any], errors: list[str]) -> None:
    """Require auditable search evidence before a candidate can be admitted.

    Model prose is never evidence by itself.  Every decisive claim must point to
    a source, locator, and quoted/extracted observation; unknown is a valid state,
    while an unsupported claim cannot pass the admission gate.
    """
    search_log = payload.get("search_log")
    search_log = search_log if isinstance(search_log, list) else []
    queries = {
        _text(row.get("query")).lower()
        for row in search_log if isinstance(row, dict) and _text(row.get("query"))
    }
    channels = {
        _text(row.get("channel")).lower()
        for row in search_log if isinstance(row, dict) and _text(row.get("channel"))
    }
    if len(queries) < 4 or len(channels) < 2:
        errors.append("search-log-too-small-or-not-multi-channel")
    for index, row in enumerate(search_log):
        if not isinstance(row, dict) or any(not _text(row.get(key)) for key in ("query", "channel", "checked_at")):
            errors.append(f"search-log-entry-{index + 1}-incomplete")

    ledger = payload.get("evidence_ledger")
    ledger = ledger if isinstance(ledger, list) else []
    by_id: dict[str, dict[str, Any]] = {}
    for index, row in enumerate(ledger):
        if not isinstance(row, dict):
            errors.append(f"evidence-entry-{index + 1}-invalid")
            continue
        evidence_id = _text(row.get("evidence_id"))
        if not evidence_id:
            errors.append(f"evidence-entry-{index + 1}-id-missing")
            continue
        by_id[evidence_id] = row
        if _text(row.get("status")).lower() not in EVIDENCE_STATUSES:
            errors.append(f"evidence-entry-{index + 1}-status-invalid")
        if _text(row.get("kind")).lower() not in EVIDENCE_KINDS:
            errors.append(f"evidence-entry-{index + 1}-kind-invalid")
        if any(not _text(row.get(key)) for key in ("source", "locator", "observation")):
            errors.append(f"evidence-entry-{index + 1}-source-locator-observation-missing")
        if _text(row.get("kind")).lower() == "full_text" and not _text(row.get("quote")):
            errors.append(f"evidence-entry-{index + 1}-full-text-quote-missing")
    if len(by_id) < 4:
        errors.append("evidence-ledger-too-small")

    referenced: set[str] = set()
    for index, work in enumerate(closest):
        if not isinstance(work, dict):
            continue
        refs = work.get("evidence_refs")
        refs = refs if isinstance(refs, list) else []
        referenced.update(_text(ref) for ref in refs if _text(ref))
        if not refs:
            errors.append(f"closest-work-{index + 1}-evidence-ref-missing")
            continue
        full_text_refs = [by_id.get(_text(ref)) for ref in refs]
        if not any(row and row.get("kind") == "full_text" and row.get("status") in {"supported", "unknown"}
                   for row in full_text_refs):
            errors.append(f"closest-work-{index + 1}-full-text-evidence-unlinked")
    if referenced - set(by_id):
        errors.append("evidence-reference-unknown")

    chasing = payload.get("citation_chasing")
    chasing = chasing if isinstance(chasing, dict) else {}
    if not isinstance(chasing.get("backward"), list) or not chasing.get("backward"):
        errors.append("backward-citation-chasing-missing")
    if not isinstance(chasing.get("forward"), list) or not chasing.get("forward"):
        errors.append("forward-citation-chasing-missing")
    uncertainties = payload.get("uncertainties")
    if not isinstance(uncertainties, list) or not any(_text(item) for item in uncertainties):
        errors.append("uncertainty-list-missing")

    claims = payload.get("claims")
    claims = claims if isinstance(claims, list) else []
    if not claims:
        errors.append("claim-evidence-map-missing")
    for index, claim in enumerate(claims):
        if not isinstance(claim, dict) or any(not _text(claim.get(key)) for key in ("claim_id", "claim", "status")):
            errors.append(f"claim-{index + 1}-incomplete")
            continue
        status = _text(claim.get("status")).lower()
        refs = claim.get("evidence_refs")
        refs = refs if isinstance(refs, list) else []
        if status != "unknown" and not refs:
            errors.append(f"claim-{index + 1}-evidence-ref-missing")
        if any(_text(ref) not in by_id for ref in refs):
            errors.append(f"claim-{index + 1}-evidence-ref-unknown")


def evidence_receipt_requirements() -> dict[str, Any]:
    """Expose the stable receipt shape to prompt/selftest tooling."""
    return {
        "search_log": ["query", "channel", "checked_at"],
        "evidence_ledger": ["evidence_id", "kind", "status", "source", "locator", "observation"],
        "closest_work_extra": ["evidence_refs"],
        "citation_chasing": ["backward", "forward"],
        "claims": ["claim_id", "claim", "status", "evidence_refs"],
        "uncertainties": "non-empty list",
    }


def _text(value: Any) -> str:
    return str(value or "").strip()


def _relative_file(root: Path, raw: Any) -> Path | None:
    value = _text(raw)
    if not value or Path(value).is_absolute():
        return None
    candidate = (root / value).resolve()
    try:
        candidate.relative_to(root.resolve())
    except ValueError:
        return None
    return candidate if candidate.is_file() else None


def evaluate_admission(payload: Any, project_dir: str | os.PathLike) -> dict[str, Any]:
    """Evaluate a structured admission record against first-milestone evidence.

    ``eligible`` is true only when every required field is present, no known
    disqualifier is asserted, and the accepted milestone has real files.
    Missing/weak evidence stays in screening; explicit rejection is terminal.
    """
    root = Path(project_dir)
    errors: list[str] = []
    if not isinstance(payload, dict):
        return {"status": "screening", "eligible": False,
                "errors": ["admission-record-missing-or-invalid"]}
    if payload.get("schema") != "research-topic-admission/v1":
        errors.append("unsupported-admission-schema")
    decision = _text(payload.get("decision")).lower()
    if decision in TERMINAL_DECISIONS:
        return {"status": "rejected", "eligible": False,
                "errors": ["explicitly-rejected"], "decision": decision}
    if decision != "admitted":
        errors.append("formal-decision-not-admitted")

    if not _text(payload.get("research_question")):
        errors.append("research-question-missing")

    closest = payload.get("closest_work")
    closest = closest if isinstance(closest, list) else []
    if len(closest) < 2:
        errors.append("fewer-than-two-closest-works")
    seen_sources: set[str] = set()
    for index, work in enumerate(closest):
        if not isinstance(work, dict):
            errors.append(f"closest-work-{index + 1}-invalid")
            continue
        required = ("title", "source", "date", "what_it_did", "difference")
        if any(not _text(work.get(key)) for key in required):
            errors.append(f"closest-work-{index + 1}-incomplete")
        if work.get("full_text_checked") is not True:
            errors.append(f"closest-work-{index + 1}-full-text-not-checked")
        source = _text(work.get("source")).lower()
        if source and source in seen_sources:
            errors.append("duplicate-closest-work-source")
        seen_sources.add(source)
    _validate_evidence_receipt(payload, closest, errors)

    contribution = _text(payload.get("contribution_type"))
    if contribution not in CONTRIBUTION_TYPES:
        errors.append("invalid-contribution-type")

    argument = payload.get("non_incremental_argument")
    if not isinstance(argument, dict):
        argument = {}
    if not _text(argument.get("claim")) or not _text(argument.get("why_not_incremental")):
        errors.append("non-incremental-argument-incomplete")
    if argument.get("incremental_only") is not False:
        errors.append("incremental-only-contribution")
    checks = payload.get("novelty_checks")
    checks = checks if isinstance(checks, dict) else {}
    required_checks = (
        "not_just_hyperparameter_scan", "not_model_dataset_metric_swap",
        "not_small_method_tweak", "not_toy_only", "real_benchmark_exit",
        "closest_work_distinguished",
    )
    if any(checks.get(key) is not True for key in required_checks):
        errors.append("novelty-fit-checks-incomplete-or-failed")
    argument_text = " ".join(_text(argument.get(key)) for key in ("claim", "why_not_incremental")).lower()
    if any(marker in argument_text for marker in INCREMENTAL_MARKERS):
        errors.append("incremental-only-contribution")

    validation = payload.get("real_validation_path")
    validation = validation if isinstance(validation, dict) else {}
    if any(not _text(validation.get(key)) for key in ("benchmark", "model_or_system", "source", "plan")):
        errors.append("no-real-validation-path")
    validation_text = " ".join(_text(validation.get(key)) for key in ("benchmark", "model_or_system", "plan")).lower()
    validation_source = _text(validation.get("source")).lower()
    if validation.get("toy_only") is True or any(marker in validation_text for marker in TOY_MARKERS):
        errors.append("toy-only-validation")
    if any(marker in validation_source for marker in ("local generator", "self-generated", "自造", "synthetic only")):
        errors.append("no-real-validation-path")
    if not validation.get("source_verified") or not validation.get("real_model") or not validation.get("real_benchmark"):
        errors.append("real-validation-not-verified")

    toy_risk = payload.get("toy_only_risk")
    toy_risk = toy_risk if isinstance(toy_risk, dict) else {}
    if (not _text(toy_risk.get("risk")) or not _text(toy_risk.get("mitigation"))
            or toy_risk.get("toy_only_only") is not False):
        errors.append("toy-only-risk-not-controlled")

    fit = payload.get("user_fit_evidence")
    fit = fit if isinstance(fit, list) else []
    valid_fit = False
    for item in fit:
        if not isinstance(item, dict):
            continue
        kind = _text(item.get("evidence_type"))
        evidence = " ".join(_text(item.get(key)) for key in ("source", "date", "evidence")).lower()
        if kind in USER_FIT_EVIDENCE_TYPES and all(_text(item.get(key)) for key in ("source", "date", "evidence")):
            if not any(token in evidence for token in ("free quota", "free model", "免费额度", "模型额度", "provider", "model usage")):
                valid_fit = True
    if not valid_fit:
        errors.append("user-fit-evidence-missing-or-invalid")
    if not _text(payload.get("stop_if_not_novel")):
        errors.append("stop-if-not-novel-missing")

    milestone = payload.get("first_milestone")
    milestone = milestone if isinstance(milestone, dict) else {}
    if _text(milestone.get("status")).lower() != "accepted":
        errors.append("first-milestone-not-accepted")
    if not _text(milestone.get("name")) or not _text(milestone.get("acceptance_criteria")):
        errors.append("first-milestone-contract-incomplete")
    files = milestone.get("evidence_files")
    files = files if isinstance(files, list) else []
    resolved_files = [_relative_file(root, item) for item in files]
    if not resolved_files or not any(resolved_files):
        errors.append("first-milestone-evidence-missing")
    if not any(path and path.name.lower() == "related-work.md" for path in resolved_files):
        errors.append("first-milestone-related-work-evidence-missing")

    # Keep error strings stable and deterministic for logs and tests.
    errors = list(dict.fromkeys(errors))
    return {"status": "admitted" if not errors else "screening",
            "eligible": not errors, "errors": errors,
            "decision": decision or None,
            "contribution_type": contribution or None}


def read_admission_record(project_dir: str | os.PathLike) -> dict[str, Any]:
    path = Path(project_dir) / "admission.json"
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return payload if isinstance(payload, dict) else {}


def load_admission(project_dir: str | os.PathLike) -> dict[str, Any]:
    """Read and evaluate ``admission.json`` from a topic directory."""
    payload = read_admission_record(project_dir)
    return evaluate_admission(payload or None, project_dir)


def _write_admission_record(path: Path, payload: dict[str, Any]) -> None:
    temp = path.with_name(path.name + ".tmp")
    temp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(temp, path)


def begin_screening_attempt(project_dir: str | os.PathLike) -> dict[str, Any]:
    """Persist a bounded screening attempt before dispatch, including failures."""
    root = Path(project_dir)
    path = root / "admission.json"
    payload = read_admission_record(root) or {
        "schema": "research-topic-admission/v1", "decision": "screening"}
    attempts = max(0, int(payload.get("screening_attempts", 0) or 0))
    if attempts >= MAX_SCREENING_ATTEMPTS:
        return {"attempts": attempts, "status": "screening-negative", "errors": []}
    attempts += 1
    payload["screening_attempts"] = attempts
    payload["screening_status"] = "in_progress"
    _write_admission_record(path, payload)
    return {"attempts": attempts, "status": "in_progress", "errors": []}


def finish_screening_attempt(project_dir: str | os.PathLike) -> dict[str, Any]:
    """Close a screening pass; unresolved novelty/fit is terminal after two tries."""
    root = Path(project_dir)
    path = root / "admission.json"
    payload = read_admission_record(root)
    attempts = max(0, int(payload.get("screening_attempts", 0) or 0))
    evaluation = evaluate_admission(payload or None, root)
    # 2026-11-11 修（ECP 实证）：单元按证据自己写出终态判负（decision=screening-negative/
    # rejected）后，驱动器收单元时再调本函数，旧逻辑会走 else 分支把 decision 改回
    # "screening"（attempts < MAX_SCREENING_ATTEMPTS），课题重新变回 candidate，
    # 每个 tick 被重新派筛查——即 fb-39aa8eff99 的死项目重放。终态判决是单元的科学
    # 结论，不许被计次逻辑覆盖。
    if str(payload.get("decision") or "").lower() in TERMINAL_DECISIONS:
        return {"attempts": attempts, "status": str(payload.get("decision")).lower(),
                "errors": evaluation["errors"], "preserved_explicit_decision": True}
    if evaluation["eligible"]:
        payload["screening_status"] = "admitted"
        status = "admitted"
    elif attempts >= MAX_SCREENING_ATTEMPTS:
        payload["decision"] = "screening-negative"
        payload["screening_status"] = "screening-negative"
        payload["screening_outcome"] = {
            "status": "screening-negative",
            "reason": "novelty/fit gate or first milestone remained unproven after two screening passes",
            "errors": evaluation["errors"],
        }
        status = "screening-negative"
    else:
        payload["decision"] = "screening"
        payload["screening_status"] = "screening"
        status = "screening"
    _write_admission_record(path, payload)
    return {"attempts": attempts, "status": status, "errors": evaluation["errors"]}


def abandon_screening_attempt(project_dir: str | os.PathLike, reason: str,
                              errors: list[str] | None = None) -> dict[str, Any]:
    """Close a screening pass that failed on **contract shape**, not on evidence.

    A record that does not even parse as ``research-topic-admission/v1`` is a
    delivery bug, not a scientific verdict, so it must not spend one of the two
    screening attempts (2026-10-25 实证：两个课题被写成
    ``candidate-screening-admission/v1``，若按筛查失败计次，两次夜班后会被
    screening-negative 杀掉，白天筛出来的真实证据全部作废）。
    """
    root = Path(project_dir)
    path = root / "admission.json"
    payload = read_admission_record(root) or {}
    attempts = max(0, int(payload.get("screening_attempts", 0) or 0))
    if attempts:
        payload["screening_attempts"] = attempts - 1
    payload["screening_status"] = "contract-failed"
    previous = payload.get("screening_outcome")
    prev_failures = (int(previous.get("format_failures", 0) or 0)
                     if isinstance(previous, dict) else 0)
    payload["screening_outcome"] = {
        "status": "contract-failed",
        "reason": reason,
        "errors": list(errors or [])[:20],
        "format_failures": prev_failures + 1,
    }
    _write_admission_record(path, payload)
    return payload["screening_outcome"]


def mark_screening_negative(project_dir: str | os.PathLike, reason: str) -> dict[str, Any]:
    """Close an exhausted screening candidate without deleting its evidence."""
    root = Path(project_dir)
    path = root / "admission.json"
    payload = read_admission_record(root) or {
        "schema": "research-topic-admission/v1", "decision": "screening"}
    evaluation = evaluate_admission(payload, root)
    payload["decision"] = "screening-negative"
    payload["screening_status"] = "screening-negative"
    payload["screening_outcome"] = {
        "status": "screening-negative", "reason": reason,
        "errors": evaluation["errors"],
    }
    _write_admission_record(path, payload)
    return payload["screening_outcome"]


if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("project_dir")
    args = parser.parse_args()
    print(json.dumps(load_admission(args.project_dir), ensure_ascii=False, indent=2))
