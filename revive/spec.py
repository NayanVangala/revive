"""Build a playable game spec from title/description/transcript/frames.

Deterministic keyword extraction is the baseline and always succeeds
offline. When frame images are supplied, vision rules (from an injected
``vision_caller`` in tests, or the Anthropic Messages API when
``ANTHROPIC_API_KEY`` is set) are merged ahead of the deterministic rules.
The API key is only ever placed in the request header: it is never printed
or included in any returned value or error message.
"""

from __future__ import annotations

import base64
import json
import math
import os
import re
import urllib.request
from pathlib import Path

TEMPLATES = ("arena", "platformer", "racer", "snake")

_PALETTES = ("lime", "amber", "cyan", "magenta", "mono")

_DEFAULTS = {
    "speed": 1.0,
    "gravity": 0.3,
    "enemy_count": 3,
    "collect_target": 10,
    "lives": 3,
    "timer_seconds": 0,
    "mode": "versus",
    "palette": "lime",
}

# canonical key -> accepted aliases (canonical itself always accepted)
_ALIASES = {
    "enemy_count": ("enemy_count", "enemyCount"),
    "collect_target": ("collect_target", "collectTarget"),
    "timer_seconds": ("timer_seconds", "timerSeconds"),
}

_ANTHROPIC_URL = "https://api.anthropic.com/v1/messages"
_MEDIA_TYPES = {
    "png": "image/png",
    "jpg": "image/jpeg",
    "jpeg": "image/jpeg",
    "webp": "image/webp",
    "gif": "image/gif",
}


# --------------------------------------------------------------------------
# Parameter clamping
# --------------------------------------------------------------------------

def _as_number(value):
    """Float for real numbers / numeric strings, else ``None``."""
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        number = float(value)
    elif isinstance(value, str):
        try:
            number = float(value.strip())
        except ValueError:
            return None
    else:
        return None
    if not math.isfinite(number):
        return None
    return number


def _clamp_float(value, low, high, default):
    number = _as_number(value)
    if number is None:
        return default
    return float(min(high, max(low, number)))


def _clamp_int(value, low, high, default):
    number = _as_number(value)
    if number is None:
        return default
    return int(min(high, max(low, int(number))))


def clamp_params(params) -> dict:
    """Normalize/clamp a params dict; never raises on bad input types.

    Keys: ``speed`` 0.5-2.0, ``gravity`` 0-1, ``enemy_count`` 0-8 (alias
    ``enemyCount``), ``collect_target`` 1-50 (alias ``collectTarget``),
    ``lives`` 1-9, ``timer_seconds`` 0-600 (alias ``timerSeconds``),
    ``mode`` ``"versus"``/``"coop"``, ``palette`` one of lime/amber/cyan/
    magenta/mono. Out-of-range numbers clamp to the range; invalid values
    fall back to the defaults.
    """
    if not isinstance(params, dict):
        params = {}

    def pick(key):
        for name in _ALIASES.get(key, (key,)):
            if name in params:
                return params[name]
        return None

    mode_raw = pick("mode")
    mode = str(mode_raw).strip().lower() if mode_raw is not None else ""
    mode = {"co-op": "coop", "cooperative": "coop", "vs": "versus"}.get(mode, mode)
    if mode not in ("versus", "coop"):
        mode = _DEFAULTS["mode"]

    palette_raw = pick("palette")
    palette = str(palette_raw).strip().lower() if palette_raw is not None else ""
    if palette not in _PALETTES:
        palette = _DEFAULTS["palette"]

    return {
        "speed": _clamp_float(pick("speed"), 0.5, 2.0, _DEFAULTS["speed"]),
        "gravity": _clamp_float(pick("gravity"), 0.0, 1.0, _DEFAULTS["gravity"]),
        "enemy_count": _clamp_int(
            pick("enemy_count"), 0, 8, _DEFAULTS["enemy_count"]
        ),
        "collect_target": _clamp_int(
            pick("collect_target"), 1, 50, _DEFAULTS["collect_target"]
        ),
        "lives": _clamp_int(pick("lives"), 1, 9, _DEFAULTS["lives"]),
        "timer_seconds": _clamp_int(
            pick("timer_seconds"), 0, 600, _DEFAULTS["timer_seconds"]
        ),
        "mode": mode,
        "palette": palette,
    }


# --------------------------------------------------------------------------
# Deterministic extraction
# --------------------------------------------------------------------------

def _contains(haystack: str, keywords) -> bool:
    return any(
        re.search(r"\b" + re.escape(keyword) + r"\b", haystack)
        for keyword in keywords
    )


# template -> keywords; scored by distinct keyword hits, ties broken by the
# specificity order snake > racer > platformer (arena is the fallback).
_TEMPLATE_KEYWORDS = {
    "platformer": (
        "platform", "platformer", "platforms", "jump", "jumps", "jumping",
        "hop", "hops", "hopping",
    ),
    "racer": (
        "race", "racer", "racing", "kart", "lap", "laps", "drive",
        "driving", "car", "cars",
    ),
    "snake": ("snake", "grow tail", "grows tail", "growing tail", "long tail"),
}


def _pick_template(combined: str) -> str:
    scores = {}
    for template, keywords in _TEMPLATE_KEYWORDS.items():
        scores[template] = sum(
            1
            for keyword in keywords
            if re.search(r"\b" + re.escape(keyword) + r"\b", combined)
        )
    best = max(scores.values(), default=0)
    if best == 0:
        return "arena"
    for template in ("snake", "racer", "platformer"):
        if scores[template] == best:
            return template
    return "arena"  # pragma: no cover - unreachable


def _first_int(patterns, text):
    for pattern in patterns:
        match = re.search(pattern, text)
        if match:
            return int(match.group(1))
    return None


def _extract_numbers(combined: str) -> dict:
    """Pull numeric params mentioned in the text (unclamped)."""
    found = {}

    collect = _first_int(
        [
            r"\b(?:collect|grab|gather|get)\s+(\d+)\b",
            r"\b(?:reach|score)\s+(\d+)\b",
            r"\bfirst to\s+(\d+)\b",
            r"\b(\d+)\s+(?:coins|gems|items|pickups|points|collectibles)\b",
        ],
        combined,
    )
    if collect is not None:
        found["collect_target"] = collect

    lives = _first_int(
        [r"\b(\d+)\s+lives?\b", r"\blives?\s*(?:=|:|of)?\s*(\d+)\b"], combined
    )
    if lives is not None:
        found["lives"] = lives

    enemies = _first_int(
        [
            r"\b(\d+)\s+(?:enemies|enemy)\b",
            r"\benemies\s*(?:=|:|of)?\s*(\d+)\b",
        ],
        combined,
    )
    if enemies is not None:
        found["enemy_count"] = enemies

    timer = _first_int(
        [
            r"\b(\d+)\s*(?:seconds?|secs?)\s+(?:timer|time limit|countdown)\b",
            r"\b(?:timer|time limit|countdown)\b[^\d]{0,20}(\d+)\s*(?:seconds?|secs?)?\b",
            r"\b(\d+)\s*(?:seconds?|secs?)\s+to\s+(?:win|finish|complete|collect)\b",
        ],
        combined,
    )
    if timer is None:
        minutes = _first_int(
            [r"\b(\d+)\s*(?:minutes?|mins?)\s+(?:timer|time limit|countdown)\b"],
            combined,
        )
        if minutes is not None:
            timer = minutes * 60
    if timer is not None:
        found["timer_seconds"] = timer

    speed = re.search(r"\bspeed\s*(?:=|:|of)?\s*(\d+(?:\.\d+)?)\b", combined)
    if speed:
        found["speed"] = float(speed.group(1))
    gravity = re.search(r"\bgravity\s*(?:=|:|of)?\s*(\d+(?:\.\d+)?)\b", combined)
    if gravity:
        found["gravity"] = float(gravity.group(1))

    if _contains(combined, ("coop", "co-op", "cooperative", "co op")):
        found["mode"] = "coop"
    elif _contains(combined, ("versus", "vs")):
        found["mode"] = "versus"

    for palette in _PALETTES:
        if palette != "lime" and _contains(combined, (palette,)):
            found["palette"] = palette
            break

    return found


# category -> (keywords, text builder taking clamped params)
def _mechanics(params):
    timer = params["timer_seconds"]
    return [
        (
            "movement",
            ("move", "moves", "movement", "run", "running", "walk",
             "walking", "steer", "steering", "wasd", "arrow keys",
             "joystick", "drive", "driving"),
            "Player can move around the game world",
        ),
        (
            "jump",
            ("jump", "jumps", "jumping", "hop", "hops", "leap", "platform",
             "platforms"),
            "Player can jump between platforms",
        ),
        (
            "collect",
            ("collect", "collects", "collecting", "coin", "coins", "gem",
             "gems", "pickup", "pickups", "grab", "gather"),
            f"Collect {params['collect_target']} items to progress",
        ),
        (
            "enemy",
            ("enemy", "enemies", "boss", "hazard", "hazards", "monster",
             "monsters", "avoid"),
            f"Avoid or defeat {params['enemy_count']} enemies; "
            "touching one costs a life",
        ),
        (
            "timer",
            ("timer", "time limit", "countdown", "clock", "timed"),
            (
                f"Finish within {timer} seconds before the timer runs out"
                if timer > 0
                else "A timer counts down and ends the run at zero"
            ),
        ),
        (
            "multiplayer",
            ("multiplayer", "co-op", "coop", "cooperative", "two player",
             "2 player", "versus", "vs", "player 2", "second player"),
            (
                "Players cooperate in co-op mode"
                if params["mode"] == "coop"
                else "Players compete head-to-head in versus mode"
            ),
        ),
        (
            "lap",
            ("lap", "laps", "checkpoint", "checkpoints", "race", "racing",
             "finish line"),
            "Complete laps by passing every checkpoint in order",
        ),
        (
            "grow",
            ("grow", "grows", "growing", "long tail", "grow tail", "snake"),
            "Eating items makes the snake grow longer",
        ),
        (
            "score",
            ("score", "scores", "points", "point"),
            f"Earn score for each item collected, up to "
            f"{params['collect_target']}",
        ),
        (
            "win",
            ("win", "wins", "winning", "victory", "goal", "finish",
             "complete"),
            f"Win by collecting {params['collect_target']} items before "
            f"losing all {params['lives']} lives",
        ),
    ]


def _parse_timestamps(text: str):
    try:
        from revive.ingest import parse_transcript_timestamps
    except Exception:  # pragma: no cover - package import normally works
        try:
            from ingest import parse_transcript_timestamps  # type: ignore
        except Exception:
            return []
    return parse_transcript_timestamps(text)


def _deterministic_rules(title, description, transcript, params):
    """Keyword rules with per-rule source/confidence provenance.

    Movement and win rules are always present (``inferred`` when nothing in
    the input mentions them) so the spec is playable; if no mechanic at all
    matched, a generic collect rule joins them.
    """
    title_l = title.lower()
    description_l = description.lower()
    transcript_l = transcript.lower()
    stamped = _parse_timestamps(transcript)

    rules = []
    any_matched = False
    for category, keywords, text in _mechanics(params):
        source = confidence = timestamp = None
        seconds = None
        for entry in stamped:
            if _contains(entry["text"].lower(), keywords):
                source, confidence = "transcript", "high"
                timestamp, seconds = entry["timestamp"], entry["seconds"]
                break
        if source is None and _contains(transcript_l, keywords):
            source, confidence = "transcript", "medium"
        if source is None and _contains(description_l, keywords):
            source, confidence = "description", "medium"
        if source is None and _contains(title_l, keywords):
            source, confidence = "title", "low"
        if source is not None:
            any_matched = True
        elif category in ("movement", "win"):
            source, confidence = "inferred", "low"
        else:
            continue
        rules.append(
            {
                "id": "",  # renumbered by caller after any vision merge
                "text": text,
                "category": category,
                "timestamp": timestamp,
                "seconds": seconds,
                "source": source,
                "confidence": confidence,
                "status": "pending",
            }
        )

    if not any_matched:
        generic_collect = {
            "id": "",
            "text": f"Collect {params['collect_target']} items to progress",
            "category": "collect",
            "timestamp": None,
            "seconds": None,
            "source": "inferred",
            "confidence": "low",
            "status": "pending",
        }
        # movement, collect, win
        rules.insert(1, generic_collect)
    return rules


# --------------------------------------------------------------------------
# Vision rules
# --------------------------------------------------------------------------

def _normalize_vision_rules(payload):
    """Normalize a vision result (list of dicts/strings, or {rules: [...]}).

    Every rule is forced to ``source="frame"``, ``confidence="medium"``,
    ``status="pending"``. Raises ``ValueError`` if nothing usable came back.
    """
    if isinstance(payload, dict):
        payload = payload.get("rules")
    if not isinstance(payload, (list, tuple)) or not payload:
        raise ValueError("vision returned no rules")

    rules = []
    for item in payload:
        if isinstance(item, dict):
            text = (
                item.get("text")
                or item.get("description")
                or item.get("rule")
                or item.get("title")
                or ""
            )
            category = str(item.get("category") or "vision").strip() or "vision"
            timestamp = item.get("timestamp")
            timestamp = str(timestamp) if timestamp else None
            seconds = item.get("seconds")
            seconds = (
                int(seconds)
                if isinstance(seconds, (int, float))
                and not isinstance(seconds, bool)
                else None
            )
        else:
            text, category, timestamp, seconds = str(item), "vision", None, None
        text = str(text).strip()
        if not text:
            continue
        rules.append(
            {
                "id": "",
                "text": text,
                "category": category,
                "timestamp": timestamp,
                "seconds": seconds,
                "source": "frame",
                "confidence": "medium",
                "status": "pending",
            }
        )
    if not rules:
        raise ValueError("vision returned no usable rules")
    return rules


def _anthropic_vision_rules(frame_paths, title, description):
    """Real Anthropic Messages API vision call. Key stays in the header."""
    api_key = (os.environ.get("ANTHROPIC_API_KEY") or "").strip()
    if not api_key:
        raise RuntimeError("ANTHROPIC_API_KEY is not set")
    model = (os.environ.get("ANTHROPIC_MODEL") or "").strip() or "claude-haiku-5-5"

    content = []
    for frame_path in frame_paths:
        path = Path(str(frame_path))
        ext = path.suffix.lower().lstrip(".")
        media_type = _MEDIA_TYPES.get(ext)
        if media_type is None:
            raise ValueError(f"unsupported frame type: {ext or 'none'}")
        encoded = base64.b64encode(path.read_bytes()).decode("ascii")
        content.append(
            {
                "type": "image",
                "source": {
                    "type": "base64",
                    "media_type": media_type,
                    "data": encoded,
                },
            }
        )
    prompt = (
        "These are frames from a video game. Extract the gameplay rules "
        "visible in them. Reply with JSON only: a list of objects with "
        'keys "text" (one short rule) and "category" (one of movement, '
        "jump, collect, enemy, timer, multiplayer, score, win, lap, "
        "grow). No prose, no markdown fences."
    )
    if title:
        prompt += f"\nGame title: {title}"
    if description:
        prompt += f"\nDescription: {description}"
    content.append({"type": "text", "text": prompt})

    body = json.dumps(
        {
            "model": model,
            "max_tokens": 1000,
            "messages": [{"role": "user", "content": content}],
        }
    ).encode("utf-8")
    request = urllib.request.Request(
        _ANTHROPIC_URL,
        data=body,
        headers={
            "x-api-key": api_key,
            "anthropic-version": "2023-06-01",
            "content-type": "application/json",
        },
        method="POST",
    )
    with urllib.request.urlopen(request, timeout=30) as response:
        data = json.loads(response.read().decode("utf-8"))
    blocks = data.get("content") or []
    text = "".join(
        block.get("text", "") for block in blocks if isinstance(block, dict)
    ).strip()
    text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text).strip()
    return _normalize_vision_rules(json.loads(text))


def _dedupe_key(text: str) -> str:
    return re.sub(r"\s+", " ", str(text).strip().lower()).rstrip(".")


# --------------------------------------------------------------------------
# Template strings
# --------------------------------------------------------------------------

def _template_strings(template, params):
    target = params["collect_target"]
    lives = params["lives"]
    timer_clause = (
        f" within {params['timer_seconds']} seconds"
        if params["timer_seconds"] > 0
        else ""
    )
    strings = {
        "arena": (
            "WASD or arrow keys to move; Space to interact or attack",
            f"Score a point for each item collected; reach {target} "
            "collectibles to max out the score",
            f"Collect {target} items{timer_clause} before losing all "
            f"{lives} lives",
        ),
        "platformer": (
            "Arrow keys or A/D to move; Space to jump",
            f"Score a point for each item collected; reach {target} "
            "collectibles along the way",
            f"Reach the goal collecting {target} items{timer_clause} "
            f"before losing all {lives} lives",
        ),
        "racer": (
            "Arrow keys or WASD to steer, accelerate and brake",
            f"Score for checkpoints cleared and {target} pickups "
            "collected on track",
            f"Finish the laps and collect {target} pickups{timer_clause} "
            f"before losing all {lives} lives",
        ),
        "snake": (
            "Arrow keys or WASD to steer the snake",
            f"Score a point and grow longer for each item eaten; reach "
            f"{target} items to max out the score",
            f"Grow by eating {target} items{timer_clause} before losing "
            f"all {lives} lives",
        ),
    }
    return strings[template]


# --------------------------------------------------------------------------
# Entry point
# --------------------------------------------------------------------------

def build_spec(
    title="",
    description="",
    transcript="",
    metadata=None,
    frame_paths=None,
    vision_caller=None,
) -> dict:
    """Build a game spec dict; always ``ok=True`` (deterministic fallback).

    Returns ``{ok, source, template, genre, params, controls, scoring,
    win_condition, rules, confidence, error}``. ``source`` is
    ``"deterministic"`` normally, or ``"vision+deterministic"`` when frame
    vision succeeded; vision rules merge ahead of deterministic ones,
    deduped by lowercased text. On vision failure the deterministic spec is
    kept and ``error`` notes the failure type.
    """
    title = "" if title is None else str(title)
    description = "" if description is None else str(description)
    transcript = "" if transcript is None else str(transcript)
    if not isinstance(metadata, dict):
        metadata = {}
    if not title and metadata.get("title"):
        title = str(metadata["title"])
    if not description and metadata.get("description"):
        description = str(metadata["description"])

    combined = "\n".join((title, description, transcript)).lower()
    template = _pick_template(combined)

    # Precedence: defaults < metadata params < numbers stated in the text.
    raw_params = {}
    if isinstance(metadata.get("params"), dict):
        raw_params.update(metadata["params"])
    for key in list(_DEFAULTS) + ["enemyCount", "collectTarget", "timerSeconds"]:
        if key in metadata:
            raw_params[key] = metadata[key]
    raw_params.update(_extract_numbers(combined))
    params = clamp_params(raw_params)

    rules = _deterministic_rules(title, description, transcript, params)
    source = "deterministic"
    error = None

    if isinstance(frame_paths, (str, Path)):
        frame_paths = [frame_paths]
    frames = list(frame_paths) if frame_paths else []
    if frames:
        try:
            if vision_caller is not None:
                vision_rules = _normalize_vision_rules(vision_caller(frames))
            elif (os.environ.get("ANTHROPIC_API_KEY") or "").strip():
                vision_rules = _anthropic_vision_rules(frames, title, description)
            else:
                raise RuntimeError("ANTHROPIC_API_KEY is not set")
        except Exception as exc:
            vision_rules = None
            if isinstance(exc, RuntimeError) and "ANTHROPIC_API_KEY" in str(exc):
                error = "vision unavailable: ANTHROPIC_API_KEY is not set"
            else:
                error = f"vision failed: {type(exc).__name__}"
        if vision_rules:
            seen = set()
            merged = []
            for rule in vision_rules + rules:
                key = _dedupe_key(rule["text"])
                if key in seen:
                    continue
                seen.add(key)
                merged.append(rule)
            rules = merged
            source = "vision+deterministic"
            error = None

    for index, rule in enumerate(rules):
        rule["id"] = f"r{index + 1}"

    confidences = {rule["confidence"] for rule in rules}
    if "high" in confidences:
        confidence = "high"
    elif "medium" in confidences:
        confidence = "medium"
    else:
        confidence = "low"

    controls, scoring, win_condition = _template_strings(template, params)
    return {
        "ok": True,
        "source": source,
        "template": template,
        "genre": template,
        "params": params,
        "controls": controls,
        "scoring": scoring,
        "win_condition": win_condition,
        "rules": rules,
        "confidence": confidence,
        "error": error,
    }
