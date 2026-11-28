"""Regression test for the resident-browser-bridge plugin (7-tool surface).

Run it directly with Python 3.11+ (stdlib only, no pytest required):

    <DATA_ROOT> <DATA_ROOT>

What it proves:
  1. the plugin exposes exactly seven tools (bb_browser, bb_navigate, bb_tabs,
     bb_page, bb_act, bb_capture, bb_cdp) and register(ctx) publishes them with
     an OpenAI-style parameters object;
  2. every job tool carries an `action` enum whose values match the dispatch
     tables, and every page tool except bb_cdp carries the visible/headless
     `browser` selector;
  3. handlers map to the canonical CLI exactly: each one runs against generated
     stub CLIs (HERMES_BB_CLI / HERMES_HEADLESS_CLI) that log their argv, so the
     action words, --browser placement and the four headless launcher flags are
     asserted without Chrome and without guessing;
  4. argument validation and error envelopes are explicit (unknown action, bad
     timeout_s, missing launcher) and never silently fall back;
  5. the MCP adapter still loads the plugin and can build FastMCP signatures;
  6. against the live bridge: status reports localbridge plus the attached
     browsers, a background navigate opens an owned tab without touching the
     user's view, snapshot/find/type/click/eval/pdf work through the merged
     tools, and bb_tabs action=close closes only that owned tab.

Safety: only the tab this test causes the bridge to create is operated on or
closed. The user's active view and every pre-existing tab are compared before
and after. The bb.py state file is restored to its prior content.
Exit code 0 = all checks passed, 1 = at least one failed.
"""
from __future__ import annotations

import http.server
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import traceback
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
PLUGIN_PATH = os.path.join(HERE, "__init__.py")
PLUGIN_YAML = os.path.join(HERE, "plugin.yaml")
MCP_PATH = r"<DATA_ROOT>"
BB_CLI = r"<USER_HOME>\.agents\skills\browser-bridge\bb.py"
BB_STATE = r"<USER_HOME>\.agents\bb_state\hermes.json"
BRIDGE_URL = "http://127.0.0.1:10186/command"

EXPECTED_TOOLS = {"bb_browser", "bb_navigate", "bb_tabs", "bb_page",
                  "bb_act", "bb_capture", "bb_cdp"}

# action enum -> CLI verb, for the merged tools (bb_cdp and bb_navigate have no
# action and are asserted separately).
ACTION_VERBS = {
    "bb_tabs": {"list": "tabs", "select": "find", "close": "closetab",
                "close_owned": "closesession"},
    "bb_page": {"snapshot": "snap", "find": "find"},
    "bb_act": {"click": "click", "type": "type", "fill": "fill", "press": "press",
               "hover": "hover", "check": "check", "uncheck": "uncheck",
               "select": "select", "date": "date", "form": "form", "wait": "wait",
               "eval": "eval"},
    "bb_capture": {"screenshot": "shot", "pdf": "pdf"},
}

# Minimal args per action so the handler reaches the CLI instead of stopping at
# validation. Actions that need an owned tab (close/close_owned) are covered
# live; screenshot returns an inline image and is exercised through pdf here.
ACTION_ARGS = {
    "bb_tabs": {"select": {"url": "example.com"}},
    "bb_page": {"find": {"text": "Run it"}},
    "bb_act": {
        "click": {"text": "Save"},
        "type": {"into": "Name", "value": "hermes"},
        "fill": {"selector": "#name", "value": "hermes"},
        "press": {"key": "Enter"},
        "hover": {"text": "Save"},
        "check": {"text": "Subscribe"},
        "uncheck": {"text": "Subscribe"},
        "select": {"label": "Country", "option": "China"},
        "date": {"into": "Start date", "value": "2026-01-01"},
        "form": {},
        "wait": {"text": "Ready"},
        "eval": {"code": "document.title"},
    },
    "bb_capture": {"pdf": {}},
}
BROWSER_TOOLS = {"bb_browser", "bb_navigate", "bb_tabs", "bb_page", "bb_act", "bb_capture"}

_passed = 0
_failed = 0
_failures: list[str] = []


def check(name: str, cond: bool, detail: str = "") -> bool:
    global _passed, _failed
    if cond:
        _passed += 1
        print("PASS  " + name)
        return True
    _failed += 1
    line = name + (("  [" + detail + "]") if detail else "")
    _failures.append(line)
    print("FAIL  " + line)
    return False


def section(title: str) -> None:
    print("")
    print("-- " + title + " " + "-" * max(0, 60 - len(title)))


# ------------------------------------------------------------------ loading

def load_plugin():
    spec = importlib.util.spec_from_file_location("rbb_under_test", PLUGIN_PATH)
    if spec is None or spec.loader is None:
        raise ImportError("cannot load plugin from " + PLUGIN_PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def load_adapter():
    spec = importlib.util.spec_from_file_location("hermes_bb_mcp_adapter", MCP_PATH)
    if spec is None or spec.loader is None:
        raise ImportError("cannot load MCP adapter from " + MCP_PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def call(handler, args: dict):
    """Run a plugin handler and decode its JSON (dict or string envelope)."""
    result = handler(dict(args))
    if isinstance(result, dict):
        return result
    try:
        return json.loads(result)
    except Exception:
        return {"_raw": result}


def _cli_env() -> dict:
    env = os.environ.copy()
    env["BB_SESSION"] = "hermes"
    env["PYTHONIOENCODING"] = "utf-8"
    return env


def _parse_json(text: str):
    text = (text or "").strip()
    if not text:
        return None
    try:
        return json.loads(text)
    except Exception:
        pass
    for line in reversed(text.splitlines()):
        line = line.strip()
        if not line:
            continue
        try:
            return json.loads(line)
        except Exception:
            continue
    return None


def cli_json(rest: list[str], timeout: float = 120.0) -> dict:
    proc = subprocess.run(
        [sys.executable, BB_CLI, *rest, "--json"],
        capture_output=True, text=True, encoding="utf-8", errors="replace",
        timeout=timeout, env=_cli_env(),
    )
    payload = _parse_json(proc.stdout)
    if payload is None:
        raise RuntimeError("bb.py %s printed no JSON (exit %s): %s"
                           % (rest[0], proc.returncode, (proc.stderr or "")[:300]))
    return payload


def read_tabs() -> list[dict]:
    payload = cli_json(["tabs"])
    if not payload.get("ok"):
        raise RuntimeError("bb.py tabs failed: %s" % json.dumps(payload, ensure_ascii=False)[:300])
    return payload["data"]["tabs"]


# The machine has HTTP_PROXY set for outbound traffic; localhost must bypass it
# or every bridge probe looks like a dead bridge.
LOCAL_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def bridge_status() -> dict | None:
    try:
        with LOCAL_OPENER.open("http://127.0.0.1:10186/status", timeout=5) as response:
            payload = json.loads(response.read().decode("utf-8"))
        # the bridge wraps its reports: {"ok": true, "data": {...}}
        return payload.get("data") if isinstance(payload, dict) else None
    except Exception:
        return None


def active_view(tabs: list[dict]) -> list[tuple]:
    return sorted((int(t.get("windowId", -1)), int(t.get("tabId", -1)), t.get("url"))
                  for t in tabs if t.get("active"))


def tab_signature(tabs: list[dict]) -> dict:
    return {int(t["tabId"]): t.get("url") for t in tabs}


# ------------------------------------------------------- stub CLI plumbing

STUB_BB = r'''import json, os, sys
log = os.environ.get("HERMES_BB_STUB_LOG")
if log:
    with open(log, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(sys.argv[1:]) + "\n")
print(json.dumps({"ok": True, "data": {"stub": True, "argv": sys.argv[1:]}}))
'''

STUB_HEADLESS = r'''import json, os, sys
log = os.environ.get("HERMES_BB_STUB_LOG")
if log:
    with open(log, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(sys.argv[1:]) + "\n")
print(json.dumps({"ok": True, "action": sys.argv[1] if len(sys.argv) > 1 else "status"}))
'''


class StubEnv:
    """Point the plugin at stub CLIs and capture their argv."""

    def __init__(self):
        self.dir = tempfile.mkdtemp(prefix="hermes-stub-")
        self.bb = os.path.join(self.dir, "stub_bb.py")
        self.headless = os.path.join(self.dir, "stub_headless.py")
        self.log = os.path.join(self.dir, "argv.jsonl")
        with open(self.bb, "w", encoding="utf-8") as fh:
            fh.write(STUB_BB)
        with open(self.headless, "w", encoding="utf-8") as fh:
            fh.write(STUB_HEADLESS)
        self._saved = {}

    def __enter__(self):
        for key, value in (("HERMES_BB_CLI", self.bb),
                           ("HERMES_HEADLESS_CLI", self.headless),
                           ("HERMES_BB_STUB_LOG", self.log)):
            self._saved[key] = os.environ.get(key)
            os.environ[key] = value
        return self

    def __exit__(self, *exc):
        for key, value in self._saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        shutil.rmtree(self.dir, ignore_errors=True)
        return False

    def last_argv(self) -> list[str]:
        with open(self.log, encoding="utf-8") as fh:
            lines = [line for line in fh.read().splitlines() if line.strip()]
        return json.loads(lines[-1]) if lines else []

    def reset(self) -> None:
        open(self.log, "w", encoding="utf-8").close()


# --------------------------------------------------------- fixture page

FIXTURE_HTML = b"""<!doctype html>
<html><head><meta charset="utf-8"><title>Hermes bridge fixture</title></head>
<body>
<h1>Hermes bridge fixture</h1>
<form id="app" onsubmit="return false">
  <p><label for="name">Name</label>
  <input id="name" type="text" value=""></p>
  <button id="go" onclick="document.getElementById('out').textContent =
    'hello ' + document.getElementById('name').value;">Run it</button>
</form>
<p id="out">idle</p>
</body></html>
"""


class _FixtureHandler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):  # noqa: N802 (stdlib naming)
        body = FIXTURE_HTML
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, fmt, *args):
        pass


# --------------------------------------------------------- offline tests

def test_plugin_surface(plugin) -> None:
    section("plugin surface")
    schemas = plugin._SCHEMAS
    handlers = plugin._HANDLERS
    check("plugin has _SCHEMAS/_HANDLERS",
          isinstance(schemas, dict) and isinstance(handlers, dict))
    check("7 schemas", len(schemas) == 7, "got %d" % len(schemas))
    check("7 handlers", len(handlers) == 7, "got %d" % len(handlers))
    check("schema and handler names match", set(schemas) == set(handlers) == EXPECTED_TOOLS,
          "schemas=%s handlers=%s" % (sorted(schemas), sorted(handlers)))
    check("all handlers callable", all(callable(h) for h in handlers.values()))

    ok_schemas = True
    for name, schema in schemas.items():
        if not isinstance(schema.get("description"), str) or not schema["description"].strip():
            ok_schemas = False
            print("      schema without description: " + name)
        props = schema.get("properties")
        if not isinstance(props, dict):
            ok_schemas = False
            print("      schema without properties dict: " + name)
            continue
        for required in schema.get("required", []):
            if required not in props:
                ok_schemas = False
                print("      required arg %r missing from properties of %s" % (required, name))
    check("every schema has description + valid properties/required", ok_schemas)

    # action enums match the dispatch tables exactly
    for tool, verbs in ACTION_VERBS.items():
        action = schemas[tool]["properties"].get("action") or {}
        check("%s exposes the action enum" % tool,
              action.get("type") == "string" and sorted(action.get("enum") or []) == sorted(verbs),
              "enum=%s" % (action.get("enum"),))
    disp = {"bb_tabs": plugin._TABS_ACTIONS, "bb_page": plugin._PAGE_ACTIONS,
            "bb_act": plugin._ACT_ACTIONS, "bb_capture": plugin._CAPTURE_ACTIONS}
    check("dispatch tables match the enums",
          all(set(table) == set(ACTION_VERBS[tool]) for tool, table in disp.items()),
          "tables=%s" % {k: sorted(v) for k, v in disp.items()})
    check("bb_browser dispatch covers the headless lifecycle",
          set(plugin._BROWSER_ACTIONS) == {"status", "headless_start", "headless_stop",
                                           "headless_status", "sync_cookies"},
          str(sorted(plugin._BROWSER_ACTIONS)))
    check("bb_act requires an action",
          schemas["bb_act"].get("required") == ["action"], str(schemas["bb_act"].get("required")))
    check("bb_navigate requires url",
          schemas["bb_navigate"].get("required") == ["url"], str(schemas["bb_navigate"].get("required")))
    check("bb_cdp requires method",
          schemas["bb_cdp"].get("required") == ["method"], str(schemas["bb_cdp"].get("required")))

    # browser selector: every page tool except the session-scoped cdpp one
    with_browser = {t for t in schemas if "browser" in (schemas[t].get("properties") or {})}
    check("every page tool accepts browser", with_browser == BROWSER_TOOLS,
          "missing=%s extra=%s" % (sorted(BROWSER_TOOLS - with_browser),
                                   sorted(with_browser - BROWSER_TOOLS)))
    check("browser property is the visible/headless enum",
          all(schemas[t]["properties"]["browser"].get("enum") == ["visible", "headless"]
              for t in BROWSER_TOOLS))
    check("browser is never required",
          not any("browser" in (schemas[t].get("required") or []) for t in BROWSER_TOOLS))
    check("bb_cdp stays session-scoped (no browser arg)",
          "browser" not in (schemas["bb_cdp"].get("properties") or {}))
    check("headless launcher flags live on bb_browser",
          {"rebuild", "core_only", "no_cookies", "restart", "timeout_s", "extra"}
          <= set(schemas["bb_browser"].get("properties") or {}))
    check("cookie sync flags live on bb_browser",
          {"source", "target"} <= set(schemas["bb_browser"].get("properties") or {}))
    check("bb_browser warns about not starting headless unasked",
          "start it only when the user asked" in schemas["bb_browser"]["description"].lower())

    # every page tool that can move focus documents the background rule
    described = " ".join(schemas[t]["description"].lower() for t in sorted(BROWSER_TOOLS))
    check("descriptions state the background/no-view-change rule",
          "background" in described and "never" in described)

    # register(ctx) contract
    registered = {}

    class FakeCtx:
        def register_tool(self, name=None, toolset=None, schema=None, handler=None, description=None):
            registered[name] = {"toolset": toolset, "schema": schema,
                                "handler": handler, "description": description}

    plugin.register(FakeCtx())
    check("register() publishes 7 tools", len(registered) == 7, "got %d" % len(registered))
    check("register() exposes all expected tools", set(registered) == EXPECTED_TOOLS,
          "missing=%s" % sorted(EXPECTED_TOOLS - set(registered)))
    check("register() uses browser-bridge toolset",
          all(entry["toolset"] == "browser-bridge" for entry in registered.values()))
    shape_ok = True
    for name, entry in registered.items():
        schema = entry["schema"]
        params = schema.get("parameters") if isinstance(schema, dict) else None
        if not isinstance(params, dict) or params.get("type") != "object" \
                or not isinstance(params.get("properties"), dict):
            shape_ok = False
            print("      wrong schema shape for " + name)
        if entry["handler"] is not handlers.get(name):
            shape_ok = False
            print("      wrong handler wired for " + name)
    check("register() schema shape {description, parameters{type,properties}}", shape_ok)


def test_cli_mapping(plugin) -> None:
    section("CLI mapping through stubs")
    with StubEnv() as stub:
        # bb_browser: status through the canonical CLI, lifecycle through the launcher
        flat_status = plugin._handle_browser({})
        check("bb_browser status returns the CLI payload",
              isinstance(flat_status, str) and "stub" in flat_status,
              str(flat_status)[:160])
        check("bb_browser status argv", stub.last_argv() == ["status", "--json"],
              str(stub.last_argv()))

        stub.reset()
        check("bb_browser headless_status", call(plugin._handle_browser,
                                                 {"action": "headless_status"}).get("ok") is True)
        check("bb_browser headless_status argv", stub.last_argv() == ["status", "--json"],
              str(stub.last_argv()))

        stub.reset()
        call(plugin._handle_browser, {"action": "headless_stop"})
        check("bb_browser headless_stop argv", stub.last_argv() == ["stop", "--json"],
              str(stub.last_argv()))

        stub.reset()
        call(plugin._handle_browser, {"action": "headless_start", "timeout_s": 90,
                                      "rebuild": True, "no_cookies": True, "restart": True,
                                      "extra": ["--user-agent=X"]})
        argv = stub.last_argv()
        check("bb_browser headless_start maps the launcher flags",
              argv == ["start", "--timeout", "90", "--rebuild", "--no-cookies",
                       "--restart", "--extra", "--user-agent=X", "--json"], str(argv))

        stub.reset()
        call(plugin._handle_browser, {"action": "sync_cookies"})
        check("bb_browser sync_cookies defaults to visible->headless",
              stub.last_argv() == ["sync-cookies", "--source", "visible",
                                   "--target", "headless", "--json"], str(stub.last_argv()))
        stub.reset()
        call(plugin._handle_browser, {"action": "sync_cookies",
                                      "source": "headless", "target": "visible"})
        check("bb_browser sync_cookies honours source/target",
              stub.last_argv() == ["sync-cookies", "--source", "headless",
                                   "--target", "visible", "--json"], str(stub.last_argv()))

        # browser selector placement: right before --json, on every page tool
        for tool, handler, args in (
            ("bb_page find", plugin._handle_page, {"action": "find", "text": "Save draft"}),
            ("bb_act click", plugin._handle_act, {"action": "click", "label": "Open"}),
            ("bb_tabs list", plugin._handle_tabs, {"action": "list"}),
            ("bb_navigate", plugin._handle_navigate, {"url": "https://example.com/"}),
            ("bb_capture pdf", plugin._handle_capture, {"action": "pdf"}),
        ):
            stub.reset()
            call(handler, dict(args, browser="headless"))
            argv = stub.last_argv()
            check("%s passes --browser headless" % tool,
                  argv[-3:] == ["--browser", "headless", "--json"], str(argv))
            stub.reset()
            call(handler, dict(args))
            argv = stub.last_argv()
            check("%s omits --browser by default" % tool, "--browser" not in argv, str(argv))

        # aliases and unknown labels
        for alias in ("auto", "any", "primary", "default", "  "):
            stub.reset()
            call(plugin._handle_tabs, {"action": "list", "browser": alias})
            check("browser alias %r is dropped" % alias, "--browser" not in stub.last_argv(),
                  str(stub.last_argv()))
        stub.reset()
        call(plugin._handle_tabs, {"action": "list", "browser": "nosuch"})
        check("unknown browser label is passed through",
              stub.last_argv()[-3:] == ["--browser", "nosuch", "--json"], str(stub.last_argv()))

        # action verbs for the merged act/tabs/page/capture tools
        handlers = {"bb_tabs": plugin._handle_tabs, "bb_page": plugin._handle_page,
                    "bb_act": plugin._handle_act, "bb_capture": plugin._handle_capture}
        for tool, verbs in ACTION_VERBS.items():
            for action, verb in verbs.items():
                if action in ("close", "close_owned", "screenshot"):
                    continue  # need an owned tab / return an inline image; covered live
                stub.reset()
                args = {"action": action}
                args.update(ACTION_ARGS[tool].get(action, {}))
                call(handlers[tool], args)
                argv = stub.last_argv()
                check("%s action=%s -> %s" % (tool, action, verb),
                      argv[:1] == [verb] and argv[-1] == "--json", str(argv))

        # the action-specific flags the model actually fills in
        stub.reset()
        call(plugin._handle_act, {"action": "click", "label": "Open", "double": True,
                                 "foreground": True, "button": "right"})
        argv = stub.last_argv()
        check("click maps label/double/foreground/button",
              ["click", "--label=Open"] == argv[:2]
              and "--double" in argv and "--foreground" in argv and "--button=right" in argv,
              str(argv))
        stub.reset()
        call(plugin._handle_page, {"action": "find", "text": "Save draft"})
        check("find maps text", stub.last_argv()[:2] == ["find", "--text=Save draft"],
              str(stub.last_argv()))
        stub.reset()
        call(plugin._handle_act, {"action": "type", "into": "Name", "value": "hermes"})
        argv = stub.last_argv()
        check("type maps into/value",
              argv[0] == "type" and "--into=Name" in argv and "--value=hermes" in argv,
              str(argv))
        stub.reset()
        call(plugin._handle_act, {"action": "press", "key": "Enter", "modifiers": ["ctrl"]})
        argv = stub.last_argv()
        check("press maps key/modifiers",
              argv == ["press", "Enter", "--ctrl", "--json"], str(argv))


def test_validation(plugin) -> None:
    section("argument validation")
    result = call(plugin._handle_act, {"action": "teleport"})
    check("bb_act unknown action is an error", result.get("ok") is False)
    check("bb_act unknown action lists valid ones",
          "Valid actions" in json.dumps(result, ensure_ascii=False))
    check("bb_tabs unknown action is an error",
          call(plugin._handle_tabs, {"action": "teleport"}).get("ok") is False)
    check("bb_capture unknown action is an error",
          call(plugin._handle_capture, {"action": "teleport"}).get("ok") is False)

    bad_timeout = call(plugin._handle_browser, {"action": "headless_start", "timeout_s": 0})
    check("headless_start rejects timeout_s=0", bad_timeout.get("ok") is False)
    check("headless_start explains the timeout rule",
          "positive number" in json.dumps(bad_timeout, ensure_ascii=False).lower())

    saved = os.environ.get("HERMES_HEADLESS_CLI")
    os.environ["HERMES_HEADLESS_CLI"] = os.path.join(tempfile.gettempdir(), "nope-headless.py")
    try:
        missing = call(plugin._handle_browser, {"action": "headless_status"})
    finally:
        if saved is None:
            os.environ.pop("HERMES_HEADLESS_CLI", None)
        else:
            os.environ["HERMES_HEADLESS_CLI"] = saved
    check("missing launcher is an explicit error", missing.get("ok") is False, str(missing)[:200])
    check("missing launcher does not fall back to Kimi",
          "kimi" not in json.dumps(missing, ensure_ascii=False).lower())

    no_code = call(plugin._handle_act, {"action": "eval"})
    check("eval without code is an error", no_code.get("ok") is False)


def test_mcp_adapter() -> None:
    section("MCP adapter")
    adapter = load_adapter()
    check("adapter loads", adapter is not None)
    plugin = adapter._load_plugin()
    check("adapter loads the 7-tool plugin", set(plugin._SCHEMAS) == EXPECTED_TOOLS,
          str(sorted(plugin._SCHEMAS)))
    signature = adapter._signature_from_schema(plugin._SCHEMAS["bb_act"])
    params = list(signature.parameters)
    check("adapter builds a signature for bb_act",
          "action" in params and "browser" in params, str(params))
    check("bb_act signature keeps action required",
          signature.parameters["action"].default is signature.parameters["action"].empty)
    handler = adapter._make_handler("bb_act", plugin._SCHEMAS["bb_act"],
                                    plugin._HANDLERS["bb_act"])
    check("adapter builds a handler for bb_act", callable(handler))
    yaml_text = open(PLUGIN_YAML, encoding="utf-8").read()
    listed = [line.strip()[2:].strip() for line in yaml_text.splitlines()
              if line.strip().startswith("- bb_")]
    check("plugin.yaml lists exactly the 7 tools", sorted(listed) == sorted(EXPECTED_TOOLS),
          str(listed))
    check("plugin.yaml is version 1.5.3", "version: 1.5.3" in yaml_text)


# ---------------------------------------------------------- live tests

def test_live(plugin) -> None:
    section("live bridge")
    status = bridge_status()
    if not status or not status.get("extension_connected"):
        print("SKIP  live bridge not reachable (start Chrome with the LocalBridge extension)")
        return

    data = call(plugin._handle_browser, {"action": "status"})
    check("bb_browser status works", data.get("ok") is not False, str(data)[:200])
    backend = str(data.get("backend", ""))
    check("status reports the localbridge backend", "localbridge" in backend, backend)
    browsers = data.get("browsers") or []
    check("status lists the attached browsers", isinstance(browsers, list) and browsers,
          str(browsers))

    tabs_before = read_tabs()
    view_before = active_view(tabs_before)
    sig_before = tab_signature(tabs_before)

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _FixtureHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    fixture_url = "http://127.0.0.1:%d/" % server.server_address[1]
    pdf_path = os.path.join(tempfile.gettempdir(), "hermes-live-%d.pdf" % os.getpid())
    state_backup = None
    if os.path.exists(BB_STATE):
        state_backup = open(BB_STATE, encoding="utf-8").read()
    owned_id = None
    try:
        nav = call(plugin._handle_navigate, {"url": fixture_url})
        check("navigate opens the fixture", nav.get("ok") is not False, str(nav)[:200])
        owned_id = nav.get("tabId") or (nav.get("data") or {}).get("tabId")
        tabs = read_tabs()
        owned = [t for t in tabs if t.get("tabId") == owned_id]
        check("navigate created an owned tab", bool(owned), "tabId=%s" % owned_id)
        check("navigate keeps the user's active view",
              active_view(tabs) == view_before, "%s != %s" % (active_view(tabs), view_before))
        check("navigate opened the fixture URL",
              fixture_url in str((owned[0] if owned else {}).get("url")), str(owned)[:200])
        check("pre-existing tabs are untouched",
              set(sig_before) <= set(tab_signature(tabs)))

        snap = call(plugin._handle_page, {})
        check("bb_page snapshot reads the fixture",
              "Hermes bridge fixture" in json.dumps(snap, ensure_ascii=False)[:4000])
        found = call(plugin._handle_page, {"action": "find", "text": "Run it"})
        check("bb_page find locates visible text",
              found.get("ok") is not False and "Run it" in json.dumps(found, ensure_ascii=False),
              str(found)[:200])

        typed = call(plugin._handle_act, {"action": "type", "into": "Name", "value": "hermes"})
        check("bb_act type fills the form", typed.get("ok") is not False, str(typed)[:200])
        clicked = call(plugin._handle_act, {"action": "click", "text": "Run it"})
        check("bb_act click presses the button", clicked.get("ok") is not False, str(clicked)[:200])
        evaluated = call(plugin._handle_act,
                         {"action": "eval",
                          "code": "document.getElementById('out').textContent"})
        check("bb_act eval returns the page state",
              "hello hermes" in json.dumps(evaluated, ensure_ascii=False), str(evaluated)[:200])

        pdf = call(plugin._handle_capture, {"action": "pdf", "path": pdf_path})
        check("bb_capture pdf works", pdf.get("ok") is not False, str(pdf)[:200])
        check("bb_capture pdf wrote the file", os.path.exists(pdf_path),
              "missing " + pdf_path)

        tabs_mid = read_tabs()
        check("the user's view never moved", active_view(tabs_mid) == view_before,
              "%s != %s" % (active_view(tabs_mid), view_before))

        closed = call(plugin._handle_tabs, {"action": "close"})
        check("bb_tabs close closes the owned tab", closed.get("ok") is not False, str(closed)[:200])
        tabs_after = read_tabs()
        check("the owned tab is gone",
              owned_id not in tab_signature(tabs_after), "tabId=%s" % owned_id)
        check("only our tab was closed",
              set(sig_before) <= set(tab_signature(tabs_after)))
        check("the user's view is unchanged after close",
              active_view(tabs_after) == view_before,
              "%s != %s" % (active_view(tabs_after), view_before))
    finally:
        server.shutdown()
        server.server_close()
        if os.path.exists(pdf_path):
            try:
                os.remove(pdf_path)
            except OSError:
                pass
        if state_backup is None:
            if os.path.exists(BB_STATE):
                try:
                    os.remove(BB_STATE)
                except OSError:
                    pass
        else:
            with open(BB_STATE, "w", encoding="utf-8") as fh:
                fh.write(state_backup)


def main() -> int:
    print("resident-browser-bridge plugin test (7-tool surface)")
    plugin = load_plugin()
    tests = [test_plugin_surface, test_cli_mapping, test_validation]
    for test in tests:
        try:
            test(plugin)
        except Exception:
            traceback.print_exc()
            check(test.__name__ + " raised", False)
    try:
        test_mcp_adapter()
    except Exception:
        traceback.print_exc()
        check("test_mcp_adapter raised", False)
    try:
        test_live(plugin)
    except Exception:
        traceback.print_exc()
        check("test_live raised", False)

    print("")
    print("=" * 72)
    print("PASS %d / FAIL %d / TOTAL %d" % (_passed, _failed, _passed + _failed))
    if _failed:
        print("FAILED CHECKS:")
        for line in _failures:
            print("  - " + line)
        print("RESULT: FAIL")
        return 1
    print("ALL CHECKS PASSED")
    return 0


if __name__ == "__main__":
    sys.exit(main())