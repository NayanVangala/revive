"""Offline synthetic fixture for end-to-end demos.

Everything here is fictional and generated locally: the transcript and
description describe an invented game, and the video is an ffmpeg lavfi
test pattern. No copyrighted footage, no network access. The fixture lets
the full ingest -> spec -> playable pipeline run offline with clearly
labeled synthetic input.
"""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

SYNTHETIC_TITLE = "Synthetic Fixture: Gem Vault Patrol (fictional demo game)"

_FIXTURE_FILENAME = "synthetic-revival.mp4"
_FFMPEG_TIMEOUT_SECONDS = 60


def synthetic_transcript() -> str:
    """Timestamped transcript of a fictional game, one ``[MM:SS]`` per line.

    Mechanics are stated plainly (collect 8 gems, avoid patrol robots,
    jump platforms, grab the key, open the door, shoot the boss, combo
    multiplier, 90 seconds timer, 3 lives) so deterministic spec/mechanics
    detection finds them.
    """
    lines = [
        "[00:00] Synthetic fixture gameplay of a fictional game, "
        "generated locally for an offline demo.",
        "[00:04] The player can move and run left and right with the "
        "arrow keys, and jump with the space bar.",
        "[00:09] The goal is to collect 8 gems scattered across the "
        "level before the timer runs out.",
        "[00:15] The timer counts down from 90 seconds, so there are "
        "90 seconds on the timer to finish the level.",
        "[00:21] The player has 3 lives; touching an enemy costs one "
        "of those 3 lives.",
        "[00:27] Jump between platforms and hop across the floating "
        "platforms to reach the higher gems.",
        "[00:34] Avoid the patrol robots: these enemies patrol back "
        "and forth, and you must avoid them or jump over them.",
        "[00:42] Collecting gems in a row builds a combo multiplier, "
        "so each gem scores more points while the combo multiplier "
        "is active.",
        "[00:50] Grab the key from the top platform, then carry the "
        "key to the locked door.",
        "[00:57] Use the key to open the door and enter the boss room.",
        "[01:04] In the boss room, shoot the boss with the blaster "
        "while avoiding its attacks.",
        "[01:12] The boss has a health bar at the top of the screen; "
        "every shot drains the boss health bar.",
        "[01:20] When the boss health bar empties, the boss is "
        "defeated and the door to the exit opens.",
        "[01:27] Collect all 8 gems, defeat the boss, and reach the "
        "exit to win and complete the level before the timer hits zero.",
    ]
    return "\n".join(lines) + "\n"


def synthetic_description() -> str:
    """Description clearly labeling the fixture as synthetic."""
    return (
        "Synthetic fixture generated locally for an offline demo. "
        "This is a fictional game invented for testing: the transcript "
        "is written by hand and the video is an ffmpeg test pattern. "
        "It contains no copyrighted footage and no real game content. "
        "Gameplay: move and jump between platforms, collect 8 gems, "
        "avoid patrol robots, grab the key, open the door, and shoot "
        "the boss while its health bar drains. A combo multiplier "
        "boosts your score, the timer counts down from 90 seconds, "
        "and the player has 3 lives."
    )


def _ffmpeg_path():
    if Path("/usr/bin/ffmpeg").exists():
        return "/usr/bin/ffmpeg"
    return shutil.which("ffmpeg")


def _even(value, default):
    try:
        number = int(value)
    except (TypeError, ValueError):
        return default
    if number < 2:
        return default
    return number - (number % 2)  # yuv420p needs even dimensions


def generate_synthetic_video(path, seconds=4, width=320, height=240) -> dict:
    """Generate a synthetic test-pattern mp4 at ``path`` with ffmpeg lavfi.

    Tries libx264 first and falls back to mpeg4. Returns
    ``{ok, path, size, error}``; never raises for ffmpeg problems.
    """
    target = Path(str(path))
    result = {"ok": False, "path": str(target), "size": 0, "error": None}

    try:
        duration = float(seconds)
    except (TypeError, ValueError):
        duration = 0.0
    if duration <= 0:
        result["error"] = "seconds must be positive"
        return result
    width = _even(width, 320)
    height = _even(height, 240)

    ffmpeg = _ffmpeg_path()
    if not ffmpeg:
        result["error"] = "ffmpeg not found"
        return result

    try:
        target.parent.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        result["error"] = f"cannot create directory: {exc}"
        return result

    source = f"testsrc2=size={width}x{height}:rate=15:duration={duration:g}"
    last_error = "ffmpeg failed"
    for codec in ("libx264", "mpeg4"):
        command = [
            ffmpeg,
            "-y",
            "-f", "lavfi",
            "-i", source,
            "-an",
            "-c:v", codec,
            "-pix_fmt", "yuv420p",
            "-movflags", "+faststart",
            str(target),
        ]
        try:
            completed = subprocess.run(
                command,
                capture_output=True,
                text=True,
                timeout=_FFMPEG_TIMEOUT_SECONDS,
            )
        except subprocess.TimeoutExpired:
            last_error = f"ffmpeg timed out after {_FFMPEG_TIMEOUT_SECONDS}s"
            continue
        except OSError as exc:
            last_error = f"ffmpeg could not run: {exc}"
            continue
        if completed.returncode == 0 and target.is_file() and target.stat().st_size > 0:
            result.update(ok=True, size=target.stat().st_size, error=None)
            return result
        stderr_tail = (completed.stderr or "").strip().splitlines()
        detail = stderr_tail[-1] if stderr_tail else f"exit {completed.returncode}"
        last_error = f"ffmpeg ({codec}) failed: {detail}"

    result["error"] = last_error
    if target.is_file():
        result["size"] = target.stat().st_size
    return result


def ensure_fixture(data_dir) -> dict:
    """Return the synthetic fixture, generating its video only if needed.

    The video lives at ``data_dir/fixtures/synthetic-revival.mp4`` and is
    reused untouched when it already exists and is non-empty.
    """
    result = {
        "ok": False,
        "video_path": "",
        "transcript": synthetic_transcript(),
        "description": synthetic_description(),
        "title": SYNTHETIC_TITLE,
        "synthetic": True,
        "error": None,
    }
    if data_dir is None or str(data_dir).strip() == "":
        result["error"] = "data_dir is required"
        return result

    video_path = Path(str(data_dir)) / "fixtures" / _FIXTURE_FILENAME
    result["video_path"] = str(video_path)

    if video_path.is_file() and video_path.stat().st_size > 0:
        result["ok"] = True
        return result

    generated = generate_synthetic_video(video_path)
    result["ok"] = generated["ok"]
    result["error"] = generated["error"]
    return result
