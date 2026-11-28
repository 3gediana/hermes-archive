"""resident-browser-bridge -- Hermes tools for the user's real logged-in Chrome.

LocalBridge-first: every bb_* tool delegates to the canonical CLI
`C:\\Users\\sans\\.agents\\skills\\browser-bridge\\bb.py`, run as
`python bb.py <cmd> --json` with BB_SESSION=hermes (env merged from
os.environ), so this plugin stays a thin adapter over a single source of truth.
That CLI drives the user's own bridge (<DATA_ROOT> Python server on
127.0.0.1:10186 + unpacked MV3 extension already loaded in their real Chrome
profile). When the CLI is missing or the call itself fails, the legacy Kimi
WebBridge daemon (http://127.0.0.1:10086) is used instead.

Behaviour contract, identical to bb.py:

* no tab groups and no per-tab authorization: any open tab is operable;
* an agent holds ONE tab unless it asks for more: a bare navigate navigates this
  session's working tab in place (creating it on first use), so repeated
  navigation replaces the agent's own page instead of stacking hidden tabs, and
  a tab the user opened is never touched -- pass new_tab=true to open an extra
  tab, or tab_id to take over one specific tab;
* no tool changes which tab the user is viewing unless the caller explicitly
  passes activate=true (or bb_tabs action=select active=true); capturing a background
  tab restores the previously active tab.

Addressing contract (LocalBridge v0.2, "visible = clickable"):

* address an element the way the user points at it: its visible text first,
  then the form label, then placeholder / role+name, and only then a CSS
  selector or an @eN ref;
* tools are grouped by job and pick their operation with `action`:
  bb_browser (status / headless lifecycle / cookie sync), bb_tabs (list /
  select / close / close_owned), bb_page (snapshot / find), bb_act (click,
  type, fill, press, hover, check, uncheck, select, date, form, wait, eval),
  bb_capture (screenshot / pdf), plus bb_navigate and bb_cdp;
* every page tool runs in the background and never moves the user's view;
  bb_act action=click foreground=true is the only opt-in for a brief
  foreground click (the target flashes, then the previously active tab is
  restored).

Browser selection (<DATA_ROOT>):

* two Chromes can be attached at once: the user's visible one and a silent
  headless one that shares the same logins. Every tab-driving tool takes an
  optional `browser` argument ("visible" by default, or "headless"), forwarded
  to the CLI as `--browser`, so one tool set can drive either without mixing
  the two up (tab ids are only unique inside one browser);
* bb_browser action=headless_start / headless_stop / headless_status /
  sync_cookies own the headless browser: it clones the extension registration
  from the real profile, flips developer mode on over CDP, and copies cookies
  from the visible browser into it (nothing is ever written back);
* do not start the headless browser unless the user explicitly asked for
  silent/background work -- it is meant for scheduled jobs, not for normal
  requests.
"""
from __future__ import annotations

import base64
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request

DEFAULT_SESSION = "hermes"

# ---------------------------------------------------------------- CLI adapter
# Canonical client-of-record. <USER_HOME>\.zcode\tools\bb.py is a forwarder
# kept for older installs; HERMES_BB_CLI overrides both (the regression test
# uses it to prove the Kimi fallback path without removing the CLI).
BB_CLI_CANONICAL = r"<USER_HOME>\.agents\skills\browser-bridge\bb.py"
BB_CLI_LEGACY = r"<USER_HOME>\.zcode\tools\bb.py"
BB_CLI_ENV = "HERMES_BB_CLI"
BB_STATE_DIR = r"<USER_HOME>\.agents\bb_state"

# The headless browser ("no window, same logins") is owned by this launcher; it
# also speaks one-line JSON with --json so the adapter never scrapes text.
HEADLESS_CLI = r"<DATA_ROOT>"
HEADLESS_CLI_ENV = "HERMES_HEADLESS_CLI"
_HEADLESS_TIMEOUT = 240.0
# bb.py names its session state file `<session>@<browser>.json` when --browser is
# used; mirror that rule so bb_tabs action=close checks the right browser's working tab.
_BB_SESSION_SAFE_RE = re.compile(r"[^A-Za-z0-9._-]+")
_BROWSER_ALIASES = ("", "auto", "any", "primary", "default")
# Set while one tool call runs: the bridge refuses to act on a tab this
# session did not open unless the caller says so explicitly.
_ALLOW_USER_TAB = False
# Set while one tool call runs: switching the tab/window the user is looking at
# is off unless the caller says the user asked for it.
_ALLOW_USER_VIEW = False

_BB_CLI_TIMEOUT = 90.0
# Screenshot capture / PDF printing can legitimately take a minute or more:
# give the subprocess a generous budget and raise bb.py's own tool timeout as
# well (the LocalBridge server caps it at 120s).
_BB_CLI_ARTIFACT_TIMEOUT = 150.0
_BB_CLI_TOOL_TIMEOUT = "120"

# ------------------------------------------------- legacy Kimi daemon fallback
DAEMON_URL = "http://127.0.0.1:10086/command"
DAEMON_BIN = r"<USER_HOME>\.kimi-webbridge\bin\kimi-webbridge.exe"
_DAEMON_HTTP_TIMEOUT = 3.0
_TOOL_TIMEOUT = 60.0
# Screenshot capture inside the daemon/extension can legitimately take ~60s
# when Chrome is idle/backgrounded (measured 2026-09-17), so it keeps its own
# generous budget on the fallback path.
_SCREENSHOT_TIMEOUT = 150.0
# Cap for the inline image attached to context (mirrors hermes vision budget:
# ~256KB keeps a 1568px screenshot cheap under every provider's per-image cap).
_INLINE_IMAGE_MAX_BYTES = 256 * 1024
_INLINE_IMAGE_MAX_SIDE = 1568
CHROME_EXE = r"C:\Program Files\Google\Chrome\Application\chrome.exe"


# ------------------------------------------------------------- CLI plumbing

def _bb_cli_path() -> str | None:
    """Path of the bb.py CLI to delegate to, or None when it is not installed."""
    override = (os.environ.get(BB_CLI_ENV) or "").strip()
    if override:
        return override if os.path.isfile(override) else None
    for candidate in (BB_CLI_CANONICAL, BB_CLI_LEGACY):
        if os.path.isfile(candidate):
            return candidate
    return None


def _headless_cli_path() -> str | None:
    """Path of headless_bridge.py, or None when it is not installed."""
    override = (os.environ.get(HEADLESS_CLI_ENV) or "").strip()
    if override:
        return override if os.path.isfile(override) else None
    return HEADLESS_CLI if os.path.isfile(HEADLESS_CLI) else None


def _browser_label(args: dict) -> str | None:
    """Normalized `browser` tool argument, or None for "whichever is primary".

    "visible" and "headless" are the labels the bundled launcher creates; any
    other value is passed through so the bridge itself answers with
    `browser 'x' is not connected (connected browsers: ...)` instead of this
    adapter silently driving a different browser than the caller asked for.
    """
    raw = args.get("browser")
    if not isinstance(raw, str):
        return None
    text = raw.strip().lower()
    if text in _BROWSER_ALIASES:
        return None
    if text == "visible":
        # Explicit "visible" is meaningful: it must not fall through to a
        # headless connection that happens to be primary.
        return "visible"
    return text


def _parse_cli_stdout(stdout: str) -> dict | None:
    """Parse a bb.py --json payload; tolerate a stray log line before it."""
    text = (stdout or "").strip()
    if not text:
        return None
    try:
        value = json.loads(text)
        return value if isinstance(value, dict) else None
    except Exception:
        pass
    for line in reversed(text.splitlines()):
        line = line.strip()
        if not line or line[0] not in "{[":
            continue
        try:
            value = json.loads(line)
        except Exception:
            continue
        if isinstance(value, dict):
            return value
    return None


def _run_bb_cli(rest: list[str], timeout: float,
                browser: str | None = None) -> tuple[dict | None, str | None]:
    """Run `python bb.py <rest...> [--browser X] --json` with BB_SESSION=hermes.

    `browser` selects which attached Chrome the command goes to ("visible" or
    "headless"; None = the primary one). bb.py takes it as a global flag, so it
    is appended after the command's own arguments.

    Returns (payload, cli_error). A payload is a real answer from the bridge
    (success envelope, error envelope, or bb.py status JSON) and is never
    retried on another backend. cli_error is only set when the CLI could not be
    used at all (missing binary, crashed, timeout) -- that is when the caller
    falls back to the legacy Kimi daemon.
    """
    cli = _bb_cli_path()
    if not cli:
        reason = (f"{BB_CLI_ENV} points at a missing file"
                  if os.environ.get(BB_CLI_ENV) else "bb.py not found")
        return None, reason
    env = os.environ.copy()
    env["BB_SESSION"] = DEFAULT_SESSION
    env["PYTHONIOENCODING"] = "utf-8"
    cmd = [sys.executable or "python", cli, *rest]
    if browser:
        cmd += ["--browser", browser]
    global _ALLOW_USER_TAB, _ALLOW_USER_VIEW
    if _ALLOW_USER_TAB:
        cmd.append("--allow-user-tab")
        _ALLOW_USER_TAB = False
    if _ALLOW_USER_VIEW:
        cmd.append("--allow-user-view")
        _ALLOW_USER_VIEW = False
    cmd.append("--json")
    kwargs = {
        "capture_output": True,
        "text": True,
        "encoding": "utf-8",
        "errors": "replace",
        "timeout": timeout,
        "env": env,
    }
    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    if creationflags and os.name == "nt":
        kwargs["creationflags"] = creationflags
    try:
        proc = subprocess.run(cmd, **kwargs)
    except subprocess.TimeoutExpired:
        return None, f"bb.py {rest[0]} timed out after {timeout:.0f}s"
    except OSError as exc:
        return None, f"bb.py could not be started: {exc}"
    payload = _parse_cli_stdout(proc.stdout or "")
    if payload is not None:
        return payload, None
    stderr_lines = [ln.strip() for ln in (proc.stderr or "").splitlines() if ln.strip()]
    detail = stderr_lines[-1][:200] if stderr_lines else ""
    return None, f"bb.py exited {proc.returncode} without JSON: {detail}"


def _format_payload(payload: dict, flat: bool = False) -> str:
    """Turn a bb.py payload into the compact JSON string a tool returns.

    Non-status commands print the LocalBridge envelope {"ok":true,"data":...};
    `status` prints a flat object. Envelope data is forwarded as-is (the model
    wants the snapshot/tab data, not the transport wrapper), and errors are
    normalized to {"ok": false, "error": message}.
    """
    if flat:
        return json.dumps(payload, ensure_ascii=False, default=str)
    if payload.get("ok", True):
        data = payload.get("data", payload)
        return json.dumps(data, ensure_ascii=False, default=str)
    error = payload.get("error")
    result: dict = {"ok": False}
    if isinstance(error, dict):
        result["error"] = error.get("message") or str(error)
        if error.get("code"):
            result["code"] = error["code"]
    else:
        result["error"] = str(error) if error is not None else "unknown error"
    return json.dumps(result, ensure_ascii=False, default=str)


def _annotate_fallback(text: str, cli_error: str | None) -> str:
    """Mark a Kimi-daemon result so the model can tell which backend answered."""
    try:
        value = json.loads(text)
    except Exception:
        return text
    if isinstance(value, dict):
        value.setdefault("backend", "kimi")
        value.setdefault("fallback", "kimi-daemon")
        if cli_error:
            value.setdefault("cli_error", cli_error)
    return json.dumps(value, ensure_ascii=False, default=str)


def _via_cli(rest: list[str], action: str, fallback_args: dict | None,
             browser: str | None = None) -> str:
    """CLI first; legacy daemon only when the CLI is missing or crashed."""
    payload, cli_error = _run_bb_cli(rest, _BB_CLI_TIMEOUT, browser)
    if payload is not None:
        return _format_payload(payload)
    resp = _call(action, fallback_args)
    return _annotate_fallback(_result(resp), cli_error)


def _bb_state_current(browser: str | None = None) -> int | None:
    """Current tab id recorded by bb.py for the hermes session, if any.

    bb.py keys its state file by `<session>@<browser>` when --browser is used,
    because tab ids are only unique inside one browser: the headless working
    tab must never be confused with the visible one.
    """
    name = _BB_SESSION_SAFE_RE.sub("_", DEFAULT_SESSION).strip("._") or "default"
    if browser:
        label = _BB_SESSION_SAFE_RE.sub("_", browser).strip("._")
        if label:
            name += "@" + label
    path = os.path.join(BB_STATE_DIR, name + ".json")
    try:
        with open(path, "r", encoding="utf-8") as fh:
            state = json.load(fh)
    except Exception:
        return None
    current = state.get("current") if isinstance(state, dict) else None
    if isinstance(current, int) and not isinstance(current, bool):
        return current
    return None


def _build_navigate_args(args: dict) -> list[str]:
    """Map bb_navigate arguments onto `bb.py goto` flags (pure, unit tested)."""
    rest = ["goto", str(args["url"])]
    tab_id = args.get("tab_id")
    if tab_id is not None:
        rest += ["--tab", str(int(tab_id))]
    if args.get("new_tab"):
        rest.append("--new-tab")
    # `active` is the legacy Kimi-session alias for `activate`.
    if args.get("activate") or args.get("active"):
        rest.append("--activate")
    group_title = args.get("group_title")
    if group_title:
        rest += ["--group", str(group_title)]
    return rest


def _coerce_int(value) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str):
        text = value.strip()
        if text.lstrip("+").isdigit():
            return int(text)
    return None


def _abs_path(path: str) -> str:
    return os.path.abspath(os.path.expanduser(str(path)))


def _artifact_path(ext: str) -> str:
    """Known, unique path for a screenshot/PDF bb.py should write."""
    folder = os.path.join(tempfile.gettempdir(), "hermes-bb")
    try:
        os.makedirs(folder, exist_ok=True)
    except OSError:
        folder = tempfile.gettempdir()
    stamp = time.strftime("%Y%m%dT%H%M%S", time.gmtime())
    return os.path.join(folder, f"bb_{stamp}_{int(time.time() * 1000) % 1000:03d}.{ext}")


def _jpeg_quality(value) -> int:
    try:
        quality = int(value)
    except (TypeError, ValueError):
        return 80
    return max(0, min(100, quality))


def _convert_copy_to_jpeg(path: str, quality: int) -> str:
    """bb.py always writes PNG; convert the saved copy when JPEG is asked."""
    if not path.lower().endswith(".png"):
        target = path
    else:
        target = path[:-4] + ".jpg"
    try:
        import io
        from PIL import Image
        with Image.open(path) as img:
            img.load()
            rgb = img.convert("RGB")
        rgb.save(target, format="JPEG", quality=quality)
    except Exception:
        return path
    if target != path:
        try:
            os.remove(path)
        except OSError:
            pass
    return target


# ------------------------------------------------- legacy daemon (fallback)

def _daemon_up() -> bool:
    # Direct socket probe: the daemon doesn't expose /health (that call always
    # 404'd, wasting an HTTP round-trip before falling back to the probe).
    import socket
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.settimeout(_DAEMON_HTTP_TIMEOUT)
    try:
        s.connect(("127.0.0.1", 10086))
        return True
    except Exception:
        return False
    finally:
        s.close()


def _start_daemon() -> None:
    if os.path.exists(DAEMON_BIN):
        try:
            subprocess.Popen(
                [DAEMON_BIN, "start"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                creationflags=subprocess.CREATE_NO_WINDOW,
                close_fds=True,
            )
        except Exception:
            pass
    # wait up to 8s for the daemon to accept connections
    for _ in range(16):
        if _daemon_up():
            return
        time.sleep(0.5)


def _chrome_running() -> bool:
    try:
        out = subprocess.run(
            ["tasklist", "/FI", "IMAGENAME eq chrome.exe"],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=15,
        )
        return "chrome.exe" in (out.stdout or "")
    except Exception:
        return False


def _probe_extension(timeout: float = 8.0) -> bool:
    """True when the daemon can actually reach a connected extension.

    No self-heal here (avoid recursion): a 502 "no extension connected" from
    the daemon means the extension is not registered yet; HTTP 200 means it is.
    """
    try:
        body = json.dumps({"action": "list_tabs", "args": {}, "session": DEFAULT_SESSION}).encode("utf-8")
        req = urllib.request.Request(DAEMON_URL, data=body, headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status == 200
    except Exception:
        return False


def _ensure_chrome(timeout: float = 30.0) -> bool:
    """Start the user's real Chrome (extension host) and poll until the
    extension is actually connected -- not just "process exists". Chrome startup
    + extension registration can take 10-20s, so a fixed one-shot sleep is what
    made bb_* intermittently report "no extension connected" and force the user
    to intervene manually."""
    if not _chrome_running():
        try:
            subprocess.Popen([CHROME_EXE], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                             creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        except Exception:
            return False
    deadline = time.time() + timeout
    while time.time() < deadline:
        if _probe_extension():
            return True
        time.sleep(2)
    return _probe_extension()


def _call(action: str, args: dict | None, session: str = DEFAULT_SESSION,
          timeout: float | None = None) -> dict:
    """POST a command to the daemon; self-heal (daemon + Chrome) and retry once."""
    if not _daemon_up():
        _start_daemon()

    def _post():
        body = json.dumps({"action": action, "args": args or {}, "session": session}).encode("utf-8")
        req = urllib.request.Request(DAEMON_URL, data=body, headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=timeout or _TOOL_TIMEOUT) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            raw = e.read().decode("utf-8", "replace")
            try:
                return json.loads(raw)
            except Exception:
                return {"ok": False, "error": {"message": f"daemon HTTP {e.code}: {raw[:300]}"}}
        except Exception as e:
            return {"ok": False, "error": {"message": f"daemon unreachable: {e}"}}

    resp = _post()
    if not resp.get("ok") and "no extension connected" in json.dumps(resp, ensure_ascii=False):
        _ensure_chrome()
        resp = _post()
        # Second chance: extension registration can race the first poll window.
        if not resp.get("ok") and "no extension connected" in json.dumps(resp, ensure_ascii=False):
            time.sleep(5)
            resp = _post()
    return resp


def _result(payload: dict) -> str:
    """Normalize daemon responses to a compact JSON string for the model."""
    if not payload.get("ok", True):
        # error may be a dict ({message}) or a plain string; handle both.
        err = payload.get("error", {})
        if isinstance(err, dict):
            msg = err.get("message") or str(err)
        else:
            msg = str(err)
        return json.dumps({"ok": False, "error": msg}, ensure_ascii=False)
    data = payload.get("data", payload)
    return json.dumps(data, ensure_ascii=False, default=str)


def _arg_error(tool: str, missing: list[str], example: dict, hint: str = "") -> str:
    """Self-explanatory error for missing arguments: the daemonic one-liner
    ("navigate: url is required") made a weak model retry the identical empty
    call 4 times (2026-09-17 CET session) instead of filling the args."""
    msg = (f"{tool}: missing required argument(s) {missing}. You sent empty "
           f"arguments -- call again with {json.dumps(example, ensure_ascii=False)}.")
    if hint:
        msg += f" {hint}"
    return json.dumps({"ok": False, "error": msg, "example_args": example}, ensure_ascii=False)


# ---------------------------------------- v0.2 text/label argument mapping
# LocalBridge v0.2 ("visible = clickable") resolves an element from the visible
# text, form label, aria role/name or placeholder the user would point at, so
# the tools accept those directly; @eN refs and CSS stay the deterministic
# fallback. Each builder is pure -- it maps tool arguments to `bb.py` flags --
# so the regression test can assert the mapping without touching Chrome.

_RESOLVER_PARAMS = (
    ("text", "--text"),
    ("label", "--label"),
    ("selector", "--selector"),
    ("ref", "--ref"),
    ("role", "--role"),
    ("name", "--name"),
    ("placeholder", "--placeholder"),
    ("within", "--within"),
    ("index", "--index"),
)
_TARGET_PARAMS = ("text", "label", "selector", "ref", "role", "name", "placeholder")
_BUTTONS = ("left", "right", "middle")
_COMMITS = ("enter", "tab", "none")
_MODIFIERS = ("ctrl", "shift", "alt", "meta")
_TARGET_HINT = (
    "pass the visible text or form label the user would point at (e.g. "
    "{\"text\": \"Save draft\"}); CSS/selector or an @eN ref remains the fallback "
    "for icon buttons and fixture pages with no usable text.")


def _truthy(value) -> bool:
    """Lenient boolean coercion for arguments that reached us untyped."""
    if isinstance(value, bool):
        return value
    if value is None:
        return False
    if isinstance(value, (int, float)):
        return value != 0
    return str(value).strip().lower() in ("1", "true", "yes", "on")


def _flag(flag: str, value) -> str:
    """`--flag=value`: safe when the value itself starts with '-' or '='."""
    return f"{flag}={value}"


def _resolver_tokens(args: dict) -> list[str]:
    tokens: list[str] = []
    for param, flag in _RESOLVER_PARAMS:
        value = args.get(param)
        if value is None:
            continue
        if isinstance(value, str) and not value.strip():
            continue
        if param in ("selector", "ref"):
            # @eN/rN refs must go through --ref: --selector is forwarded to the
            # page verbatim (only --ref/positional targets get translated).
            text = str(value).strip()
            if re.match(r"^(@e\d+|r\d+)$", text):
                tokens.append(_flag("--ref", text))
                continue
        tokens.append(_flag(flag, value))
    return tokens


def _target_given(args: dict) -> bool:
    return any(args.get(name) not in (None, "") for name in _TARGET_PARAMS)


def _int_token(args: dict, name: str, flag: str, minimum: int | None = None,
               maximum: int | None = None) -> tuple[str | None, str | None]:
    if args.get(name) is None:
        return None, None
    value = _coerce_int(args[name])
    if value is None:
        return None, f"{name} must be an integer"
    if minimum is not None and value < minimum:
        return None, f"{name} must be >= {minimum}"
    if maximum is not None and value > maximum:
        return None, f"{name} must be <= {maximum}"
    return _flag(flag, value), None


def _tab_tokens(args: dict) -> tuple[list[str], str | None]:
    """Explicit tab takeover: only when the caller named one tab."""
    if args.get("tab_id") is None:
        return [], None
    tab_id = _coerce_int(args["tab_id"])
    if tab_id is None:
        return [], "tab_id must be an integer tab id from bb_tabs action=list"
    if tab_id <= 0:
        return [], "tab_id must be a positive integer tab id from bb_tabs action=list"
    return [_flag("--tab", tab_id)], None


def _build_find_args(args: dict) -> tuple[list[str], str | None]:
    """bb_find -> `bb.py find` (element search) or `elements` (browse all)."""
    rest = ["find" if _target_given(args) else "elements", *_resolver_tokens(args)]
    limit, error = _int_token(args, "limit", "--limit", 1, 200)
    if error:
        return [], f"bb_page action=find: {error}"
    if limit:
        rest.append(limit)
    tabs, error = _tab_tokens(args)
    if error:
        return [], f"bb_page action=find: {error}"
    return rest + tabs, None


def _build_click_args(args: dict) -> tuple[list[str], str | None]:
    # Pixel clicks: what you do after reading a screenshot when the widget has no
    # text or selector (canvas, icons, maps, cross-origin previews).
    has_point = args.get("x") is not None or args.get("y") is not None
    if has_point:
        tokens: list[str] = []
        for axis in ("x", "y"):
            token, error = _int_token(args, axis, "--" + axis, 0)
            if error or token is None:
                return [], (
                    "bb_act action=click: x and y must both be integers in CSS "
                    "pixels of the visible viewport (e.g. x=412, y=260).")
            tokens.append(token)
        if _truthy(args.get("double")):
            tokens.append("--double")
        if _truthy(args.get("foreground")):
            tokens.append("--foreground")
        if args.get("button") is not None:
            button = str(args["button"]).strip().lower()
            if button not in _BUTTONS:
                return [], "bb_act action=click: button must be left, right or middle"
            tokens.append(_flag("--button", button))
        tabs, error = _tab_tokens(args)
        if error:
            return [], f"bb_act action=click: {error}"
        return ["click", *tokens, *tabs], None
    if not _target_given(args):
        return [], f"bb_act action=click: no element target. {_TARGET_HINT}"
    tokens = _resolver_tokens(args)
    if _truthy(args.get("double")):
        tokens.append("--double")
    if _truthy(args.get("foreground")):
        tokens.append("--foreground")
    if args.get("button") is not None:
        button = str(args["button"]).strip().lower()
        if button not in _BUTTONS:
            return [], "bb_act action=click: button must be left, right or middle"
        tokens.append(_flag("--button", button))
    if args.get("expect_text") is not None:
        tokens.append(_flag("--expect-text", args["expect_text"]))
    if args.get("expect_selector") is not None:
        tokens.append(_flag("--expect-selector", args["expect_selector"]))
    if _truthy(args.get("expect_gone")):
        tokens.append("--expect-gone")
    tabs, error = _tab_tokens(args)
    if error:
        return [], f"bb_act action=click: {error}"
    return ["click", *tokens, *tabs], None


def _build_type_args(args: dict) -> tuple[list[str], str | None]:
    into = args.get("into")
    if not isinstance(into, str) or not into.strip():
        return [], ("bb_act action=type: missing \"into\" -- pass the field's form label, visible "
                    "text or CSS selector, e.g. {\"into\": \"Applicant\", "
                    "\"value\": \"Zhang San\"}.")
    if args.get("value") is None:
        return [], "bb_act action=type: missing \"value\" -- pass the exact text to enter."
    tokens = ["type", _flag("--into", into), _flag("--value", args["value"])]
    if args.get("clear") is not None and not _truthy(args["clear"]):
        tokens.append("--no-clear")
    if _truthy(args.get("enter")):
        tokens.append("--enter")
    if args.get("commit") is not None:
        commit = str(args["commit"]).strip().lower()
        if commit not in _COMMITS:
            return [], "bb_act action=type: commit must be enter, tab or none"
        tokens.append(_flag("--commit", commit))
    tabs, error = _tab_tokens(args)
    if error:
        return [], f"bb_act action=type: {error}"
    return tokens + tabs, None


def _build_check_args(args: dict, checked: bool) -> tuple[list[str], str | None]:
    tool = "bb_act"  # action=check / action=uncheck
    if not _target_given(args):
        return [], f"{tool}: no checkbox target. {_TARGET_HINT}"
    tokens = ["check" if checked else "uncheck", *_resolver_tokens(args)]
    tabs, error = _tab_tokens(args)
    if error:
        return [], f"{tool}: {error}"
    return tokens + tabs, None


def _build_select_args(args: dict) -> tuple[list[str], str | None]:
    option = args.get("option")
    if option is None or (isinstance(option, str) and not option.strip()):
        return [], ("bb_act action=select: missing \"option\" -- pass the visible option text, e.g. "
                    "{\"label\": \"Country\", \"option\": \"China\"}.")
    if not _target_given(args):
        return [], ("bb_act action=select: no select element target. Pass the select's form label "
                    "or visible text, e.g. {\"label\": \"Country\", \"option\": \"China\"}.")
    tokens = ["select", *_resolver_tokens(args), _flag("--option", option)]
    tabs, error = _tab_tokens(args)
    if error:
        return [], f"bb_act action=select: {error}"
    return tokens + tabs, None


def _build_date_args(args: dict) -> tuple[list[str], str | None]:
    into = args.get("into")
    if not isinstance(into, str) or not into.strip():
        return [], ("bb_act action=date: missing \"into\" -- pass the date field's label, e.g. "
                    "{\"into\": \"Birth date\", \"value\": \"2026-11-16\"}.")
    value = args.get("value")
    if not isinstance(value, str) or not re.match(r"^\d{4}-\d{2}-\d{2}$", value.strip()):
        return [], "bb_act action=date: \"value\" must be a date formatted as YYYY-MM-DD."
    tokens = ["date", _flag("--into", into), _flag("--value", value.strip())]
    tabs, error = _tab_tokens(args)
    if error:
        return [], f"bb_act action=date: {error}"
    return tokens + tabs, None


def _build_form_args(args: dict) -> tuple[list[str], str | None]:
    tokens = ["form"]
    within = args.get("within")
    if within:
        tokens.append(_flag("--within", within))
    tabs, error = _tab_tokens(args)
    if error:
        return [], f"bb_act action=form: {error}"
    return tokens + tabs, None


def _build_wait_args(args: dict) -> tuple[list[str], str | None]:
    tokens = ["wait"]
    conditions = 0
    for param, flag in (("text", "--text"), ("selector", "--selector"),
                        ("js", "--js")):
        value = args.get(param)
        if value is not None and (not isinstance(value, str) or value.strip()):
            tokens.append(_flag(flag, value))
            conditions += 1
    quiet, error = _int_token(args, "quiet_ms", "--quiet", 1, 60000)
    if error:
        return [], f"bb_act action=wait: {error}"
    timeout, error = _int_token(args, "timeout_ms", "--timeout", 1, 120000)
    if error:
        return [], f"bb_act action=wait: {error}"
    poll, error = _int_token(args, "poll_ms", "--poll", 1, 60000)
    if error:
        return [], f"bb_act action=wait: {error}"
    if _truthy(args.get("gone")):
        tokens.append("--gone")
    if quiet:
        tokens.append(quiet)
    if not conditions and not quiet:
        return [], ("bb_act action=wait: nothing to wait for -- pass text, selector, js or a "
                    "positive quiet_ms.")
    if timeout:
        tokens.append(timeout)
    if poll:
        tokens.append(poll)
    tabs, error = _tab_tokens(args)
    if error:
        return [], f"bb_act action=wait: {error}"
    return tokens + tabs, None


def _build_press_args(args: dict) -> tuple[list[str], str | None]:
    key = args.get("key")
    if not isinstance(key, str) or not key.strip():
        return [], ("bb_act action=press: missing \"key\" -- pass a key name such as "
                    "\"Enter\", \"Tab\", \"Escape\" or \"a\".")
    key = key.strip()
    if key.startswith("--"):
        return [], "bb_act action=press: key must be a key name, not a CLI flag."
    tokens = ["press", key]
    raw = args.get("modifiers")
    if raw is not None:
        if isinstance(raw, str):
            raw = [part for part in re.split(r"[,\s+]+", raw) if part]
        if not isinstance(raw, (list, tuple)):
            return [], "bb_act action=press: modifiers must be a list of ctrl/shift/alt/meta."
        for modifier in raw:
            name = str(modifier).strip().lower()
            if name in ("control", "ctl"):
                name = "ctrl"
            elif name in ("cmd", "command", "win", "windows", "super"):
                name = "meta"
            if name not in _MODIFIERS:
                return [], "bb_act action=press: modifiers must be a list of ctrl/shift/alt/meta."
            flag = f"--{name}"
            if flag not in tokens:
                tokens.append(flag)
    tabs, error = _tab_tokens(args)
    if error:
        return [], f"bb_act action=press: {error}"
    return tokens + tabs, None


def _build_hover_args(args: dict) -> tuple[list[str], str | None]:
    if not _target_given(args):
        return [], f"bb_act action=hover: no element target. {_TARGET_HINT}"
    tokens = ["hover", *_resolver_tokens(args)]
    tabs, error = _tab_tokens(args)
    if error:
        return [], f"bb_act action=hover: {error}"
    return tokens + tabs, None


def _v02_failure(tool: str, rest: list[str], cli_error: str | None) -> str:
    """Explain that a text/label command needs the LocalBridge CLI."""
    return json.dumps({
        "ok": False,
        "backend": "kimi",
        "fallback": "kimi-daemon",
        "cli_error": cli_error,
        "error": (f"{tool} needs the LocalBridge CLI (`bb.py {rest[0]}`); the legacy "
                  f"Kimi daemon fallback cannot run text/label commands."),
        "hint": "Check bb_browser action=status: the LocalBridge server and extension must be up.",
    }, ensure_ascii=False)


def _run_v02_tool(tool: str, rest: list[str],
                  timeout: float = _BB_CLI_TIMEOUT,
                  browser: str | None = None) -> str:
    """Run a LocalBridge-only v0.2 command; the Kimi fallback cannot do these."""
    payload, cli_error = _run_bb_cli(rest, timeout, browser)
    if payload is not None:
        return _format_payload(payload)
    return _v02_failure(tool, rest, cli_error)


def _run_headless(sub: str, rest: list[str],
                  timeout: float = _HEADLESS_TIMEOUT) -> str:
    """Run `python headless_bridge.py <sub> <rest...> --json` and pass its JSON on."""
    cli = _headless_cli_path()
    if not cli:
        reason = (f"{HEADLESS_CLI_ENV} points at a missing file"
                  if os.environ.get(HEADLESS_CLI_ENV) else "headless_bridge.py not found")
        return json.dumps({"ok": False, "error": reason}, ensure_ascii=False)
    env = os.environ.copy()
    env["PYTHONIOENCODING"] = "utf-8"
    cmd = [sys.executable or "python", cli, sub, *rest, "--json"]
    kwargs = {
        "capture_output": True,
        "text": True,
        "encoding": "utf-8",
        "errors": "replace",
        "timeout": timeout,
        "env": env,
    }
    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    if creationflags and os.name == "nt":
        kwargs["creationflags"] = creationflags
    try:
        proc = subprocess.run(cmd, **kwargs)
    except subprocess.TimeoutExpired:
        return json.dumps({"ok": False, "error": (
            f"headless_bridge.py {sub} timed out after {timeout:.0f}s")},
            ensure_ascii=False)
    except OSError as exc:
        return json.dumps({"ok": False, "error": (
            f"headless_bridge.py could not be started: {exc}")}, ensure_ascii=False)
    payload = _parse_cli_stdout(proc.stdout or "")
    if payload is not None:
        return json.dumps(payload, ensure_ascii=False, default=str)
    stderr_lines = [ln.strip() for ln in (proc.stderr or "").splitlines() if ln.strip()]
    detail = stderr_lines[-1][:300] if stderr_lines else ""
    return json.dumps({"ok": False, "error": (
        f"headless_bridge.py {sub} exited {proc.returncode} without JSON: {detail}")},
        ensure_ascii=False)


# ---------------------------------------------------------------- handlers

def _handle_status(args: dict, **kw) -> str:
    payload, cli_error = _run_bb_cli(["status"], _BB_CLI_TIMEOUT)
    if payload is not None:
        return _format_payload(payload, flat=True)
    up = _daemon_up()
    if not up:
        _start_daemon()
        up = _daemon_up()
    info = {"ok": True, "backend": "kimi", "daemon_up": up, "daemon_url": DAEMON_URL,
            "fallback": "kimi-daemon"}
    if cli_error:
        info["cli_error"] = cli_error
    return json.dumps(info, ensure_ascii=False)


def _handle_navigate(args: dict, **kw) -> str:
    global _ALLOW_USER_TAB, _ALLOW_USER_VIEW
    _ALLOW_USER_TAB = _truthy(args.get("allow_user_tab"))
    _ALLOW_USER_VIEW = _truthy(args.get("allow_user_view"))
    url = str(args.get("url") or "").strip()
    if not url:
        return _arg_error("bb_navigate", ["url"], {"url": "https://example.com"},
                          "Without tab_id this navigates the session's one working tab in place "
                          "(creating it the first time); pass new_tab=true to open an extra tab, or "
                          "tab_id to take over a specific existing one.")
    tab_id = _coerce_int(args.get("tab_id")) if args.get("tab_id") is not None else None
    if args.get("tab_id") is not None and tab_id is None:
        return json.dumps({"ok": False, "error": (
            "bb_navigate: tab_id must be an integer tab id from bb_tabs action=list.")},
            ensure_ascii=False)
    if tab_id is not None and tab_id <= 0:
        return json.dumps({"ok": False, "error": (
            "bb_navigate: tab_id must be a positive integer tab id from bb_tabs action=list.")},
            ensure_ascii=False)
    note = None
    if tab_id is not None and args.get("new_tab"):
        # Both were asked for. Taking over the named tab is the safe half and
        # opening extra tabs is the risky half, so do the safe one and say what
        # was ignored instead of failing the whole call.
        note = "tab_id wins over new_tab: navigated that tab, opened no extra tab"
        args = {**args, "new_tab": False}
    rest = _build_navigate_args({**args, "url": url})
    activate = bool(args.get("activate") or args.get("active"))
    if tab_id is not None:
        # Explicit takeover: only the caller may ask for this, and the fallback
        # daemon must never replace the session tab for the bare call.
        fallback = {"url": url, "tabId": tab_id, "group_title": args.get("group_title")}
    else:
        fallback = {"url": url, "newTab": True,
                    "group_title": args.get("group_title")}
    if activate:
        fallback["active"] = True
    result = _via_cli(rest, "navigate", fallback, browser=_browser_label(args))
    if note:
        try:
            payload = json.loads(result)
        except (TypeError, ValueError):
            payload = None
        if isinstance(payload, dict):
            payload["note"] = note
            result = json.dumps(payload, ensure_ascii=False)
    return result


def _handle_find_tab(args: dict, **kw) -> str:
    url = str(args.get("url") or "").strip()
    if not url:
        return _arg_error("bb_tabs", ["url"], {"action": "select", "url": "github.com"},
                          "action=select needs url (a URL or title substring); pass active=true to borrow the tab the user is viewing.")
    rest = ["find", url]
    if args.get("active"):
        rest.append("--active")
    return _via_cli(rest, "find_tab", {"url": url, "active": bool(args.get("active"))},
                    browser=_browser_label(args))


def _handle_snapshot(args: dict, **kw) -> str:
    return _via_cli(["snap"], "snapshot", None, browser=_browser_label(args))


def _handle_click(args: dict, **kw) -> str:
    rest, error = _build_click_args(args)
    if error:
        return json.dumps({"ok": False, "error": error}, ensure_ascii=False)
    payload, cli_error = _run_bb_cli(rest, _BB_CLI_TIMEOUT, _browser_label(args))
    if payload is not None:
        return _format_payload(payload)
    # A plain CSS selector click still works through the old Kimi daemon; the
    # v0.2 text/label/ref resolver flags have no daemon equivalent.
    selector = str(args.get("selector") or "").strip()
    extended = [name for name in ("text", "label", "ref", "within", "index", "double",
                                  "button", "expect_text", "expect_selector",
                                  "expect_gone", "foreground", "tab_id")
                if args.get(name) not in (None, False, "")]
    if selector and not extended and not selector.startswith("@"):
        resp = _call("click", {"selector": selector})
        return _annotate_fallback(_result(resp), cli_error)
    return _v02_failure("bb_act", rest, cli_error)


def _handle_fill(args: dict, **kw) -> str:
    value = args.get("value")
    if value is None:
        return _arg_error("bb_act", ["value"],
                          {"action": "fill", "ref": "@e5", "value": "text to type"},
                          "action=fill needs value, plus one target: ref, selector, text or label.")
    ref = str(args.get("ref") or "").strip()
    selector = str(args.get("selector") or "").strip()
    if ref or selector:
        target = ref or selector
        rest = ["fill", target, str(value)]
        return _via_cli(rest, "fill", {"selector": target, "value": value},
                        browser=_browser_label(args))
    if args.get("text") is not None or args.get("label") is not None:
        tokens = _resolver_tokens(args)
        rest = ["fill", *tokens, _flag("--value", str(value))]
        return _via_cli(rest, "fill", {"text": args.get("text"), "value": value},
                        browser=_browser_label(args))
    return _arg_error("bb_act", ["ref", "selector", "text", "label", "value"],
                      {"action": "fill", "text": "Email", "value": "me@example.com"},
                      "action=fill needs value, plus one target: ref, selector, text or label.")


def _handle_evaluate(args: dict, **kw) -> str:
    code = args.get("code")
    if not code:
        return _arg_error("bb_act", ["code"], {"action": "eval", "code": "document.title"},
                          "action=eval needs code.")
    return _via_cli(["eval", str(code)], "evaluate", {"code": code},
                    browser=_browser_label(args))


def _lb_raw(tool: str, args: dict, timeout_ms: int = 30000) -> dict:
    """POST one tool call straight to the LocalBridge server (no CLI hop)."""
    port = os.environ.get("LOCALBRIDGE_PORT", "10186")
    body = json.dumps({"tool": tool, "args": args, "timeout_ms": timeout_ms}).encode("utf-8")
    request = urllib.request.Request(
        "http://127.0.0.1:%s/command" % port,
        data=body,
        headers={"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(request, timeout=timeout_ms / 1000.0 + 5.0) as response:
        return json.loads(response.read().decode("utf-8"))


def _handle_cdp(args: dict, **kw) -> str:
    method = str(args.get("method") or "").strip()
    if not method:
        return _arg_error("bb_cdp", ["method"], {"method": "Page.captureScreenshot", "params": {}})
    params = args.get("params") or {}
    browser = _browser_label(args)
    tab_token, tab_error = _int_token(args, "tab_id", "tab_id")
    if tab_error:
        return _arg_error("bb_cdp", ["tab_id"], {"method": method, "tab_id": 123}, tab_error)
    working = _bb_state_current(browser)
    tab_id = int(tab_token) if tab_token is not None else working
    local_error = None
    if tab_id:
        try:
            raw = _lb_raw("cdp", {"tabId": int(tab_id), "method": method, "params": params}, 30000)
        except (urllib.error.URLError, OSError, ValueError) as exc:
            raw = {"ok": False, "error": {"code": "bridge_unavailable", "message": str(exc)}}
        if raw.get("ok") is not False:
            return json.dumps(
                {"ok": True, "backend": "localbridge", "tab_id": int(tab_id),
                 "method": method, "result": raw.get("data")},
                ensure_ascii=False,
            )
        local_error = raw.get("error")
    resp = _call("cdp", {"method": method, "params": params})
    text = _result(resp)
    if resp.get("ok", True):
        return text
    try:
        result = json.loads(text)
    except Exception:
        result = {"ok": False, "error": text[:300]}
    if isinstance(result, dict):
        result.setdefault("ok", False)
        result.setdefault("backend", "kimi")
        hint = "cdp needs an open tab: read a page first or pass tab_id from bb_tabs action=list."
        if local_error:
            hint = "LocalBridge cdp failed (%s); pass tab_id explicitly." % (local_error,)
        result.setdefault("hint", hint)
    return json.dumps(result, ensure_ascii=False)


def _handle_screenshot(args: dict, **kw) -> str | dict:
    """Capture the working tab and attach the image DIRECTLY to the model's
    context (same `_multimodal` envelope vision_analyze uses) -- no separate
    vision/OCR round-trip. On LocalBridge this runs `bb.py shot <path> --json`:
    the CLI writes the PNG to the path we pick and prints the base64 payload,
    so we keep the file and drop the base64. Falls back to the Kimi daemon when
    the CLI is missing/crashed or an element selector was requested (the
    LocalBridge CLI cannot crop to a selector)."""
    fmt = str(args.get("format") or "png").strip().lower()
    fmt = "jpeg" if fmt in ("jpg", "jpeg") else "png"
    selector = args.get("selector") or None
    cli_error = None
    if selector is None:
        if args.get("path"):
            out_path = _abs_path(args["path"])
        else:
            out_path = _artifact_path("png")
        payload, cli_error = _run_bb_cli(
            ["shot", out_path, "--timeout", _BB_CLI_TOOL_TIMEOUT],
            _BB_CLI_ARTIFACT_TIMEOUT, _browser_label(args))
        if payload is not None:
            if not payload.get("ok", True):
                return _format_payload(payload)
            data = payload.get("data") if isinstance(payload.get("data"), dict) else {}
            if fmt == "jpeg":
                out_path = _convert_copy_to_jpeg(out_path, _jpeg_quality(args.get("quality")))
            return _screenshot_payload(out_path, data)
    resp = _call("screenshot", {"format": fmt,
                                "quality": args.get("quality", 80),
                                "selector": selector,
                                "path": args.get("path")},
                 timeout=_SCREENSHOT_TIMEOUT)
    if not resp.get("ok", True):
        text = _result(resp)
        if selector is not None:
            try:
                result = json.loads(text)
                result.setdefault("hint", ("element selector captures need the Kimi fallback daemon; "
                                           "omit selector to capture the LocalBridge tab"))
                text = json.dumps(result, ensure_ascii=False)
            except Exception:
                pass
        return text
    data = resp.get("data", resp)
    path = data.get("path") if isinstance(data, dict) else None
    if not path or not os.path.isfile(path):
        return _annotate_fallback(_result(resp), cli_error)
    return _screenshot_payload(path, data if isinstance(data, dict) else {})


def _screenshot_payload(path: str, data: dict) -> str | dict:
    """Attach an already-saved screenshot to context, path-only if Pillow fails."""
    try:
        size_bytes = os.path.getsize(path)
    except OSError:
        size_bytes = 0
    image_bytes = _prepare_inline_image(path)
    if image_bytes is None:
        return json.dumps({"ok": True, "path": path, "size_bytes": size_bytes,
                           "width": data.get("width"), "height": data.get("height"),
                           "inline": False,
                           "hint": ("image could not be re-encoded for inline attachment "
                                    "(Pillow missing?); open the path or use a vision tool")},
                          ensure_ascii=False)
    mime = "image/png" if image_bytes[:8] == b"\x89PNG\r\n\x1a\n" else "image/jpeg"
    data_url = f"data:{mime};base64,{base64.b64encode(image_bytes).decode('ascii')}"
    kb = len(image_bytes) / 1024
    return {
        "_multimodal": True,
        "content": [
            {"type": "text", "text": (
                "Screenshot of the working browser tab attached -- you can see it "
                "natively now. Use your built-in vision; do NOT call vision_analyze.")},
            {"type": "image_url", "image_url": {"url": data_url}}],
        "text_summary": (
            f"Screenshot captured and attached natively ({kb:.0f} KB, {mime}); "
            f"saved at {path}. Answer using built-in vision."),
        "meta": {"path": path[:400], "size_bytes": len(image_bytes),
                 "saved_size_bytes": size_bytes, "native_vision": True,
                 "width": data.get("width"), "height": data.get("height")},
    }


def _prepare_inline_image(path: str) -> bytes | None:
    """Decode, downscale to the shared vision budget and re-encode the
    screenshot. Returns raw image bytes, or None when Pillow is unavailable or
    the file can't be decoded (caller falls back to the path-only result)."""
    try:
        with open(path, "rb") as f:
            raw = f.read()
    except Exception:
        return None
    try:
        import io
        from PIL import Image
        img = Image.open(io.BytesIO(raw))
        img.load()
        w, h = img.size
        side = max(w, h)
        if side > _INLINE_IMAGE_MAX_SIDE:
            scale = _INLINE_IMAGE_MAX_SIDE / side
            img = img.convert("RGB").resize(
                (max(1, int(w * scale)), max(1, int(h * scale))), Image.LANCZOS)
        buf = io.BytesIO()
        img.convert("RGB").save(buf, format="JPEG", quality=85)
        out = buf.getvalue()
        if len(out) > _INLINE_IMAGE_MAX_BYTES:
            buf = io.BytesIO()
            img.convert("RGB").save(buf, format="JPEG", quality=70)
            out = buf.getvalue()
        return out
    except Exception:
        # Undecodable but plausible PNG stays usable as-is if small enough.
        if len(raw) <= _INLINE_IMAGE_MAX_BYTES and raw[:8] == b"\x89PNG\r\n\x1a\n":
            return raw
        return None


def _handle_list_tabs(args: dict, **kw) -> str:
    return _via_cli(["tabs"], "list_tabs", None, browser=_browser_label(args))


def _handle_close_tab(args: dict, **kw) -> str:
    browser = _browser_label(args)
    if _bb_state_current(browser) is None:
        return json.dumps({"ok": False, "error": (
            "bb_tabs action=close: no working tab selected by this tool set, so there is "
            "nothing of ours to close. Call bb_navigate or bb_tabs action=select first -- "
            "refusing to guess, because the bridge would otherwise close whichever tab the user "
            "has in front."),
            "hint": "action=close_owned closes every tab this tool set opened."},
            ensure_ascii=False)
    return _via_cli(["closetab"], "close_tab", None, browser=browser)


def _handle_close_session(args: dict, **kw) -> str:
    return _via_cli(["closesession"], "close_session", None, browser=_browser_label(args))


def _handle_save_pdf(args: dict, **kw) -> str:
    out_path = _abs_path(args["path"]) if args.get("path") else _artifact_path("pdf")
    payload, cli_error = _run_bb_cli(
        ["pdf", out_path, "--timeout", _BB_CLI_TOOL_TIMEOUT],
        _BB_CLI_ARTIFACT_TIMEOUT, _browser_label(args))
    if payload is not None:
        if not payload.get("ok", True):
            return _format_payload(payload)
        data = payload.get("data") if isinstance(payload.get("data"), dict) else {}
        if not os.path.isfile(out_path):
            return json.dumps({"ok": False, "error": "bb.py reported success but wrote no PDF",
                               "path": out_path}, ensure_ascii=False)
        result = {"ok": True, "path": out_path,
                  "size_bytes": os.path.getsize(out_path),
                  "mime": data.get("mime") or "application/pdf"}
        if args.get("paper_format") or args.get("landscape") or args.get("scale") is not None:
            result["note"] = ("paper_format/landscape/scale are not supported by the LocalBridge "
                              "backend (bb.py pdf uses the browser's default page setup); they "
                              "only apply to the Kimi fallback")
        return json.dumps(result, ensure_ascii=False)
    resp = _call("save_as_pdf", {"paper_format": args.get("paper_format"),
                                 "landscape": args.get("landscape", False),
                                 "scale": args.get("scale"),
                                 "path": out_path},
                 timeout=_SCREENSHOT_TIMEOUT)
    return _annotate_fallback(_result(resp), cli_error)


def _handle_find(args: dict, **kw) -> str:
    rest, error = _build_find_args(args)
    if error:
        return json.dumps({"ok": False, "error": error}, ensure_ascii=False)
    return _run_v02_tool("bb_page", rest, browser=_browser_label(args))


def _handle_type(args: dict, **kw) -> str:
    rest, error = _build_type_args(args)
    if error:
        return json.dumps({"ok": False, "error": error}, ensure_ascii=False)
    return _run_v02_tool("bb_act", rest, browser=_browser_label(args))


def _handle_check(args: dict, **kw) -> str:
    rest, error = _build_check_args(args, True)
    if error:
        return json.dumps({"ok": False, "error": error}, ensure_ascii=False)
    return _run_v02_tool("bb_act", rest, browser=_browser_label(args))


def _handle_uncheck(args: dict, **kw) -> str:
    rest, error = _build_check_args(args, False)
    if error:
        return json.dumps({"ok": False, "error": error}, ensure_ascii=False)
    return _run_v02_tool("bb_act", rest, browser=_browser_label(args))


def _handle_select(args: dict, **kw) -> str:
    rest, error = _build_select_args(args)
    if error:
        return json.dumps({"ok": False, "error": error}, ensure_ascii=False)
    return _run_v02_tool("bb_act", rest, browser=_browser_label(args))


def _handle_date(args: dict, **kw) -> str:
    rest, error = _build_date_args(args)
    if error:
        return json.dumps({"ok": False, "error": error}, ensure_ascii=False)
    return _run_v02_tool("bb_act", rest, browser=_browser_label(args))


def _handle_form(args: dict, **kw) -> str:
    rest, error = _build_form_args(args)
    if error:
        return json.dumps({"ok": False, "error": error}, ensure_ascii=False)
    return _run_v02_tool("bb_act", rest, browser=_browser_label(args))


def _handle_wait(args: dict, **kw) -> str:
    rest, error = _build_wait_args(args)
    if error:
        return json.dumps({"ok": False, "error": error}, ensure_ascii=False)
    wait_ms = _coerce_int(args.get("timeout_ms")) or 60000
    # The CLI blocks until the condition matches, so the subprocess must outlive
    # the wait itself instead of being cut at the generic 90s.
    timeout = min(_BB_CLI_ARTIFACT_TIMEOUT,
                  max(_BB_CLI_TIMEOUT, wait_ms / 1000.0 + 20.0))
    return _run_v02_tool("bb_act", rest, timeout, browser=_browser_label(args))


def _handle_press(args: dict, **kw) -> str:
    rest, error = _build_press_args(args)
    if error:
        return json.dumps({"ok": False, "error": error}, ensure_ascii=False)
    return _run_v02_tool("bb_act", rest, browser=_browser_label(args))


def _handle_hover(args: dict, **kw) -> str:
    rest, error = _build_hover_args(args)
    if error:
        return json.dumps({"ok": False, "error": error}, ensure_ascii=False)
    return _run_v02_tool("bb_act", rest, browser=_browser_label(args))


# ------------------------------------------------------- headless browser

def _handle_headless_start(args: dict, **kw) -> str:
    """Launch the silent headless Chrome and copy the visible logins into it."""
    rest: list[str] = []
    timeout_s = _coerce_int(args.get("timeout_s"))
    if timeout_s is not None:
        if timeout_s <= 0:
            return json.dumps({"ok": False, "error": (
                "bb_browser action=headless_start: timeout_s must be a positive number of "
                "seconds (how long to wait for Chrome and the extension).")}, ensure_ascii=False)
        rest += ["--timeout", str(timeout_s)]
    if args.get("rebuild"):
        rest.append("--rebuild")
    if args.get("core_only"):
        rest.append("--core-only")
    if args.get("no_cookies"):
        rest.append("--no-cookies")
    if args.get("restart"):
        rest.append("--restart")
    extra = args.get("extra")
    if extra:
        items = extra if isinstance(extra, list) else [extra]
        for item in items:
            text = str(item).strip()
            if text:
                rest += ["--extra", text]
    return _run_headless("start", rest)


def _handle_headless_stop(args: dict, **kw) -> str:
    return _run_headless("stop", [])


def _handle_headless_status(args: dict, **kw) -> str:
    return _run_headless("status", [])


def _handle_sync_cookies(args: dict, **kw) -> str:
    source = str(args.get("source") or "visible").strip().lower() or "visible"
    target = str(args.get("target") or "headless").strip().lower() or "headless"
    if source == target:
        return _arg_error("bb_browser", ["source", "target"],
                          {"action": "sync_cookies", "source": "visible",
                           "target": "headless"},
                          "action=sync_cookies needs two different browsers.")
    rest = ["--source", source, "--target", target]
    return _run_headless("sync-cookies", rest)


# ---------------------------------------------------------------- dispatch
# The public surface is deliberately small: one tool per job, with `action`
# choosing the operation. Helpers below stay private so the tool list does not
# grow again -- adding a capability means adding an action value.


def _dispatch_action(tool: str, args: dict, dispatch: dict, default: str) -> str:
    action = str(args.get("action") or default).strip().lower()
    handler = dispatch.get(action)
    if handler is None:
        return _arg_error(
            tool, ["action"], {"action": default},
            "Valid actions: " + ", ".join(sorted(dispatch)) + ".")
    return handler(args)


_BROWSER_ACTIONS = {
    "status": _handle_status,
    "headless_start": _handle_headless_start,
    "headless_stop": _handle_headless_stop,
    "headless_status": _handle_headless_status,
    "sync_cookies": _handle_sync_cookies,
}

_TABS_ACTIONS = {
    "list": _handle_list_tabs,
    "select": _handle_find_tab,
    "close": _handle_close_tab,
    "close_owned": _handle_close_session,
}

_PAGE_ACTIONS = {
    "snapshot": _handle_snapshot,
    "find": _handle_find,
}

_ACT_ACTIONS = {
    "click": _handle_click,
    "type": _handle_type,
    "fill": _handle_fill,
    "press": _handle_press,
    "hover": _handle_hover,
    "check": _handle_check,
    "uncheck": _handle_uncheck,
    "select": _handle_select,
    "date": _handle_date,
    "form": _handle_form,
    "wait": _handle_wait,
    "eval": _handle_evaluate,
}

_CAPTURE_ACTIONS = {
    "screenshot": _handle_screenshot,
    "pdf": _handle_save_pdf,
}


def _handle_browser(args: dict, **kw) -> str:
    return _dispatch_action("bb_browser", args, _BROWSER_ACTIONS, "status")


def _handle_tabs(args: dict, **kw) -> str:
    global _ALLOW_USER_VIEW
    _ALLOW_USER_VIEW = _truthy(args.get("allow_user_view"))
    return _dispatch_action("bb_tabs", args, _TABS_ACTIONS, "list")


def _handle_page(args: dict, **kw) -> str:
    return _dispatch_action("bb_page", args, _PAGE_ACTIONS, "snapshot")


def _handle_act(args: dict, **kw) -> str:
    global _ALLOW_USER_TAB
    _ALLOW_USER_TAB = _truthy(args.get("allow_user_tab"))
    return _dispatch_action("bb_act", args, _ACT_ACTIONS, "click")


def _handle_capture(args: dict, **kw) -> str | dict:
    return _dispatch_action("bb_capture", args, _CAPTURE_ACTIONS, "screenshot")


# ---------------------------------------------------------------- schemas

_BROWSER_PROPERTY = {
    "type": "string",
    "enum": ["visible", "headless"],
    "description": "Target browser: visible (default) or headless (silent clone).",
}

_TAB_ID_PROPERTY = {
    "type": "integer",
    "description": "Open tab id from bb_tabs action=list; overrides the working tab.",
}

_RESOLVER_PROPERTIES = {
    "text": {"type": "string", "description": "Visible text of the element."},
    "label": {"type": "string", "description": "Form label of the field."},
    "selector": {"type": "string", "description": "@ref from a snapshot, or a CSS selector."},
    "ref": {"type": "string", "description": "Raw @rN ref from a snapshot."},
}

_SCHEMAS = {
    "bb_browser": {
        "type": "object",
        "description": (
            "Bridge control. action=status (default): backend, attached browsers, tools, timings. "
            "action=headless_start|headless_stop|headless_status|sync_cookies manage the "
            "windowless clone; start it only when the user asked for silent work."),
        "properties": {
            "action": {"type": "string",
                       "enum": ["status", "headless_start", "headless_stop", "headless_status",
                                "sync_cookies"],
                       "description": "Default: status."},
            "browser": _BROWSER_PROPERTY,
            "rebuild": {"type": "boolean", "description": "headless_start: rebuild the clone."},
            "core_only": {"type": "boolean", "description": "headless_start: copy prefs only."},
            "no_cookies": {"type": "boolean", "description": "headless_start: skip cookies."},
            "restart": {"type": "boolean", "description": "headless_start: restart it."},
            "timeout_s": {"type": "integer", "minimum": 1,
                          "description": "headless_start: wait seconds (default 60)."},
            "extra": {"type": "array", "items": {"type": "string"},
                      "description": "headless_start: extra Chrome flags."},
            "source": {"type": "string", "enum": ["visible", "headless"],
                       "description": "sync_cookies: copy from (default visible)."},
            "target": {"type": "string", "enum": ["visible", "headless"],
                       "description": "sync_cookies: copy to (default headless)."},
        },
    },
    "bb_navigate": {
        "type": "object",
        "description": (
            "Open a URL in the user's Chrome. A bare call navigates this session's ONE working "
            "tab in place (the first call creates it) and never touches the user's own tabs. "
            "new_tab=true opens an extra background tab only when the task truly needs one; "
            "tab_id takes over a named tab; activate=true only if the user asked to see it."),
        "properties": {
            "url": {"type": "string", "description": "Absolute URL. Required."},
            "tab_id": _TAB_ID_PROPERTY,
            "allow_user_tab": {
                "type": "boolean",
                "description": "Replace a tab this session did not open. Default "
                               "false: such a tab is refused.",
            },
            "allow_user_view": {
                "type": "boolean",
                "description": "Switch the user view (with activate). Default false: the "
                               "request is ignored, because the user tab must not move.",
            },
            "activate": {"type": "boolean", "description": "Switch to this page. Ignored "
                        "unless allow_user_view=true; pass it only when the user asked to watch."},
            "new_tab": {"type": "boolean",
                        "description": "Open an extra background tab; ignored when tab_id is given."},
            "group_title": {"type": "string", "description": "Kimi fallback only; ignored."},
            "browser": _BROWSER_PROPERTY,
        },
        "required": ["url"],
    },
    "bb_tabs": {
        "type": "object",
        "description": (
            "Tab control. action=list (default): every tab with tabId/url/title/active/owned. "
            "action=select: make an open tab (url or title substring) the working tab. "
            "action=close: close the working tab. action=close_owned: close only the tabs this "
            "session opened."),
        "properties": {
            "action": {"type": "string", "enum": ["list", "select", "close", "close_owned"],
                       "description": "Default: list."},
            "url": {"type": "string", "description": "select: url or title substring."},
            "active": {"type": "boolean", "description": "select: also bring it to the front."},
            "browser": _BROWSER_PROPERTY,
        },
    },
    "bb_page": {
        "type": "object",
        "description": (
            "Read the working tab without changing it. action=snapshot (default): accessibility "
            "tree with @refs 鈥?take one before any bb_act click/fill. action=find: locate "
            "elements by text/label/role. Frames the top page cannot reach are listed under "
            "frames; use bb_cdp inside those."),
        "properties": {
            "action": {"type": "string", "enum": ["snapshot", "find"],
                       "description": "Default: snapshot."},
            **_RESOLVER_PROPERTIES,
            "role": {"type": "string", "description": "find: ARIA role, e.g. button."},
            "name": {"type": "string", "description": "find: ARIA name (with role)."},
            "placeholder": {"type": "string", "description": "find: input placeholder."},
            "within": {"type": "string", "description": "find: scope by CSS container."},
            "index": {"type": "integer", "description": "find: pick this match (0-based)."},
            "limit": {"type": "integer", "description": "find: max matches (default 20)."},
            "tab_id": _TAB_ID_PROPERTY,
            "browser": _BROWSER_PROPERTY,
        },
    },
    "bb_act": {
        "type": "object",
        "description": (
            "One action per call on the working tab: click/type/fill/press/hover/check/uncheck/"
            "select/date/form/wait/eval. Pass an @ref from a bb_page snapshot, or for click pass x/y "
            "(CSS pixels from a screenshot) when nothing has usable text. Runs in the background; "
            "foreground=true only for widgets that ignore synthetic clicks. eval runs in the page: "
            "wrap statements in (() => { ... })() and return a value."),
        "properties": {
            "action": {"type": "string",
                       "enum": ["click", "type", "fill", "press", "hover", "check", "uncheck",
                                "select", "date", "form", "wait", "eval"],
                       "description": "Required."},
            **_RESOLVER_PROPERTIES,
            "allow_user_tab": {
                "type": "boolean",
                "description": "Act on a tab this session did not open. Default false: "
                               "such a call is refused, so the user's tab stays safe.",
            },
            "within": {"type": "string", "description": "click/hover: CSS container."},
            "index": {"type": "integer", "description": "click/hover: pick this match (0-based)."},
            "into": {"type": "string", "description": "type/date: label, text or selector."},
            "value": {"type": "string", "description": "fill/type: text; date: YYYY-MM-DD."},
            "key": {"type": "string", "description": "press: Enter, Tab, Escape, a letter."},
            "modifiers": {"type": "array", "items": {"type": "string",
                                                     "enum": ["ctrl", "shift", "alt", "meta"]},
                          "description": "press: modifiers, e.g. [ctrl]."},
            "option": {"type": "string", "description": "select: visible option text."},
            "clear": {"type": "boolean", "description": "type: replace content (default true)."},
            "enter": {"type": "boolean", "description": "type: press Enter after typing."},
            "double": {"type": "boolean", "description": "click: double-click."},
            "button": {"type": "string", "enum": ["left", "right", "middle"],
                       "description": "click: mouse button (default left)."},
            "x": {"type": "integer", "description": "click: viewport x, CSS px (needs y)."},
            "y": {"type": "integer", "description": "click: viewport y, CSS px (needs x)."},
            "expect_text": {"type": "string", "description": "click: assert this text appears."},
            "expect_gone": {"type": "boolean", "description": "click: assert target disappears."},
            "foreground": {"type": "boolean",
                           "description": "click: kept for compatibility; trusted input already "
                                          "works while the tab stays in the background, so the user view never changes."},
            "js": {"type": "string", "description": "wait: truthy JS expression."},
            "gone": {"type": "boolean", "description": "wait: wait for it to disappear."},
            "timeout_ms": {"type": "integer", "description": "wait: max ms (default 60000)."},
            "quiet_ms": {"type": "integer", "description": "wait: DOM quiet for this long; timeout_ms defaults to quiet_ms+5000."},
            "code": {"type": "string", "description": "eval: JS to run, returns a value."},
            "tab_id": _TAB_ID_PROPERTY,
            "browser": _BROWSER_PROPERTY,
        },
        "required": ["action"],
    },
    "bb_capture": {
        "type": "object",
        "description": (
            "action=screenshot (default): the image goes straight into your context 鈥?no OCR "
            "needed. action=pdf: save the page as PDF and return the path."),
        "properties": {
            "action": {"type": "string", "enum": ["screenshot", "pdf"],
                       "description": "Default: screenshot."},
            "format": {"type": "string", "enum": ["png", "jpeg"], "description": "Saved copy."},
            "quality": {"type": "integer", "minimum": 0, "maximum": 100,
                        "description": "jpeg quality (default 80)."},
            "selector": {"type": "string", "description": "Capture one element."},
            "path": {"type": "string", "description": "Save path (default: temp)."},
            "paper_format": {"type": "string", "description": "pdf: A4, Letter."},
            "landscape": {"type": "boolean", "description": "pdf: landscape."},
            "scale": {"type": "number", "description": "pdf: scale."},
            "browser": _BROWSER_PROPERTY,
        },
    },
    "bb_cdp": {
        "type": "object",
        "description": (
            "Raw Chrome DevTools Protocol on the working tab 鈥?the only way into cross-origin "
            "iframes, canvas and native pickers. Prefer bb_act action=eval for ordinary page JS."),
        "properties": {
            "method": {"type": "string", "description": "CDP method, e.g. Page.navigate."},
            "params": {"type": "object", "description": "CDP parameters."},
            "tab_id": _TAB_ID_PROPERTY,
        },
        "required": ["method"],
    },
}

_HANDLERS = {
    "bb_browser": _handle_browser,
    "bb_navigate": _handle_navigate,
    "bb_tabs": _handle_tabs,
    "bb_page": _handle_page,
    "bb_act": _handle_act,
    "bb_capture": _handle_capture,
    "bb_cdp": _handle_cdp,
}

_TOOLSET = "browser-bridge"


def register(ctx) -> None:
    # Hermes tool schemas are OpenAI function-calling shape: the JSON Schema body
    # must sit under "parameters" (see tools/web_tools.py, tools/arg_coercion.py).
    # A bare {properties, required} schema reaches the model with NO parameter
    # definitions, so the model sends empty arguments {} on every call --
    # 2026-09-18 session: bb_navigate {} x4 despite the error hint.
    for name, schema in _SCHEMAS.items():
        params = {k: schema[k] for k in ("type", "properties", "required") if k in schema}
        params.setdefault("type", "object")
        params.setdefault("properties", {})
        ctx.register_tool(
            name=name,
            toolset=_TOOLSET,
            schema={"description": schema.get("description", ""), "parameters": params},
            handler=_HANDLERS[name],
            description=schema.get("description", ""),
        )
