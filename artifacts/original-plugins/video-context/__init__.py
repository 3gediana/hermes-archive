"""video-context — let natively video-capable models watch videos themselves.

``video_watch`` attaches the VIDEO ITSELF (local file or http/https direct
URL) to the calling model's context as a multimodal part, so the model that
answers is the model that watches. It never delegates to a backend/auxiliary
vision model and returns no generated textual description of the footage —
that delegation shape (config `auxiliary.video` routing / video_analyze) is
explicitly rejected by the user (2026-10-07).

Registration is gated on the default model declaring video input capability:
``model.supports_video`` (top level) or ``providers.<p>.models.<m>.supports_video``
/ ``video`` alias in the data-root config.yaml — the same override chain shape
hermes' image_routing uses for ``supports_vision``. Models without the
capability never see the tool at all. Config is hot-read: the gate takes
effect at the next toolset resolution.
"""
from __future__ import annotations

import base64
import ipaddress
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import urllib.parse
import urllib.request
from pathlib import Path

# Inline-payload budget for base64 attachment (raw bytes BEFORE encoding).
# Env-tunable; 20MB keeps the base64 form (~27MB) inside common provider caps.
_VIDEO_MAX_BYTES = int(os.environ.get("VIDEO_MAX_BYTES", str(20 * 1024 * 1024)))
_DOWNLOAD_TIMEOUT = 120.0
_MAX_REDIRECTS = 5
_HTTP_TIMEOUT = 30.0

# File extensions we are willing to attach (containers providers accept).
_VIDEO_SUFFIXES = {".mp4", ".webm", ".mov", ".m4v", ".mkv"}
# Databases are protected by data-root convention; never touch, never attach.
_FORBIDDEN_SUFFIXES = {".db", ".sqlite", ".sqlite3", ".db-wal", ".sqlite-wal"}

_TOOLSET = "video-context"


# --- capability gate ---------------------------------------------------------


def _data_root() -> Path:
    return Path(os.environ.get("HERMES_DATA_HOME") or Path(__file__).resolve().parents[2])


def _coerce_capability_bool(value) -> bool | None:
    """Mirror image_routing's bool coercion: accept bool or common string forms."""
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        stripped = value.strip().lower()
        if stripped in ("true", "yes", "1"):
            return True
        if stripped in ("false", "no", "0"):
            return False
    if isinstance(value, int):
        return bool(value)
    return None


def _read_model_block_without_yaml(cfg_path: Path) -> dict | None:
    """Minimal indent-aware scan for the top-level ``model:`` block.

    Enough for two scalar keys (``supports_video`` / ``video``); anything the
    scan cannot confidently read returns None so the caller reports failure
    instead of guessing. Never a general YAML parser.
    """
    try:
        lines = cfg_path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return None
    result: dict = {}
    in_model = False
    for raw in lines:
        if not raw.strip() or raw.lstrip().startswith("#"):
            continue
        indent = len(raw) - len(raw.lstrip(" "))
        key, _, value = raw.strip().partition(":")
        value = value.strip()
        if indent == 0:
            in_model = key == "model" and not value
            continue
        if in_model and indent >= 2 and value:
            result[key] = value
    return {"model": result} if result else None


def _default_model_supports_video() -> tuple[bool, str]:
    """Resolve the default model's video-input capability from data-root config.

    Returns (supports, reason) so the plugin load log can say exactly why the
    tool did or did not register. First hit wins, mirroring
    hermes-agent/agent/image_routing.py's supports_vision override chain:
    top-level ``model.supports_video`` -> ``providers.<p>.models.<m>`` entry.
    """
    cfg_path = _data_root() / "config.yaml"
    try:
        import yaml

        cfg = yaml.safe_load(cfg_path.read_text(encoding="utf-8")) or {}
    except ImportError:
        # Isolated-runtime gateways run ``python -I``: user site-packages (where
        # PyYAML lives on this box) is not importable there. The gate only needs
        # two scalar keys, so fall back to a minimal indent-aware scan instead of
        # degrading to "unreadable" (which would disable the gate's say entirely).
        cfg = _read_model_block_without_yaml(cfg_path)
        if cfg is None:
            return False, "config.yaml unreadable (no yaml module and fallback scan failed)"
    except Exception as exc:  # unreadable config = register nothing, loudly
        return False, f"config.yaml unreadable ({exc.__class__.__name__}: {exc})"

    model_cfg = cfg.get("model") or {}
    provider_name = str(model_cfg.get("provider") or "")
    default_model = str(model_cfg.get("default") or "")

    top = _coerce_capability_bool(model_cfg.get("supports_video", model_cfg.get("video")))
    if top is not None:
        return top, f"model.supports_video={top} (default={provider_name}/{default_model})"

    entry = ((cfg.get("providers") or {}).get(provider_name) or {}).get("models") or {}
    per_model = _coerce_capability_bool(
        (entry.get(default_model) or {}).get("supports_video", (entry.get(default_model) or {}).get("video"))
    ) if isinstance(entry.get(default_model), dict) else None
    if per_model is not None:
        return per_model, f"providers.{provider_name}.models.{default_model}.supports_video={per_model}"

    return False, (
        f"no supports_video declaration for default model {provider_name}/{default_model} — "
        "add `supports_video: true` under `model:` in config.yaml to unlock video_watch"
    )


# --- ffmpeg / ffprobe (env-first, never a drive-letter literal) ---------------


def _find_binary(name: str) -> str | None:
    env_key = f"VIDEO_{name.upper()}_PATH"
    candidate = os.environ.get(env_key)
    if candidate and os.path.isfile(candidate):
        return candidate
    return shutil.which(name)


def _probe_metadata(path: str) -> dict:
    """Best-effort duration/resolution via ffprobe; {} never blocks attachment."""
    ffprobe = _find_binary("ffprobe")
    if not ffprobe:
        return {}
    try:
        out = subprocess.run(
            [ffprobe, "-v", "error", "-print_format", "json", "-show_format", "-show_streams", path],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=30,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        if out.returncode != 0:
            return {}
        data = json.loads(out.stdout or "{}")
        meta: dict = {}
        fmt = data.get("format") or {}
        if fmt.get("duration"):
            meta["duration_s"] = round(float(fmt["duration"]), 1)
        for stream in data.get("streams") or []:
            if stream.get("codec_type") == "video" and stream.get("width") and stream.get("height"):
                meta["resolution"] = f"{stream['width']}x{stream['height']}"
                break
        return meta
    except Exception:
        return {}


def _clip(path: str, start_seconds: float, duration_seconds: float, dest: str) -> bool:
    """Fast (-c copy) clip; False when ffmpeg is missing or the clip fails."""
    ffmpeg = _find_binary("ffmpeg")
    if not ffmpeg:
        return False
    cmd = [ffmpeg, "-v", "error", "-y"]
    if start_seconds > 0:
        cmd += ["-ss", str(start_seconds)]
    cmd += ["-i", path]
    if duration_seconds > 0:
        cmd += ["-t", str(duration_seconds)]
    cmd += ["-c", "copy", dest]
    try:
        out = subprocess.run(
            cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=180,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        return out.returncode == 0 and os.path.isfile(dest) and os.path.getsize(dest) > 0
    except Exception:
        return False


# --- source validation --------------------------------------------------------


def _is_safe_remote_host(host: str) -> bool:
    """Reject private/loopback/link-local/resolved-internal targets (SSRF guard)."""
    if not host:
        return False
    try:
        infos = socket.getaddrinfo(host, None)
    except socket.gaierror:
        return False
    for info in infos:
        addr = info[4][0]
        try:
            ip = ipaddress.ip_address(addr.split("%")[0])
        except ValueError:
            return False
        if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved or ip.is_unspecified:
            return False
    return True


# Windows drive-letter paths ("<DATA_ROOT>") survive urlparse with scheme="d" —
# recognize them BEFORE the protocol whitelist rejects a bogus single-letter scheme.
_WINDOWS_DRIVE_RE = re.compile(r"^[A-Za-z]:[\\/]")


def _classify_source(source: str) -> tuple[str, str] | None:
    """('url', normalized) | ('file', abs path) | None (invalid)."""
    source = (source or "").strip().strip('"').strip("'")
    if not source:
        return None
    if not _WINDOWS_DRIVE_RE.match(source) and "\\" not in source:
        parsed = urllib.parse.urlparse(source)
        if parsed.scheme in ("http", "https"):
            if not parsed.hostname or not _is_safe_remote_host(parsed.hostname):
                return None
            return ("url", source)
        if parsed.scheme:  # file:, ftp:, ... — protocol whitelist is http/https only
            return None
    path = Path(source).expanduser()
    if not path.is_file():
        return None
    if path.suffix.lower() in _FORBIDDEN_SUFFIXES:
        return None
    return ("file", str(path.resolve()))


def _download(url: str, max_bytes: int) -> bytes:
    """Fetch with per-hop SSRF re-checks and a hard size ceiling."""
    current = url
    for _ in range(_MAX_REDIRECTS + 1):
        parsed = urllib.parse.urlparse(current)
        if parsed.scheme not in ("http", "https") or not _is_safe_remote_host(parsed.hostname or ""):
            raise ValueError("redirect target rejected (non-http(s) or private address)")
        req = urllib.request.Request(current, headers={"User-Agent": "hermes-video-context/0.1"})
        with urllib.request.urlopen(req, timeout=_HTTP_TIMEOUT) as resp:
            if resp.status in (301, 302, 303, 307, 308):
                location = resp.headers.get("Location")
                if not location:
                    raise ValueError("redirect without Location")
                current = urllib.parse.urljoin(current, location)
                continue
            length = resp.headers.get("Content-Length")
            if length and int(length) > max_bytes:
                raise ValueError(
                    f"remote video {int(length)} bytes exceeds VIDEO_MAX_BYTES={max_bytes}; "
                    "use start_seconds/duration_seconds to clip a smaller window"
                )
            chunks: list[bytes] = []
            total = 0
            while True:
                chunk = resp.read(256 * 1024)
                if not chunk:
                    break
                total += len(chunk)
                if total > max_bytes:
                    raise ValueError(
                        f"remote video exceeded VIDEO_MAX_BYTES={max_bytes} mid-stream; "
                        "clip a smaller window with start_seconds/duration_seconds"
                    )
                chunks.append(chunk)
            return b"".join(chunks)
    raise ValueError("too many redirects")


# --- tool handler --------------------------------------------------------------


def _metadata_text(source_desc: str, meta: dict, nbytes: int | None) -> str:
    bits = [f"[video attached for native viewing] {source_desc}"]
    if meta.get("duration_s") is not None:
        bits.append(f"duration {meta['duration_s']}s")
    if meta.get("resolution"):
        bits.append(f"resolution {meta['resolution']}")
    if nbytes is not None:
        bits.append(f"{nbytes} bytes")
    return " | ".join(bits)


def _handle_video_watch(args: dict) -> dict:
    source = str(args.get("source") or "").strip()
    start_seconds = max(0.0, float(args.get("start_seconds") or 0.0))
    duration_seconds = max(0.0, float(args.get("duration_seconds") or 0.0))
    # schema 声明 download 是 string enum（"true"/"false"）：bool("false") 是 True，
    # 显式传 "false" 会被误当 true 触发全量下载，必须按字符串语义解析。
    _dl = args.get("download")
    download = str(_dl).strip().lower() in ("true", "1", "yes") if _dl is not None else False

    classified = _classify_source(source)
    if classified is None:
        return {
            "error": (
                "invalid source: give an http(s) URL of a public host, or an existing local "
                "video file (.mp4/.webm/.mov/.m4v/.mkv)"
            )
        }
    kind, value = classified

    needs_clip = start_seconds > 0 or duration_seconds > 0
    temp_dir = None
    try:
        if kind == "url" and not download and not needs_clip:
            # Direct pass-through: provider fetches the URL itself (OpenRouter/
            # OpenAI-style direct links). Metadata probe is skipped — no local bytes.
            return {
                "_multimodal": True,
                "content": [
                    {"type": "text", "text": _metadata_text(value, {}, None)},
                    {"type": "video_url", "video_url": {"url": value}},
                ],
                "text_summary": _metadata_text(value, {}, None),
                "meta": {"source": value[:200], "mode": "remote-url"},
            }

        # Local file, or URL with download/clip — we need bytes on disk.
        if kind == "file":
            local_path = value
            if Path(local_path).suffix.lower() not in _VIDEO_SUFFIXES:
                return {
                    "error": (
                        f"unsupported container {Path(local_path).suffix!r}; "
                        f"expected one of {sorted(_VIDEO_SUFFIXES)}"
                    )
                }
        else:
            data = _download(value, _VIDEO_MAX_BYTES)
            temp_dir = tempfile.mkdtemp(prefix="hermes-video-")
            suffix = Path(urllib.parse.urlparse(value).path).suffix.lower()
            local_path = str(Path(temp_dir) / ("video" + (suffix if suffix in _VIDEO_SUFFIXES else ".mp4")))
            Path(local_path).write_bytes(data)

        size = os.path.getsize(local_path)
        if size > _VIDEO_MAX_BYTES:
            return {
                "error": (
                    f"{size} bytes exceeds VIDEO_MAX_BYTES={_VIDEO_MAX_BYTES}; "
                    "clip a smaller window with start_seconds/duration_seconds"
                )
            }

        meta = _probe_metadata(local_path)

        attach_path = local_path
        if needs_clip:
            if temp_dir is None:
                temp_dir = tempfile.mkdtemp(prefix="hermes-video-")
            clipped = str(Path(temp_dir) / "clip.mp4")
            if not _clip(local_path, start_seconds, duration_seconds, clipped):
                return {
                    "error": (
                        "clipping requested but ffmpeg is unavailable or failed; set "
                        "VIDEO_FFMPEG_PATH or install ffmpeg, or attach without clipping"
                    )
                }
            if os.path.getsize(clipped) > _VIDEO_MAX_BYTES:
                return {"error": "clipped segment still exceeds VIDEO_MAX_BYTES; shorten duration_seconds"}
            attach_path = clipped
            meta = _probe_metadata(attach_path) or meta

        payload = Path(attach_path).read_bytes()
        mime = "video/mp4" if Path(attach_path).suffix.lower() in (".mp4", ".m4v", ".mov") else "video/webm"
        data_url = f"data:{mime};base64,{base64.b64encode(payload).decode('ascii')}"
        desc = value if kind == "url" else str(Path(value).resolve())
        text = _metadata_text(desc, meta, len(payload))
        return {
            "_multimodal": True,
            "content": [
                {"type": "text", "text": text},
                {"type": "video_url", "video_url": {"url": data_url}},
            ],
            "text_summary": text,
            "meta": {
                "source": desc[:200], "mode": "inline-base64" if kind == "file" else "downloaded-url",
                "bytes": len(payload), **({"clipped": True} if needs_clip else {}), **meta,
            },
        }
    finally:
        if temp_dir:
            shutil.rmtree(temp_dir, ignore_errors=True)


_SCHEMAS = {
    "video_watch": {
        "description": (
            "Watch a video with your own native video input: the video itself (local file or "
            "http/https direct link) is attached to your context as a multimodal part. No other "
            "model watches it for you. Use it whenever you need to actually see footage — "
            "describe scenes, read on-screen text, judge motion/timing, answer questions about "
            "what happens in the video."
        ),
        "type": "object",
        "properties": {
            "source": {
                "type": "string",
                "description": (
                    "The video to watch: an http(s) direct-link URL (public host) or a local "
                    "file path (.mp4/.webm/.mov/.m4v/.mkv). The video itself is attached to "
                    "your context — you watch it with your own native video input."
                ),
            },
            "start_seconds": {
                "type": "number",
                "description": "Optional clip start (seconds); requires ffmpeg. Default 0 (from the beginning).",
            },
            "duration_seconds": {
                "type": "number",
                "description": "Optional clip length (seconds); requires ffmpeg. Default: the whole video.",
            },
            "download": {
                "type": "string",
                "enum": ["true", "false"],
                "description": (
                    "For URLs only: 'true' downloads and inlines the video as base64 instead of "
                    "passing the URL through. Default 'false' (provider fetches the direct link itself)."
                ),
            },
        },
        "required": ["source"],
    },
}

_HANDLERS = {"video_watch": _handle_video_watch}


def _safe_print(message: str) -> None:
    """Load-time diagnostics must never take the plugin down with the stream.

    The gateway captures plugin stdout through pipes; a torn or oddly-encoded
    stream has been observed raising OSError EINVAL on Windows mid-discovery.
    """
    try:
        print(message)
    except OSError:
        try:
            sys.stderr.write(message + "\n")
        except Exception:
            pass


def register(ctx) -> None:
    supports, reason = _default_model_supports_video()
    if not supports:
        # Capability gate: a model without native video input must never see
        # this tool. Registration-time skip = invisible, not error-on-call.
        _safe_print(f"[video-context] tool NOT registered: {reason}")
        return
    _safe_print(f"[video-context] video_watch registered: {reason}")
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
