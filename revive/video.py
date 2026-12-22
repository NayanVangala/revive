"""Uploaded-video analysis for Revive: validate, store, probe, sample, analyze.

Standard library plus the system ``ffmpeg``/``ffprobe`` binaries (expected at
``/usr/bin``, falling back to ``PATH``). Pillow is used for frame analysis
when importable; otherwise frames are decoded to PPM through ffmpeg and
parsed in pure Python. Everything is deterministic and offline: no network,
no model calls, no randomness in the analysis numbers.

Nothing here raises for ordinary bad input. Validators/probes return result
dicts with ``ok=False`` and a short ``error``; frame extraction skips frames
ffmpeg cannot produce; analysis skips unreadable frames.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import uuid
from collections import Counter, defaultdict
from pathlib import Path

MAX_VIDEO_BYTES = 50 * 1024 * 1024
ALLOWED_VIDEO_EXTS = frozenset({"mp4", "webm", "mov"})

_EBML_MAGIC = b"\x1a\x45\xdf\xa3"  # Matroska/WebM EBML header
_PROBE_TIMEOUT = 10.0
_FRAME_TIMEOUT = 15.0
_PPM_TIMEOUT = 10.0
_ANALYSIS_SIZE = 32  # frames are reduced to 32x32 for palette/motion math
_MAX_FRAMES_CAP = 60


def _tool(name: str) -> str | None:
    """Path to ffmpeg/ffprobe: /usr/bin first, then PATH, else None."""
    candidate = Path("/usr/bin") / name
    if candidate.is_file() and os.access(candidate, os.X_OK):
        return str(candidate)
    return shutil.which(name)


def _extension_of(filename) -> str:
    """Lowercase extension without the dot, or ``""`` if there is none."""
    if not isinstance(filename, str):
        return ""
    name = filename.replace("\\", "/").rsplit("/", 1)[-1].strip()
    stem, dot, ext = name.rpartition(".")
    if not dot or not stem or not ext:
        return ""
    return ext.lower()


def _detect_container(raw: bytes) -> str:
    """Container family from magic bytes: "mp4", "mov", "webm", or "".

    ISO-BMFF files (mp4/mov) carry an ``ftyp`` box at offset 4; the major
    brand at offset 8 distinguishes QuickTime (``qt  `` -> mov) from the
    mp4 brands (isom, mp42, avc1, ...). WebM/Matroska starts with the EBML
    magic ``1a45dfa3``.
    """
    if raw.startswith(_EBML_MAGIC):
        return "webm"
    if len(raw) >= 12 and raw[4:8] == b"ftyp":
        return "mov" if raw[8:12] == b"qt  " else "mp4"
    return ""


def validate_video(filename, raw) -> dict:
    """Validate an uploaded video by extension *and* container magic.

    Allows mp4/webm/mov up to ``MAX_VIDEO_BYTES``. Rejects empty or oversize
    data, unknown extensions, unrecognized container magic, and extension /
    container mismatches where they are detectable: EBML data must be named
    ``.webm`` and ``ftyp`` data must be named ``.mp4``/``.mov`` (mp4 and mov
    share the ftyp family, so either extension is accepted for ftyp data;
    the detected ``container`` still reports the brand family).

    Returns ``{ok, error, ext, container, size}`` with ``ext`` lowercase and
    dotless and ``error`` None on success.
    """
    ext = _extension_of(filename)
    if isinstance(raw, (bytearray, memoryview)):
        raw = bytes(raw)
    if not isinstance(raw, bytes):
        return {
            "ok": False,
            "error": "video data must be bytes",
            "ext": ext,
            "container": "",
            "size": 0,
        }

    container = _detect_container(raw)
    result = {
        "ok": False,
        "error": None,
        "ext": ext,
        "container": container,
        "size": len(raw),
    }
    if not raw:
        result["error"] = "video is empty"
    elif len(raw) > MAX_VIDEO_BYTES:
        result["error"] = "video exceeds maximum size"
    elif ext not in ALLOWED_VIDEO_EXTS:
        result["error"] = "unsupported file extension"
    elif not container:
        result["error"] = "unrecognized video container"
    elif container == "webm" and ext != "webm":
        result["error"] = "file contents do not match extension"
    elif container in ("mp4", "mov") and ext == "webm":
        result["error"] = "file contents do not match extension"
    else:
        result["ok"] = True
    return result


def save_video(upload_dir, filename, raw) -> dict:
    """Validate and store a video under ``upload_dir/videos/``.

    The stored name is random hex plus the validated extension; the
    user-supplied filename never influences the path, so traversal names
    like ``../../evil.mp4`` are harmless. Directories are created as needed.
    Returns ``{ok, error, stored_name, size, ext, path, relative_path}``
    where ``relative_path`` is ``videos/<stored_name>``. Invalid uploads
    write nothing.
    """
    validation = validate_video(filename, raw)
    result = {
        "ok": False,
        "error": validation["error"],
        "stored_name": "",
        "size": validation["size"],
        "ext": validation["ext"],
        "path": "",
        "relative_path": "",
    }
    if not validation["ok"]:
        return result

    stored_name = f"{uuid.uuid4().hex}.{validation['ext']}"
    try:
        videos_dir = Path(upload_dir) / "videos"
        videos_dir.mkdir(parents=True, exist_ok=True)
        destination = videos_dir / stored_name
        # Traversal guard: the generated name has no separators, but verify
        # the resolved destination still sits directly inside videos/.
        if destination.resolve().parent != videos_dir.resolve():
            raise ValueError("stored path escapes upload directory")
        destination.write_bytes(bytes(raw))
    except Exception as exc:
        result["error"] = type(exc).__name__
        return result

    result.update(
        ok=True,
        error=None,
        stored_name=stored_name,
        path=str(destination),
        relative_path=f"videos/{stored_name}",
    )
    return result


def probe_video(path) -> dict:
    """Probe a video file with ffprobe.

    Returns ``{ok, duration, width, height, codec, error}`` where
    ``duration`` is float seconds (or None), ``width``/``height`` are ints
    (or None), and ``codec`` is the video stream codec name. Missing files,
    missing ffprobe, corrupt data, and timeouts all yield ``ok=False``
    with a short error instead of raising.
    """
    result = {
        "ok": False,
        "duration": None,
        "width": None,
        "height": None,
        "codec": "",
        "error": None,
    }
    ffprobe = _tool("ffprobe")
    if ffprobe is None:
        result["error"] = "ffprobe not available"
        return result
    try:
        target = Path(path)
    except Exception:
        result["error"] = "invalid path"
        return result
    if not target.is_file():
        result["error"] = "video file not found"
        return result

    command = [
        ffprobe,
        "-v", "error",
        "-select_streams", "v:0",
        "-show_entries", "stream=width,height,codec_name,duration",
        "-show_entries", "format=duration",
        "-of", "json",
        str(target),
    ]
    try:
        completed = subprocess.run(
            command, capture_output=True, timeout=_PROBE_TIMEOUT
        )
    except subprocess.TimeoutExpired:
        result["error"] = "ffprobe timed out"
        return result
    except Exception as exc:
        result["error"] = type(exc).__name__
        return result
    if completed.returncode != 0:
        result["error"] = "ffprobe could not read video"
        return result

    try:
        payload = json.loads(completed.stdout.decode("utf-8", "replace"))
        streams = payload.get("streams") or []
        stream = streams[0] if streams else {}
        duration = (payload.get("format") or {}).get("duration")
        if duration is None:
            duration = stream.get("duration")
        result["duration"] = float(duration) if duration is not None else None
        result["width"] = int(stream["width"]) if stream.get("width") else None
        result["height"] = (
            int(stream["height"]) if stream.get("height") else None
        )
        result["codec"] = str(stream.get("codec_name") or "")
    except Exception:
        result["error"] = "ffprobe returned unreadable output"
        return result

    if result["width"] is None and result["duration"] is None:
        result["error"] = "no video stream found"
        return result
    result["ok"] = True
    return result


def _format_timestamp(seconds: float) -> str:
    total = max(0, int(seconds))
    return f"{total // 60:02d}:{total % 60:02d}"


def extract_frames(video_path, frames_dir, max_frames=12) -> list:
    """Extract up to ``max_frames`` evenly spaced JPEG frames with ffmpeg.

    Timestamps are centered in equal slices of the probed duration
    (``duration * (i + 0.5) / n``), so the exact end is never sampled. If
    the duration is unknown, timestamps 0, 1, 2, ... are tried instead.
    Frames are scaled to width 480. Failures are skipped, never raised.

    Returns ``[{seconds, timestamp, filename, path}]`` in time order, with
    ``timestamp`` formatted ``MM:SS``. ``frames_dir`` is created as needed
    and frame filenames are unique per call.
    """
    try:
        count = int(max_frames)
    except (TypeError, ValueError):
        count = 12
    count = max(1, min(count, _MAX_FRAMES_CAP))

    ffmpeg = _tool("ffmpeg")
    if ffmpeg is None:
        return []
    try:
        source = Path(video_path)
        destination_dir = Path(frames_dir)
    except Exception:
        return []
    if not source.is_file():
        return []
    try:
        destination_dir.mkdir(parents=True, exist_ok=True)
    except Exception:
        return []

    probe = probe_video(source)
    duration = probe["duration"] if probe["ok"] else None
    if duration and duration > 0:
        timestamps = [duration * (i + 0.5) / count for i in range(count)]
    else:
        timestamps = [float(i) for i in range(count)]

    token = uuid.uuid4().hex[:12]
    frames = []
    for index, seconds in enumerate(timestamps):
        filename = f"frame_{index:02d}_{token}.jpg"
        destination = destination_dir / filename
        command = [
            ffmpeg,
            "-v", "error",
            "-y",
            "-ss", f"{seconds:.3f}",
            "-i", str(source),
            "-frames:v", "1",
            "-vf", "scale=480:-2",
            "-q:v", "3",
            str(destination),
        ]
        try:
            completed = subprocess.run(
                command, capture_output=True, timeout=_FRAME_TIMEOUT
            )
        except Exception:
            continue
        if completed.returncode != 0 or not destination.is_file():
            continue
        if destination.stat().st_size == 0:
            delete_artifacts([destination])
            continue
        frames.append(
            {
                "seconds": round(float(seconds), 3),
                "timestamp": _format_timestamp(seconds),
                "filename": filename,
                "path": str(destination),
            }
        )
    return frames


def _try_import_pillow():
    """The Pillow Image module, or None when Pillow is not importable."""
    try:
        from PIL import Image
    except Exception:
        return None
    return Image


def _pixels_via_pillow(image_module, path):
    """32x32 RGB pixel list for one frame via Pillow, or None on failure."""
    try:
        with image_module.open(path) as image:
            small = image.convert("RGB").resize(
                (_ANALYSIS_SIZE, _ANALYSIS_SIZE)
            )
            return list(small.getdata())
    except Exception:
        return None


def _parse_ppm(data: bytes):
    """Parse a binary P6 PPM into an RGB pixel list, or None if malformed."""
    tokens = []
    index = 0
    length = len(data)
    while len(tokens) < 4:
        while index < length and data[index:index + 1].isspace():
            index += 1
        if index < length and data[index:index + 1] == b"#":
            while index < length and data[index:index + 1] not in b"\r\n":
                index += 1
            continue
        start = index
        while index < length and not data[index:index + 1].isspace():
            index += 1
        if start == index:
            return None
        tokens.append(data[start:index])
    index += 1  # exactly one whitespace byte separates header from raster
    if tokens[0] != b"P6":
        return None
    try:
        width, height, maxval = (int(tokens[1]), int(tokens[2]), int(tokens[3]))
    except ValueError:
        return None
    if width <= 0 or height <= 0 or not 0 < maxval < 65536:
        return None
    raster = data[index:]
    if maxval < 256:
        if len(raster) < width * height * 3:
            return None
        scale = 255.0 / maxval
        return [
            (
                int(raster[i] * scale),
                int(raster[i + 1] * scale),
                int(raster[i + 2] * scale),
            )
            for i in range(0, width * height * 3, 3)
        ]
    if len(raster) < width * height * 6:
        return None
    pixels = []
    for i in range(0, width * height * 6, 6):
        pixels.append(
            tuple(
                min(255, int.from_bytes(raster[i + j:i + j + 2], "big") * 255 // maxval)
                for j in (0, 2, 4)
            )
        )
    return pixels


def _pixels_via_ffmpeg(ffmpeg, path):
    """32x32 RGB pixel list for one frame via ffmpeg PPM pipe, or None."""
    if ffmpeg is None:
        return None
    command = [
        ffmpeg,
        "-v", "error",
        "-i", str(path),
        "-frames:v", "1",
        "-vf", f"scale={_ANALYSIS_SIZE}:{_ANALYSIS_SIZE}",
        "-f", "image2pipe",
        "-vcodec", "ppm",
        "-",
    ]
    try:
        completed = subprocess.run(
            command, capture_output=True, timeout=_PPM_TIMEOUT
        )
    except Exception:
        return None
    if completed.returncode != 0 or not completed.stdout:
        return None
    return _parse_ppm(completed.stdout)


def _luminance(pixel) -> float:
    red, green, blue = pixel
    return 0.2126 * red + 0.7152 * green + 0.0722 * blue


def _hex_color(red: float, green: float, blue: float) -> str:
    clamp = lambda value: max(0, min(255, int(round(value))))  # noqa: E731
    return f"#{clamp(red):02x}{clamp(green):02x}{clamp(blue):02x}"


def _dominant_colors(pixel_groups, limit=5):
    """Top quantized colors across pixel groups, most frequent first.

    Colors are bucketed to 4 bits per channel; each reported color is the
    mean of its bucket's pixels. Ties break on the hex string so results
    are fully deterministic.
    """
    counts = Counter()
    sums = defaultdict(lambda: [0, 0, 0])
    for pixels in pixel_groups:
        for red, green, blue in pixels:
            bucket = (red >> 4, green >> 4, blue >> 4)
            counts[bucket] += 1
            total = sums[bucket]
            total[0] += red
            total[1] += green
            total[2] += blue
    ranked = []
    for bucket, count in counts.items():
        total = sums[bucket]
        ranked.append(
            (-count, _hex_color(total[0] / count, total[1] / count, total[2] / count))
        )
    ranked.sort()
    return [color for _neg_count, color in ranked[:limit]]


def analyze_frames(frame_paths) -> dict:
    """Deterministic palette/brightness/motion analysis of frame images.

    Each frame is reduced to 32x32. ``palette`` holds up to 5 dominant hex
    colors across all frames, ``brightness`` is mean luminance in 0-1,
    ``motion_estimate`` is the mean absolute grayscale difference between
    consecutive frames in 0-1 (0 for a single frame), and ``frames`` carries
    per-frame ``{brightness, dominant}``. Uses Pillow when importable
    (``method="pillow"``), else ffmpeg-to-PPM parsing
    (``method="ffmpeg-ppm"``). Unreadable frames are skipped; with no
    readable frames the numbers are 0 and the palette is empty.
    """
    if isinstance(frame_paths, (str, Path)):
        frame_paths = [frame_paths]
    paths = list(frame_paths or [])

    image_module = _try_import_pillow()
    ffmpeg = None if image_module is not None else _tool("ffmpeg")
    method = "pillow" if image_module is not None else "ffmpeg-ppm"

    pixel_groups = []
    for path in paths:
        if image_module is not None:
            pixels = _pixels_via_pillow(image_module, path)
        else:
            pixels = _pixels_via_ffmpeg(ffmpeg, path)
        if pixels:
            pixel_groups.append(pixels)

    result = {
        "ok": bool(pixel_groups),
        "palette": [],
        "brightness": 0.0,
        "motion_estimate": 0.0,
        "frames": [],
        "label": "deterministic frame analysis",
        "method": method,
        "frame_count": len(pixel_groups),
    }
    if not pixel_groups:
        return result

    result["palette"] = _dominant_colors(pixel_groups, limit=5)

    frame_brightness = []
    grayscale_groups = []
    for pixels in pixel_groups:
        grays = [_luminance(pixel) for pixel in pixels]
        grayscale_groups.append(grays)
        brightness = sum(grays) / len(grays) / 255.0
        frame_brightness.append(brightness)
        dominant = _dominant_colors([pixels], limit=1)
        result["frames"].append(
            {
                "brightness": round(brightness, 4),
                "dominant": dominant[0] if dominant else "#000000",
            }
        )
    result["brightness"] = round(
        sum(frame_brightness) / len(frame_brightness), 4
    )

    diffs = []
    for previous, current in zip(grayscale_groups, grayscale_groups[1:]):
        pairs = min(len(previous), len(current))
        if pairs:
            diffs.append(
                sum(abs(current[i] - previous[i]) for i in range(pairs))
                / pairs
                / 255.0
            )
    if diffs:
        result["motion_estimate"] = round(sum(diffs) / len(diffs), 4)
    return result


def delete_artifacts(paths) -> int:
    """Delete files listed in *paths*, ignoring anything missing.

    Only regular files (and symlinks to them, which unlink as links) are
    removed; directories are never touched. Accepts a single path or an
    iterable of paths. Returns how many files were deleted.
    """
    if isinstance(paths, (str, Path)):
        paths = [paths]
    deleted = 0
    for item in paths or []:
        try:
            target = Path(item)
            if target.is_file() or target.is_symlink():
                if target.is_dir() and not target.is_symlink():
                    continue
                target.unlink()
                deleted += 1
        except Exception:
            continue
    return deleted
