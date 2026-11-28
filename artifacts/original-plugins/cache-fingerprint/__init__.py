"""Record hash-only request fingerprints for Aether cache diagnosis."""
from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

OUT = Path(r"<DATA_ROOT>")


def _digest(value: Any) -> str:
    if not isinstance(value, str):
        value = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(value.encode("utf-8", errors="replace")).hexdigest()


def _message_fingerprint(message: dict[str, Any]) -> dict[str, Any]:
    content = message.get("content")
    if isinstance(content, str):
        content_len = len(content)
    else:
        content_len = len(json.dumps(content, ensure_ascii=False, default=str))
    return {
        "role": message.get("role"),
        "content_len": content_len,
        "content_sha256": _digest(content),
        "tool_call_count": len(message.get("tool_calls") or []),
        "tool_call_sha256": _digest(message.get("tool_calls") or []),
        "tool_call_id_present": bool(message.get("tool_call_id")),
    }


def on_pre_api_request(**kwargs: Any) -> None:
    if str(kwargs.get("provider") or "").lower() != "aether":
        return
    request = kwargs.get("request") or {}
    body = request.get("body") if isinstance(request, dict) else {}
    if not isinstance(body, dict):
        return
    messages = body.get("messages") or body.get("input") or []
    if not isinstance(messages, list):
        messages = []
    tools = body.get("tools") or []
    tool_names = []
    for tool in tools:
        if isinstance(tool, dict):
            fn = tool.get("function") if isinstance(tool.get("function"), dict) else tool
            tool_names.append(str(fn.get("name") or tool.get("type") or ""))
    developer = next((m for m in messages if isinstance(m, dict) and m.get("role") in {"system", "developer"}), {})
    dev_text = developer.get("content") if isinstance(developer, dict) else ""
    skills_start = dev_text.find("<available_skills>") if isinstance(dev_text, str) else -1
    skills_end = dev_text.find("</available_skills>", skills_start) if skills_start >= 0 else -1
    skills = dev_text[skills_start:skills_end + len("</available_skills>")] if skills_end >= 0 else ""
    record = {
        "at": datetime.now(timezone.utc).isoformat(),
        "session_id": str(kwargs.get("session_id") or ""),
        "platform": str(kwargs.get("platform") or ""),
        "api_call_count": kwargs.get("api_call_count"),
        "approx_input_tokens": kwargs.get("approx_input_tokens"),
        "developer_len": len(dev_text) if isinstance(dev_text, str) else 0,
        "developer_sha256": _digest(dev_text),
        "skills_len": len(skills),
        "skills_sha256": _digest(skills),
        "tool_count": len(tools),
        "tool_names": tool_names,
        "tools_sha256": _digest(tools),
        "prompt_cache_key": str(body.get("prompt_cache_key") or ""),
        "messages": [_message_fingerprint(m) for m in messages if isinstance(m, dict)],
    }
    OUT.parent.mkdir(parents=True, exist_ok=True)
    with OUT.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(record, ensure_ascii=False, separators=(",", ":")) + "\n")


def register(ctx: Any) -> None:
    ctx.register_hook("pre_api_request", on_pre_api_request)
