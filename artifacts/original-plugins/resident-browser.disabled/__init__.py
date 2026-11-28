"""Resident browser plugin — thin adapter over the OpenClaw browser CLI.

Restores the ORIGINAL operator's browser capability inside Hermes: driving the
user's REAL logged-in Chrome (profile "chrome", live login state) through the
OpenClaw extension channel. This is the exact same channel the original
opencode-browser MCP used — every tool shells out to::

    node <DATA_ROOT> browser \\
        --browser-profile chrome <cmd> [args] --json --timeout <ms>

Hermes' built-in browser tools (browser_tool.py / browser_cdp_tool.py) cannot
provide this: they require a raw CDP endpoint (``browser.cdp_url`` /
``BROWSER_CDP_URL``) or the agent-browser CLI + local Chromium, while the
OpenClaw extension relay at 127.0.0.1:3466 is auth-gated and speaks the
extension protocol, not plain CDP. Hence this thin adapter.

Tool names match the original operator exactly (browser_launch, browser_tabs,
browser_snapshot, ...). The 6 names that collide with built-in Hermes browser
tools (navigate/snapshot/click/type/press/console) are registered with
``override=True`` (operator opt-in via
``plugins.entries.resident-browser.allow_tool_override: true``) so this
adapter's implementations win when the ``browser-live`` toolset is enabled.

The adapter is a faithful port of ``opencode-browser-mcp/index.mjs``:
auto-wait/retry when the extension channel is not yet connected, and
``browser_launch`` ensuring the relay is paired + Chrome is running before
returning.
"""

from __future__ import annotations

import json
import os
import re
import subprocess

# Existing assets — reused as-is, never rewritten.
OPENCLAW_MJS = r"<DATA_ROOT>"
NODE_EXE = r"C:\Program Files\nodejs\node.exe"
CHROME_EXE = r"C:\Program Files\Google\Chrome\Application\chrome.exe"
BROWSER_PROFILE = "chrome"

RELAY_PORT = 3466
RELAY_HOST = "127.0.0.1"

_SUBPROCESS_FLAGS = getattr(subprocess, "CREATE_NO_WINDOW", 0)
_DEFAULT_TIMEOUT_MS = 30000
_EXTENSION_RECONNECT_WAIT_S = 5
_EXTENSION_RETRY_ATTEMPTS = 3


# ---------------------------------------------------------------------------
# Shared subprocess plumbing (mirrors index.mjs)
# ---------------------------------------------------------------------------


def _run_node(argv: list[str], timeout_s: float) -> tuple[int, str, str]:
    """Run ``node <openclaw.mjs> browser ...`` once; return (rc, stdout, stderr)."""
    try:
        proc = subprocess.run(
            [NODE_EXE, OPENCLAW_MJS, *argv],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout_s,
            creationflags=_SUBPROCESS_FLAGS,
        )
    except subprocess.TimeoutExpired:
        return -1, "", "command timed out after %ss" % timeout_s
    except FileNotFoundError as exc:
        return -1, "", "executable not found: %s" % exc
    except Exception as exc:  # pragma: no cover - defensive
        return -1, "", "failed to run command: %s" % exc
    return proc.returncode, proc.stdout or "", proc.stderr or ""


def _parse_json_after_warnings(stdout: str) -> dict:
    """OpenClaw emits config warnings on stdout before the JSON payload.

    index.mjs locates the first ``{`` and parses from there; mirror that.
    """
    idx = stdout.find("{")
    if idx < 0:
        raise ValueError("no JSON object in output")
    parsed = json.loads(stdout[idx:])
    if not isinstance(parsed, dict):
        raise ValueError("JSON payload is not an object")
    return parsed


def _run_browser_once(cmd_args: list[str], timeout_ms: int = _DEFAULT_TIMEOUT_MS) -> dict:
    """Invoke the OpenClaw browser CLI once; return a normalized result dict."""
    argv = [
        "browser",
        "--browser-profile", BROWSER_PROFILE,
        *cmd_args,
        "--json",
        "--timeout", str(timeout_ms),
    ]
    rc, stdout, stderr = _run_node(argv, timeout_s=(timeout_ms / 1000.0) + 10)
    if rc != 0:
        # Prefer a structured JSON error from stdout (CLI style), else stderr.
        try:
            if stdout.strip():
                payload = _parse_json_after_warnings(stdout)
                if isinstance(payload, dict) and payload.get("isError"):
                    return payload
        except (ValueError, json.JSONDecodeError):
            pass
        return {"ok": False, "error": (stderr or "").strip()[:400] or "command exited with code %d" % rc}
    try:
        payload = _parse_json_after_warnings(stdout)
    except (ValueError, json.JSONDecodeError):
        return {"ok": False, "error": "command returned non-JSON output", "raw": (stdout or "")[:400]}
    payload.setdefault("ok", True)
    return payload


def _run_browser(cmd_args: list[str], timeout_ms: int = _DEFAULT_TIMEOUT_MS) -> dict:
    """Run a browser command, auto-waiting for the extension channel to reconnect.

    Matches index.mjs ``runBrowser``: a just-launched Chrome reconnects within
    a few seconds, so retry a disconnected operation instead of failing.
    """
    result = _run_browser_once(cmd_args, timeout_ms)
    for _attempt in range(_EXTENSION_RETRY_ATTEMPTS):
        if not result.get("ok") and str(result.get("error", "")).lower().find(
            "extension is not connected"
        ) >= 0:
            import time

            time.sleep(_EXTENSION_RECONNECT_WAIT_S)
            result = _run_browser_once(cmd_args, timeout_ms)
        else:
            break
    return result


def _err(message: str) -> str:
    return json.dumps({"ok": False, "error": message}, ensure_ascii=False)


# ---------------------------------------------------------------------------
# browser_launch helpers (mirrors index.mjs: ensureRelay + chromeRunning)
# ---------------------------------------------------------------------------


def _relay_listening() -> bool:
    try:
        proc = subprocess.run(
            ["netstat", "-ano"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=10,
            creationflags=_SUBPROCESS_FLAGS,
        )
    except Exception:
        return False
    pattern = re.compile(
        r"%s:%d\s+\S+\s+LISTENING" % (re.escape(RELAY_HOST), RELAY_PORT),
        re.IGNORECASE,
    )
    return bool(pattern.search(proc.stdout or ""))


def _ensure_relay() -> bool:
    """Ensure the extension relay is paired/listening (idempotent)."""
    if _relay_listening():
        return True
    try:
        _run_node(["browser", "extension", "pair"], timeout_s=30)
    except Exception:
        pass
    for _ in range(6):
        if _relay_listening():
            return True
        import time

        time.sleep(3)
    return False


def _chrome_running() -> bool:
    try:
        proc = subprocess.run(
            ["tasklist", "/FI", "IMAGENAME eq chrome.exe", "/NH"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=10,
            creationflags=_SUBPROCESS_FLAGS,
        )
    except Exception:
        return False
    return bool(re.search(r"chrome\.exe", proc.stdout or "", re.IGNORECASE))


_DETACH_FLAGS = (
    _SUBPROCESS_FLAGS | getattr(subprocess, "DETACHED_PROCESS", 0)
    if _SUBPROCESS_FLAGS
    else 0
)


def _handle_browser_launch(args: dict) -> str:
    url = str(args.get("url") or "").strip() or None
    _ensure_relay()
    already_running = _chrome_running()
    if not already_running:
        spawn_args = [CHROME_EXE] + ([url] if url else [])
        try:
            subprocess.Popen(
                spawn_args,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                creationflags=_DETACH_FLAGS,
                close_fds=True,
            )
        except Exception:
            pass
    elif url:
        try:
            subprocess.Popen(
                [CHROME_EXE, url],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                creationflags=_DETACH_FLAGS,
                close_fds=True,
            )
        except Exception:
            pass
    probe = _run_browser_once(["snapshot", "--labels"], timeout_ms=10000) if already_running else None
    return json.dumps(
        {
            "ok": True,
            "launched": not already_running,
            "reusedRunningChrome": already_running,
            "extensionConnected": bool(probe and probe.get("ok")),
            "url": url,
            "note": "extension reconnect happens in the background; the next browser_* call auto-waits for it",
        },
        ensure_ascii=False,
    )


# ---------------------------------------------------------------------------
# Tool schemas (match the original operator's opencode-browser MCP surface)
# ---------------------------------------------------------------------------

_SCHEMAS: dict = {
    "browser_launch": {
        "name": "browser_launch",
        "description": (
            "Launch the user's real Chrome browser (Default profile with live "
            "login state). The OpenClaw extension auto-reconnects within "
            "seconds, after which browser_* tools work without any permission "
            "dialogs. Use this first whenever the browser is closed or browser "
            "tools report the extension is not connected."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "url": {
                    "type": "string",
                    "description": "Optional URL to open in a new tab, e.g. https://web.telegram.org/a/",
                },
            },
            "required": [],
        },
    },
    "browser_tabs": {
        "name": "browser_tabs",
        "description": "List open tabs in the user's Chrome.",
        "parameters": {"type": "object", "properties": {}, "required": []},
    },
    "browser_snapshot": {
        "name": "browser_snapshot",
        "description": (
            "Accessibility snapshot of the current page with element refs for "
            "clicking/typing."
        ),
        "parameters": {"type": "object", "properties": {}, "required": []},
    },
    "browser_navigate": {
        "name": "browser_navigate",
        "description": "Navigate the current tab to a URL.",
        "parameters": {
            "type": "object",
            "properties": {"url": {"type": "string", "description": "Target URL"}},
            "required": ["url"],
        },
    },
    "browser_click": {
        "name": "browser_click",
        "description": "Click an element by its ref from browser_snapshot.",
        "parameters": {
            "type": "object",
            "properties": {"ref": {"type": "string", "description": "Element ref from snapshot"}},
            "required": ["ref"],
        },
    },
    "browser_type": {
        "name": "browser_type",
        "description": "Type text into an element by ref.",
        "parameters": {
            "type": "object",
            "properties": {
                "ref": {"type": "string", "description": "Element ref"},
                "text": {"type": "string", "description": "Text to type"},
                "submit": {"type": "boolean", "description": "Press Enter after typing"},
            },
            "required": ["ref", "text"],
        },
    },
    "browser_press": {
        "name": "browser_press",
        "description": "Press a key (e.g. Enter, Escape, Tab) on the focused element.",
        "parameters": {
            "type": "object",
            "properties": {"key": {"type": "string", "description": "Key name"}},
            "required": ["key"],
        },
    },
    "browser_fill": {
        "name": "browser_fill",
        "description": "Fill multiple form fields at once.",
        "parameters": {
            "type": "object",
            "properties": {
                "fields": {
                    "type": "string",
                    "description": 'JSON array like [{"ref":"1","value":"Ada"}]',
                },
            },
            "required": ["fields"],
        },
    },
    "browser_evaluate": {
        "name": "browser_evaluate",
        "description": "Run JavaScript in the page and return the result.",
        "parameters": {
            "type": "object",
            "properties": {
                "fn": {
                    "type": "string",
                    "description": 'JavaScript expression, e.g. "document.title" or a function body',
                },
            },
            "required": ["fn"],
        },
    },
    "browser_wait": {
        "name": "browser_wait",
        "description": "Wait for text to appear on the page.",
        "parameters": {
            "type": "object",
            "properties": {"text": {"type": "string", "description": "Text to wait for"}},
            "required": ["text"],
        },
    },
    "browser_console": {
        "name": "browser_console",
        "description": "Read console messages of the current page.",
        "parameters": {
            "type": "object",
            "properties": {
                "level": {
                    "type": "string",
                    "enum": ["error", "warning", "log"],
                    "description": "Minimum level",
                },
            },
            "required": [],
        },
    },
}


def _handle_browser_tabs(args: dict, **kw) -> str:
    return json.dumps(_run_browser(["tabs"]), ensure_ascii=False)


def _handle_browser_snapshot(args: dict, **kw) -> str:
    return json.dumps(_run_browser(["snapshot", "--labels"]), ensure_ascii=False)


def _handle_browser_navigate(args: dict, **kw) -> str:
    url = str(args.get("url", "")).strip()
    if not url:
        return _err("browser_navigate requires args.url")
    return json.dumps(_run_browser(["navigate", url]), ensure_ascii=False)


def _handle_browser_click(args: dict, **kw) -> str:
    ref = str(args.get("ref", "")).strip()
    if not ref:
        return _err("browser_click requires args.ref")
    return json.dumps(_run_browser(["click", ref]), ensure_ascii=False)


def _handle_browser_type(args: dict, **kw) -> str:
    ref = str(args.get("ref", "")).strip()
    text = str(args.get("text", ""))
    if not ref:
        return _err("browser_type requires args.ref")
    cmd_args = ["type", ref, text]
    if args.get("submit") is True:
        cmd_args.append("--submit")
    return json.dumps(_run_browser(cmd_args), ensure_ascii=False)


def _handle_browser_press(args: dict, **kw) -> str:
    key = str(args.get("key", "")).strip()
    if not key:
        return _err("browser_press requires args.key")
    return json.dumps(_run_browser(["press", key]), ensure_ascii=False)


def _handle_browser_fill(args: dict, **kw) -> str:
    fields = str(args.get("fields", "")).strip()
    if not fields:
        return _err("browser_fill requires args.fields")
    return json.dumps(_run_browser(["fill", "--fields", fields]), ensure_ascii=False)


def _handle_browser_evaluate(args: dict, **kw) -> str:
    fn = str(args.get("fn", "")).strip()
    if not fn:
        return _err("browser_evaluate requires args.fn")
    return json.dumps(_run_browser(["evaluate", "--fn", fn]), ensure_ascii=False)


def _handle_browser_wait(args: dict, **kw) -> str:
    text = str(args.get("text", "")).strip()
    if not text:
        return _err("browser_wait requires args.text")
    return json.dumps(_run_browser(["wait", "--text", text]), ensure_ascii=False)


def _handle_browser_console(args: dict, **kw) -> str:
    level = str(args.get("level") or "error")
    return json.dumps(_run_browser(["console", "--level", level]), ensure_ascii=False)


_HANDLERS: dict = {
    "browser_launch": _handle_browser_launch,
    "browser_tabs": _handle_browser_tabs,
    "browser_snapshot": _handle_browser_snapshot,
    "browser_navigate": _handle_browser_navigate,
    "browser_click": _handle_browser_click,
    "browser_type": _handle_browser_type,
    "browser_press": _handle_browser_press,
    "browser_fill": _handle_browser_fill,
    "browser_evaluate": _handle_browser_evaluate,
    "browser_wait": _handle_browser_wait,
    "browser_console": _handle_browser_console,
}

# Names also registered by Hermes built-in browser tools (browser_tool.py under
# toolset "browser"). These need override=True + allow_tool_override opt-in.
_OVERRIDE_NAMES = frozenset(
    {"browser_navigate", "browser_snapshot", "browser_click",
     "browser_type", "browser_press", "browser_console"}
)


def _check_openclaw_cli() -> bool:
    """Availability check: the OpenClaw browser CLI must exist.

    File-existence only — no subprocess or network I/O at schema-assembly time
    (matches the codebase's "no side effects during schema build" rule).
    """
    return os.path.isfile(NODE_EXE) and os.path.isfile(OPENCLAW_MJS)


# ---------------------------------------------------------------------------
# Registration
# ---------------------------------------------------------------------------


def register(ctx) -> None:
    """Register the 11 original-operator browser tools under 'browser-live'."""
    for name, schema in _SCHEMAS.items():
        ctx.register_tool(
            name=name,
            toolset="browser-live",
            schema=schema,
            handler=_HANDLERS[name],
            check_fn=_check_openclaw_cli,
            description=schema["description"],
            emoji="\U0001F310",  # 🌐
            override=(name in _OVERRIDE_NAMES),
        )
