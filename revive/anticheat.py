"""Server-side anti-cheat validation for Revive multiplayer rooms.

Stdlib only. ``AntiCheat`` keeps per-player state in memory (update-rate
window, replay signatures, severe-flag count) and validates one proposed
player update at a time::

    ok, flags, corrected = anticheat.validate_update(prev, new, dt, now)

``prev`` / ``new`` are dicts with ``x``, ``y`` and ``score`` keys (floats /
ints), optionally ``player_id`` and a timestamp under ``ts``,
``timestamp`` or ``client_ts`` (epoch seconds, datetime, or ISO string).
``dt_seconds`` is the elapsed time since ``prev``; when ``None`` it is
derived from the two timestamps if present, else treated as 0.
``now`` is injectable for tests: epoch seconds, an aware/naive datetime,
an ISO string, or ``None`` for the wall clock.

``corrected`` is a copy of ``new`` made safe to apply:

- position clamped into the 720x440 arena,
- on a teleport, position pulled back to the furthest point reachable
  at ``max_speed`` (plus slack) from ``prev``,
- on a score spoof, score pulled back to ``prev`` (decrease) or
  ``prev + max_score_increment`` (too-large jump).

Severe flags (``teleport``, ``score_spoof``, ``rate_limit``, ``replay``,
``timestamp_regression``) accumulate per player; at ``kick_threshold``
(default 3) the player is flagged/kicked: ``is_kicked(player_id)``.

Flag events can be persisted with :func:`log_flags`, which creates the
``anticheat_log`` table on the shared store database if needed.
"""

from __future__ import annotations

import json
import math
import time
from datetime import datetime, timezone

ARENA_W = 720.0
ARENA_H = 440.0
MAX_SPEED = 400.0          # px per second
TELEPORT_SLACK = 32.0      # px of grace on top of speed * dt
MAX_SCORE_INCREMENT = 10   # per update
MAX_UPDATES_PER_SECOND = 20
KICK_THRESHOLD = 3         # severe flags before a player is kicked
REPLAY_THRESHOLD = 3       # identical repeats tolerated before flagging

SEVERE_FLAGS = frozenset(
    {"teleport", "score_spoof", "rate_limit", "replay", "timestamp_regression"}
)

_LOG_SCHEMA = """
CREATE TABLE IF NOT EXISTS anticheat_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    room_code TEXT,
    player_id TEXT,
    flag TEXT,
    detail TEXT,
    created_at TEXT
);
"""


def _to_seconds(value, default=None):
    """Coerce epoch / datetime / ISO string to epoch seconds (float)."""
    if value is None:
        return default
    if isinstance(value, datetime):
        dt = value if value.tzinfo else value.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value)
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return default
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.timestamp()


def _iso_from_seconds(seconds: float) -> str:
    return datetime.fromtimestamp(seconds, tz=timezone.utc).isoformat(
        timespec="seconds"
    )


def _num(value, default=0.0):
    try:
        number = float(value)
    except (TypeError, ValueError):
        return default
    return default if math.isnan(number) else number


def _clamp(value, low, high):
    return max(low, min(high, value))


def _payload_ts(update: dict):
    for key in ("ts", "timestamp", "client_ts", "time"):
        if update.get(key) is not None:
            return _to_seconds(update.get(key))
    return None


def ensure_anticheat_table(store) -> None:
    """Create ``anticheat_log`` if missing (call under no lock; takes it)."""
    with store.lock:
        store.conn.execute(_LOG_SCHEMA)
        store.conn.commit()


def log_flags(store, room_code, player_id, flags, detail=None, now=None) -> int:
    """Persist one ``anticheat_log`` row per flag; returns rows written.

    ``detail`` may be a string, a dict (JSON-encoded), or a dict mapping
    flag name to its own detail string/dict.
    """
    flags = [str(f) for f in (flags or [])]
    if not flags:
        return 0
    created_at = _iso_from_seconds(_to_seconds(now, time.time()))
    with store.lock:
        store.conn.execute(_LOG_SCHEMA)
        for flag in flags:
            item = detail
            if isinstance(detail, dict) and flag in detail:
                item = detail[flag]
            text = item if isinstance(item, str) else json.dumps(item or {}, default=str)
            store.conn.execute(
                "INSERT INTO anticheat_log (room_code, player_id, flag, detail,"
                " created_at) VALUES (?, ?, ?, ?, ?)",
                (str(room_code or ""), str(player_id or ""), flag, text, created_at),
            )
        store.conn.commit()
    return len(flags)


class AntiCheat:
    """Per-player cheat validation with a severe-flag kick threshold."""

    def __init__(
        self,
        max_speed=MAX_SPEED,
        arena_w=ARENA_W,
        arena_h=ARENA_H,
        max_score_increment=MAX_SCORE_INCREMENT,
        max_updates_per_second=MAX_UPDATES_PER_SECOND,
        teleport_slack=TELEPORT_SLACK,
        kick_threshold=KICK_THRESHOLD,
        replay_threshold=REPLAY_THRESHOLD,
    ):
        self.max_speed = float(max_speed)
        self.arena_w = float(arena_w)
        self.arena_h = float(arena_h)
        self.max_score_increment = int(max_score_increment)
        self.max_updates_per_second = int(max_updates_per_second)
        self.teleport_slack = float(teleport_slack)
        self.kick_threshold = int(kick_threshold)
        self.replay_threshold = int(replay_threshold)
        self._state: dict[str, dict] = {}

    # -- state --------------------------------------------------------------

    def _player(self, player_id) -> dict:
        key = str(player_id or "default")
        return self._state.setdefault(
            key,
            {
                "update_times": [],   # epoch seconds, pruned to a 1s window
                "signatures": {},     # payload signature -> repeat count
                "severe_count": 0,
                "kicked": False,
                "last_ts": None,
            },
        )

    def severe_count(self, player_id) -> int:
        state = self._state.get(str(player_id or "default"))
        return int(state["severe_count"]) if state else 0

    def is_kicked(self, player_id) -> bool:
        """True once ``player_id`` has >= kick_threshold severe flags."""
        state = self._state.get(str(player_id or "default"))
        return bool(state and state["kicked"])

    # ``flagged`` is the same state under the name the room dict exposes.
    def is_flagged(self, player_id) -> bool:
        return self.is_kicked(player_id)

    def flagged_players(self) -> list:
        return [pid for pid, s in self._state.items() if s["kicked"]]

    def reset(self, player_id) -> None:
        self._state.pop(str(player_id or "default"), None)

    def log_flags(self, store, room_code, player_id, flags, detail=None, now=None):
        return log_flags(store, room_code, player_id, flags, detail=detail, now=now)

    # -- validation -----------------------------------------------------------

    def validate_update(self, prev, new, dt_seconds=None, now=None):
        """Validate one update. Returns ``(ok, flags, corrected)``.

        ``ok`` is True only when no flag was raised. ``flags`` is a list
        of flag names (no duplicates). ``corrected`` is always safe to
        apply even when ``ok`` is False.
        """
        prev = dict(prev or {})
        new = dict(new or {})
        player_id = new.get("player_id") or prev.get("player_id") or "default"
        state = self._player(player_id)
        now_s = _to_seconds(now, time.time())

        px, py = _num(prev.get("x")), _num(prev.get("y"))
        pscore = int(_num(prev.get("score")))
        nx, ny = _num(new.get("x"), px), _num(new.get("y"), py)
        nscore = int(_num(new.get("score"), pscore))

        corrected = dict(new)
        corrected["x"] = _clamp(nx, 0.0, self.arena_w)
        corrected["y"] = _clamp(ny, 0.0, self.arena_h)
        corrected["score"] = nscore

        flags: list[str] = []

        def flag(name):
            if name not in flags:
                flags.append(name)

        # Arena bounds.
        if not (0.0 <= nx <= self.arena_w) or not (0.0 <= ny <= self.arena_h):
            flag("out_of_bounds")

        # Timestamps must be monotonic (payload ts and/or derived dt).
        prev_ts, new_ts = _payload_ts(prev), _payload_ts(new)
        if dt_seconds is None:
            dt = (
                new_ts - prev_ts
                if (prev_ts is not None and new_ts is not None)
                else 0.0
            )
        else:
            dt = _num(dt_seconds)
        if dt < 0 or (prev_ts is not None and new_ts is not None and new_ts < prev_ts):
            flag("timestamp_regression")
            dt = 0.0
        if new_ts is not None:
            if state["last_ts"] is not None and new_ts < state["last_ts"]:
                flag("timestamp_regression")
            state["last_ts"] = new_ts

        # Teleport / speed check.
        distance = math.hypot(nx - px, ny - py)
        allowed = self.max_speed * max(dt, 0.0) + self.teleport_slack
        if distance > allowed:
            flag("teleport")
            if distance > 0:
                ratio = allowed / distance
                corrected["x"] = _clamp(px + (nx - px) * ratio, 0.0, self.arena_w)
                corrected["y"] = _clamp(py + (ny - py) * ratio, 0.0, self.arena_h)

        # Score may only grow, by at most max_score_increment per update.
        if nscore < pscore or nscore - pscore > self.max_score_increment:
            flag("score_spoof")
            corrected["score"] = (
                pscore if nscore < pscore else pscore + self.max_score_increment
            )

        # Update rate limit: sliding 1-second window per player.
        window = [t for t in state["update_times"] if now_s - t < 1.0]
        window.append(now_s)
        state["update_times"] = window
        if len(window) > self.max_updates_per_second:
            flag("rate_limit")

        # Replay: same timestamp + payload seen too many times.
        signature = (new_ts, round(nx, 3), round(ny, 3), nscore)
        count = state["signatures"].get(signature, 0) + 1
        state["signatures"][signature] = count
        if count > self.replay_threshold:
            flag("replay")

        severe = [f for f in flags if f in SEVERE_FLAGS]
        if severe:
            state["severe_count"] += len(severe)
            if state["severe_count"] >= self.kick_threshold:
                state["kicked"] = True

        return (not flags), flags, corrected
