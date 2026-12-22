"""Ingest helpers for Revive: YouTube oEmbed, image uploads, transcripts.

Standard library only. Nothing here raises for ordinary bad input: callers
get a result dict with ``ok=False`` and a short ``error`` instead. Error
strings never contain secrets or exception messages, only (where the
contract says so) the exception type name.
"""

from __future__ import annotations

import json
import re
import urllib.request
import uuid
from pathlib import Path

_VIDEO_ID_RE = re.compile(r"^[A-Za-z0-9_-]{11}$")
_USER_AGENT = "Revive/1.0 (+https://www.youtube.com)"

# ext (no dot) -> (content_type, magic predicate)
def _is_png(data: bytes) -> bool:
    return data.startswith(b"\x89PNG\r\n\x1a\n")


def _is_jpeg(data: bytes) -> bool:
    return data.startswith(b"\xff\xd8\xff")


def _is_gif(data: bytes) -> bool:
    return data.startswith(b"GIF87a") or data.startswith(b"GIF89a")


def _is_webp(data: bytes) -> bool:
    return len(data) >= 12 and data[0:4] == b"RIFF" and data[8:12] == b"WEBP"


_IMAGE_TYPES = {
    "png": ("image/png", _is_png),
    "jpg": ("image/jpeg", _is_jpeg),
    "jpeg": ("image/jpeg", _is_jpeg),
    "webp": ("image/webp", _is_webp),
    "gif": ("image/gif", _is_gif),
}

# H:MM:SS or MM:SS, optionally bracketed, anywhere in a line. The lookarounds
# keep us from matching inside a longer digit/colon run.
_TIMESTAMP_RE = re.compile(
    r"(?<!\d)(?<!:)\[?(?:(\d{1,2}):([0-5]\d):([0-5]\d)|(\d{1,3}):([0-5]\d))\]?(?!\d)(?!:)"
)


def fetch_oembed(video_id, opener=None, timeout=5.0) -> dict:
    """Fetch YouTube oEmbed metadata for *video_id*.

    Returns ``{ok, title, author, thumbnail_url, provider, source, error}``
    where ``source`` is ``"oembed"`` on success and ``"offline"`` on any
    failure. *opener*, when given, is ``callable(url, timeout) -> bytes``
    (used by tests to avoid the network). An invalid video id fails without
    any network access. On failure ``error`` is the exception type name only.
    """
    failure = {
        "ok": False,
        "title": "",
        "author": "",
        "thumbnail_url": "",
        "provider": "",
        "source": "offline",
        "error": None,
    }
    if not isinstance(video_id, str) or not _VIDEO_ID_RE.match(video_id):
        failure["error"] = "invalid video id"
        return failure

    url = (
        "https://www.youtube.com/oembed"
        f"?url=https://www.youtube.com/watch?v={video_id}&format=json"
    )
    try:
        if opener is not None:
            raw = opener(url, timeout)
        else:
            request = urllib.request.Request(
                url, headers={"User-Agent": _USER_AGENT}
            )
            with urllib.request.urlopen(request, timeout=timeout) as response:
                raw = response.read()
        if isinstance(raw, (bytearray, memoryview)):
            raw = bytes(raw)
        payload = json.loads(raw.decode("utf-8"))
        if not isinstance(payload, dict):
            raise ValueError("oembed payload is not an object")
    except Exception as exc:  # network, HTTP, decode, or parse failure
        failure["error"] = type(exc).__name__
        return failure

    def _text(key, default=""):
        value = payload.get(key)
        if value is None:
            return default
        return str(value)

    return {
        "ok": True,
        "title": _text("title"),
        "author": _text("author_name"),
        "thumbnail_url": _text("thumbnail_url"),
        "provider": _text("provider_name", "YouTube") or "YouTube",
        "source": "oembed",
        "error": None,
    }


def _extension_of(filename) -> str:
    """Lowercase extension without the dot, or ``""`` if there is none."""
    if not isinstance(filename, str):
        return ""
    name = filename.replace("\\", "/").rsplit("/", 1)[-1].strip()
    stem, dot, ext = name.rpartition(".")
    if not dot or not stem or not ext:
        return ""
    return ext.lower()


def validate_upload(filename, data, max_bytes=2000000) -> dict:
    """Validate an image upload by extension *and* magic bytes.

    Allows png/jpg/jpeg/webp/gif. Rejects empty or oversize data, unknown
    extensions, and data whose magic bytes do not match the extension.
    Returns ``{ok, ext, content_type, size, error}`` with ``ext`` lowercase
    and dotless (e.g. ``"png"``).
    """
    ext = _extension_of(filename)
    content_type = _IMAGE_TYPES.get(ext, ("", None))[0]

    if isinstance(data, (bytearray, memoryview)):
        data = bytes(data)
    if not isinstance(data, bytes):
        return {
            "ok": False,
            "ext": ext,
            "content_type": content_type,
            "size": 0,
            "error": "upload data must be bytes",
        }

    result = {
        "ok": False,
        "ext": ext,
        "content_type": content_type,
        "size": len(data),
        "error": None,
    }
    try:
        limit = int(max_bytes)
    except (TypeError, ValueError):
        limit = 2000000

    if not data:
        result["error"] = "upload is empty"
    elif len(data) > limit:
        result["error"] = "upload exceeds maximum size"
    elif ext not in _IMAGE_TYPES:
        result["error"] = "unsupported file extension"
        result["content_type"] = ""
    elif not _IMAGE_TYPES[ext][1](data):
        result["error"] = "file contents do not match extension"
    else:
        result["ok"] = True
    return result


def save_upload(base_dir, filename, data) -> dict:
    """Validate and store an upload under a generated name in *base_dir*.

    The stored name is ``uuid4().hex`` plus the validated extension; the
    user-supplied filename never influences the path, so traversal names
    like ``../../evil.png`` are harmless. Returns ``{ok, stored_name,
    relative_path, size, content_type, error}`` where ``relative_path`` is
    the stored name. Invalid uploads write nothing.
    """
    validation = validate_upload(filename, data)
    if not validation["ok"]:
        return {
            "ok": False,
            "stored_name": "",
            "relative_path": "",
            "size": validation["size"],
            "content_type": validation["content_type"],
            "error": validation["error"],
        }

    stored_name = f"{uuid.uuid4().hex}.{validation['ext']}"
    try:
        base = Path(base_dir)
        base.mkdir(parents=True, exist_ok=True)
        destination = base / stored_name
        # Traversal guard: the generated name has no separators, but verify
        # the resolved destination still sits directly inside base_dir.
        if destination.resolve().parent != base.resolve():
            raise ValueError("stored path escapes base directory")
        destination.write_bytes(bytes(data))
    except Exception as exc:
        return {
            "ok": False,
            "stored_name": "",
            "relative_path": "",
            "size": validation["size"],
            "content_type": validation["content_type"],
            "error": type(exc).__name__,
        }

    return {
        "ok": True,
        "stored_name": stored_name,
        "relative_path": stored_name,
        "size": validation["size"],
        "content_type": validation["content_type"],
        "error": None,
    }


def parse_transcript_timestamps(text) -> list:
    """Extract timestamped lines from a transcript.

    Recognizes ``[MM:SS]``, ``MM:SS`` and ``H:MM:SS`` at the start of a line
    or anywhere in it. Returns ``[{timestamp: "MM:SS", seconds, text}]`` in
    line order, with the timestamp stripped from ``text``. Lines without a
    timestamp are ignored. ``H:MM:SS`` is normalized to total minutes, so
    ``1:02:03`` becomes ``"62:03"`` / 3723 seconds.
    """
    if not isinstance(text, str) or not text:
        return []

    entries = []
    for line in text.splitlines():
        match = _TIMESTAMP_RE.search(line)
        if not match:
            continue
        if match.group(1) is not None:  # H:MM:SS
            hours, minutes, seconds = (
                int(match.group(1)),
                int(match.group(2)),
                int(match.group(3)),
            )
            total = hours * 3600 + minutes * 60 + seconds
        else:  # MM:SS
            minutes, seconds = int(match.group(4)), int(match.group(5))
            total = minutes * 60 + seconds
        cleaned = (line[: match.start()] + " " + line[match.end():]).strip()
        cleaned = cleaned.strip(" -–—:").strip()
        cleaned = re.sub(r"\s+", " ", cleaned)
        entries.append(
            {
                "timestamp": f"{total // 60:02d}:{total % 60:02d}",
                "seconds": total,
                "text": cleaned,
            }
        )
    return entries
