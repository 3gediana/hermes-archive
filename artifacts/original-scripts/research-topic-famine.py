# -*- coding: utf-8 -*-
"""research-topic-famine.py — 题慌自愈：题库见底时系统自己续选题。

动机（2026-11-20/21 实证）：21 个课题里 17 stopped / 2 published / 2 active，
选题官 11-19 产出 0 条候选、11-20 那条唯一候选只因缺 2 篇 arxiv PDF 被
`missing_fulltext_evidence` 整条拒掉——题库连续 4 夜 preflight `failed=supply`，
全靠 Lead 手工抓 PDF、手工推闸。这条链路必须自己能跑。

分层恢复（全部机械、无 LLM 调用、有界）：
  T0 量荒   ：直接读组合（所有未停课题的 ready 阶段时长 + 活跃课题数 + 待入库候选），
             不是只读计划——计划薄只是症状，组合空才是病。
  T1 补证重放：取选题官上一轮原始响应，把「只因缺全文 PDF 被拒」的候选自动抓齐
              PDF 再重过 evidence gate，过了就自动入库（full_auto 下即立项）。
  T2 内部派生：读已收口课题的 notes/NEGATIVE-CORNER.md + notes/RETRO.md 里
             「替代方向」段，生成**题引**（topic-brief-famine-<date>.json）。
             题引不是候选——它给选题官下一轮提供有证据的起点，不伪造证据。
  T3 记账   ：research/_state/topic-famine-<date>.json 记录本轮做了什么。

用法：
  python research-topic-famine.py [--dry-run] [--force] [--json]
退出码恒 0（尽力而为的恢复；供给是否达标由 night-preflight 判）。
"""
from __future__ import annotations

import argparse
import importlib.util
import json
import os
import re
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

SCRIPTS = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, SCRIPTS)
import paths as P  # noqa: E402

RESEARCH = Path(P.RESEARCH_ROOT)
STATE = RESEARCH / "_state"
RAW_RESPONSE = STATE / "topic-proposal-last-response.txt"
FAMINE_REPORT = STATE / "topic-famine-report.json"
PAPERS_DIR = Path(P.RESEARCH_PAPERS_DIR)

FAMINE_MIN_MINUTES = int(os.environ.get("NIGHT_FAMINE_MIN_MINUTES", "240"))
FAMINE_MIN_PROJECTS = int(os.environ.get("NIGHT_FAMINE_MIN_PROJECTS", "2"))
FETCH_MAX_IDS = int(os.environ.get("FAMINE_FETCH_MAX_IDS", "8"))
FETCH_TIMEOUT = int(os.environ.get("FAMINE_FETCH_TIMEOUT", "240"))
_MAX_BRIEF_SEEDS = 12

_ARXIV_ID_RE = re.compile(r"\b(\d{4}\.\d{4,5})\b")
# RETRO/NEGATIVE-CORNER 里「替代方向」段的小标题写法（协议要求 ≥3 条带 30 分钟验法）
_DIRECTION_HEAD = re.compile(
    r"^\s*(?:[-*#>]\s*)?(?:\*\*)?(?:替代方向|备选方向|下一步方向|方向\s*\d+|替代\s*\d+)"
    r"(?:\*\*)?\s*[:：]?\s*(.+)$")


def _now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def _load(name: str, filename: str):
    spec = importlib.util.spec_from_file_location(name, os.path.join(SCRIPTS, filename))
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


def _read_json(path, default=None):
    try:
        return json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return default


# ------------------------------------------------------------------ T0 量荒

def measure_famine() -> dict:
    """组合真实可派时长（未停课题的 ready 阶段 estimate_min 之和）。"""
    workflow = _load("research_workflow_famine", "research-workflow.py")
    admissions = _load("research_topic_admission_famine", "research-topic-admission.py")
    ready_minutes = 0
    active_projects = 0
    ready_stages: list[dict] = []
    for wf_path in sorted(RESEARCH.glob("*/workflow.json")):
        project = wf_path.parent.name
        try:
            data = _read_json(wf_path, {}) or {}
        except Exception:  # noqa: BLE001
            continue
        if str(data.get("status") or "") in {"stopped", "archived"}:
            continue
        active_projects += 1
        try:
            wf = workflow.load_workflow(wf_path.parent)
            for row in workflow.ready_stages(wf):
                est = int(row.get("estimate_min") or 0)
                ready_minutes += est
                ready_stages.append({"project": project, "stage": row.get("id"),
                                     "kind": row.get("kind"), "estimate_min": est})
        except Exception:  # noqa: BLE001
            continue
    famished = (ready_minutes < FAMINE_MIN_MINUTES
                or active_projects < FAMINE_MIN_PROJECTS)
    return {"famished": famished, "ready_minutes": ready_minutes,
            "active_projects": active_projects, "ready_stages": ready_stages[:40],
            "floor_minutes": FAMINE_MIN_MINUTES, "floor_projects": FAMINE_MIN_PROJECTS}


# ------------------------------------------------------------------ T1 补证重放

def _raw_candidates() -> list[dict]:
    if not RAW_RESPONSE.is_file():
        return []
    try:
        text = RAW_RESPONSE.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []
    start = text.find("{")
    if start < 0:
        return []
    try:
        data = json.loads(text[start:])
    except ValueError:
        return []
    raw = data.get("research_candidates") if isinstance(data, dict) else None
    return [c for c in (raw or []) if isinstance(c, dict)]


def _fetch_pdf(arxiv_id: str) -> dict:
    """就地调 research-fetch-paper 的 _fetch_one（幂等、断点续传、双域兜底）。"""
    fetcher = _load("research_fetch_paper_famine", "research-fetch-paper.py")
    return fetcher._fetch_one(arxiv_id, str(PAPERS_DIR))


_PUNCT_RE = re.compile(r"[\s，。、；：？！（）()\[\]【】\"'“”‘’.,;:!?\-—_/\\|*#`]+")
_SHARED_MIN_RUN = 2          # 只数长度 ≥2 的公共子串（单字太噪）
_DEAD_LINE_RATIO = 0.40      # 公共子串覆盖率阈值（实测：真重复 0.537，噪声上界 0.231）


def _clean_text(text) -> str:
    return _PUNCT_RE.sub("", str(text or "").lower())


def _shared_run_coverage(a: str, b: str, minlen: int = _SHARED_MIN_RUN) -> tuple[float, list]:
    """a 的字符里，被长度 ≥minlen 的公共子串覆盖的比例（中文无分词，比 bigram 稳）。

    实测（2026-11-21）：候选「按动作截止时刻分配视觉查询」对死线 f5bf860b
    覆盖率 0.537（共享「按动作/截止时刻/分配视觉查询/遮挡/查询/改变动作/刷新/显著」），
    对其它 18 条死线最高只有 0.231，对无关题 0.054–0.135 → 0.40 能一刀切开。
    """
    a = _clean_text(a)
    b = _clean_text(b)
    if not a or not b:
        return 0.0, []
    total = 0
    hits: list[str] = []
    i = 0
    n = len(a)
    while i < n:
        best = ""
        j = i + 1
        while j <= n:
            sub = a[i:j]
            if len(sub) >= minlen and sub in b:
                best = sub
            elif len(sub) > minlen and sub not in b:
                break
            j += 1
        if best:
            hits.append(best)
            total += len(best)
            i += len(best)
        else:
            i += 1
    return total / float(len(a)), hits


def _dead_line_hits(candidate_text: str, stopped: list[dict],
                    threshold: float = _DEAD_LINE_RATIO) -> list[dict]:
    """候选（title+question）与已判死课题的重复度（防止把同一条死线当新选题提交）。

    动机（2026-11-20 实证）：f5bf860b 以 screening-negative 收口，同日选题官
    仍把同一想法当候选提交——`_closed_lines_digest()` 只把死线清单喂给提示词，
    没有机械闸。这里用公共子串覆盖率做兜底。
    """
    hits = []
    for row in stopped:
        ref = "%s %s" % (row.get("project", "").rsplit("-", 1)[0],
                         row.get("question") or "")
        ratio, shared = _shared_run_coverage(candidate_text, ref)
        if ratio >= threshold:
            hits.append({"project": row.get("project"),
                         "similarity": round(ratio, 3),
                         "shared_terms": shared[:10],
                         "stopped_reason": str(row.get("stopped_reason") or "")[:120]})
    return sorted(hits, key=lambda h: h["similarity"], reverse=True)


def _stopped_lines() -> list[dict]:
    out = []
    for wf_path in sorted(RESEARCH.glob("*/workflow.json")):
        data = _read_json(wf_path, {}) or {}
        if str(data.get("status") or "") not in {"stopped", "archived"}:
            continue
        hyp = data.get("hypothesis") if isinstance(data.get("hypothesis"), dict) else {}
        out.append({"project": wf_path.parent.name,
                    "question": str(hyp.get("question") or ""),
                    "stopped_reason": str(data.get("stopped_reason") or "")})
    return out


def tier1_replay(*, dry_run: bool) -> dict:
    """把只因缺全文 PDF 被拒的候选抓齐 PDF 再入库。"""
    officer = _load("topic_proposal_famine", "topic-proposal.py")
    candidates = _raw_candidates()
    if not candidates:
        return {"status": "no-raw-response", "replayed": 0}
    accepted, rejected = officer.verify_fulltext_evidence(candidates)
    # 死线闸：已判死课题的同一问题不重复立项（2026-11-21 实证：f5bf860b）
    stopped = _stopped_lines()
    dead_filtered = []
    alive = []
    for cand in accepted:
        text = "%s %s" % (cand.get("title") or "", cand.get("research_question") or "")
        hits = _dead_line_hits(text, stopped)
        if hits:
            dead_filtered.append({"title": str(cand.get("title") or "")[:60],
                                  "dead_line": hits[0]})
        else:
            alive.append(cand)
    accepted = alive
    if dead_filtered:
        rejected = list(rejected) + [
            {"title": d["title"], "reason": "dead_line_already_closed",
             "project": d["dead_line"]["project"],
             "similarity": d["dead_line"]["similarity"]} for d in dead_filtered]
    need_fetch = [aid for r in rejected
                  if r.get("reason") == "missing_fulltext_evidence"
                  for aid in (r.get("missing_pdfs") or [])]
    need_fetch = list(dict.fromkeys(need_fetch))[:FETCH_MAX_IDS]
    fetched: list[dict] = []
    if need_fetch and not dry_run:
        for aid in need_fetch:
            try:
                fetched.append(_fetch_pdf(aid))
            except Exception as exc:  # noqa: BLE001
                fetched.append({"id": aid, "error": f"{type(exc).__name__}: {exc}"})
    if fetched:
        accepted, rejected = officer.verify_fulltext_evidence(candidates)
        accepted = [c for c in accepted
                    if not _dead_line_hits("%s %s" % (c.get("title") or "",
                                                      c.get("research_question") or ""),
                                           stopped)]
    ingested = None
    if accepted and not dry_run:
        try:
            ingested = officer._ingest(accepted)
        except Exception as exc:  # noqa: BLE001
            ingested = {"status": "failed", "error": f"{type(exc).__name__}: {exc}"}
    return {"status": "ok", "replayed": len(need_fetch), "fetched": fetched,
            "accepted_after_fetch": [str(c.get("title") or "")[:60] for c in accepted],
            "dead_line_filtered": [d["title"] for d in dead_filtered],
            "still_rejected": [r.get("title") for r in rejected], "ingested": ingested}


# ------------------------------------------------------------------ T2 内部派生

# RETRO/NEGATIVE-CORNER 里真正可当选题起点的行（协议要求每条带 30 分钟验法）
_DIRECTION_MARKERS = (
    "下一最小同类改进", "下一最小改进", "下一个最小同类改进",
    "三条替代", "替代方向", "备选均未验完",
)
# 协议样板/指针句，不是研究方向
_BOILERPLATE = (
    "≥3 条 30 分钟", "失败也要复盘", "各带 30 分钟验法", "上游负责人核对已有回执",
    "仅补齐指定文件", "写入口令", "补齐指定文件", "不擅自改", "不关课题",
    "按协议", "见 notes/", "按 `notes/", "先交researcher", "按 notes/",
    "带 30 分钟验法", "的最小验法与失败条件在",
    # 判死合法性/收口说明：讲的是「为什么关」，不是「下一步做什么」
    "判死合法性", "方向关闭", "门线触发", "止损在", "先于数据",
)
# 括号里的协议说明，抽方向时先剥掉再判断有没有真内容
_PROTOCOL_PAREN = re.compile(r"[（(][^（）()]{0,80}?(?:30\s*分钟|验法|失败条件)[^（）()]{0,80}?[）)]")


def _strip_protocol_notes(text: str) -> str:
    return _PROTOCOL_PAREN.sub(" ", text)


def _split_alternatives(text: str) -> list[str]:
    """把「①…；②…；③…」拆成独立方向（每条本身就是一个可验的下一步）。"""
    parts = re.split(r"[①②③④⑤⑥]", text)
    return [p.strip(" ；;，,。.") for p in parts if len(p.strip(" ；;，,。.")) >= 18]


def _extract_directions(project: str) -> list[dict]:
    """从已收口课题的复盘文件里抽「替代方向/下一最小改进」（有证据的选题起点）。"""
    out: list[dict] = []
    base = RESEARCH / project
    for name in ("NEGATIVE-CORNER.md", "RETRO.md"):
        path = base / "notes" / name
        if not path.is_file():
            path = base / name
        if not path.is_file():
            continue
        try:
            lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            continue
        for line in lines:
            stripped = line.strip().lstrip("-*#>").strip()
            if not any(marker in stripped for marker in _DIRECTION_MARKERS):
                continue
            body = re.sub(r"^[^：:]*[：:]", "", stripped, count=1).strip()
            if not body:
                continue
            if any(bad in body for bad in _BOILERPLATE):
                continue
            # 剥掉协议说明括号后再判断有没有真内容（防「替代方向（3 条…）」这类空壳行）
            core = _strip_protocol_notes(body).strip(" ，,；;。.")
            if len(core) < 25:
                continue
            for piece in (_split_alternatives(body) or [core]):
                piece_core = _strip_protocol_notes(piece).strip(" ，,；;。.")
                if len(piece_core) < 20 or any(bad in piece for bad in _BOILERPLATE):
                    continue
                out.append({"project": project, "source": name,
                            "direction": piece[:220]})
    return out


def tier2_derive_seeds(*, dry_run: bool) -> dict:
    """把内部证据写成题引，供选题官下一轮消费（不伪造候选）。"""
    workflow = _load("research_workflow_famine2", "research-workflow.py")
    seeds: list[dict] = []
    seen: set[str] = set()
    for wf_path in sorted(RESEARCH.glob("*/workflow.json")):
        project = wf_path.parent.name
        data = _read_json(wf_path, {}) or {}
        status = str(data.get("status") or "")
        if status not in {"stopped", "archived"}:
            continue
        for item in _extract_directions(project):
            key = item["direction"][:40]
            if key in seen:
                continue
            seen.add(key)
            seeds.append(item)
        if len(seeds) >= _MAX_BRIEF_SEEDS:
            break
    if not seeds:
        return {"status": "no-internal-seeds", "seeds": 0}
    stamp = datetime.now().strftime("%Y%m%d")
    brief_path = STATE / f"topic-brief-famine-{stamp}.json"
    brief = {
        "schema": "topic-brief/v1",
        "generated_by": "research-topic-famine",
        "generated_at": _now_iso(),
        "note": "题荒自愈题引：来自已收口课题的复盘替代方向，"
                "不是候选；选题官必须自行补 defect/mechanism/new_method/three_arm_test 才能提交。",
        "seeds": seeds,
    }
    if not dry_run:
        STATE.mkdir(parents=True, exist_ok=True)
        brief_path.write_text(json.dumps(brief, ensure_ascii=False, indent=2),
                              encoding="utf-8")
    return {"status": "ok", "seeds": len(seeds), "brief": brief_path.name,
            "sample": seeds[:3]}


# ------------------------------------------------------------------ main

def run(*, dry_run: bool = False, force: bool = False) -> dict:
    famine = measure_famine()
    result = {"at": _now_iso(), "famine": famine, "dry_run": dry_run, "force": force}
    if not famine["famished"] and not force:
        result["status"] = "not-famished"
        result["action"] = "none"
        return result
    t1 = tier1_replay(dry_run=dry_run)
    t2 = tier2_derive_seeds(dry_run=dry_run)
    result["tier1_replay"] = t1
    result["tier2_seeds"] = t2
    ingested = (t1.get("ingested") or {}).get("candidate_ids") or []
    after = famine if dry_run else measure_famine()
    result["famine_before"] = famine
    result["famine"] = after
    result["status"] = ("still-famished" if after["famished"] else
                        "recovered" if famine["famished"] else "not-famished")
    result["action"] = ("replayed-candidates" if ingested else "") + \
                       ("+wrote-brief" if t2.get("seeds") else "")
    if not dry_run:
        STATE.mkdir(parents=True, exist_ok=True)
        payload = json.dumps(result, ensure_ascii=False, indent=2)
        FAMINE_REPORT.write_text(payload, encoding="utf-8")
        stamp = datetime.now().strftime("%Y%m%d")
        (STATE / f"topic-famine-{stamp}.json").write_text(payload, encoding="utf-8")
    return result


def main() -> int:
    ap = argparse.ArgumentParser(description="题慌自愈：题库见底时自动续选题")
    ap.add_argument("--dry-run", action="store_true", help="只量荒+试跑，不抓 PDF、不写文件")
    ap.add_argument("--force", action="store_true", help="不荒也跑（调试用）")
    ap.add_argument("--json", action="store_true", help="只输出 JSON")
    args = ap.parse_args()
    started = time.time()
    result = run(dry_run=args.dry_run, force=args.force)
    result["elapsed_s"] = round(time.time() - started, 1)
    if args.json:
        print(json.dumps(result, ensure_ascii=False))
    else:
        f = result["famine"]
        print(" famine: ready_minutes=%s (floor %s) active_projects=%s (floor %s) -> %s"
              % (f["ready_minutes"], f["floor_minutes"], f["active_projects"],
                 f["floor_projects"], "FAMISHED" if f["famished"] else "ok"))
        if result.get("status") == "not-famished":
            print(" status: not-famished, nothing to do")
        else:
            t1 = result.get("tier1_replay") or {}
            t2 = result.get("tier2_seeds") or {}
            print(" tier1 replay: %s fetched=%s accepted=%s"
                  % (t1.get("status"), len(t1.get("fetched") or []),
                     len(t1.get("accepted_after_fetch") or [])))
            for item in (t1.get("fetched") or []):
                mark = "ok " if "error" not in item else "ERR"
                print("   [%s] %s %s" % (mark, item.get("id"),
                                          item.get("error") or item.get("path") or ""))
            print(" tier2 seeds: %s (%s)" % (t2.get("seeds"), t2.get("brief") or "-"))
            print(" status: %s %s" % (result.get("status"), result.get("action") or ""))
    return 0


if __name__ == "__main__":
    sys.exit(main())
