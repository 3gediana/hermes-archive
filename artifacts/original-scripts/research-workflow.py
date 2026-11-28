# -*- coding: utf-8 -*-
"""轻量 researcher 工作流：阶段、真实结果和策略反馈的唯一文件层状态。"""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import os
import re
import sys
import tempfile
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))
import paths as P  # noqa: E402

WORKFLOW_SCHEMA = "research-workflow/v1"
FEEDBACK_SCHEMA = "research-workflow-feedback/v1"
ROLE_REGISTRY_PATH = Path(P.HERMES_DATA) / "config" / "research-agent-roles.yaml"
ROLE_BY_KIND = {
    "hypothesis": "planner",
    "literature": "literature",
    "literature_scan": "scout",
    "design": "planner",
    "experiment": "executor",
    "parallel_experiment": "parallel_executor",
    "analysis": "verifier",
    "verification_batch": "verifier",
    "packaging": "writer",
    "pivot": "planner",
    # 数学证明专链（2026-10-25 用户拍板）：proof 派 GPT 上，proof_check 用脚本核验
    "proof": "mathematician",
    "proof_check": "proof_checker",
}

INPUT_STAGE_KINDS = {"hypothesis", "design", "literature", "literature_scan", "packaging",
                     "pivot", "proof"}
SCIENTIFIC_STAGE_KINDS = {"experiment", "parallel_experiment", "analysis", "verification_batch",
                          "proof_check"}
RESULT_KINDS = {"input", "document", "scientific_result"}
SOURCE_MODES = {"live", "literature", "document", "archive", "historical", "manual"}
DOCUMENT_RESULT_SUFFIXES = {
    ".pdf", ".md", ".markdown", ".txt", ".rst", ".html", ".htm",
    ".doc", ".docx", ".ppt", ".pptx",
}


def _now() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")


def _yaml_load(path: Path) -> dict[str, Any]:
    text = path.read_text(encoding="utf-8-sig")
    try:
        import yaml
        value = yaml.safe_load(text) or {}
    except ModuleNotFoundError:
        import subprocess
        result = subprocess.run(
            [sys.executable, "-c", "import json,sys,yaml; print(json.dumps(yaml.safe_load(sys.stdin.read())))"],
            input=text, text=True, capture_output=True, encoding="utf-8", timeout=30,
        )
        if result.returncode:
            raise RuntimeError(result.stderr or result.stdout)
        value = json.loads(result.stdout)
    return value if isinstance(value, dict) else {}


def load_role_registry(path: str | os.PathLike | None = None) -> dict[str, Any]:
    target = Path(path) if path else ROLE_REGISTRY_PATH
    return _yaml_load(target) if target.is_file() else {"schema": "research-agent-roles/v1", "roles": {}}


def profile_for_role(role: str, registry: dict[str, Any] | None = None) -> str:
    data = registry or load_role_registry()
    spec = (data.get("roles") or {}).get(str(role)) or {}
    profile = str(spec.get("profile") or "").strip()
    if not profile:
        raise ValueError(f"unknown research role: {role}")
    return profile


def _log_role_fallback(entry: dict[str, Any]) -> None:
    """未注册 role 降级时留痕（append-only，best-effort）。

    2026-11-10 实证：d2841418/S9-register-verdict 声明 role=researcher，而角色注册表
    当时没有该角色 → role_for_stage 每 tick 抛 ValueError，night-production 只好
    skip dispatch，项目整夜零派发、只有 builder-error 一行（00:25→02:47 共 56 次）。
    降级本身不报错，但必须留可 grep 的记录，别把「静默降级」再做一遍。
    """
    try:
        state_dir = Path(P.RESEARCH_ROOT) / "_state"
        state_dir.mkdir(parents=True, exist_ok=True)
        entry = dict(entry)
        entry.setdefault("at", _now())
        with open(state_dir / "workflow-role-fallback.jsonl", "a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry, ensure_ascii=False) + "\n")
    except Exception:
        pass


def role_for_stage(stage: dict[str, Any], registry: dict[str, Any] | None = None) -> dict[str, Any]:
    data = registry or load_role_registry()
    roles = data.get("roles") or {}
    kind = str(stage.get("kind") or "")
    declared = str(stage.get("role") or "").strip()
    default_role = ROLE_BY_KIND.get(kind, "planner")
    role = declared or default_role
    spec = roles.get(role)
    fallback_from = ""
    if not isinstance(spec, dict) and declared and declared != default_role:
        # 派发层不得因 stage 里一个未注册的 role 名字把整个项目的 ready 队列饿死。
        # 作者侧仍严格：compile_workflow/validate_template 先按注册表校验再进来。
        spec = roles.get(default_role)
        fallback_from = declared
        role = default_role
        if isinstance(spec, dict):
            _log_role_fallback({"event": "role-fallback", "declared": fallback_from,
                                "used": role, "kind": kind,
                                "stage": str(stage.get("id") or "")})
    if not isinstance(spec, dict):
        raise ValueError(f"research role not registered: {role}")
    result = dict(spec)
    tier = str(result.get("tier") or "")
    tier_spec = (data.get("reasoning_tiers") or {}).get(tier, {})
    reasoning = str((tier_spec or {}).get("reasoning_effort") or "").strip().lower()
    if reasoning not in {"none", "minimal", "low", "medium", "high", "xhigh", "max", "ultra"}:
        raise ValueError(f"research role has no valid reasoning tier: {role}")
    # 模型选择由 model_routing 的实时能力路由唯一负责；角色注册表只声明思考
    # 强度（reasoning_tiers），避免出现“写了 provider/model 但派发时被丢掉”的
    # 第二套死策略（见 handoff/researcher-decoupling-review-20261023 §R3）。
    result["reasoning_effort"] = reasoning
    result["role"] = role
    if fallback_from:
        result["role_fallback_from"] = fallback_from
    return result


def _workflow_path(topic_dir: str | os.PathLike) -> Path:
    return Path(topic_dir) / "workflow.json"


def _feedback_path(topic_dir: str | os.PathLike) -> Path:
    return Path(topic_dir) / "notes" / "workflow-feedback.jsonl"


def load_workflow(topic_dir: str | os.PathLike) -> dict[str, Any]:
    path = _workflow_path(topic_dir)
    if not path.is_file():
        return {}
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(value, dict):
        return {}
    # 旧文件/手写文件里可能有自由文本状态（如 "gated (首里程碑校验通过后放行)"），
    # 读进来先归一化，否则它在任何判据里都等于"永远不就绪"。
    normalize_workflow_statuses(value)
    return value


def save_workflow(topic_dir: str | os.PathLike, workflow: dict[str, Any]) -> None:
    path = _workflow_path(topic_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = dict(workflow)
    payload["schema"] = WORKFLOW_SCHEMA
    payload["updated_at"] = _now()
    fd, temp = tempfile.mkstemp(prefix=f".{path.stem}-", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(json.dumps(payload, ensure_ascii=False, indent=2))
        os.replace(temp, path)
    finally:
        if os.path.exists(temp):
            try:
                os.unlink(temp)
            except OSError:
                pass


def _brief_fields(text: str) -> tuple[str, str, str]:
    def find(label: str) -> str:
        match = re.search(rf"^[-#* ]*{re.escape(label)}[：:]?\s*(.+)$", text, re.M)
        return match.group(1).strip() if match else ""
    question = find("核心问题") or find("问题")
    prediction = find("可测量预测")
    failure = find("失败条件")
    return question, prediction, failure


# 阶段默认成本（分钟/资源）。夜班供给检查（night-preflight 的 supply 项）只认
# `estimate_min` 或 `resources.cap_minutes`：新课题若两者皆空，它的 ready 阶段
# 就计入 0 分钟——题库明明有题，体检却报 supply 不足（2026-11-21 实测：新立项课题
# screening 无估时，可派分钟仍显示 45）。计划里显式写的值永远优先。
DEFAULT_STAGE_ESTIMATE = {
    "hypothesis": 0,
    "literature_scan": 30,
    "design": 60,
    "experiment": 90,
    "experiment_execution": 90,
    "parallel_experiment": 60,
    "packaging": 45,
    "wrap": 20,
}
DEFAULT_STAGE_RESOURCES = {"device": "cpu", "cap_minutes": 120}


def _stamp_stage_cost(stage: dict[str, Any]) -> dict[str, Any]:
    """给缺估时的阶段补默认成本，让夜班供给检查能把它算成题。"""
    kind = str(stage.get("kind") or "")
    if not stage.get("estimate_min"):
        est = DEFAULT_STAGE_ESTIMATE.get(kind)
        if est:
            stage["estimate_min"] = est
    if not isinstance(stage.get("resources"), dict):
        if DEFAULT_STAGE_ESTIMATE.get(kind):
            stage["resources"] = dict(DEFAULT_STAGE_RESOURCES)
            stage["resources"]["cap_minutes"] = max(
                30, int(stage.get("estimate_min") or 0) * 2)
    return stage


def compile_workflow(topic_dir: str | os.PathLike, *, brief_path: str | os.PathLike | None = None,
                     plan: dict[str, Any] | None = None) -> dict[str, Any]:
    root = Path(topic_dir)
    brief = Path(brief_path) if brief_path else root / "brief.md"
    if not brief.is_file():
        raise ValueError(f"brief.md missing: {brief}")
    question, prediction, failure = _brief_fields(brief.read_text(encoding="utf-8", errors="replace"))
    if not question or not prediction or not failure:
        raise ValueError("brief must contain core question, measurable prediction, and failure condition")
    registry = load_role_registry()
    if plan is not None:
        raw_stages = plan.get("stages") if isinstance(plan, dict) else None
        if not isinstance(raw_stages, list) or not raw_stages:
            raise ValueError("workflow plan needs a non-empty stages list")
        ids = {str(item.get("id")) for item in raw_stages if isinstance(item, dict)}
        if len(ids) != len(raw_stages) or "None" in ids:
            raise ValueError("workflow stage ids must be unique")
        stages = []
        for raw in raw_stages:
            if not isinstance(raw, dict):
                raise ValueError("workflow stage must be an object")
            stage = dict(raw)
            stage_id = str(stage.get("id") or "").strip()
            if not stage_id:
                raise ValueError("workflow stage id missing")
            deps = [str(value) for value in stage.get("depends_on") or []]
            if any(dep not in ids for dep in deps):
                raise ValueError(f"stage {stage_id} has unknown dependency")
            role = str(stage.get("role") or ROLE_BY_KIND.get(str(stage.get("kind") or ""), "planner"))
            role_spec = (registry.get("roles") or {}).get(role)
            if not isinstance(role_spec, dict):
                raise ValueError(f"stage {stage_id} uses unknown role {role}")
            stage["id"] = stage_id
            stage["depends_on"] = deps
            stage["role"] = role
            stage["status"] = str(stage.get("status") or ("ready" if not deps else "blocked"))
            stage["attempts"] = int(stage.get("attempts") or 0)
            stage["result"] = stage.get("result")
            resolved = role_for_stage(stage, registry)
            stage["profile"] = resolved["profile"]
            stage["reasoning_effort"] = str(resolved.get("reasoning_effort") or "")
            stage["toolsets"] = list(resolved.get("toolsets") or [])
            stage["skills"] = list(resolved.get("skills") or [])
            _stamp_stage_cost(stage)
            stages.append(stage)
        workflow = {
            "schema": WORKFLOW_SCHEMA, "topic": root.name,
            "hypothesis": plan.get("hypothesis") or {"id": "H1", "question": question,
                "prediction": prediction, "failure_conditions": failure},
            "lessons": [], "stages": stages, "updated_at": _now(),
        }
        save_workflow(root, workflow)
        return workflow
    workflow = {
        "schema": WORKFLOW_SCHEMA,
        "topic": root.name,
        "hypothesis": {"id": "H1", "question": question, "prediction": prediction, "failure_conditions": failure},
        "lessons": [],
        "stages": [
            {"id": "hypothesis", "kind": "hypothesis", "depends_on": [], "status": "done",
             "role": "planner", "hypothesis_id": "H1", "prediction": prediction,
             "failure_conditions": failure, "completion": {"brief": "brief.md"}, "result": None, "attempts": 1},
            {"id": "screening", "kind": "literature_scan", "depends_on": ["hypothesis"],
             "status": "ready", "role": "literature", "hypothesis_id": "H1",
             "prediction": prediction, "failure_conditions": failure,
             "goal": "先做证据优先的相关工作筛查并写 admission.json（novelty-fit 门）："
                     "找出最近邻 3–5 篇/项目、说清我们与它们的具体差别、给出 admitted/rejected 判定；"
                     "未过门前不许跑实验，也不许把「等用户拍板」写进结论。",
             "completion": {"admission": "admission.json"},
             "result": None, "attempts": 0},
            {"id": "design", "kind": "design", "depends_on": ["screening"], "status": "blocked",
             "role": "planner", "hypothesis_id": "H1",
             "goal": (
                 f"围绕核心问题「{question[:70]}」设计本机可实跑三臂对比与前置防死探针："
                 "①先验新模块梯度比≥1%且隐状态未每步清零；②先估基线噪声MDE再定门线（禁盲拍不可达复合门）；"
                 "③锁定本机8G可端到端跑通的公开基座。"
             ),
             "prediction": prediction, "failure_conditions": failure,
             "completion": {"design": "experiments/"}, "result": None, "attempts": 0},
            {"id": "experiment", "kind": "experiment", "depends_on": ["design"], "status": "blocked",
             "role": "executor", "hypothesis_id": "H1",
             "goal": (
                 f"先跑≤15min接线/梯度探针（工程失配先修通不误判H1），再运行三臂对照实测检验：{prediction[:70]}"
             ),
             "prediction": prediction, "failure_conditions": failure,
             "completion": {"result": "results/"}, "result": None, "attempts": 0},
        ],
        "updated_at": _now(),
    }
    for stage in workflow["stages"]:
        resolved = role_for_stage(stage, registry)
        stage["profile"] = resolved["profile"]
        stage["reasoning_effort"] = str(resolved.get("reasoning_effort") or "")
        stage["toolsets"] = list(resolved.get("toolsets") or [])
        stage["skills"] = list(resolved.get("skills") or [])
        _stamp_stage_cost(stage)
    save_workflow(root, workflow)
    return workflow


def _stage_map(workflow: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {str(stage.get("id")): stage for stage in workflow.get("stages", []) if isinstance(stage, dict)}


# 阶段状态必须是封闭枚举；但设计单元写出过
# `"gated (驱动器首里程碑校验通过后放行)"` 这种自由文本，导致阶段**永远**不会被
# 翻成 ready（ready_stages 只认 ready/checkpointed），课题做完一步就卡死、
# 夜班只能掉到统筹空转（2026-10-25 用户拍板「做完它们难道不会自己找下一步吗」）。
STAGE_STATUS_ALIASES = {
    "ready": "ready",
    "checkpointed": "checkpointed",
    "done": "done", "completed": "done", "complete": "done", "ok": "done",
    "gated": "gated", "locked": "gated", "blocked": "gated", "waiting": "gated",
    "pending": "pending", "todo": "pending", "planned": "pending",
    "running": "running", "in_progress": "running", "in-progress": "running",
    "failed": "failed", "skipped": "done",
}
# 这些状态只等前置阶段完成，一到条件就自动转 ready。
UNLOCKABLE_STATUSES = {"gated", "pending"}


def normalize_status(value: Any) -> str:
    """把阶段状态收成枚举；容忍 `gated (说明)` 这类带注释的写法。"""
    text = str(value or "").strip().lower()
    if not text:
        return "pending"
    head = text
    for sep in ("(", "（", ":", "：", "—", "-"):
        head = head.split(sep, 1)[0]
    head = head.strip()
    return STAGE_STATUS_ALIASES.get(head, head)


def normalize_workflow_statuses(workflow: dict[str, Any]) -> list[str]:
    """就地归一化全部阶段状态，返回被改写的阶段 id（旧文件自愈用）。"""
    changed: list[str] = []
    for stage in workflow.get("stages", []):
        if not isinstance(stage, dict):
            continue
        raw = stage.get("status")
        clean = normalize_status(raw)
        if str(raw) != clean:
            stage["status"] = clean
            changed.append(str(stage.get("id")))
    return changed


def promote_unblocked_stages(workflow: dict[str, Any]) -> list[str]:
    """前置阶段都完成了的 gated/pending 阶段 → ready。

    只放行**显式声明了 depends_on** 的阶段：没写依赖的阶段说明顺序没被机器编码
    （例如 design 单元手写的 "首里程碑校验通过后放行"），该由续接单元的判读来放行，
    机械放行会跳过真正的前置实验（2026-10-25 定）。
    """
    stages = _stage_map(workflow)
    promoted: list[str] = []
    for stage in workflow.get("stages", []):
        if not isinstance(stage, dict):
            continue
        if normalize_status(stage.get("status")) not in UNLOCKABLE_STATUSES:
            continue
        depends_on = [str(dep) for dep in stage.get("depends_on") or []]
        if not depends_on:
            continue
        deps = [stages.get(dep) for dep in depends_on]
        if all(dep and normalize_status(dep.get("status")) == "done" for dep in deps):
            stage["status"] = "ready"
            promoted.append(str(stage.get("id")))
    return promoted


def needs_user_blocks_dispatch(workflow: dict[str, Any]) -> bool:
    """needs_user 是否真的应该挡住派单（2026-11-17 站会修死锁）。

    症状：``wake="user"`` 的阶段完成即置 ``needs_user=True``，但全代码库没有
    任何路径把它解除。下一阶段随后已落盘，``ready_stage_ids`` 仍然为空 ⇒ 整条
    活线冻结。11-17 夜实证：``g3-specificity-null-arm-redesign`` result=ok 之后
    2eadc61a 的 ready=[]，22 次 ``workflow-ready-stage-preferred`` 拒派，整夜
    只能靠人工统筹单元重建队列（PORTFOLIO 07:3x）。

    语义收紧（2026-11-17 站会）：needs_user 现在按盘上事实判定，不再是一个粘性
    布尔。挡住派单只有两种情形：
      ① 存在 status=needs_user 的阶段（pivot：证据闸门没过）；
      ② 存在 wake="user" 的已完成阶段，且它没有后继阶段（叫醒点没人接）。
    其它情况（标志残留、后继阶段已在盘）一律不挡 —— 11-17 夜 2eadc61a 就是
    标志残留把整条线冻了 3 小时。
    """
    if not workflow.get("needs_user"):
        return False
    stages = [s for s in workflow.get("stages", []) if isinstance(s, dict)]
    if any(normalize_status(s.get("status")) == "needs_user" for s in stages):
        return True
    for stage in stages:
        if str(stage.get("wake") or "") != "user" or stage.get("wake_ack"):
            continue
        if normalize_status(stage.get("status")) != "done":
            continue
        sid = str(stage.get("id") or "")
        progressed_successors = [
            t for t in stages
            if sid and sid in [str(d) for d in (t.get("depends_on") or [])]
            and normalize_status(t.get("status")) in {"done", "running"}
        ]
        if not progressed_successors:
            return True
    return False


def ready_stages(workflow: dict[str, Any]) -> list[dict[str, Any]]:
    if needs_user_blocks_dispatch(workflow) or str(workflow.get("status") or "") == "stopped":
        return []
    stages = _stage_map(workflow)
    ready: list[dict[str, Any]] = []
    for stage in workflow.get("stages", []):
        if not isinstance(stage, dict) or normalize_status(stage.get("status")) not in {"ready", "checkpointed"}:
            continue
        deps = [stages.get(str(dep)) for dep in stage.get("depends_on") or []]
        if all(dep and normalize_status(dep.get("status")) == "done" for dep in deps):
            ready.append(stage)
    return ready


def remaining_stages(workflow: dict[str, Any]) -> list[dict[str, Any]]:
    """还没完成的阶段（含还卡着的 gated）——项目「还有下一步」的证据。"""
    rest: list[dict[str, Any]] = []
    for stage in workflow.get("stages", []):
        if isinstance(stage, dict) and normalize_status(stage.get("status")) not in {"done", "skipped"}:
            rest.append(stage)
    return rest


def last_done_stage(workflow: dict[str, Any]) -> dict[str, Any] | None:
    done = [stage for stage in workflow.get("stages", [])
            if isinstance(stage, dict) and normalize_status(stage.get("status")) == "done"]
    return done[-1] if done else None


def _result_files(root: Path, result: dict[str, Any]) -> list[str]:
    # Preserve the legacy artifacts fallback while keeping the same bounded
    # relative-path and real-file checks.
    paths = result.get("result_files") or result.get("artifacts") or []
    if not isinstance(paths, list):
        return []
    good = []
    for value in paths:
        rel = str(value or "").strip()
        if not rel or os.path.isabs(rel):
            continue
        path = (root / rel).resolve()
        try:
            path.relative_to(root.resolve())
        except ValueError:
            continue
        if path.is_file():
            good.append(rel.replace(os.sep, "/"))
    return good


def _has_full_scientific_record(result: dict[str, Any], files: list[str]) -> bool:
    """完整科学记录的判据（2026-11-07 21:00 场立）：metrics + verdict + reproduction
    + 真实非纯文档 files。kind 映射不再饿死带真实证据的回执——三晚连续误杀
    （6d9aefb5 S1 kind=experiment_execution、sac-target S3 kind=design、
    e72cd2ed design workflow_stage=null），判读层每次都按证据核验放行，
    格式问题不该让真工作背 failed。缺任一要素仍按原错误拒绝。"""
    if not (isinstance(result.get("metrics"), dict) and result.get("metrics")):
        return False
    if str(result.get("verdict") or "") not in {"supported", "falsified", "inconclusive"}:
        return False
    if not str(result.get("reproduction") or "").strip():
        return False
    if not files:
        return False
    return not all(Path(path).suffix.lower() in DOCUMENT_RESULT_SUFFIXES for path in files)


def _document_closeout(root: Path, stage: dict[str, Any], result: dict[str, Any], files: list[str]) -> bool:
    """An administrative closeout reuses an accepted decision; it is not a new experiment."""
    if (str(stage.get("kind") or "") != "analysis"
            or not str(stage.get("id") or "").lower().endswith("-closeout")
            or result.get("result_kind") != "document" or result.get("next_action") != "stop"):
        return False
    required = {"STATUS.md", "notes/RETRO.md"}
    if not required.issubset(set(files)):
        return False
    workflow = load_workflow(root)
    parents = _stage_map(workflow)
    dependencies = stage.get("depends_on") or []
    return bool(dependencies) and all(
        isinstance(parents.get(str(dep)), dict)
        and normalize_status(parents[str(dep)].get("status")) == "done"
        and isinstance(parents[str(dep)].get("result"), dict)
        and parents[str(dep)]["result"].get("verdict") in {"supported", "falsified", "inconclusive"}
        for dep in dependencies)


def validate_result_contract(topic_dir: str | os.PathLike, stage: dict[str, Any], result: dict[str, Any]) -> tuple[bool, list[str]]:
    root = Path(topic_dir)
    errors: list[str] = []
    if not isinstance(result, dict):
        return False, ["result is not an object"]
    expected_stage_id = str(stage.get("id") or "")
    if "stage_id" not in result or not str(result.get("stage_id") or "").strip():
        errors.append("stage_id missing")
    elif str(result.get("stage_id")) != expected_stage_id:
        errors.append("stage_id mismatch")
    result_kind = str(result.get("result_kind") or "").strip()
    source_mode = str(result.get("source_mode") or "").strip()
    if result_kind not in RESULT_KINDS:
        errors.append("result_kind missing or invalid")
    if not source_mode:
        errors.append("source_mode missing")
    historical = result.get("historical") is True
    if "historical" in result and not isinstance(result.get("historical"), bool):
        errors.append("historical must be boolean")
    historical_mode = source_mode.lower() in {"archive", "historical"}
    if historical_mode and not historical:
        errors.append("historical must be true for archive source")
    if historical and not str(result.get("source") or "").strip():
        errors.append("historical source missing")
    files = _result_files(root, result)
    if not files:
        errors.append("no real result_files")
    kind = str(stage.get("kind") or "")
    if kind in SCIENTIFIC_STAGE_KINDS and not _document_closeout(root, stage, result, files):
        if result_kind != "scientific_result":
            errors.append("result_kind must be scientific_result")
        elif files and all(Path(path).suffix.lower() in DOCUMENT_RESULT_SUFFIXES for path in files):
            errors.append("document files cannot be scientific_result")
    elif kind in INPUT_STAGE_KINDS:
        if result_kind not in {"input", "document"} and not _has_full_scientific_record(result, files):
            errors.append("result_kind must be input or document")
    elif result_kind == "scientific_result":
        if not _has_full_scientific_record(result, files):
            errors.append("scientific_result requires scientific stage")
    if kind in INPUT_STAGE_KINDS:
        if str(result.get("next_action") or "") not in {"continue", "replicate", "redesign", "pivot", "stop"}:
            errors.append("next_action missing")
        return not errors, errors
    if result_kind == "scientific_result":
        if not isinstance(result.get("metrics"), dict) or not result.get("metrics"):
            errors.append("metrics missing")
        if str(result.get("verdict") or "") not in {"supported", "falsified", "inconclusive"}:
            errors.append("verdict missing")
        if not str(result.get("reproduction") or "").strip():
            errors.append("reproduction missing")
    if str(result.get("next_action") or "") not in {"replicate", "redesign", "pivot", "stop", "continue"}:
        errors.append("next_action missing")
    return not errors, errors


def _result_identity(result: dict[str, Any], files: list[str] | None = None) -> str:
    """Stable receipt identity used to make repeated submissions harmless."""
    stage_id = str(result.get("stage_id") or "").strip()
    scope = f"stage:{stage_id}|" if stage_id else ""
    for key in ("result_id", "run_id"):
        value = str(result.get(key) or "").strip()
        if value:
            return f"{scope}{key}:{value}"
    payload = {
        key: result.get(key)
        for key in ("stage_id", "result_kind", "source_mode", "result_files", "metrics",
                    "verdict", "reproduction", "next_action", "changed_strategy", "historical", "source")
        if key in result
    }
    if files is not None:
        payload["result_files"] = files
    encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return scope + "sha256:" + hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def append_feedback(topic_dir: str | os.PathLike, feedback: dict[str, Any], *, observed_at: str | None = None) -> None:
    path = _feedback_path(topic_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    row = {"schema": FEEDBACK_SCHEMA, "observed_at": observed_at or _now(), **feedback}
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(row, ensure_ascii=False) + "\n")


def _feedback_has_identity(topic_dir: str | os.PathLike, identity: str) -> bool:
    path = _feedback_path(topic_dir)
    if not path.is_file():
        return False
    try:
        with path.open(encoding="utf-8") as handle:
            for line in handle:
                try:
                    row = json.loads(line)
                except ValueError:
                    continue
                if str(row.get("result_identity") or "") == identity:
                    return True
    except OSError:
        return False
    return False


# ---------------------------------------------------------------- 父子阶段记账闭合（P6，2026-10-29）
# 病灶：apply_result 只把**产出结果的那个阶段**置 done；`X-continue` / `X-verdict`
# 这类判读补丁段 done 之后，父阶段 X 仍停在 ready —— 下一夜又派 X。
# 实证：4a1c4c0a 的 S5-full-protocol 这样跑了 6 个单元 3 夜仍 ready。
# 规则：子阶段（-continue / -verdict / -replicate）done ⇒ 父阶段置 done 并留痕。
_JUDGMENT_SUFFIXES = ("-continue", "-verdict", "-replicate")


def stage_has_content(stage: dict[str, Any]) -> bool:
    """Return True if stage carries actionable content (goal/instruction/actions)."""
    return bool(str(stage.get("goal") or "").strip()
                or str(stage.get("instruction") or "").strip()
                or str(stage.get("actions") or "").strip())


def converge_empty_shells(workflow: dict[str, Any], *, actor: str = "workflow:empty-shell") -> list[str]:
    """Auto-converge empty-shell ready/checkpointed stages to failed (spec_defect_empty_shell)."""
    closed: list[str] = []
    for st in workflow.get("stages", []):
        if not isinstance(st, dict):
            continue
        if normalize_status(st.get("status")) not in {"ready", "checkpointed"}:
            continue
        if not stage_has_content(st):
            st["status"] = "failed"
            st["failure_reason"] = "spec_defect_empty_shell"
            st["closed_by"] = actor
            st["closed_at"] = _now()
            closed.append(str(st.get("id") or ""))
    return closed


def parent_stage_id(stage_id: str) -> str | None:
    """`S5-full-protocol-continue` -> `S5-full-protocol`；无后缀返回 None。"""
    text = str(stage_id or "").strip()
    for suffix in _JUDGMENT_SUFFIXES:
        if text.endswith(suffix) and len(text) > len(suffix):
            return text[: -len(suffix)]
    return None


def reconcile_parent_stages(workflow: dict[str, Any]) -> list[dict[str, str]]:
    """把「子阶段已 done、父阶段仍 ready/gated」的父阶段闭合。返回闭合清单。"""
    stages = _stage_map(workflow)
    closed: list[dict[str, str]] = []
    for stage in workflow.get("stages", []):
        if not isinstance(stage, dict):
            continue
        child_id = str(stage.get("id") or "")
        if normalize_status(stage.get("status")) != "done":
            continue
        # P6 修正（2026-10-29 夜班开班统筹 unit b15f43d3）：判读单元显式关闭的
        # superseded 占位阶段（apply_result 按 next_action=continue 自动追加的空壳，
        # 无 actions/inputs/outputs）不是「判读段已完成」的证据——4a1c4c0a 的
        # S5-full-protocol 因此被误闭合（2026-10-28T23:06:15，父阶段科学上并未
        # 收口：结论级表未出、seed2_c ep9/30、eval_rows=0）。占位子阶段带
        # result.superseded=true 结构化标记（notes 文字说明之外），不触发父闭合。
        child_result = stage.get("result")
        if isinstance(child_result, dict) and child_result.get("superseded"):
            continue
        parent_id = parent_stage_id(child_id)
        if not parent_id:
            continue
        parent = stages.get(parent_id)
        if not isinstance(parent, dict):
            continue
        if normalize_status(parent.get("status")) in {"done", "skipped"}:
            continue
        parent["status"] = "done"
        parent["closed_by"] = child_id
        parent["closed_at"] = _now()
        closed.append({"parent": parent_id, "child": child_id})
    return closed


def verify_stage_status(topic_dir: str | os.PathLike, stage_id: str,
                        expected: str = "ready") -> dict[str, Any]:
    """修复类操作的终值验收助手（2026-10-29 21:00 复盘场修）。

    实证：10-29 夜 00:2x 开班统筹把被 P6 误闭合的 S5-full-protocol 回滚
    done→ready，自校验只查了 state_repair 标记块就报 ok——磁盘 workflow.json
    的 status 实际仍=done+closed_by，修复假成功，S5 第八单元（≈25min）整夜
    无派发资格，执行墙钟掉到 173min、非执行占比冲到 50.9%。教训：「修复
    成功」类回执必须以本函数核对目标字段终值（status + closed_by/closed_at），
    标记块、镜像 commit message 都不作数。
    """
    root = Path(topic_dir)
    workflow = load_workflow(root)
    stages = _stage_map(workflow)
    stage = stages.get(str(stage_id))
    if not isinstance(stage, dict):
        return {"ok": False, "stage": stage_id, "error": "unknown stage"}
    actual = normalize_status(stage.get("status"))
    want = str(expected or "").strip().lower()
    ok = actual == want and (want != "ready" or not stage.get("closed_by"))
    return {"ok": ok, "stage": stage_id, "expected": want, "actual": actual,
            "closed_by": stage.get("closed_by"), "closed_at": stage.get("closed_at")}


def apply_result(topic_dir: str | os.PathLike, stage_id: str, result: dict[str, Any], *, observed_at: str | None = None) -> dict[str, Any]:
    root = Path(topic_dir)
    workflow = load_workflow(root)
    stages = _stage_map(workflow)
    stage = stages.get(str(stage_id))
    if not stage:
        raise ValueError(f"unknown stage: {stage_id}")
    valid, errors = validate_result_contract(root, stage, result)
    if not valid:
        raise ValueError("invalid research result: " + ", ".join(errors))
    result = dict(result)
    result["result_files"] = _result_files(root, result)
    identity = _result_identity(result, result["result_files"])
    existing = stage.get("result")
    if isinstance(existing, dict):
        existing_identity = _result_identity(existing, _result_files(root, existing))
        if existing_identity == identity:
            return workflow
    if _feedback_has_identity(root, identity):
        return workflow
    stage["result"] = result
    stage["status"] = "done"
    stage["attempts"] = int(stage.get("attempts") or 0) + 1
    action = str(result["next_action"])
    result_kind = str(result.get("result_kind") or "")
    feedback = {
        "type": result_kind,
        "stage_id": stage_id,
        "result_identity": identity,
        "result_kind": result_kind,
        "source_mode": str(result.get("source_mode") or ""),
        "verdict": result.get("verdict"),
        "next_action": action,
        "key_finding": str(result.get("key_finding") or "")[:500],
        "changed_strategy": str(result.get("changed_strategy") or "")[:500],
    }
    append_feedback(root, feedback, observed_at=observed_at)
    changed_strategy = str(result.get("changed_strategy") or "").strip()[:500]
    max_redesign_depth = int(os.environ.get("RESEARCH_MAX_REDESIGN_DEPTH", "2"))
    max_project_stages = int(os.environ.get("RESEARCH_MAX_PROJECT_STAGES", "12"))
    redesign_depth = str(stage_id).count("-redesign")
    redesign_capped = action == "redesign" and redesign_depth >= max_redesign_depth
    non_pkg_stages = sum(
        1 for s in (workflow.get("stages") or [])
        if isinstance(s, dict) and str(s.get("kind") or "").strip().lower() not in {"packaging", "package"}
    )
    stage_budget_capped = non_pkg_stages >= max_project_stages
    create_followup = (
        not stage_budget_capped
        and (
            (action == "redesign" and not redesign_capped)
            or action == "replicate"
            or (action == "continue" and bool(changed_strategy)
                and str(stage.get("kind") or "") in SCIENTIFIC_STAGE_KINDS)
        )
    )
    if stage_budget_capped and action in {"redesign", "replicate", "continue"}:
        workflow.setdefault("lessons", []).append({
            "at": _now(),
            "type": "stage_budget_exhausted",
            "note": (
                f"课题科学阶段数已达硬上限（{non_pkg_stages}/{max_project_stages}），"
                "禁止继续自动派生新阶段；须直接按现有证据打包收口或转立新课题。"
            ),
        })
    elif redesign_capped:
        workflow.setdefault("lessons", []).append({
            "at": _now(),
            "type": "redesign_depth_capped",
            "note": (
                f"阶段 {stage_id} 自动 redesign 链已达上限（{max_redesign_depth} 层），"
                "停止继续派生纸面代理阶段；须由统筹转入端到端三臂实跑或按尝试预算收口。"
            ),
        })
    elif create_followup:
        next_id = f"{stage_id}-{action}"
        if next_id not in stages:
            parent_goal = str(stage.get("goal") or stage.get("instruction") or "").strip()[:200]
            sanity_note = "（注意：若是梯度/隐状态/学习率等工程接线失配先修通，并核对旧 prediction 是否过期，勿照抄过期死门）" if action == "redesign" else ""
            goal_text = (f"按新策略推进 {stage_id}（{action}）：{changed_strategy[:200]}{sanity_note}"
                         if changed_strategy else
                         (f"围绕 {stage_id} 执行 {action}：{parent_goal}{sanity_note}" if parent_goal else ""))
            next_stage = {
                "id": next_id, "kind": "experiment" if action != "continue" else "analysis",
                "depends_on": [stage_id], "status": "ready", "role": "executor" if action != "continue" else "verifier",
                "hypothesis_id": stage.get("hypothesis_id"), "prediction": stage.get("prediction"),
                "failure_conditions": stage.get("failure_conditions"), "completion": {"result": "results/"},
                "goal": goal_text,
                "result": None, "attempts": 0, "strategy": changed_strategy,
            }
            if not stage_has_content(next_stage):
                next_stage["status"] = "failed"
                next_stage["failure_reason"] = "spec_defect_empty_shell"
            workflow.setdefault("stages", []).append(next_stage)
    elif action == "pivot":
        stage["status"] = "needs_user"
        workflow["needs_user"] = True
    elif action == "stop":
        workflow["status"] = "stopped"
    # 叫醒点（2026-10-24 模板 v2）：模板作者把 researcher 安排入局的位置——
    # 该阶段完成即置 needs_user，信号经仪表盘/推进会/看板流到人。
    if str(stage.get("wake") or "") == "user" and stage.get("status") == "done":
        workflow["needs_user"] = True
        workflow.setdefault("lessons", []).append({
            "at": _now(), "type": "wake_user",
            "note": f"阶段 {stage_id} 完成（模板叫醒点）：等 researcher 判读后再派下一跳",
        })
    # P6：子判读段完成 ⇒ 父阶段闭合（防同一阶段一夜一夜重复派）
    closed_parents = reconcile_parent_stages(workflow)
    if closed_parents:
        workflow.setdefault("lessons", []).append({
            "at": _now(), "type": "parent_closed",
            "note": "判读段完成后闭合父阶段：" + ", ".join(
                f"{item['parent']}←{item['child']}" for item in closed_parents),
        })
    # 「做完自己找下一步」的机械部分：前置阶段都完成的 gated/pending 阶段自动放行，
    # 不等任何模型判断（2026-10-25 用户拍板：备料只是参考，做完要能自己往下推）。
    promoted = promote_unblocked_stages(workflow)
    if promoted:
        workflow.setdefault("lessons", []).append({
            "at": _now(), "type": "stage_released",
            "note": f"{stage_id} 完成后自动放行：{', '.join(promoted)}",
        })
    # 2026-11-17 站会：wake=user 的 needs_user 是粘性标志，后继阶段在盘也照样挡派单
    # （11-17 夜 2eadc61a 因此整夜 ready=[]）。这里把它收窄成「没有可派阶段才挡」。
    if workflow.get("needs_user") and not needs_user_blocks_dispatch(workflow):
        workflow["needs_user"] = False
        workflow.setdefault("lessons", []).append({
            "at": _now(), "type": "needs_user_cleared",
            "note": "后继阶段已在盘 ⇒ 自动解除 wake 标志（needs_user 不再粘性）",
        })
    save_workflow(root, workflow)
    return workflow


# ---------------------------------------------------------------- 模板实例化
# 2026-10-24 模板 v2（用户拍板：模板=一键启动的完整管线，不是阶段排序说明）：
# 每个 .md 内嵌一台可执行 workflow.json 草稿（stages 带 goal/instruction/
# completion/prediction/failure_conditions/estimate_min/reasoning/model_override/
# wake），researcher 用一条命令落成课题 workflow.json，再随手改节点值；
# wake="user" 的阶段完成时置 needs_user——researcher 把自己安排入局的位置。

TEMPLATE_SCHEMA = "research-workflow-template/v2"
WAKE_VALUES = {None, "", "user"}


def load_template(path: str | os.PathLike) -> dict[str, Any]:
    """读模板文件（.md 内嵌 ```json 块，或直接 .json），做形状校验。"""
    template_path = Path(path)
    text = template_path.read_text(encoding="utf-8")
    match = re.search(r"```json\s*\n(.*?)```", text, re.DOTALL)
    raw = match.group(1) if match else text
    template = json.loads(raw)
    if not isinstance(template, dict):
        raise ValueError("template payload must be an object")
    if str(template.get("schema") or "") != TEMPLATE_SCHEMA:
        raise ValueError(f"template schema must be {TEMPLATE_SCHEMA}: {template_path}")
    stages = template.get("stages")
    if not isinstance(stages, list) or not stages:
        raise ValueError(f"template needs a non-empty stages list: {template_path}")
    ids = [str(stage.get("id") or "") for stage in stages if isinstance(stage, dict)]
    if len(ids) != len(stages) or "" in ids or len(set(ids)) != len(ids):
        raise ValueError(f"template stage ids must be unique and non-empty: {template_path}")
    for stage in stages:
        if not isinstance(stage, dict):
            raise ValueError("template stage must be an object")
        if stage.get("wake") not in WAKE_VALUES:
            raise ValueError(f"stage {stage.get('id')} wake must be 'user' or empty")
        kind = str(stage.get("kind") or "")
        if kind not in ROLE_BY_KIND:
            raise ValueError(f"stage {stage.get('id')} uses unknown kind {kind}")
    return template


def bump_template_usage(template_path: str | os.PathLike) -> int:
    """实例化即 usage_count+1（沉淀回路的记账口，失败不影响实例化本身）。"""
    template_path = Path(template_path)
    try:
        text = template_path.read_text(encoding="utf-8")
        match = re.search(r"```json\s*\n(.*?)```", text, re.DOTALL)
        if not match:
            return -1
        template = json.loads(match.group(1))
        template["usage_count"] = int(template.get("usage_count") or 0) + 1
        replacement = "```json\n" + json.dumps(template, ensure_ascii=False, indent=2) + "\n```"
        updated = text[:match.start()] + replacement + text[match.end():]
        template_path.write_text(updated, encoding="utf-8")
        return int(template["usage_count"])
    except (OSError, ValueError, TypeError):
        return -1


def instantiate_template(template_path: str | os.PathLike, topic_dir: str | os.PathLike, *,
                         brief_path: str | os.PathLike | None = None,
                         overrides: dict[str, Any] | None = None,
                         hypothesis: dict[str, Any] | None = None) -> dict[str, Any]:
    """模板 → 课题 workflow.json（一键启动）。

    overrides: {stage_id: {字段: 值}}——researcher 开跑前的节点值手改入口
    （goal/model_override/reasoning/wake/estimate_min 等任意字段）；同样
    的修改在实例化后直接编辑 workflow.json 也合法（文件就是状态）。
    走 compile_workflow(plan=...)：依赖/角色/注册表全套校验不旁路。
    """
    template = load_template(template_path)
    stages = []
    for raw in template["stages"]:
        stage = {key: value for key, value in raw.items()
                 if key not in ("验收要点", "常见卡点")}
        stage_id = str(stage.get("id"))
        override = (overrides or {}).get(stage_id)
        if isinstance(override, dict):
            stage.update(override)
        wake = stage.get("wake")
        if wake not in WAKE_VALUES:
            stage["wake"] = None
        stages.append(stage)
    plan = {"stages": stages}
    if hypothesis is not None:
        plan["hypothesis"] = hypothesis
    workflow = compile_workflow(topic_dir, brief_path=brief_path, plan=plan)
    workflow["from_template"] = {
        "contribution_type": str(template.get("contribution_type") or ""),
        "version": template.get("version"), "path": str(template_path),
    }
    save_workflow(Path(topic_dir), workflow)
    bump_template_usage(template_path)
    return workflow


def reconcile_workflow(topic_dir: str | os.PathLike) -> dict[str, Any]:
    root = Path(topic_dir)
    workflow = load_workflow(root)
    drift: list[dict[str, Any]] = []
    for stage in workflow.get("stages", []):
        if not isinstance(stage, dict) or stage.get("status") != "done":
            continue
        result = stage.get("result") or {}
        missing = [path for path in result.get("result_files") or [] if not (root / str(path)).is_file()]
        if missing:
            drift.append({"stage_id": stage.get("id"), "reason": "missing_result_files", "files": missing})
    return {"topic": root.name, "drift": drift, "ok": not drift}


# ---------------------------------------------------------------- CLI（一键启动）
def _main(argv: list[str] | None = None) -> int:
    import argparse
    parser = argparse.ArgumentParser(description="researcher 工作流：模板一键实例化 + 状态查看")
    sub = parser.add_subparsers(dest="cmd", required=True)
    p_new = sub.add_parser("new", help="从模板实例化课题 workflow.json（一键启动）")
    p_new.add_argument("--template", required=True,
                       help="模板名（research/templates/workflow/<name>.md）或模板文件路径")
    p_new.add_argument("--topic", required=True, help="课题目录（不存在会创建）")
    p_new.add_argument("--brief", default=None, help="brief.md 路径（默认 <topic>/brief.md）")
    p_new.add_argument("--set", dest="overrides", action="append", default=[],
                       help="节点值手改：stage.字段=值（JSON 值自动解析），可多次")
    p_show = sub.add_parser("show", help="看课题 workflow 状态（ready 阶段/needs_user）")
    p_show.add_argument("--topic", required=True)
    args = parser.parse_args(argv)

    if args.cmd == "new":
        template_name = str(args.template).strip()
        template_path = Path(template_name)
        if not template_path.is_file():
            candidate = Path(P.HERMES_DATA) / "research" / "templates" / "workflow" / (
                template_name if template_name.endswith(".md") else template_name + ".md")
            template_path = candidate
        if not template_path.is_file():
            parser.error(f"template not found: {args.template}")
        overrides: dict[str, dict[str, Any]] = {}
        for spec in args.overrides:
            # 形式 stage.字段=值；= 只在值里可再现（JSON 值含 = 不影响——按第一个
            # = 切左右，左边按最后一个 . 切 stage/字段，stage 与字段名都不含点）
            stage_field, _, raw_value = spec.partition("=")
            stage_id, dot, field = stage_field.rpartition(".")
            if not dot or not stage_id.strip() or not field.strip():
                parser.error(f"--set 需要 stage.字段=值 形式: {spec}")
            try:
                value = json.loads(raw_value)
            except ValueError:
                value = raw_value
            overrides.setdefault(stage_id.strip(), {})[field.strip()] = value
        workflow = instantiate_template(template_path, args.topic,
                                        brief_path=args.brief, overrides=overrides)
        ready = [s.get("id") for s in ready_stages(workflow)]
        print(json.dumps({"ok": True, "topic": workflow.get("topic"),
                          "from_template": workflow.get("from_template"),
                          "stages": [s.get("id") for s in workflow.get("stages", [])],
                          "ready": ready,
                          "wake_stages": [s.get("id") for s in workflow.get("stages", [])
                                          if isinstance(s, dict) and s.get("wake") == "user"]},
                         ensure_ascii=False))
        return 0
    workflow = load_workflow(Path(args.topic))
    print(json.dumps({"ok": True, "topic": workflow.get("topic"),
                      "needs_user": bool(workflow.get("needs_user")),
                      "ready": [s.get("id") for s in ready_stages(workflow)],
                      "stages": [{"id": s.get("id"), "kind": s.get("kind"),
                                  "status": s.get("status"), "attempts": s.get("attempts"),
                                  "wake": s.get("wake")}
                                 for s in workflow.get("stages", []) if isinstance(s, dict)]},
                     ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(_main())
