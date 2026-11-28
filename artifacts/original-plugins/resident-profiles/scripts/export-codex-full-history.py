"""Export a lossless, per-session Codex history bundle for offline review.

The bundle contains an exact copy of every supplied rollout plus a convenient
user/assistant dialogue projection.  It never writes graph data, Context Packs,
or model prompts.  Failed/locked files stay visible in the manifest so a later
resume can finish the export without treating partial work as complete.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import tempfile
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Iterator


SESSION_ID = re.compile(
    r"([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})",
    re.IGNORECASE,
)


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def atomic_json_write(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary_name = tempfile.mkstemp(
        prefix=f".{path.name}.", suffix=".tmp", dir=path.parent
    )
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8", newline="\n") as stream:
            json.dump(value, stream, ensure_ascii=False, indent=2)
            stream.write("\n")
        os.replace(temporary_name, path)
    except BaseException:
        try:
            os.unlink(temporary_name)
        except FileNotFoundError:
            pass
        raise


def object_stream(path: Path) -> Iterator[tuple[int, dict[str, Any]]]:
    """Decode Codex rollout objects even when an object spans physical lines."""
    source = path.read_text(encoding="utf-8")
    decoder = json.JSONDecoder()
    position = 0
    index = 0
    while position < len(source):
        while position < len(source) and source[position].isspace():
            position += 1
        if position >= len(source):
            return
        try:
            item, position = decoder.raw_decode(source, position)
        except json.JSONDecodeError as error:
            raise ValueError(f"invalid JSON object near offset {error.pos}") from error
        index += 1
        if isinstance(item, dict):
            yield index, item


def text_blocks(content: Any) -> list[dict[str, str]]:
    if not isinstance(content, list):
        return []
    result: list[dict[str, str]] = []
    for block in content:
        if not isinstance(block, dict):
            continue
        block_type = block.get("type")
        text = block.get("text")
        if block_type in {"input_text", "output_text"} and isinstance(text, str):
            result.append({"type": block_type, "text": text})
    return result


def dialogue_projection(path: Path, session_id: str, source_hash: str) -> dict[str, Any]:
    messages: list[dict[str, Any]] = []
    for record_index, item in object_stream(path):
        if item.get("type") != "response_item":
            continue
        payload = item.get("payload")
        if not isinstance(payload, dict) or payload.get("role") not in {"user", "assistant"}:
            continue
        blocks = text_blocks(payload.get("content"))
        if blocks:
            messages.append(
                {
                    "recordIndex": record_index,
                    "timestamp": item.get("timestamp"),
                    "role": payload["role"],
                    "content": blocks,
                }
            )
    return {
        "schema": "codex-full-dialogue-projection/v1",
        "purpose": (
            "A lossless user/assistant dialogue projection for per-session review. "
            "The copied rollout is authoritative for all other event types."
        ),
        "sourceSessionId": session_id,
        "sourceFile": str(path),
        "sourceSha256": source_hash,
        "messages": messages,
    }


def relative_raw_path(source_root: Path, source: Path) -> Path:
    try:
        return source.relative_to(source_root)
    except ValueError as error:
        raise ValueError(f"source is outside --source-root: {source}") from error


def session_id_for(path: Path) -> str:
    match = SESSION_ID.search(path.name)
    if not match:
        raise ValueError(f"rollout filename lacks a session id: {path.name}")
    return match.group(1).lower()


def export_one(source_root: Path, output_dir: Path, source: Path, resume: bool) -> dict[str, Any]:
    session_id = session_id_for(source)
    relative = relative_raw_path(source_root, source)
    raw_copy = output_dir / "raw" / relative
    transcript = output_dir / "dialogues" / f"{session_id}.json"

    entry: dict[str, Any] = {
        "sourceSessionId": session_id,
        "sourceFile": str(source),
        "rawCopy": str(raw_copy),
        "dialogueProjection": str(transcript),
        "sourceBytes": source.stat().st_size,
        "status": "failed",
    }
    try:
        source_hash = sha256(source)
        entry["sourceSha256"] = source_hash
        needs_copy = True
        if resume and raw_copy.is_file() and raw_copy.stat().st_size == source.stat().st_size:
            needs_copy = sha256(raw_copy) != source_hash
        if needs_copy:
            raw_copy.parent.mkdir(parents=True, exist_ok=True)
            temporary = raw_copy.with_name(f".{raw_copy.name}.partial")
            shutil.copyfile(source, temporary)
            if sha256(temporary) != source_hash:
                temporary.unlink(missing_ok=True)
                raise ValueError("copied raw file hash mismatch")
            os.replace(temporary, raw_copy)
        # Build the review projection from the verified archive copy, never from
        # a live rollout that may receive additional events while exporting.
        projection = dialogue_projection(raw_copy, session_id, source_hash)
        projection["sourceFile"] = str(source)
        projection["archiveRawCopy"] = str(raw_copy)
        atomic_json_write(transcript, projection)
        entry.update(
            {
                "status": "complete",
                "dialogueMessageCount": len(projection["messages"]),
                "dialogueSha256": sha256(transcript),
            }
        )
    except (OSError, UnicodeError, ValueError) as error:
        entry["error"] = str(error)
    return entry


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--source-root", type=Path, required=True)
    parser.add_argument("--output-dir", type=Path, required=True)
    parser.add_argument(
        "--resume",
        action="store_true",
        help="Reuse only raw copies whose size and SHA-256 still match their source.",
    )
    args = parser.parse_args()
    source_root = args.source_root.resolve()
    output_dir = args.output_dir.resolve()
    if not source_root.is_dir():
        raise SystemExit(f"missing source root: {source_root}")
    if output_dir.exists() and any(output_dir.iterdir()) and not args.resume:
        raise SystemExit(f"output directory is not empty; use --resume: {output_dir}")

    sources = sorted(source_root.rglob("rollout-*.jsonl"))
    entries = [export_one(source_root, output_dir, source, args.resume) for source in sources]
    manifest = {
        "schema": "codex-full-history-export/v1",
        "purpose": (
            "Lossless local archive and per-session review input. It is not graph knowledge, "
            "a Context Pack, or a model prompt."
        ),
        "generatedAt": datetime.now(UTC).isoformat(),
        "sourceRoot": str(source_root),
        "entries": entries,
        "summary": {
            "sessionCount": len(entries),
            "completeCount": sum(entry["status"] == "complete" for entry in entries),
            "failedCount": sum(entry["status"] != "complete" for entry in entries),
            "sourceBytes": sum(entry["sourceBytes"] for entry in entries),
        },
    }
    atomic_json_write(output_dir / "manifest.json", manifest)
    print(json.dumps(manifest["summary"], ensure_ascii=False))


if __name__ == "__main__":
    main()
