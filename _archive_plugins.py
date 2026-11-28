# -*- coding: utf-8 -*-
"""Archive user-built Hermes plugins into hermes-archive with sanitization.

Copies whitelisted text files from D:\\hermes-data\\plugins into
D:\\hermes-archive\\artifacts\\original-plugins, preserving directory structure,
applying secret/PII redaction in-place (never deleting lines), and recording
per-file line counts + replacement counts into a stats JSON for the index.
"""
import os
import re
import json
import sys

SRC = r"D:\hermes-data\plugins"
DST = r"D:\hermes-archive\artifacts\original-plugins"
STATS_OUT = r"D:\hermes-archive\_plugins-archive-stats.json"

INCLUDE_EXTS = {".py", ".md", ".json", ".yaml", ".yml", ".ts", ".js",
                ".mjs", ".toml", ".ini", ".bat"}
INCLUDE_NAMES = {"license", ".gitignore"}
EXCLUDE_DIRS = {"__pycache__", "node_modules", "dist", ".git"}
SIZE_LIMIT = 500 * 1024


def is_included(fname):
    ext = os.path.splitext(fname)[1].lower()
    base = fname.lower()
    if ext in INCLUDE_EXTS:
        return True
    if base in INCLUDE_NAMES:
        return True
    if ".py.bak" in base:  # python backup snapshots e.g. __init__.py.bak-20260924
        return True
    return False


def looks_binary(path):
    try:
        with open(path, "rb") as f:
            chunk = f.read(8192)
        return b"\x00" in chunk
    except OSError:
        return True


# ---------------- sanitization rules ----------------

RE_TG = re.compile(r"\b\d{8,10}:[A-Za-z0-9_\-]{30,}")
RE_SECRET = re.compile(
    r"\b(?:sk-[A-Za-z0-9_\-]{15,}|gho_[A-Za-z0-9_\-]{15,}|ghp_[A-Za-z0-9_\-]{15,}"
    r"|tvly-[A-Za-z0-9_\-]{15,}|AIza[A-Za-z0-9_\-]{20,})")
RE_BEARER = re.compile(r"(Bearer\s+)[A-Za-z0-9_\-.]{12,}")
RE_EMAIL = re.compile(r"\b[\w.+-]+@qq\.com\b")
RE_PHONE = re.compile(r"\b1[3-9]\d{9}\b")
RE_IP = re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}\b")
# Windows absolute paths on user data drives D:/G: (both slash directions).
# Negative lookbehind avoids matching 's:/' inside 'https://'.
# Excludes whitespace, quotes, brackets, ascii punctuation that cannot appear
# in these paths, and CJK punctuation, so trailing sentence punctuation and
# command-line flags are preserved.
RE_WINPATH = re.compile(
    r"(?<![A-Za-z0-9_])[DdGg]:[\\/]"
    r"[^\s\"'`(){}\[\]<>|,;!？。，、；：“”]*")
# Spaced path component: the corpus has exactly one ('claude code'). Match it
# with its trailing token FIRST so the general rule never sees a broken
# 'D:\\claude' fragment that would leak the remainder of the path.
RE_WINPATH_SPACED = re.compile(
    r"(?<![A-Za-z0-9_])[DdGg]:[\\/]claude code[\\/]"
    r"[^\s\"'`(){}\[\]<>|,;!？。，、；：“”]*", re.IGNORECASE)
# User home paths: replace only the 'C:\\Users\\<name>' prefix, keep the rest
# of the path visible (the remainder carries archaeological meaning).
RE_USERHOME = re.compile(
    r"(?<![A-Za-z0-9_])[Cc]:[\\/]Users[\\/][^\\/\s\"'`(){}\[\]<>|,;]+")
# Personal public domain of the user's self-hosted Joplin server.
RE_DOMAIN = re.compile(r"\bfjgjfh9on872\.vip3\.xiaomiqiu123\.top\b")

TRAIL_PUNCT = "。.…"  # trailing chars trimmed off a matched path token


def _ip_repl(m):
    ip = m.group(0)
    parts = ip.split(".")
    try:
        if any(int(o) > 255 for o in parts):
            return ip
    except ValueError:
        return ip
    if ip.startswith("127.") or ip == "0.0.0.0":
        return ip
    return "<IP>"


def sanitize(text):
    """Returns (new_text, counts dict). Never adds/removes newlines."""
    counts = {"tg": 0, "secret": 0, "bearer": 0, "email": 0,
              "phone": 0, "ip": 0, "winpath": 0, "userhome": 0, "domain": 0}

    def subn(regex, repl, key, t):
        t2, n = regex.subn(repl, t)
        counts[key] += n
        return t2

    text = subn(RE_TG, "<TG_TOKEN>", "tg", text)
    text = subn(RE_DOMAIN, "<DOMAIN>", "domain", text)
    text = subn(RE_USERHOME, "<USER_HOME>", "userhome", text)
    text = subn(RE_SECRET, "<REDACTED>", "secret", text)

    def bearer_repl(m):
        counts["bearer"] += 1
        return m.group(1) + "<REDACTED>"
    text = RE_BEARER.sub(bearer_repl, text)

    text = subn(RE_EMAIL, "<EMAIL>", "email", text)
    text = subn(RE_PHONE, "<PHONE>", "phone", text)

    def ip_repl_counted(m):
        r = _ip_repl(m)
        if r == "<IP>":
            counts["ip"] += 1
        return r
    text = RE_IP.sub(ip_repl_counted, text)

    def winpath_repl_counted(m):
        counts["winpath"] += 1
        tok = m.group(0)
        stripped = tok.rstrip(TRAIL_PUNCT)
        tail = tok[len(stripped):]
        return "<DATA_ROOT>" + tail
    text = RE_WINPATH_SPACED.sub(winpath_repl_counted, text)
    text = RE_WINPATH.sub(winpath_repl_counted, text)

    return text, counts


# ---------------- walk, copy, sanitize ----------------

def main():
    stats = {"plugins": {}, "skipped": [], "totals": {}}
    total_files = 0
    total_lines = 0
    total_counts = {"tg": 0, "secret": 0, "bearer": 0, "email": 0,
                    "phone": 0, "ip": 0, "winpath": 0, "userhome": 0, "domain": 0}

    for root, dirs, files in os.walk(SRC):
        rel_root = os.path.relpath(root, SRC)
        # prune excluded dirs
        dirs[:] = [d for d in dirs
                   if d not in EXCLUDE_DIRS and not d.startswith(".tmp")]
        # resident-profiles/data is a binary dataset dir (cifar-100); skip wholesale
        if rel_root == "resident-profiles":
            if "data" in dirs:
                dirs.remove("data")
                stats["skipped"].append({
                    "path": "resident-profiles/data/",
                    "reason": "binary dataset directory (cifar-100, ~355MB) — not archived, noted in index"})

        for fname in sorted(files):
            src_path = os.path.join(root, fname)
            rel = os.path.relpath(src_path, SRC)
            if rel_root == ".":
                # top-level loose files (.install-metadata.json etc) — framework-level, skip
                stats["skipped"].append({"path": rel, "reason": "framework-level install metadata, not a plugin file"})
                continue
            if not is_included(fname):
                if fname.endswith(".pyc"):
                    continue  # cache noise, not even worth logging
                try:
                    sz = os.path.getsize(src_path)
                except OSError:
                    sz = -1
                stats["skipped"].append({"path": rel, "reason": f"extension not in whitelist (size {sz})"})
                continue
            try:
                sz = os.path.getsize(src_path)
            except OSError:
                stats["skipped"].append({"path": rel, "reason": "unreadable"})
                continue
            if sz > SIZE_LIMIT:
                stats["skipped"].append({"path": rel, "reason": f"size {sz} > 500KB limit — not archived due to size"})
                continue
            if looks_binary(src_path):
                stats["skipped"].append({"path": rel, "reason": "binary content — not archived"})
                continue

            try:
                with open(src_path, "r", encoding="utf-8") as fh:
                    text = fh.read()
            except (UnicodeDecodeError, OSError) as e:
                stats["skipped"].append({"path": rel, "reason": f"decode error: {e}"})
                continue

            new_text, counts = sanitize(text)
            line_count = text.count("\n") + (0 if text.endswith("\n") or text == "" else 1)
            # count lines the classic way: number of lines read by readlines()
            line_count = len(text.splitlines())

            dst_path = os.path.join(DST, rel)
            os.makedirs(os.path.dirname(dst_path), exist_ok=True)
            with open(dst_path, "w", encoding="utf-8", newline="") as fh:
                fh.write(new_text)

            plugin = rel.split(os.sep)[0]
            entry = stats["plugins"].setdefault(plugin, {"files": {}, "file_count": 0,
                                                         "total_lines": 0,
                                                         "counts": {k: 0 for k in total_counts}})
            entry["files"][rel.replace(os.sep, "/")] = {"lines": line_count, "counts": counts}
            entry["file_count"] += 1
            entry["total_lines"] += line_count
            for k, v in counts.items():
                entry["counts"][k] += v
                total_counts[k] += v
            total_files += 1
            total_lines += line_count

    stats["totals"] = {"files": total_files, "lines": total_lines, "counts": total_counts}
    with open(STATS_OUT, "w", encoding="utf-8") as fh:
        json.dump(stats, fh, ensure_ascii=False, indent=1)
    print(f"copied {total_files} files, {total_lines} lines")
    print("replacement totals:", total_counts)
    print(f"skipped {len(stats['skipped'])} paths")
    for s in stats["skipped"]:
        print("  SKIP:", s["path"], "-", s["reason"])


if __name__ == "__main__":
    main()
