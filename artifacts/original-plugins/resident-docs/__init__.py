"""Resident office document tools plugin — thin adapters over docs_tool.py.

Migration PoC (batch 3): mounts the resident-profiles docs surface
(docs_read / docs_fill_template / docs_inspect_template) into Hermes WITHOUT
importing the OpenClaw plugin or its TS build. All document logic lives in the
existing ``docs_tool.py`` (reused as-is via subprocess, never rewritten).

The tool reads one JSON request object from **stdin** with an ``action`` field
("read" or "fill"). See the original src/docs.ts for the parameter mapping:

  * docs_read            -> {action: read,  path, [ocr|max_pages|sheet|max_rows|max_columns]}
  * docs_inspect_template-> {action: read,  path, inspect_template: true}  (the
                            script is indifferent to the extra key; read_docx
                            returns fillableFields, which is the inspect surface)
  * docs_fill_template   -> {action: fill,  template, output, values,
                             [fit_text|min_font_pt]}

No API keys are configured here: PDF OCR falls back to local RapidOCR (the
original vision-API key lives in the OpenClaw plugin config and is NOT
migrated). High-risk is not a concern for docs — all three tools are read-only
except fill, which writes a NEW file and never modifies the template.
"""

from __future__ import annotations

import json
import subprocess

# Existing asset — reused as-is, never rewritten.
DOCS_SCRIPT = r"<DATA_ROOT>"
DOCS_PYTHON = r"<DATA_ROOT>"

_SUBPROCESS_FLAGS = getattr(subprocess, "CREATE_NO_WINDOW", 0)
_READ_TIMEOUT = 300  # mirrors READ_TIMEOUT_MS=300000 in src/docs.ts
_FILL_TIMEOUT = 180  # mirrors FILL_TIMEOUT_MS=180000 in src/docs.ts


# ---------------------------------------------------------------------------
# Shared subprocess plumbing (stdin JSON request -> parsed JSON response)
# ---------------------------------------------------------------------------


def _call(payload: dict, timeout: int) -> dict:
    """Run docs_tool.py with a JSON request on stdin; returns parsed JSON."""
    try:
        proc = subprocess.run(
            [DOCS_PYTHON, DOCS_SCRIPT],
            input=json.dumps(payload, ensure_ascii=False),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            creationflags=_SUBPROCESS_FLAGS,
        )
    except subprocess.TimeoutExpired:
        return {"ok": False, "error": "docs_tool.py timed out after %ds" % timeout}
    except FileNotFoundError:
        return {"ok": False, "error": "docs_tool.py interpreter not found: %s" % DOCS_PYTHON}
    except Exception as exc:  # pragma: no cover - defensive
        return {"ok": False, "error": "failed to run docs_tool.py: %s" % exc}
    if proc.returncode != 0:
        # The script writes {ok:false} JSON to stderr on failure.
        try:
            parsed = json.loads(proc.stderr or "{}")
            return parsed if isinstance(parsed, dict) else {"ok": False, "error": (proc.stderr or "")[:400]}
        except ValueError:
            return {"ok": False, "error": (proc.stderr or "")[:400] or "docs_tool.py exited with code %d" % proc.returncode}
    try:
        payload_out = json.loads(proc.stdout or "{}")
    except ValueError as exc:
        return {"ok": False, "error": "docs_tool.py returned non-JSON: %s" % exc, "stdout": (proc.stdout or "")[:300]}
    if not isinstance(payload_out, dict):
        return {"ok": False, "error": "docs_tool.py returned a non-object JSON value"}
    return payload_out


def _err(message: str) -> str:
    return json.dumps({"ok": False, "error": message}, ensure_ascii=False)


def _bool_arg(args: dict, key: str, default: bool) -> bool:
    value = args.get(key)
    if value is None:
        return default
    return bool(value)


# ---------------------------------------------------------------------------
# docs_read — action "read"
# ---------------------------------------------------------------------------

DOCS_READ_SCHEMA = {
    "name": "docs_read",
    "description": (
        "Read DOCX, XLSX/XLSM, PPTX, or PDF. Workbook rows are bounded "
        "(default 1000 rows x 100 columns per sheet) and can target one "
        "sheet. Scanned PDF pages fall back to OCR when extracted text is "
        "sparse (local RapidOCR; no external API key configured). PPTX is "
        "strictly read-only."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "path": {"type": "string", "description": "Absolute path of the document to read (DOCX/XLSX/XLSM/PPTX/PDF)."},
            "ocr": {"type": "boolean", "description": "Enable OCR fallback for PDF pages with sparse text (default true)."},
            "max_pages": {"type": "integer", "minimum": 1, "maximum": 1000, "description": "Maximum PDF pages to read."},
            "sheet": {"type": "string", "description": "Worksheet name (XLSX/XLSM only)."},
            "max_rows": {"type": "integer", "minimum": 1, "maximum": 10000, "description": "Max workbook rows per sheet (default 1000)."},
            "max_columns": {"type": "integer", "minimum": 1, "maximum": 1000, "description": "Max workbook columns per sheet (default 100)."},
        },
        "required": ["path"],
    },
}


def _handle_docs_read(args: dict, **kw) -> str:
    path = str(args.get("path", "")).strip()
    if not path:
        return _err("path is required")
    payload: dict = {"action": "read", "path": path}
    if args.get("ocr") is not None:
        payload["ocr"] = _bool_arg(args, "ocr", True)
    if args.get("max_pages") is not None:
        payload["max_pages"] = int(args["max_pages"])
    if args.get("sheet"):
        payload["sheet"] = str(args["sheet"]).strip()
    if args.get("max_rows") is not None:
        payload["max_rows"] = int(args["max_rows"])
    if args.get("max_columns") is not None:
        payload["max_columns"] = int(args["max_columns"])
    return json.dumps(_call(payload, timeout=_READ_TIMEOUT), ensure_ascii=False)


# ---------------------------------------------------------------------------
# docs_inspect_template — action "read" (+ inspect_template marker)
# ---------------------------------------------------------------------------

DOCS_INSPECT_SCHEMA = {
    "name": "docs_inspect_template",
    "description": (
        "Read-only DOCX form inspection. Lists placeholders, content "
        "controls, merge fields, and conservative label-after-colon blank "
        "lines such as '姓名：____'. Use these exact keys before filling; it "
        "never edits the template."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "path": {"type": "string", "description": "Absolute path of the DOCX template to inspect."},
        },
        "required": ["path"],
    },
}


def _handle_docs_inspect(args: dict, **kw) -> str:
    path = str(args.get("path", "")).strip()
    if not path:
        return _err("path is required")
    result = _call({"action": "read", "path": path, "inspect_template": True}, timeout=_READ_TIMEOUT)
    if not result.get("ok"):
        return json.dumps(result, ensure_ascii=False)
    return json.dumps(
        {
            "ok": True,
            "path": result.get("path"),
            "fillableFields": result.get("fillableFields") or [],
            "contentControls": result.get("contentControls") or [],
            "fields": result.get("fields") or [],
        },
        ensure_ascii=False,
    )


# ---------------------------------------------------------------------------
# docs_fill_template — action "fill"
# ---------------------------------------------------------------------------

DOCS_FILL_SCHEMA = {
    "name": "docs_fill_template",
    "description": (
        "Fill a DOCX template while preserving unaffected run formatting. "
        "Supports split placeholders, hyperlinks, tables, headers/footers, "
        "fields, content controls, and exact label-after-colon blank lines. "
        "Automatically fits overlong blank-line values down to a bounded "
        "minimum and returns a layout audit. Writes a NEW file; the template "
        "is never modified."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "template": {"type": "string", "description": "Absolute path of the DOCX template to fill."},
            "output": {"type": "string", "description": "Absolute path of the NEW output DOCX (must not exist yet, must differ from template)."},
            "values": {
                "type": "object",
                "additionalProperties": {"type": "string"},
                "description": "Mapping of template key (placeholder/content control/field/label) to string value.",
            },
            "fit_text": {"type": "boolean", "description": "Shrink overlong values into blank capacity (default true)."},
            "min_font_pt": {"type": "number", "minimum": 6, "maximum": 14, "description": "Smallest fitted font size in points (default 8)."},
        },
        "required": ["template", "output", "values"],
    },
}


def _handle_docs_fill(args: dict, **kw) -> str:
    template = str(args.get("template", "")).strip()
    output = str(args.get("output", "")).strip()
    values = args.get("values")
    if not template:
        return _err("template is required")
    if not output:
        return _err("output is required")
    if not isinstance(values, dict) or not values:
        return _err("values must be a non-empty object")
    payload: dict = {
        "action": "fill",
        "template": template,
        "output": output,
        "values": {str(key): str(value) for key, value in values.items()},
        "fit_text": _bool_arg(args, "fit_text", True),
        "min_font_pt": float(args.get("min_font_pt", 8.0)),
    }
    return json.dumps(_call(payload, timeout=_FILL_TIMEOUT), ensure_ascii=False)


# ---------------------------------------------------------------------------
# Registration
# ---------------------------------------------------------------------------


def register(ctx) -> None:
    """Register the three docs tools into the registry-derived ``docs`` toolset.

    Called once by the plugin loader. ``get_toolset("docs")`` picks them up
    without touching core toolsets.
    """
    ctx.register_tool(
        name="docs_read",
        toolset="docs",
        schema=DOCS_READ_SCHEMA,
        handler=_handle_docs_read,
        description=DOCS_READ_SCHEMA["description"],
        emoji="\U0001F4C4",  # 📄
    )
    ctx.register_tool(
        name="docs_fill_template",
        toolset="docs",
        schema=DOCS_FILL_SCHEMA,
        handler=_handle_docs_fill,
        description=DOCS_FILL_SCHEMA["description"],
        emoji="\U0001F4DD",  # 📝
    )
    ctx.register_tool(
        name="docs_inspect_template",
        toolset="docs",
        schema=DOCS_INSPECT_SCHEMA,
        handler=_handle_docs_inspect,
        description=DOCS_INSPECT_SCHEMA["description"],
        emoji="\U0001F50D",  # 🔍
    )
