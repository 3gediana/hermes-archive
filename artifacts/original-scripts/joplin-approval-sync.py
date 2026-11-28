#!/usr/bin/env python3
"""Read phone decisions, publish pending approval Markdown, and report stages."""
from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path


ROOT = Path(os.environ.get("INTEGRATION_HOME") or Path(__file__).resolve().parents[1]).resolve()
WORKSPACE = ROOT / "workspace" / "joplin-papers"
sys.path.insert(0, str(WORKSPACE))
import approval_sync as ap  # noqa: E402


PENDING = Path(os.environ.get("JOPLIN_PENDING", str(ROOT / "proposals" / "PENDING.md")))
STAGING = Path(os.environ.get("JOPLIN_STAGING_DIR", str(ROOT / "joplin-staging")))
SUBMIT = Path(
    os.environ.get("JOPLIN_SUBMITTER", str(ROOT / "scripts" / "joplin-submit-candidate.py"))
)
CLI = Path(os.environ.get("JOPLIN_CLI", str(Path(r"<DATA_ROOT>") / "joplin.cmd")))
MAX_APPROVAL_MARKDOWN_BYTES = int(os.environ.get("JOPLIN_APPROVAL_MAX_BYTES", str(512 * 1024)))
sys.path.insert(0, str(ROOT / "scripts"))
import joplin_delivery as _delivery  # noqa: E402  共享同步错误判定，避免口径漂移
RESEARCH_APPROVALS_PATH = ROOT / "scripts" / "research-approvals.py"
_RESEARCH_APPROVALS_SPEC = importlib.util.spec_from_file_location(
    "research_approvals", RESEARCH_APPROVALS_PATH)
if _RESEARCH_APPROVALS_SPEC is None or _RESEARCH_APPROVALS_SPEC.loader is None:
    raise RuntimeError(f"cannot load research approvals module: {RESEARCH_APPROVALS_PATH}")
research_ap = importlib.util.module_from_spec(_RESEARCH_APPROVALS_SPEC)
_RESEARCH_APPROVALS_SPEC.loader.exec_module(research_ap)

# 项目笔记的开工/暂停开关（2026-10-24 用户要求：用项目笔记控制夜间开关）。
# 用既有项目笔记管线（research_project_reporting），不另造一套。
_REPORTING_PATH = ROOT / "scripts" / "research_project_reporting.py"
_REPORTING_SPEC = importlib.util.spec_from_file_location(
    "research_project_reporting", _REPORTING_PATH)
if _REPORTING_SPEC is None or _REPORTING_SPEC.loader is None:
    raise RuntimeError(f"cannot load project reporting: {_REPORTING_PATH}")
sys.path.insert(0, str(ROOT / "scripts"))
project_reporting = importlib.util.module_from_spec(_REPORTING_SPEC)
_REPORTING_SPEC.loader.exec_module(project_reporting)


def _env_flag(name: str, default: str = "1") -> bool:
    """读开关：默认 1=现状不变；0/false/no/off 才关闭。"""
    raw = os.environ.get(name)
    if raw is None:
        return default.strip().lower() not in ("0", "false", "no", "off", "")
    return str(raw).strip().lower() not in ("0", "false", "no", "off", "")


def _retire_state_path() -> Path:
    root = Path(getattr(getattr(project_reporting, "P", None), "RESEARCH_ROOT", ROOT / "research"))
    return root / "_state" / "joplin-retire-state.json"


def note_joplin_retire_state(delivery_on: bool, readback_on: bool) -> None:
    """研究 Joplin 闸生效时落盘（供 researchSnapshot.joplin 读）；全开时删除标记。"""
    path = _retire_state_path()
    try:
        if delivery_on and readback_on:
            if path.exists():
                path.unlink()
            return
        from datetime import datetime

        now = datetime.now().astimezone().isoformat(timespec="seconds")
        existing: dict = {}
        if path.exists():
            try:
                existing = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                existing = {}
        payload = {
            "schema": "research-joplin-retire/v1",
            "delivery": delivery_on,
            "readback": readback_on,
            "since": existing.get("since") or now,
            "updated_at": now,
        }
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=1), encoding="utf-8")
        os.replace(tmp, path)
    except OSError:
        pass


def split_proposals(text: str) -> list[dict[str, str]]:
    parts = re.split(r"(?m)^(## .*)$", text)
    return [
        {"title": parts[index].strip(), "body": parts[index].strip() + "\n" + parts[index + 1]}
        for index in range(1, len(parts), 2)
        if index + 1 < len(parts)
    ]


def title_from_entry(entry: dict[str, str]) -> str:
    return entry["title"][3:].strip()


def signal_id(entry: dict[str, str]) -> str | None:
    match = re.search(r"信号ID:\s*(\S+)", entry["body"])
    return match.group(1) if match else None


def entry_details(entry: dict[str, str]) -> str:
    """Exclude the source H2 already represented by the approval H1."""
    body = entry["body"].replace("\r\n", "\n").replace("\r", "\n")
    heading = entry["title"].strip()
    if body.lstrip().startswith(heading):
        body = body[body.find(heading) + len(heading):]
    return body.strip()


def parse_submit(result: subprocess.CompletedProcess[str]) -> dict:
    raw = (result.stdout or result.stderr or "").strip()
    try:
        value = json.loads(raw.splitlines()[-1])
    except (ValueError, IndexError):
        return {"status": "failed", "error": "submit_output_not_json", "raw": raw[-500:]}
    return value if isinstance(value, dict) else {"status": "failed", "error": "submit_output_not_object"}


def submit_pending() -> dict:
    STAGING.mkdir(parents=True, exist_ok=True)
    results = []
    skipped_research = []
    source = ap.read_file(PENDING)
    head, entries = ap.split_proposals(source)
    ledger_changed = False
    for index, entry in enumerate(entries):
        title = title_from_entry(entry)
        # The two approval families share this notebook but not their parser or
        # ledger.  A research-family fragment inside PENDING.md (historical leak)
        # must never be published as a generic tool proposal again.
        if ap.is_research_family_proposal(entry):
            skipped_research.append(title[:60])
            continue
        # 2026-10-23（P1-8）：每条提案带稳定 proposal_id，写进台账/正文/sidecar；
        # 决定回写按它精确绑定，无信号 ID 时不再靠标题前 25 字猜。
        entry, pid, changed = ap.ensure_proposal_id(entry)
        if changed:
            entries[index] = entry
            ledger_changed = True
        note_title = "审批 | " + title[:50]
        body = ap.proposal_to_todo_body(
            {
                "title": title,
                "body": ap.proposal_details_strip_plain(entry),
                "signal_id": signal_id(entry),
                "plain_block": ap.plain_block(ap.proposal_plain(entry)),
                "proposal_id": pid,
            }
        ) + "\n"
        if len(body.encode("utf-8")) > MAX_APPROVAL_MARKDOWN_BYTES:
            raise RuntimeError(f"approval_markdown_too_large:{note_title}")
        safe = re.sub(r"[^A-Za-z0-9._-]+", "-", note_title).strip("-")[:80]
        suffix = pid or hashlib.sha256(body.encode("utf-8")).hexdigest()[:12]
        markdown = STAGING / f"approval-{safe}-{suffix}.md"
        sidecar = markdown.with_name(markdown.name + ".joplin.json")
        metadata = {}
        if sidecar.is_file():
            try:
                loaded = json.loads(sidecar.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    metadata.update(loaded)
            except (OSError, ValueError):
                metadata = {}
        body_sha256 = hashlib.sha256(body.encode("utf-8")).hexdigest()
        if (
            metadata.get("joplin_delivery_state") == "synced"
            and metadata.get("joplin_content_sha256") == body_sha256
            and metadata.get("joplin_note_id")
        ):
            # Unchanged since the last synced delivery: skip the submitter and
            # its two Joplin syncs.  The 5-minute cron used to re-deliver every
            # static pending proposal on every tick.
            results.append({"title": note_title,
                            "delivery": {"status": "success", "synced": True,
                                         "action": "skipped-unchanged",
                                         "note_id": metadata["joplin_note_id"]}})
            continue
        markdown.write_text(body, encoding="utf-8", newline="")
        metadata.update(
            {
                "joplin_target": "任务审批",
                "joplin_profile": "approval",
                "joplin_title": note_title,
                "joplin_tags": ["approval", "pending"],
            }
        )
        if pid:
            metadata["proposal_id"] = pid
        sidecar.write_text(json.dumps(metadata, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        result = subprocess.run(
            # 显式指定目标笔记本：sidecar 优先级更高，但首次创建前
            # 仍有一次路径推断，显式传参可彻底避开误投。
            [sys.executable, str(SUBMIT), str(markdown),
             "--notebook", "任务审批", "--profile", "approval"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=1200,
            # 显式合法 stdin：提交器内部还会再调 Joplin CLI，
            # cron 的坏 fd 会一路继承到 Node readline 触发 EBADF。
            stdin=subprocess.DEVNULL,
        )
        parsed = parse_submit(result)
        results.append({"title": note_title, "delivery": parsed})
    if ledger_changed:
        # proposal_id 标记写回 PENDING 台账（决定回写/归档确认都靠它）。
        ap.write_file(PENDING, ap._normalize_text(
            ap._normalize_text(head) + "\n" + "\n\n".join(e["body"] for e in entries)))
    return {"submitted": results, "skipped_research_family": skipped_research}


def sync_after_cleanup() -> dict:
    """Cleanup 后的独立 sync：returncode=0 不等于成功，输出里的
    Last error / 认证错误必须按失败处理（2026-10-23 P1-1.6）。"""
    try:
        result = subprocess.run(
            [str(CLI), "sync"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=900,
            # 同上：显式合法 stdin，避免 cron worker 的坏 fd 传进 Node readline 触发 EBADF。
            stdin=subprocess.DEVNULL,
        )
    except subprocess.TimeoutExpired:
        return {"status": "failed", "output_tail": "sync timeout after cleanup"}
    output = result.stdout or ""
    output_error = _delivery._sync_error(output) if result.returncode == 0 else ""
    ok = result.returncode == 0 and not output_error
    tail = ((output_error + " | ") if output_error else "") + (output or result.stderr or "")[-500:]
    return {
        "status": "success" if ok else "failed",
        "output_tail": tail[-500:],
    }


def _run_sync(timeout: int = 900) -> dict:
    """Run `joplin sync`, retrying transient Node crashes.

    Between 20:00 and 21:30 every evening the explore-* / build-nightly agents
    write to Joplin concurrently with this job. Joplin CLI is a single Node
    instance backed by SQLite, and when an external writer touches the database
    while it is streaming through a readline interface the child aborts with
    'Error: EBADF: bad file descriptor, read' / "Emitted 'error' event on
    Interface instance". That is a race, not a broken repository: the same
    command succeeds moments later. Retry a few times with a short backoff so
    one unlucky overlap does not fail the whole sync for another 5 minutes.
    """
    attempts = 4
    last: dict = {"status": "failed", "output_tail": ""}
    for attempt in range(attempts):
        try:
            result = subprocess.run(
                [str(CLI), "sync"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout,
                # 2026-10-08：cron worker 的 stdin 可能是关闭/非法的 fd。
                # Joplin CLI 是 Node + readline，读到坏 fd 就抛
                # 'EBADF: bad file descriptor, read' 并 abort。
                # 这不是同步冲突，重试也不会好——父进程 stdin 一直是坏的。
                # 显式给子进程一个合法 stdin（空管道）即可彻底消除。
                stdin=subprocess.DEVNULL,
            )
        except subprocess.TimeoutExpired:
            last = {"status": "failed", "output_tail": "sync timeout"}
            break
        tail = (result.stdout or result.stderr or "")[-500:]
        output_error = ""
        if result.returncode == 0:
            # 2026-10-23（P1-1.6）：CLI 退出 0 但输出带 Last error / 认证
            # 错误时，同步并没有成功；只看 returncode 会把手机审批丢失
            # 报成 success。
            output_error = _delivery._sync_error(result.stdout or "")
        if result.returncode == 0 and not output_error:
            return {"status": "success", "output_tail": tail}
        if output_error:
            tail = (output_error + " | " + tail)[-500:]
        last = {"status": "failed", "output_tail": tail}
        transient = any(
            marker in tail
            for marker in (
                "EBADF",
                "Interface instance",
                "SQLITE_BUSY",
                "database is locked",
                "Unhandled 'error' event",
                "同步已在进行",
                "sync already in progress",
                "too many login attempts",
            )
        )
        if not transient:
            # A real failure (auth, config, network) will not fix itself.
            break
        if attempt < attempts - 1:
            time.sleep(2 + attempt * 3)
    return last


def sync_before_read() -> dict:
    """Pull phone-side checkbox edits before reading the local cache."""
    return _run_sync()


def _wake_approved_research(changed: list[dict] | None = None) -> dict:
    approved = [item for item in (changed or []) if item.get("decision") == "approved"]
    if not approved:
        return {"status": "not-needed", "approved": 0}
    launcher = ROOT / "scripts" / "night-production-start.py"
    command = [sys.executable, str(launcher), "--respect-window", "--note",
               "研究候选已批准：" + ",".join(str(item.get("candidate_id") or "") for item in approved)]
    result = subprocess.run(command, capture_output=True, text=True, encoding="utf-8",
                            errors="replace", timeout=60, stdin=subprocess.DEVNULL)
    raw = (result.stdout or result.stderr or "").strip()
    try:
        payload = json.loads(raw.splitlines()[-1])
    except (ValueError, IndexError):
        payload = {"reason": raw[-500:]}
    if result.returncode == 0 and payload.get("ok") is True:
        return {"status": "started", "approved": len(approved), "result": payload}
    reason = str(payload.get("reason") or "launcher-failed")
    if result.returncode == 3 or reason == "outside-production-window" or "未授权" in reason:
        return {"status": "deferred", "approved": len(approved), "reason": reason}
    raise RuntimeError(f"approved research wake-up failed: {reason}")


def run_research_notes_stage() -> dict:
    """Stage 2.5：研究三件套（项目开关 + 总控台 + 项目进展笔记）。

    返回 {panel, master, project_reports, failed, delivery, readback}；
    failed=True 时 main 必须以非零退出（失败不许静默）。
    """
    # ⚠️ 2026-10-28 用户拍板：「joplin 你赶紧给我暂停他的链路，现在一切候选、
    # 一切选题反馈、一切进展，都走我们的工作台。」
    #
    # 注意：这个 job 的**主业是「任务审批」**（approval_sync，PENDING/APPROVED/
    # REJECTED 笔记），research 三件套只是它顺带跑的 Stage 2.5。用户提醒过
    # 「我四居民可能也在用 joplin 和我审批一些杂事」—— 所以**整个 job 不能停**，
    # 只关 research 这一个 stage。
    #
    # 默认改成 0：research 的笔记回读 / 投递默认关闭，要开必须显式设环境变量 =1。
    # 回读尤其要关：它曾把用户 2026-10-26 写进方向的 serl 于 10-27 07:00 覆盖掉，
    # 并烧掉 10-27 13:00 那一轮选题；项目暂停的回读也没有任何来源保护。
    delivery_on = _env_flag("RESEARCH_JOPLIN_DELIVERY", "0")
    readback_on = _env_flag("RESEARCH_JOPLIN_READBACK", "0")
    note_joplin_retire_state(delivery_on, readback_on)

    if readback_on:
        panel = project_reporting.sync_pause_from_notes()
    else:
        panel = {"status": "skipped", "reason": "RESEARCH_JOPLIN_READBACK=0"}
    if delivery_on and readback_on:
        master = project_reporting.sync_master()
    elif readback_on:
        # 只读不发布：读总控台应用到状态，但不回写笔记
        rows = project_reporting.master_rows()
        changed = project_reporting.apply_master(rows[0][2]) if rows else {"mode": None, "paused": []}
        master = {"status": "success", "changed": changed,
                  "delivery": {"status": "skipped", "reason": "RESEARCH_JOPLIN_DELIVERY=0"}}
    else:
        master = {"status": "skipped", "reason": "RESEARCH_JOPLIN_READBACK=0"}

    if delivery_on:
        try:
            project_reports = project_reporting.deliver_project_reports(
                llm_enabled=False, llm_budget=0)
        except Exception as exc:
            project_reports = {"status": "failed", "error": f"{type(exc).__name__}: {exc}"}
    else:
        project_reports = {"status": "skipped", "reason": "RESEARCH_JOPLIN_DELIVERY=0"}

    panel_failed = panel.get("status") not in ("success", "skipped") or \
        master.get("status") not in ("success", "skipped")
    reports_failed = project_reports.get("status") == "failed"
    return {
        "panel": panel,
        "master": master,
        "project_reports": project_reports,
        "failed": bool(panel_failed or reports_failed),
        "delivery": delivery_on,
        "readback": readback_on,
    }


def main() -> int:
    try:
        # Stage 1: pull phone edits, then keep tool proposals and research-topic
        # decisions in separate ledgers and parsers.
        sync = sync_before_read()
        if sync["status"] != "success":
            print(json.dumps({"status": "failed", "stage": "pre_read_sync", "sync": sync}, ensure_ascii=False))
            return 1
        changed = ap.sync_from_joplin()
        research_changed = research_ap.sync_from_joplin()
        readback = {"status": "success", "changed": len(changed),
                    "research_changed": len(research_changed), "sync": sync}

        # Stage 2: clean decided notes only after their own archive is durable.
        cleaned = ap.cleanup_decided_notes()
        research_cleaned = research_ap.cleanup_decided_batches(research_ap.list_joplin_rows(),
                                                               remove_note=research_ap._remove_joplin_note)
        # 2026-10-25 用户拍板「全自动不产候选笔记」：把已经发出去的那些撤掉
        # （抑制只挡新笔记，旧的不会自己消失——用户实测那张旧排版还在库里）。
        research_suppressed = research_ap.cleanup_suppressed_batches(
            research_ap.list_joplin_rows(), remove_note=research_ap._remove_joplin_note)
        cleanup = {"status": "success", "cleaned": len(cleaned),
                   "research_cleaned": len(research_cleaned),
                   "research_suppressed": research_suppressed}
        if cleaned or research_cleaned or research_suppressed:
            cleanup["sync"] = sync_after_cleanup()
            if cleanup["sync"]["status"] != "success":
                print(json.dumps({"status": "failed", "readback": readback, "cleanup": cleanup}, ensure_ascii=False))
                return 1

        # Stage 2.5: 研究三件套（受两个 env 闸控制，失败不静默）
        stage25 = run_research_notes_stage()
        panel = stage25["panel"]
        master = stage25["master"]
        project_reports = stage25["project_reports"]
        if stage25["failed"]:
            print(json.dumps({"status": "failed", "stage": "research_project_notes",
                              "readback": readback, "project_notes": panel,
                              "master": master, "project_reports": project_reports,
                              "delivery_enabled": stage25["delivery"],
                              "readback_enabled": stage25["readback"]},
                             ensure_ascii=False))
            return 1

        # Stage 3: publish both independent proposal families through the sole
        # delivery entry point. Research candidates share one note per batch.
        pending_publish = submit_pending()
        submitted = pending_publish["submitted"]
        research_submitted = research_ap.submit_pending_batches()
        failed = [
            item for item in submitted
            if item.get("delivery", {}).get("status") != "success"
            or item.get("delivery", {}).get("synced") is not True
        ]
        research_failed = [item for item in research_submitted
                           if item.get("result", {}).get("status") != "success"
                           or item.get("result", {}).get("synced") is not True]
        publish = {"status": "failed" if failed or research_failed else "success",
                   "submitted": submitted,
                   "skipped_research_family": pending_publish["skipped_research_family"],
                   "research_batches": research_submitted}
        wake = _wake_approved_research(research_changed) if research_changed else {
            "status": "not-needed", "approved": 0}
        payload = {"status": "failed" if failed or research_failed else "success",
                   "readback": readback, "cleanup": cleanup, "publish": publish,
                   "project_notes": panel, "master": master,
                   "project_reports": project_reports, "research_wake": wake}
        print(json.dumps(payload, ensure_ascii=False))
        return 1 if failed or research_failed else 0
    except Exception as exc:
        # 2026-10-23（P1-3）：研究审批读取失败带 error_kind 上抛（JoplinReadError），
        # 不能静默成 changed=0；这里把分类透传给 cron 输出与非零退出。
        error_kind = str(getattr(exc, "error_kind", "") or type(exc).__name__)
        print(json.dumps({"status": "failed", "stage": "approval", "error": type(exc).__name__,
                          "error_kind": error_kind, "message": str(exc)}, ensure_ascii=False))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
