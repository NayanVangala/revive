"""Deterministic demo pipeline for Revive.

A *game* is a plain dict, e.g.::

    {
        "title": "Coin Hopper",
        "youtube_url": "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
        "rules": [
            {"id": "r1", "text": "Player can jump", "timestamp": "00:05",
             "status": "pass"},
            {"id": "r2", "text": "Collect coins", "timestamp": "00:20",
             "status": "fail"},
        ],
    }

Rule dicts from other workers may use ``description``/``title`` instead of
``text`` and ``time``/``citation`` instead of ``timestamp``; both are
accepted. ``catalog`` and ``verifier`` are built by another worker, so they
are imported defensively and never required: fidelity is computed inline.
"""

from __future__ import annotations

import re
from urllib.parse import parse_qs, urlparse

try:  # pragma: no cover - depends on sibling workers' modules existing
    from revive import catalog, verifier  # noqa: F401
except Exception:  # ImportError or a half-built sibling module
    catalog = None
    verifier = None

STAGES = ["ingest", "frames", "spec", "mechanics", "build", "playtest", "judge", "fix"]

AGENTS = {
    "ingest": "Ingest Agent",
    "frames": "Frame Agent",
    "spec": "Spec Agent",
    "mechanics": "Mechanics Agent",
    "build": "Build Agent",
    "playtest": "Playtest Agent",
    "judge": "Judge Agent",
    "fix": "Fix Agent",
}

_VIDEO_ID_RE = re.compile(r"^[A-Za-z0-9_-]{11}$")
_PATH_ID_RE = re.compile(r"^/(?:shorts|embed|live|v)/([A-Za-z0-9_-]{11})(?:[/?#]|$)")
_YOUTUBE_HOSTS = ("youtube.com", "youtube-nocookie.com")


def parse_youtube_id(url) -> str | None:
    """Return the 11-char YouTube video id from *url*, or ``None``.

    Supports ``youtube.com/watch?v=``, ``youtu.be/``, ``shorts/``,
    ``embed/`` (plus ``live/``/``v/``), scheme-less URLs, and a bare
    11-character id. Anything else returns ``None``.
    """
    if not isinstance(url, str):
        return None
    text = url.strip()
    if not text:
        return None
    if _VIDEO_ID_RE.match(text):
        return text

    # Allow scheme-less URLs such as "www.youtube.com/watch?v=...".
    candidate = text if "://" in text else "//" + text
    try:
        parsed = urlparse(candidate)
    except ValueError:
        return None
    host = (parsed.hostname or "").lower()

    if host == "youtu.be" or host.endswith(".youtu.be"):
        video_id = parsed.path.lstrip("/").split("/")[0]
        return video_id if _VIDEO_ID_RE.match(video_id) else None

    if not any(host == h or host.endswith("." + h) for h in _YOUTUBE_HOSTS):
        return None

    if parsed.path == "/watch":
        values = parse_qs(parsed.query).get("v") or []
        if values and _VIDEO_ID_RE.match(values[0]):
            return values[0]
        return None

    match = _PATH_ID_RE.match(parsed.path)
    if match:
        return match.group(1)
    return None


def _normalize_status(value) -> str:
    status = str(value or "pending").strip().lower()
    if status in ("pass", "passed", "ok", "success", "succeeded"):
        return "pass"
    if status in ("fail", "failed", "failure", "error"):
        return "fail"
    return "pending"


def _normalize_rules(game) -> list[dict]:
    raw = []
    if isinstance(game, dict):
        raw = game.get("rules") or []
    rules = []
    for index, rule in enumerate(raw):
        if isinstance(rule, dict):
            text = (
                rule.get("text")
                or rule.get("description")
                or rule.get("title")
                or rule.get("name")
                or ""
            )
            timestamp = (
                rule.get("timestamp") or rule.get("time") or rule.get("citation") or "00:00"
            )
            rules.append(
                {
                    "id": str(rule.get("id") or f"r{index + 1}"),
                    "text": str(text).strip() or f"Rule {index + 1}",
                    "timestamp": str(timestamp),
                    "status": _normalize_status(rule.get("status")),
                }
            )
        elif rule is not None:
            rules.append(
                {
                    "id": f"r{index + 1}",
                    "text": str(rule),
                    "timestamp": "00:00",
                    "status": "pending",
                }
            )
    return rules


def _fidelity(rules: list[dict]) -> float:
    """Inline fidelity percent (0-100, matching verifier/catalog/web):
    pass = 1, pending = 0.5, fail = 0, averaged and scaled by 100."""
    if not rules:
        return 0.0
    score = sum(
        1.0 if r["status"] == "pass" else 0.5 if r["status"] == "pending" else 0.0
        for r in rules
    )
    return round(score / len(rules) * 100.0, 2)


# Deterministic per-stage timing (ms) so demo playback is stable.
_STAGE_ELAPSED_MS = {
    "ingest": 400,
    "frames": 350,
    "spec": 300,
    "mechanics": 280,
    "build": 900,
    "playtest": 500,
    "judge": 250,
    "fix": 600,
}
_STAGE_DELAY_MS = {
    "ingest": 250,
    "frames": 200,
    "spec": 180,
    "mechanics": 180,
    "build": 350,
    "playtest": 220,
    "judge": 300,
    "fix": 300,
}


def demo_events(game) -> list[dict]:
    """Return the sequential, deterministic demo event stream for *game*.

    Every event is ``{stage, agent, status, message, elapsed_ms, rule_id,
    fidelity, delay_ms}``. ``fidelity`` is ``None`` until the judge stage,
    where it carries the final score computed from the rules.
    """
    game = game if isinstance(game, dict) else {}
    title = str(game.get("title") or game.get("name") or "Untitled game")
    video_id = None
    for key in ("youtube_url", "video_url", "url", "youtube_id", "video_id"):
        video_id = parse_youtube_id(game.get(key))
        if video_id:
            break

    rules = _normalize_rules(game)
    fidelity = _fidelity(rules)
    failed = [r for r in rules if r["status"] == "fail"]

    events: list[dict] = []
    elapsed = 0

    def emit(stage, status, message, rule_id=None, event_fidelity=None):
        nonlocal elapsed
        elapsed += _STAGE_ELAPSED_MS[stage]
        events.append(
            {
                "stage": stage,
                "agent": AGENTS[stage],
                "status": status,
                "message": message,
                "elapsed_ms": elapsed,
                "rule_id": rule_id,
                "fidelity": event_fidelity,
                "delay_ms": _STAGE_DELAY_MS[stage],
            }
        )

    # ingest -------------------------------------------------------------
    if video_id:
        emit("ingest", "pass", f"Ingested '{title}' from YouTube video {video_id}.")
    else:
        emit("ingest", "pass", f"Ingested '{title}' from its description.")

    emit("frames", "skipped", "Demo catalog entry: no uploaded video, frame extraction skipped.")
    # spec: one event per rule, citing its timestamp ----------------------
    if rules:
        for rule in rules:
            emit(
                "spec",
                "pass",
                f"[{rule['timestamp']}] {rule['text']}",
                rule_id=rule["id"],
            )
    else:
        emit("spec", "pending", "No rules extracted yet for this game.")

    emit("mechanics", "pass", "Composed mechanics modules from the spec (demo replay).")
    # build --------------------------------------------------------------
    emit("build", "pass", f"Built a playable prototype of '{title}'.")

    # playtest: one event per rule ---------------------------------------
    if rules:
        for rule in rules:
            if rule["status"] == "pass":
                message = f"Rule {rule['id']} passed: {rule['text']}"
            elif rule["status"] == "fail":
                message = f"Rule {rule['id']} failed: {rule['text']}"
            else:
                message = f"Rule {rule['id']} pending verification: {rule['text']}"
            emit("playtest", rule["status"], message, rule_id=rule["id"])
    else:
        emit("playtest", "pending", "No rules to playtest yet.")

    # judge --------------------------------------------------------------
    judge_status = "pass" if fidelity >= 80 else "fail"
    emit(
        "judge",
        judge_status,
        f"Fidelity {fidelity:g}% across {len(rules)} rule(s).",
        event_fidelity=fidelity,
    )

    # fix ----------------------------------------------------------------
    if failed:
        ids = ", ".join(r["id"] for r in failed)
        emit(
            "fix",
            "pass",
            f"Applied fixes for {len(failed)} failing rule(s): {ids}.",
            event_fidelity=fidelity,
        )
    else:
        emit(
            "fix",
            "skipped",
            "No failing rules; fix stage skipped.",
            event_fidelity=fidelity,
        )

    return events
