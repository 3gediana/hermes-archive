# -*- coding: utf-8 -*-
"""outer-mode.py — researcher 外层模式的设置与查询（response skill 的执行件）。

模式定义（稳定规则）在 config/outer-modes.yaml；
当前模式（快速变化）在 research/_state/outer-mode.json，带来源与有效期。
外层模式 = 允许做什么/怎么协作（他激活）；内层执行策略 = 怎么执行一个阶段
（researcher 自选，config/execution-modes.yaml）。两层正交。
两份文件都不放模型名、不放用户原话。

防自激活：夜间生产单元带着 NIGHT_UNIT=1 环境变量，本 CLI 拒绝为它设置
autonomous-research-production（结构闸门，配合 SOUL 纪律双保险）。

用法：
  python outer-mode.py set --mode co-research [--note "..."] [--expires-days N | --no-expiry] [--source response-skill|manual|script]
  python outer-mode.py get
  python outer-mode.py list
  python outer-mode.py clear [--note "..."]
"""
from __future__ import annotations

import argparse
import datetime as _dt
import json
import os
import sys
import time

import yaml

HERMES_DATA = os.environ.get("HERMES_DATA", r"<DATA_ROOT>")
DEFINITIONS = os.path.join(HERMES_DATA, "config", "outer-modes.yaml")


def _research_root() -> str:
    return os.environ.get(
        "INTEGRATION_RESEARCH_ROOT",
        os.environ.get("RESEARCH_OUTER_MODE_ROOT",
                       os.path.join(HERMES_DATA, "research")))


def _state_path() -> str:
    return os.environ.get(
        "RESEARCH_OUTER_MODE_STATE",
        os.path.join(_research_root(), "_state", "outer-mode.json"))


def _history_path() -> str:
    return os.environ.get(
        "RESEARCH_OUTER_MODE_HISTORY",
        os.path.join(_research_root(), "_state", "outer-mode-history.jsonl"))


AUTONOMOUS = "autonomous-research-production"
VALID_SOURCES = {"response-skill", "manual", "script"}


def _load_definitions() -> dict:
    with open(DEFINITIONS, encoding="utf-8") as fh:
        data = yaml.safe_load(fh) or {}
    modes = data.get("modes")
    if not isinstance(modes, dict) or not modes:
        raise SystemExit(f"outer-modes.yaml 无有效 modes 段: {DEFINITIONS}")
    return data


def _now_iso() -> str:
    return _dt.datetime.now().astimezone().isoformat(timespec="seconds")


def _read_state() -> dict | None:
    path = _state_path()
    if not os.path.isfile(path):
        return None
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return None


def _write_state(state: dict) -> None:
    path = _state_path()
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(state, fh, ensure_ascii=False, indent=2)
    os.replace(tmp, path)


def _append_history(record: dict) -> None:
    path = _history_path()
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(record, ensure_ascii=False) + "\n")


def _effective(state: dict | None) -> dict:
    """当前生效模式（过期视为无模式，保持 co-research 默认纪律）。"""
    if not state:
        return {"mode": "co-research", "effective": True, "default": True}
    expires = state.get("expires_at")
    if expires and time.time() > expires:
        return {
            "mode": "co-research", "effective": True, "default": True,
            "expired_from": state.get("mode"),
            "expired_at": state.get("expires_at"),
        }
    out = dict(state)
    out["effective"] = True
    return out


def cmd_list(args: argparse.Namespace) -> int:
    defs = _load_definitions()
    current = _effective(_read_state())
    modes = []
    for name, spec in defs["modes"].items():
        modes.append({
            "name": name,
            "one_line": spec.get("one_line", ""),
            "active": current.get("mode") == name and not current.get("default"),
        })
    print(json.dumps({
        "ok": True,
        "modes": modes,
        "current": {
            "mode": current.get("mode"),
            "activated_at": current.get("activated_at"),
            "source": current.get("source"),
            "expires_at": current.get("expires_at"),
            "default": bool(current.get("default")),
            "expired_from": current.get("expired_from"),
        },
    }, ensure_ascii=False))
    return 0


def cmd_get(args: argparse.Namespace) -> int:
    state = _read_state()
    defs = _load_definitions()
    current = _effective(state)
    mode = current.get("mode")
    spec = defs["modes"].get(mode, {})
    params = spec.get("params", {})
    activation = spec.get("activation", {})
    print(json.dumps({
        "ok": True,
        "mode": mode,
        "one_line": spec.get("one_line", ""),
        "params": params,
        "activation": activation,
        "activated_at": current.get("activated_at"),
        "source": current.get("source"),
        "note": current.get("note"),
        "expires_at": current.get("expires_at"),
        "expired": bool(current.get("expired_from")),
        "default": bool(current.get("default")),
    }, ensure_ascii=False))
    return 0


def cmd_set(args: argparse.Namespace) -> int:
    defs = _load_definitions()
    mode = args.mode
    if mode not in defs["modes"]:
        print(json.dumps({"ok": False,
                          "error": f"未知模式: {mode}（可选: {', '.join(defs['modes'])}）"},
                         ensure_ascii=False))
        return 2
    source = args.source
    if source not in VALID_SOURCES:
        print(json.dumps({"ok": False,
                          "error": f"source 必须是 {sorted(VALID_SOURCES)} 之一"},
                         ensure_ascii=False))
        return 2
    if mode == AUTONOMOUS:
        night_env = os.environ.get("NIGHT_UNIT") or os.environ.get("RESEARCH_NIGHT_UNIT")
        if night_env:
            print(json.dumps({
                "ok": False,
                "error": "夜间生产单元禁止自行激活 autonomous-research-production；"
                         "该模式只能由用户通过 response skill 在对话中激活",
            }, ensure_ascii=False))
            return 3
        if source == "script":
            print(json.dumps({
                "ok": False,
                "error": "autonomous-research-production 不接受 script 来源；"
                         "须由用户对话激活（response-skill）或用户手动（manual）",
            }, ensure_ascii=False))
            return 3
    activation = defs["modes"][mode].get("activation", {})
    expires_at = None
    if mode == AUTONOMOUS:
        if args.no_expiry:
            expires_at = None
        else:
            days = args.expires_days if args.expires_days is not None \
                else int(activation.get("default_expires_days", 30))
            expires_at = time.time() + days * 86400
    prev = _read_state()
    state = {
        "mode": mode,
        "activated_at": _now_iso(),
        "activated_at_epoch": time.time(),
        "source": source,
        "note": args.note or "",
        "expires_at": expires_at,
        "params": defs["modes"][mode].get("params", {}),
    }
    _write_state(state)
    _append_history({
        "ts": _now_iso(), "event": "set", "mode": mode,
        "source": source, "note": args.note or "",
        "expires_at": expires_at, "prev_mode": (prev or {}).get("mode"),
    })
    result = {"ok": True, "mode": mode, "source": source,
              "one_line": defs["modes"][mode].get("one_line", "")}
    if expires_at:
        result["expires_at_iso"] = _dt.datetime.fromtimestamp(expires_at).astimezone().isoformat()
    print(json.dumps(result, ensure_ascii=False))
    return 0


def cmd_clear(args: argparse.Namespace) -> int:
    prev = _read_state()
    if prev:
        _append_history({"ts": _now_iso(), "event": "clear",
                         "mode": prev.get("mode"), "note": args.note or ""})
    path = _state_path()
    if os.path.isfile(path):
        os.remove(path)
    print(json.dumps({"ok": True, "cleared": bool(prev),
                      "prev_mode": (prev or {}).get("mode"),
                      "fallback": "co-research（默认纪律）"}, ensure_ascii=False))
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="researcher 外层模式管理")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_set = sub.add_parser("set", help="设置当前外层模式")
    p_set.add_argument("--mode", required=True)
    p_set.add_argument("--note", default="")
    p_set.add_argument("--source", default="response-skill",
                       choices=sorted(VALID_SOURCES))
    p_set.add_argument("--expires-days", type=int, default=None,
                       help="仅 autonomous 模式：授权有效天数（默认走 yaml 里的 30）")
    p_set.add_argument("--no-expiry", action="store_true",
                       help="仅 autonomous 模式：授权不过期（慎用）")
    p_set.set_defaults(func=cmd_set)

    p_get = sub.add_parser("get", help="查询当前生效模式与参数")
    p_get.set_defaults(func=cmd_get)

    p_list = sub.add_parser("list", help="列出全部模式")
    p_list.set_defaults(func=cmd_list)

    p_clear = sub.add_parser("clear", help="退出当前模式（回 co-research 默认纪律）")
    p_clear.add_argument("--note", default="")
    p_clear.set_defaults(func=cmd_clear)

    args = parser.parse_args(argv)
    try:
        return args.func(args)
    except SystemExit:
        raise
    except Exception as exc:  # noqa: BLE001 — CLI 边界，报错不裸崩
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False))
        return 1


if __name__ == "__main__":
    sys.exit(main())
