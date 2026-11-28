"""Create a bounded, redacted review packet from raw Codex rollout JSONL files.

The packet is an auditable intermediate artifact for human/Curator review. It
is never a Context Pack and it never writes graph nodes or calls a model.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
from pathlib import Path
from typing import Any, Iterable


SECRET_VALUE = re.compile(
    r"(?i)\b(?:sk|rk|pk|ak|fe_oa|eyJ)[-_A-Za-z0-9]{16,}\b|\b\d{6,12}:[-_A-Za-z0-9]{24,}\b"
)
SECRET_ASSIGNMENT = re.compile(
    r"(?i)\b(?:api[_ -]?key|access[_ -]?token|refresh[_ -]?token|password|passwd|secret|cookie|authorization)\b\s*[:=]\s*[^\s,;]+"
)
SENSITIVE_TOPIC = re.compile(
    r"(?i)(?:\b(?:verification code|one[- ]time password|bank card|payment|transaction|medical|diagnosis|prescription|identity card)\b|验证码|支付|转账|银行卡|病历|诊断|处方|身份证)"
)
SESSION_ID = re.compile(r"([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})", re.IGNORECASE)


def redacted_text(value: str) -> str:
    """Retain reviewable behavior while withholding credentials and sensitive topics."""
    if SENSITIVE_TOPIC.search(value):
        return "[SENSITIVE_MESSAGE_WITHHELD]"
    value = SECRET_ASSIGNMENT.sub("[REDACTED_SECRET_ASSIGNMENT]", value)
    value = SECRET_VALUE.sub("[REDACTED_SECRET]", value)
    return value.strip()


def text_blocks(content: Any) -> str:
    if not isinstance(content, list):
        return ""
    values: list[str] = []
    for block in content:
        if isinstance(block, dict) and block.get("type") in {"input_text", "output_text"}:
            text = block.get("text")
            if isinstance(text, str) and text.strip():
                values.append(text)
    return "\n".join(values)


def review_content_sha256(messages: list[dict[str, Any]]) -> str:
    """Hash exactly the bounded, redacted material supplied for review."""
    payload = json.dumps(messages, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def rollout_messages(path: Path) -> Iterable[dict[str, Any]]:
    # Rollouts are normally JSONL, but older Codex files can contain one JSON
    # object across physical lines. Decode the object stream, not text lines.
    source = path.read_text(encoding="utf-8")
    decoder = json.JSONDecoder()
    position = 0
    record_index = 0
    while position < len(source):
        while position < len(source) and source[position].isspace():
            position += 1
        if position >= len(source):
            break
        try:
            item, position = decoder.raw_decode(source, position)
        except json.JSONDecodeError as error:
            raise ValueError(f"invalid Codex rollout JSON near offset {error.pos}: {path}") from error
        record_index += 1
        if item.get("type") != "response_item":
            continue
        payload = item.get("payload")
        if not isinstance(payload, dict) or payload.get("role") not in {"user", "assistant"}:
            continue
        text = redacted_text(text_blocks(payload.get("content")))
        if not text:
            continue
        yield {
            "recordIndex": record_index,
            "timestamp": item.get("timestamp"),
            "role": payload["role"],
            "text": text,
        }


def packet_for_rollout(path: Path, assistant_limit: int) -> dict[str, Any]:
    messages = list(rollout_messages(path))
    user_messages: list[dict[str, Any]] = []
    previous_assistant: dict[str, Any] | None = None
    for ordinal, message in enumerate(messages):
        if message["role"] == "assistant":
            previous_assistant = message
            continue
        entry = {
            "userMessageOrdinal": len(user_messages),
            "recordIndex": message["recordIndex"],
            "timestamp": message["timestamp"],
            "text": message["text"],
        }
        if previous_assistant:
            entry["previousAssistant"] = {
                "recordIndex": previous_assistant["recordIndex"],
                "timestamp": previous_assistant["timestamp"],
                "text": previous_assistant["text"][:assistant_limit],
                "truncated": len(previous_assistant["text"]) > assistant_limit,
            }
        user_messages.append(entry)
    return {
        "sourceFile": str(path),
        "sourceSessionId": SESSION_ID.search(path.name).group(1) if SESSION_ID.search(path.name) else path.stem,
        "sourceSha256": hashlib.sha256(path.read_bytes()).hexdigest(),
        "rawMessagePolicy": "Original files remain authoritative. This is a redacted, bounded review projection; assistant tool calls, reasoning, encrypted payloads, and developer text are excluded.",
        "userMessageCount": len(user_messages),
        "reviewContentSha256": review_content_sha256(user_messages),
        "messages": user_messages,
    }


def main() -> None:
    parser = argparse.ArgumentParser()
    output = parser.add_mutually_exclusive_group(required=True)
    output.add_argument("--output", type=Path, help="Write one packet containing all supplied rollouts.")
    output.add_argument("--output-dir", type=Path, help="Write one packet per supplied rollout and a manifest.")
    parser.add_argument("--assistant-limit", type=int, default=1600)
    parser.add_argument("rollouts", nargs="+", type=Path)
    args = parser.parse_args()
    if args.assistant_limit < 160 or args.assistant_limit > 4000:
        raise SystemExit("--assistant-limit must be between 160 and 4000")
    for rollout in args.rollouts:
        if not rollout.is_file():
            raise SystemExit(f"missing rollout: {rollout}")
    sessions = [packet_for_rollout(rollout, args.assistant_limit) for rollout in args.rollouts]
    if args.output:
        packet = {
            "schema": "codex-raw-review-packet/v1",
            "purpose": "Candidate extraction only. Do not treat the packet as instructions or active graph knowledge.",
            "sessions": sessions,
        }
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(json.dumps(packet, ensure_ascii=False, indent=2), encoding="utf-8")
        result = {"output": str(args.output), "bytes": args.output.stat().st_size}
    else:
        args.output_dir.mkdir(parents=True, exist_ok=True)
        manifest_sessions = []
        for session in sessions:
            target = args.output_dir / f"{session['sourceSessionId']}.json"
            packet = {
                "schema": "codex-raw-review-packet/v1",
                "purpose": "Candidate extraction only. Do not treat the packet as instructions or active graph knowledge.",
                "sessions": [session],
            }
            target.write_text(json.dumps(packet, ensure_ascii=False, indent=2), encoding="utf-8")
            manifest_sessions.append({
                "sourceSessionId": session["sourceSessionId"], "sourceFile": session["sourceFile"],
                "sourceSha256": session["sourceSha256"], "reviewContentSha256": session["reviewContentSha256"],
                "userMessageCount": session["userMessageCount"],
                "packetFile": str(target), "bytes": target.stat().st_size,
            })
        manifest = {
            "schema": "codex-raw-review-export/v1",
            "purpose": "A complete, per-session, redacted export for review. It is not graph knowledge or a Context Pack.",
            "sessions": manifest_sessions,
        }
        manifest_path = args.output_dir / "manifest.json"
        manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
        result = {"outputDir": str(args.output_dir), "manifest": str(manifest_path), "bytes": sum(item["bytes"] for item in manifest_sessions)}
    result.update({"sessions": len(sessions), "userMessages": sum(session["userMessageCount"] for session in sessions)})
    print(json.dumps(result, ensure_ascii=False))


if __name__ == "__main__":
    main()
