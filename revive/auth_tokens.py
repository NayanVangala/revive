"""Single-use, hashed auth tokens (password reset / email verification).

Stdlib only. Like :mod:`revive.accounts`, every function works on a
caller-supplied ``sqlite3`` connection guarded by a caller-supplied lock
(an ``threading.RLock``, the same lock ``Accounts`` uses), so tokens share
the database and locking discipline of users and sessions.

Only the SHA-256 hex digest of a token is ever stored. The raw token is
returned exactly once, by :func:`create_token`; it is the caller's job to
deliver it (in dev, through the outbox mailer) and never to persist it.

Purposes are exactly ``"reset"`` and ``"verify"``. A token validates only
for its own purpose, only before ``expires_at``, and only once.
"""

from __future__ import annotations

import hashlib
import secrets
from datetime import datetime, timedelta, timezone
from typing import Optional

PURPOSE_RESET = "reset"
PURPOSE_VERIFY = "verify"
PURPOSES = (PURPOSE_RESET, PURPOSE_VERIFY)

DEFAULT_TTL_MINUTES = {PURPOSE_RESET: 60, PURPOSE_VERIFY: 24 * 60}

_SCHEMA = """
CREATE TABLE IF NOT EXISTS auth_tokens (
    token_hash TEXT PRIMARY KEY,
    user_id TEXT NOT NULL,
    purpose TEXT NOT NULL,
    created_at TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    used_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_auth_tokens_user ON auth_tokens (user_id);
"""


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(moment: datetime) -> str:
    return moment.isoformat(timespec="seconds")


def _parse_iso(value) -> Optional[datetime]:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def token_hash(raw_token) -> Optional[str]:
    """SHA-256 hex digest of a raw token, or ``None`` for junk input."""
    if not isinstance(raw_token, str) or not raw_token:
        return None
    return hashlib.sha256(raw_token.encode("utf-8")).hexdigest()


def ensure_schema(conn, lock) -> None:
    """Create the ``auth_tokens`` table if it does not exist yet."""
    with lock:
        conn.executescript(_SCHEMA)
        conn.commit()


def _ensure_locked(conn) -> None:
    conn.executescript(_SCHEMA)


def create_token(conn, lock, user_id, purpose, ttl_minutes=None, now=None) -> str:
    """Create a token for ``user_id``/``purpose``; return the raw token once.

    Only its SHA-256 digest is stored. Creating a token invalidates every
    other still-unused token for the same user and purpose.

    ``ttl_minutes`` defaults to 60 for ``"reset"`` and 24h for ``"verify"``.
    ``now`` (an aware ``datetime``) is injectable for tests.
    Raises ``ValueError`` for an unknown purpose, a missing user id, or a
    non-positive TTL.
    """
    if purpose not in PURPOSES:
        raise ValueError(f"unknown token purpose: {purpose!r}")
    if not user_id:
        raise ValueError("user_id is required")
    if ttl_minutes is None:
        ttl_minutes = DEFAULT_TTL_MINUTES[purpose]
    ttl_minutes = int(ttl_minutes)
    if ttl_minutes <= 0:
        raise ValueError("ttl_minutes must be positive")
    moment = now or _now()
    raw = secrets.token_urlsafe(32)
    with lock:
        _ensure_locked(conn)
        conn.execute(
            "DELETE FROM auth_tokens"
            " WHERE user_id = ? AND purpose = ? AND used_at IS NULL",
            (user_id, purpose),
        )
        conn.execute(
            "INSERT INTO auth_tokens"
            " (token_hash, user_id, purpose, created_at, expires_at, used_at)"
            " VALUES (?, ?, ?, ?, ?, NULL)",
            (
                token_hash(raw),
                user_id,
                purpose,
                _iso(moment),
                _iso(moment + timedelta(minutes=ttl_minutes)),
            ),
        )
        conn.commit()
    return raw


def consume_token(conn, lock, raw_token, purpose, now=None) -> Optional[str]:
    """Validate and consume a token; return its ``user_id`` or ``None``.

    ``None`` covers every failure uniformly: unknown token, wrong purpose,
    already used, expired, or junk input. On success the token is marked
    used in the same locked step, so it can never validate twice.
    """
    if purpose not in PURPOSES:
        return None
    digest = token_hash(raw_token)
    if digest is None:
        return None
    moment = now or _now()
    with lock:
        _ensure_locked(conn)
        row = conn.execute(
            "SELECT user_id, purpose, expires_at, used_at FROM auth_tokens"
            " WHERE token_hash = ?",
            (digest,),
        ).fetchone()
        if row is None or row[1] != purpose or row[3] is not None:
            return None
        expires_at = _parse_iso(row[2])
        if expires_at is None or expires_at <= moment:
            return None
        cursor = conn.execute(
            "UPDATE auth_tokens SET used_at = ?"
            " WHERE token_hash = ? AND used_at IS NULL",
            (_iso(moment), digest),
        )
        conn.commit()
        return row[0] if cursor.rowcount == 1 else None


def invalidate_tokens(conn, lock, user_id, purpose=None) -> int:
    """Delete every still-unused token for a user; return how many.

    ``purpose`` optionally scopes the invalidation to one purpose; with
    ``None`` both purposes are invalidated (the password-change case).
    Used tokens are kept as history and are not counted.
    """
    if not user_id:
        return 0
    with lock:
        _ensure_locked(conn)
        if purpose is None:
            cursor = conn.execute(
                "DELETE FROM auth_tokens WHERE user_id = ? AND used_at IS NULL",
                (user_id,),
            )
        else:
            cursor = conn.execute(
                "DELETE FROM auth_tokens WHERE user_id = ? AND purpose = ?"
                " AND used_at IS NULL",
                (user_id, purpose),
            )
        conn.commit()
        return cursor.rowcount if cursor.rowcount and cursor.rowcount > 0 else 0
