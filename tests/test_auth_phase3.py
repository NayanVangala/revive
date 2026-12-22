import hashlib
import json
import os
import re
import sqlite3
import tempfile
import threading
import unittest
from datetime import datetime, timedelta, timezone

from revive import auth_tokens
from revive.accounts import Accounts, AuthRateLimiter
from revive.mailer import (
    DevOutboxMailer,
    NotConfigured,
    ResendMailer,
    StubSmtpMailer,
    mailer_from_env,
)

_TOKEN_RE = re.compile(r"[A-Za-z0-9_-]{20,}")


def _token_from_body(body):
    matches = _TOKEN_RE.findall(body)
    assert matches, body
    return matches[-1]


class FakeClock:
    def __init__(self, start=1000.0):
        self.now = start

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


class Phase3TestCase(unittest.TestCase):
    def setUp(self):
        self.conn = sqlite3.connect(":memory:", check_same_thread=False)
        self.lock = threading.RLock()
        self.accounts = Accounts(self.conn, self.lock)
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.outbox_dir = os.path.join(self.tmp.name, "outbox")
        self.mailer = DevOutboxMailer(self.outbox_dir, dev_mode=True)

    def tearDown(self):
        self.conn.close()

    def signup(self, email="ada@example.com", password="old-password-1"):
        result = self.accounts.signup(email, password, "Ada")
        assert "token" in result, result
        return result

    def outbox_files(self):
        if not os.path.isdir(self.outbox_dir):
            return []
        return sorted(
            os.path.join(self.outbox_dir, name)
            for name in os.listdir(self.outbox_dir)
        )

    def outbox_messages(self):
        messages = []
        for path in self.outbox_files():
            with open(path, encoding="utf-8") as handle:
                messages.append(json.load(handle))
        return messages


class MigrationTests(Phase3TestCase):
    def test_email_verified_column_added_to_old_db(self):
        conn = sqlite3.connect(":memory:", check_same_thread=False)
        lock = threading.RLock()
        conn.executescript(
            "CREATE TABLE users (id TEXT PRIMARY KEY, email TEXT UNIQUE,"
            " display_name TEXT, password_hash TEXT, is_guest INTEGER,"
            " created_at TEXT);"
            "INSERT INTO users VALUES ('u1', 'a@example.com', 'A', 'h', 0, 't');"
        )
        conn.commit()
        accounts = Accounts(conn, lock)
        columns = {row[1] for row in conn.execute("PRAGMA table_info(users)")}
        self.assertIn("email_verified", columns)
        self.assertFalse(accounts.is_email_verified("u1"))  # defaults to 0
        conn.close()

    def test_new_user_starts_unverified(self):
        result = self.signup()
        self.assertFalse(self.accounts.is_email_verified(result["user"]["id"]))


class AuthTokenTests(Phase3TestCase):
    def test_raw_token_never_stored(self):
        user_id = self.signup()["user"]["id"]
        raw = auth_tokens.create_token(
            self.conn, self.lock, user_id, "reset", ttl_minutes=30
        )
        rows = self.conn.execute(
            "SELECT token_hash, user_id, purpose FROM auth_tokens"
        ).fetchall()
        self.assertEqual(len(rows), 1)
        self.assertNotIn(raw, repr(rows))
        self.assertEqual(
            rows[0][0], hashlib.sha256(raw.encode()).hexdigest()
        )
        self.assertEqual(rows[0][1:], (user_id, "reset"))

    def test_consume_single_use_and_purpose(self):
        user_id = self.signup()["user"]["id"]
        raw = auth_tokens.create_token(self.conn, self.lock, user_id, "verify")
        # Wrong purpose does not consume it.
        self.assertIsNone(
            auth_tokens.consume_token(self.conn, self.lock, raw, "reset")
        )
        self.assertEqual(
            auth_tokens.consume_token(self.conn, self.lock, raw, "verify"),
            user_id,
        )
        # Single use.
        self.assertIsNone(
            auth_tokens.consume_token(self.conn, self.lock, raw, "verify")
        )
        for junk in (None, "", "not-a-token", 42):
            self.assertIsNone(
                auth_tokens.consume_token(self.conn, self.lock, junk, "verify")
            )

    def test_expiry_with_injected_now(self):
        user_id = self.signup()["user"]["id"]
        start = datetime(2026, 1, 1, tzinfo=timezone.utc)
        raw = auth_tokens.create_token(
            self.conn, self.lock, user_id, "reset", ttl_minutes=60, now=start
        )
        self.assertIsNone(
            auth_tokens.consume_token(
                self.conn, self.lock, raw, "reset",
                now=start + timedelta(minutes=61),
            )
        )
        # Still good just inside the window (expiry check above did not
        # consume it).
        self.assertEqual(
            auth_tokens.consume_token(
                self.conn, self.lock, raw, "reset",
                now=start + timedelta(minutes=59),
            ),
            user_id,
        )

    def test_new_token_invalidates_previous(self):
        user_id = self.signup()["user"]["id"]
        first = auth_tokens.create_token(self.conn, self.lock, user_id, "reset")
        second = auth_tokens.create_token(self.conn, self.lock, user_id, "reset")
        self.assertIsNone(
            auth_tokens.consume_token(self.conn, self.lock, first, "reset")
        )
        self.assertEqual(
            auth_tokens.consume_token(self.conn, self.lock, second, "reset"),
            user_id,
        )

    def test_invalidate_tokens_count_and_scope(self):
        user_id = self.signup()["user"]["id"]
        auth_tokens.create_token(self.conn, self.lock, user_id, "reset")
        auth_tokens.create_token(self.conn, self.lock, user_id, "verify")
        self.assertEqual(
            auth_tokens.invalidate_tokens(
                self.conn, self.lock, user_id, purpose="reset"
            ),
            1,
        )
        self.assertEqual(
            auth_tokens.invalidate_tokens(self.conn, self.lock, user_id), 1
        )
        self.assertEqual(
            auth_tokens.invalidate_tokens(self.conn, self.lock, user_id), 0
        )

    def test_bad_purpose_rejected(self):
        user_id = self.signup()["user"]["id"]
        with self.assertRaises(ValueError):
            auth_tokens.create_token(self.conn, self.lock, user_id, "login")


class PasswordResetTests(Phase3TestCase):
    def test_full_reset_flow_via_dev_outbox(self):
        result = self.signup()
        user = result["user"]
        login = self.accounts.login("ada@example.com", "old-password-1")
        self.assertIn("token", login)

        response = self.accounts.request_password_reset(
            "ADA@example.com", self.mailer
        )
        self.assertEqual(response, {"ok": True})
        messages = self.outbox_messages()
        self.assertEqual(len(messages), 1)
        self.assertEqual(messages[0]["to"], "ada@example.com")
        raw = _token_from_body(messages[0]["body"])

        # Only the hash is in the DB.
        stored = self.conn.execute(
            "SELECT token_hash FROM auth_tokens WHERE purpose = 'reset'"
        ).fetchall()
        self.assertEqual(
            stored, [(hashlib.sha256(raw.encode()).hexdigest(),)]
        )

        # A bad new password is rejected without burning the token.
        self.assertIn(
            "error", self.accounts.reset_password(raw, "short")
        )
        self.assertEqual(
            self.accounts.reset_password(raw, "new-password-2"), {"ok": True}
        )
        # Single use.
        self.assertIn(
            "error", self.accounts.reset_password(raw, "third-password-3")
        )
        # All sessions revoked; old password dead, new password works.
        self.assertIsNone(self.accounts.user_for_token(result["token"]))
        self.assertIsNone(self.accounts.user_for_token(login["token"]))
        self.assertIn(
            "error", self.accounts.login("ada@example.com", "old-password-1")
        )
        relogin = self.accounts.login("ada@example.com", "new-password-2")
        self.assertEqual(relogin["user"]["id"], user["id"])

    def test_reset_with_wrong_purpose_token_fails(self):
        user_id = self.signup()["user"]["id"]
        verify_raw = self.accounts.create_verify_token(user_id)
        self.assertIn(
            "error", self.accounts.reset_password(verify_raw, "new-password-2")
        )
        # And the verify token is still usable for its own purpose.
        self.assertTrue(self.accounts.verify_email(verify_raw))

    def test_reset_with_expired_token_fails(self):
        user_id = self.signup()["user"]["id"]
        raw = auth_tokens.create_token(
            self.conn, self.lock, user_id, "reset", ttl_minutes=60
        )
        past = (datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat(
            timespec="seconds"
        )
        with self.lock:
            self.conn.execute(
                "UPDATE auth_tokens SET expires_at = ?", (past,)
            )
            self.conn.commit()
        self.assertIn(
            "error", self.accounts.reset_password(raw, "new-password-2")
        )
        self.assertIn(
            "token", self.accounts.login("ada@example.com", "old-password-1")
        )

    def test_unknown_email_not_leaked_and_no_outbox_file(self):
        self.signup()
        for email in ("nobody@example.com", "not-an-email", None, ""):
            response = self.accounts.request_password_reset(email, self.mailer)
            self.assertEqual(response, {"ok": True}, repr(email))
        self.assertEqual(self.outbox_files(), [])
        # Same shape as the real-account response.
        real = self.accounts.request_password_reset(
            "ada@example.com", self.mailer
        )
        self.assertEqual(real, {"ok": True})
        self.assertEqual(len(self.outbox_files()), 1)

    def test_second_request_invalidates_first_token(self):
        self.signup()
        self.accounts.request_password_reset("ada@example.com", self.mailer)
        self.accounts.request_password_reset("ada@example.com", self.mailer)
        bodies = [m["body"] for m in self.outbox_messages()]
        self.assertEqual(len(bodies), 2)
        tokens = {_token_from_body(b) for b in bodies}
        self.assertEqual(len(tokens), 2)
        results = [
            self.accounts.reset_password(t, "new-password-2") for t in tokens
        ]
        oks = [r for r in results if r == {"ok": True}]
        self.assertEqual(len(oks), 1)  # exactly one of them still worked


class VerifyEmailTests(Phase3TestCase):
    def test_verify_flow(self):
        user_id = self.signup()["user"]["id"]
        raw = self.accounts.create_verify_token(user_id, self.mailer)
        self.assertTrue(raw)
        messages = self.outbox_messages()
        self.assertEqual(len(messages), 1)
        self.assertEqual(_token_from_body(messages[0]["body"]), raw)
        self.assertFalse(self.accounts.is_email_verified(user_id))
        self.assertTrue(self.accounts.verify_email(raw))
        self.assertTrue(self.accounts.is_email_verified(user_id))
        self.assertFalse(self.accounts.verify_email(raw))  # single use
        self.assertFalse(self.accounts.verify_email("junk-token"))
        self.assertFalse(self.accounts.verify_email(None))

    def test_verify_token_not_created_for_guest_or_unknown(self):
        guest = self.accounts.create_guest()
        self.assertIsNone(
            self.accounts.create_verify_token(guest["user"]["id"], self.mailer)
        )
        self.assertIsNone(self.accounts.create_verify_token("nope", self.mailer))
        self.assertEqual(self.outbox_files(), [])


class RateLimiterTests(unittest.TestCase):
    def test_lockout_lifecycle_with_fake_clock(self):
        clock = FakeClock()
        limiter = AuthRateLimiter(
            max_attempts=3, window_seconds=60, lockout_seconds=30, clock=clock
        )
        key = "ada@example.com"
        self.assertFalse(limiter.is_limited(key))
        self.assertEqual(limiter.lockout_remaining(key), 0)
        self.assertFalse(limiter.record_failure(key))
        self.assertFalse(limiter.record_failure(key))
        self.assertTrue(limiter.record_failure(key))  # 3rd failure locks
        self.assertTrue(limiter.is_limited(key))
        remaining = limiter.lockout_remaining(key)
        self.assertGreater(remaining, 0)
        self.assertLessEqual(remaining, 30)
        clock.advance(29)
        self.assertTrue(limiter.is_limited(key))
        clock.advance(2)  # past the 30s lockout
        self.assertFalse(limiter.is_limited(key))
        self.assertEqual(limiter.lockout_remaining(key), 0)

    def test_record_success_clears_and_keys_are_independent(self):
        clock = FakeClock()
        limiter = AuthRateLimiter(max_attempts=2, window_seconds=60, clock=clock)
        limiter.record_failure("a@example.com")
        self.assertTrue(limiter.record_failure("a@example.com"))
        self.assertTrue(limiter.is_limited("a@example.com"))
        self.assertFalse(limiter.is_limited("b@example.com"))
        limiter.record_success("a@example.com")
        self.assertFalse(limiter.is_limited("a@example.com"))
        self.assertFalse(limiter.record_failure("a@example.com"))

    def test_old_failures_fall_out_of_window(self):
        clock = FakeClock()
        limiter = AuthRateLimiter(max_attempts=2, window_seconds=60, clock=clock)
        limiter.record_failure("k")
        clock.advance(61)
        # First failure expired from the window, so this one does not lock.
        self.assertFalse(limiter.record_failure("k"))


class SessionManagementTests(Phase3TestCase):
    def _three_sessions(self):
        result = self.signup()
        user_id = result["user"]["id"]
        tokens = [result["token"]]
        for _ in range(2):
            tokens.append(
                self.accounts.login("ada@example.com", "old-password-1")["token"]
            )
        return user_id, tokens

    def test_list_sessions_shape_and_current_flag(self):
        user_id, tokens = self._three_sessions()
        sessions = self.accounts.list_sessions(user_id, tokens[1])
        self.assertEqual(len(sessions), 3)
        currents = [s for s in sessions if s["current"]]
        self.assertEqual(len(currents), 1)
        for entry in sessions:
            self.assertEqual(
                set(entry),
                {"session_ref", "created_at", "expires_at", "current"},
            )
            self.assertEqual(len(entry["session_ref"]), 12)
        # No raw token and no full hash anywhere in the listing.
        text = repr(sessions)
        for token in tokens:
            self.assertNotIn(token, text)
            self.assertNotIn(hashlib.sha256(token.encode()).hexdigest(), text)
        # The current flag also resolves from the full stored hash.
        full_hash = hashlib.sha256(tokens[0].encode()).hexdigest()
        by_hash = self.accounts.list_sessions(user_id, full_hash)
        self.assertEqual(sum(1 for s in by_hash if s["current"]), 1)
        # Unknown user / no current token.
        self.assertEqual(self.accounts.list_sessions("nope"), [])
        none_current = self.accounts.list_sessions(user_id)
        self.assertFalse(any(s["current"] for s in none_current))

    def test_revoke_session_by_ref_scoped_to_user(self):
        user_id, tokens = self._three_sessions()
        other = self.accounts.create_guest()
        sessions = self.accounts.list_sessions(user_id, tokens[0])
        target = next(s for s in sessions if not s["current"])
        # Another user cannot revoke it with the same ref.
        self.assertFalse(
            self.accounts.revoke_session(other["user"]["id"], target["session_ref"])
        )
        self.assertTrue(self.accounts.revoke_session(user_id, target["session_ref"]))
        self.assertFalse(
            self.accounts.revoke_session(user_id, target["session_ref"])
        )
        remaining = self.accounts.list_sessions(user_id)
        self.assertEqual(len(remaining), 2)
        self.assertIsNotNone(self.accounts.user_for_token(tokens[0]))
        # Junk refs revoke nothing.
        self.assertFalse(self.accounts.revoke_session(user_id, "x"))
        self.assertFalse(self.accounts.revoke_session(user_id, None))
        self.assertFalse(self.accounts.revoke_session(user_id, "zzzzzzzzzzzz"))

    def test_revoke_other_sessions(self):
        user_id, tokens = self._three_sessions()
        self.assertEqual(self.accounts.revoke_other_sessions(user_id, tokens[1]), 2)
        self.assertIsNotNone(self.accounts.user_for_token(tokens[1]))
        self.assertIsNone(self.accounts.user_for_token(tokens[0]))
        self.assertIsNone(self.accounts.user_for_token(tokens[2]))
        self.assertEqual(self.accounts.revoke_other_sessions(user_id, tokens[1]), 0)
        # An unknown current token revokes nothing (safe default).
        result = self.signup("bob@example.com", "old-password-1")
        bob_login = self.accounts.login("bob@example.com", "old-password-1")
        self.assertEqual(
            self.accounts.revoke_other_sessions(
                result["user"]["id"], "not-a-real-token"
            ),
            0,
        )
        self.assertIsNotNone(self.accounts.user_for_token(result["token"]))
        self.assertIsNotNone(self.accounts.user_for_token(bob_login["token"]))


class MailerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.outbox_dir = os.path.join(self.tmp.name, "outbox")

    def test_dev_outbox_writes_json_file(self):
        mailer = DevOutboxMailer(self.outbox_dir, dev_mode=True)
        path = mailer.send_mail("ada@example.com", "Hi", "body text")
        self.assertTrue(os.path.isfile(path))
        with open(path, encoding="utf-8") as handle:
            payload = json.load(handle)
        self.assertEqual(payload["to"], "ada@example.com")
        self.assertEqual(payload["subject"], "Hi")
        self.assertEqual(payload["body"], "body text")
        self.assertTrue(payload["created_at"])

    def test_dev_outbox_disabled_without_dev_mode_or_env(self):
        mailer = DevOutboxMailer(self.outbox_dir, env={})
        with self.assertRaises(NotConfigured):
            mailer.send_mail("a@example.com", "s", "b")
        env_mailer = DevOutboxMailer(
            self.outbox_dir, env={"REVIVE_DEV_OUTBOX": "1"}
        )
        env_mailer.send_mail("a@example.com", "s", "b")  # env alone enables

    def test_factory(self):
        with self.assertRaises(NotConfigured):
            mailer_from_env(self.outbox_dir, env={})
        dev = mailer_from_env(self.outbox_dir, env={"REVIVE_DEV_OUTBOX": "1"})
        self.assertIsInstance(dev, DevOutboxMailer)
        resend = mailer_from_env(env={"RESEND_API_KEY": "test-key"})
        self.assertIsInstance(resend, ResendMailer)
        smtp = mailer_from_env(env={"SMTP_HOST": "smtp.example.com"})
        self.assertIsInstance(smtp, StubSmtpMailer)

    def test_provider_mailers_not_configured(self):
        for mailer in (ResendMailer(env={}), StubSmtpMailer(env={})):
            self.assertFalse(mailer.configured)
            with self.assertRaises(NotConfigured):
                mailer.send_mail("a@example.com", "s", "b")

    def test_provider_send_is_mockable_without_network(self):
        class FakeResend(ResendMailer):
            def _deliver(self, to, subject, body):
                return {"to": to, "subject": subject, "body": body}

        mailer = FakeResend(env={"RESEND_API_KEY": "test-key"})
        self.assertTrue(mailer.configured)
        self.assertEqual(
            mailer.send_mail("a@example.com", "s", "b"),
            {"to": "a@example.com", "subject": "s", "body": "b"},
        )

        class FakeSmtp(StubSmtpMailer):
            def _deliver(self, to, subject, body):
                return "sent"

        smtp = FakeSmtp(env={"SMTP_HOST": "smtp.example.com"})
        self.assertEqual(smtp.send_mail("a@example.com", "s", "b"), "sent")


if __name__ == "__main__":
    unittest.main()
