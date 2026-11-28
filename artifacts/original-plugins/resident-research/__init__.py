# -*- coding: utf-8 -*-
"""resident-research — 科研专员专属插件。

十二个工具：
  repr_analyze     表征分析（pca/svd/cka/linear_probe/energy/pareto/raw），
                   subprocess 外调 scripts/research-repr.py（跑在
                   paths.RESEARCH_PYTHON，带 numpy/torch-CUDA/matplotlib/sklearn）。
  topic_status     课题管理：list/create/update。文件就是状态——课题根
                   （paths.RESEARCH_ROOT）下每课题一个子目录。
  decision_log    决策台账：record/list，追加到课题 notes/DECISIONS.md。
                   拍板都记；方案级否决记（带理由防重提）；操作级纠正不进。
  model_capability 模型能力查询：读 rotator /v1/models + /v1/status，
                   列出活模型与能力（上下文/视觉/推理），开工前指认模型用。
  taste_record    稳定品味落盘（taste.md+图谱投影；顿感闸门见描述）。
  debate         多模型对冲辩论（想法/假设的双边攻防+裁决）。
  roundtable     多模型圆桌（纯 API 纯讨论：N 个真·不同模型盲答→匿名互看→
                   评审综合；资料前置闸门+session 连续讨论）。
  experiment_run  detach 跑实验（start/status/collect，脱 worker 生命周期）。
  hypothesis_track 假设状态机（三件套+失败条件必填，支持/驳倒）。
  tool_inventory  工具清单+使用计数（开工前查）。
  lit_query       文献情报引擎（S2/OpenAlex/HF 免费 API 原生封装）。
  taste_mine      拒稿品味库（ICLR 2020-2026 全量本地评审语料的
                   sample/stats/distill——品味的输入端）。

设计约束（本插件的特殊之处，超越四居民的完备度）：
- 所有状态落文件，会话只是入口（文件就是状态）。
- gateway 是 -I 隔离运行时（无 site-packages），计算一律外调；
  本模块只用标准库 + paths.py。
- 工具 schema 必须带 parameters 壳（裸 schema 致模型发空参）。
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import threading
import time
import urllib.request

# realpath 解析 junction/symlink：profiles/research/plugins 是指向数据根
# plugins 的目录联接，abspath 不解析它会导致上溯到 research 而非数据根、
# scripts 路径算错、import paths 失败（2026-10-21 真实调用暴露）。
_SCRIPTS_DIR = os.path.join(
    os.path.dirname(os.path.dirname(os.path.dirname(os.path.realpath(__file__)))), "scripts")
if _SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, _SCRIPTS_DIR)

import paths as P  # noqa: E402

ROTATOR_URL = os.environ.get("INTEGRATION_ROTATOR_URL", "http://127.0.0.1:15730").rstrip("/")
REPR_SCRIPT = os.path.join(P.SCRIPTS_DIR, "research-repr.py")
# subprocess 超时可调：重表征/大数据集实验可能超过 300s，按数据规模放宽。
_SUBPROCESS_TIMEOUT = int(os.environ.get("RESEARCH_TOOL_TIMEOUT_SECONDS", "300"))
# 反馈机制（优化项 001）：插件层埋点——hermes 的 pre_tool_call hook 不覆盖
# 插件工具（验证 tool-usage.jsonl 无 research 记录），每个 handler 自己记一行
# （ts/tool/ok/elapsed_ms/detail），供 research-metrics 汇总。fail-open。
_USAGE_LOG = os.path.join(P.HERMES_DATA, "state", "tool-usage.jsonl")
_USAGE_LOCK = __import__("threading").Lock()  # P1 修复：单例锁（并发写不交错）


_USAGE_DETAIL_KEYS = ("action", "kind", "name", "topic", "query", "input",
                      "id", "ids", "content", "errors", "created", "error")


def _usage_detail(args: dict) -> str:
    """埋点 detail：白名单键拼接（防 prompt/结果落埋点）。

    2026-11-01 补 errors/created/error：pipeline_jobs_reconcile 的失败行
    自 10-25 起 detail 全空——对账错误的三个载体键不在白名单，246 条
    ok=false 分不清「建任务失败」与「非属主 profile 拒修」的设计态，
    出口 A 式诊断只能靠猜。带 error 字段后真失败从埋点可直接读。
    """
    return ";".join(f"{k}={str(args.get(k))[:40]}" for k in _USAGE_DETAIL_KEYS
                    if args.get(k) is not None)


def _log_usage(tool: str, args: dict, ok: bool, elapsed_ms: int,
               error_code: str = "", error_detail: str = "") -> None:
    try:
        import datetime

        # 自修补 2026-10-24（出口 A 诊断闭环）：埋点 detail 补 id/ids——
        # 10-24 真实失败（citations×4+paper×3 秒败 139-258ms=argparse 缺 --id）
        # 无法从埋点确认调用方是否传了 id，诊断只能靠猜。
        # 自修补 2026-10-27（build agent）：失败埋点补 error_code——10-27 轮
        # 诊断 lit_query 41.4% 失败率时 detail 只记参数，429 限流/超时/缺参
        # 无法区分，只能靠重现+猜。失败行带 code 后，下一轮仪表盘可直接统计
        # 失败构成（missing_required_param/upstream_429/timeout/...）。
        # 2026-11-13 build-agent r49（flaky_tools 不可诊断的根因）：失败行仍然只记
        # 参数——handler 明明返回了「participants 必填／资料不完备」这种可直接照办的
        # error 文本，却没进埋点，于是 repr_analyze 1/1、roundtable 5/6 失败在仪表盘上
        # 只剩「error」一个词，出口 A 的参数错误模式根本读不出来。失败行现在带
        # error_detail（截 200 字），下一轮可直接按错误文本归类。
        detail = _usage_detail(args or {})
        entry = {
            "ts": datetime.datetime.now().isoformat(timespec="seconds"),
            "tool": tool,
            "ok": ok,
            "elapsed_ms": elapsed_ms,
            "detail": detail[:200],
        }
        if (not ok) and error_code:
            entry["error_code"] = str(error_code)[:60]
        if (not ok) and error_detail:
            entry["error_detail"] = str(error_detail)[:200]
        with _USAGE_LOCK:  # P1 修复：模块级单例锁（以前每次新建 Lock=零互斥，
            with open(_USAGE_LOG, "a", encoding="utf-8") as fh:  # 并发写会交错损坏 JSONL）
                fh.write(json.dumps(entry, ensure_ascii=False) + "\n")
    except Exception:
        pass  # fail-open：埋点失败绝不阻塞工具调用


def _err(message: str, code: str = "error") -> str:
    # 优化项 019/087：统一时间戳+错误码（难追踪的自由文本错误→机器可统计）
    import datetime

    return json.dumps({"ok": False, "error": message, "code": code,
                       "ts": datetime.datetime.now().isoformat(timespec="seconds")},
                      ensure_ascii=False)


def _ok(payload: dict) -> str:
    # 优化项 019：统一时间戳（每次工具返回带 ts，难追踪→可关联埋点）
    import datetime

    payload["ok"] = True
    payload["ts"] = datetime.datetime.now().isoformat(timespec="seconds")
    return json.dumps(payload, ensure_ascii=False, indent=2)


def _last_json_line(text: str) -> str:
    """从一段进程输出里取最后一条结构化 JSON（{"ok":...,"error":...} 形态）。

    自修补 2026-11-03（lit_query 失败误分类根因，埋点实证）：research-lit.py
    与 research-rejections.py 的结构化错误是 raise SystemExit(json.dumps(...))
    ——按 Python 语义，字符串参数的 SystemExit 把内容打到 **stderr**
    （实测 rc=1、stdout 空、stderr 即 JSON 原文）。旧逻辑只在 stdout 里找
    JSON 行，上游 429/网络失败因此全被套上 lit_script_error 假码（近 7 天
    lit_query paper 6 连败 5 条是该假码），flaky 诊断被污染、真 bug 被淹没。
    两条流都找；只认能解析且带 ok/error 键的行，traceback 里的字典字样
    不会误命中。

    自修补 2026-11-23（r54，taste_mine sample 偶发解析失败根因，已复现）：
    行分隔只能按 "\\n"——JSON 字符串值里合法存在裸 Unicode 行分隔符
    （\\x0b/\\x0c/\\x85/\\u2028/\\u2029，json.dumps(ensure_ascii=False) 不转义
    它们），str.splitlines() 会把这些字符当换行，把一行完整 JSON 切成碎片，
    碎片过不了 json.loads（实测 research-rejections.py sample --seed 25 的
    评审原文含 \\u2028，8242 字符的单行被切成 3 段）。子进程 print 一次一个
    JSON 对象，唯一真实行分隔是 \\n。
    """
    for ln in reversed((text or "").split("\n")):
        s = ln.strip()
        if not s.startswith("{"):
            continue
        try:
            obj = json.loads(s)
        except ValueError:
            continue
        if isinstance(obj, dict) and ("ok" in obj or "error" in obj):
            return s
    return ""


def _classify_upstream(payload: str) -> str:
    """结构化错误文本 → 上游错误码（429 限流是共享池常态，得和真 bug 分开看）。"""
    if "429" in payload:
        return "upstream_429"
    if any(c in payload for c in ("500", "502", "503", "504")):
        return "upstream_5xx"
    return "upstream_error"


# ---------------------------------------------------------------- repr_analyze

def _handle_repr_analyze(args: dict) -> str:
    action = (args or {}).get("action", "")
    if action not in ("pca", "svd", "cka", "cka_batch", "linear_probe",
                      "energy", "pareto", "raw"):
        return _err(f"未知 action：{action}"
                    "（可选 pca/svd/cka/cka_batch/linear_probe/energy/pareto/raw）")
    input_path = (args or {}).get("input", "").strip()
    if not input_path or not os.path.isfile(input_path):
        return _err(f"输入文件不存在：{input_path or '(空)'}（.npy/.npz）")
    if action == "cka" and not (args or {}).get("input2", "").strip():
        return _err("cka 需要 input2（第二个表征文件）")
    if action == "cka_batch" and not input_path.lower().endswith(".npz"):
        return _err("cka_batch 需要 .npz（内含多个表征，一次算两两 CKA 矩阵）")
    if action == "linear_probe" and not (args or {}).get("labels", "").strip():
        return _err("linear_probe 需要 labels（标签文件，或 npz 内含 y/labels）")
    if action == "pareto" and not ((args or {}).get("input2", "").strip()
                                   or input_path.lower().endswith(".npz")):
        return _err("pareto 需要 input2（第二个目标序列）或 npz 内含 Y")
    if not os.path.isfile(P.RESEARCH_PYTHON):
        return _err(f"计算解释器不存在：{P.RESEARCH_PYTHON}"
                    "（设 INTEGRATION_RESEARCH_PYTHON 指向带 numpy/torch/matplotlib 的 python）")
    if not os.path.isfile(REPR_SCRIPT):
        return _err(f"计算脚本缺失：{REPR_SCRIPT}")

    outdir = (args or {}).get("outdir", "").strip() or os.path.join(
        P.RESEARCH_ROOT, "_repr_output")
    os.makedirs(outdir, exist_ok=True)
    if action == "raw":
        script = (args or {}).get("script", "").strip()
        if not script or not os.path.isfile(script):
            return _err(f"raw 模式需要 script 指向存在的 .py 文件：{script or '(空)'}")
        cmd = [P.RESEARCH_PYTHON, REPR_SCRIPT, "--action", "raw",
               "--input", input_path, "--outdir", outdir, "--script", script]
    else:
        cmd = [P.RESEARCH_PYTHON, REPR_SCRIPT, "--action", action,
               "--input", input_path, "--outdir", outdir]
        if (args or {}).get("input2"):
            cmd += ["--input2", args["input2"].strip()]
        if (args or {}).get("labels"):
            cmd += ["--labels", args["labels"].strip()]
        if (args or {}).get("task") in ("classification", "regression"):
            cmd += ["--task", args["task"]]
        if (args or {}).get("n_components"):
            cmd += ["--n-components", str(int(args["n_components"]))]
        if (args or {}).get("kernel") in ("linear", "rbf"):
            cmd += ["--kernel", args["kernel"]]
        if (args or {}).get("test_size"):
            cmd += ["--test-size", str(float(args["test_size"]))]
        if (args or {}).get("alpha"):
            cmd += ["--alpha", str(float(args["alpha"]))]
        if (args or {}).get("cv_folds"):
            cmd += ["--cv-folds", str(int(args["cv_folds"]))]
        if (args or {}).get("whiten"):
            cmd += ["--whiten"]
    try:
        proc = subprocess.run(
            cmd, capture_output=True, text=True, encoding="utf-8",
            errors="replace", timeout=_SUBPROCESS_TIMEOUT,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except subprocess.TimeoutExpired:
        return _err(f"计算超时（>{_SUBPROCESS_TIMEOUT}s）——数据太大就降采样或分批")
    except Exception as exc:
        return _err(f"计算进程启动失败：{type(exc).__name__}: {exc}")
    stdout = (proc.stdout or "").strip()
    if proc.returncode != 0:
        return _err(f"计算失败（exit {proc.returncode}）："
                    + (stdout or proc.stderr or "")[:400])
    try:
        # r54：同 _last_json_line——按 "\n" 切，裸 Unicode 行分隔符不切 JSON
        metrics = json.loads(stdout.split("\n")[-1])
    except (ValueError, IndexError):
        return _err(f"计算输出无法解析：{stdout[:300]}")
    metrics["outdir"] = outdir
    return _ok(metrics)


# ---------------------------------------------------------------- topic_status

def _topic_dir(name: str) -> str:
    safe = "".join(c for c in name if c.isalnum() or c in "-_ ").strip()
    return os.path.join(P.RESEARCH_ROOT, safe.replace(" ", "-"))


def _create_topic_skeleton(name: str, brief: str = "") -> str:
    """建课题目录骨架（topic_status create 与记录类工具自动补建共用）。
    返回课题路径。brief 为空时留待填占位。"""
    path = _topic_dir(name)
    for sub in ("literature", "experiments", "results", "notes", "assets"):
        os.makedirs(os.path.join(path, sub), exist_ok=True)
    with open(os.path.join(path, "brief.md"), "w", encoding="utf-8") as fh:
        fh.write(f"# {name}\n\n{brief or '(待填：问题/假设/可证伪预测/失败条件)'}\n")
    with open(os.path.join(path, "STATUS.md"), "w", encoding="utf-8") as fh:
        fh.write("# 状态\n\n- 阶段：立项\n- 最近更新：见 notes/DECISIONS.md\n")
    with open(os.path.join(path, "notes", "DECISIONS.md"), "w", encoding="utf-8") as fh:
        fh.write(f"# 决策台账 — {name}\n\n"
                 "> 拍板都记；方案级否决记（带理由，防止将来被自然再次提出时重蹈）；"
                 "操作级纠正（别多做事/别抢跑类）不进台账——纠正改完行为就消失，不复读。\n")
    return path


def _handle_topic_status(args: dict) -> str:
    action = (args or {}).get("action", "list")
    if action == "list":
        if not os.path.isdir(P.RESEARCH_ROOT):
            return _ok({"topics": [], "root": P.RESEARCH_ROOT,
                        "note": "课题根目录尚未建立"})
        topics = []
        for name in sorted(os.listdir(P.RESEARCH_ROOT)):
            path = os.path.join(P.RESEARCH_ROOT, name)
            if not os.path.isdir(path) or name.startswith("_"):
                continue
            status_file = os.path.join(path, "STATUS.md")
            status = ""
            if os.path.isfile(status_file):
                with open(status_file, encoding="utf-8") as fh:
                    status = fh.read(200).strip()
            topics.append({"name": name, "status": status or "(无 STATUS.md)"})
        return _ok({"root": P.RESEARCH_ROOT, "topics": topics})
    if action == "create":
        name = (args or {}).get("name", "").strip()
        if not name:
            return _err("create 需要 name（课题名）")
        path = _topic_dir(name)
        if os.path.isdir(path):
            return _err(f"课题已存在：{path}")
        brief = (args or {}).get("brief", "").strip()
        path = _create_topic_skeleton(name, brief)
        return _ok({"created": path,
                    "structure": ["brief.md", "STATUS.md", "literature/", "experiments/",
                                  "results/", "notes/DECISIONS.md", "assets/"]})
    if action == "update":
        name = (args or {}).get("name", "").strip()
        status = (args or {}).get("status", "").strip()
        if not name or not status:
            return _err("update 需要 name 和 status")
        path = _topic_dir(name)
        if not os.path.isdir(path):
            return _err(f"课题不存在：{path}（先 create）")
        # 优化项 073：阶段枚举校验——STATUS.md 首行必须是固定阶段之一
        # （立项→文献→假设→实验→分析→写作→投稿→结题），自由文本难统计，
        # 固定枚举让仪表盘能按阶段聚合课题
        stages = ("立项", "文献", "假设", "实验", "分析", "写作", "投稿", "结题")
        if not any(status.startswith(s) for s in stages):
            return _err(f"status 首行必须是阶段之一：{'/'.join(stages)}"
                        f"（如'实验：pilot 跑通'）——收到：{status[:30]}")
        with open(os.path.join(path, "STATUS.md"), "w", encoding="utf-8") as fh:
            fh.write(f"# 状态\n\n{status}\n")
        return _ok({"updated": os.path.join(path, "STATUS.md")})
    return _err(f"未知 action：{action}（可选 list/create/update）")


# ---------------------------------------------------------------- decision_log

def _handle_decision_log(args: dict) -> str:
    action = (args or {}).get("action", "list")
    name = (args or {}).get("name", "").strip()
    if not name:
        return _err("需要 name（课题名）")
    path = _topic_dir(name)
    ledger = os.path.join(path, "notes", "DECISIONS.md")
    if action == "record":
        decision = (args or {}).get("decision", "").strip()
        if not decision:
            return _err("record 需要 decision（决策内容）")
        if not os.path.isdir(path):
            # 自修补 2026-10-21（与 hypothesis_track 同根因同款修复）：台账是
            # 课题的自然附属物，对不存在的课题 record 自动补建骨架，不再报错
            # 打断（原型错误见 hypothesis_track flaky 修复注释）。
            try:
                _create_topic_skeleton(name)
            except OSError as exc:
                return _err(f"课题自动补建失败：{exc}")
        os.makedirs(os.path.dirname(ledger), exist_ok=True)
        verdict = (args or {}).get("verdict", "拍板").strip()
        reason = (args or {}).get("reason", "").strip()
        # 优化项 014：去重——同一课题同一决策内容已记录过就跳过
        # （agent 重复 record 同一决策会污染台账，尤其长会话里容易复发）
        if os.path.isfile(ledger):
            try:
                with open(ledger, encoding="utf-8") as fh:
                    if f"## [{verdict}] {decision}" in fh.read():
                        return _ok({"recorded": ledger, "verdict": verdict,
                                    "note": "同一决策已记录过，跳过（去重）"})
            except OSError:
                pass
        entry = f"\n## [{verdict}] {decision}\n"
        if reason:
            entry += f"- 理由：{reason}\n"
        with open(ledger, "a", encoding="utf-8") as fh:
            fh.write(entry)
        return _ok({"recorded": ledger, "verdict": verdict})
    if action == "list":
        if not os.path.isfile(ledger):
            return _ok({"entries": [], "note": "台账尚未建立"})
        with open(ledger, encoding="utf-8") as fh:
            return _ok({"ledger": ledger, "content": fh.read()})
    return _err(f"未知 action：{action}（可选 record/list）")


# ---------------------------------------------------------------- taste_record

def _load_graph_write():
    """按路径加载 resident-graph 插件的 _call_write（插件间调用，weaver-selftest
    同款模式）。红线：不直接写 sqlite，一律走 graph 写入通道。"""
    import importlib.util

    graph_init = os.path.join(P.HERMES_DATA, "plugins", "resident-graph", "__init__.py")
    if not os.path.isfile(graph_init):
        return None
    spec = importlib.util.spec_from_file_location("_resident_graph_write", graph_init)
    module = importlib.util.module_from_spec(spec)
    try:
        spec.loader.exec_module(module)
    except Exception:
        return None
    return getattr(module, "_call_write", None)


def _handle_taste_record(args: dict) -> str:
    """前台原话直接记录（对标四居民的 record）：用户说的话/判断/纠正，
    立刻落文件（权威源）+ 图谱 research:taste（可查询）。"""
    content = (args or {}).get("content", "").strip()
    if not content:
        return _err("content 必填（用户原话或你提炼的判断）")
    kind = (args or {}).get("kind", "taste").strip()
    if kind not in ("taste", "decision", "correction", "preference"):
        return _err(f"未知 kind：{kind}（可选 taste/decision/correction/preference）")
    topic = (args or {}).get("topic", "").strip()
    reason = (args or {}).get("reason", "").strip()
    if kind in ("correction",) and not reason:
        return _err("correction 必须带 reason（他纠正了什么、正确做法是什么）")

    # 1. 文件层（权威源）：research/taste.md 总账 + 关联课题的 DECISIONS.md
    taste_file = os.path.join(P.RESEARCH_ROOT, "taste.md")
    os.makedirs(P.RESEARCH_ROOT, exist_ok=True)
    # 优化项 079：冲突检测——新判断与既有品味主题重叠但类型相反时提醒
    # （如旧"值得做 X"vs 新"不做 X"），防止自相矛盾的品味堆积
    conflict_note = None
    if os.path.isfile(taste_file):
        try:
            with open(taste_file, encoding="utf-8") as fh:
                existing = fh.read()
            # 粗主题匹配：content 的核心词（去停用字符后的前 12 字符）在既有条目出现
            core = "".join(c for c in content if c.isalnum())[:12]
            if len(core) >= 4 and core in existing:
                for line in existing.splitlines():
                    if line.startswith("## [") and core in line:
                        old_kind = line[4:line.index("]")]
                        if old_kind != kind and {old_kind, kind} & {"taste", "correction"}:
                            conflict_note = (f"与既有品味可能冲突：既有「{old_kind}」条目主题重叠"
                                             f"（{line[4:60]}...）——新的是「{kind}」，请人工确认哪个有效")
                        break
        except OSError:
            pass
    entry = f"\n## [{kind}] {content}\n"
    if topic:
        entry += f"- 关联：{topic}\n"
    if reason:
        entry += f"- 理由：{reason}\n"
    try:
        if not os.path.isfile(taste_file):
            with open(taste_file, "w", encoding="utf-8") as fh:
                fh.write("# 品味层（用户前台原话记录）\n\n"
                         "> 他在前台说的话/判断/纠正，agent 直接记这里。"
                         "图谱 research:taste 是可查询投影，本文件是权威源。\n")
        with open(taste_file, "a", encoding="utf-8") as fh:
            fh.write(entry)
    except OSError as exc:
        return _err(f"写 taste.md 失败：{exc}")

    ledger_synced = None
    if topic:
        topic_dir = _topic_dir(topic)
        ledger = os.path.join(topic_dir, "notes", "DECISIONS.md")
        if os.path.isdir(topic_dir):
            os.makedirs(os.path.dirname(ledger), exist_ok=True)
            with open(ledger, "a", encoding="utf-8") as fh:
                fh.write(entry)
            ledger_synced = ledger

    # 2. 图谱层（可查询投影）：research:taste namespace，走 graph 写入通道
    graph_note = "图谱同步跳过（graph 写入通道不可用，文件层已落）"
    call_write = _load_graph_write()
    if call_write is not None:
        import datetime as _dt

        now_iso = _dt.datetime.now().isoformat(timespec="seconds")
        payload = {
            "op": "write_knowledge",
            "kind": kind,
            "statement": content + (f"（关联：{topic}）" if topic else "")
                         + (f"（理由：{reason}）" if reason else ""),
            "assertion": "user_asserted",
            "confidence": 0.9,
            "target_scope": "agent",
            "target_agent_id": "research",
            "source": {
                "ref": f"research-conversation:{now_iso}",
                "summary": "用户前台对话中直接陈述",
                "time_range": now_iso,
            },
            "risk": "low",
            "tags": ["research", "taste", kind],
        }
        try:
            result = call_write(payload, production=True)
            if isinstance(result, dict) and result.get("ok"):
                graph_note = f"图谱已同步（{result.get('node', {}).get('namespace', 'research:taste')}）"
            else:
                graph_note = f"图谱同步失败：{str(result)[:150]}（文件层已落）"
        except Exception as exc:
            graph_note = f"图谱同步异常：{type(exc).__name__}（文件层已落）"

    result_payload = {"recorded": taste_file, "kind": kind, "topic": topic or None,
                      "ledger_synced": ledger_synced, "graph": graph_note,
                      "note": "文件是权威源，图谱是可查询投影。"
                              "下次 pre_llm_call 注入的 Pack 会带上这条品味。"}
    if conflict_note:
        result_payload["conflict_warning"] = conflict_note
    return _ok(result_payload)


# ---------------------------------------------------------------- model_capability

def _rotator_get(path: str, timeout: int = 8):
    req = urllib.request.Request(ROTATOR_URL + path)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _registered_providers() -> dict:
    """读 profile config.yaml 的 providers 注册表（静态声明：上下文/视觉/推理）。
    rotator 只是提供商之一——火山月卡、opencode-go 等也在表里。"""
    cfg_path = os.path.join(P.PROFILES_DIR, "research", "config.yaml")
    if not os.path.isfile(cfg_path):
        cfg_path = os.path.join(P.HERMES_DATA, "config.yaml")
    try:
        import yaml  # gateway -I 运行时可能没有；失败就只回 rotator 活列表
        with open(cfg_path, encoding="utf-8") as fh:
            cfg = yaml.safe_load(fh) or {}
    except Exception:
        return {}
    providers = {}
    for pid, spec in (cfg.get("providers") or {}).items():
        if not isinstance(spec, dict):
            continue
        models = {}
        for mid, mspec in (spec.get("models") or {}).items():
            if isinstance(mspec, dict):
                models[mid] = {
                    "context_length": mspec.get("context_length"),
                    "supports_vision": mspec.get("supports_vision"),
                }
        providers[pid] = {
            "api": spec.get("api"),
            "key_env": spec.get("key_env"),
            "default_model": spec.get("default_model"),
            "models": models,
        }
    return providers


# 优化项 015：model_capability 的 TTL 缓存（rotator 活列表变化不快，
# 每次调用都打 API 浪费；缓存期间重复调用直接返回）。TTL 可调：池子频繁
# 抖动时调小，稳定期调大省请求。
_MODEL_CAP_CACHE: dict = {"at": 0.0, "result": None}
_MODEL_CAP_TTL = float(os.environ.get("RESEARCH_MODEL_CAP_TTL_SECONDS", "60"))


def _handle_model_capability(args: dict) -> str:
    import time as _time

    now = _time.monotonic()
    if (_MODEL_CAP_CACHE["result"] is not None
            and now - _MODEL_CAP_CACHE["at"] < _MODEL_CAP_TTL):
        return _MODEL_CAP_CACHE["result"]
    result = {"ok": True, "sources": []}
    # 来源 1：rotator 活列表（动态，含耗尽状态）
    try:
        models = _rotator_get("/v1/models")
        entries = []
        for m in (models.get("data") or []):
            entries.append({
                "id": m.get("id"),
                "context_length": m.get("context_length"),
                "supports_vision": m.get("supports_vision"),
                "supports_reasoning": m.get("supports_reasoning"),
            })
        try:
            status = _rotator_get("/v1/status")
            pool = {
                "current_key_tail": status.get("current_key_tail"),
                "exhausted_models": sorted((status.get("exhausted_models") or {}).keys()),
            }
        except Exception:
            pool = {"note": "status 不可达"}
        result["rotator_live"] = {"url": ROTATOR_URL, "models": entries, "pool": pool}
        result["sources"].append("rotator_live")
    except Exception as exc:
        result["rotator_live"] = {"error": f"{type(exc).__name__}: {exc}"}
    # 来源 2：config 注册表（静态声明，覆盖 rotator 以外的提供商）。
    # Token 纪律：只展开默认模型和 rotator 交集的元数据，其余折叠为 id
    # 清单——33 个 opencode-go 模型的全量 metadata 每次开工都注入是浪费。
    registered = _registered_providers()
    if registered:
        rotator_ids = set()
        for m in (result.get("rotator_live") or {}).get("models") or []:
            if m.get("id"):
                rotator_ids.add(str(m["id"]))
        folded = {}
        for pid, spec in registered.items():
            models = spec.get("models") or {}
            default_model = str(spec.get("default_model") or "")
            expanded = {}
            ids_only = []
            for mid, meta in models.items():
                if mid == default_model or mid in rotator_ids:
                    expanded[mid] = meta
                else:
                    ids_only.append(mid)
            folded[pid] = {
                "api": spec.get("api"),
                "default_model": default_model,
                "models_expanded": expanded,
                "models_other": sorted(ids_only),
                "note": "仅默认模型与池内活模型展开元数据；其余见 models_other（要用时再查）",
            }
        result["registered_providers"] = folded
        result["sources"].append("registered_providers")
    # 来源 3：拓扑快照里的模型资源状态（低分辨率、带目录时间戳——只作
    # 参考，不覆盖 rotator 实时状态；目录过期时明确提示）。
    try:
        topo_path = os.path.join(P.HERMES_DATA, "state", "topology.json")
        if os.path.isfile(topo_path):
            with open(topo_path, encoding="utf-8") as fh:
                topo = json.load(fh)
            resources = [n for n in topo.get("nodes", []) if n.get("type") == "model_resource"]
            if resources:
                result["topology_catalog"] = {
                    "count": len(resources),
                    "degraded": [n["id"] for n in resources if n.get("status") == "degraded"][:10],
                    "observed_at": topo.get("observed_at"),
                    "note": "静态目录投影（非实时）；实时池状态以 rotator_live 为准",
                }
                result["sources"].append("topology_catalog")
    except Exception:
        pass  # 拓扑缺失不阻塞模型查询
    result["note"] = (
        "开工前和他指认模型：rotator_live=池内此刻活的（exhausted 别选）；"
        "registered=静态注册（只展开默认+池内模型）。"
    )
    # 优化项 019：model_capability 不走 _ok，手动补 ts（统一时间戳）
    import datetime as _dt
    result["ts"] = _dt.datetime.now().isoformat(timespec="seconds")
    out = json.dumps(result, ensure_ascii=False, indent=2)
    _MODEL_CAP_CACHE["at"] = _time.monotonic()
    _MODEL_CAP_CACHE["result"] = out
    return out


# ---------------------------------------------------------------- debate

# 讨论角色只定义责任，不绑定月卡 provider/model。调用时从实时目录
# 挑不同的可用模型；GPT 可承担统筹/评审，但不能被强塞给持续执行角色。
_DEBATE_DEFAULT_ROLES = [
    {"name": "支持方", "responsibility": "reasoning",
     "instruction": "为这个议题找最强的立论依据：理论支撑、文献先例、机制上讲得通的地方。"
                    "指出它为什么值得做、预期产出是什么。结论先行，500 字内。"},
    {"name": "反对方", "responsibility": "challenge",
     "instruction": "找漏洞：竞争解释（结果能不能用别的原因解释）、可证伪性问题"
                    "（提不出失败条件的就是愿望）、实验设计的判决性缺陷、"
                    "诚信风险（会不会变成玩具实验/空洞胜利）。结论先行，500 字内。"},
    {"name": "评审", "responsibility": "judge",
     "instruction": "",  # 评审 prompt 动态生成（带两方输出）
     },
]
_DEBATE_ROLE_TIMEOUT = 600


def _resolve_debate_roles(roles: list[dict]) -> list[dict]:
    """Attach live model routes to discussion responsibilities without model pins."""
    try:
        from model_routing import _rotator_catalog_for_discussion
        candidates = _rotator_catalog_for_discussion()
    except Exception:
        candidates = []
    if not candidates:
        return []
    chosen = []
    used = set()
    for role in roles:
        if role.get("model") and role.get("provider"):
            chosen.append(dict(role))
            used.add((role["provider"], role["model"]))
            continue
        candidate = next((item for item in candidates
                          if (item.get("provider"), item.get("id")) not in used), None)
        if candidate is None:
            return []
        item = dict(role)
        item.update({"model": candidate["id"], "provider": "openrouter-rotator"})
        chosen.append(item)
        used.add((candidate.get("provider"), candidate.get("id")))
    return chosen


def _debate_role_prompt(role: dict, topic: str, context: str) -> str:
    return (
        f"你是科研想法对冲讨论的【{role['name']}】。多模型对抗讨论，防止单一视角盲区。\n\n"
        f"议题：{topic}\n\n"
        f"背景材料：\n{context}\n\n"
        f"你的任务：{role['instruction']}\n\n"
        "输出格式（markdown）：\n"
        f"## {role['name']}观点\n<分析，结论先行>\n"
        "只输出观点本身，不要寒暄。"
    )


def _debate_arbiter_prompt(topic: str, context: str, advocate: str, challenger: str) -> str:
    return (
        "你是科研想法对冲讨论的【评审】。支持方和反对方已经交锋，你综合裁决。\n\n"
        f"议题：{topic}\n\n"
        f"背景材料：\n{context}\n\n"
        f"=== 支持方观点 ===\n{advocate}\n\n"
        f"=== 反对方观点 ===\n{challenger}\n\n"
        "你的任务：综合两方，裁决这个议题是否通过三道准入门"
        "（可信=机制上讲得通 / 新意=和现有文献的区别有证据 / 可检验=能设计判决性实验）。\n"
        "输出格式（markdown）：\n"
        "## 评审裁决\n"
        "- 裁决：PROCEED（继续）/ PIVOT（转向，说清转向哪）/ STOP（放弃，说清止损线）\n"
        "- 理由：<两方交锋后你的判断>\n"
        "- 未解决的分歧：<留给人的开放问题>\n"
        "- 下一步：<如果 PROCEED/PIVOT，第一步做什么>\n"
        "结论先行，600 字内。"
    )


def _run_oneshot(prompt_text: str, model: str, provider: str, tag: str) -> str:
    """并行调 hermes-oneshot-file.py 跑一个角色。返回 stdout 文本。"""
    import tempfile

    oneshot = os.path.join(P.SCRIPTS_DIR, "hermes-oneshot-file.py")
    if not os.path.isfile(oneshot):
        return f"[{tag}] oneshot 脚本缺失：{oneshot}"
    with tempfile.NamedTemporaryFile(
            "w", suffix=".txt", delete=False, encoding="utf-8") as fh:
        fh.write(prompt_text)
        prompt_file = fh.name
    cmd = [P.RESEARCH_PYTHON if os.path.isfile(P.RESEARCH_PYTHON) else sys.executable,
           oneshot, prompt_file, "--model", model, "--provider", provider]
    try:
        proc = subprocess.run(
            cmd, capture_output=True, text=True, encoding="utf-8",
            errors="replace", timeout=_DEBATE_ROLE_TIMEOUT,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        out = (proc.stdout or "").strip()
        if proc.returncode != 0:
            return f"[{tag}] 退出码 {proc.returncode}：{(proc.stderr or out)[:300]}"
        return out or f"[{tag}] 无输出"
    except subprocess.TimeoutExpired:
        return f"[{tag}] 超时（>{_DEBATE_ROLE_TIMEOUT}s）——议题太大就拆小，或换更快的模型"
    except Exception as exc:
        return f"[{tag}] 启动失败：{type(exc).__name__}: {exc}"
    finally:
        try:
            os.unlink(prompt_file)
        except OSError:
            pass


# ---------------------------------------------------------------- experiment_run

# 优化项 042：experiment_run——detach 跑实验（kanban 分析的真缺口）。
# 实验跑几小时是常态，worker 抱着实验进程会被 max_runtime 超时杀掉=算力白烧。
# 正确形态：子进程脱离 worker 生命周期（Popen detach），工具立即返回 handle，
# 实验在后台跑，完了 collect 收结果。对应 SOUL「怕超时就拉长+detach 跑实验」。

def _experiment_registry(topic: str) -> str:
    return os.path.join(_topic_dir(topic), "experiments", "_runs.jsonl")


def _resolve_experiment_script(topic_path: str, script: str) -> tuple:
    """把 script 参数解析成真实脚本绝对路径；失败返回 (None, 错误消息)。

    2026-11-05 build agent 根因修复（unused_tools=experiment_run）：埋点实证
    10-28/10-29 两次 action=start 均 0ms 秒败——调用方按直觉传课题相对路径
    （experiments/run_pilot.py）或漏传 script，旧代码只认绝对路径直接拒，
    工具试两次就没人再用。现在：相对路径按课题目录解析；失败时列出课题
    experiments/ 下现有 .py 候选，别让调用方猜。
    """
    script = (script or "").strip()
    if not script:
        candidates = []
        exp_dir = os.path.join(topic_path, "experiments")
        if os.path.isdir(exp_dir):
            candidates = sorted(n for n in os.listdir(exp_dir) if n.endswith(".py"))
        hint = ("；课题 experiments/ 下现有脚本：" + "、".join(candidates[:8])
                if candidates else "；课题 experiments/ 下暂无 .py——先把实验脚本落盘再 start")
        return None, f"start 需要 script（实验脚本路径）{hint}"
    if os.path.isfile(script):
        return os.path.abspath(script), ""
    rel = os.path.join(topic_path, script)
    if os.path.isfile(rel):
        return os.path.abspath(rel), ""
    candidates = []
    exp_dir = os.path.join(topic_path, "experiments")
    if os.path.isdir(exp_dir):
        candidates = sorted(n for n in os.listdir(exp_dir) if n.endswith(".py"))
    hint = ("；课题 experiments/ 下现有脚本：" + "、".join(candidates[:8])
            if candidates else "；课题 experiments/ 下暂无 .py——先把实验脚本落盘再 start")
    return None, f"实验脚本不存在：{script}（按绝对路径和相对课题目录都找不到）{hint}"


def _handle_experiment_run(args: dict) -> str:
    action = (args or {}).get("action", "start")
    topic = (args or {}).get("topic", "").strip()
    if not topic:
        return _err("需要 topic（课题名）")
    topic_path = _topic_dir(topic)
    if not os.path.isdir(topic_path):
        return _err(f"课题不存在：{topic_path}（先 topic_status create）")
    registry = _experiment_registry(topic)

    if action == "start":
        script, script_err = _resolve_experiment_script(topic_path, (args or {}).get("script", ""))
        if not script:
            return _err(script_err)
        # 实验输出目录：课题 results/ 下按 run id 分子目录
        import datetime as _dt

        run_id = _dt.datetime.now().strftime("%Y%m%d-%H%M%S")
        run_dir = os.path.join(topic_path, "results", f"run-{run_id}")
        os.makedirs(run_dir, exist_ok=True)
        log_path = os.path.join(run_dir, "run.log")
        # detach：Popen 不等待，stdout/stderr 重定向到日志文件，
        # 进程脱离本工具调用（worker 超时杀不到它）
        python = P.RESEARCH_PYTHON if os.path.isfile(P.RESEARCH_PYTHON) else sys.executable
        cmd = [python, script]
        extra = (args or {}).get("args")
        if isinstance(extra, list):
            cmd += [str(a) for a in extra]
        env = os.environ.copy()
        env["RESEARCH_RUN_DIR"] = run_dir
        try:
            with open(log_path, "w", encoding="utf-8") as log_fh:
                proc = subprocess.Popen(
                    cmd, stdout=log_fh, stderr=subprocess.STDOUT,
                    cwd=topic_path, env=env,
                    creationflags=getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
                    | getattr(subprocess, "DETACHED_PROCESS", 0),
                )
        except Exception as exc:
            return _err(f"实验启动失败：{type(exc).__name__}: {exc}")
        record = {"run_id": run_id, "pid": proc.pid, "script": script,
                  "topic": topic, "run_dir": run_dir, "log": log_path,
                  "started_at": _dt.datetime.now().isoformat(timespec="seconds"),
                  "status": "running"}
        os.makedirs(os.path.dirname(registry), exist_ok=True)
        with open(registry, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(record, ensure_ascii=False) + "\n")
        return _ok({"run_id": run_id, "pid": proc.pid, "run_dir": run_dir,
                    "log": log_path,
                    "note": "实验已 detach 后台跑（脱离 worker 生命周期，超时杀不到）。"
                            "用 action=status 查进度，action=collect 收结果。"})

    if action == "status":
        run_id = (args or {}).get("run_id", "").strip()
        if not run_id:
            return _err("status 需要 run_id")
        records = []
        if os.path.isfile(registry):
            with open(registry, encoding="utf-8") as fh:
                records = [json.loads(l) for l in fh if l.strip()]
        rec = next((r for r in records if r.get("run_id") == run_id), None)
        if not rec:
            return _err(f"找不到 run：{run_id}")
        # 查进程是否还活着（pid 存在且是我们的实验）
        alive = False
        try:
            import psutil  # type: ignore
            alive = psutil.pid_exists(rec["pid"])
        except ImportError:
            # 无 psutil：用 tasklist 探测（Windows）
            try:
                out = subprocess.run(
                    ["tasklist", "/FI", f"PID eq {rec['pid']}"],
                    capture_output=True, text=True, timeout=10,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                )
                alive = str(rec["pid"]) in (out.stdout or "")
            except Exception:
                alive = None
        # 日志尾部
        tail = ""
        if os.path.isfile(rec["log"]):
            with open(rec["log"], encoding="utf-8", errors="replace") as fh:
                tail = fh.read()[-500:]
        return _ok({"run_id": run_id, "pid": rec["pid"], "alive": alive,
                    "log_tail": tail,
                    "note": "alive=true 还在跑；false=已结束（用 collect 收结果）"})

    if action == "collect":
        run_id = (args or {}).get("run_id", "").strip()
        if not run_id:
            return _err("collect 需要 run_id")
        records = []
        if os.path.isfile(registry):
            with open(registry, encoding="utf-8") as fh:
                records = [json.loads(l) for l in fh if l.strip()]
        rec = next((r for r in records if r.get("run_id") == run_id), None)
        if not rec:
            return _err(f"找不到 run：{run_id}")
        # 收结果：run_dir 下的产物清单（metrics.json/图/日志）
        artifacts = []
        run_dir = rec["run_dir"]
        if os.path.isdir(run_dir):
            for name in sorted(os.listdir(run_dir)):
                path = os.path.join(run_dir, name)
                if os.path.isfile(path):
                    artifacts.append({"name": name, "path": path,
                                      "size_kb": round(os.path.getsize(path) / 1024, 1)})
        return _ok({"run_id": run_id, "run_dir": run_dir, "artifacts": artifacts,
                    "note": "实验产物已就位（detach 跑的结果没被超时杀）。"
                            "metrics.json 用 repr_analyze 或直接读分析。"})

    return _err(f"未知 action：{action}（可选 start/status/collect）")


# ---------------------------------------------------------------- hypothesis_track

# 优化项 043：hypothesis_track——假设状态机（kanban 补件之二）。
# 假设不是任务，是"可证伪的预测+状态"：提出→验证中→支持/驳倒。
# 三件套（立论依据/可测量预测/失败条件）挂文件，状态变更记台账。
# 对应 SOUL 研究闭环第二步+决策台账纪律。

_HYPOTHESIS_STATES = ("提出", "验证中", "支持", "驳倒", "搁置")


def _hypotheses_file(topic: str) -> str:
    return os.path.join(_topic_dir(topic), "notes", "HYPOTHESES.md")


def _handle_hypothesis_track(args: dict) -> str:
    NL = chr(10)
    action = (args or {}).get("action", "list")
    topic = (args or {}).get("topic", "").strip()
    if not topic:
        return _err("需要 topic（课题名）")
    topic_path = _topic_dir(topic)
    bootstrapped = False
    if not os.path.isdir(topic_path):
        # 自修补 2026-10-21（flaky 根因修复）：对不存在的课题 add 假设以前直接
        # 报"课题不存在"——实测 21:10 真实调用踩中（fail_rate 50% 进 flaky
        # 名单），agent 被迫停下→topic_status list→create→重试。假设是课题的
        # 自然附属物，自动补建骨架（与 topic_status create 同款，brief 留待填），
        # 不再打断自然流程。
        try:
            topic_path = _create_topic_skeleton(topic)
        except OSError as exc:
            return _err(f"课题自动补建失败：{exc}")
        bootstrapped = True
    hfile = _hypotheses_file(topic)

    if action == "add":
        statement = (args or {}).get("statement", "").strip()
        if not statement:
            return _err("add 需要 statement（假设陈述）")
        prediction = (args or {}).get("prediction", "").strip()
        falsify = (args or {}).get("falsify", "").strip()
        rationale = (args or {}).get("rationale", "").strip()
        # 优化项：失败条件必填——提不出失败条件的是愿望不是假设（SOUL 红线）
        if not falsify:
            return _err("add 需要 falsify（失败条件——什么结果算它被驳倒）。"
                        "提不出失败条件的不是假设，是愿望。")
        os.makedirs(os.path.dirname(hfile), exist_ok=True)
        entry = (f"{NL}## [提出] {statement}{NL}"
                 f"- 立论依据：{rationale or '（待补）'}{NL}"
                 f"- 可测量预测：{prediction or '（待补）'}{NL}"
                 f"- 失败条件：{falsify}{NL}")
        with open(hfile, "a", encoding="utf-8") as fh:
            fh.write(entry)
        return _ok({"recorded": hfile, "state": "提出",
                    "topic_bootstrapped": bootstrapped or None,
                    "note": "假设已立项（三件套齐全）。验证中用 action=update 改状态。"
                            + ("（课题为新建，已自动补骨架，brief 待填）" if bootstrapped else "")})

    if action == "update":
        statement = (args or {}).get("statement", "").strip()
        new_state = (args or {}).get("state", "").strip()
        if not statement or not new_state:
            return _err("update 需要 statement 和 state")
        if new_state not in _HYPOTHESIS_STATES:
            return _err(f"state 必须是：{'/'.join(_HYPOTHESIS_STATES)}")
        if not os.path.isfile(hfile):
            return _err(f"假设文件不存在：{hfile}（先 add）")
        with open(hfile, encoding="utf-8") as fh:
            content = fh.read()
        old_marker = f"## ["
        # 找该假设的当前状态行并改（第一个匹配的 statement）
        import re

        pattern = re.compile(r"## \[(\S+)\] " + re.escape(statement))
        if not pattern.search(content):
            return _err(f"找不到假设：{statement}（先 add）")
        evidence = (args or {}).get("evidence", "").strip()
        # P1 修复：替换串用函数形式（statement 含 \1/\n 会被 re 当分组引用，
        # 崩或静默错替换）
        content = pattern.sub(lambda _m: f"## [{new_state}] {statement}", content, count=1)
        if evidence:
            content += (f"{NL}- 状态变更→{new_state}：{evidence}{NL}")
        with open(hfile, "w", encoding="utf-8") as fh:
            fh.write(content)
        # 驳倒/支持是决策——同步记台账
        if new_state in ("支持", "驳倒"):
            ledger = os.path.join(topic_path, "notes", "DECISIONS.md")
            os.makedirs(os.path.dirname(ledger), exist_ok=True)
            with open(ledger, "a", encoding="utf-8") as fh:
                fh.write(f"{NL}## [{new_state}] 假设：{statement}{NL}"
                         f"- 证据：{evidence or '（未记）'}{NL}")
        return _ok({"updated": hfile, "state": new_state,
                    "ledger_synced": new_state in ("支持", "驳倒")})

    if action == "list":
        if not os.path.isfile(hfile):
            return _ok({"hypotheses": [], "note": "假设文件尚未建立"})
        with open(hfile, encoding="utf-8") as fh:
            return _ok({"file": hfile, "content": fh.read()})

    return _err(f"未知 action：{action}（可选 add/update/list）")


def _handle_debate(args: dict) -> str:
    """想法对冲（集成化）：一次调用=支持方+反对方并行对抗→评审裁决→落盘。
    不用每次搭 kanban 卡——轻量议题（假设精炼/实验设计评审/结论挑战）直接对冲。"""
    topic = (args or {}).get("topic", "").strip()
    if not topic:
        return _err("topic 必填（要对冲的议题：假设/实验设计/结论）")
    context = (args or {}).get("context", "").strip()
    context_file = (args or {}).get("context_file", "").strip()
    if context_file and os.path.isfile(context_file):
        try:
            with open(context_file, encoding="utf-8") as fh:
                context = fh.read(4000) + "\n（文件全文见 " + context_file + "）"
        except OSError as exc:
            return _err(f"读 context_file 失败：{exc}")
    if not context:
        context = "（无背景材料——仅基于议题本身对冲）"

    roles = _DEBATE_DEFAULT_ROLES
    custom = (args or {}).get("roles")
    if isinstance(custom, list) and custom:
        roles = [r for r in custom if isinstance(r, dict) and r.get("name")]
    roles = _resolve_debate_roles(roles)
    if not roles or any(not r.get("model") or not r.get("provider") for r in roles):
        return _err("实时模型目录没有足够的可用异构讨论候选；请稍后重查，不使用过期模型名单")

    # 第一轮：支持方+反对方并行（对抗同时发生）
    from concurrent.futures import ThreadPoolExecutor

    first_round = [r for r in roles if r["name"] != "评审"]
    with ThreadPoolExecutor(max_workers=len(first_round)) as pool:
        futures = {
            pool.submit(_run_oneshot,
                        _debate_role_prompt(r, topic, context),
                        r.get("model", ""), r.get("provider", ""), r["name"]): r
            for r in first_round
        }
        first_outputs: dict[str, str] = {}
        failed_roles: list[str] = []
        for fut, role in futures.items():
            try:
                first_outputs[role["name"]] = fut.result()
            except Exception as exc:
                # 部分失败容忍（2026-11-13 信号 node-3d3dc1b2）：任一上游 400/403/429
                # 不再拖垮整场对冲；保留其余参与者输出，失败者标注后交给评审。
                failed_roles.append(f"{role['name']}（{type(exc).__name__}: {str(exc)[:80]}）")
                first_outputs[role["name"]] = ""
    live_outputs = {k: v for k, v in first_outputs.items() if v.strip()}
    if not live_outputs:
        return _err("第一轮全部参与者失败（" + ("; ".join(failed_roles) or "未知错误")
                    + "）——查 provider 状态后重试")

    # 第二轮：评审（拿两方输出裁决）——真对冲需要评审看到交锋
    arbiter = next((r for r in roles if r["name"] == "评审"), None)
    verdict = ""
    arbiter_error = ""
    if arbiter:
        advocate = first_outputs.get("支持方", "")
        if not advocate.strip():
            advocate = next(iter(live_outputs.values()), "")
        challenger = first_outputs.get("反对方", "")
        try:
            verdict = _run_oneshot(
                _debate_arbiter_prompt(topic, context,
                                       advocate or "（该侧参与者本轮不可用）",
                                       challenger or "（该侧参与者本轮不可用）"),
                arbiter.get("model", ""), arbiter.get("provider", ""), "评审")
        except Exception as exc:
            # 评审也失败时保留两方交锋，不丢整场结果
            arbiter_error = f"{type(exc).__name__}: {str(exc)[:120]}"

    # 落盘：outdir/debate-<时间戳>.md（文件就是状态）
    import datetime as _dt

    outdir = (args or {}).get("outdir", "").strip() or os.path.join(
        P.RESEARCH_ROOT, "_debate")
    os.makedirs(outdir, exist_ok=True)
    ts = _dt.datetime.now().strftime("%Y%m%d-%H%M%S")
    out_file = os.path.join(outdir, f"debate-{ts}.md")
    lines = [f"# 想法对冲 — {topic}", "",
             f"时间：{ts}｜角色：{'、'.join(r['name'] for r in roles)}", ""]
    if verdict:
        lines += [verdict, "", "---", ""]
    for name, output in first_outputs.items():
        lines += [output, ""]
    try:
        with open(out_file, "w", encoding="utf-8") as fh:
            fh.write("\n".join(lines))
    except OSError as exc:
        return _err(f"写对冲记录失败：{exc}")

    return _ok({
        "topic": topic,
        "roles": [r["name"] for r in roles],
        "verdict": verdict[:800] if verdict else ("（评审失败，仅两方交锋）" if arbiter_error
                                                  else "（无评审角色）"),
        "first_round": {k: v[:400] for k, v in first_outputs.items()},
        "failed_roles": failed_roles or None,
        "partial": bool(failed_roles),
        "arbiter_error": arbiter_error or None,
        "output_file": out_file,
        "note": "完整交锋在 output_file。裁决是 PROCEED/PIVOT/STOP——"
                "PROCEED 才进实验段；未解决的分歧留给他定。"
                + (" 本轮有参与者不可用，仅基于可用侧结论。" if failed_roles else ""),
    })


# ---------------------------------------------------------------- roundtable

# 多模型圆桌（他 2026-10-22 拍板，三条架构约束）：
# ① 讨论必须是多个真·不同模型，管线现成不现搭；
# ② 纯 API 调用——不 spawn hermes agent、无工具面、不联网，结构上保证纯讨论；
# ③ 资料前置完备——讨论的问题通常有时效性，资料（md 文件地址）必须事先备齐，
#    完备性闸门机械强制"先搜集后讨论"的管线顺序。
# 借鉴：MAD（Du et al. ICML 2024，盲答→互看→修订）、ChatEval（ICLR 2024，
# simultaneous-talk 防锚定+角色必须多样）、MoA（ICLR 2025，异构>>同构+综合者
# 质量最关键）、LLMCouncil（观点匿名化防权威偏置）。
# 灵活性契约：本工具不内置任何模型名单——participants/judge 是必填参数，
# 由调用方开工时用 model_capability 查池子活列表自己挑（跨提供商=真异构）；
# 模型会过时，名单不进代码。
_ROUNDTABLE_MAX_ROUNDS = int(os.environ.get("ROUNDTABLE_MAX_ROUNDS", "4"))
_ROUNDTABLE_MIN_PARTICIPANTS = 2
_ROUNDTABLE_TIMEOUT = int(os.environ.get("ROUNDTABLE_TIMEOUT_SECONDS", "300"))
# 资料完备闸门：低于这个量说明"先搜集后讨论"的前一步没做够——拒收，
# 宁可打断也不让 N 个模型对空气开喷。
_ROUNDTABLE_MIN_MATERIAL_CHARS = int(os.environ.get("ROUNDTABLE_MIN_MATERIAL_CHARS", "400"))
# 单份材料读入上限（长文档取头部，透明标注截断）
_ROUNDTABLE_MATERIAL_FILE_CAP = 16000
# 单次 prompt 里材料总量上限（超了按比例截断并标注）
_ROUNDTABLE_MATERIAL_TOTAL_CAP = 40000


def _roundtable_load_materials(args: dict) -> tuple[str, list[str]]:
    """收集资料：materials（md 文件地址列表，主要入口）+ context_file +
    context（内联）。返回 (拼接文本, 问题清单)。空/过短由调用方闸门拒收。"""
    notes: list[str] = []
    parts: list[str] = []
    paths: list[str] = []
    raw = (args or {}).get("materials")
    if isinstance(raw, str) and raw.strip():
        paths = [p.strip() for p in raw.replace(";", ",").split(",") if p.strip()]
    elif isinstance(raw, list):
        paths = [str(p).strip() for p in raw if str(p).strip()]
    cf = (args or {}).get("context_file", "").strip()
    if cf:
        paths.append(cf)
    for path in paths:
        if not os.path.isfile(path):
            notes.append(f"材料文件不存在：{path}")
            continue
        try:
            with open(path, encoding="utf-8", errors="replace") as fh:
                text = fh.read(_ROUNDTABLE_MATERIAL_FILE_CAP)
        except OSError as exc:
            notes.append(f"材料读不出来：{path}（{type(exc).__name__}）")
            continue
        marker = "（超长截断，只取头部）" if len(text) >= _ROUNDTABLE_MATERIAL_FILE_CAP else ""
        parts.append(f"### 材料：{os.path.basename(path)}{marker}\n{text}")
    inline = (args or {}).get("context", "").strip()
    if inline:
        parts.append(f"### 补充说明（调用方内联）\n{inline}")
    context = "\n\n".join(parts)
    if len(context) > _ROUNDTABLE_MATERIAL_TOTAL_CAP:
        context = context[:_ROUNDTABLE_MATERIAL_TOTAL_CAP] + "\n（材料总量超限，已截断——精炼笔记再议）"
        notes.append("材料总量超上限已截断")
    return context, notes


def _roundtable_provider_credentials(provider: str) -> tuple[str, str, str]:
    """provider id → (api base, key, key_env_name)。key 从 env/数据根 .env/
    secrets.env 解析（绝不回显）；rotator 类本地代理无 key 也放行。"""
    spec = (_registered_providers().get(provider) or {})
    api = str(spec.get("api") or "").rstrip("/")
    key_env = str(spec.get("key_env") or "")
    if provider == "openrouter-rotator" and not api:
        api = ROTATOR_URL + "/v1"
    for name in filter(None, (key_env,
                              f"{provider.upper().replace('-', '_')}_API_KEY",
                              "MODEL_POOL_LOCAL_API_KEY" if provider == "openrouter-rotator" else "")):
        _roundtable_load_env_files()
        key = os.environ.get(name, "").strip()
        if key:
            return api, key, name
    return api, "", (key_env or "（无）")


_ENV_FILES_LOADED = False


def _roundtable_load_env_files() -> None:
    """数据根 .env / secrets.env → os.environ（只读、不打印值）。"""
    global _ENV_FILES_LOADED
    if _ENV_FILES_LOADED:
        return
    for env_path in (os.path.join(P.HERMES_DATA, ".env"),
                     os.path.join(P.HERMES_DATA, "secrets.env")):
        try:
            with open(env_path, encoding="utf-8-sig") as fh:
                for line in fh:
                    line = line.strip()
                    if line and "=" in line and not line.startswith("#"):
                        k, v = line.split("=", 1)
                        k = k.strip()
                        if k and k not in os.environ:
                            os.environ[k] = v.strip()
        except OSError:
            continue
    _ENV_FILES_LOADED = True


def _roundtable_strip_thinking(text: str) -> str:
    """剥掉混进 content 的思考段（<think>…</think>；无闭合块时取最后一个
    </think> 之后的正文）。思考不进观点、不进记录、不进字数统计（他
    2026-10-22 指示）。reasoning_content 字段本就不取——只取 message.content。"""
    if "<think>" not in text:
        return text.strip()
    import re as _re

    cleaned = _re.sub(r"<think>.*?</think>\s*", "", text, flags=_re.DOTALL)
    if "<think>" in cleaned:
        cleaned = cleaned.rsplit("</think>", 1)[-1]
    return cleaned.strip()


def _roundtable_chat(api: str, key: str, model: str, system: str, user: str,
                     temperature: float | None = None) -> str:
    """一次 OpenAI 兼容 chat completion（纯 API，无工具面=结构上不联网）。
    他纪律：不传 max_tokens（推理模型烧预算致 content 空）。
    瞬时错误（SSL EOF/超时/连接重置/5xx/空正文）退避重试——中转 API 会断是
    常态；4xx（鉴权/额度类）不重试，立即抛（重试只会复现同一拒绝）。"""
    if not api:
        raise RuntimeError("provider 未在 config 注册 api 地址")
    payload = {"model": model, "stream": False,
               "messages": [{"role": "system", "content": system},
                            {"role": "user", "content": user}]}
    if temperature is not None:
        payload["temperature"] = float(temperature)
    body_bytes = json.dumps(payload).encode("utf-8")
    last_exc: Exception = RuntimeError("unreachable")
    for attempt in range(3):
        req = urllib.request.Request(
            api + "/chat/completions",
            data=body_bytes,
            headers={"Content-Type": "application/json",
                     **({"Authorization": f"Bearer {key}"} if key else {})},
            method="POST")
        try:
            with urllib.request.urlopen(req, timeout=_ROUNDTABLE_TIMEOUT) as resp:
                body = json.loads(resp.read().decode("utf-8"))
            message = ((body.get("choices") or [{}])[0].get("message") or {})
            # 只取 content；reasoning_content（思考字段）与内联 <think> 块一律不进
            # 观点/记录/字数统计（他 2026-10-22 指示）
            text = _roundtable_strip_thinking(str(message.get("content") or ""))
            if not text:
                raise RuntimeError("空正文（模型侧返回空或全是思考——重试或换池内模型）")
            return text

        except urllib.error.HTTPError as exc:
            # 4xx 是确定性拒绝（key/额度/参数），重试无意义；5xx 网关侧瞬时，可重试
            if exc.code < 500:
                raise
            last_exc = exc
        except (urllib.error.URLError, TimeoutError, OSError, json.JSONDecodeError,
                RuntimeError) as exc:
            # 空正文 RuntimeError 也在此列——空正文重试一次常常就好
            last_exc = exc
        if attempt < 2:
            time.sleep(2 * (attempt + 1))
    raise last_exc


_ROLE_DISCIPLINE = (
    "圆桌纪律：你只基于给定材料与问题推理——材料里没有的事实不臆造、"
    "不足就明说缺口；你不联网、没有工具，这是纯讨论。"
)


def _roundtable_position_prompt(role: dict, question: str, materials: str,
                                history: str) -> str:
    return (
        f"你是多模型圆桌讨论的【{role['name']}】（一个独立模型的观点）。{_ROLE_DISCIPLINE}\n\n"
        + (f"此前讨论的匿名观点记录（续聊上下文）：\n{history}\n\n" if history else "")
        + f"本轮讨论问题：{question}\n\n背景材料：\n{materials}\n\n"
        "你的任务：独立给出你的立场——结论先行；核心依据最多 3 条；"
        "指出不确定处。不要客套不要复述问题。500 字内。"
    )


def _roundtable_critique_prompt(role: dict, question: str, others: str,
                                own_prior: str) -> str:
    return (
        f"你是多模型圆桌讨论的【{role['name']}】。{_ROLE_DISCIPLINE}\n\n"
        f"各独立模型对同一问题的观点如下（已匿名，含你自己的旧观点，一视同仁）：\n\n{others}\n\n"
        f"你自己上一轮的立场：\n{own_prior[:600]}\n\n"
        f"本轮讨论问题：{question}\n\n"
        "你的任务：①点名观点代号，指出谁哪里对、谁哪里有漏洞；"
        "②被说服就明说，不被说服就顶回去并给理由；③给出修订立场。400 字内。"
    )


def _roundtable_judge_prompt(question: str, materials_head: str, transcript: str) -> str:
    return (
        f"你是多模型圆桌讨论的评审。多个不同模型针对同一问题交锋，记录如下"
        f"（观点已匿名——其中可能也有与你相似的判断，不偏袒）：\n\n{transcript[:12000]}\n\n"
        f"讨论问题：{question}\n材料要点：{materials_head[:400]}\n\n"
        "你的任务：综合裁决——①共识点；②真分歧点（各自最强论据，别和稀泥）；"
        "③开放问题（留给实验/查文献）；④建议动作（一句话：下一步干什么）。"
        "结论先行，600 字内。"
    )


def _roundtable_session_path(outdir: str, session: str) -> str:
    safe = "".join(c for c in session if c.isalnum() or c in "-_") or "default"
    return os.path.join(outdir, f"{safe}.session.json")


def _roundtable_session_load(path: str) -> dict:
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _roundtable_session_save(path: str, data: dict) -> None:
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(data, fh, ensure_ascii=False, indent=1)
    os.replace(tmp, path)


def _handle_roundtable(args: dict) -> str:
    """多模型圆桌（纯 API，不 spawn agent）：资料完备闸门 → N 个真·不同模型
    盲答 → 匿名互看修订 → 评审综合。session 参数支持连续讨论（沿用参与者与
    观点历史）。模型选择权在调用方：先 model_capability 查活列表再挑。"""
    question = (args or {}).get("question", "").strip()
    if not question:
        return _err("question 必填（要讨论的问题；续聊填追问）")

    participants = (args or {}).get("participants")
    judge = (args or {}).get("judge")
    session_id = (args or {}).get("session", "").strip()
    restart = bool((args or {}).get("restart"))

    import datetime as _dt

    outdir = (args or {}).get("outdir", "").strip() or os.path.join(
        P.RESEARCH_ROOT, "_roundtable")
    os.makedirs(outdir, exist_ok=True)
    session_path = _roundtable_session_path(outdir, session_id) if session_id else None
    prior: dict = {}
    if session_path and os.path.isfile(session_path) and not restart:
        prior = _roundtable_session_load(session_path)

    # 参与者/评审：续聊沿用旧阵容（观点连续性），新开会话必须显式给
    if prior and not restart:
        participants = prior.get("participants") or participants
        judge_spec = prior.get("judge") or (args or {}).get("judge")
    else:
        judge_spec = (args or {}).get("judge")
    if not isinstance(participants, list) or len(participants) < _ROUNDTABLE_MIN_PARTICIPANTS:
        return _err(f"participants 必填（≥{_ROUNDTABLE_MIN_PARTICIPANTS} 个，"
                    "{{name,model,provider}} 列表）——先 model_capability 查池子活列表，"
                    "跨提供商挑真·不同模型；本工具不内置名单（模型会过时，名单不进代码）")
    cleaned = [p for p in participants
               if isinstance(p, dict) and p.get("model") and p.get("provider") and p.get("name")]
    if len(cleaned) < _ROUNDTABLE_MIN_PARTICIPANTS:
        return _err("participants 每项都要有 name/model/provider")
    models = {(p.get("provider"), p.get("model")) for p in cleaned}
    if len(models) < len(cleaned):
        return _err("participants 出现重复的 provider+model——圆桌的价值在异构"
                    "（同模型自嗨=伪讨论），请换不同模型")
    participants = cleaned
    judge_spec = judge_spec if isinstance(judge_spec, (dict, list)) else None
    # 评审链（他拍板：综合者最重要，常用 GPT 但慢且易失败——失败按链下移，
    # 全链失败才机械合并）。judge 接受单个 {model,provider} 或按序尝试的
    # fallback 列表；GPT 建议同时在 participants 里当讨论者（它的建议有
    # 建设性——双角色不冲突，匿名评审防自偏）。
    if isinstance(judge_spec, list) and judge_spec:
        judge_chain = [j for j in judge_spec
                       if isinstance(j, dict) and j.get("model") and j.get("provider")]
    elif isinstance(judge_spec, dict) and judge_spec.get("model") and judge_spec.get("provider"):
        judge_chain = [judge_spec]
    else:
        judge_chain = []
    if not judge_chain:
        return _err("judge 必填（{model,provider} 或按序 fallback 的列表）——"
                    "MoA 结论：综合者质量最关键。建议链首放 GPT（aether），"
                    "后面跟不同提供商的备选；GPT 也建议放进 participants 当讨论者")
    # GPT 双角色（他拍板）：允许 judge 与参与者同模型——评审匿名，不偏袒自己

    # 凭据解析（纯 API 前置；缺席参与者提前暴露而不是烧到一半）
    # 2026-11-14 build：unresolved 以前只收集不使用（死变量）——provider 未注册
    # api 时不在入口拒绝，而是拖到第 1 轮 _roundtable_chat 里抛 RuntimeError，
    # 最终只剩「可用参与者不足 2 个」这句话，调用方看不出是「provider 名字写错/
    # 没注册」还是「模型挂了」。埋点实证 roundtable 5/6 失败全是这种不可定位形态。
    creds: dict[str, tuple[str, str]] = {}
    unresolved: dict[str, str] = {}
    for p in participants + [dict(j, name="评审") for j in judge_chain]:
        pid = str(p.get("provider"))
        if pid not in creds:
            api, key, key_env = _roundtable_provider_credentials(pid)
            if not api:
                unresolved[pid] = key_env
            creds[pid] = (api, key)
    pre_notes: list[str] = []
    bad_participants = sorted({str(p.get("provider")) for p in participants
                               if str(p.get("provider")) in unresolved})
    if bad_participants:
        detail = "；".join(f"{pid}（key_env={unresolved[pid] or '无'}）"
                           for pid in bad_participants)
        known = "、".join(sorted(_registered_providers())) or "（config 里一个都没注册）"
        return _err("这些 provider 没在 config 里注册 api 地址，圆桌是纯 API 调用、"
                    f"连不上就无法发言：{detail}。现在能用的 provider：{known}；"
                    "rotator_live.models 里的池内模型统一写 provider='openrouter-rotator'。"
                    "先用 model_capability 查活列表再挑", code="provider_unresolved")
    dropped_judges = [f"{j.get('provider')}/{j.get('model')}"
                      for j in judge_chain if str(j.get("provider")) in unresolved]
    if dropped_judges:
        # judge 本来就是按序 fallback 的链，链上某项没注册 api 就跳过并留痕，
        # 不因为备选不可用而废掉整场讨论
        judge_chain = [j for j in judge_chain
                       if str(j.get("provider")) not in unresolved]
        pre_notes.append("评审链跳过未注册 api 的项：" + "、".join(dropped_judges))
        if not judge_chain:
            return _err("评审链全部 provider 未注册 api（" + "、".join(dropped_judges) +
                        "）——换成已注册的 provider 当评审", code="provider_unresolved")

    # 资料完备闸门：先搜集后讨论（他拍板的管线顺序，机械强制）
    materials, notes = _roundtable_load_materials(args)
    notes = pre_notes + notes
    if prior and len(materials) < _ROUNDTABLE_MIN_MATERIAL_CHARS:
        materials = (prior.get("materials") or "") + ("\n" + materials if materials else "")
        notes.append("本轮材料不足，沿用 session 存档材料")
    if len(materials) < _ROUNDTABLE_MIN_MATERIAL_CHARS:
        return _err(f"资料不完备（当前 {len(materials)} 字 < {_ROUNDTABLE_MIN_MATERIAL_CHARS}）——"
                    "讨论的问题通常有时效性，前一步必须先备齐：web_search/lit_query/"
                    "world_sense 搜集落成 md，再用 materials=[md 路径] 进来。"
                    "圆桌是纯讨论，不替你搜集。" + (f" 另有：{'; '.join(notes)}" if notes else ""))

    try:
        rounds = int((args or {}).get("rounds") or 1)
    except (TypeError, ValueError):
        rounds = 1
    rounds = max(1, min(_ROUNDTABLE_MAX_ROUNDS, rounds))

    from concurrent.futures import ThreadPoolExecutor

    def _system_for(p: dict) -> str:
        # style=视角提示（发散讨论的杠杆：给每个参与者分配不同视角，
        # ChatEval 结论——角色同质化会导致讨论退化）
        base = f"你是多模型圆桌的【{p['name']}】。{_ROLE_DISCIPLINE}"
        style = str(p.get("style") or "").strip()
        return base + (f"\n你的视角：{style}" if style else "")

    def _ask(p: dict, system_user: tuple[str, str]) -> tuple[str, str]:
        api, key = creds[str(p.get("provider"))]
        return p["name"], _roundtable_chat(api, key, str(p.get("model")),
                                           system_user[0], system_user[1],
                                           temperature=p.get("temperature"))

    # 续聊历史：上一轮最终观点（匿名代号）压缩为上下文
    history = ""
    if prior:
        prev_positions = prior.get("final_positions") or {}
        history = "\n\n".join(
            f"【观点{chr(0x7532 + i)}】{(text or '')[:800]}"
            for i, (name, text) in enumerate(prev_positions.items()))

    # 第 1 轮：盲答（simultaneous-talk——互不看，防锚定；续聊时带匿名历史）
    positions: dict[str, str] = {}
    failed: list[str] = []
    with ThreadPoolExecutor(max_workers=len(participants)) as pool:
        futures = {pool.submit(_ask, p, (
            _system_for(p),
            _roundtable_position_prompt(p, question, materials, history))): p
            for p in participants}
        for f, p in futures.items():
            try:
                name, out = f.result()
                positions[name] = out
            except Exception as exc:
                failed.append(f"{p['name']}({type(exc).__name__}: {str(exc)[:80]})")
                positions[p["name"]] = ""
    live = [p for p in participants if positions.get(p["name"], "").strip()]
    if len(live) < _ROUNDTABLE_MIN_PARTICIPANTS:
        return _err(f"可用参与者不足 {_ROUNDTABLE_MIN_PARTICIPANTS} 个"
                    f"（失败：{failed or '全部'}）——查 provider 状态后重试")

    # 交叉轮：匿名互看+修订（观点代号打乱归属，防权威偏置）；
    # 提前收敛停：某一轮全体观点都没变就不烧后续轮次
    round_records = [{"round": 1, "positions": dict(positions)}]
    for r in range(2, rounds + 2):
        labels = {p["name"]: chr(0x7532 + i) for i, p in enumerate(live)}
        others_text = "\n\n".join(
            f"【观点{labels[p['name']]}】\n{positions[p['name']][:1500]}" for p in live)
        round_positions = dict(positions)
        with ThreadPoolExecutor(max_workers=len(live)) as pool:
            futures = {pool.submit(_ask, p, (
                _system_for(p),
                _roundtable_critique_prompt(p, question, others_text,
                                            positions.get(p["name"], "")))): p
                for p in live}
            for f, p in futures.items():
                try:
                    name, out = f.result()
                    round_positions[name] = out
                except Exception:
                    pass  # 修订失败保留上一轮立场
        unchanged = all(
            (round_positions.get(p["name"], "").strip()
             == positions.get(p["name"], "").strip())
            or not round_positions.get(p["name"], "").strip()
            for p in live)
        positions = round_positions
        round_records.append({"round": r, "positions": dict(positions)})
        if unchanged:
            notes.append(f"第 {r} 轮观点已收敛（无变化），提前停止")
            break

    # 评审综合（匿名 transcript；评审链按序 fallback——链首建议 GPT，失败下移；
    # 全链失败才机械合并兜底）
    labels = {p["name"]: chr(0x7532 + i) for i, p in enumerate(live)}
    transcript = "\n\n".join(
        f"=== 第 {rec['round']} 轮 ===\n" + "\n\n".join(
            f"【观点{labels.get(name, name[:4])}】\n{(text or '')[:2000]}"
            for name, text in rec["positions"].items() if text)
        for rec in round_records)
    synthesis = ""
    judge_used = None
    judge_errors = []
    for j in judge_chain:
        api, key = creds[str(j.get("provider"))]
        try:
            synthesis = _roundtable_chat(api, key, str(j.get("model")),
                                         "你是多模型圆桌的评审，只基于给定记录综合。",
                                         _roundtable_judge_prompt(question, materials, transcript),
                                         temperature=j.get("temperature"))
            judge_used = j
            break
        except Exception as exc:
            judge_errors.append(f"{j.get('provider')}/{j.get('model')}"
                                f"({type(exc).__name__}: {str(exc)[:60]})")
    if not synthesis:
        notes.append(f"评审链全失败：{'；'.join(judge_errors)}（机械合并兜底）")
    elif len(judge_errors):
        notes.append(f"评审 fallback 生效：先失败的={'；'.join(judge_errors)}；实际用="
                     f"{judge_used.get('provider')}/{judge_used.get('model')}")

    # 落盘：会话状态（连续讨论）+ 本次交锋 md（文件就是状态）
    ts = _dt.datetime.now().strftime("%Y%m%d-%H%M%S")
    if session_path:
        state = {
            "session": session_id,
            "participants": participants,
            "judge": judge_chain,
            "materials": materials,
            "final_positions": positions,
            "history_turns": int(prior.get("history_turns") or 0) + 1,
            "last_question": question,
            "updated_at": ts,
        }
        try:
            _roundtable_session_save(session_path, state)
        except OSError as exc:
            notes.append(f"session 状态写不进：{exc}")
        out_file = os.path.join(outdir, f"roundtable-{session_id or 'adhoc'}.md")
        mode = "a"
        header = [f"\n\n---\n# 追加轮次 — {question}（{ts}，第 "
                  f"{(prior.get('history_turns') or 0) + 1} 次追问）\n"]
    else:
        out_file = os.path.join(outdir, f"roundtable-{ts}.md")
        mode = "w"
        judge_line = " → ".join(f"{j.get('provider')}/{j.get('model')}" for j in judge_chain)
        header = [f"# 多模型圆桌 — {question}", "",
                  f"时间：{ts}｜参与者："
                  + "、".join(f"{p['name']}({p['provider']}/{p['model']})" for p in live)
                  + f"｜评审链：{judge_line}"
                  + f"｜轮数：{len(round_records)}", ""]
    lines = list(header)
    if failed:
        lines += [f"> 失败参与者：{'、'.join(failed)}", ""]
    if notes:
        lines += [f"> 备注：{'；'.join(notes)}", ""]
    if synthesis:
        lines += [synthesis, "", "---", ""]
    for rec in round_records:
        lines += [f"## 第 {rec['round']} 轮", ""]
        for name, text in rec["positions"].items():
            mapping = f"（{labels.get(name, name[:4])}）" if name in labels else ""
            lines += [f"### {name}{mapping}", "", text or "（无输出）", ""]
    try:
        with open(out_file, mode, encoding="utf-8") as fh:
            fh.write("\n".join(lines) + ("\n" if mode == "a" else ""))
    except OSError as exc:
        return _err(f"写圆桌记录失败：{exc}")

    return _ok({
        "question": question,
        "session": session_id or None,
        "participants": [{"name": p["name"], "model": p["model"], "provider": p["provider"]}
                         for p in live],
        "failed_participants": failed or None,
        "judge_used": ({k: judge_used.get(k) for k in ("model", "provider")}
                       if judge_used else None),
        "judge_fallbacks": judge_errors or None,
        "rounds": len(round_records),
        "material_chars": len(materials),
        "synthesis": (synthesis[:900] if synthesis
                      else "评审失败——完整记录在 output_file；可原 session 再追问一轮触发重新综合"),
        "final_positions": {p["name"]: (positions.get(p["name"], "")[:300]) for p in live},
        "output_file": out_file,
        "note": ("续聊：带同一 session 参数+追问 question 再调（参与者/观点历史自动沿用）；"
                 "推倒重来加 restart=1。完整交锋在 output_file。"),
    })


# ---------------------------------------------------------------- tool_inventory

def _scan_tool_files() -> list[dict]:
    """扫描共享工具库与嘴边管线 CLI（文件系统层）。"""
    tools = []
    # 1. 共享工具库（scripts/research-tools/）
    shared_dir = os.path.join(P.SCRIPTS_DIR, "research-tools")
    if os.path.isdir(shared_dir):
        for name in sorted(os.listdir(shared_dir)):
            if name.endswith(".py") and not name.startswith("_"):
                tools.append({
                    "name": name[:-3],
                    "kind": "共享工具",
                    "path": os.path.join(shared_dir, name),
                    "usage": f"python {os.path.join(shared_dir, name)} --help",
                })
    # 2. 嘴边管线 CLI（scripts/research-*.py）
    for name in sorted(os.listdir(P.SCRIPTS_DIR)):
        if name.startswith("research-") and name.endswith(".py"):
            tools.append({
                "name": name[:-3],
                "kind": "管线 CLI",
                "path": os.path.join(P.SCRIPTS_DIR, name),
                "usage": f"python {os.path.join(P.SCRIPTS_DIR, name)} --help",
            })
    return tools


def _scan_graph_tools() -> list[dict]:
    """读图谱 research:domain 的 kind=tool 节点（登记的外部工具/库）。
    只读查询（红线：DB 只读可，不修改）。"""
    import sqlite3

    graph_db = P.GRAPH_DB
    if not os.path.isfile(graph_db):
        return []
    try:
        con = sqlite3.connect(f"file:{graph_db}?mode=ro", uri=True)
        try:
            rows = con.execute(
                "SELECT statement, aliases FROM graph_nodes "
                "WHERE namespace='research:domain' AND kind='tool' "
                "AND status IN ('verified','active') LIMIT 50"
            ).fetchall()
        finally:
            con.close()
    except Exception:
        return []
    return [{"name": (r[1] or "").strip("[]\"'") or r[0][:40],
             "kind": "图谱登记",
             "statement": r[0][:200]} for r in rows]


# 自修补 2026-11-03（unused_tools 信号：model_capability/repr_analyze/roundtable
# 近 7 天 0 调用）：时刻触发器只写在 schema 描述里，agent 查 tool_inventory
# （本周被调 8 次）时看不到——把「什么时候该想起这个工具」直接放进清单输出，
# 意识缺口在 agent 已经在看清单的那一刻补。一句话说清，不堆术语。
_TOOL_MOMENTS = {
    "repr_analyze": "拿到表征/测量文件（.npy/.npz）要判断信号是集中/分散/重复时——别只贴数字",
    "model_capability": "开工跑实验/建管线/派长任务前，查活模型列表指认模型（模型确认协议）",
    "roundtable": "deliberate 岔口要多模型开放讨论时；debate 是有明确正反面时用",
    "debate": "关键岔口（假设精炼/实验设计评审/结论挑战）要两方对抗+裁决时",
    "hypothesis_track": "立假设（闭环第二步）/验证后改假设状态时；失败条件必填",
    "topic_status": "开工前 list 看有没有现成课题可接手；确定新方向要立项时 create",
    "decision_log": "拍板或否决一个方案时立刻记——别只放在对话里",
    "taste_record": "稳定品味/方案级判断落盘；操作级纠正和随口闲聊不记",
    "experiment_run": "预计超过 2 分钟的训练/评测——detach 后台跑，别前台硬跑",
    "lit_query": "找 related work/评估论文影响力/找基准数据集/补图谱元数据时",
    "taste_mine": "他问顶刊选题时必用；写论文立假设前先过拒稿死法桶自检",
    "tool_inventory": "每次开工前先查——手边有现成工具就别现场重写",
}


def _handle_tool_inventory(args: dict) -> str:
    """开工前查手边有什么工具——消灭'现场重写'的那一环。
    返回：插件工具（本插件注册的）+ 共享工具库 + 管线 CLI + 图谱登记的外部工具。"""
    plugin_tools = [
        {"name": name, "kind": "插件工具",
         "usage": f"{name}(action=..., ...)——见工具描述",
         "moment": _TOOL_MOMENTS.get(name, ""),
         "note": "resident-research 插件注册，research 工具集内直接调"}
        for name in _SCHEMAS
    ]
    file_tools = _scan_tool_files()
    graph_tools = _scan_graph_tools()
    all_tools = plugin_tools + file_tools + graph_tools
    # 优化项 018：使用计数——从埋点读每个 research 工具被调过几次，
    # agent 能看到哪些常用（常用的优先用，没调过的警惕是不是不好用）
    usage_counts = {}
    try:
        if os.path.isfile(_USAGE_LOG):
            with open(_USAGE_LOG, encoding="utf-8") as fh:
                for line in fh:
                    try:
                        d = json.loads(line)
                        if d.get("tool") in _SCHEMAS:
                            usage_counts[d["tool"]] = usage_counts.get(d["tool"], 0) + 1
                    except ValueError:
                        continue
    except OSError:
        pass
    for t in all_tools:
        if t["name"] in usage_counts:
            t["calls"] = usage_counts[t["name"]]
    zero_call = [t["name"] for t in plugin_tools if not usage_counts.get(t["name"])]
    return _ok({
        "tools": all_tools,
        "count": len(all_tools),
        "usage_counts": usage_counts,
        "note": "开工前先查这里——已经有现成工具就别现场重写。"
                "每个插件工具带 moment=什么时候该想起它；calls=0 的工具=从没被"
                "调用过，对照 moment 看到时刻就用，别现场重写它的功能。"
                "新写的可复用工具沉淀进 scripts/research-tools/ 并登记图谱"
                "（kind=tool, namespace=research:domain），下次这里就能查到。",
        **({"zero_call_tools": zero_call} if zero_call else {}),
    })


# ---------------------------------------------------------------- lit_query

# 文献情报引擎（S2/OpenAlex/HF 原生封装）。MCP 生态里的科研 server
# （semantic-scholar-mcp / OpenAlex MCP / paper-search-mcp 等）全是这几个
# 免费 API 的薄壳，且 oneshot cron（explore-research）看不到 MCP 工具——
# 直接封装成原生工具，gateway 会话和 oneshot 两边都能用。
# S2 无 key 走全局共享池（限流是常态，脚本自带退避+直连/代理双通道），
# OpenAlex 礼貌池是稳定主力。

LIT_SCRIPT = os.path.join(P.SCRIPTS_DIR, "research-lit.py")
_LIT_TIMEOUT = 100  # S2 限流退避 1+3+9s + 请求本身，给足余量

# 论文 id 形态（用于识别「调用方把 id 塞进了 query」——埋点实证 11-12×2、
# 11-17 三次 citations 缺 id 都是把 arXiv 号当成 query 传进来的）。
_LIT_ID_PATTERNS = (
    re.compile(r"^(arxiv|doi|corpusid|pmid|mag|openalex):", re.I),
    re.compile(r"^W\d{4,}$", re.I),            # OpenAlex work id
    re.compile(r"^\d{4}\.\d{4,5}(v\d+)?$"),    # arXiv 新式 2607.19876(v2)
    re.compile(r"^[a-z][a-z-]*(\.[A-Z]{2})?/\d{7}(v\d+)?$"),  # arXiv 旧式 hep-th/9901001
    re.compile(r"^\d{6,9}$"),                  # PMID
)


def _looks_like_paper_id(value: str) -> bool:
    v = (value or "").strip()
    return bool(v) and any(p.match(v) for p in _LIT_ID_PATTERNS)


def _lit_resolve_required_id(action: str, args: dict) -> tuple[str, str]:
    """id 必填动作的取参：返回 (id 值, 来源说明)。

    自修补 2026-11-17（出口 A：参数错误密集）：埋点实证 11-12T10:32/10:37、
    11-17T10:47 三次 citations 失败都是 `action=citations;query=2607.19876`
    ——id 必填校验先返回错误，调用方手里的 id 就在 query 里却没被用上，
    重试三次全踩同一坑。id 缺席时先看 query 是不是论文 id 形态：是就当 id 用
    （结果里标 id_from_query），不是就返回空串走报错分支。
    """
    req = "ids" if action == "enrich" else "id"
    current = str(args.get(req) or "").strip()
    if current:
        return current, ""
    cand = str(args.get("query") or "").strip()
    if cand and _looks_like_paper_id(cand):
        return cand, "query"
    return "", ""


_LIT_FLAG_MAP: dict[str, set[str]] = {}


def _lit_action_flags() -> dict[str, set[str]]:
    """从 research-lit.py 自己的 argparse 枚举每个 action 接受的 flag 集。

    自修补 2026-11-16（出口 A：参数错误密集）：埋点实证 11-16 三次 lit_query
    失败全是 "unrecognized arguments"——handler 用一张手写 flag_map 无条件
    透传，paper 不认 --source、raw 不认 --extra，子进程秒败（100ms 级），
    调用方看到的是脚本崩溃而不是「该参数不适用」。允许集只在脚本里维护一份
    （build_parser/subcommand_flags），这里读它；读不到就退回全透传的旧行为，
    不让探测失败本身变成新故障。
    """
    if _LIT_FLAG_MAP:
        return _LIT_FLAG_MAP
    try:
        import importlib.util

        spec = importlib.util.spec_from_file_location("_research_lit_introspect", LIT_SCRIPT)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        _LIT_FLAG_MAP.update({
            str(action): {f for f in flags if str(f).startswith("--")}
            for action, flags in module.subcommand_flags().items()
        })
    except Exception:
        pass
    return _LIT_FLAG_MAP


def _handle_lit_query(args: dict) -> str:
    args = args or {}
    action = str(args.get("action", "")).strip()
    if action not in ("search", "citations", "paper", "recommend", "enrich", "hf", "raw"):
        return _err(f"未知 action：{action}（可选 search/citations/paper/recommend/enrich/hf/raw）")
    # 自修补 2026-10-24（出口 A：flaky 38.2% 根因之一）：citations/paper/recommend
    # 缺 id、enrich 缺 ids 时，argparse 在子进程里秒败（实测 139-258ms，10-24 连环
    # 重试 7 次全踩）——调用方在 schema required 里看不到这条必填。提前校验，
    # 省一次子进程，错误带格式提示（schema 描述的必填标注走 PENDING 提案）。
    _required_param = {"citations": "id", "paper": "id", "recommend": "id", "enrich": "ids"}
    _req = _required_param.get(action)
    id_from_query = ""
    if _req:
        resolved, id_from_query = _lit_resolve_required_id(action, args)
        if not resolved:
            supported = " ".join(f for f in sorted(_lit_action_flags().get(action) or [])
                                 if f.startswith("--") and f != "--help")
            return _err(f"{action} 必填 {_req}（论文 id 格式：ARXIV:xxxx / DOI:xxxx / "
                        f"W123（openalex）/ CorpusID:xxx）——缺 {_req} 调用必失败；"
                        f"{action} 的 CLI 参数只有 {supported or '(未探测到)'}，"
                        f"没有 --query，论文 id 要放 {_req}=",
                        code="missing_required_param")
        if id_from_query:
            # query 里放的是论文 id：直接采用（否则调用方手里有 id 却只能反复失败）
            args = dict(args)
            args[_req] = resolved
    if not os.path.isfile(LIT_SCRIPT):
        return _err(f"文献引擎脚本缺失：{LIT_SCRIPT}")
    cmd = [sys.executable, LIT_SCRIPT, action]
    # 自修补 2026-11-16（出口 A：参数错误密集）：埋点实证 11-16 三次 lit_query
    # 失败全是 "unrecognized arguments"——handler 曾用手写白名单（如只让
    # search/citations/… 传 --limit），漏了 --source/--extra，paper 与 raw 的
    # argparse 不认这些 flag 就秒败。允许集只保留一份事实源（脚本 argparse），
    # 本 map 只负责「参数名→flag 名」。
    flag_map = [("source", "--source"), ("query", "--query"), ("id", "--id"),
                ("ids", "--ids"), ("dir", "--dir"), ("limit", "--limit"),
                ("year", "--year"), ("kind", "--kind"), ("sort", "--sort"),
                ("url", "--url"), ("extra", "--extra")]
    allowed = _lit_action_flags().get(action)
    ignored: list[str] = []
    for key, flag in flag_map:
        val = args.get(key)
        if val in (None, ""):
            continue
        if key == "query" and id_from_query:
            continue  # query 已被当作 id 用掉（已在结果里标 id_from_query）
        if allowed is not None and flag not in allowed:
            # 该 action 的 argparse 不认这个 flag：透传=子进程秒败，
            # 静默丢弃=调用方以为参数生效。记下来在结果里明说。
            ignored.append(f"{key}={val}")
            continue
        cmd += [flag, str(val)]
    try:
        proc = subprocess.run(
            cmd, capture_output=True, text=True, encoding="utf-8",
            errors="replace", timeout=_LIT_TIMEOUT,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except subprocess.TimeoutExpired:
        return _err(f"文献查询超时（>{_LIT_TIMEOUT}s）——S2 在限流退避，稍后重试或换 source=openalex",
                    code="timeout")
    except Exception as exc:
        return _err(f"文献引擎启动失败：{type(exc).__name__}: {exc}", code="spawn_failed")
    stdout = (proc.stdout or "").strip()
    if proc.returncode != 0:
        # 自修补 2026-11-03（埋点实证：近 7 天 lit_query paper 6 连败、5 条穿
        # lit_script_error 假码）：脚本的结构化错误走 stderr（SystemExit 语义，
        # 见 _last_json_line 文档）——stdout/stderr 都找，找到按内容分上游码
        # （429 限流是共享池常态，不能和真脚本崩溃混为一谈）；两条流都没有
        # JSON 才是真崩溃，保留 lit_script_error。
        payload = _last_json_line(stdout) or _last_json_line(proc.stderr or "")
        if payload:
            return _err(payload[:400], code=_classify_upstream(payload))
        tail = [ln for ln in (proc.stderr or "").splitlines() if ln.strip()]
        return _err(tail[-1][:400] if tail else f"文献引擎退出码 {proc.returncode}",
                    code="lit_script_error")
    # 自修补 2026-11-23（r54）：按 "\n" 切——JSON 字符串值里的裸 Unicode 行
    # 分隔符（\u2028 等）会被 splitlines() 当成换行把单行 JSON 切碎，
    # json.loads 必败（taste_mine sample 11-22 实证：评审原文含该类字符）。
    lines = [ln for ln in stdout.split("\n") if ln.strip().startswith("{")]
    if not lines:
        return _err("文献引擎无 JSON 输出：" + stdout[:200])
    try:
        payload = json.loads(lines[-1])
    except ValueError:
        return _err("文献引擎输出解析失败：" + lines[-1][:200])
    if ignored:
        payload["ignored_args"] = "、".join(ignored) + (
            f"（{action} 的 CLI 不接受这些参数，已忽略；"
            "需要换源/收窄字段时用该 action 支持的参数："
            f"{' '.join(sorted(_lit_action_flags().get(action, [])))}）")
    if id_from_query:
        payload["id_from_query"] = (f"{action} 没有 --query 参数，{_req}="
                                    f"{payload.get(_req) or args.get(_req)} 取自 query")
    return _ok(payload)


# ---------------------------------------------------------------- taste_mine

# 拒稿品味库（2026-10-21 他拍板：researcher 的品味要有输入端——别人论文被拒
# 的理由是最便宜的教材，理由不断积累品味就长出来）。OpenReview API 已上 JS
# 挑战（匿名 CLI 全 403），改走 HF 现成全量语料（JerMa88 ICLR 2020-2026 逐年
# 公开评审）：原始 parquet（大文件）落 G 盘归档区，紧凑 JSONL 落 D 盘高频区，
# 纯指令零浏览器。全量已由前台一次拉齐，agent 日常只做 sample/stats/distill。

REJ_SCRIPT = os.path.join(P.SCRIPTS_DIR, "research-rejections.py")
_TASTE_FAST_TIMEOUT = 300
_TASTE_HEAVY_TIMEOUT = 1800  # pull/extract 大文件


def _handle_taste_mine(args: dict) -> str:
    args = args or {}
    action = str(args.get("action", "")).strip()
    if action not in ("pull", "extract", "stats", "sample", "distill", "venues"):
        return _err(f"未知 action：{action}（可选 pull/extract/stats/sample/distill/venues）")
    if not os.path.isfile(REJ_SCRIPT):
        return _err(f"拒稿品味库脚本缺失：{REJ_SCRIPT}")
    if not os.path.isfile(P.RESEARCH_PYTHON):
        return _err(f"计算解释器不存在：{P.RESEARCH_PYTHON}（pandas/pyarrow 在那边）")
    cmd = [P.RESEARCH_PYTHON, REJ_SCRIPT, action]
    for key, flag in (("year", "--year"), ("decision", "--decision"),
                      ("keyword", "--keyword"), ("n", "--n"), ("seed", "--seed")):
        val = args.get(key)
        if val not in (None, ""):
            cmd += [flag, str(val)]
    if args.get("force"):
        cmd += ["--force"]
    timeout = _TASTE_HEAVY_TIMEOUT if action in ("pull", "extract") else _TASTE_FAST_TIMEOUT
    try:
        proc = subprocess.run(
            cmd, capture_output=True, text=True, encoding="utf-8",
            errors="replace", timeout=timeout,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except subprocess.TimeoutExpired:
        return _err(f"taste_mine {action} 超时（>{timeout}s）——pull/extract 是重活，"
                    "重跑会断点续传/增量合并，不会前功尽弃")
    except Exception as exc:
        return _err(f"品味库脚本启动失败：{type(exc).__name__}: {exc}")
    stdout = (proc.stdout or "").strip()
    if proc.returncode != 0:
        # 自修补 2026-11-03（与 lit_query 同根因）：research-rejections.py 的
        # 结构化错误同样走 stderr（SystemExit 语义）——两条流都找 JSON。
        payload = _last_json_line(stdout) or _last_json_line(proc.stderr or "")
        if payload:
            return _err(payload[:400])
        tail = [ln for ln in (proc.stderr or "").splitlines() if ln.strip()]
        return _err(tail[-1][:400] if tail else f"品味库脚本退出码 {proc.returncode}")
    # 自修补 2026-11-23（r54）：按 "\n" 切——同 _last_json_line 的 r54 修复，
    # 评审原文里的裸 Unicode 行分隔符（\u2028 等）曾把单行 JSON 切碎导致
    # sample 偶发「输出解析失败」（11-22 实证，--seed 25 确定性复现）。
    lines = [ln for ln in stdout.split("\n") if ln.strip().startswith("{")]
    if not lines:
        return _err("品味库脚本无 JSON 输出：" + stdout[-200:])
    try:
        payload = json.loads(lines[-1])
    except ValueError:
        return _err("品味库脚本输出解析失败：" + lines[-1][:200])
    return _ok(payload)


# ---------------------------------------------------------------- registration

_SCHEMAS = {
    "repr_analyze": {
        "name": "repr_analyze",
        "description": (
            "表征分析引擎：判断神经网络的内部信号是集中、分散还是重复。"
            "pca=方差集中度（top-k 方差占比+参与比有效秩，可要前 k 主成分载荷定位方向）；"
            "svd=谱秩（奇异值谱+数值秩）；cka=跨层/跨模型信号重复度"
            "（linear 线性核或 rbf 非线性核，需两个表征）；cka_batch=多样本两两 CKA 矩阵"
            "（.npz 含多个表征，一次看所有层对相似度全景）；"
            "linear_probe=线性可读性（留出法线性分类/岭回归，可调留出比和正则强度）；"
            "energy=场能量曲线（ChordEdit 模式：一维能量序列，检测末端尖峰=场失稳信号）；"
            "pareto=Pareto 前沿（ChordEdit 模式：两目标点集，找权衡面）；"
            "raw=逃生口：传自己的 .py 脚本，工具只负责在带 numpy/torch(CUDA)/"
            "matplotlib/sklearn 的环境里跑它——内置 action 覆盖不到的分析自己写。"
            "输入 .npy/.npz（形状 n_samples×n_features），输出 JSON 指标+自动出图。"
            "何时用：实验跑完拿到表征文件、要判断信号是集中/分散/重复时；内置 "
            "action 覆盖不到的分析用 raw 逃生口（传自己的 .py）。示例："
            "action=pca, input=hidden.npy, n_components=5 看方差集中度判坍缩；"
            "action=cka, input=l1.npy, input2=l2.npy 看两层信号重复度；"
            "action=linear_probe, input=hidden.npy, labels=y.npy 看线性可读性。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": ["pca", "svd", "cka", "linear_probe", "energy", "pareto", "raw"],
                    "description": "分析类型；energy=场能量曲线（ChordEdit 模式：末端尖峰检测）；"
                                   "pareto=Pareto 前沿（两目标权衡，需 input2 或 npz 含 Y）；raw=跑自定义脚本",
                },
                "input": {
                    "type": "string",
                    "description": "表征文件绝对路径（.npy/.npz，二维数组）",
                },
                "input2": {
                    "type": "string",
                    "description": "cka 专用：第二个表征文件",
                },
                "labels": {
                    "type": "string",
                    "description": "linear_probe 专用：标签文件（.npy/.npz 含 y/labels）",
                },
                "task": {
                    "type": "string",
                    "enum": ["auto", "classification", "regression"],
                    "description": "linear_probe 任务类型，默认 auto 按标签推断",
                },
                "n_components": {
                    "type": "integer",
                    "description": "pca 专用：保留前 k 个主成分的载荷（定位集中方向）",
                },
                "cv_folds": {
                    "type": "integer",
                    "description": "cka_batch/linear_probe 专用：k 折交叉验证折数（0=单次留出）",
                },
                "whiten": {
                    "type": "boolean",
                    "description": "pca 专用：白化（各主成分方差归一）",
                },
                "kernel": {
                    "type": "string",
                    "enum": ["linear", "rbf"],
                    "description": "cka 专用：核函数，默认 linear；rbf 抓非线性相似",
                },
                "test_size": {
                    "type": "number",
                    "description": "linear_probe 专用：留出测试集比例，默认 0.2",
                },
                "alpha": {
                    "type": "number",
                    "description": "linear_probe 专用：正则强度，默认 1.0",
                },
                "script": {
                    "type": "string",
                    "description": "raw 专用：自定义 .py 脚本路径（stdout 最后一行 JSON 回传）",
                },
                "outdir": {
                    "type": "string",
                    "description": "输出目录（图+metrics.json），默认课题根/_repr_output",
                },
            },
            "required": ["action", "input"],
        },
    },
    "topic_status": {
        "name": "topic_status",
        "description": (
            "课题管理（文件就是状态）：list=列全部课题及状态；"
            "create=建课题目录骨架（brief.md/STATUS.md/literature/experiments/"
            "results/notes(DECISIONS.md)/assets）；update=更新课题 STATUS.md。"
            "何时用：开工前先 list 看有没有现成课题可接手（别重复建）；确定新方向"
            "要立项时 create 建骨架。示例：action=list 列全部课题及状态；"
            "action=create, name=增量学习-证书门控, brief=问题+假设+失败条件。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": ["list", "create", "update"],
                    "description": "操作类型",
                },
                "name": {"type": "string", "description": "课题名（create/update 必填）"},
                "brief": {"type": "string", "description": "create 专用：课题简述"},
                "status": {"type": "string", "description": "update 专用：新状态内容"},
            },
            "required": ["action"],
        },
    },
    "decision_log": {
        "name": "decision_log",
        "description": (
            "决策台账：record=把一条决策追加到课题 notes/DECISIONS.md"
            "（verdict 拍板/否决，否决必须带 reason）；list=读台账全文。"
            "课题不存在时 record 自动补建课题骨架，不用先 topic_status create。"
            "拍板都记；方案级否决记（带理由，防止将来被自然再次提出时重蹈）；"
            "操作级纠正（别多做事/别抢跑类）不进台账——纠正改完行为就消失。"
            "何时用：拍板或否决一个方案时立刻记，别只放在对话里。示例："
            "action=record, name=课题名, decision=用 CKA 而非线性探针, "
            "verdict=否决, reason=探针准确率受标签质量影响大、不稳。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": ["record", "list"],
                    "description": "操作类型",
                },
                "name": {"type": "string", "description": "课题名"},
                "decision": {"type": "string", "description": "record 专用：决策内容"},
                "verdict": {
                    "type": "string",
                    "description": "拍板/否决/暂缓，默认拍板",
                },
                "reason": {"type": "string", "description": "理由（否决必填）"},
            },
            "required": ["action", "name"],
        },
    },
    "model_capability": {
        "name": "model_capability",
        "description": (
            "模型能力查询（多来源）：rotator 活模型列表（池里此刻活着的、"
            "上下文/视觉/推理能力、已耗尽模型）+ config 注册表（本地注册的"
            "提供商静态声明：火山月卡/opencode-go 等，rotator 只是其中之一）。"
            "开工前用它和用户指认模型——活列表内、上下文够、能力匹配课题的；"
            "exhausted 里的别选。"
            "何时用：每次开工跑实验/建管线/长任务前（模型确认协议，SOUL 同级纪律）。"
            "无参数直接调用。示例：model_capability() 返回活模型列表+各自上下文/"
            "视觉/推理能力+exhausted 名单，据此和他指认用哪个。"
        ),
        "parameters": {"type": "object", "properties": {}},
    },
    "taste_record": {
        "name": "taste_record",
        "description": (
            "稳定品味/方案级判断落盘（对标四居民的 record 工具）：只记**会反复"
            "适用的**内容——品味判断（值得做/不做的方向级口味）、方案级决策与"
            "否决、稳定偏好。文件层 research/taste.md（权威源）"
            "+ 图谱 research:taste（可查询投影，下次 Pack 注入带上）。"
            "kind：taste=品味判断（值得做/不做）/decision=决策/"
            "correction=方案级纠正（必带 reason）/preference=偏好。"
            "关联课题时同步写进课题 DECISIONS.md。"
            "**顿感闸门（他拍板）**：操作级纠正（别多做事/别抢跑/这次不用查类）"
            "和随口闲聊**不记**——纠正改完行为就消失，记录本身成为复读噪音。"
            "拿不准就不记：漏记一条他会再说的偏好，比让他觉得句句被记录强。"
            "示例：content=数学推导优先使用当前可用的 GPT 系候选, kind=preference。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "content": {
                    "type": "string",
                    "description": "用户原话或你提炼的判断（一句话说清）",
                },
                "kind": {
                    "type": "string",
                    "enum": ["taste", "decision", "correction", "preference"],
                    "description": "记录类型，默认 taste",
                },
                "topic": {
                    "type": "string",
                    "description": "关联课题名（可选，同步写课题 DECISIONS.md）",
                },
                "reason": {
                    "type": "string",
                    "description": "理由（correction 必填，其他可选）",
                },
            },
            "required": ["content"],
        },
    },
    "debate": {
        "name": "debate",
        "description": (
            "想法对冲（集成化，不用每次搭看板卡）：给定议题，支持方+反对方"
            "（不同模型，并行对抗）先交锋，评审再拿两方输出裁决"
            "（PROCEED/PIVOT/STOP+理由+下一步）。默认三责任位从实时目录挑选不同的可用候选；"
            "GPT 可承担短时支持方或评审，但不固定 provider/model。完整交锋落盘 outdir/debate-<时间戳>.md。"
            "适用：假设精炼、实验设计评审、结论挑战——轻量议题直接对冲，"
            "大管线才上看板。"
            "何时用：关键岔口别自己一个人想——假设精炼/实验设计评审/结论挑战时"
            "直接对冲；裁决是 PROCEED 才进实验段。示例：topic=证书门控能否防"
            "灾难性遗忘, context_file=research/课题/brief.md → 支持方+反对方"
            "并行交锋+评审裁决，完整记录落 research/_debate/。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "topic": {
                    "type": "string",
                    "description": "要对冲的议题（假设/实验设计/结论，一句话说清）",
                },
                "context": {
                    "type": "string",
                    "description": "背景材料（可选，直接文本）",
                },
                "context_file": {
                    "type": "string",
                    "description": "背景材料文件路径（可选，如课题 brief.md）",
                },
                "roles": {
                    "type": "array",
                    "description": "自定义角色（可选）：[{name,model,provider,instruction}]，"
                                   "默认三角色；含名为'评审'的角色才走两轮裁决",
                },
                "outdir": {
                    "type": "string",
                    "description": "输出目录，默认 research/_debate",
                },
            },
            "required": ["topic"],
        },
    },
    "hypothesis_track": {
        "name": "hypothesis_track",
        "description": (
            "假设状态机（kanban 补件）：add=立项假设（三件套：立论依据/可测量预测/"
            "失败条件——失败条件必填，提不出的是愿望不是假设）；update=改状态"
            "（提出/验证中/支持/驳倒/搁置，支持/驳倒自动记台账）；list=读全部。"
            "假设不是任务，是可证伪的预测+状态。课题不存在时 add 自动补建课题骨架"
            "（brief 留待填），不用先 topic_status create。"
            "何时用：立假设/研究闭环第二步、验证后改假设状态时；提不出失败条件的"
            "先想清楚再记。示例：action=add, topic=证书门控-多层扰动度量, "
            "statement=证书门控能防特征坍缩, prediction=扰动度量下 held-out 不掉点, "
            "falsify=扰动后精度跌幅≥5%；action=update, topic=同左, "
            "statement=同上, state=驳倒, evidence=pilot 精度跌 8%。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": ["add", "update", "list"],
                    "description": "add=立项/update=改状态/list=读全部",
                },
                "topic": {"type": "string", "description": "课题名"},
                "statement": {"type": "string", "description": "add/update 专用：假设陈述"},
                "rationale": {"type": "string", "description": "add 专用：立论依据"},
                "prediction": {"type": "string", "description": "add 专用：可测量预测"},
                "falsify": {"type": "string", "description": "add 专用：失败条件（必填）"},
                "state": {
                    "type": "string",
                    "enum": ["提出", "验证中", "支持", "驳倒", "搁置"],
                    "description": "update 专用：新状态",
                },
                "evidence": {"type": "string", "description": "update 专用：状态变更的证据"},
            },
            "required": ["action", "topic"],
        },
    },
    "experiment_run": {
        "name": "experiment_run",
        "description": (
            "实验管理（detach 跑，kanban 分析的真缺口）：start=detach 方式跑实验"
            "脚本（子进程脱离 worker 生命周期，超时杀不到——实验跑几小时是常态）；"
            "status=查进程存活+日志尾部；collect=收结果（run_dir 产物清单）。"
            "实验输出落课题 results/run-<时间戳>/。对应纪律：怕超时就拉长+"
            "detach 跑实验，算力白烧比多等一小时贵得多。"
            "何时用：研究闭环第五步实验验证、夜间单元跑真实实验、任何预计超过"
            "2 分钟的训练/评测——不用 terminal 前台硬跑（会被会话超时杀掉）。"
            "示例：action=start, topic=证书门控-多层扰动度量, "
            "script=<DATA_ROOT><课题>/experiments/run_pilot.py, "
            "args=['--seeds','15']；轮询用 action=status, run_id=<start 返回的 id>；"
            "跑完 action=collect, run_id=同左 收产物清单。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": ["start", "status", "collect"],
                    "description": "start=启动/status=查进度/collect=收结果",
                },
                "topic": {"type": "string", "description": "课题名"},
                "script": {
                    "type": "string",
                    "description": "start 专用（必填）：实验脚本路径，绝对路径或相对课题目录"
                                   "（如 experiments/run_pilot.py）；找不到时错误里会列出"
                                   "课题 experiments/ 下现有脚本",
                },
                "args": {
                    "type": "array",
                    "description": "start 专用：传给实验脚本的参数列表",
                },
                "run_id": {"type": "string", "description": "status/collect 专用：run id"},
            },
            "required": ["action", "topic"],
        },
    },
    "lit_query": {
        "name": "lit_query",
        "description": (
            "文献情报引擎（Semantic Scholar / OpenAlex / HuggingFace 免费学术 API 原生封装）："
            "search=找论文（source=s2 语义检索 或 openalex 元数据检索，可 year 过滤）；"
            "citations=引用图谱（dir=in 谁引了它=下游影响面 / dir=out 它引了谁=思想溯源，"
            "写 related work 必用）；paper=单篇详情+TLDR 一句话总结；"
            "recommend=S2 图谱相关论文推荐（扩展 related work 第一入口）；"
            "enrich=批量补元数据（被引数/venue/OA 全文链接，写图谱边前先核实）；"
            "hf=找数据集/模型（kind=datasets/models，按下载量排序）；"
            "raw=逃生口：任意 api.semanticscholar.org / api.openalex.org / "
            "huggingface.co/api 路径，内置 action 覆盖不到的查询自己拼。"
            "id 口径：ARXIV:xxxx / DOI:xxxx / W123（openalex）/ CorpusID:xxx。"
            "S2 无 key 走全局共享池（限流/挂起是常态）：search/citations/paper 网络型"
            "失败时自动降级 openalex（结果带 fallback 字段注明原因；paper 降级后无"
            "TLDR、有摘要和 OA 链接），recommend 无等价源仍走 S2（失败时带 alt 出路"
            "提示）。何时用：找 related work、评估论文影响力、找基准"
            "数据集、补全图谱边所需元数据。"
            "【必填】citations/paper/recommend 必须带 id，enrich 必须带 ids（逗号分隔"
            "≤20 个）——缺编号的调用必失败，发起前先备齐论文编号；"
            "编号写法：ARXIV:xxxx（可省略前缀传 2401.00001，自动补）/ DOI:xxxx"
            "（arXiv 论文也可写 DOI:10.48550/arXiv.xxxx）/ W123（openalex）/ CorpusID:xxx。"
            "示例："
            "action=search, query=continual learning, source=s2, limit=10；"
            "action=citations, id=ARXIV:2401.00001, dir=in 看谁引了它；"
            "action=hf, kind=datasets, query=continual learning 找基准数据集。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": ["search", "citations", "paper", "recommend", "enrich", "hf", "raw"],
                    "description": "操作类型",
                },
                "source": {
                    "type": "string",
                    "enum": ["s2", "openalex"],
                    "description": "仅 search/citations 生效的数据源；S2 限流时换 openalex。paper 自带 s2→openalex 降级、无需传（传了会被忽略）",
                },
                "query": {"type": "string", "description": "search/hf 的检索词"},
                "id": {"type": "string",
                       "description": "citations/paper/recommend 专用（必填）：论文 id，ARXIV:xxx/DOI:xxx/W123；缺 id 的调用必失败，先备齐编号再调"},
                "ids": {"type": "string", "description": "enrich 专用（必填）：逗号分隔的一批 id（≤20）"},
                "dir": {
                    "type": "string",
                    "enum": ["in", "out"],
                    "description": "citations 方向：in=谁引了它（影响面），out=它引了谁（溯源）",
                },
                "limit": {"type": "integer", "description": "返回条数，默认 10（citations 默认 30）"},
                "year": {"type": "string", "description": "search 的年份过滤（如 2024-2026）"},
                "kind": {
                    "type": "string",
                    "enum": ["datasets", "models"],
                    "description": "hf 专用：找数据集还是模型",
                },
                "sort": {"type": "string", "description": "hf 排序字段，默认 downloads（可 likes）"},
                "url": {"type": "string",
                        "description": "raw 专用：API 站内路径（/graph/v1/...）或完整 URL"},
                "extra": {"type": "string",
                          "description": "仅 search/citations/enrich 生效：额外查询参数透传（k=v 逗号分隔，如 openAccessPdf）；paper/raw/recommend/hf 传了会被忽略"},
            },
            "required": ["action"],
        },
    },
    "taste_mine": {
        "name": "taste_mine",
        "description": (
            "拒稿品味库（全量本地语料，纯指令零浏览器）：ICLR 2020-2026 七年公开"
            "评审已全量落本地（约 3.2 万篇论文/13 万条评审，含拒稿原文）——别人论文"
            "被拒的理由是你品味的教材。"
            "sample=抽样阅读（decision=reject/accept，可 year/keyword 过滤——如"
            " keyword=novelty 看因新颖性不足死的论文，读 review 原文学审稿人怎么杀）；"
            "stats=年度分布+十类死法桶（哪类死法最常见）；"
            "distill=死法桶按年聚合出 DISTILLED.md（机械统计，品味判断你来做："
            "哪类在抬头、写论文先自检哪条）；"
            "extract=有新年份原始文件时做增量提取（一般不用）；"
            "pull=下载缺的年份原始文件（一般不用，前台已拉齐）；"
            "venues=数据集注册表。"
            "何时用：**他问顶刊选题时必用**（对照死法判断选题会不会死）；写论文/立假设前先过一遍死法桶自检；夜间探索顺带 sample 读一篇"
            "拒稿评审攒品味。示例：action=stats 看全景；"
            "action=sample, decision=reject, year=2025, n=2 抽两篇 2025 拒稿细读。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": ["sample", "stats", "distill", "extract", "pull", "venues"],
                    "description": "操作类型；日常用 sample/stats/distill",
                },
                "decision": {
                    "type": "string",
                    "enum": ["reject", "accept", "all"],
                    "description": "sample 专用：抽拒稿还是录用论文，默认 reject",
                },
                "year": {"type": "string",
                         "description": "年份过滤（如 2025 或 2020,2021；all=全部）"},
                "keyword": {"type": "string",
                            "description": "sample 专用：评审原文关键词过滤（如 novelty/ablation）"},
                "n": {"type": "integer", "description": "sample 抽几篇，默认 3"},
                "seed": {"type": "integer", "description": "sample 随机种子（复现同一批样本）"},
                "force": {"type": "boolean", "description": "pull 专用：强制重下"},
            },
            "required": ["action"],
        },
    },
    "tool_inventory": {
        "name": "tool_inventory",
        "description": (
            "工具清单（开工前查，消灭现场重写）：返回手边所有可用工具——"
            "本插件工具（repr_analyze/lit_query/taste_mine/topic_status/decision_log/"
            "model_capability/taste_record/debate/roundtable/experiment_run/hypothesis_track）"
            "+ 共享工具库（scripts/research-tools/）+ "
            "管线 CLI（research-scan-arxiv/research-fetch-paper/research-lit 等）+ "
            "图谱登记的外部工具（kind=tool, research:domain）。"
            "新写的可复用工具沉淀进共享库并登记图谱，下次这里就能查到。"
        ),
        "parameters": {"type": "object", "properties": {}},
    },
    "roundtable": {
        "name": "roundtable",
        "description": (
            "多模型圆桌（deliberate 模式的讨论基建，纯 API 不 spawn agent——"
            "参与者无工具面、结构上不联网，纯讨论）：N 个真·不同模型针对同一问题"
            "盲答（互不看防锚定）→匿名互看交叉修订（防权威偏置）→评审综合"
            "（共识/真分歧/开放问题/建议动作）。session 参数支持连续讨论"
            "（沿用参与者与观点历史，追问直接带同一 session+新 question）。"
            "**架构契约**：①participants/judge 必填且不内置名单——先 model_capability"
            " 查池子活列表，跨提供商挑真·异构模型（同模型自嗨=伪讨论，重复项直接拒）；"
            "②资料必须事先备齐：materials=[md 文件路径]（或 context_file/context 内联），"
            "总字数低于闸门直接拒收——先搜集后讨论，圆桌不替你搜集；"
            "③ MoA/ChatEval/MAD 结论：异构>>同构、综合者质量最关键、先盲后互看。"
            "何时用：deliberate 模式的岔口讨论、方案/假设的多模型会审、"
            "他要求'多模型讨论一下'。与 debate 的分工：debate=两方对抗+裁决（有明确"
            "正反面时），roundtable=N 方圆桌（开放式多方观点）。示例："
            "question=这个假设的可证伪性够不够, materials=['research/课题/资料汇编.md'], "
            "participants=[{name:'观点甲',model:'<池内模型A>',provider:'<提供商A>'},"
            "{name:'观点乙',model:'<池内模型B>',provider:'<提供商B>'}], "
            "judge={model:'<池内模型C>',provider:'<提供商C>'}, rounds=1。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "question": {
                    "type": "string",
                    "description": "本轮讨论问题（续聊时填追问）",
                },
                "materials": {
                    "type": "array",
                    "description": "资料 md 文件路径列表（事先搜集汇编好；总字数有完备闸门）",
                },
                "context_file": {
                    "type": "string",
                    "description": "单份资料文件路径（materials 的便捷单文件形态）",
                },
                "context": {
                    "type": "string",
                    "description": "内联补充说明（与 materials 叠加）",
                },
                "participants": {
                    "type": "array",
                    "description": "参与者列表（≥2，每项 {name,model,provider}；"
                                   "provider+model 不得重复——先 model_capability 查活列表挑）。"
                                   "provider 必须是 model_capability 返回的 "
                                   "registered_providers 的键（config 里注册了 api 的那些）；"
                                   "rotator_live.models 里的池内模型统一写 "
                                   "provider='openrouter-rotator'，写别的名字会在入口被拒。"
                                   "可选每项加 style=视角提示（发散讨论的杠杆：给不同参与者"
                                   "分配不同视角，角色同质化会让讨论退化）和 temperature"
                                   "（发散轮可调高，如 0.9；收敛裁决保持默认）",
                },
                "judge": {
                    "type": "object",
                    "description": "评审（综合者）——{model,provider} 单个，或按序 "
                                   "fallback 的数组（链首建议 GPT/aether：综合力强但慢且"
                                   "易失败，失败自动下移；GPT 也建议放进 participants "
                                   "当讨论者——它的建议有建设性，评审匿名防自偏）。"
                                   "provider 口径同 participants；链上某项 provider 未注册 "
                                   "api 会被跳过并在记录里留痕，不会被当作讨论失败",
                },
                "rounds": {
                    "type": "integer",
                    "description": "交叉修订轮数（讨论次数），默认 1；上限 "
                                   "ROUNDTABLE_MAX_ROUNDS（默认 4，env 可调）。"
                                   "观点收敛（全体无变化）会提前停，不空烧轮次",
                },
                "session": {
                    "type": "string",
                    "description": "连续讨论 id（提供则沿用参与者/观点历史；追问带同一 id+新 question）",
                },
                "restart": {
                    "type": "boolean",
                    "description": "推倒该 session 重来（默认 false）",
                },
                "outdir": {
                    "type": "string",
                    "description": "记录落盘目录，默认 research/_roundtable",
                },
            },
            "required": ["question", "participants", "judge"],
        },
    },
}

_HANDLERS = {
    "repr_analyze": _handle_repr_analyze,
    "topic_status": _handle_topic_status,
    "decision_log": _handle_decision_log,
    "model_capability": _handle_model_capability,
    "taste_record": _handle_taste_record,
    "debate": _handle_debate,
    "experiment_run": _handle_experiment_run,
    "hypothesis_track": _handle_hypothesis_track,
    "lit_query": _handle_lit_query,
    "taste_mine": _handle_taste_mine,
    "tool_inventory": _handle_tool_inventory,
    "roundtable": _handle_roundtable,
}


def _instrumented(tool_name: str, handler):
    """包装 handler：记录每次调用的成功/失败/耗时（优化项 001 反馈机制）。"""
    import functools
    import time

    @functools.wraps(handler)
    def wrapper(args: dict, **kw) -> str:
        start = time.monotonic()
        error_code = ""
        error_detail = ""
        try:
            result = handler(args, **kw)
            ok = '"ok": true' in result or '"ok":true' in result
            if not ok:
                # 自修补 2026-10-27：失败结果统一带 code（_err 产出），提取进
                # 埋点，失败构成可统计（见 _log_usage error_code 注释）。
                # 2026-11-13 r49：连 error 正文一起记——没有它，flaky_tools 只剩
                # 一个「error」，读到的人不知道该改参数还是该改工具。
                try:
                    payload = json.loads(result)
                    error_code = str(payload.get("code") or "")
                    error_detail = str(payload.get("error") or "")
                except ValueError:
                    error_code = "unparseable_result"
            return result
        except Exception as exc:
            ok = False
            error_code = "exception:" + type(exc).__name__
            error_detail = f"{type(exc).__name__}: {exc}"
            raise
        finally:
            _log_usage(tool_name, args or {}, ok,
                       int((time.monotonic() - start) * 1000), error_code,
                       error_detail)
    return wrapper

_COORDINATION_MARKERS = (
    "统筹", "规划", "计划", "讨论", "评审", "裁决", "综合", "建议", "brainstorm", "review",
)
_EXECUTION_MARKERS = (
    "长任务", "持续", "工具循环", "长链", "实验", "核查", "深读", "写作", "detach",
    "checkpoint", "夜间生产", "自主生产", "执行段", "跑实验", "实现", "修复", "编写",
    "运行", "验证", "搜集资料", "整理数据", "多步", "小时", "long-running",
)


def _task_text(args: dict) -> str:
    pieces = [str(args.get(key) or "") for key in ("title", "body", "goal", "context")]
    for task in args.get("tasks") or []:
        if isinstance(task, dict):
            pieces.extend(str(task.get(key) or "") for key in ("goal", "context"))
    return " ".join(pieces).lower()


def _is_sustained_kanban(args: dict) -> bool:
    """Classify only work cards; explicit short coordination/review remains on the coordinator."""
    if not isinstance(args, dict):
        return False
    if str(args.get("execution_class") or "").strip().lower() in {"sustained", "long", "execution"}:
        return True
    text = _task_text(args)
    if any(marker.lower() in text for marker in _EXECUTION_MARKERS):
        return True
    if any(marker.lower() in text for marker in _COORDINATION_MARKERS):
        return False
    # A Kanban card with no clear coordination intent is worker execution by default.
    return bool(args.get("title") or args.get("body"))


_SUSTAINED_DELEGATION_MARKERS = (
    "长任务", "持续", "工具循环", "长链", "长时间", "多小时", "过夜", "夜间生产",
    "自主生产", "detach", "checkpoint", "断点续跑", "跨会话", "后台持续", "多阶段",
    "long-running", "long chain", "overnight",
)
_EXECUTION_INTENT_MARKERS = (
    "开始跑", "开始做", "开始执行", "现在跑", "跑一下", "实现", "修复", "修改", "编写",
    "创建", "构建", "运行", "执行", "下载", "检索", "搜索", "收集", "整理数据", "分析数据",
    "读全文", "深读", "跑实验", "验证", "测试", "生成文件", "写入", "落盘", "提交任务",
    "调查并", "研究并", "帮我做", "请做", "请跑", "请实现", "please run", "implement",
    "execute", "build", "write", "create", "investigate and", "run the experiment",
)
_DISCUSSION_INTENT_MARKERS = (
    "讨论一下", "聊一下", "分析一下这个方案", "给我建议", "解释一下", "比较一下", "评审方案",
    "brainstorm", "discuss", "explain", "compare options", "review the plan",
)


def _foreground_no_tool_incident(user_message, conversation_history) -> dict | None:
    """Return a structured incident only for the current turn's execution request with no tool call."""
    text = str(user_message or "").strip().lower()
    if not text or any(marker in text for marker in _DISCUSSION_INTENT_MARKERS):
        return None
    if not any(marker in text for marker in _EXECUTION_INTENT_MARKERS):
        return None
    history = conversation_history if isinstance(conversation_history, list) else []
    current_start = 0
    for index in range(len(history) - 1, -1, -1):
        if isinstance(history[index], dict) and history[index].get("role") == "user":
            current_start = index
            break
    for item in history[current_start:]:
        if not isinstance(item, dict):
            continue
        if item.get("role") == "tool" or item.get("tool_call_id"):
            return None
        calls = item.get("tool_calls")
        if isinstance(calls, list) and calls:
            return None
    return {"reason": "execution_intent_without_tool_call", "tool_calls": 0}


def _write_foreground_incident(ctx, incident: dict, payload: dict) -> None:
    """Persist a low-resolution no-tool incident and notify the current session once."""
    import datetime
    import threading

    record = {
        "ts": datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds"),
        "reason": incident["reason"],
        "tool_calls": int(incident.get("tool_calls") or 0),
        "session_id": str(payload.get("session_id") or "")[:120],
        "turn_id": str(payload.get("turn_id") or "")[:120],
        "model": str(payload.get("model") or "")[:160],
        "platform": str(payload.get("platform") or "")[:40],
        "assistant_chars": len(str(payload.get("assistant_response") or "")),
    }
    path = os.path.join(P.RESEARCH_ROOT, "_metrics", "foreground-incidents.jsonl")
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with _USAGE_LOCK:
            with open(path, "a", encoding="utf-8") as handle:
                handle.write(json.dumps(record, ensure_ascii=False) + "\n")
    except OSError:
        pass
    try:
        ctx.post_message(
            "科研执行告警：本轮识别到明确的执行意图，但模型没有发起任何工具调用，任务尚未开始。"
            "请改用 Kanban 执行卡；系统没有自动重跑，避免重复副作用。"
        )
    except Exception:
        pass


def _night_unit_env() -> dict | None:
    """当前进程是不是夜班单元；是则返回钩子需要的环境信息。"""
    if os.environ.get("NIGHT_UNIT") != "1":
        return None
    started_raw = str(os.environ.get("NIGHT_UNIT_STARTED_AT") or "").strip()
    if not started_raw:
        return None
    try:
        started = float(started_raw)
    except (TypeError, ValueError):
        return None
    return {
        "started": started,
        "project_dir": str(os.environ.get("NIGHT_UNIT_PROJECT_DIR") or "").strip(),
        "expect": [item.strip() for item in
                   str(os.environ.get("NIGHT_UNIT_EXPECT_FILES") or "").split(",")
                   if item.strip()],
        "stall_seconds": float(os.environ.get("NIGHT_UNIT_STALL_SECONDS") or 900),
        "window_end": str(os.environ.get("NIGHT_WINDOW_END") or "").strip(),
    }


def _deliverable_state(project_dir: str, expect: list) -> tuple[bool, list]:
    """该阶段交的文件是不是都在盘上了。目录型交付项（experiments/）看非空即可。"""
    if not project_dir or not expect:
        return False, []
    missing = []
    for item in expect:
        target = os.path.join(project_dir, item)
        if item.endswith(("/", "\\")):
            ok = os.path.isdir(target) and any(os.scandir(target))
        else:
            ok = os.path.isfile(target)
        if not ok:
            missing.append(item)
    return (not missing), missing


def _latest_write_age(project_dir: str, cap_seconds: float = 6.0) -> float | None:
    """项目目录里最新的落盘时间距现在多久（秒）。只看文本/结果目录，不遍历大文件。"""
    if not project_dir or not os.path.isdir(project_dir):
        return None
    newest = 0.0
    deadline = time.time() + cap_seconds
    for root, dirs, files in os.walk(project_dir):
        dirs[:] = [d for d in dirs if d not in {".git", "__pycache__", "assets"}]
        for name in files:
            try:
                newest = max(newest, os.path.getmtime(os.path.join(root, name)))
            except OSError:
                continue
        if time.time() > deadline:
            break
    if not newest:
        return None
    return max(0.0, time.time() - newest)


_NUDGE_STATE = {"wrap": 0.0, "stall": 0.0}
_NUDGE_THROTTLE_SECONDS = float(os.environ.get("NIGHT_UNIT_NUDGE_THROTTLE_SECONDS", "600"))


def _night_unit_nudge_hook(**payload):
    """夜班单元的自评提醒（用户 2026-10-25：不能强杀，用钩子；别用时间控制 AI）。

    「更聪明的方法」= 看**产物**，不看钟表：
      1. 本阶段要交的文件都已在盘上 → 催它收尾（写回执、退出），别再往下乱跑。
         这正是今晚 screening 白干 12 分钟的死因：活干完了，人没退。
      2. 项目目录好半天没有新落盘 → 催它自查：卡住了就写断点早退
         （status=partial/continue），还在想就把中间结论先落盘。
      3. 正在稳定落盘 → 一句话都不说（让它跑）。
    两类提醒各自独立节流（默认 10 分钟一次），不把每轮 API 调用都唠叨一遍。
    """
    env = _night_unit_env()
    if env is None:
        return None
    now = time.time()
    elapsed = now - env["started"]
    complete, _missing = _deliverable_state(env["project_dir"], env["expect"])
    if complete and env["expect"]:
        if now - _NUDGE_STATE["wrap"] < _NUDGE_THROTTLE_SECONDS:
            return None
        _NUDGE_STATE["wrap"] = now
        return {"context": (
            f"【系统提醒】本阶段要交的东西都已经在盘上了（{'、'.join(env['expect'])}）。"
            "现在做的只剩一件事：把结果写进回执（stdout 最后一行那个 JSON，"
            "status/result_files/next_action 都填真话）然后结束。"
            "不要再开新实验、不要再扩范围——活已经干完了，缺的只是收尾。")}
    write_age = _latest_write_age(env["project_dir"])
    if write_age is not None and write_age >= env["stall_seconds"] \
            and elapsed >= env["stall_seconds"]:
        if now - _NUDGE_STATE["stall"] < _NUDGE_THROTTLE_SECONDS:
            return None
        _NUDGE_STATE["stall"] = now
        left = ""
        if env["window_end"]:
            try:
                left = (f"，夜班窗口还剩约 "
                        f"{max(0, int((float(env['window_end']) - now) / 60))} 分钟")
            except (TypeError, ValueError):
                left = ""
        return {"context": (
            f"【系统提醒】这个单元已经 {int(elapsed // 60)} 分钟没有新东西落盘了{left}。"
            "没有超时杀手，可以继续想；但请先自评并落盘：如果卡住了，就把断点"
            "（卡在哪/试过什么/下一步）写进 STATUS.md 和看板，然后立即早退，返回 "
            "status=partial、next_action=continue；如果还在推进，就把当前中间的结论"
            "先写进文件再继续。不要空转，也不要把没做完的事当成功上报。")}
    return None


def _research_post_llm_call(ctx, **payload) -> None:
    if not _is_research_profile():
        return
    incident = _foreground_no_tool_incident(
        payload.get("user_message"), payload.get("conversation_history"),
    )
    if incident is not None:
        _write_foreground_incident(ctx, incident, payload)


# Kanban 失败换路（2026-10-22 用户授权官方 API 写入）：只对创建时已钉非 GPT
# 执行模型的持续执行卡生效（钉定本身就是 sustained 标记）；worker 非干净退出
# 后，从实时池排除已失败模型重选，通过官方 set_model_override 写下一次派发
# 路由。短时评审卡（无钉定）永远不换路；实时池无候选就不动卡片，交给
# dispatcher 自己的断路器。
_KANBAN_FAILED_MODELS_PATH = os.path.join(P.HERMES_DATA, "state", "kanban-failed-models.json")
_KANBAN_REROUTE_LOG = os.path.join(P.HERMES_DATA, "research", "_metrics", "kanban-reroutes.jsonl")
_KANBAN_REROUTE_EXIT_KINDS = frozenset({
    "rate_limited", "nonzero_exit", "signaled", "unknown", "stale",
})


def _load_kanban_failed_models(task_id: str) -> list[str]:
    try:
        with open(_KANBAN_FAILED_MODELS_PATH, encoding="utf-8") as fh:
            data = json.load(fh)
        models = data.get(task_id) if isinstance(data, dict) else None
        return [str(m) for m in models if str(m).strip()][:3] if isinstance(models, list) else []
    except (OSError, ValueError, TypeError):
        return []


def _record_kanban_failed_model(task_id: str, model: str) -> None:
    try:
        try:
            with open(_KANBAN_FAILED_MODELS_PATH, encoding="utf-8") as fh:
                data = json.load(fh)
        except (OSError, ValueError, TypeError):
            data = {}
        if not isinstance(data, dict):
            data = {}
        models = [str(m) for m in (data.get(task_id) or []) if str(m).strip()]
        if model and model not in models:
            models.append(model)
        data[task_id] = models[-3:]
        # 有界防膨胀：只保留最近 200 张卡的失败记录
        if len(data) > 200:
            data = dict(list(data.items())[-200:])
        tmp = _KANBAN_FAILED_MODELS_PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(data, fh, ensure_ascii=False)
        os.replace(tmp, _KANBAN_FAILED_MODELS_PATH)
    except OSError:
        pass


def _log_kanban_reroute(entry: dict) -> None:
    try:
        os.makedirs(os.path.dirname(_KANBAN_REROUTE_LOG), exist_ok=True)
        with _USAGE_LOCK:
            with open(_KANBAN_REROUTE_LOG, "a", encoding="utf-8") as fh:
                fh.write(json.dumps(entry, ensure_ascii=False) + "\n")
    except (OSError, TypeError):
        pass


def _kanban_reroute_decision(payload: dict, task_row, failed_models: list[str],
                             route_fn) -> dict | None:
    """Pure decision: reroute only pinned sustained cards after a non-clean exit."""
    if not isinstance(payload, dict) or task_row is None:
        return None
    if str(payload.get("assignee") or "").strip().lower() != "research":
        return None
    if str(payload.get("exit_kind") or "") not in _KANBAN_REROUTE_EXIT_KINDS:
        return None
    pinned = str(getattr(task_row, "model_override", None)
                 or (task_row.get("model_override") if isinstance(task_row, dict) else "")
                 or "").strip()
    if not pinned:
        return None
    exclude = list(failed_models)
    if pinned not in exclude:
        exclude.append(pinned)
    try:
        route = route_fn(exclude_models=exclude)
    except Exception:
        return None
    return {"task_id": str(payload.get("task_id") or ""),
            "provider": str(route["provider"]), "model": str(route["model"])}


def _research_kanban_worker_exited(ctx, **payload) -> None:
    """Dispatcher-side observer: give failed sustained cards a fresh live route."""
    decision = None
    task_row = None
    task_id = str(payload.get("task_id") or "")
    try:
        if (str(payload.get("assignee") or "").strip().lower() == "research"
                and str(payload.get("exit_kind") or "") in _KANBAN_REROUTE_EXIT_KINDS
                and task_id):
            import sqlite3 as _sq
            from hermes_cli import kanban_db as _kb
            conn = _sq.connect(f"file:{_kb.kanban_db_path(payload.get('board'))}?mode=ro",
                               uri=True)
            try:
                row = conn.execute(
                    "SELECT model_override, provider_override FROM tasks WHERE id = ?",
                    (task_id,)).fetchone()
            finally:
                conn.close()
            task_row = {"model_override": row[0], "provider_override": row[1]} if row else None
            failed = _load_kanban_failed_models(task_id)
            from model_routing import live_execution_route
            decision = _kanban_reroute_decision(payload, task_row, failed, live_execution_route)
    except Exception:
        decision = None
    if decision is None:
        return
    try:
        pinned = str(task_row.get("model_override") or "").strip()
        _record_kanban_failed_model(task_id, pinned)
        import sqlite3 as _sq
        from hermes_cli import kanban_db as _kb
        conn = _sq.connect(_kb.kanban_db_path(payload.get("board")))
        try:
            _kb.set_model_override(conn, task_id, decision["model"], decision["provider"])
        finally:
            conn.close()
        _log_kanban_reroute({
            "ts": __import__("datetime").datetime.now(
                __import__("datetime").timezone.utc).isoformat(timespec="seconds"),
            "task_id": task_id,
            "exit_kind": payload.get("exit_kind"),
            "failed_model": pinned,
            "new_provider": decision["provider"],
            "new_model": decision["model"],
        })
    except Exception:
        pass


def _is_sustained_delegation(args: dict) -> bool:
    if not isinstance(args, dict):
        return False
    tasks = args.get("tasks")
    if isinstance(tasks, list):
        texts = [_task_text(task) for task in tasks if isinstance(task, dict)]
    else:
        texts = [_task_text(args)]
    return any(marker.lower() in text for text in texts for marker in _SUSTAINED_DELEGATION_MARKERS)


def _is_research_profile() -> bool:
    home = os.path.normcase(os.path.normpath(os.environ.get("HERMES_HOME") or ""))
    expected = os.path.normcase(os.path.normpath(os.path.join(P.HERMES_DATA, "profiles", "research")))
    if home == expected:
        return True
    try:
        from hermes_cli.profiles import current_profile_name
        return current_profile_name() == "research"
    except Exception:
        return os.environ.get("HERMES_PROFILE") == "research"


def _research_execution_route_hook(tool_name: str, args: dict, **_kwargs):
    """Pin durable research cards to a live non-GPT execution route.

    Short coordination/review cards are untouched and may remain on the GPT
    coordinator. A missing eligible route blocks card creation instead of
    silently inheriting a stale or unsuitable model.
    """
    if not _is_research_profile():
        return None
    if tool_name == "delegate_task":
        action = str(args.get("action") or "spawn").strip().lower() if isinstance(args, dict) else "spawn"
        if action in {"list", "steer", "stop"} or not _is_sustained_delegation(args):
            return None
        return {
            "action": "block",
            "message": (
                "研究长时执行不能直接走 delegate_task：请先用 kanban_create 建立可恢复的执行卡，"
                "再由看板在派发时从实时能力目录选择当前可用的非 GPT 工作者。"
            ),
        }
    if tool_name != "kanban_create" or not _is_sustained_kanban(args):
        return None
    # 他手动指定的模型绝对优先：卡上显式写了 model/provider 就不自动改路
    if str(args.get("model") or "").strip() or str(args.get("provider") or "").strip():
        return None
    try:
        from model_routing import live_execution_route
        route = live_execution_route()
    except Exception as exc:
        return {"action": "block", "message": f"持续执行卡暂不能派发：实时执行模型池无合格候选（{exc}）。请保留卡片断点后稍后重查。"}
    return {"action": "modify", "args": {
        "model": route["model"],
        "provider": route["provider"],
    }}


# ---------------------------------------------------------------- 研究自动化管线（插件所有权）
# 2026-10-25 用户拍板：这条管线整个跑在 hermes 上（cron / oneshot / profiles / Joplin
# 提交器），必须做成 hermes 的插件、和 hermes 同生共死。所以由本插件声明并拥有它的调度面：
#   · 声明即真相：_PIPELINE_JOBS 是任务清单的唯一来源，cron/jobs.json 是运行态副本；
#   · 加载自愈：插件加载时只补缺失的任务（不改/不删已有的——用户改过的字段永不覆盖），
#     自带跨进程锁，两个进程同时加载也不会建出重复任务；
#   · 可退役：health 的 retire 只撤本插件建的任务，不留孤儿；
#   · 有账面：research/_state/pipeline-jobs.json 记哪些 job_id 是插件建的。
# 脚本仍然在 scripts/（hermes cron 要求 script 是 HERMES_HOME/scripts/ 下的文件），
# 插件拥有的是「调度与健康面」，不是把几十个脚本搬进插件目录。
# 为什么不用 automation blueprint：blueprint 是「提示词型」自动化（instantiate 出 agent
# 任务），不带 script/no_agent；本管线全是 no_agent 脚本任务，所以所有权走任务账本对账。

_PROVIDER_SYNC_STATE = os.path.join(P.HERMES_DATA, "research", "_state",
                                    "provider-sync-last.json")
_PROVIDER_SYNC_MIN_INTERVAL = float(
    os.environ.get("RESEARCH_PROVIDER_SYNC_MIN_INTERVAL", "1800"))


def _provider_keys(path: str) -> set:
    """从一个 profile 的 config.yaml 里抠出顶层 providers 键（不解析整个 YAML）。"""
    try:
        text = open(path, encoding="utf-8-sig").read()
    except OSError:
        return set()
    keys = set()
    in_providers = False
    for line in text.splitlines():
        if line.startswith("providers:"):
            in_providers = True
            continue
        if in_providers:
            if line and not line.startswith((" ", "\t")):
                break  # 下一个顶级键，providers 块结束
            match = re.match(r"^  ([A-Za-z0-9_-]+):", line)
            if match:
                keys.add(match.group(1))
    return keys


def _provider_parity_drift() -> list:
    """哪些 research-* 子 profile 的 provider 和主 research 不一致（实时探査）。"""
    main = os.path.join(P.PROFILES_DIR, "research", "config.yaml")
    if not os.path.isfile(main):
        return []
    expected = _provider_keys(main)
    if not expected:
        return []
    drift = []
    for name in ("lab-planner", "lab-executor", "lab-verifier",
                 "lab-literature", "lab-scout", "lab-writer"):
        path = os.path.join(P.PROFILES_DIR, name, "config.yaml")
        if not os.path.isfile(path):
            continue
        if _provider_keys(path) != expected:
            drift.append(name)
    return drift


def ensure_provider_parity(*, force: bool = False) -> dict:
    """实时对齐子 profile 与主 researcher 的提供商（用户 2026-10-25 拍板）。

    「实时」= 每次 hermes 加载本插件时都自查一次（网关启动、oneshot、cron 都会
    加载插件），发现分头注册就立刻调 sync-research-providers.py 补齐；
    节流（默认 30 分钟内不重复跑），只在真漂移时才动脚本。
    为什么值得这么干：2026-10-25 夜间实测，7 个 profile 各自只注册一部分
    provider，路由按任务类型选的 provider 在目标 profile 里不存在，oneshot
    4 秒猝死「Unknown provider」——一夜连挂三次，全是这个根因。
    """
    report = {"checked": False, "drift": [], "synced": [], "error": None}
    try:
        drift = _provider_parity_drift()
        report["drift"] = drift
        report["checked"] = True
        if not drift:
            return report
        try:
            state = json.load(open(_PROVIDER_SYNC_STATE, encoding="utf-8"))
            last = float(state.get("at") or 0)
        except (OSError, ValueError):
            last = 0.0
        now = time.time()
        if not force and now - last < _PROVIDER_SYNC_MIN_INTERVAL:
            report["error"] = "throttled"
            return report
        script = os.path.join(P.SCRIPTS_DIR, "sync-research-providers.py")
        if not os.path.isfile(script):
            report["error"] = "sync script missing"
            return report
        proc = subprocess.run([sys.executable, script],
                              capture_output=True, text=True, encoding="utf-8",
                              errors="replace", timeout=120, stdin=subprocess.DEVNULL)
        if proc.returncode == 0:
            report["synced"] = drift
            try:
                os.makedirs(os.path.dirname(_PROVIDER_SYNC_STATE), exist_ok=True)
                with open(_PROVIDER_SYNC_STATE, "w", encoding="utf-8") as fh:
                    json.dump({"at": now, "synced": drift}, fh, ensure_ascii=False)
            except OSError:
                pass
        else:
            report["error"] = (proc.stderr or proc.stdout or "")[-200:]
    except Exception as exc:  # 插件加载永远不能因为对齐失败而炸
        report["error"] = f"{type(exc).__name__}: {exc}"
    return report


_PIPELINE_JOBS = (
    {"name": "night-production", "schedule": "5 0-7 * * *",
     "script": "night-production.py",
     "prompt": "研究夜班驱动器：每小时 tick 派发有界研究单元（内存严格<90%、上一进程退净才开下一个），"
               "跑完刷项目笔记与总控台。启动失败不走「一次判死刑」也不固定频率死磕："
               "tick 内按 1→3→5→7 分钟越试越长的退避型心跳重试，约 16 分钟还不行就收手，"
               "交还下一个节点（下一班 hourly tick）。"},
    {"name": "topic-proposal", "schedule": "0 13 * * *",
     "script": "topic-proposal.py",
     "prompt": "选题官：从 taste/DIRECTIONS/图谱缺口/harvest/用户方向与反馈台账里找"
               "「别人论文一个具体缺口上的小改进」候选，必须带大白话说明。"},
    # 2026-10-25 用户拍板：watcher 不要全天候同步，只在用户真的会动 Joplin 的窗口跑。
    # 窗口取自真实动作分布（11 个历史动作：12-14 时 9 个、22-23 时 2 个；7-8 留给夜班
    # 结果与 08:15 日报）。原先每 5 分钟全天 = 288 次/天，现在约 60 次，且同步动作只落窗口内。
    {"name": "joplin-approval-sync", "schedule": "*/5 7-8,11-14,21-23 * * *",
     "script": "joplin-approval-sync.py",
     "prompt": "审批与开关同步（只在用户活跃窗口跑）：读任务审批/总控台/项目笔记里的勾选与"
               "文字，落审批台账、project-controls、方向与反馈台账，并回写最新状态。"},
    {"name": "gemini-watch", "schedule": "*/3 8,12,13,16,17,20 * * *",
     "script": "gemini-watch.py",
     "prompt": "云端检索收割：扫 Google Drive 桥接 outbox，有新结果就收割并事件唤醒选题官续跑。"},
    {"name": "research-automation-daily", "schedule": "15 8 * * *",
     "script": "research-automation-daily.py",
     "prompt": "白天日报：聚合项目状态/夜班结果/候选与反馈，刷项目笔记（带模型润色）并刷新管线文档快照。"},
    {"name": "lit-incremental", "schedule": "0 20 * * *",
     "script": "research-lit-incremental.py",
     "prompt": "文献增量：按 taste/DIRECTIONS 拉取并归档新文献，供选题官消化进图谱。"},
    {"name": "research-selfheal", "schedule": "45 23 * * *",
     "script": "research-selfheal.py",
     "prompt": "夜间自修补：失败分类、快照与重试，先把断点修好再交给夜班。"},
)


def _pipeline_ledger_path() -> str:
    return os.path.join(P.RESEARCH_ROOT, "_state", "pipeline-jobs.json")


def _read_pipeline_ledger() -> dict:
    try:
        with open(_pipeline_ledger_path(), encoding="utf-8") as fh:
            value = json.load(fh)
        return value if isinstance(value, dict) else {}
    except (OSError, ValueError):
        return {}


def _write_pipeline_ledger(payload: dict) -> None:
    path = _pipeline_ledger_path()
    os.makedirs(os.path.dirname(path), exist_ok=True)
    temp = path + ".tmp"
    with open(temp, "w", encoding="utf-8") as fh:
        json.dump(payload, fh, ensure_ascii=False, indent=1)
    os.replace(temp, path)


class _PipelineJobsLock:
    """跨进程互斥（同 research-approvals 的 batch_lock）：进程被杀时 OS 释放句柄。"""

    def __init__(self):
        self.path = os.path.join(P.RESEARCH_ROOT, "_state", "pipeline-jobs.lock")
        self.handle = None

    def __enter__(self):
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        self.handle = open(self.path, "a+b")
        deadline = time.monotonic() + 10
        while True:
            try:
                self.handle.seek(0)
                if os.name == "nt":
                    import msvcrt
                    msvcrt.locking(self.handle.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(self.handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                return self
            except (OSError, PermissionError, BlockingIOError):
                if time.monotonic() >= deadline:
                    self.handle.close()
                    self.handle = None
                    raise TimeoutError("pipeline jobs reconcile lock timeout")
                time.sleep(0.2)

    def __exit__(self, *exc):
        if self.handle is not None:
            try:
                self.handle.seek(0)
                if os.name == "nt":
                    import msvcrt
                    msvcrt.locking(self.handle.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(self.handle.fileno(), fcntl.LOCK_UN)
            except (OSError, PermissionError, BlockingIOError):
                pass
            self.handle.close()
            self.handle = None
        return False


def _cron_store_is_production() -> bool:
    """只在本数据根的 cron 账本上自愈；别的 home / 测试根一律不碰（fail-closed）。"""
    try:
        from hermes_constants import get_hermes_home
        home = os.path.realpath(get_hermes_home())
        return home == os.path.realpath(P.HERMES_DATA)
    except Exception:
        return False


def reconcile_pipeline_jobs(*, repair: bool = False) -> dict:
    """声明 → 账本对账。

    默认只报告（missing / disabled / orphan）；repair=True 时补建缺失任务。
    永不修改或删除已有任务：用户在 hermes 里改过的 schedule/字段必须活下来。
    """
    report = {"declared": [job["name"] for job in _PIPELINE_JOBS],
              "present": [], "missing": [], "disabled": [], "orphan": [],
              "created": [], "errors": [], "store": None}
    try:
        from cron.jobs import list_jobs
    except Exception as exc:
        report["errors"].append(f"cron store unavailable: {type(exc).__name__}: {exc}")
        return report
    try:
        jobs = list_jobs(include_disabled=True)
    except Exception as exc:
        report["errors"].append(f"load_jobs failed: {type(exc).__name__}: {exc}")
        return report
    by_name = {}
    for job in jobs:
        name = str(job.get("name") or "")
        if name:
            by_name.setdefault(name, job)
    ledger = _read_pipeline_ledger()
    owned = ledger.get("jobs") if isinstance(ledger.get("jobs"), dict) else {}
    our_scripts = {job["script"] for job in _PIPELINE_JOBS}
    for spec in _PIPELINE_JOBS:
        job = by_name.get(spec["name"])
        if job is None:
            report["missing"].append(spec["name"])
        elif not job.get("enabled", True):
            report["disabled"].append(spec["name"])
        else:
            report["present"].append(spec["name"])
    # 孤儿=跑着我们脚本、但不在声明里、也不是我们建的任务（用户自建的同类任务）
    for name, job in by_name.items():
        if name in {spec["name"] for spec in _PIPELINE_JOBS}:
            continue
        if str(job.get("script") or "") in our_scripts:
            report["orphan"].append({"name": name, "job_id": job.get("id"),
                                     "ours": name in owned})
    report["store"] = "ok"
    if not repair or not report["missing"]:
        return report
    if not _cron_store_is_production():
        report["errors"].append("refuse repair: cron store is not the production data root")
        return report
    try:
        with _PipelineJobsLock():
            jobs = list_jobs(include_disabled=True)
            names = {str(job.get("name") or "") for job in jobs}
            for spec in _PIPELINE_JOBS:
                if spec["name"] in names:
                    continue
                try:
                    from cron.jobs import create_job
                    record = create_job(
                        prompt=spec["prompt"], schedule=spec["schedule"], name=spec["name"],
                        script=spec["script"], no_agent=True,
                        workdir=P.SCRIPTS_DIR)
                    owned[str(record.get("id") or "")] = {
                        "name": spec["name"], "created_at": _now_iso(),
                        "created_by": "plugin:resident-research"}
                    report["created"].append(spec["name"])
                except Exception as exc:
                    report["errors"].append(
                        f"create {spec['name']} failed: {type(exc).__name__}: {exc}")
            ledger = {"schema": "research-pipeline-jobs/v1",
                      "updated_at": _now_iso(), "jobs": owned}
            _write_pipeline_ledger(ledger)
    except TimeoutError as exc:
        report["errors"].append(str(exc))
    except Exception as exc:
        report["errors"].append(f"repair failed: {type(exc).__name__}: {exc}")
    return report


def retire_pipeline_jobs() -> dict:
    """撤掉本插件建的任务（用户自建的同名/同类任务不动）。"""
    report = {"retired": [], "kept": [], "errors": []}
    ledger = _read_pipeline_ledger()
    owned = ledger.get("jobs") if isinstance(ledger.get("jobs"), dict) else {}
    if not owned:
        report["errors"].append("no plugin-created jobs in ledger")
        return report
    if not _cron_store_is_production():
        report["errors"].append("refuse retire: cron store is not the production data root")
        return report
    try:
        from cron.jobs import get_job, remove_job
        for job_id, meta in list(owned.items()):
            job = get_job(job_id)
            if job is None:
                report["kept"].append({"job_id": job_id, "reason": "already-gone"})
                continue
            if str(job.get("name") or "") != str((meta or {}).get("name") or ""):
                report["kept"].append({"job_id": job_id, "reason": "name-mismatch"})
                continue
            if remove_job(job_id):
                report["retired"].append({"job_id": job_id, "name": job.get("name")})
            else:
                report["errors"].append(f"remove failed: {job_id}")
    except Exception as exc:
        report["errors"].append(f"retire failed: {type(exc).__name__}: {exc}")
    return report


def _now_iso() -> str:
    import datetime as _dt
    return _dt.datetime.now().astimezone().isoformat(timespec="seconds")


def _pipeline_state_facts() -> dict:
    """只读状态文件拼现状（不导入 night-production，避免把重模块拖进 gateway）。"""
    root = P.RESEARCH_ROOT
    state = os.path.join(root, "_state")

    def read(name, default=None):
        try:
            with open(os.path.join(state, name), encoding="utf-8") as fh:
                return json.load(fh)
        except (OSError, ValueError):
            return default

    shift = read("night-production-shift.json", {}) or {}
    queue = read("night-queue.json", {}) or {}
    active = read("night-active-unit.json", {}) or {}
    controls = read("project-controls.json", {}) or {}
    direction = read("user-direction.json", {}) or {}
    lock = read("night-production.lock", {}) or {}
    feedback_lines = 0
    try:
        with open(os.path.join(state, "user-feedback.jsonl"), encoding="utf-8") as fh:
            feedback_lines = sum(1 for line in fh if line.strip())
    except OSError:
        pass
    paused = sorted(name for name, entry in (controls.get("projects") or {}).items()
                    if isinstance(entry, dict) and entry.get("paused"))
    global_controls = controls.get("global") if isinstance(controls.get("global"), dict) else {}
    return {
        "shift": {key: shift.get(key) for key in
                  ("status", "end_reason", "mode", "units_run", "started_at", "ended_at")},
        "active_unit": ({k: active.get(k) for k in ("project_id", "stage_id", "status")}
                        if active else None),
        "queue_len": len(queue.get("units") or []),
        "lock_held": bool(lock),
        "paused_projects": paused,
        "global": global_controls,
        "direction": ({k: direction.get(k) for k in ("direction", "expires_at")}
                      if direction.get("direction") else None),
        "feedback_rows": feedback_lines,
    }


def _pipeline_last_outcome(limit: int = 3) -> list:
    path = os.path.join(P.RESEARCH_ROOT, "_state", "night-production.jsonl")
    try:
        with open(path, encoding="utf-8", errors="replace") as fh:
            lines = fh.read().splitlines()[-limit:]
    except OSError:
        return []
    rows = []
    for line in lines:
        try:
            value = json.loads(line)
        except ValueError:
            continue
        if isinstance(value, dict):
            rows.append({"ts": value.get("ts"), "event": value.get("event"),
                         "status": value.get("status"), "exit_reason": value.get("exit_reason"),
                         "reason": value.get("reason")})
    return rows


def _handle_research_pipeline_status(args: dict) -> str:
    """研究管线现状：闸门/窗口/队列/锁/班次/开关/方向/反馈，一把看完。

    闸门与窗口走 night-production.py --status（和人在命令行跑的是同一条路，
    不在这边重复实现窗口规则）；其余全部读状态文件。
    """
    facts = _pipeline_state_facts()
    gate = None
    try:
        import subprocess
        proc = subprocess.run(
            [P.RESEARCH_PYTHON, os.path.join(P.SCRIPTS_DIR, "night-production.py"), "--status"],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=90, cwd=P.SCRIPTS_DIR, stdin=subprocess.DEVNULL)
        # r54：同 _last_json_line——按 "\n" 切，状态 JSON 只有一行，裸
        # Unicode 行分隔符不该把它切开
        gate = json.loads((proc.stdout or "").strip().split("\n")[-1])
    except Exception as exc:
        gate = {"error": f"{type(exc).__name__}: {exc}"}
    return _ok({"gate": gate, **facts,
                "last_outcome": _pipeline_last_outcome(),
                "jobs": reconcile_pipeline_jobs()})


def _handle_research_pipeline_health(args: dict) -> str:
    """结构健康：声明任务 vs cron 账本、脚本是否在位、状态文件是否可读、最近结局。

    action=repair 补建缺失任务（只加不改）；action=retire 撤掉本插件建的任务。
    """
    action = (args or {}).get("action", "report")
    jobs = reconcile_pipeline_jobs(repair=(action == "repair"))
    scripts = {}
    for name in sorted({job["script"] for job in _PIPELINE_JOBS} |
                       {"research-approvals.py", "research-project-state.py",
                        "research_project_reporting.py", "research-user-decision.py",
                        "research-direction.py", "research-feedback.py"}):
        path = os.path.join(P.SCRIPTS_DIR, name)
        scripts[name] = os.path.isfile(path)
    staging = os.path.join(P.HERMES_DATA, "joplin-staging", "research-master-control.md")
    staging_age_h = None
    try:
        staging_age_h = round((time.time() - os.path.getmtime(staging)) / 3600, 1)
    except OSError:
        pass
    retired = retire_pipeline_jobs() if action == "retire" else None
    ok = (not jobs["missing"] and not jobs["errors"]
          and all(scripts.values()) and staging_age_h is not None)
    return _ok({"ok": ok, "action": action, "jobs": jobs, "scripts": scripts,
                "master_note_age_hours": staging_age_h,
                "last_outcome": _pipeline_last_outcome(),
                **({"retired": retired} if retired else {})})


_PIPELINE_SCHEMAS = {
    "research_pipeline_status": {
        "name": "research_pipeline_status",
        "description": (
            "研究自动化管线现状（只读，不烧模型）：外层授权闸门、夜间窗口、待派队列、"
            "班次状态（在跑/已收工+原因）、当前单元、锁、被暂停的项目、总开关（暂停一切/今晚收工）、"
            "生效方向与反馈条数、最近几条夜班结局，以及声明任务与 cron 账本的对账结果。"
            "何时用：用户问「研究现在什么状态/昨晚干了什么/为什么不跑」；夜班或白天推进会开工前自查。"
        ),
        "parameters": {"type": "object", "properties": {}},
    },
    "research_pipeline_health": {
        "name": "research_pipeline_status_health",
        "description": (
            "研究管线结构健康（只读，不烧模型）：声明任务 vs cron 账本（缺失/停用/孤儿）、"
            "关键脚本是否在位、总控台暂存稿是否新鲜、最近夜班结局。"
            "action=report 只报告；action=repair 补建缺失任务（只加不改，用户改过的字段永不覆盖）；"
            "action=retire 撤掉本插件建的任务。何时用：怀疑任务被删/管线不动了/要下线这条管线。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string", "enum": ["report", "repair", "retire"],
                    "description": "report=只报告（默认）；repair=补建缺失任务；retire=撤掉插件建的任务",
                },
            },
        },
    },
}

_PIPELINE_HANDLERS = {
    "research_pipeline_status": _handle_research_pipeline_status,
    "research_pipeline_health": _handle_research_pipeline_health,
}


def _align_pipeline_and_providers() -> None:
    """加载期两项账面对齐（原 register() 内联逻辑，逐字搬运）。"""
    # 插件加载即对账：缺的任务补上（只加不改），失败只记账不炸加载。
    try:
        report = reconcile_pipeline_jobs(repair=True)
        errors = [str(e) for e in (report.get("errors") or [])]
        # 「拒绝在非生产账本上修」是非属主 profile 的 fail-closed 设计态：
        # research 交互 profile 不持有 cron 账本（7 个任务在属主 profile
        # 的账本上跑），拒修是正确行为，不是故障。2026-11-01 实证：10-25
        # 起每次插件加载记一条 ok=false 且 detail 全空，246 条埋点失真，
        # 真失败与设计态无法区分。设计态不记行；真错误才记账（detail 经
        # _usage_detail 白名单带得回 errors/created/error）。
        design_refusal = "not the production data root"
        genuine = [e for e in errors if design_refusal not in e]
        if report.get("created") or genuine:
            _log_usage("pipeline_jobs_reconcile",
                       {"created": report.get("created"), "errors": genuine},
                       not genuine, 0)
    except Exception as exc:  # 插件加载永远不能因为对账失败而炸
        _log_usage("pipeline_jobs_reconcile", {"error": f"{type(exc).__name__}: {exc}"}, False, 0)
    # 提供商实时对齐（用户 2026-10-25 拍板「实时对齐主 researcher，别只同步一次」）：
    # 每次插件加载都自查子 profile 的 provider 有没有和主 research 分头，漂移就补。
    # 2026-10-25 夜间连挂三次全是这个根因（路由选的 provider 在目标 profile 不存在）。
    try:
        parity = ensure_provider_parity()
        if parity.get("synced"):
            _log_usage("provider_parity_synced", {"drift": parity["synced"]}, True, 0)
    except Exception as exc:
        _log_usage("provider_parity", {"error": f"{type(exc).__name__}: {exc}"}, False, 0)


# 加载期对齐的同步预算：必须显著小于 hermes 的 plugins.load_timeout_seconds
# （默认 10s），留足 import/注册的余量。
_LOAD_ALIGN_BUDGET_SECONDS = 1.5
# 一个进程只跑一次：force 重扫/多 profile 加载不得重复起对账线程（两个
# 线程同时 repair 会互相等 cron 锁、重复建任务）。
_LOAD_ALIGN_STARTED = False
_LOAD_ALIGN_ONCE_LOCK = threading.Lock()


def _run_load_side_effects() -> None:
    """在有界预算内跑加载期对齐；超预算就把线程留在后台跑完。

    2026-11-15 根因（自检报 resident-research 发现但未启用：load timed out
    after 10s）：register() 原来同步读 cron 账本。Windows 上 cron 的
    .jobs.lock 走 msvcrt.LK_LOCK——被网关持有时单次调用阻塞 9.04s 才抛
    OSError（同机实测），与 hermes 新的 10s 插件加载上限几乎相等；只要
    网关正巧持锁，import+register 就必然越线，整插件被判超时弃用，
    cron 对账与 provider 对齐随之中断。加载路径不允许有跨进程锁等待。
    """
    global _LOAD_ALIGN_STARTED
    with _LOAD_ALIGN_ONCE_LOCK:
        if _LOAD_ALIGN_STARTED:
            return
        _LOAD_ALIGN_STARTED = True
    worker = threading.Thread(target=_align_pipeline_and_providers,
                              name="resident-research-load-align", daemon=True)
    worker.start()
    worker.join(_LOAD_ALIGN_BUDGET_SECONDS)
    if worker.is_alive():
        _log_usage("load_align_deferred",
                   {"budget_s": _LOAD_ALIGN_BUDGET_SECONDS}, True, 0)


def register(ctx) -> None:
    for name, schema in _SCHEMAS.items():
        ctx.register_tool(
            name=name,
            toolset="research",
            schema=schema,
            handler=_instrumented(name, _HANDLERS[name]),
            description=schema["description"],
            emoji="\U0001F52C",
        )
    # 研究自动化管线（2026-10-25 用户拍板「和 hermes 同生共死」）：调度面对账 +
    # 两个只读/可修的健康工具，进 backend-only 工具集（不进研究员的日常工具面）。
    for name, schema in _PIPELINE_SCHEMAS.items():
        ctx.register_tool(
            name=name,
            toolset="research-pipeline",
            schema=schema,
            handler=_instrumented(name, _PIPELINE_HANDLERS[name]),
            description=schema["description"],
            emoji="\U0001F3D7️",
        )
    # 插件加载即对账：缺的任务补上（只加不改），失败只记账不炸加载。
    # 2026-11-15 起跑在后台线程（有界 join）：加载路径不能等 cron 的跨进程锁。
    _run_load_side_effects()
    ctx.register_hook("pre_tool_call", _research_execution_route_hook)
    ctx.register_hook("post_llm_call", lambda **payload: _research_post_llm_call(ctx, **payload))
    # 夜班单元长跑自评（2026-10-25 用户拍板「不能强杀，用钩子注入提示词」）：
    # 只在单元进程内（NIGHT_UNIT=1）生效，到软阈值后节流注入自评提醒。
    ctx.register_hook("pre_llm_call", _night_unit_nudge_hook)
    ctx.register_hook(
        "on_kanban_worker_exited", lambda **payload: _research_kanban_worker_exited(ctx, **payload))
