"""Tavily web search + extract via the rotating API-key pool.

Thin Hermes adapter over the OpenClaw ``tavily-rotating`` rotation core,
ported faithfully from ``<DATA_ROOT>``.
Keys come from the shared ``keys.txt`` file and quota/health state lives in the
same ``.tavily-state.json`` ledger, so Hermes and the OpenClaw plugin (plus the
tavily-rotating-mcp server) never double-spend the monthly budget.

Rotation rules (kept identical to the TS core):

- candidates = keys that are not exhausted, past their 60s cooldown, and under
  the 990/month soft limit; chosen round-robin across candidates.
- HTTP 401/403 -> the key is marked exhausted for the rest of the month.
- network errors / other HTTP failures -> 60s cooldown for that key.
- month rollover resets usage, exhaustion, and cooldown.

Env overrides (optional): ``TAVILY_API_KEYS_FILE``, ``TAVILY_STATE_FILE``,
``TAVILY_API_KEYS`` (comma-separated pool when the keys file is missing).
"""

from __future__ import annotations

import json
import logging
import os
import tempfile
import time
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from typing import Any, Dict, Iterator, List

from agent.web_search_provider import WebSearchProvider

logger = logging.getLogger(__name__)

_COOLDOWN_MS = 60_000
_MONTHLY_SOFT_LIMIT = 990
_TAVILY_ENDPOINT = "https://api.tavily.com"
_LEDGER_LOCK_TIMEOUT_S = 10.0
_LEDGER_LOCK_POLL_S = 0.05
_DEFAULT_KEYS_FILE = r"<DATA_ROOT>"
_DEFAULT_STATE_FILE = r"<DATA_ROOT>"


def _current_month() -> str:
    """Match the TS ``${year}-${month+1}`` format (no zero padding)."""
    now = datetime.now(timezone.utc)
    return f"{now.year}-{now.month}"


def _read_keys(keys_file: str | None = None) -> List[str]:
    """Read the rotating key pool: keys file first, TAVILY_API_KEYS fallback."""
    file = keys_file or os.environ.get("TAVILY_API_KEYS_FILE") or _DEFAULT_KEYS_FILE
    try:
        with open(file, "r", encoding="utf-8") as handle:
            lines = [line.strip() for line in handle.read().splitlines()]
        keys = [line for line in lines if line and not line.startswith("#")]
        if keys:
            return keys
    except OSError:
        pass
    pooled = (os.environ.get("TAVILY_API_KEYS") or "").strip()
    if pooled:
        return [key.strip() for key in pooled.split(",") if key.strip()]
    return []


def _load_ledger(state_file: str, keys: List[str]) -> Dict[str, Any]:
    """Load the shared quota ledger; reset on month change like the TS core."""
    month = _current_month()
    saved = None
    try:
        with open(state_file, "r", encoding="utf-8") as handle:
            raw = json.load(handle)
        if raw.get("month") == month:
            saved = raw
    except (OSError, ValueError):
        saved = None
    known = (saved or {}).get("keys") or {}
    ledger: Dict[str, Any] = {"version": 1, "month": month, "keys": {}}
    for key in keys:
        entry = known.get(key) or {}
        ledger["keys"][key] = {
            "monthlyUsage": int(entry.get("monthlyUsage") or 0),
            "exhausted": bool(entry.get("exhausted")),
            "cooldownUntil": int(entry.get("cooldownUntil") or 0),
            "lastUsedAt": int(entry.get("lastUsedAt") or 0),
        }
    return ledger


@contextmanager
def _ledger_lock(state_file: str, timeout: float = _LEDGER_LOCK_TIMEOUT_S) -> Iterator[None]:
    """Serialize the shared JSON ledger across profile processes.

    Windows uses a one-byte ``msvcrt`` advisory lock; POSIX uses ``fcntl`` so
    the same code remains testable outside Windows. The lock is bounded: a
    crashed writer cannot block searches forever.
    """
    lock_path = state_file + ".lock"
    parent = os.path.dirname(lock_path) or "."
    os.makedirs(parent, exist_ok=True)
    handle = open(lock_path, "a+b")
    acquired = False
    started = time.monotonic()
    try:
        while True:
            try:
                if os.fstat(handle.fileno()).st_size == 0:
                    handle.write(b"0")
                    handle.flush()
                handle.seek(0)
                if os.name == "nt":
                    import msvcrt
                    msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                acquired = True
                break
            except (BlockingIOError, OSError):
                if time.monotonic() - started >= timeout:
                    raise TimeoutError(f"Tavily ledger lock timeout after {timeout:.1f}s")
                time.sleep(_LEDGER_LOCK_POLL_S)
        yield
    finally:
        if acquired:
            try:
                handle.seek(0)
                if os.name == "nt":
                    import msvcrt
                    msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
            except OSError:
                pass
        handle.close()


def _save_ledger_unlocked(state_file: str, ledger: Dict[str, Any]) -> None:
    """Atomically replace the ledger; caller must hold ``_ledger_lock``."""
    parent = os.path.dirname(state_file) or "."
    os.makedirs(parent, exist_ok=True)
    fd, temp_path = tempfile.mkstemp(
        prefix=f".tavily-state-{uuid.uuid4().hex[:8]}-",
        suffix=".tmp",
        dir=parent,
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            json.dump(ledger, handle, indent=2)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp_path, state_file)
    finally:
        try:
            os.unlink(temp_path)
        except FileNotFoundError:
            pass


def _save_ledger(state_file: str, ledger: Dict[str, Any]) -> None:
    """Best-effort lock + atomic ledger write for compatibility callers."""
    try:
        with _ledger_lock(state_file):
            _save_ledger_unlocked(state_file, ledger)
    except (OSError, TimeoutError) as exc:
        logger.warning("Tavily ledger write skipped: %s", exc)


def _reserve_key(state_file: str, keys: List[str]) -> str:
    """Choose and persist a key reservation under one ledger transaction."""
    with _ledger_lock(state_file):
        ledger = _load_ledger(state_file, keys)
        now = int(time.time() * 1000)
        candidates = [
            key for key in keys
            if not ledger["keys"][key]["exhausted"]
            and ledger["keys"][key]["cooldownUntil"] <= now
            and ledger["keys"][key]["monthlyUsage"] < _MONTHLY_SOFT_LIMIT
        ]
        if not candidates:
            raise ValueError("all Tavily keys are exhausted, cooling down, or over the monthly soft limit")
        key = min(candidates, key=lambda item: int(ledger["keys"][item].get("lastUsedAt") or 0))
        state = ledger["keys"][key]
        state["lastUsedAt"] = max(now, int(state.get("lastUsedAt") or 0) + 1)
        _save_ledger_unlocked(state_file, ledger)
        return key


def _record_key_result(state_file: str, keys: List[str], key: str, result: str) -> None:
    """Merge one request result into the latest ledger under the same lock."""
    with _ledger_lock(state_file):
        ledger = _load_ledger(state_file, keys)
        state = ledger["keys"].setdefault(key, {
            "monthlyUsage": 0, "exhausted": False, "cooldownUntil": 0, "lastUsedAt": 0,
        })
        now = int(time.time() * 1000)
        if result in {"success", "http_error"}:
            state["monthlyUsage"] = int(state.get("monthlyUsage") or 0) + 1
        if result == "unauthorized":
            state["exhausted"] = True
        elif result in {"network", "http_error"}:
            state["cooldownUntil"] = max(
                int(state.get("cooldownUntil") or 0), now + _COOLDOWN_MS
            )
        _save_ledger_unlocked(state_file, ledger)


class _Rotation:
    """Round-robin key picker with the shared quota/health ledger.

    Fix: keep the round-robin cursor in the LEDGER (persisted), not in
    memory. With per-process cursors, every profile process (main/docs/
    operator/social) started from key 0 and hammered the first healthy key,
    while concurrent ledger writes raced (read-modify-write). The cursor is
    now stored per-key as ``lastUsedAt`` and the picker scans forward from
    the least-recently-used key, so concurrent processes naturally spread
    load even without a shared cursor.
    """

    def __init__(self) -> None:
        self.keys = _read_keys()
        self.state_file = os.environ.get("TAVILY_STATE_FILE") or _DEFAULT_STATE_FILE
        self.ledger = _load_ledger(self.state_file, self.keys)

    def _pick_key(self, candidates: List[str], now: int) -> str:
        """Pick the least-recently-used candidate (spreads load across
        processes even without a shared cursor)."""
        if len(candidates) == 1:
            return candidates[0]
        # lastUsedAt: 0 = never used -> picked first (matches original
        # behavior of starting from the head of the pool).
        def _last_used(key: str) -> int:
            entry = self.ledger["keys"].get(key) or {}
            return int(entry.get("lastUsedAt") or 0)

        return min(candidates, key=_last_used)

    def pick_and_call(self, path: str, body: Dict[str, Any]) -> Dict[str, Any]:
        import httpx

        keys, state_file = self.keys, self.state_file
        max_attempts = min(3, len(keys)) or 1
        last_error = ""
        for attempt in range(1, max_attempts + 1):
            key = _reserve_key(state_file, keys)
            now = int(time.time() * 1000)
            payload = dict(body)
            payload["api_key"] = key
            try:
                response = httpx.post(f"{_TAVILY_ENDPOINT}{path}", json=payload, timeout=45.0)
            except httpx.HTTPError:
                _record_key_result(state_file, keys, key, "network")
                last_error = f"network error on attempt {attempt}; key cooled down"
                continue
            if response.status_code >= 400:
                result = "unauthorized" if response.status_code in (401, 403) else "http_error"
                _record_key_result(state_file, keys, key, result)
                if result == "unauthorized":
                    last_error = f"HTTP {response.status_code}; key marked exhausted"
                else:
                    last_error = f"HTTP {response.status_code}; key cooled down"
                continue
            _record_key_result(state_file, keys, key, "success")
            return response.json()
        raise ValueError(f"Tavily request failed after {max_attempts} key attempt(s): {last_error}")


class TavilyRotatingProvider(WebSearchProvider):
    """Tavily search + extract over the rotating key pool."""

    def __init__(self) -> None:
        # One shared rotation instance for the provider's lifetime so the
        # round-robin cursor actually advances across calls. Before this, each
        # search/extract built a fresh _Rotation (cursor=0), so the pool always
        # picked the first healthy key and the other keys were never used.
        self._rotation = _Rotation()

    @property
    def name(self) -> str:
        return "tavily-rotating"

    @property
    def display_name(self) -> str:
        return "Tavily (rotating pool)"

    def is_available(self) -> bool:
        return bool(_read_keys())

    def supports_search(self) -> bool:
        return True

    def supports_extract(self) -> bool:
        return True

    def search(self, query: str, limit: int = 5) -> Dict[str, Any]:
        """Execute a Tavily search through the rotating key pool."""
        try:
            from tools.interrupt import is_interrupted

            if is_interrupted():
                return {"success": False, "error": "Interrupted"}
            rotation = self._rotation
            try:
                bounded = min(max(int(limit or 5), 1), 20)
            except (TypeError, ValueError):
                bounded = 5
            payload = rotation.pick_and_call(
                "/search",
                {"query": query, "search_depth": "basic", "max_results": bounded},
            )
            web = []
            for index, result in enumerate(payload.get("results", [])):
                web.append(
                    {
                        "title": str(result.get("title", "")),
                        "url": str(result.get("url", "")),
                        "description": str(result.get("content", "")),
                        "position": index + 1,
                    }
                )
            return {"success": True, "data": {"web": web}}
        except ValueError as exc:
            return {"success": False, "error": str(exc)}
        except Exception as exc:  # noqa: BLE001 — incl. httpx errors
            logger.warning("tavily-rotating search error: %s", exc)
            return {"success": False, "error": f"Tavily rotating search failed: {exc}"}

    def extract(self, urls: List[str], **kwargs: Any) -> List[Dict[str, Any]]:
        """Extract content from URLs through the rotating key pool."""
        try:
            from tools.interrupt import is_interrupted

            if is_interrupted():
                return [{"url": u, "error": "Interrupted", "title": ""} for u in urls]
            rotation = self._rotation
            payload = rotation.pick_and_call(
                "/extract",
                {"urls": list(urls), "include_images": False},
            )
            documents: List[Dict[str, Any]] = []
            for result in payload.get("results", []):
                url = str(result.get("url", ""))
                raw = str(result.get("raw_content", "") or result.get("content", ""))
                title = str(result.get("title", ""))
                documents.append(
                    {
                        "url": url,
                        "title": title,
                        "content": raw,
                        "raw_content": raw,
                        "metadata": {"sourceURL": url, "title": title},
                    }
                )
            for fail in payload.get("failed_results", []):
                url = str(fail.get("url", ""))
                documents.append(
                    {
                        "url": url,
                        "title": "",
                        "content": "",
                        "raw_content": "",
                        "error": str(fail.get("error", "extraction failed")),
                        "metadata": {"sourceURL": url},
                    }
                )
            for fail_url in payload.get("failed_urls", []):
                url = str(fail_url)
                documents.append(
                    {
                        "url": url,
                        "title": "",
                        "content": "",
                        "raw_content": "",
                        "error": "extraction failed",
                        "metadata": {"sourceURL": url},
                    }
                )
            return documents
        except ValueError as exc:
            return [{"url": u, "title": "", "content": "", "error": str(exc)} for u in urls]
        except Exception as exc:  # noqa: BLE001
            logger.warning("tavily-rotating extract error: %s", exc)
            return [
                {"url": u, "title": "", "content": "", "error": f"Tavily rotating extract failed: {exc}"}
                for u in urls
            ]

    def get_setup_schema(self) -> Dict[str, Any]:
        return {
            "name": "Tavily (rotating pool)",
            "badge": "paid",
            "tag": "Search + extract backed by the rotating Tavily key pool (shared quota ledger).",
            "env_vars": [
                {
                    "key": "TAVILY_API_KEYS_FILE",
                    "prompt": "Path to the rotating keys file (default: <DATA_ROOT> code\\tavily-rotating-mcp\\keys.txt)",
                    "url": "https://tavily.com/",
                },
            ],
        }
