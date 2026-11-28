"""trajectory-cycle.py — nightly harvest -> distill -> prune for background
agent trajectories (2026-10-23, user-blessed design).

Context: foreground sessions live in the session store, but cron-spawned
oneshot agents (explore-nightly etc.) used to die with their conversation.
trajectory_capture.py (installed by hermes-oneshot-file.py) now writes each
background run to state/trajectories/<profile>-<run_id>.jsonl in ShareGPT
JSONL. This job is the consumer of that stream:

  A. harvest  — deterministic, zero model cost: parse new trajectory files
     into compact per-run facts (tool sequence, failures, sizes, model,
     completed) appended to state/trajectory-index.jsonl.
  B. distill  — ONE bounded LLM pass over the undistilled facts via the FREE
     model pool (execution_route_args(task_class="bounded")). The model only
     extracts: recurring failure patterns + per-profile portrait/taste
     observations + capability demands. It never writes anything and never
     builds anything; this script writes the graph nodes (private:agent)
     deterministically. Per the 2026-10-23 user rule, judgment-heavy work
     (new tools, code fixes) must NOT run on free models — such needs surface
     as demand nodes for the paid-side build-nightly builder.
  C. prune    — delete raw trajectory files older than the retention window
     (indexed or not). The compact index is the durable record; raw
     trajectories are consumables (user rule: processed logs get thrown away,
     the disk must never silently fill).

Architecture (2026-10-23 user ruling: decouple, don't pile everything into
one task): three independent cron jobs run `--stage harvest|distill|prune`.
The stages share exactly one contract — the append-only index file — and
nothing else:

  harvest  owns state/trajectory-harvest-state.json (its watermark);
           appends to the index. Cadence: every 6h (cheap, deterministic).
  distill  owns state/trajectory-distill-state.json (its cursor); READS the
           index and the graph; touches no raw files. Cadence: nightly.
  prune    owns NO state; reads the harvest watermark read-only and derives
           the rest from mtimes. Cadence: daily.

Why decoupled (the failure modes this fixes): a distill timeout can no
longer lose the harvest watermark (state used to be saved once at job end);
a pool outage only skips distill, never blocks indexing or cleanup; each
stage can change cadence, be re-run, or be replaced without touching the
others. Re-running any stage is safe: harvest is idempotent per file+size,
distill re-reads with an overlap window and graph writes dedup at the
statement level, prune is a pure mtime sweep.

Fail-open within each stage: any stage failure is logged and the job still
exits 0 (cron noise discipline) — "nothing to do" is a normal skip.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
import time
import uuid

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import paths as P  # noqa: E402

HERMES_DATA = P.HERMES_DATA
TRAJ_DIR = os.path.join(HERMES_DATA, "state", "trajectories")
INDEX_PATH = os.path.join(HERMES_DATA, "state", "trajectory-index.jsonl")
# 三阶段各自独立的状态文件（解耦后互不写对方的状态）：
#   harvest 拥有 processed 水位线；distill 拥有自己的游标；prune 只读 harvest
#   状态、不写任何共享状态（harvest 下次遇到已删文件会自愈清理）。
HARVEST_STATE_PATH = os.path.join(HERMES_DATA, "state", "trajectory-harvest-state.json")
DISTILL_STATE_PATH = os.path.join(HERMES_DATA, "state", "trajectory-distill-state.json")
CANDIDATES_PATH = os.path.join(HERMES_DATA, "state", "trajectory-candidates.jsonl")
CANDIDATE_STATE_PATH = os.path.join(HERMES_DATA, "state", "trajectory-candidate-state.json")
GRAPH_DB = P.GRAPH_DB
ONESHOT = os.path.join(HERMES_DATA, "scripts", "hermes-oneshot-file.py")
SECRETS = os.path.join(HERMES_DATA, "secrets.env")

RETENTION_DAYS = float(os.environ.get("TRAJECTORY_RETENTION_DAYS", "7"))
INDEX_RETENTION_DAYS = float(os.environ.get("TRAJECTORY_INDEX_RETENTION_DAYS", "90"))
# distill 游标回退重叠窗口：上次成功蒸馏之后再往前多看一眼，兜住时钟偏移/
# 补索引的旧行；重复蒸馏无害——图谱写入有 statement 级去重。
DISTILL_OVERLAP_DAYS = float(os.environ.get("TRAJECTORY_DISTILL_OVERLAP_DAYS", "1"))
SELF_PROFILE = "trajectory-cycle"  # our own distill runs are not raw material

# ShareGPT payload tags, assembled from parts so no literal tag text sits in
# this source. Assistant turns embed tool_call JSON; tool turns embed
# tool_response payloads.
_TC_OPEN = "<" + "tool_call" + ">"
_TC_CLOSE = "</" + "tool_call" + ">"
_TR_OPEN = "<" + "tool_response" + ">"
_TR_CLOSE = "</" + "tool_response" + ">"
_TOOL_CALL_RE = re.compile(_TC_OPEN + r"\s*(\{.*?\})\s*" + _TC_CLOSE, re.S)
_TOOL_RESP_RE = re.compile(_TR_OPEN + r"\s*(\{.*?\})\s*" + _TR_CLOSE, re.S)
_ERROR_HINT_RE = re.compile(
    r"(?i)\b(error|failed|failure|exception|traceback|timeout|timed out|denied|"
    r"已阻止|失败|错误|超时|无法|不存在|not found|403|404|429|500|502|503)\b"
)
_FAILURE_EVENT_RE = re.compile(r"(?i)(?:exit[_ -]?code\s*[:=]\s*[1-9]|returncode\s*[:=]\s*[1-9]|"
                               r"status\s*[:=]\s*['\"]?(?:failed|error|timeout)|"
                               r"timed?\s*out|traceback|exception|\b(?:403|404|429|500|502|503)\b)")


def _json_payloads(text: str):
    """Decode JSON envelopes nested in a tool response, string-encoded levels included."""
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
    """True when a decoded payload carries an explicit failure status or non-zero exit."""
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
    """Accept explicit execution failures, not arbitrary output containing error words.

    2026-11-20（信号 node-3f60ca00）：execute_code 抛异常时结果是 JSON
    ``{"status": "error", "exit_code": 1, ...}``。旧正则 ``status\s*[:=]`` 在键名后
    紧跟引号时永不命中，只剩前 800 字符里碰巧出现 traceback 才会判失败——长 stdout
    会把 traceback 挤出窗口，失败于是被记成 success。现在先递归解 JSON 信封
    （含 result/content 里二次编码的字符串），不再依赖字符窗口。
    """
    full = str(text or "")
    compact = full[:800]
    if not compact:
        return False
    failed_status = re.search(
        r'\\?"status\\?"\s*:\s*\\?"(?:failed|failure|error|timeout|timed_out)\\?"', compact, re.I)
    # Nested successful production logs are common terminal output and must not
    # be promoted to a failure merely because they contain the word "failed".
    if '"event": "unit-done"' in compact or '"event":"unit-done"' in compact:
        return bool(failed_status)
    if full.lstrip()[:1] in "{[" or failed_status:
        if _structured_failure(full):
            return True
    return bool(_FAILURE_EVENT_RE.search(compact))


def _failure_snippet(text: str, head: int = 160, tail: int = 320) -> str:
    """Keep the tool header and the final traceback frames in one snippet.

    Tracebacks put the executor frame first and the real error last. A
    head-only slice made the distiller blame hermes_kernel_runner.py for
    errors that were actually raised by the cell or the script.
    """
    text = str(text or "")
    if len(text) <= head + tail:
        return text
    return text[:head] + " … " + text[-tail:]


# Known profile prefixes for trajectory filenames (<profile>-run-...). Longest
# first: trajectory-cycle itself contains a hyphen, so a naive partition("-")
# would truncate it to "trajectory" and defeat the self-skip below.
_PROFILE_PREFIXES = ("trajectory-cycle", "operator", "research", "default",
                     "main", "docs", "social")


def _split_run_filename(stem: str) -> tuple[str, str]:
    """'<profile>-run-<ts>-<pid>-<uuid>' -> (profile, run_id)."""
    for prefix in _PROFILE_PREFIXES:
        if stem.startswith(prefix + "-"):
            return prefix, stem[len(prefix) + 1:]
    profile, _, run_id = stem.partition("-")
    return profile, run_id


def _log(msg: str) -> None:
    print(f"[trajectory-cycle] {msg}", flush=True)


def _load_state(path: str) -> dict:
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _save_state(state: dict, path: str) -> None:
    tmp = path + ".tmp"
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(state, fh, ensure_ascii=False, indent=1)
        os.replace(tmp, path)
    except OSError as exc:
        _log(f"state save failed ({os.path.basename(path)}, non-fatal): {exc}")


def _trace(status: str, summary: str, **details) -> None:
    try:
        from hermes_runtime_trace import record
        record("trajectory-cycle", status, summary, **details)
    except Exception:
        pass


# ---------------------------------------------------------------- stage A
def _parse_trajectory_file(path: str) -> list[dict]:
    """Parse a per-run ShareGPT JSONL file into compact, addressable facts."""
    runs: list[dict] = []
    fname = os.path.basename(path)
    profile, run_id = _split_run_filename(os.path.splitext(fname)[0])
    try:
        with open(path, encoding="utf-8") as fh:
            for line_no, line in enumerate(fh, 1):
                line = line.strip()
                if not line:
                    continue
                try:
                    entry = json.loads(line)
                except ValueError:
                    continue
                conversations = entry.get("conversations") or []
                tool_counts: dict[str, int] = {}
                failures: list[dict] = []
                n_calls = 0
                for turn in conversations:
                    if not isinstance(turn, dict):
                        continue
                    role = turn.get("from")
                    value = str(turn.get("value") or "")
                    if role == "gpt":
                        for m in _TOOL_CALL_RE.finditer(value):
                            try:
                                call = json.loads(m.group(1))
                            except ValueError:
                                continue
                            name = str(call.get("name") or "?")
                            tool_counts[name] = tool_counts.get(name, 0) + 1
                            n_calls += 1
                    elif role == "tool":
                        for m in _TOOL_RESP_RE.finditer(value):
                            try:
                                resp = json.loads(m.group(1))
                            except ValueError:
                                continue
                            name = str(resp.get("name") or "?")
                            content = resp.get("content")
                            text = content if isinstance(content, str) else json.dumps(content, ensure_ascii=False)
                            if _is_failure_response(text):
                                failures.append({"tool": name, "snippet": _failure_snippet(text)})
                identity = f"{fname}:{line_no}:{json.dumps(entry, ensure_ascii=False, sort_keys=True)}"
                fact_id = hashlib.sha256(identity.encode("utf-8")).hexdigest()[:20]
                runs.append({
                    "fact_id": fact_id,
                    "file": fname,
                    "line": line_no,
                    "profile": profile,
                    "run_id": run_id,
                    "ts": entry.get("timestamp") or "",
                    "model": str(entry.get("model") or ""),
                    "completed": bool(entry.get("completed")),
                    "turns": len(conversations),
                    "tool_calls": n_calls,
                    "tool_counts": tool_counts,
                    "failures": failures[:8],
                })
    except OSError:
        return []
    return runs


def _read_index_rows() -> list[dict]:
    rows: list[dict] = []
    try:
        with open(INDEX_PATH, encoding="utf-8") as fh:
            for line in fh:
                try:
                    row = json.loads(line)
                except (TypeError, ValueError):
                    continue
                if isinstance(row, dict):
                    rows.append(row)
    except OSError:
        pass
    return rows


def _candidate_key(value: str) -> str:
    value = re.sub(r"(?i)\b(?:error|exception|failed|failure|timeout|timed out)\b", "failure", value)
    value = re.sub(r"\d+", "#", value.lower())
    return re.sub(r"\s+", " ", value).strip()[:160]


def _candidate_id(kind: str, key: str) -> str:
    return hashlib.sha256(f"{kind}:{key}".encode("utf-8")).hexdigest()[:20]


def coarse_extract_candidates(rows: list[dict]) -> list[dict]:
    """Turn compact facts into bounded, explainable candidates without a model.

    A single observation remains a candidate with low confidence; it is never
    promoted into a global rule. Repeated evidence raises confidence and is
    what makes failure patterns and automation candidates actionable later.
    """
    failures: dict[str, dict] = {}
    tools: dict[str, dict] = {}
    observations: dict[str, dict] = {}
    for row in rows:
        fact_id = str(row.get("fact_id") or "").strip()
        if not fact_id:
            continue
        profile = str(row.get("profile") or "unknown")
        tool_counts = row.get("tool_counts") if isinstance(row.get("tool_counts"), dict) else {}
        tool_key = ",".join(sorted(str(k) for k, v in tool_counts.items() if int(v or 0) > 0))
        if tool_key:
            item = tools.setdefault(tool_key, {"evidence": [], "profiles": set(), "support": 0})
            item["evidence"].append(fact_id)
            item["profiles"].add(profile)
            item["support"] += 1
        for failure in row.get("failures") or []:
            if not isinstance(failure, dict):
                continue
            tool = str(failure.get("tool") or "?")
            snippet = str(failure.get("snippet") or "failure")
            key = f"{tool}:{_candidate_key(snippet)}"
            item = failures.setdefault(key, {"tool": tool, "snippet": snippet[:160],
                                               "evidence": [], "profiles": set()})
            item["evidence"].append(fact_id)
            item["profiles"].add(profile)
        obs_key = _candidate_key(f"profile={profile};tools={tool_key or 'none'};completed={bool(row.get('completed'))}")
        item = observations.setdefault(obs_key, {"observation": obs_key, "evidence": [], "profiles": set()})
        item["evidence"].append(fact_id)
        item["profiles"].add(profile)

    out: list[dict] = []
    for key, item in failures.items():
        evidence = sorted(set(item["evidence"]))
        support = len(evidence)
        out.append({
            "candidate_id": _candidate_id("failure_pattern", key),
            "kind": "failure_pattern",
            "summary": f"{item['tool']} repeatedly reported {item['snippet'][:100]}",
            "evidence": evidence[:20], "profiles": sorted(item["profiles"]),
            "support_count": support, "confidence": round(min(0.9, 0.35 + 0.2 * max(0, support - 1)), 2),
            "status": "candidate", "source": "trajectory-harvest",
        })
    for key, item in tools.items():
        evidence = sorted(set(item["evidence"]))
        support = len(evidence)
        if support < 2:
            continue
        out.append({
            "candidate_id": _candidate_id("automation_candidate", key),
            "kind": "automation_candidate",
            "summary": f"Repeated tool sequence: {key}", "evidence": evidence[:20],
            "profiles": sorted(item["profiles"]), "support_count": support,
            "confidence": round(min(0.85, 0.4 + 0.15 * (support - 1)), 2),
            "status": "candidate", "source": "trajectory-harvest",
        })
    for key, item in observations.items():
        evidence = sorted(set(item["evidence"])
        )
        out.append({
            "candidate_id": _candidate_id("prompt_or_tool_observation", key),
            "kind": "prompt_or_tool_observation", "summary": item["observation"],
            "evidence": evidence[:20], "profiles": sorted(item["profiles"]),
            "support_count": len(evidence),
            "confidence": round(min(0.7, 0.3 + 0.1 * max(0, len(evidence) - 1)), 2),
            "status": "candidate", "source": "trajectory-harvest",
        })
    return out


def append_candidate_rows(rows: list[dict], path: str | None = None) -> int:
    """Upsert candidates by stable ID while retaining cumulative evidence."""
    target = path or CANDIDATES_PATH
    if not rows:
        return 0
    existing: list[dict] = []
    by_id: dict[str, dict] = {}
    try:
        with open(target, encoding="utf-8") as fh:
            for line in fh:
                try:
                    value = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(value, dict):
                    continue
                candidate_id = str(value.get("candidate_id") or "")
                if not candidate_id or candidate_id in by_id:
                    continue
                existing.append(value)
                by_id[candidate_id] = value
    except OSError:
        pass
    changed = 0
    for row in rows:
        candidate_id = str(row.get("candidate_id") or "")
        if not candidate_id:
            continue
        current = by_id.get(candidate_id)
        if current is None:
            value = dict(row)
            by_id[candidate_id] = value
            existing.append(value)
            changed += 1
            continue
        old_evidence = [str(item) for item in current.get("evidence") or []]
        new_evidence = [str(item) for item in row.get("evidence") or []]
        evidence = list(dict.fromkeys(old_evidence + new_evidence))
        old_profiles = [str(item) for item in current.get("profiles") or []]
        new_profiles = [str(item) for item in row.get("profiles") or []]
        profiles = list(dict.fromkeys(old_profiles + new_profiles))
        merged = dict(current)
        merged["evidence"] = evidence[:20]
        merged["profiles"] = profiles
        merged["support_count"] = max(int(current.get("support_count") or 0),
                                      int(row.get("support_count") or 0), len(evidence))
        merged["confidence"] = max(float(current.get("confidence") or 0),
                                   float(row.get("confidence") or 0))
        if merged != current:
            current.clear()
            current.update(merged)
            changed += 1
    if not changed:
        return 0
    os.makedirs(os.path.dirname(target), exist_ok=True)
    tmp = target + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        for row in existing:
            fh.write(json.dumps(row, ensure_ascii=False, sort_keys=True) + "\n")
    os.replace(tmp, target)
    return changed


def stage_harvest(dry_run: bool = False) -> tuple[int, int]:
    """Index traces and persist coarse candidates before any model call."""
    state = _load_state(HARVEST_STATE_PATH)
    processed = state.setdefault("processed", {})
    files_seen = 0
    new_files = 0
    new_runs = 0
    lines: list[str] = []
    durable_files: dict[str, int] = {}
    indexed_ids = {str(row.get("fact_id")) for row in _read_index_rows()
                    if row.get("fact_id")}
    if os.path.isdir(TRAJ_DIR):
        for fname in sorted(os.listdir(TRAJ_DIR)):
            if not fname.endswith(".jsonl"):
                continue
            files_seen += 1
            path = os.path.join(TRAJ_DIR, fname)
            try:
                size = os.path.getsize(path)
            except OSError:
                continue
            if size == 0:
                continue
            prev = processed.get(fname)
            if prev is not None and prev.get("size") == size:
                continue
            stem = os.path.splitext(fname)[0]
            profile = _split_run_filename(stem)[0]
            if profile == SELF_PROFILE:
                processed[fname] = {"size": size}
                continue
            runs = _parse_trajectory_file(path)
            if not runs:
                continue
            fresh_runs = [run for run in runs if str(run.get("fact_id")) not in indexed_ids]
            lines.extend(json.dumps(run, ensure_ascii=False) for run in fresh_runs)
            indexed_ids.update(str(run.get("fact_id")) for run in fresh_runs)
            new_runs += len(fresh_runs)
            if runs:
                # Parsing succeeded; all facts from this snapshot are either
                # newly appended or already present by fact_id.
                durable_files[fname] = size
                if fresh_runs:
                    new_files += 1

    if dry_run:
        return new_files, new_runs
    run_state = {"status": "ok", "files_seen": files_seen, "new_files": new_files,
                 "new_runs": new_runs, "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}
    if lines:
        try:
            os.makedirs(os.path.dirname(INDEX_PATH), exist_ok=True)
            with open(INDEX_PATH, "a", encoding="utf-8") as fh:
                fh.write("\n".join(lines) + "\n")
        except OSError as exc:
            run_state.update({"status": "error", "error": f"index append: {exc}"})
            state["last_run"] = run_state
            _save_state(state, HARVEST_STATE_PATH)
            _log(f"index append failed: {exc}")
            return 0, 0
    # Mark only files whose newly parsed facts made it into the durable index.
    # Empty/unchanged files are harmless; parse failures stay retryable.
    for fname, size in durable_files.items():
        processed[fname] = {"size": size}
    for fname in sorted(os.listdir(TRAJ_DIR)) if os.path.isdir(TRAJ_DIR) else []:
        if fname.endswith(".jsonl") and _split_run_filename(os.path.splitext(fname)[0])[0] == SELF_PROFILE:
            try:
                processed[fname] = {"size": os.path.getsize(os.path.join(TRAJ_DIR, fname))}
            except OSError:
                pass
    index_rows = _read_index_rows()
    candidate_state = _load_state(CANDIDATE_STATE_PATH)
    source_rows = int(candidate_state.get("source_rows") or 0)
    pending_rows = index_rows[source_rows:] if 0 <= source_rows <= len(index_rows) else index_rows
    try:
        candidate_count = append_candidate_rows(coarse_extract_candidates(pending_rows))
        candidate_state.update({"source_rows": len(index_rows), "last_run": run_state,
                                "candidate_count": candidate_count})
        _save_state(candidate_state, CANDIDATE_STATE_PATH)
    except OSError as exc:
        run_state.update({"status": "partial", "candidate_error": str(exc)[:200]})
        _log(f"candidate append failed (index retained): {exc}")
    state["last_run"] = run_state
    _save_state(state, HARVEST_STATE_PATH)
    return new_files, new_runs


def _read_undistilled() -> list[dict]:
    """Index rows newer than the distill cursor (with a small overlap for
    clock skew / late-indexed rows). Re-distilling is harmless: graph writes
    dedup at the statement level."""
    state = _load_state(DISTILL_STATE_PATH)
    cutoff: float | None = None
    last = str(state.get("last_distill_iso") or "")
    if last:
        try:
            from datetime import datetime, timezone
            dt = datetime.fromisoformat(last.replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            cutoff = dt.timestamp() - DISTILL_OVERLAP_DAYS * 86400
        except ValueError:
            cutoff = None
    out: list[dict] = []
    try:
        with open(INDEX_PATH, encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    row = json.loads(line)
                except ValueError:
                    continue
                ts = str(row.get("ts") or "")
                fresh = cutoff is None
                if ts and cutoff is not None:
                    try:
                        from datetime import datetime, timezone
                        dt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
                        if dt.tzinfo is None:
                            dt = dt.replace(tzinfo=timezone.utc)
                        fresh = dt.timestamp() >= cutoff
                    except ValueError:
                        fresh = True
                if fresh:
                    out.append(row)
    except OSError:
        return []
    # Hard bound: newest 60 runs keep the distill prompt small.
    return out[-60:]


# ---------------------------------------------------------------- stage B
def _load_secrets() -> None:
    try:
        with open(SECRETS, encoding="utf-8-sig") as fh:
            for line in fh:
                line = line.strip()
                if line and "=" in line and not line.startswith("#"):
                    k, v = line.split("=", 1)
                    k = k.strip()
                    if k and k not in os.environ:
                        os.environ[k] = v.strip()
    except OSError:
        pass


DISTILL_PROMPT = """你是轨迹蒸馏器。下面是后台 agent 最近运行的紧凑事实（JSON 行，每行一次运行）。
你的唯一任务：从这些事实里提取三类信号，输出严格 JSON（不要 markdown 代码围栏，不要任何解释文字）。

提取规则：
1) failure_patterns 失败模式：只在【同一个问题在 2 次以上运行重复出现】时登记。每条必须带
   evidence（出现该问题的 file 字段值列表）。pattern 用一句正常话描述现象，
   不许自造复合词，不许写"值得注意的是"这类套话。
2) portrait 画像：每个 profile 一条行为倾向观察——它反复用什么工具、在什么环节反复失败、
   它最近的实际关注方向。只写事实倾向，不写好坏评价，不臆测用户兴趣。
3) demands 需求：这次轨迹暴露的、现有工具/技能解决不了的能力缺口。每条一句话说清需要什么。
   注意：你只登记缺口信号，不设计工具，不写代码，不建议具体实现——建造由后台付费链路评估。
   读失败样本时先看 snippet 最后一行/最后一个 File 帧：hermes_kernel_runner.py 的帧只是执行器包装
   （行号随版本变化，84/118 都出现过），不是崩溃点；真实错误在它之后（SyntaxError/AttributeError 等）。

硬规则：没有证据的推断一条都不许写；证据不足就删掉该条；输出 JSON 的三个键必须存在
（可以是空数组）。

输出格式：
{"failure_patterns":[{"pattern":"...","evidence":"file1,file2","profiles":["main"]}],
 "portrait":[{"profile":"main","observation":"..."}],
 "demands":[{"profile":"main","need":"...","context":"trajectory-cycle"}]}

待蒸馏事实：
{facts}
"""


def _graph_write_nodes(nodes: list[dict]) -> int:
    """Insert distilled nodes into private:agent (mirrors resident-capability's
    direct-SQL convention; dedup on normalized statement core)."""
    import sqlite3
    from datetime import datetime, timezone
    written = 0
    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")
    try:
        con = sqlite3.connect(GRAPH_DB, timeout=5)
    except sqlite3.Error as exc:
        _log(f"graph open failed: {exc}")
        return 0
    try:
        for node in nodes:
            statement = str(node.get("statement") or "").strip()
            if not statement:
                continue
            kind = node.get("kind") or "self_model"
            tags = node.get("tags") or ["trajectory-cycle"]
            prefix = statement.split("：")[0] if "：" in statement else statement[:12]
            core = re.sub(r"\s+", "", statement)
            try:
                rows = con.execute(
                    "SELECT statement FROM graph_nodes WHERE namespace='private:agent' "
                    "AND kind=? AND status IN ('verified','active') AND statement LIKE ?",
                    (kind, prefix + "%"),
                ).fetchall()
            except sqlite3.Error:
                rows = []
            if any(re.sub(r"\s+", "", r[0])[:120] == core[:120] for r in rows):
                continue
            node_id = f"node-{uuid.uuid4()}"
            try:
                seq = con.execute("SELECT COALESCE(MAX(seq),0)+1 FROM graph_events").fetchone()[0]
                con.execute(
                    "INSERT INTO graph_nodes(id,namespace,kind,statement,aliases,assertion,source,scope,conditions,exceptions,"
                    "confidence,risk,visibility,status,tags,evidence_ids,created_at,updated_at,version) "
                    "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (node_id, "private:agent", kind, statement[:500], "[]", "machine_inferred",
                     '{"ref":"trajectory-cycle","summary":"Distilled from background agent trajectories"}',
                     node.get("scope") or "轨迹蒸馏", "后台运行产生轨迹时", "用户另行配置时",
                     float(node.get("confidence") or 0.6), "low", "core", "verified",
                     json.dumps(tags, ensure_ascii=False), "[]", now, now, seq),
                )
                con.commit()
                written += 1
            except sqlite3.Error as exc:
                _log(f"node insert failed ({statement[:40]}...): {exc}")
    finally:
        con.close()
    return written


def stage_distill() -> dict:
    """One bounded free-pool pass over undistilled facts; writes graph nodes.

    Owns DISTILL_STATE_PATH only. Reads the shared index (append-only
    contract with harvest) and the graph; never touches trajectory raw files
    or the harvest watermark.
    """
    state = _load_state(DISTILL_STATE_PATH)
    facts = _read_undistilled()
    if not facts:
        _log("distill: no recent facts, skip")
        return {"status": "skipped", "reason": "no_facts"}
    signal_rows = [r for r in facts if r.get("tool_calls") or r.get("failures")]
    if not signal_rows:
        _log("distill: no signal rows, skip")
        return {"status": "skipped", "reason": "no_signal"}
    compact = [
        {k: r.get(k) for k in ("file", "profile", "ts", "model", "completed",
                               "tool_counts", "failures")}
        for r in signal_rows
    ]
    prompt = DISTILL_PROMPT.replace(
        "{facts}", json.dumps(compact, ensure_ascii=False, indent=1)[:14000])
    _load_secrets()
    import tempfile
    fd, prompt_path = tempfile.mkstemp(suffix=".txt", prefix="trajectory-distill-")
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(prompt)
    env = os.environ.copy()
    env["HERMES_PROFILE"] = SELF_PROFILE
    env.setdefault("HERMES_HOME", HERMES_DATA)
    try:
        from model_routing import execution_route_args
        routed = execution_route_args(task_class="bounded")
    except Exception as exc:
        result = {"status": "skipped", "reason": f"route_error:{type(exc).__name__}",
                  "routing": {"task_class": "bounded", "policy": "free-preferred"}}
        state["last_attempt"] = result
        _save_state(state, DISTILL_STATE_PATH)
        _log(f"distill: route failed ({exc}); bounded/free-preferred route unavailable, skip")
        return result
    routing = {"task_class": "bounded", "policy": "free-preferred", "args": list(routed)}
    cmd = [sys.executable, ONESHOT, prompt_path, *routed, "--toolsets", "file"]
    t0 = time.time()
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True,
                              encoding="utf-8", errors="replace",
                              timeout=int(os.environ.get("TRAJECTORY_DISTILL_TIMEOUT", "420")),
                              env=env)
    except subprocess.TimeoutExpired:
        result = {"status": "skipped", "reason": "timeout", "routing": routing}
        state["last_attempt"] = result
        _save_state(state, DISTILL_STATE_PATH)
        _log("distill: oneshot timed out, skip")
        return result
    finally:
        try:
            os.remove(prompt_path)
        except OSError:
            pass
    duration_ms = int((time.time() - t0) * 1000)
    if proc.returncode != 0:
        result = {"status": "skipped", "reason": f"exit_{proc.returncode}", "routing": routing,
                  "error": (proc.stderr or proc.stdout or "")[-300:]}
        state["last_attempt"] = result
        _save_state(state, DISTILL_STATE_PATH)
        _log(f"distill: oneshot exit {proc.returncode}: {(proc.stderr or proc.stdout or '')[:200]}")
        return result
    out = (proc.stdout or "").strip()
    try:
        from output_parse import extract_json_object
        parsed = extract_json_object(out)
    except Exception:
        parsed = None
    if not isinstance(parsed, dict):
        result = {"status": "skipped", "reason": "no_json", "raw_head": out[:200],
                  "routing": routing}
        state["last_attempt"] = result
        _save_state(state, DISTILL_STATE_PATH)
        _log("distill: no JSON in output, skip")
        return result
    nodes: list[dict] = []
    for p in parsed.get("failure_patterns") or []:
        if not isinstance(p, dict) or not p.get("pattern"):
            continue
        profiles = p.get("profiles") or ["all"]
        statement = f"[失败模式] {str(p['pattern']).strip()}"
        if p.get("evidence"):
            statement += f" | 证据：{str(p['evidence'])[:120]}"
        nodes.append({
            "statement": statement, "kind": "pattern",
            "tags": ["failure_pattern", "trajectory-cycle"] + [f"agent:{x}" for x in profiles],
            "scope": "失败模式", "confidence": 0.65,
        })
    for p in parsed.get("portrait") or []:
        if not isinstance(p, dict) or not p.get("observation"):
            continue
        prof = str(p.get("profile") or "all")
        nodes.append({
            "statement": f"[画像] agent={prof}：{str(p['observation']).strip()}",
            "kind": "self_model",
            "tags": ["portrait", "trajectory-cycle", f"agent:{prof}"],
            "scope": "行为画像", "confidence": 0.55,
        })
    for d in parsed.get("demands") or []:
        if not isinstance(d, dict) or not d.get("need"):
            continue
        prof = str(d.get("profile") or "all")
        statement = f"[需求] agent={prof}：{str(d['need']).strip()}"
        statement += f" | 上下文：{str(d.get('context') or 'trajectory-cycle')[:80]}"
        statement += " | 频次=1"
        nodes.append({
            "statement": statement, "kind": "self_model",
            "tags": ["demand", "trajectory-cycle", f"agent:{prof}"],
            "scope": "需求信号", "confidence": 0.6,
        })
    written = _graph_write_nodes(nodes)
    state["last_distill_iso"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    state["last_result"] = {"candidates": len(nodes), "written": written,
                            "duration_ms": duration_ms, "routing": routing}
    _save_state(state, DISTILL_STATE_PATH)
    _log(f"distill: {len(nodes)} candidate nodes, {written} written (new), {duration_ms}ms")
    return {"status": "ok", "candidates": len(nodes), "written": written,
            "duration_ms": duration_ms, "routing": routing}


# ---------------------------------------------------------------- stage C
def stage_prune() -> dict:
    """Delete raw trajectories past retention; compact old index rows.

    Owns no state file: reads the harvest watermark read-only (harvest
    self-heals missing files on its next run) and derives everything else
    from mtimes. Any file past retention goes — indexed or not; a file that
    sat unparsable for 7+ days is dead weight, not pending work.
    """
    processed = _load_state(HARVEST_STATE_PATH).get("processed", {})
    cutoff = time.time() - RETENTION_DAYS * 86400
    deleted = 0
    freed = 0
    if os.path.isdir(TRAJ_DIR):
        for fname in sorted(os.listdir(TRAJ_DIR)):
            if not fname.endswith(".jsonl"):
                continue
            path = os.path.join(TRAJ_DIR, fname)
            try:
                st = os.stat(path)
            except OSError:
                continue
            if st.st_mtime < cutoff:
                try:
                    os.remove(path)
                    deleted += 1
                    freed += st.st_size
                except OSError:
                    pass
    kept = 0
    idx_cutoff = time.time() - INDEX_RETENTION_DAYS * 86400
    try:
        with open(INDEX_PATH, encoding="utf-8") as fh:
            rows = [ln for ln in fh.read().splitlines() if ln.strip()]
        keep_rows = []
        for ln in rows:
            try:
                row = json.loads(ln)
            except ValueError:
                continue
            ts = str(row.get("ts") or "")
            old = False
            if ts:
                try:
                    from datetime import datetime, timezone
                    dt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
                    if dt.tzinfo is None:
                        dt = dt.replace(tzinfo=timezone.utc)
                    old = dt.timestamp() < idx_cutoff
                except ValueError:
                    old = False
            if not old:
                keep_rows.append(ln)
        if len(keep_rows) != len(rows):
            tmp = INDEX_PATH + ".tmp"
            with open(tmp, "w", encoding="utf-8") as fh:
                fh.write("\n".join(keep_rows) + ("\n" if keep_rows else ""))
            os.replace(tmp, INDEX_PATH)
        kept = len(keep_rows)
    except OSError:
        pass
    _log(f"prune: deleted {deleted} raw files ({freed // 1024} KB), index rows kept {kept}")
    return {"deleted": deleted, "freed_kb": freed // 1024, "index_rows": kept}


def main() -> int:
    ap = argparse.ArgumentParser(add_help=False)
    ap.add_argument("--stage", required=True, choices=("harvest", "distill", "prune"),
                    help="which decoupled stage to run (each is its own cron job)")
    ap.add_argument("--dry-run", action="store_true",
                    help="harvest only: report what would be indexed; write nothing")
    args, _ = ap.parse_known_args()

    stage = args.stage
    summary: dict = {"stage": stage}
    if stage == "harvest":
        new_files, new_runs = stage_harvest(dry_run=args.dry_run)
        summary.update({"new_files": new_files, "new_runs": new_runs})
        _log(f"harvest: {new_files} new files, {new_runs} runs indexed"
             + (" (dry-run)" if args.dry_run else ""))
    elif stage == "distill":
        try:
            summary.update(stage_distill())
        except Exception as exc:  # a stage crash must still exit cleanly for cron
            _log(f"distill stage error: {type(exc).__name__}: {exc}")
            summary.update({"status": "error", "error": str(exc)[:200]})
    else:  # prune
        try:
            summary.update(stage_prune())
        except Exception as exc:
            _log(f"prune stage error: {type(exc).__name__}: {exc}")
            summary.update({"status": "error", "error": str(exc)[:200]})

    _trace(stage, f"{stage} done", result={k: v for k, v in summary.items() if k != "stage"})
    print(json.dumps({"role": f"trajectory-{stage}", "status": "ok", **summary},
                     ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
