"""Accounts, guest users, and sessions for Revive.

Stdlib only. Works on a caller-supplied ``sqlite3`` connection guarded by a
caller-supplied lock (typically ``Store.conn`` / ``Store.lock``), so accounts
share the same database and locking discipline as revivals. Every database
operation runs under that lock; expensive password hashing/verification runs
outside it.

Public user dicts always have exactly this shape and never carry secrets::

    {"id": str, "email": str | None, "display_name": str, "is_guest": bool}

Validators are consistent: each returns ``(ok, error)`` where ``ok`` is a
bool and ``error`` is ``None`` when ok, else a human-readable message.

Sessions: the client holds a ``secrets.token_urlsafe(32)`` token; only its
SHA-256 hex digest is stored. Sessions expire after 30 days.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import re
import secrets
import sqlite3
import threading
import time
import uuid
from datetime import datetime, timedelta, timezone
from typing import Optional
from urllib.parse import quote, unquote

try:  # phase 3: single-use reset/verify tokens (revive/auth_tokens.py)
    from revive import auth_tokens as _auth_tokens
except ImportError:  # pragma: no cover - direct-module import fallback
    import auth_tokens as _auth_tokens

SESSION_COOKIE_NAME = "revive_session"
SESSION_MAX_AGE = 2592000  # 30 days, in seconds
SESSION_TTL = timedelta(days=30)

_DEFAULT_ITERATIONS = 210000
_MAX_VERIFY_ITERATIONS = 2_000_000  # refuse absurd work factors in junk input
_SALT_BYTES = 16
_DERIVED_KEY_BYTES = 32

_EMAIL_RE = re.compile(
    r"^[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]+"
    r"@[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?"
    r"(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)+$"
)

_SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    id TEXT PRIMARY KEY,
    email TEXT UNIQUE,
    display_name TEXT,
    password_hash TEXT,
    is_guest INTEGER,
    created_at TEXT
);
CREATE TABLE IF NOT EXISTS sessions (
    token_hash TEXT PRIMARY KEY,
    user_id TEXT,
    created_at TEXT,
    expires_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_sessions_user_id ON sessions (user_id);
"""

_USER_COLUMNS = "id, email, display_name, is_guest"


# ---------------------------------------------------------------------------
# Password hashing
# ---------------------------------------------------------------------------

def hash_password(password, iterations=_DEFAULT_ITERATIONS) -> str:
    """Hash ``password`` as ``pbkdf2_sha256$iterations$salt_b64$hash_b64``.

    A fresh random 16-byte salt is used per call, so equal passwords hash
    differently.
    """
    if not isinstance(password, str):
        raise TypeError("password must be a string")
    iterations = int(iterations)
    if iterations < 1:
        raise ValueError("iterations must be positive")
    salt = secrets.token_bytes(_SALT_BYTES)
    derived = hashlib.pbkdf2_hmac(
        "sha256", password.encode("utf-8"), salt, iterations,
        dklen=_DERIVED_KEY_BYTES,
    )
    return "pbkdf2_sha256${}${}${}".format(
        iterations,
        base64.b64encode(salt).decode("ascii"),
        base64.b64encode(derived).decode("ascii"),
    )


def verify_password(password, encoded) -> bool:
    """Constant-time check of ``password`` against an encoded hash.

    Never raises: any malformed input (wrong type, bad format, bad base64,
    absurd iteration count) simply returns ``False``.
    """
    try:
        if not isinstance(password, str) or not isinstance(encoded, str):
            return False
        parts = encoded.split("$")
        if len(parts) != 4 or parts[0] != "pbkdf2_sha256":
            return False
        iterations = int(parts[1])
        if not 1 <= iterations <= _MAX_VERIFY_ITERATIONS:
            return False
        salt = base64.b64decode(parts[2], validate=True)
        expected = base64.b64decode(parts[3], validate=True)
        if not salt or not expected:
            return False
        derived = hashlib.pbkdf2_hmac(
            "sha256", password.encode("utf-8"), salt, iterations,
            dklen=len(expected),
        )
        return hmac.compare_digest(derived, expected)
    except Exception:
        return False


_dummy_hash: Optional[str] = None


def _get_dummy_hash() -> str:
    """A real hash of a random password, for timing-equalized login misses."""
    global _dummy_hash
    if _dummy_hash is None:
        _dummy_hash = hash_password(secrets.token_urlsafe(32))
    return _dummy_hash


# ---------------------------------------------------------------------------
# Validation. All return (ok, error); error is None when ok.
# ---------------------------------------------------------------------------

def normalize_email(email) -> str:
    """Canonical form used for storage/lookup: stripped and lowercased."""
    return email.strip().lower() if isinstance(email, str) else ""


def validate_email(email):
    """Return ``(ok, error)`` for an email address."""
    if not isinstance(email, str) or not email.strip():
        return False, "Email is required."
    candidate = email.strip()
    if len(candidate) > 254:
        return False, "Email is too long."
    local, _, _domain = candidate.partition("@")
    if len(local) > 64 or not _EMAIL_RE.match(candidate):
        return False, "Enter a valid email address."
    return True, None


def validate_password(password):
    """Return ``(ok, error)``; passwords must be 8-200 characters."""
    if not isinstance(password, str) or not password:
        return False, "Password is required."
    if len(password) < 8:
        return False, "Password must be at least 8 characters."
    if len(password) > 200:
        return False, "Password must be at most 200 characters."
    return True, None


def validate_display_name(display_name):
    """Return ``(ok, error)``; names must be 1-50 visible characters."""
    if not isinstance(display_name, str) or not display_name.strip():
        return False, "Display name is required."
    cleaned = display_name.strip()
    if len(cleaned) > 50:
        return False, "Display name must be at most 50 characters."
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in cleaned):
        return False, "Display name contains invalid characters."
    return True, None


def _clean_display_name(display_name, fallback="Guest") -> str:
    """Best-effort display name for guests: cleaned, truncated, never empty."""
    if isinstance(display_name, str):
        cleaned = " ".join(display_name.split())
        cleaned = "".join(
            ch for ch in cleaned if ord(ch) >= 32 and ord(ch) != 127
        ).strip()
        if cleaned:
            return cleaned[:50]
    return fallback


# ---------------------------------------------------------------------------
# Cookies
# ---------------------------------------------------------------------------

def make_session_cookie(token, secure=False, max_age=SESSION_MAX_AGE) -> str:
    """Build the ``Set-Cookie`` value for a session token."""
    parts = [
        f"{SESSION_COOKIE_NAME}={quote(str(token), safe='')}",
        "Path=/",
        f"Max-Age={int(max_age)}",
        "HttpOnly",
        "SameSite=Lax",
    ]
    if secure:
        parts.append("Secure")
    return "; ".join(parts)


def clear_session_cookie(secure=False) -> str:
    """Build a ``Set-Cookie`` value that immediately clears the session."""
    return make_session_cookie("", secure=secure, max_age=0)


def parse_cookies(header) -> dict:
    """Parse a ``Cookie`` request header into a ``{name: value}`` dict."""
    cookies = {}
    if not header or not isinstance(header, str):
        return cookies
    for chunk in header.split(";"):
        name, sep, value = chunk.partition("=")
        name = name.strip()
        if not sep or not name:
            continue
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] == '"':
            value = value[1:-1]
        cookies[name] = unquote(value)
    return cookies


# ---------------------------------------------------------------------------
# Revival ownership claim
# ---------------------------------------------------------------------------

def claim_revivals(conn, lock, from_owner_id, to_owner_id,
                   include_unowned=False) -> int:
    """Reassign revivals from one owner to another; return rows updated.

    Returns 0 when the ``revivals`` table or its ``owner_id`` column does not
    exist yet. Unowned rows (``owner_id`` NULL or empty) are only claimed
    when ``include_unowned`` is true; the coordinator decides when that is
    appropriate (the guest-claim flow), it is never the default.
    """
    if not to_owner_id:
        return 0
    with lock:
        columns = {
            row[1] for row in conn.execute("PRAGMA table_info(revivals)")
        }
        if "owner_id" not in columns:
            return 0
        conditions = []
        params = []
        if from_owner_id and from_owner_id != to_owner_id:
            conditions.append("owner_id = ?")
            params.append(from_owner_id)
        if include_unowned:
            conditions.append("(owner_id IS NULL OR owner_id = '')")
        if not conditions:
            return 0
        cursor = conn.execute(
            "UPDATE revivals SET owner_id = ? WHERE " + " OR ".join(conditions),
            [to_owner_id] + params,
        )
        conn.commit()
        return cursor.rowcount if cursor.rowcount and cursor.rowcount > 0 else 0


# ---------------------------------------------------------------------------
# Accounts
# ---------------------------------------------------------------------------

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


def _token_hash(token) -> Optional[str]:
    if not isinstance(token, str) or not token:
        return None
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _public_user(row) -> dict:
    """Public dict from an (id, email, display_name, is_guest) row."""
    return {
        "id": row[0],
        "email": row[1],
        "display_name": row[2] or "",
        "is_guest": bool(row[3]),
    }


class AuthRateLimiter:
    """In-memory failed-attempt limiter, keyed by any string (email, IP...).

    ``max_attempts`` failures inside a sliding ``window_seconds`` window
    lock the key out for ``lockout_seconds`` (default: the window length).
    ``record_success`` clears the key. ``clock`` is an injectable callable
    returning float seconds (default ``time.monotonic``) so tests can move
    time without sleeping. Thread-safe; state is per-process only.
    """

    def __init__(self, max_attempts=5, window_seconds=900,
                 lockout_seconds=None, clock=None):
        self.max_attempts = max(1, int(max_attempts))
        self.window_seconds = max(1, int(window_seconds))
        self.lockout_seconds = (
            self.window_seconds if lockout_seconds is None
            else max(1, int(lockout_seconds))
        )
        self._clock = clock or time.monotonic
        self._lock = threading.Lock()
        self._failures = {}      # key -> [failure timestamps]
        self._locked_until = {}  # key -> clock time the lockout ends

    def _prune_locked(self, key, now):
        failures = [
            t for t in self._failures.get(key, [])
            if now - t < self.window_seconds
        ]
        if failures:
            self._failures[key] = failures
        else:
            self._failures.pop(key, None)
        return failures

    def record_failure(self, key) -> bool:
        """Record one failed attempt; return True if the key is now limited."""
        if not key:
            return False
        now = self._clock()
        with self._lock:
            failures = self._prune_locked(key, now)
            failures.append(now)
            self._failures[key] = failures
            if len(failures) >= self.max_attempts:
                self._locked_until[key] = now + self.lockout_seconds
            return self._remaining_locked(key, now) > 0

    def _remaining_locked(self, key, now) -> int:
        """Lockout seconds left; caller must hold ``self._lock``."""
        until = self._locked_until.get(key)
        if until is None:
            return 0
        remaining = until - now
        if remaining <= 0:
            self._locked_until.pop(key, None)
            return 0
        return int(remaining + 0.999)  # ceil: never report 0 while locked

    def record_success(self, key) -> None:
        """Clear all failure/lockout state for ``key``."""
        if not key:
            return
        with self._lock:
            self._failures.pop(key, None)
            self._locked_until.pop(key, None)

    def is_limited(self, key) -> bool:
        """True while ``key`` is inside an active lockout."""
        return self.lockout_remaining(key) > 0

    def lockout_remaining(self, key) -> int:
        """Whole seconds of lockout left for ``key`` (0 when not limited)."""
        if not key:
            return 0
        now = self._clock()
        with self._lock:
            return self._remaining_locked(key, now)


class Accounts:
    """Guest/account users and sessions over a shared SQLite connection."""

    def __init__(self, conn, lock):
        self.conn = conn
        self.lock = lock
        with self.lock:
            self.conn.executescript(_SCHEMA)
            # Phase 3 migration: email_verified on users (existing DBs get
            # the column with default 0; new DBs get it the same way, the
            # base schema above stays untouched for older snapshots).
            user_columns = {
                row[1] for row in self.conn.execute("PRAGMA table_info(users)")
            }
            if "email_verified" not in user_columns:
                self.conn.execute(
                    "ALTER TABLE users ADD COLUMN email_verified"
                    " INTEGER NOT NULL DEFAULT 0"
                )
            self.conn.commit()
        _auth_tokens.ensure_schema(self.conn, self.lock)

    # -- internal helpers (call with lock held) ---------------------------

    def _fetch_user_locked(self, user_id):
        if not user_id:
            return None
        return self.conn.execute(
            f"SELECT {_USER_COLUMNS} FROM users WHERE id = ?", (user_id,)
        ).fetchone()

    def _create_session_locked(self, user_id) -> Optional[str]:
        """Insert a session row; return the raw token (never stored)."""
        if self._fetch_user_locked(user_id) is None:
            return None
        token = secrets.token_urlsafe(32)
        now = _now()
        self.conn.execute(
            "INSERT INTO sessions (token_hash, user_id, created_at, expires_at)"
            " VALUES (?, ?, ?, ?)",
            (_token_hash(token), user_id, _iso(now), _iso(now + SESSION_TTL)),
        )
        self.conn.commit()
        return token

    # -- guests ------------------------------------------------------------

    def create_guest(self, display_name="Guest") -> dict:
        """Create a guest user plus session: ``{"user": ..., "token": ...}``."""
        user_id = uuid.uuid4().hex
        name = _clean_display_name(display_name)
        with self.lock:
            self.conn.execute(
                "INSERT INTO users"
                " (id, email, display_name, password_hash, is_guest, created_at)"
                " VALUES (?, NULL, ?, NULL, 1, ?)",
                (user_id, name, _iso(_now())),
            )
            self.conn.commit()
            token = self._create_session_locked(user_id)
            user = _public_user(self._fetch_user_locked(user_id))
        return {"user": user, "token": token}

    # -- signup / login ------------------------------------------------------

    def signup(self, email, password, display_name, guest_user_id=None) -> dict:
        """Create an account, or upgrade a guest in place.

        Returns ``{"user": ..., "token": ...}`` or ``{"error": message}``.
        When ``guest_user_id`` names an existing guest, that same user id is
        upgraded to a full account (so anything it owns stays owned); any
        other value (missing, unknown, already an account) creates a new
        user. All existing sessions for the upgraded guest are revoked
        before the new account token is issued, so a pre-upgrade guest
        token cannot become a full account token. Duplicate-email errors
        are generic and do not reveal whether the email is registered.
        ``display_name=None`` falls back to the email's local part.
        """
        ok, error = validate_email(email)
        if not ok:
            return {"error": error}
        ok, error = validate_password(password)
        if not ok:
            return {"error": error}
        normalized = normalize_email(email)
        if display_name is None:
            display_name = normalized.split("@", 1)[0]
        ok, error = validate_display_name(display_name)
        if not ok:
            return {"error": error}
        name = " ".join(display_name.split())

        password_hash = hash_password(password)  # outside the lock
        with self.lock:
            duplicate = self.conn.execute(
                "SELECT id FROM users WHERE lower(email) = ?", (normalized,)
            ).fetchone()
            if duplicate is not None:
                return {"error": "Could not create an account with that email."}

            guest_row = self._fetch_user_locked(guest_user_id)
            try:
                if guest_row is not None and guest_row[3]:
                    user_id = guest_row[0]
                    self.conn.execute(
                        "UPDATE users SET email = ?, display_name = ?,"
                        " password_hash = ?, is_guest = 0 WHERE id = ?",
                        (normalized, name, password_hash, user_id),
                    )
                    # Revoke every pre-upgrade session before issuing the
                    # new token below; otherwise a guest token would
                    # silently become a full account token.
                    self.conn.execute(
                        "DELETE FROM sessions WHERE user_id = ?", (user_id,)
                    )
                else:
                    user_id = uuid.uuid4().hex
                    self.conn.execute(
                        "INSERT INTO users (id, email, display_name,"
                        " password_hash, is_guest, created_at)"
                        " VALUES (?, ?, ?, ?, 0, ?)",
                        (user_id, normalized, name, password_hash, _iso(_now())),
                    )
                self.conn.commit()
            except sqlite3.IntegrityError:
                self.conn.rollback()
                return {"error": "Could not create an account with that email."}

            token = self._create_session_locked(user_id)
            user = _public_user(self._fetch_user_locked(user_id))
        return {"user": user, "token": token}

    def login(self, email, password) -> dict:
        """Return ``{"user": ..., "token": ...}`` or a generic ``{"error"}``.

        The error never reveals whether the email exists.
        """
        generic = {"error": "Invalid email or password."}
        if not isinstance(password, str) or not password:
            return generic
        normalized = normalize_email(email)
        with self.lock:
            row = self.conn.execute(
                f"SELECT {_USER_COLUMNS}, password_hash FROM users"
                " WHERE lower(email) = ?",
                (normalized,),
            ).fetchone()
        stored_hash = row[4] if row is not None else None
        # Verify against a dummy hash on a miss so timing does not leak
        # whether the account exists.
        if not verify_password(password, stored_hash or _get_dummy_hash()):
            return generic
        if row is None or not stored_hash or row[3]:
            return generic
        with self.lock:
            token = self._create_session_locked(row[0])
            if token is None:  # deleted between verify and session insert
                return generic
            user = _public_user(self._fetch_user_locked(row[0]))
        return {"user": user, "token": token}

    # -- sessions ------------------------------------------------------------

    def logout(self, token) -> bool:
        """Delete the session for ``token``; True if one existed."""
        digest = _token_hash(token)
        if digest is None:
            return False
        with self.lock:
            cursor = self.conn.execute(
                "DELETE FROM sessions WHERE token_hash = ?", (digest,)
            )
            self.conn.commit()
            return cursor.rowcount > 0

    def user_for_token(self, token) -> Optional[dict]:
        """Public user for a live session token, else ``None``.

        Expired (or unparseable-expiry) sessions are deleted on sight.
        """
        digest = _token_hash(token)
        if digest is None:
            return None
        with self.lock:
            row = self.conn.execute(
                "SELECT user_id, expires_at FROM sessions WHERE token_hash = ?",
                (digest,),
            ).fetchone()
            if row is None:
                return None
            expires_at = _parse_iso(row[1])
            if expires_at is None or expires_at <= _now():
                self.conn.execute(
                    "DELETE FROM sessions WHERE token_hash = ?", (digest,)
                )
                self.conn.commit()
                return None
            user_row = self._fetch_user_locked(row[0])
            return _public_user(user_row) if user_row is not None else None

    # -- phase 3: password reset / email verification ----------------------

    def _user_by_email_locked(self, normalized_email):
        if not normalized_email:
            return None
        return self.conn.execute(
            f"SELECT {_USER_COLUMNS} FROM users WHERE lower(email) = ?",
            (normalized_email,),
        ).fetchone()

    @staticmethod
    def _send_quietly(mailer, to, subject, body) -> None:
        """Best-effort send: delivery problems never change the API result
        (a raised error would leak that the account exists)."""
        if mailer is None:
            return
        try:
            mailer.send_mail(to, subject, body)
        except Exception:
            pass

    def request_password_reset(self, email, mailer=None) -> dict:
        """Start a password reset; always returns exactly ``{"ok": True}``.

        The result is identical for unknown emails, guests, and junk input,
        so it never leaks whether an account exists. Only when a real
        (non-guest) account matches does it create a reset token (60 min,
        invalidating earlier ones) and hand ``mailer`` a message whose body
        contains the raw token; with the dev outbox mailer that writes one
        outbox file, in dev only.
        """
        normalized = normalize_email(email)
        user_id = None
        with self.lock:
            row = self._user_by_email_locked(normalized)
            if row is not None and not row[3] and row[1]:
                user_id = row[0]
        if user_id is not None:
            raw = _auth_tokens.create_token(
                self.conn, self.lock, user_id, _auth_tokens.PURPOSE_RESET
            )
            self._send_quietly(
                mailer, normalized, "Reset your Revive password",
                "Use this token to reset your Revive password"
                f" (expires in 60 minutes):\n\n{raw}\n",
            )
        return {"ok": True}

    def reset_password(self, raw_token, new_password) -> dict:
        """Finish a reset: ``{"ok": True}`` or ``{"error": message}``.

        The password policy is validated before the token is consumed, so a
        rejected password does not burn the token. On success the token is
        consumed (single-use), every session for the user is revoked, and
        all other outstanding auth tokens are invalidated. Token failures
        share one generic error.
        """
        ok, error = validate_password(new_password)
        if not ok:
            return {"error": error}
        user_id = _auth_tokens.consume_token(
            self.conn, self.lock, raw_token, _auth_tokens.PURPOSE_RESET
        )
        if user_id is None:
            return {"error": "Invalid or expired reset token."}
        password_hash = hash_password(new_password)  # outside the lock
        with self.lock:
            cursor = self.conn.execute(
                "UPDATE users SET password_hash = ? WHERE id = ?",
                (password_hash, user_id),
            )
            if cursor.rowcount != 1:
                self.conn.rollback()
                return {"error": "Invalid or expired reset token."}
            self.conn.execute(
                "DELETE FROM sessions WHERE user_id = ?", (user_id,)
            )
            self.conn.commit()
        _auth_tokens.invalidate_tokens(self.conn, self.lock, user_id)
        return {"ok": True}

    def create_verify_token(self, user_id, mailer=None) -> Optional[str]:
        """Create an email-verification token; return the raw token once.

        Returns ``None`` for unknown users, guests, and users without an
        email. When ``mailer`` is given, a message containing the raw token
        is sent to the user's email (dev outbox writes a file, dev only).
        The token defaults to a 24h TTL and invalidates earlier verify
        tokens for the user.
        """
        with self.lock:
            row = self._fetch_user_locked(user_id)
        if row is None or row[3] or not row[1]:
            return None
        raw = _auth_tokens.create_token(
            self.conn, self.lock, user_id, _auth_tokens.PURPOSE_VERIFY
        )
        self._send_quietly(
            mailer, row[1], "Verify your Revive email",
            "Use this token to verify your Revive email"
            f" (expires in 24 hours):\n\n{raw}\n",
        )
        return raw

    def verify_email(self, raw_token) -> bool:
        """Consume a verify token and mark the email verified; True on success."""
        user_id = _auth_tokens.consume_token(
            self.conn, self.lock, raw_token, _auth_tokens.PURPOSE_VERIFY
        )
        if user_id is None:
            return False
        with self.lock:
            cursor = self.conn.execute(
                "UPDATE users SET email_verified = 1 WHERE id = ?", (user_id,)
            )
            self.conn.commit()
            return cursor.rowcount == 1

    def is_email_verified(self, user_id) -> bool:
        """True when the user's ``email_verified`` flag is set."""
        if not user_id:
            return False
        with self.lock:
            row = self.conn.execute(
                "SELECT email_verified FROM users WHERE id = ?", (user_id,)
            ).fetchone()
            return bool(row and row[0])

    # -- phase 3: session listing / revocation ------------------------------
    #
    # A session's safe public reference is ``session_ref``: the first 12
    # hex chars of its stored token hash. It is enough to revoke by (scoped
    # to the owning user) without ever exposing a raw token or a full hash.

    def _resolve_session_hash_locked(self, user_id, token_or_hash):
        """Map a raw session token (or a full stored hash) to its hash."""
        if not isinstance(token_or_hash, str) or not token_or_hash:
            return None
        candidate = _token_hash(token_or_hash)
        if candidate is not None:
            row = self.conn.execute(
                "SELECT token_hash FROM sessions"
                " WHERE token_hash = ? AND user_id = ?",
                (candidate, user_id),
            ).fetchone()
            if row is not None:
                return row[0]
        row = self.conn.execute(
            "SELECT token_hash FROM sessions WHERE token_hash = ? AND user_id = ?",
            (token_or_hash, user_id),
        ).fetchone()
        return row[0] if row is not None else None

    def list_sessions(self, user_id, current_token=None) -> list:
        """List a user's live sessions without any token material.

        Each entry: ``{"session_ref", "created_at", "expires_at",
        "current"}`` where ``session_ref`` is the first 12 chars of the
        stored token hash. ``current_token`` may be the raw current session
        token or its full stored hash; the matching entry (if any) is the
        only one flagged ``current``. Expired sessions are omitted (and
        deleted on sight, like ``user_for_token``). Oldest first.
        """
        if not user_id:
            return []
        with self.lock:
            current_hash = self._resolve_session_hash_locked(
                user_id, current_token
            )
            rows = self.conn.execute(
                "SELECT token_hash, created_at, expires_at FROM sessions"
                " WHERE user_id = ? ORDER BY created_at ASC, rowid ASC",
                (user_id,),
            ).fetchall()
            sessions = []
            expired = []
            for token_hash, created_at, expires_at in rows:
                expires = _parse_iso(expires_at)
                if expires is None or expires <= _now():
                    expired.append(token_hash)
                    continue
                sessions.append({
                    "session_ref": token_hash[:12],
                    "created_at": created_at,
                    "expires_at": expires_at,
                    "current": token_hash == current_hash,
                })
            for token_hash in expired:
                self.conn.execute(
                    "DELETE FROM sessions WHERE token_hash = ?", (token_hash,)
                )
            if expired:
                self.conn.commit()
            return sessions

    def revoke_session(self, user_id, session_ref) -> bool:
        """Revoke one of the user's sessions by its ``session_ref``.

        ``session_ref`` is the 12-char prefix from :meth:`list_sessions`
        (a longer prefix, or the full hash, also works). It only ever
        matches sessions owned by ``user_id``. Returns True exactly when
        one session was deleted; an ambiguous prefix deletes nothing.
        """
        if not user_id or not isinstance(session_ref, str) \
                or len(session_ref) < 8:
            return False
        with self.lock:
            matches = [
                row[0] for row in self.conn.execute(
                    "SELECT token_hash FROM sessions WHERE user_id = ?",
                    (user_id,),
                ).fetchall()
                if row[0].startswith(session_ref)
            ]
            if len(matches) != 1:
                return False
            cursor = self.conn.execute(
                "DELETE FROM sessions WHERE token_hash = ?", (matches[0],)
            )
            self.conn.commit()
            return cursor.rowcount == 1

    def revoke_other_sessions(self, user_id, current_token) -> int:
        """Revoke every session except the current one; return the count.

        ``current_token`` is the raw current session token (its full stored
        hash is also accepted). If it does not resolve to a live session of
        this user, nothing is revoked and 0 is returned.
        """
        if not user_id:
            return 0
        with self.lock:
            current_hash = self._resolve_session_hash_locked(
                user_id, current_token
            )
            if current_hash is None:
                return 0
            cursor = self.conn.execute(
                "DELETE FROM sessions WHERE user_id = ? AND token_hash != ?",
                (user_id, current_hash),
            )
            self.conn.commit()
            return cursor.rowcount if cursor.rowcount and cursor.rowcount > 0 else 0

    # -- account management ----------------------------------------------------

    def get_user(self, user_id) -> Optional[dict]:
        """Public user dict by id, or ``None``."""
        with self.lock:
            row = self._fetch_user_locked(user_id)
            return _public_user(row) if row is not None else None

    def delete_account(self, user_id) -> bool:
        """Delete the user's sessions and user row; True if a user existed.

        Revivals owned by the user are the coordinator's responsibility.
        """
        if not user_id:
            return False
        with self.lock:
            if self._fetch_user_locked(user_id) is None:
                return False
            self.conn.execute(
                "DELETE FROM sessions WHERE user_id = ?", (user_id,)
            )
            self.conn.execute("DELETE FROM users WHERE id = ?", (user_id,))
            self.conn.commit()
            return True
