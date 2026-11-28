"""harvest.py — 收割：原始会话轨迹 → 紧凑事实索引。

这一段是整条生命周期的生死线：**零模型成本、纯解析、可重跑**。
它不理解语义，不判断“这次失败重不重要”，只做三件机械工作：

1. 扫描调用方给出的轨迹目录（`.jsonl` / `.json` / `.md`）；
2. 把每次运行压成一行紧凑事实，追加到 `trajectory-index.jsonl`；
3. 索引确实落盘后，才推进 harvest 自己的水位线。

事实索引继承 Hermes 生产版的核心 schema：
`fact_id/file/line/profile/run_id/ts/model/completed/turns/tool_calls/tool_counts/failures`。
"""
from __future__ import annotations

import hashlib
import json
import os
import re
from typing import Iterable

from .layout import layout_for
from .watermark import Watermark, append_jsonl, read_jsonl, utc_now_iso

TRAJECTORY_EXTENSIONS = (".jsonl", ".json", ".md", ".markdown")

# ShareGPT 风格的工具调用/工具返回信封。Hermes 生产轨迹使用这两个标签；
# 干净的 JSON 会话即使不包标签，也会走 structured message 兼容路径。
_TOOL_CALL_RE = re.compile(r"<tool_call>\s*(\{.*?\})\s*</tool_call>", re.S)
_TOOL_RESP_RE = re.compile(r"<tool_response>\s*(\{.*?\})\s*</tool_response>", re.S)

# 只在“执行结果明确失败”时记 failure，不把普通文本里碰巧出现的 error 当失败。
_FAILURE_EVENT_RE = re.compile(
    r"(?i)(?:exit[_ -]?code\s*[:=]\s*[1-9]|returncode\s*[:=]\s*[1-9]|"
    r"return_code\s*[:=]\s*[1-9]|status\s*[:=]\s*['\"]?(?:failed|failure|error|timeout|timed_out)|"
    r"timed?\s*out|traceback|exception|\b(?:403|404|429|500|502|503)\b)"
)

# 工具返回可能回显密钥。索引是耐久记录，不能成为第二个秘密仓库；
# 这里只保守处理最常见形状，绝不声称能替代上游采集端脱敏。
_TOKEN_RE = re.compile(
    r"\b(?:sk-or-[A-Za-z0-9_\-]{12,}|sk-[A-Za-z0-9]{20,}|ghp_[A-Za-z0-9]{20,}|"
    r"github_pat_[A-Za-z0-9_]{20,}|xox[baprs]-[A-Za-z0-9\-]{10,}|AIza[A-Za-z0-9_\-]{20,})\b"
)
_KV_SECRET_RE = re.compile(
    r"(?i)\b(api[_\-]?key|access[_\-]?token|refresh[_\-]?token|password|passwd|secret|"
    r"authorization|bearer|credential)\b\s*[:=]\s*[^\s,;\"']{6,}"
)

_MD_ROLE_RE = re.compile(
    r"^\s{0,3}(?:#{1,6}\s+|\*\*)?(user|human|assistant|gpt|tool|system)(?:\*\*)?\s*[:：]?\s*(.*)$",
    re.I,
)


def _scrub(text: str) -> str:
    """best-effort 密钥擦除；失败时返回原文，收割永远不能因此中断。"""
    if not isinstance(text, str) or len(text) < 8:
        return text
    try:
        text = _TOKEN_RE.sub("[REDACTED]", text)
        text = _KV_SECRET_RE.sub(lambda m: f"{m.group(1)}=[REDACTED]", text)
    except Exception:
        return text
    return text


def _json_payloads(text: str):
    """递归解 JSON 信封，包括 result/content/output/error 里二次编码的字符串。"""
    stack = [text]
    seen = 0
    while stack and seen < 8:
        raw = stack.pop()
        seen += 1
        try:
            value = json.loads(raw) if isinstance(raw, str) else raw
        except (TypeError, ValueError):
            continue
        yield value
        if isinstance(value, str):
            stack.append(value)
        elif isinstance(value, dict):
            for key in ("result", "content", "output", "error"):
                child = value.get(key)
                if isinstance(child, (str, dict, list)):
                    stack.append(child)
        elif isinstance(value, list):
            stack.extend(v for v in value if isinstance(v, (str, dict, list)))


def _structured_failure(text: str) -> bool:
    """解码后的结构体带有失败状态或非零退出码时，才算明确失败。"""
    for value in _json_payloads(text):
        if not isinstance(value, dict):
            continue
        if value.get("success") is False:
            return True
        status = str(value.get("status") or "").strip().lower()
        if status in {"failed", "failure", "error", "timeout", "timed_out"}:
            return True
        for key in ("exit_code", "returncode", "exitCode", "return_code"):
            raw = value.get(key)
            try:
                if raw is not None and int(raw) != 0:
                    return True
            except (TypeError, ValueError):
                continue
    return False


def _is_failure_response(text: str) -> bool:
    """识别工具返回是否代表执行失败。

    这里继承生产版最重要的教训：长 stdout 可能把真正的 traceback 挤出窗口，
    所以先递归解 JSON 信封，再退回小窗口正则。普通文本里出现“error”
    不足以定罪。
    """
    full = str(text or "")
    if not full:
        return False
    if _structured_failure(full):
        return True
    return bool(_FAILURE_EVENT_RE.search(full[:800]))


def _failure_snippet(text: str, head: int = 160, tail: int = 320) -> str:
    """保留工具头和末尾 traceback 帧；真实错误通常在最后几行。"""
    text = _scrub(str(text or ""))
    if len(text) <= head + tail:
        return text
    return text[:head] + " … " + text[-tail:]


def split_run_filename(stem: str) -> tuple[str, str]:
    """`<profile>-run-<...>` → `(profile, run_id)`。

    生产版用硬编码 profile 前缀处理带连字符的名字。独立包不认识任何特定
    profile，因此改用 `-run-` 作为稳定边界；没有边界时退回第一个连字符。
    """
    if "-run-" in stem:
        profile, run_id = stem.split("-run-", 1)
        return profile or "default", "run-" + run_id
    profile, sep, run_id = stem.partition("-")
    if not sep:
        return "default", stem
    return profile or "default", run_id


def _content_to_text(value) -> str:
    """把多种消息 content 形状压成文本，供确定性正则解析。"""
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        parts = []
        for item in value:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict):
                if isinstance(item.get("text"), str):
                    parts.append(item["text"])
                elif isinstance(item.get("content"), str):
                    parts.append(item["content"])
        return "\n".join(parts)
    if isinstance(value, (dict, tuple)):
        return json.dumps(value, ensure_ascii=False)
    return str(value)


def _turn_role(turn: dict) -> str:
    role = str(turn.get("from") or turn.get("role") or "").strip().lower()
    if role in {"assistant", "ai", "model"}:
        return "gpt"
    if role in {"human", "user"}:
        return "human"
    return role


def _iter_tag_json(text: str, pattern: re.Pattern) -> Iterable[dict]:
    for match in pattern.finditer(text):
        try:
            value = json.loads(match.group(1))
        except ValueError:
            continue
        if isinstance(value, dict):
            yield value


def _as_bool(value) -> bool:
    """宽松解析布尔字段；字符串 "false" 不应该因为非空而变成 True。"""
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value != 0
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true", "yes", "y", "completed"}
    return False


def _extract_entry_facts(entry: dict, fname: str, line_no: int,
                         profile: str, run_id: str, source_format: str) -> dict | None:
    """把一条会话 entry 压成一行事实；坏 entry 返回 None。"""
    if not isinstance(entry, dict):
        return None
    conversations = entry.get("conversations") or entry.get("messages") or []
    if not isinstance(conversations, list):
        conversations = []

    tool_counts: dict[str, int] = {}
    failures: list[dict] = []
    n_calls = 0

    for turn in conversations:
        if not isinstance(turn, dict):
            continue
        role = _turn_role(turn)
        value = _content_to_text(turn.get("value") if "value" in turn else turn.get("content"))

        if role == "gpt":
            # 路径一：ShareGPT 文本里的 <tool_call>{...}</tool_call>。
            for call in _iter_tag_json(value, _TOOL_CALL_RE):
                name = str(call.get("name") or "?")
                tool_counts[name] = tool_counts.get(name, 0) + 1
                n_calls += 1
            # 路径二：结构化消息里的 tool_calls 数组（兼容常见 JSON 会话）。
            structured = turn.get("tool_calls") or turn.get("toolCalls") or []
            if isinstance(structured, list):
                for call in structured:
                    if not isinstance(call, dict):
                        continue
                    function = call.get("function") if isinstance(call.get("function"), dict) else {}
                    name = str(call.get("name") or function.get("name") or "?")
                    tool_counts[name] = tool_counts.get(name, 0) + 1
                    n_calls += 1

        elif role == "tool":
            response_payloads = list(_iter_tag_json(value, _TOOL_RESP_RE))
            if response_payloads:
                for resp in response_payloads:
                    name = str(resp.get("name") or turn.get("name") or "?")
                    content = resp.get("content")
                    text = content if isinstance(content, str) else json.dumps(content, ensure_ascii=False)
                    if _is_failure_response(text):
                        failures.append({"tool": name, "snippet": _failure_snippet(text)})
            else:
                # 无标签的结构化 tool turn：整段 content 就是工具结果。
                name = str(turn.get("name") or "?")
                if _is_failure_response(value):
                    failures.append({"tool": name, "snippet": _failure_snippet(value)})

    try:
        identity_payload = json.dumps(entry, ensure_ascii=False, sort_keys=True)
    except (TypeError, ValueError):
        identity_payload = repr(entry)
    identity = f"{fname}:{line_no}:{identity_payload}"
    fact_id = hashlib.sha256(identity.encode("utf-8")).hexdigest()[:20]

    return {
        "fact_id": fact_id,
        "file": fname,
        "line": line_no,
        "profile": profile,
        "run_id": run_id,
        "ts": entry.get("timestamp") or entry.get("ts") or "",
        "model": str(entry.get("model") or ""),
        "completed": _as_bool(entry.get("completed")),
        "turns": len(conversations),
        "tool_calls": n_calls,
        "tool_counts": tool_counts,
        "failures": failures[:8],
        "source_format": source_format,
    }


def _looks_like_turn(value) -> bool:
    return isinstance(value, dict) and ("from" in value or "role" in value) and (
        "value" in value or "content" in value or "tool_calls" in value
    )


def _entry_from_unknown_json(value) -> list[dict]:
    """把常见 JSON 会话形状统一成 entry 列表。"""
    if isinstance(value, dict):
        for key in ("entries", "trajectory", "sessions"):
            if isinstance(value.get(key), list):
                return [item for item in value[key] if isinstance(item, dict)]
        if isinstance(value.get("conversations"), list) or isinstance(value.get("messages"), list):
            return [value]
        return []
    if isinstance(value, list):
        if value and all(_looks_like_turn(item) for item in value):
            return [{"conversations": value}]
        return [item for item in value if isinstance(item, dict)]
    return []


def _facts_from_json_value(value, fname: str, line_no: int,
                           profile: str, run_id: str, source_format: str) -> list[dict]:
    """把一个已解码 JSON 值转成事实；兼容 entry、entry 列表和裸消息列表。"""
    entries = _entry_from_unknown_json(value)
    if not entries and isinstance(value, dict):
        entries = [value]
    facts: list[dict] = []
    for entry in entries:
        fact = _extract_entry_facts(entry, fname, line_no, profile, run_id, source_format)
        if fact:
            facts.append(fact)
    return facts


def _parse_jsonish_file(path: str, fname: str, profile: str, run_id: str) -> list[dict]:
    """解析 `.jsonl` / `.json`。JSONL 的每一行仍对应生产版的一次运行。"""
    ext = os.path.splitext(fname)[1].lower()
    with open(path, encoding="utf-8") as fh:
        text = fh.read()

    if ext == ".jsonl":
        facts: list[dict] = []
        for line_no, line in enumerate(text.splitlines(), 1):
            line = line.strip()
            if not line:
                continue
            try:
                value = json.loads(line)
            except ValueError:
                continue
            facts.extend(_facts_from_json_value(
                value, fname, line_no, profile, run_id, "sharegpt-jsonl"))
        return facts

    # `.json` 优先按完整 JSON 解析；若它其实是误命名的 JSONL，再逐行兜底。
    try:
        whole = json.loads(text)
    except ValueError:
        facts = []
        for line_no, line in enumerate(text.splitlines(), 1):
            line = line.strip()
            if not line:
                continue
            try:
                value = json.loads(line)
            except ValueError:
                continue
            facts.extend(_facts_from_json_value(
                value, fname, line_no, profile, run_id, "jsonl-in-json"))
        return facts
    return _facts_from_json_value(whole, fname, 1, profile, run_id, "json")


def _markdown_meta(text: str) -> dict:
    """读取 Markdown 顶部最常见的 timestamp/model/completed 键。"""
    meta: dict[str, object] = {}
    for line in text.splitlines()[:30]:
        m = re.match(r"^\s*(timestamp|ts|model|completed)\s*[:=]\s*(.+?)\s*$", line, re.I)
        if not m:
            continue
        key = m.group(1).lower()
        value: object = m.group(2).strip().strip('"\'')
        if key == "completed":
            value = str(value).lower() in {"1", "true", "yes", "y"}
        meta["timestamp" if key == "ts" else key] = value
    return meta


def _parse_markdown_file(path: str, fname: str, profile: str, run_id: str) -> list[dict]:
    """解析 Markdown 会话。

    推荐的 Markdown 形状是 `## assistant` / `## tool` 分段，工具负载仍用
    ShareGPT 标签。对无结构散文，本函数只把它当成一次会话，不假装能恢复
    不存在的工具边界。
    """
    with open(path, encoding="utf-8") as fh:
        text = fh.read()
    meta = _markdown_meta(text)
    turns: list[dict] = []
    current_role: str | None = None
    current_lines: list[str] = []

    def flush() -> None:
        nonlocal current_role, current_lines
        if current_role is not None:
            turns.append({"from": current_role, "value": "\n".join(current_lines).strip()})
        current_role = None
        current_lines = []

    in_frontmatter = False
    for line_no, line in enumerate(text.splitlines(), 1):
        stripped = line.strip()
        # 顶部 YAML-ish front matter 和 timestamp/model/completed 是元数据，
        # 不应该被误算成第一段 human 发言。无结构散文仍会在首个非元数据行
        # 进入 human fallback。
        if line_no == 1 and stripped == "---":
            in_frontmatter = True
            continue
        if in_frontmatter:
            if stripped == "---":
                in_frontmatter = False
            continue
        if current_role is None and (
            not stripped or re.match(r"^(timestamp|ts|model|completed)\s*[:=]", stripped, re.I)
        ):
            continue

        match = _MD_ROLE_RE.match(line)
        if match:
            flush()
            role = match.group(1).lower()
            current_role = "gpt" if role == "assistant" else role
            rest = match.group(2) or ""
            current_lines = [rest] if rest else []
        else:
            if current_role is None:
                current_role = "human"
                current_lines = []
            current_lines.append(line)
    flush()

    entry = {
        "timestamp": meta.get("timestamp", ""),
        "model": meta.get("model", ""),
        "completed": bool(meta.get("completed", False)),
        "conversations": turns,
    }
    fact = _extract_entry_facts(entry, fname, 1, profile, run_id, "markdown")
    return [fact] if fact else []


def parse_trajectory_file(path: str) -> list[dict]:
    """解析一个轨迹文件为事实列表；单文件坏掉时返回空列表而不是炸掉整段。"""
    fname = os.path.basename(path)
    profile, run_id = split_run_filename(os.path.splitext(fname)[0])
    ext = os.path.splitext(fname)[1].lower()
    try:
        if ext in {".jsonl", ".json"}:
            return _parse_jsonish_file(path, fname, profile, run_id)
        if ext in {".md", ".markdown"}:
            return _parse_markdown_file(path, fname, profile, run_id)
    except (OSError, UnicodeDecodeError):
        return []
    except Exception:
        # 收割是生命周期里必须最钝、最稳的一段：一个结构怪异的文件只能进入
        # 重试/错误集合，不能把整次扫描炸掉。真正的解析 bug 仍会通过
        # `no_parseable_facts` 持续可见，而不是静默成功。
        return []
    return []


def _fingerprint(path: str) -> dict | None:
    """内容指纹：size + sha256。比 mtime 更能抵抗无意义 touch。"""
    try:
        digest = hashlib.sha256()
        size = 0
        with open(path, "rb") as fh:
            for chunk in iter(lambda: fh.read(1024 * 1024), b""):
                size += len(chunk)
                digest.update(chunk)
        return {"size": size, "sha256": digest.hexdigest()}
    except OSError:
        return None


def run_harvest(root: str, *, trajectory_dir: str | None = None,
                index_path: str | None = None, watermark_path: str | None = None,
                exclude_profiles: Iterable[str] | None = None,
                dry_run: bool = False) -> dict:
    """运行收割段。

    返回一个普通 dict，方便 CLI JSON 打印、cron 台账或测试断言。
    失败纪律：索引追加失败时不推进水位线；单个坏文件只记入 `errors`，
    不阻止其他文件入库。
    """
    layout = layout_for(root)
    trajectory_dir = trajectory_dir or layout.trajectories_dir
    index_path = index_path or layout.index_path
    watermark_path = watermark_path or layout.harvest_watermark_path
    excluded = {str(item) for item in (exclude_profiles or [])}

    wm = Watermark(watermark_path, {"processed": {}})
    processed_raw = wm.get("processed", {})
    processed: dict[str, dict] = dict(processed_raw) if isinstance(processed_raw, dict) else {}

    files_seen = 0
    skipped_profiles = 0
    new_files = 0
    new_runs = 0
    parse_errors: list[dict] = []
    pending_rows: list[dict] = []
    durable_files: dict[str, dict] = {}
    present_files: set[str] = set()

    indexed_ids = {str(row.get("fact_id")) for row in read_jsonl(index_path) if row.get("fact_id")}

    if os.path.isdir(trajectory_dir):
        for fname in sorted(os.listdir(trajectory_dir)):
            ext = os.path.splitext(fname)[1].lower()
            if ext not in TRAJECTORY_EXTENSIONS:
                continue
            path = os.path.join(trajectory_dir, fname)
            if not os.path.isfile(path):
                continue
            files_seen += 1
            present_files.add(fname)
            fp = _fingerprint(path)
            if fp is None or fp.get("size") == 0:
                continue
            if processed.get(fname) == fp:
                continue

            profile, _run_id = split_run_filename(os.path.splitext(fname)[0])
            if profile in excluded:
                durable_files[fname] = fp
                skipped_profiles += 1
                continue

            facts = parse_trajectory_file(path)
            if not facts:
                parse_errors.append({"file": fname, "error": "no_parseable_facts"})
                continue

            fresh = [row for row in facts if str(row.get("fact_id")) not in indexed_ids]
            pending_rows.extend(fresh)
            indexed_ids.update(str(row.get("fact_id")) for row in fresh)
            new_runs += len(fresh)
            if fresh:
                new_files += 1
            # 解析成功后，无论这些事实是新追加还是早已在索引里，只要追加
            # 阶段成功，就可以安全标记本文件。失败文件不标记，下次自然重试。
            durable_files[fname] = fp

    result = {
        "status": "ok",
        "stage": "harvest",
        "files_seen": files_seen,
        "new_files": new_files,
        "new_runs": new_runs,
        "skipped_profiles": skipped_profiles,
        "errors": parse_errors[:20],
        "trajectory_dir": trajectory_dir,
        "index_path": index_path,
        "watermark_path": watermark_path,
    }

    if dry_run:
        result["status"] = "dry_run"
        result["would_append"] = pending_rows[:5]
        return result

    if pending_rows:
        try:
            append_jsonl(index_path, pending_rows)
        except OSError as exc:
            result.update({"status": "error", "error": f"index append: {exc}", "new_files": 0, "new_runs": 0})
            return result

    # prune 可能已删掉原始文件。水位线在这里自愈，避免越积越长。
    for missing in sorted(set(processed) - present_files):
        processed.pop(missing, None)
    processed.update(durable_files)

    run_state = {
        "status": "ok",
        "files_seen": files_seen,
        "new_files": new_files,
        "new_runs": new_runs,
        "errors": len(parse_errors),
        "at": utc_now_iso(),
    }
    try:
        wm.update(processed=processed, last_run=run_state)
    except OSError as exc:
        result.update({"status": "error", "error": f"watermark save: {exc}"})
        return result

    result["processed_files"] = len(processed)
    return result
