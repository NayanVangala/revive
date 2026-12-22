"""SQLite persistence for Revive revivals, rules, runs, and rooms.

Stdlib only. A single connection guarded by an ``threading.RLock``
(``self.lock``) so the threaded HTTP server can share one ``Store``.
Rooms/players tables live here too; ``revive.rooms.RoomManager`` works
through ``store.conn`` under ``store.lock``.
"""

from __future__ import annotations

import json
import os
import sqlite3
import threading
import time
import uuid
from datetime import datetime, timezone
from typing import Any, Optional

_SCHEMA = """
CREATE TABLE IF NOT EXISTS revivals (
    id TEXT PRIMARY KEY,
    title TEXT,
    youtube_url TEXT,
    video_id TEXT,
    author TEXT,
    thumbnail_url TEXT,
    description TEXT,
    transcript TEXT,
    template TEXT,
    genre TEXT,
    spec_json TEXT,
    params_json TEXT,
    fidelity REAL,
    source TEXT,
    created_at TEXT,
    updated_at TEXT
);
CREATE TABLE IF NOT EXISTS rules (
    revival_id TEXT,
    rule_id TEXT,
    text TEXT,
    category TEXT,
    timestamp TEXT,
    seconds INTEGER,
    source TEXT,
    confidence TEXT,
    status TEXT,
    reason TEXT,
    PRIMARY KEY (revival_id, rule_id)
);
CREATE TABLE IF NOT EXISTS runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    revival_id TEXT,
    seed INTEGER,
    fidelity REAL,
    passed INTEGER,
    total INTEGER,
    log_json TEXT,
    regression INTEGER,
    created_at TEXT
);
CREATE TABLE IF NOT EXISTS rooms (
    code TEXT PRIMARY KEY,
    revival_id TEXT,
    host_name TEXT,
    host_player_id TEXT,
    status TEXT,
    created_at TEXT,
    updated_at TEXT
);
CREATE TABLE IF NOT EXISTS players (
    room_code TEXT,
    player_id TEXT,
    name TEXT,
    x REAL,
    y REAL,
    score INTEGER,
    is_bot INTEGER,
    updated_at TEXT,
    PRIMARY KEY (room_code, player_id)
);
"""


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _parse_iso(value: Any) -> Optional[datetime]:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def _safe_json(raw: Any, default: Any) -> Any:
    if raw is None or raw == "":
        return default
    if isinstance(raw, (dict, list)):
        return raw
    try:
        parsed = json.loads(raw)
    except (TypeError, ValueError):
        return default
    return parsed if isinstance(parsed, type(default)) else default


def _as_float(value: Any, default: Optional[float] = None) -> Optional[float]:
    try:
        if value is None or value == "":
            return default
        return float(value)
    except (TypeError, ValueError):
        return default


def _as_int(value: Any, default: int = 0) -> int:
    try:
        if value is None or value == "":
            return default
        return int(float(value)) if isinstance(value, str) else int(value)
    except (TypeError, ValueError):
        return default


def _text(value: Any) -> str:
    return "" if value is None else str(value)


def _seconds_from_timestamp(timestamp: str) -> int:
    parts = str(timestamp or "").strip().split(":")
    try:
        nums = [int(float(p)) for p in parts if p != ""]
    except ValueError:
        return 0
    if len(nums) == 3:
        return nums[0] * 3600 + nums[1] * 60 + nums[2]
    if len(nums) == 2:
        return nums[0] * 60 + nums[1]
    if len(nums) == 1:
        return nums[0]
    return 0


def _timestamp_from_seconds(seconds: int) -> str:
    seconds = max(0, int(seconds))
    return f"{seconds // 60:02d}:{seconds % 60:02d}"


def _normalize_status(value: Any) -> str:
    status = _text(value).strip().lower()
    if status in ("pass", "passed", "ok", "verified"):
        return "pass"
    if status in ("fail", "failed"):
        return "fail"
    return status or "pending"


def _fidelity_from_rules(rules: list[dict]) -> float:
    """0-100 fidelity: pass=1, pending=0.5, anything else=0."""
    if not rules:
        return 0.0
    points = 0.0
    for rule in rules:
        status = _normalize_status(rule.get("status"))
        if status == "pass":
            points += 1.0
        elif status == "pending":
            points += 0.5
    return round(100.0 * points / len(rules), 2)


def _normalize_rule(rule: Any, index: int) -> dict:
    if not isinstance(rule, dict):
        rule = {"text": _text(rule)}
    timestamp = _text(rule.get("timestamp") or rule.get("time")).strip()
    if rule.get("seconds") is not None:
        seconds = max(0, _as_int(rule.get("seconds")))
        if not timestamp:
            timestamp = _timestamp_from_seconds(seconds)
    else:
        seconds = _seconds_from_timestamp(timestamp)
        if not timestamp:
            timestamp = _timestamp_from_seconds(seconds)
    return {
        "id": _text(rule.get("id") or rule.get("rule_id")).strip() or f"r{index + 1}",
        "text": _text(rule.get("text") or rule.get("description") or rule.get("title")),
        "category": _text(rule.get("category")),
        "timestamp": timestamp,
        "seconds": seconds,
        "source": _text(rule.get("source")),
        "confidence": rule.get("confidence") if isinstance(rule.get("confidence"), (str,int,float)) else None,
        "status": _normalize_status(rule.get("status")),
        "reason": _text(rule.get("reason")),
    }


class Store:
    """Thread-safe SQLite store for revivals, rules, runs, and rooms."""

    def __init__(self, db_path):
        self.db_path = str(db_path)
        if self.db_path != ":memory:":
            parent = os.path.dirname(os.path.abspath(self.db_path))
            os.makedirs(parent, exist_ok=True)
        self.lock = threading.RLock()
        self.conn = sqlite3.connect(self.db_path, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        with self.lock:
            self.conn.execute("PRAGMA busy_timeout = 5000")
            self.conn.executescript(_SCHEMA)
            cols = {r[1] for r in self.conn.execute("PRAGMA table_info(revivals)")}
            if "owner_id" not in cols:
                self.conn.execute("ALTER TABLE revivals ADD COLUMN owner_id TEXT")
            pcols = {r[1] for r in self.conn.execute("PRAGMA table_info(players)")}
            if "secret" not in pcols:
                self.conn.execute("ALTER TABLE players ADD COLUMN secret TEXT")
            self.conn.execute(
                "CREATE TABLE IF NOT EXISTS uploads ("
                " stored_name TEXT PRIMARY KEY, owner_id TEXT, kind TEXT, created_at TEXT)")
            # Indexes (only on columns that exist post-migration above).
            self.conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_revivals_owner_updated"
                " ON revivals(owner_id, updated_at)")
            self.conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_runs_revival_created"
                " ON runs(revival_id, created_at)")
            self.conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_players_room"
                " ON players(room_code)")
            self.conn.commit()
        # Query timing state (no query text / no sensitive data recorded).
        self._perf_queries = 0
        self._perf_max_ms = 0.0
        self._slow_queries: list[dict] = []
        self.last_query_ms = 0.0

    # -- perf ---------------------------------------------------------------

    SLOW_QUERY_MS = 50.0
    _SLOW_CAP = 50

    def _record_query(self, op: str, started: float) -> None:
        ms = (time.perf_counter() - started) * 1000.0
        self.last_query_ms = round(ms, 3)
        self._perf_queries += 1
        if ms > self._perf_max_ms:
            self._perf_max_ms = round(ms, 3)
        if ms >= self.SLOW_QUERY_MS:
            self._slow_queries.append({"op": op, "ms": round(ms, 3)})
            del self._slow_queries[:-self._SLOW_CAP]

    def store_perf(self) -> dict:
        """Perf summary: {queries, slow_queries, max_ms, last_query_ms}.
        slow_queries entries are only {op, ms}; no SQL or user data."""
        with self.lock:
            return {
                "queries": self._perf_queries,
                "slow_queries": list(self._slow_queries),
                "max_ms": self._perf_max_ms,
                "last_query_ms": self.last_query_ms,
            }

    @staticmethod
    def _page(limit, offset):
        """Clamp pagination: limit None -> unlimited (legacy behaviour),
        else 1..500; offset >= 0. Returns (sql_limit, sql_offset)."""
        try:
            off = max(0, int(offset or 0))
        except (TypeError, ValueError):
            off = 0
        if limit is None:
            return -1, off
        try:
            lim = int(limit)
        except (TypeError, ValueError):
            lim = -1
            return lim, off
        return max(1, min(500, lim)), off

    # -- internal helpers (call with lock held) ---------------------------

    def _insert_rules(self, revival_id: str, rules: list) -> list[dict]:
        normalized = []
        seen: set[str] = set()
        for index, raw in enumerate(rules or []):
            rule = _normalize_rule(raw, index)
            base_id = rule["id"]
            suffix = 2
            while rule["id"] in seen:
                rule["id"] = f"{base_id}-{suffix}"
                suffix += 1
            seen.add(rule["id"])
            normalized.append(rule)
        self.conn.executemany(
            "INSERT INTO rules (revival_id, rule_id, text, category, timestamp,"
            " seconds, source, confidence, status, reason)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [
                (
                    revival_id,
                    r["id"],
                    r["text"],
                    r["category"],
                    r["timestamp"],
                    r["seconds"],
                    r["source"],
                    r["confidence"],
                    r["status"],
                    r["reason"],
                )
                for r in normalized
            ],
        )
        return normalized

    def _rules_for(self, revival_id: str) -> list[dict]:
        rows = self.conn.execute(
            "SELECT * FROM rules WHERE revival_id = ?"
            " ORDER BY rowid ASC",
            (revival_id,),
        ).fetchall()
        return [
            {
                "id": row["rule_id"],
                "text": row["text"] or "",
                "category": row["category"] or "",
                "timestamp": row["timestamp"] or "00:00",
                "seconds": _as_int(row["seconds"]),
                "source": row["source"] or "",
                "confidence": (_as_float(row["confidence"])
                               if _as_float(row["confidence"]) is not None
                               else row["confidence"]),
                "status": row["status"] or "pending",
                "reason": row["reason"] or "",
            }
            for row in rows
        ]

    def _row_to_revival(self, row: sqlite3.Row) -> dict:
        rules = self._rules_for(row["id"])
        youtube_url = row["youtube_url"] or ""
        description = row["description"] or ""
        return {
            "id": row["id"],
            "title": row["title"] or "",
            "youtube_url": youtube_url,
            "video_id": row["video_id"] or "",
            "author": row["author"] or "",
            "thumbnail_url": row["thumbnail_url"] or "",
            "description": description,
            "transcript": row["transcript"] or "",
            "template": row["template"] or "collect",
            "genre": row["genre"] or "",
            "status": "saved",
            "is_demo": False,
            "fidelity": _as_float(row["fidelity"], 0.0),
            "rules": rules,
            "rules_passed": sum(1 for r in rules if r["status"] == "pass"),
            "rules_total": len(rules),
            "params": _safe_json(row["params_json"], {}),
            "spec": _safe_json(row["spec_json"], {}),
            "missing": [],
            "provenance_url": youtube_url,
            "blurb": description,
            "created_at": row["created_at"] or "",
            "updated_at": row["updated_at"] or "",
            "source": row["source"] or "",
            "owner_id": (row["owner_id"] if "owner_id" in row.keys() else "") or "",
        }

    def _get_row(self, revival_id: str) -> Optional[sqlite3.Row]:
        return self.conn.execute(
            "SELECT * FROM revivals WHERE id = ?", (revival_id,)
        ).fetchone()

    # -- revivals ----------------------------------------------------------

    def create_revival(self, data: dict) -> dict:
        data = data or {}
        revival_id = _text(data.get("id")).strip() or uuid.uuid4().hex[:12]
        spec = data.get("spec") if isinstance(data.get("spec"), dict) else {}
        params = data.get("params") if isinstance(data.get("params"), dict) else {}
        rules = data.get("rules")
        if not isinstance(rules, list):
            rules = spec.get("rules") if isinstance(spec.get("rules"), list) else []
        fidelity = _as_float(data.get("fidelity"))
        if fidelity is None:
            fidelity = _fidelity_from_rules(
                [_normalize_rule(r, i) for i, r in enumerate(rules)]
            )
        now = _now_iso()
        created_at = _text(data.get("created_at")).strip() or now
        updated_at = _text(data.get("updated_at")).strip() or created_at
        with self.lock:
            # Re-creating an existing id replaces it (and its rules) rather
            # than raising, so retried saves are idempotent.
            self.conn.execute("DELETE FROM rules WHERE revival_id = ?", (revival_id,))
            self.conn.execute(
                "INSERT OR REPLACE INTO revivals (id, title, youtube_url, video_id,"
                " author, thumbnail_url, description, transcript, template, genre,"
                " spec_json, params_json, fidelity, source, created_at, updated_at, owner_id)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    revival_id,
                    _text(data.get("title")),
                    _text(data.get("youtube_url")),
                    _text(data.get("video_id")),
                    _text(data.get("author")),
                    _text(data.get("thumbnail_url")),
                    _text(data.get("description") or data.get("blurb")),
                    _text(data.get("transcript")),
                    _text(data.get("template")).strip() or "collect",
                    _text(data.get("genre")),
                    json.dumps(spec),
                    json.dumps(params),
                    fidelity,
                    _text(data.get("source")),
                    created_at,
                    updated_at,
                    _text(data.get("owner_id")),
                ),
            )
            self._insert_rules(revival_id, rules)
            self.conn.commit()
            return self._row_to_revival(self._get_row(revival_id))

    def get_revival(self, revival_id) -> Optional[dict]:
        started = time.perf_counter()
        try:
            with self.lock:
                row = self._get_row(_text(revival_id))
                return self._row_to_revival(row) if row is not None else None
        finally:
            with self.lock:
                self._record_query("get_revival", started)

    def list_revivals(self, owner_id=None, limit=None, offset=0) -> list[dict]:
        """Account isolation: signed-in owner sees own plus unowned legacy
        revivals; anonymous sees unowned only, never another account's.
        limit=None (default) returns all, preserving legacy calls."""
        started = time.perf_counter()
        try:
            lim, off = self._page(limit, offset)
            with self.lock:
                if owner_id:
                    rows = self.conn.execute(
                        "SELECT * FROM revivals WHERE owner_id = ? OR owner_id IS NULL"
                        " OR owner_id = '' ORDER BY created_at DESC, rowid DESC"
                        " LIMIT ? OFFSET ?",
                        (owner_id, lim, off),
                    ).fetchall()
                else:
                    rows = self.conn.execute(
                        "SELECT * FROM revivals WHERE owner_id IS NULL OR owner_id = ''"
                        " ORDER BY created_at DESC, rowid DESC LIMIT ? OFFSET ?",
                        (lim, off),
                    ).fetchall()
                return [self._row_to_revival(row) for row in rows]
        finally:
            with self.lock:
                self._record_query("list_revivals", started)

    def count_revivals(self, owner_id=None) -> int:
        """Total matching list_revivals(owner_id) without pagination."""
        with self.lock:
            if owner_id:
                row = self.conn.execute(
                    "SELECT COUNT(*) FROM revivals WHERE owner_id = ?"
                    " OR owner_id IS NULL OR owner_id = ''", (owner_id,)).fetchone()
            else:
                row = self.conn.execute(
                    "SELECT COUNT(*) FROM revivals WHERE owner_id IS NULL"
                    " OR owner_id = ''").fetchone()
            return int(row[0]) if row else 0

    def register_upload(self, stored_name, owner_id, kind):
        with self.lock:
            self.conn.execute(
                "INSERT OR REPLACE INTO uploads (stored_name, owner_id, kind, created_at)"
                " VALUES (?, ?, ?, ?)",
                (str(stored_name), str(owner_id or ""), str(kind or ""), _now_iso()))
            self.conn.commit()

    def upload_owner(self, stored_name):
        with self.lock:
            row = self.conn.execute(
                "SELECT owner_id FROM uploads WHERE stored_name = ?",
                (str(stored_name),)).fetchone()
            return row[0] if row else None

    def count_revival_refs(self, needle):
        with self.lock:
            row = self.conn.execute(
                "SELECT COUNT(*) FROM revivals WHERE spec_json LIKE ?",
                (f"%{needle}%",)).fetchone()
            return int(row[0]) if row else 0

    def list_owned_revivals(self, owner_id, limit=None, offset=0) -> list[dict]:
        started = time.perf_counter()
        try:
            lim, off = self._page(limit, offset)
            with self.lock:
                rows = self.conn.execute(
                    "SELECT * FROM revivals WHERE owner_id = ?"
                    " ORDER BY created_at DESC, rowid DESC LIMIT ? OFFSET ?",
                    (owner_id, lim, off),
                ).fetchall()
                return [self._row_to_revival(row) for row in rows]
        finally:
            with self.lock:
                self._record_query("list_owned_revivals", started)

    def count_owned_revivals(self, owner_id) -> int:
        with self.lock:
            row = self.conn.execute(
                "SELECT COUNT(*) FROM revivals WHERE owner_id = ?",
                (owner_id,)).fetchone()
            return int(row[0]) if row else 0

    def delete_revival(self, revival_id) -> bool:
        revival_id = _text(revival_id)
        with self.lock:
            if self._get_row(revival_id) is None:
                return False
            self.conn.execute(
                "DELETE FROM players WHERE room_code IN"
                " (SELECT code FROM rooms WHERE revival_id = ?)",
                (revival_id,),
            )
            self.conn.execute("DELETE FROM rooms WHERE revival_id = ?", (revival_id,))
            self.conn.execute("DELETE FROM runs WHERE revival_id = ?", (revival_id,))
            self.conn.execute("DELETE FROM rules WHERE revival_id = ?", (revival_id,))
            self.conn.execute("DELETE FROM revivals WHERE id = ?", (revival_id,))
            self.conn.commit()
            return True

    def update_params(self, revival_id, params) -> Optional[dict]:
        revival_id = _text(revival_id)
        with self.lock:
            row = self._get_row(revival_id)
            if row is None:
                return None
            merged = _safe_json(row["params_json"], {})
            if isinstance(params, dict):
                merged.update(params)
            template = merged.get("template") or row["template"]
            self.conn.execute(
                "UPDATE revivals SET params_json = ?, template = ?, genre = ?,"
                " updated_at = ? WHERE id = ?",
                (json.dumps(merged), template, template, _now_iso(), revival_id),
            )
            self.conn.commit()
            return self._row_to_revival(self._get_row(revival_id))

    def update_rules(self, revival_id, rules) -> None:
        """Replace rule rows after verification; fidelity follows the rules."""
        revival_id = _text(revival_id)
        with self.lock:
            self.conn.execute("DELETE FROM rules WHERE revival_id = ?", (revival_id,))
            normalized = self._insert_rules(
                revival_id, rules if isinstance(rules, list) else []
            )
            self.conn.execute(
                "UPDATE revivals SET fidelity = ?, updated_at = ? WHERE id = ?",
                (_fidelity_from_rules(normalized), _now_iso(), revival_id),
            )
            self.conn.commit()

    # -- runs ---------------------------------------------------------------

    def add_run(self, revival_id, run: dict) -> dict:
        revival_id = _text(revival_id)
        run = run or {}
        seed = _as_int(run.get("seed"))
        fidelity = _as_float(run.get("fidelity"), 0.0)
        passed = _as_int(run.get("passed"))
        total = _as_int(run.get("total"))
        log = run.get("log")
        if log is None:
            log = []
        elif not isinstance(log, list):
            log = [log]
        now = _now_iso()
        with self.lock:
            previous = self.conn.execute(
                "SELECT fidelity, passed FROM runs WHERE revival_id = ?"
                " ORDER BY id DESC LIMIT 1",
                (revival_id,),
            ).fetchone()
            regression = bool(
                previous is not None
                and (
                    fidelity < _as_float(previous["fidelity"], 0.0)
                    or passed < _as_int(previous["passed"])
                )
            )
            cursor = self.conn.execute(
                "INSERT INTO runs (revival_id, seed, fidelity, passed, total,"
                " log_json, regression, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    revival_id,
                    seed,
                    fidelity,
                    passed,
                    total,
                    json.dumps(log),
                    1 if regression else 0,
                    now,
                ),
            )
            self.conn.execute(
                "UPDATE revivals SET fidelity = ?, updated_at = ? WHERE id = ?",
                (fidelity, now, revival_id),
            )
            self.conn.commit()
            return {
                "id": cursor.lastrowid,
                "revival_id": revival_id,
                "seed": seed,
                "fidelity": fidelity,
                "passed": passed,
                "total": total,
                "log": log,
                "regression": regression,
                "created_at": now,
            }

    def count_runs(self, revival_id) -> int:
        with self.lock:
            row = self.conn.execute(
                "SELECT COUNT(*) FROM runs WHERE revival_id = ?",
                (_text(revival_id),)).fetchone()
            return int(row[0]) if row else 0

    def list_runs(self, revival_id, limit=None, offset=0) -> list[dict]:
        started = time.perf_counter()
        try:
            return self._list_runs_timed(revival_id, limit, offset)
        finally:
            with self.lock:
                self._record_query("list_runs", started)

    def _list_runs_timed(self, revival_id, limit=None, offset=0) -> list[dict]:
        lim, off = self._page(limit, offset)
        with self.lock:
            rows = self.conn.execute(
                "SELECT * FROM runs WHERE revival_id = ? ORDER BY id DESC"
                " LIMIT ? OFFSET ?",
                (_text(revival_id), lim, off),
            ).fetchall()
            return [
                {
                    "id": row["id"],
                    "revival_id": row["revival_id"],
                    "seed": _as_int(row["seed"]),
                    "fidelity": _as_float(row["fidelity"], 0.0),
                    "passed": _as_int(row["passed"]),
                    "total": _as_int(row["total"]),
                    "log": _safe_json(row["log_json"], []),
                    "regression": bool(row["regression"]),
                    "created_at": row["created_at"] or "",
                }
                for row in rows
            ]

    def close(self) -> None:
        with self.lock:
            try:
                self.conn.close()
            except sqlite3.Error:
                pass
