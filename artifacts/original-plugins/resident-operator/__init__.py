"""Resident operator tools plugin — FULL surface, parity with OpenClaw's operator.

Migration (batch 3): mounts the resident-profiles operator surface into Hermes
WITHOUT importing the OpenClaw plugin or its TS build. The underlying CLIs are
reused as-is via subprocess (never rewritten):

  * operator_computer      -> open-computer-use.exe  (<DATA_ROOT>...)
  * operator_android_node  -> Hermes-owned compatibility CLI entry

Full surface (matches <DATA_ROOT>):

  * operator_computer exposes ALL subcommands: list_apps, get_app_state, click,
    perform_secondary_action, scroll, drag, type_text, press_key, set_value.
    Interaction subcommands require args.app and — exactly like the original —
    require get_app_state to have succeeded for that app earlier in the session
    (``_observed_apps``), so the agent must observe an app before touching it.
  * operator_android_node exposes status, describe, and invoke. Invoke keeps the
    original deterministic preflight: the node must be connected + approved in
    the current ``nodes status`` snapshot and must have declared the command in
    its ``nodes describe`` result, otherwise invoke is refused before execution.

Both tools pass through the CLI's own JSON output unchanged (thin adapter) and
return ``{"ok": false, "error": ...}`` on failure.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import uuid

# Existing assets — reused as-is, never rewritten.
COMPUTER_EXE = r"<DATA_ROOT>"
NODE_CLI = os.environ.get("RESIDENT_OPERATOR_CLI", r"<DATA_ROOT>")
NODE_EXE = r"C:\Program Files\nodejs\node.exe"

_SUBPROCESS_FLAGS = getattr(subprocess, "CREATE_NO_WINDOW", 0)
_TIMEOUT = 60
# Gateway RPC timeout used by the original operator.ts for status/describe.
_NODE_RPC_TIMEOUT_MS = "10000"

# Full Computer Use subcommand set (mirrors COMPUTER_TOOLS in operator.ts).
COMPUTER_TOOLS = [
    "list_apps", "get_app_state", "click", "perform_secondary_action", "scroll",
    "drag", "type_text", "press_key", "set_value",
]

# Paired-node actions (mirrors NODE_ACTIONS in operator.ts).
NODE_ACTIONS = ["status", "describe", "invoke"]

# Mirrors NODE_TARGET / NODE_COMMAND validation regexes in operator.ts.
_NODE_TARGET_RE = re.compile(r"^[A-Za-z0-9_.:@-]{1,200}$")
_NODE_COMMAND_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_.:-]{0,120}$")

# Session-scoped deterministic-check state (mirrors the closures in operator.ts).
_observed_apps: set[str] = set()       # apps whose get_app_state succeeded this session
_node_status_checked: bool = False     # status snapshot already verified
_described_nodes: set[str] = set()     # nodes whose describe result was verified


# ---------------------------------------------------------------------------
# Shared subprocess plumbing
# ---------------------------------------------------------------------------


def _run_cmd(argv: list[str], timeout: int) -> tuple[bool, dict]:
    """Run one external CLI.

    Returns ``(process_ok, payload)`` where ``process_ok`` is True only when the
    command exited 0 and produced a JSON object — the same condition under which
    the original runner did not throw. On failure ``payload`` is a
    ``{"ok": false, "error": ...}`` (or the CLI's own isError payload).
    """
    try:
        proc = subprocess.run(
            argv,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            creationflags=_SUBPROCESS_FLAGS,
        )
    except subprocess.TimeoutExpired:
        return False, {"ok": False, "error": "command timed out after %ds" % timeout}
    except FileNotFoundError as exc:
        return False, {"ok": False, "error": "executable not found: %s" % exc}
    except Exception as exc:  # pragma: no cover - defensive
        return False, {"ok": False, "error": "failed to run command: %s" % exc}
    stdout = proc.stdout or ""
    if proc.returncode != 0:
        # Prefer the CLI's own JSON error payload on stdout (open-computer-use
        # style), else stderr.
        try:
            parsed = json.loads(stdout) if stdout.strip() else {}
            if isinstance(parsed, dict) and parsed.get("isError"):
                return False, parsed
        except ValueError:
            pass
        return False, {
            "ok": False,
            "error": (proc.stderr or "").strip()[:400] or "command exited with code %d" % proc.returncode,
        }
    try:
        payload = json.loads(stdout) if stdout.strip() else {}
    except ValueError:
        return False, {"ok": False, "error": "command returned non-JSON output", "raw": stdout[:400]}
    if not isinstance(payload, dict):
        return False, {"ok": False, "error": "command returned a non-object JSON value"}
    return True, payload


def _err(message: str) -> str:
    return json.dumps({"ok": False, "error": message}, ensure_ascii=False)


# ---------------------------------------------------------------------------
# operator_computer — full subcommand surface
# ---------------------------------------------------------------------------

OPERATOR_COMPUTER_SCHEMA = {
    "name": "operator_computer",
    "description": (
        "Use the signed-in Windows desktop through the native Computer Use CLI. "
        "Available tools: list_apps, get_app_state, click, perform_secondary_action, "
        "scroll, drag, type_text, press_key, set_value. Call list_apps or "
        "get_app_state first; get_app_state is required before interacting with an "
        "app in the current turn."
    ),
    "parameters": {
        "type": "object",
        "additionalProperties": False,
        "properties": {
            "tool": {
                "type": "string",
                "enum": list(COMPUTER_TOOLS),
                "description": "Computer Use subcommand.",
            },
            "args": {
                "type": "object",
                "additionalProperties": {},
                "description": (
                    "Arguments for the selected Computer Use tool; app is required "
                    "for every tool except list_apps."
                ),
            },
        },
        "required": ["tool"],
    },
}


def _handle_operator_computer(args: dict, **kw) -> str:
    tool = str(args.get("tool", "")).strip()
    if tool not in COMPUTER_TOOLS:
        return _err("unsupported Computer Use tool: %s" % tool)
    tool_args = args.get("args") or {}
    if not isinstance(tool_args, dict):
        return _err("args must be an object")
    app: str | None = None
    if tool != "list_apps":
        app = tool_args.get("app")
        if not isinstance(app, str) or not app.strip():
            return _err("%s requires args.app" % tool)
    if tool not in ("list_apps", "get_app_state") and app not in _observed_apps:
        return _err("get_app_state must succeed for this app before an interaction in the current turn")
    ok, payload = _run_cmd(
        [COMPUTER_EXE, "call", tool, "--args", json.dumps(tool_args)],
        timeout=_TIMEOUT,
    )
    if tool == "get_app_state" and ok:
        _observed_apps.add(app)
    return json.dumps(payload, ensure_ascii=False)


# ---------------------------------------------------------------------------
# operator_android_node — status / describe / invoke with deterministic preflight
# ---------------------------------------------------------------------------

OPERATOR_ANDROID_SCHEMA = {
    "name": "operator_android_node",
    "description": (
        "Inspect or use an already paired Android node through the local OpenClaw "
        "gateway. Status and describe are read-only. Before an invoke, the tool "
        "deterministically checks current status and the selected node's declared "
        "commands in the same tool call when needed. This tool cannot pair, approve, "
        "remove, rename, or broaden a node's permissions."
    ),
    "parameters": {
        "type": "object",
        "additionalProperties": False,
        "properties": {
            "action": {
                "type": "string",
                "enum": list(NODE_ACTIONS),
                "description": "Paired-node action.",
            },
            "node": {
                "type": "string",
                "minLength": 1,
                "maxLength": 200,
                "description": "Exact paired-node name, ID, or IP. Required for describe and invoke.",
            },
            "command": {
                "type": "string",
                "minLength": 1,
                "maxLength": 121,
                "description": (
                    "A command declared by the immediately preceding describe result. "
                    "Required for invoke."
                ),
            },
            "params": {
                "type": "object",
                "additionalProperties": {},
                "description": (
                    "JSON object accepted by the declared node command. Required only "
                    "when that command needs parameters."
                ),
            },
        },
        "required": ["action"],
    },
}


def _preflight_node(node: str, command: str) -> str | None:
    """Mirror operator.ts ``preflightNode``: refuse invoke unless the node is
    currently connected + approved and has declared ``command``.

    Returns None when the checks pass, otherwise a JSON ``{ok:false,error}``
    string. Fails closed on any subprocess error — invoke is never attempted
    when the node's state cannot be verified.
    """
    global _node_status_checked
    if not _node_status_checked:
        ok, payload = _run_cmd(
            [NODE_EXE, NODE_CLI, "nodes", "status", "--json", "--timeout", _NODE_RPC_TIMEOUT_MS],
            timeout=_TIMEOUT,
        )
        if not ok:
            return json.dumps(payload, ensure_ascii=False)
        nodes = payload.get("nodes")
        selected = None
        if isinstance(nodes, list):
            for entry in nodes:
                if isinstance(entry, dict) and (
                    entry.get("nodeId") == node or entry.get("displayName") == node
                ):
                    selected = entry
                    break
        if not isinstance(selected, dict) or selected.get("connected") is not True or selected.get("approvalState") != "approved":
            return _err("selected Android node is not currently connected and approved")
        _node_status_checked = True
    if node not in _described_nodes:
        ok, payload = _run_cmd(
            [NODE_EXE, NODE_CLI, "nodes", "describe", "--node", node, "--json", "--timeout", _NODE_RPC_TIMEOUT_MS],
            timeout=_TIMEOUT,
        )
        if not ok:
            return json.dumps(payload, ensure_ascii=False)
        if payload.get("connected") is not True or payload.get("approvalState") != "approved":
            return _err("selected Android node is not currently connected and approved")
        declared = payload.get("commands")
        if not isinstance(declared, list) or command not in declared:
            return _err("Android node has not declared command: %s" % command)
        _described_nodes.add(node)
    return None


def _handle_operator_android(args: dict, **kw) -> str:
    global _node_status_checked
    action = str(args.get("action", "")).strip()
    if action not in NODE_ACTIONS:
        return _err("unsupported paired-node action: %s" % action)
    node = args.get("node")
    command = args.get("command")
    params = args.get("params")
    if node is not None and (not isinstance(node, str) or not _NODE_TARGET_RE.fullmatch(node)):
        return _err("node must be an exact paired-node name, ID, or IP")
    if command is not None and (not isinstance(command, str) or not _NODE_COMMAND_RE.fullmatch(command)):
        return _err("command must be a declared node command name")
    if params is not None and not isinstance(params, dict):
        return _err("params must be an object")

    base = [NODE_EXE, NODE_CLI, "nodes"]
    if action == "status":
        ok, payload = _run_cmd(
            [*base, "status", "--json", "--timeout", _NODE_RPC_TIMEOUT_MS],
            timeout=_TIMEOUT,
        )
        if ok:
            _node_status_checked = True
        else:
            # A missing/offline node still yields a structured status — surface it
            # plainly instead of hiding the CLI result.
            payload["deviceNote"] = "node status reported via gateway; check payload"
        return json.dumps(payload, ensure_ascii=False)

    if node is None:
        return _err("%s requires node" % action)

    if action == "describe":
        if not _node_status_checked:
            ok, payload = _run_cmd(
                [*base, "status", "--json", "--timeout", _NODE_RPC_TIMEOUT_MS],
                timeout=_TIMEOUT,
            )
            if not ok:
                return json.dumps(payload, ensure_ascii=False)
            _node_status_checked = True
        ok, payload = _run_cmd(
            [*base, "describe", "--node", node, "--json", "--timeout", _NODE_RPC_TIMEOUT_MS],
            timeout=_TIMEOUT,
        )
        if ok:
            _described_nodes.add(node)
        return json.dumps(payload, ensure_ascii=False)

    # invoke
    if command is None:
        return _err("invoke requires command")
    preflight = _preflight_node(node, command)
    if preflight is not None:
        return preflight
    idempotency_key = kw.get("tool_call_id") or uuid.uuid4().hex
    ok, payload = _run_cmd(
        [*base, "invoke", "--node", node, "--command", command,
         "--params", json.dumps(params or {}),
         "--idempotency-key", idempotency_key,
         "--json", "--timeout", "30000", "--invoke-timeout", "15000"],
        timeout=_TIMEOUT,
    )
    return json.dumps(payload, ensure_ascii=False)


# ---------------------------------------------------------------------------
# Registration
# ---------------------------------------------------------------------------


def register(ctx) -> None:
    """Register the two full-surface operator tools.

    Called once by the plugin loader. Toolsets are registry-derived, so
    ``get_toolset("operator")`` picks them up without touching core toolsets.
    """
    ctx.register_tool(
        name="operator_computer",
        toolset="operator",
        schema=OPERATOR_COMPUTER_SCHEMA,
        handler=_handle_operator_computer,
        description=OPERATOR_COMPUTER_SCHEMA["description"],
        emoji="\U0001F5A5\uFE0F",  # 🖥️
    )
    ctx.register_tool(
        name="operator_android_node",
        toolset="operator",
        schema=OPERATOR_ANDROID_SCHEMA,
        handler=_handle_operator_android,
        description=OPERATOR_ANDROID_SCHEMA["description"],
        emoji="\U0001F4F1",  # 📱
    )
