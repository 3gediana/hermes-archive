"""distill.py — 蒸馏：紧凑事实索引 → 失败模式 / 画像 / 需求。

蒸馏是整条生命周期里唯一允许调用模型的段落，但它仍然遵守两条硬纪律：

1. **一次有界调用**：每次运行最多调用一次注入的 `llm` callable，输入事实
   有数量与字符上限；模型输出不合法不重试、不连环追问；
2. **模型不拥有写盘权**：包负责构造 prompt、解析返回、确定性去重落盘；
   调用方只提供一个 `callable(prompt) -> str | dict`，包不绑定任何供应商。

与生产版的差异：生产版用“时间游标 + 一天重叠窗口”兜补索引旧行，并靠图谱
statement 去重吸收重复。独立包改用事实 ID 游标：已蒸馏的 `fact_id` 不再进入
下一批，迟到的旧行只要没被蒸馏过仍会进入。这样既保住“可重复运行”，又避免
每天为空荡荡的重叠窗口重复付模型费。
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import uuid
from typing import Callable, Iterable

from .layout import layout_for
from .watermark import Watermark, atomic_write_json, read_jsonl, utc_now_iso

DEFAULT_MAX_FACTS = 60
MAX_FACT_CHARS = 14000

DISTILL_PROMPT = """你是轨迹蒸馏器。下面是后台 agent 最近运行的紧凑事实（JSON 行，每行一次运行）。
你的唯一任务：从这些事实里提取三类信号，输出严格 JSON（不要 markdown 代码围栏，不要任何解释文字）。

提取规则：
1) failure_patterns 失败模式：只在【同一个问题在 2 次以上运行重复出现】时登记。每条必须带
   evidence（出现该问题的 file 字段值列表）。pattern 用一句正常话描述现象，
   不许自造复合词，不许写“值得注意的是”这类套话。
2) portrait 画像：每个 profile 一条行为倾向观察——它反复用什么工具、在什么环节反复失败、
   它最近的实际关注方向。只写事实倾向，不写好坏评价，不臆测用户兴趣。
3) demands 需求：这次轨迹暴露的、现有工具/技能解决不了的能力缺口。每条一句话说清需要什么。
   注意：你只登记缺口信号，不设计工具，不写代码，不建议具体实现——是否建造由调用方另行评估。
   读失败样本时先看 snippet 最后一行/最后一个 File 帧：执行器包装帧不是崩溃点；
   真实错误通常在它之后（SyntaxError/AttributeError/timeout 等）。

硬规则：没有证据的推断一条都不许写；证据不足就删掉该条；输出 JSON 的三个键必须存在
（可以是空数组）。

输出格式：
{"failure_patterns":[{"pattern":"...","evidence":"file1,file2","profiles":["main"]}],
 "portrait":[{"profile":"main","observation":"..."}],
 "demands":[{"profile":"main","need":"...","context":"lifecycles"}]}

待蒸馏事实：
{facts}
"""


def _compact_fact(row: dict) -> dict:
    """只把蒸馏需要的紧凑字段放进 prompt，控制 token 上限。"""
    return {key: row.get(key) for key in (
        "file", "profile", "ts", "model", "completed", "tool_counts", "failures"
    )}


def _fact_id(row: dict) -> str:
    return str(row.get("fact_id") or "").strip()


def _ordered_unique(values: Iterable[str]) -> list[str]:
    out = []
    for value in values:
        text = str(value or "").strip()
        if text:
            out.append(text)
    return list(dict.fromkeys(out))


def prepare_batch(root: str, *, index_path: str | None = None,
                  watermark_path: str | None = None,
                  max_facts: int = DEFAULT_MAX_FACTS) -> dict:
    """从事实索引构造“待蒸馏批次”结构，但不调用模型。

    批次是蒸馏段的唯一输入契约。它显式携带事实 ID、紧凑事实、选择边界和
    batch_id，便于审计“模型到底看到了什么”。
    """
    layout = layout_for(root)
    index_path = index_path or layout.index_path
    watermark_path = watermark_path or layout.distill_watermark_path
    max_facts = max(1, int(max_facts or DEFAULT_MAX_FACTS))

    rows = read_jsonl(index_path)
    wm = Watermark(watermark_path, {"distilled_fact_ids": []})
    already = set()
    raw_ids = wm.get("distilled_fact_ids", [])
    if isinstance(raw_ids, list):
        already = {str(item) for item in raw_ids if str(item)}

    fresh_rows = [row for row in rows if _fact_id(row) and _fact_id(row) not in already]
    signal_rows = [row for row in fresh_rows if row.get("tool_calls") or row.get("failures")]
    count_selected = signal_rows[-max_facts:]

    # 字符上界不能靠简单截断 JSON 字符串实现：半截 JSON 既不可审计，也会让
    # 水位线误以为模型看到了其实被切掉的事实。因此按“完整事实行”从 oldest 侧
    # 丢弃，直到整个 facts JSON 真的能放进预算。单个事实通常远小于预算，
    # 因为 harvest 已经限制了 failure 条数与 snippet 长度。
    selected = list(count_selected)
    while selected:
        compact_probe = [_compact_fact(row) for row in selected]
        if len(json.dumps(compact_probe, ensure_ascii=False, indent=1)) <= MAX_FACT_CHARS:
            break
        selected = selected[1:]
    compact = [_compact_fact(row) for row in selected]
    fact_ids = [_fact_id(row) for row in selected]
    dropped_by_chars = len(count_selected) - len(selected)

    canonical = json.dumps({"facts": compact, "fact_ids": fact_ids}, ensure_ascii=False, sort_keys=True)
    batch_id = hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:20] if selected else ""
    return {
        "schema": "lifecycles.distill_batch/v1",
        "batch_id": batch_id,
        "created_at": utc_now_iso(),
        "index_path": index_path,
        "fact_count": len(fresh_rows),
        "signal_count": len(signal_rows),
        "selected_count": len(selected),
        "dropped_by_count": max(0, len(signal_rows) - len(count_selected)),
        "dropped_by_chars": dropped_by_chars,
        "dropped_by_bound": max(0, len(signal_rows) - len(selected)),
        "max_facts": max_facts,
        "max_fact_chars": MAX_FACT_CHARS,
        "fact_ids": fact_ids,
        "facts": compact,
    }


def render_prompt(batch: dict) -> str:
    """用包内模板渲染蒸馏 prompt。`{facts}` 用 replace，避免示例 JSON 被 format 误伤。

    `prepare_batch()` 已按完整事实行应用字符预算，因此这里不再截断 JSON；
    prompt 中的 facts 始终是一个可解析的完整 JSON 数组。
    """
    facts_json = json.dumps(batch.get("facts") or [], ensure_ascii=False, indent=1)
    return DISTILL_PROMPT.replace("{facts}", facts_json)


def extract_json_object(text: str) -> dict | None:
    """从模型输出中提取第一个完整 JSON object。

    模型常被要求“只输出 JSON”，生产现实却偶尔会多一句解释或包一层
    markdown 围栏。这里做 brace 扫描并忽略字符串内部括号；仍解析失败就
    返回 None——本轮不重试，水位线也不推进。
    """
    if not isinstance(text, str) or not text.strip():
        return None
    stripped = text.strip()
    try:
        value = json.loads(stripped)
        return value if isinstance(value, dict) else None
    except ValueError:
        pass

    start = None
    depth = 0
    in_string = False
    escape = False
    candidates: list[str] = []
    for idx, ch in enumerate(text):
        if in_string:
            if escape:
                escape = False
            elif ch == "\\":
                escape = True
            elif ch == '"':
                in_string = False
            continue
        if ch == '"':
            in_string = True
            continue
        if ch == "{":
            if depth == 0:
                start = idx
            depth += 1
        elif ch == "}" and depth:
            depth -= 1
            if depth == 0 and start is not None:
                candidates.append(text[start:idx + 1])
                start = None
    for candidate in candidates:
        try:
            value = json.loads(candidate)
        except ValueError:
            continue
        if isinstance(value, dict):
            return value
    return None


def _listify(value, default: list[str] | None = None) -> list[str]:
    """把逗号字符串或数组统一成字符串列表。"""
    if isinstance(value, list):
        return _ordered_unique(str(item).strip() for item in value if str(item).strip())
    if isinstance(value, str):
        return _ordered_unique(part.strip() for part in value.split(",") if part.strip())
    return list(default or [])


def _canon(text: str) -> str:
    """statement 级去重的核心：大小写与空白不影响身份。"""
    return re.sub(r"\s+", "", str(text or "")).lower()


def _record_id(signal: str, key: str) -> str:
    return hashlib.sha256(f"{signal}:{key}".encode("utf-8")).hexdigest()[:20]


def normalize_distill_output(parsed: dict, batch: dict) -> list[dict]:
    """把模型 JSON 规范化成确定性蒸馏记录。

    输出形状保留生产图谱节点的关键字段（statement/kind/tags/scope/confidence），
    同时补上独立包需要的 `distill_id/evidence/profiles/batches`，方便无图谱环境
    直接审计与消费。
    """
    now = utc_now_iso()
    batch_id = str(batch.get("batch_id") or "")
    records: list[dict] = []

    for item in parsed.get("failure_patterns") or []:
        if not isinstance(item, dict) or not str(item.get("pattern") or "").strip():
            continue
        pattern = str(item.get("pattern") or "").strip()
        evidence = _listify(item.get("evidence"))
        if not evidence:
            continue
        profiles = _listify(item.get("profiles"), ["all"])
        statement = f"[失败模式] {pattern} | 证据：{','.join(evidence)[:120]}"
        key = _canon(pattern)
        records.append({
            "distill_id": _record_id("failure_pattern", key),
            "signal": "failure_pattern",
            "kind": "pattern",
            "statement": statement[:500],
            "pattern": pattern,
            "evidence": evidence[:20],
            "profiles": profiles,
            "tags": ["failure_pattern", "lifecycles"] + [f"agent:{x}" for x in profiles],
            "scope": "失败模式",
            "confidence": 0.65,
            "batch_id": batch_id,
            "batches": [batch_id] if batch_id else [],
            "support_count": len(evidence),
            "created_at": now,
            "last_seen_at": now,
        })

    for item in parsed.get("portrait") or []:
        if not isinstance(item, dict) or not str(item.get("observation") or "").strip():
            continue
        profile = str(item.get("profile") or "all").strip() or "all"
        observation = str(item.get("observation") or "").strip()
        key = _canon(f"{profile}:{observation}")
        records.append({
            "distill_id": _record_id("portrait", key),
            "signal": "portrait",
            "kind": "self_model",
            "statement": f"[画像] agent={profile}：{observation}"[:500],
            "observation": observation,
            "evidence": [],
            "profiles": [profile],
            "tags": ["portrait", "lifecycles", f"agent:{profile}"],
            "scope": "行为画像",
            "confidence": 0.55,
            "batch_id": batch_id,
            "batches": [batch_id] if batch_id else [],
            "support_count": 1,
            "created_at": now,
            "last_seen_at": now,
        })

    for item in parsed.get("demands") or []:
        if not isinstance(item, dict) or not str(item.get("need") or "").strip():
            continue
        profile = str(item.get("profile") or "all").strip() or "all"
        need = str(item.get("need") or "").strip()
        context = str(item.get("context") or "lifecycles").strip()[:80]
        key = _canon(f"{profile}:{need}")
        records.append({
            "distill_id": _record_id("demand", key),
            "signal": "demand",
            "kind": "self_model",
            "statement": f"[需求] agent={profile}：{need} | 上下文：{context} | 频次=1"[:500],
            "need": need,
            "context": context,
            "evidence": [],
            "profiles": [profile],
            "tags": ["demand", "lifecycles", f"agent:{profile}"],
            "scope": "需求信号",
            "confidence": 0.6,
            "batch_id": batch_id,
            "batches": [batch_id] if batch_id else [],
            "support_count": 1,
            "created_at": now,
            "last_seen_at": now,
        })
    return records


def _atomic_write_jsonl(path: str, rows: list[dict]) -> None:
    directory = os.path.dirname(path)
    if directory:
        os.makedirs(directory, exist_ok=True)
    tmp = f"{path}.{uuid.uuid4().hex[:8]}.tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as fh:
            for row in rows:
                fh.write(json.dumps(row, ensure_ascii=False, sort_keys=True) + "\n")
        os.replace(tmp, path)
    except Exception:
        try:
            os.remove(tmp)
        except OSError:
            pass
        raise


def _float_or(value, default: float = 0.0) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _int_or(value, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def upsert_distillations(path: str, records: list[dict]) -> dict:
    """按稳定 `distill_id` upsert 蒸馏结果，重复蒸馏不产生重复记忆。"""
    existing_rows = read_jsonl(path)
    by_id: dict[str, dict] = {}
    order: list[str] = []
    for row in existing_rows:
        distill_id = str(row.get("distill_id") or "")
        if not distill_id or distill_id in by_id:
            continue
        by_id[distill_id] = row
        order.append(distill_id)

    new_count = 0
    updated_count = 0
    now = utc_now_iso()
    for record in records:
        distill_id = str(record.get("distill_id") or "")
        if not distill_id:
            continue
        current = by_id.get(distill_id)
        if current is None:
            by_id[distill_id] = dict(record)
            order.append(distill_id)
            new_count += 1
            continue

        merged = dict(current)
        for field in ("evidence", "profiles", "tags", "batches"):
            merged[field] = _ordered_unique(
                [str(x) for x in (current.get(field) or [])] +
                [str(x) for x in (record.get(field) or [])]
            )[:40]
        merged["confidence"] = max(_float_or(current.get("confidence")), _float_or(record.get("confidence")))
        merged["support_count"] = max(
            _int_or(current.get("support_count")),
            _int_or(record.get("support_count")),
            len(merged.get("evidence") or []),
            len(merged.get("batches") or []),
        )
        merged["last_seen_at"] = now
        if merged != current:
            by_id[distill_id] = merged
            updated_count += 1

    _atomic_write_jsonl(path, [by_id[item] for item in order])
    return {"new": new_count, "updated": updated_count, "total": len(order)}


def write_batch(path: str, batch: dict) -> None:
    """把最新待蒸馏批次原子落盘，供人工检查或无 LLM 模式下交接。"""
    atomic_write_json(path, batch)


def run_distill(root: str, llm: Callable[[str], object] | None = None, *,
                index_path: str | None = None, watermark_path: str | None = None,
                distillations_path: str | None = None, batch_path: str | None = None,
                max_facts: int = DEFAULT_MAX_FACTS,
                persist_batch: bool = True) -> dict:
    """运行蒸馏段。

    `llm` 是依赖注入缝：它接收完整 prompt，返回 JSON 字符串或已解析 dict。
    传 None 时只产出待蒸馏批次，状态为 `pending`，不推进水位线。
    """
    layout = layout_for(root)
    index_path = index_path or layout.index_path
    watermark_path = watermark_path or layout.distill_watermark_path
    distillations_path = distillations_path or layout.distillations_path
    batch_path = batch_path or layout.latest_batch_path

    # prune 可能刚压掉旧索引。先把蒸馏游标里已经不在索引中的 fact_id 扫掉，
    # 再构造批次；这样状态大小始终跟随索引窗口，而不是随历史无限增长。
    # 这仍是蒸馏段写自己的水位线，绝不触碰 harvest 的游标。
    rows_now = read_jsonl(index_path)
    current_index_ids = {_fact_id(row) for row in rows_now if _fact_id(row)}
    wm0 = Watermark(watermark_path, {"distilled_fact_ids": []})
    old_ids0 = wm0.get("distilled_fact_ids", [])
    if isinstance(old_ids0, list):
        before_ids = _ordered_unique([str(item) for item in old_ids0])
        active_ids = [item for item in before_ids if item in current_index_ids]
        if active_ids != before_ids:
            try:
                wm0.update(distilled_fact_ids=active_ids)
            except OSError as exc:
                return {"stage": "distill", "status": "error",
                        "error": f"watermark gc: {exc}", "batch_path": batch_path,
                        "distillations_path": distillations_path, "selected_count": 0}

    batch = prepare_batch(root, index_path=index_path, watermark_path=watermark_path,
                          max_facts=max_facts)
    base = {
        "stage": "distill",
        "batch_id": batch.get("batch_id"),
        "batch_path": batch_path,
        "distillations_path": distillations_path,
        "selected_count": batch.get("selected_count", 0),
    }
    if not batch.get("fact_ids"):
        if batch.get("signal_count"):
            return {**base, "status": "skipped", "reason": "over_bound",
                    "dropped_by_chars": batch.get("dropped_by_chars", 0)}
        if batch.get("fact_count"):
            return {**base, "status": "skipped", "reason": "no_signal"}
        return {**base, "status": "skipped", "reason": "no_facts"}

    prompt = render_prompt(batch)
    batch["prompt"] = prompt
    batch["prompt_chars"] = len(prompt)
    if persist_batch:
        try:
            write_batch(batch_path, batch)
        except OSError as exc:
            return {**base, "status": "error", "error": f"batch save: {exc}"}

    if llm is None:
        return {**base, "status": "pending", "reason": "no_llm_callable",
                "fact_count": batch.get("fact_count", 0)}

    try:
        raw = llm(prompt)
    except Exception as exc:  # 模型/网络失败只影响蒸馏段，不污染收割与清理。
        return {**base, "status": "error", "reason": "llm_exception",
                "error": f"{type(exc).__name__}: {str(exc)[:200]}"}

    parsed = raw if isinstance(raw, dict) else extract_json_object(str(raw or ""))
    if not isinstance(parsed, dict):
        return {**base, "status": "error", "reason": "no_json",
                "raw_head": str(raw or "")[:200]}
    required_keys = ("failure_patterns", "portrait", "demands")
    if any(not isinstance(parsed.get(key), list) for key in required_keys):
        return {**base, "status": "error", "reason": "bad_schema",
                "error": "输出必须包含 failure_patterns/portrait/demands 三个数组键",
                "raw_head": str(raw or "")[:200]}

    records = normalize_distill_output(parsed, batch)
    try:
        write_result = upsert_distillations(distillations_path, records)
    except OSError as exc:
        return {**base, "status": "error", "error": f"distillations save: {exc}",
                "candidates": len(records)}

    # 产物已经落盘，现在才推进蒸馏水位线。ID 集合按当前索引裁剪：prune 压掉
    # 旧索引后，对应 ID 也离开游标，状态不会无界增长。
    rows = read_jsonl(index_path)
    current_index_ids = {_fact_id(row) for row in rows if _fact_id(row)}
    wm = Watermark(watermark_path, {"distilled_fact_ids": []})
    old_ids = wm.get("distilled_fact_ids", [])
    if not isinstance(old_ids, list):
        old_ids = []
    merged_ids = _ordered_unique([str(x) for x in old_ids] + list(batch.get("fact_ids") or []))
    merged_ids = [item for item in merged_ids if item in current_index_ids]
    try:
        wm.update(
            distilled_fact_ids=merged_ids,
            last_distill_iso=utc_now_iso(),
            last_result={
                "batch_id": batch.get("batch_id"),
                "candidates": len(records),
                "written": write_result,
                "selected_count": batch.get("selected_count", 0),
            },
        )
    except OSError as exc:
        return {**base, "status": "error", "error": f"watermark save: {exc}",
                "candidates": len(records), "written": write_result}

    return {**base, "status": "ok", "candidates": len(records),
            "written": write_result, "fact_count": batch.get("fact_count", 0)}
