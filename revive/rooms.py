"""Multiplayer rooms for Revive, persisted through ``revive.store.Store``.

Rooms are casual co-op lobbies: a host plus bots filling to 4 players,
humans can join by 6-character code up to 8 total. Bot positions are
computed deterministically on read from elapsed time since room
creation (never stored), so every client polling the same room sees
the same bot movement without any server tick loop.
"""

from __future__ import annotations

import hashlib
import math
import secrets
import uuid
from datetime import datetime, timezone
from typing import Optional

try:  # package import (normal) with a fallback for direct module use
    from .store import _now_iso, _parse_iso
    from .anticheat import AntiCheat, ensure_anticheat_table, log_flags
except ImportError:  # pragma: no cover
    from store import _now_iso, _parse_iso  # type: ignore
    from anticheat import AntiCheat, ensure_anticheat_table, log_flags  # type: ignore

# A human player counts as online when seen within this window.
PRESENCE_WINDOW_SECONDS = 15.0
DEFAULT_IDLE_ROOM_SECONDS = 1800


def _coerce_dt(value, default=None):
    """Coerce epoch seconds / datetime / ISO string to an aware datetime."""
    if value is None:
        return default
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return datetime.fromtimestamp(float(value), tz=timezone.utc)
    parsed = _parse_iso(value)
    return parsed if parsed is not None else default


def _iso_of(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat(timespec="seconds")

# No 0/O/1/I (and no L) so codes survive being read aloud / typed.
_CODE_ALPHABET = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"
_CODE_LENGTH = 6
_MAX_PLAYERS = 8
_BOT_NAMES = ("Bot Ada", "Bot Bo", "Bot Cy")
# Deterministic spawn points inside the 720x440 arena.
_SPAWNS = (
    (120.0, 220.0),  # host
    (240.0, 120.0),  # Bot Ada
    (480.0, 320.0),  # Bot Bo
    (600.0, 140.0),  # Bot Cy
    (180.0, 340.0),
    (360.0, 220.0),
    (540.0, 220.0),
    (360.0, 100.0),
)
_ARENA_W = 720.0
_ARENA_H = 440.0


def _clamp(value, low: float, high: float) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError):
        number = low
    if math.isnan(number):
        number = low
    return max(low, min(high, number))


def _sanitize_name(name) -> str:
    cleaned = " ".join(str(name or "").split())[:24].strip()
    return cleaned or "Player"


def _normalize_code(code) -> str:
    return str(code or "").strip().upper()


class RoomManager:
    """Create/join/update rooms stored in the shared ``Store`` database."""

    def __init__(self, store):
        self.store = store
        self.anticheat = AntiCheat()
        # Phase 3 migrations owned by this module: players.last_seen_at
        # (presence heartbeat; updated_at stays the canonical write stamp
        # and last_seen_at mirrors it) plus the anticheat log table.
        with self.store.lock:
            pcols = {r[1] for r in self.store.conn.execute("PRAGMA table_info(players)")}
            self._has_last_seen = "last_seen_at" in pcols
            if not self._has_last_seen:
                self.store.conn.execute("ALTER TABLE players ADD COLUMN last_seen_at TEXT")
                self.store.conn.execute(
                    "UPDATE players SET last_seen_at = updated_at WHERE last_seen_at IS NULL"
                )
                self._has_last_seen = True
            self.store.conn.commit()
        ensure_anticheat_table(self.store)

    # -- internal helpers (call with store.lock held) ----------------------

    def _room_row(self, code: str):
        return self.store.conn.execute(
            "SELECT * FROM rooms WHERE code = ?", (code,)
        ).fetchone()

    def _insert_player(self, code, player_id, name, x, y, is_bot, now, secret=""):
        # Only the SHA-256 of a player secret is ever stored.
        if secret:
            secret = hashlib.sha256(str(secret).encode("utf-8")).hexdigest()
        if self._has_last_seen:
            self.store.conn.execute(
                "INSERT INTO players (room_code, player_id, name, x, y, score,"
                " is_bot, updated_at, secret, last_seen_at)"
                " VALUES (?, ?, ?, ?, ?, 0, ?, ?, ?, ?)",
                (code, player_id, name, float(x), float(y), 1 if is_bot else 0,
                 now, secret, now),
            )
        else:  # pragma: no cover - migration above guarantees the column
            self.store.conn.execute(
                "INSERT INTO players (room_code, player_id, name, x, y, score,"
                " is_bot, updated_at, secret) VALUES (?, ?, ?, ?, ?, 0, ?, ?, ?)",
                (code, player_id, name, float(x), float(y), 1 if is_bot else 0, now, secret),
            )

    def verify_player(self, code, player_id, secret) -> bool:
        code = _normalize_code(code)
        if not code or not player_id or not secret:
            return False
        with self.store.lock:
            row = self.store.conn.execute(
                "SELECT secret FROM players WHERE room_code = ? AND player_id = ? AND is_bot = 0",
                (code, str(player_id))).fetchone()
            if not row or not row[0]:
                return False
            stored = str(row[0])
            digest = hashlib.sha256(str(secret).encode("utf-8")).hexdigest()
            if secrets.compare_digest(stored, digest):
                return True
            # Legacy rows written before hashing: plain compare, once.
            return len(stored) != 64 and secrets.compare_digest(stored, str(secret))

    def is_host(self, code, player_id, secret) -> bool:
        code = _normalize_code(code)
        with self.store.lock:
            row = self._room_row(code) if code else None
            return bool(row and row["host_player_id"] == str(player_id or "")
                        and self.verify_player(code, player_id, secret))

    def _room_dict(self, row, now=None) -> dict:
        now_dt = _coerce_dt(now, datetime.now(timezone.utc))
        created = _parse_iso(row["created_at"])
        elapsed = 0.0
        if created is not None:
            elapsed = max(0.0, (now_dt - created).total_seconds())
        player_rows = self.store.conn.execute(
            "SELECT * FROM players WHERE room_code = ? ORDER BY rowid ASC",
            (row["code"],),
        ).fetchall()
        players = []
        bot_index = 0
        for player in player_rows:
            x, y = float(player["x"] or 0.0), float(player["y"] or 0.0)
            score = int(player["score"] or 0)
            is_bot = bool(player["is_bot"])
            if is_bot:
                # Deterministic drift around the bot's spawn point: a
                # pure function of elapsed time and bot index, so reads
                # at the same moment agree across clients.
                phase = bot_index * 2.1
                x = _clamp(x + 90.0 * math.sin(elapsed / 7.0 + phase), 0, _ARENA_W)
                y = _clamp(y + 60.0 * math.cos(elapsed / 9.0 + phase), 0, _ARENA_H)
                if row["status"] == "playing":
                    score += int(elapsed // 20)
                bot_index += 1
            last_seen_raw = (
                player["last_seen_at"]
                if "last_seen_at" in player.keys() and player["last_seen_at"]
                else player["updated_at"]
            ) or ""
            last_seen_dt = _parse_iso(last_seen_raw)
            if is_bot:
                online = True
            elif last_seen_dt is not None:
                online = 0.0 <= (now_dt - last_seen_dt).total_seconds() <= PRESENCE_WINDOW_SECONDS
            else:
                online = False
            flagged = (not is_bot) and self.anticheat.is_kicked(player["player_id"])
            players.append(
                {
                    "player_id": player["player_id"],
                    "name": player["name"] or "Player",
                    "x": round(_clamp(x, 0, _ARENA_W), 2),
                    "y": round(_clamp(y, 0, _ARENA_H), 2),
                    "score": score,
                    "is_bot": is_bot,
                    # Presence + anti-cheat status. Never any secrets.
                    "presence": "online" if online else "offline",
                    "online": online,
                    "last_seen_at": last_seen_raw,
                    "anticheat_flagged": flagged,
                    "flagged": flagged,
                }
            )
        return {
            "code": row["code"],
            "revival_id": row["revival_id"],
            "status": row["status"] or "lobby",
            "host_name": row["host_name"] or "Player",
            "players": players,
            "shared_score": sum(p["score"] for p in players),
            "created_at": row["created_at"] or "",
            "updated_at": row["updated_at"] or "",
        }

    # -- public API ---------------------------------------------------------

    def create_room(self, revival_id, host_name) -> dict:
        host_name = _sanitize_name(host_name)
        host_player_id = uuid.uuid4().hex[:10]
        now = _now_iso()
        with self.store.lock:
            code = None
            for _ in range(100):
                candidate = "".join(
                    secrets.choice(_CODE_ALPHABET) for _ in range(_CODE_LENGTH)
                )
                if self._room_row(candidate) is None:
                    code = candidate
                    break
            if code is None:  # pragma: no cover - alphabet^6 space
                raise RuntimeError("could not allocate a unique room code")
            self.store.conn.execute(
                "INSERT INTO rooms (code, revival_id, host_name, host_player_id,"
                " status, created_at, updated_at) VALUES (?, ?, ?, ?, 'lobby', ?, ?)",
                (code, str(revival_id or ""), host_name, host_player_id, now, now),
            )
            host_secret = secrets.token_urlsafe(24)
            self._insert_player(
                code, host_player_id, host_name, *_SPAWNS[0], False, now, host_secret
            )
            for index, bot_name in enumerate(_BOT_NAMES):
                self._insert_player(
                    code,
                    uuid.uuid4().hex[:10],
                    bot_name,
                    *_SPAWNS[index + 1],
                    True,
                    now,
                )
            self.store.conn.commit()
            room = self._room_dict(self._room_row(code))
        room["player_id"] = host_player_id
        room["player_secret"] = host_secret
        return room

    def join_room(self, code, name) -> Optional[dict]:
        code = _normalize_code(code)
        if not code:
            return None
        player_id = uuid.uuid4().hex[:10]
        now = _now_iso()
        with self.store.lock:
            row = self._room_row(code)
            if row is None:
                return None
            count = self.store.conn.execute(
                "SELECT COUNT(*) AS n FROM players WHERE room_code = ?", (code,)
            ).fetchone()["n"]
            if count >= _MAX_PLAYERS:
                return None
            spawn = _SPAWNS[min(count, len(_SPAWNS) - 1)]
            player_secret = secrets.token_urlsafe(24)
            self._insert_player(
                code, player_id, _sanitize_name(name), *spawn, False, now, player_secret
            )
            self.store.conn.execute(
                "UPDATE rooms SET updated_at = ? WHERE code = ?", (now, code)
            )
            self.store.conn.commit()
            room = self._room_dict(self._room_row(code))
        room["player_id"] = player_id
        room["player_secret"] = player_secret
        return room

    def get_room(self, code, now=None) -> Optional[dict]:
        code = _normalize_code(code)
        if not code:
            return None
        with self.store.lock:
            row = self._room_row(code)
            return self._room_dict(row, now=now) if row is not None else None

    def heartbeat(self, code, player_id, now=None) -> Optional[dict]:
        """Refresh a human player's presence stamp; returns the room dict."""
        code = _normalize_code(code)
        if not code:
            return None
        now_dt = _coerce_dt(now, datetime.now(timezone.utc))
        now = _iso_of(now_dt)
        with self.store.lock:
            if self._room_row(code) is None:
                return None
            cursor = self.store.conn.execute(
                "UPDATE players SET updated_at = ?, last_seen_at = ?"
                " WHERE room_code = ? AND player_id = ? AND is_bot = 0",
                (now, now, code, str(player_id or "")),
            )
            if cursor.rowcount == 0:
                return None
            self.store.conn.commit()
            return self._room_dict(self._room_row(code), now=now_dt)

    def update_player(self, code, player_id, x, y, score, now=None) -> Optional[dict]:
        code = _normalize_code(code)
        if not code:
            return None
        now_dt = _coerce_dt(now, datetime.now(timezone.utc))
        now = _iso_of(now_dt)
        with self.store.lock:
            row = self._room_row(code)
            if row is None:
                return None
            player = self.store.conn.execute(
                "SELECT * FROM players WHERE room_code = ? AND player_id = ?",
                (code, str(player_id or "")),
            ).fetchone()
            if player is None:
                return None
            if not player["is_bot"]:
                pid = player["player_id"]
                # Anti-cheat strike policy: every update is validated and
                # any flags are persisted to anticheat_log. A player who
                # reaches the severe-flag kick threshold is frozen (later
                # updates are ignored) and shows as flagged in the room
                # dict. AntiCheat.validate_update also returns strict
                # corrected values for callers that want them.
                if self.anticheat.is_kicked(pid):
                    return self._room_dict(self._room_row(code), now=now_dt)
                prev_seen = _parse_iso(player["updated_at"])
                dt = (
                    max(0.0, (now_dt - prev_seen).total_seconds())
                    if prev_seen is not None
                    else 0.0
                )
                prev = {
                    "player_id": pid,
                    "x": float(player["x"] or 0.0),
                    "y": float(player["y"] or 0.0),
                    "score": int(player["score"] or 0),
                }
                new = {"player_id": pid, "x": x, "y": y, "score": score}
                _ok, flags, corrected = self.anticheat.validate_update(
                    prev, new, dt, now_dt
                )
                if flags:
                    log_flags(
                        self.store, code, pid, flags,
                        detail={"prev": prev, "new": new, "corrected": corrected},
                        now=now_dt,
                    )
                self.store.conn.execute(
                    "UPDATE players SET x = ?, y = ?, score = ?, updated_at = ?,"
                    " last_seen_at = ?"
                    " WHERE room_code = ? AND player_id = ?",
                    (
                        _clamp(x, 0, _ARENA_W),
                        _clamp(y, 0, _ARENA_H),
                        int(_clamp(score, 0, 999)),
                        now,
                        now,
                        code,
                        pid,
                    ),
                )
                self.store.conn.execute(
                    "UPDATE rooms SET updated_at = ? WHERE code = ?", (now, code)
                )
                self.store.conn.commit()
            return self._room_dict(self._room_row(code), now=now_dt)

    def cleanup_idle_rooms(self, max_idle_seconds=DEFAULT_IDLE_ROOM_SECONDS,
                           now=None) -> int:
        """Delete rooms with no human heartbeat for ``max_idle_seconds``.

        A room's last human heartbeat is the newest ``last_seen_at`` /
        ``updated_at`` among its non-bot players (falling back to the
        room's own timestamps when it has no humans). Rooms seen more
        recently are never deleted. Returns the number deleted.
        """
        now_dt = _coerce_dt(now, datetime.now(timezone.utc))
        deleted = 0
        with self.store.lock:
            rows = self.store.conn.execute("SELECT * FROM rooms").fetchall()
            for row in rows:
                stamps = self.store.conn.execute(
                    "SELECT updated_at, last_seen_at FROM players"
                    " WHERE room_code = ? AND is_bot = 0",
                    (row["code"],),
                ).fetchall()
                seen = []
                for stamp in stamps:
                    for key in ("last_seen_at", "updated_at"):
                        if key in stamp.keys() and stamp[key]:
                            parsed = _parse_iso(stamp[key])
                            if parsed is not None:
                                seen.append(parsed)
                if not seen:
                    for key in ("updated_at", "created_at"):
                        parsed = _parse_iso(row[key])
                        if parsed is not None:
                            seen.append(parsed)
                if not seen:
                    continue
                if (now_dt - max(seen)).total_seconds() <= float(max_idle_seconds):
                    continue  # active room: never delete
                self.store.conn.execute(
                    "DELETE FROM players WHERE room_code = ?", (row["code"],)
                )
                self.store.conn.execute(
                    "DELETE FROM rooms WHERE code = ?", (row["code"],)
                )
                deleted += 1
            if deleted:
                self.store.conn.commit()
        return deleted

    def start_room(self, code) -> Optional[dict]:
        code = _normalize_code(code)
        if not code:
            return None
        with self.store.lock:
            if self._room_row(code) is None:
                return None
            self.store.conn.execute(
                "UPDATE rooms SET status = 'playing', updated_at = ? WHERE code = ?",
                (_now_iso(), code),
            )
            self.store.conn.commit()
            return self._room_dict(self._room_row(code))


def cleanup_idle_rooms(store, max_idle_seconds=DEFAULT_IDLE_ROOM_SECONDS,
                       now=None) -> int:
    """Module-level form: ``cleanup_idle_rooms(store, max_idle_seconds, now)``.

    Builds a throwaway RoomManager over ``store`` and delegates; note the
    manager's in-memory anti-cheat state is not shared with any live one.
    """
    return RoomManager(store).cleanup_idle_rooms(
        max_idle_seconds=max_idle_seconds, now=now
    )
