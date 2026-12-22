import base64
import hashlib
import sqlite3
import threading
import unittest
from datetime import datetime, timedelta, timezone

from revive.accounts import (
    Accounts,
    claim_revivals,
    clear_session_cookie,
    hash_password,
    make_session_cookie,
    parse_cookies,
    validate_display_name,
    validate_email,
    validate_password,
    verify_password,
)


def _assert_no_secrets(test, payload):
    """No password/hash material anywhere in a returned structure."""
    text = repr(payload)
    test.assertNotIn("password", text)
    test.assertNotIn("pbkdf2", text)


class HashingTests(unittest.TestCase):
    def test_encoded_format_and_verify(self):
        encoded = hash_password("correct horse", iterations=1000)
        parts = encoded.split("$")
        self.assertEqual(len(parts), 4)
        self.assertEqual(parts[0], "pbkdf2_sha256")
        self.assertEqual(parts[1], "1000")
        self.assertEqual(len(base64.b64decode(parts[2])), 16)
        self.assertEqual(len(base64.b64decode(parts[3])), 32)
        self.assertTrue(verify_password("correct horse", encoded))

    def test_default_iterations(self):
        encoded = hash_password("correct horse")
        self.assertEqual(encoded.split("$")[1], "210000")
        self.assertTrue(verify_password("correct horse", encoded))

    def test_random_salt(self):
        a = hash_password("same password", iterations=1000)
        b = hash_password("same password", iterations=1000)
        self.assertNotEqual(a, b)
        self.assertTrue(verify_password("same password", a))
        self.assertTrue(verify_password("same password", b))

    def test_wrong_password(self):
        encoded = hash_password("correct horse", iterations=1000)
        self.assertFalse(verify_password("wrong horse", encoded))
        self.assertFalse(verify_password("", encoded))

    def test_junk_never_raises(self):
        encoded = hash_password("correct horse", iterations=1000)
        for junk in (
            None, "", "junk", "pbkdf2_sha256", "pbkdf2_sha256$1000$only",
            "bcrypt$1000$AAAA$AAAA", "pbkdf2_sha256$abc$AAAA$AAAA",
            "pbkdf2_sha256$0$AAAA$AAAA", "pbkdf2_sha256$-5$AAAA$AAAA",
            "pbkdf2_sha256$999999999$AAAA$AAAA",
            "pbkdf2_sha256$1000$!!!not-b64!!!$AAAA",
            "pbkdf2_sha256$1000$AAAA$",
            12345, b"bytes", ["list"], {"dict": 1},
        ):
            self.assertFalse(verify_password("correct horse", junk), repr(junk))
        for junk_password in (None, 12345, b"bytes"):
            self.assertFalse(verify_password(junk_password, encoded))


class ValidatorTests(unittest.TestCase):
    def test_email(self):
        self.assertEqual(validate_email("ada@example.com"), (True, None))
        self.assertEqual(validate_email("  Ada@Example.COM "), (True, None))
        for bad in ("", "  ", None, 42, "no-at-sign", "a@b", "a b@c.com",
                    "@example.com", "ada@", "ada@example", "a@@b.com",
                    "x" * 65 + "@example.com"):
            ok, error = validate_email(bad)
            self.assertFalse(ok, repr(bad))
            self.assertTrue(error)

    def test_password(self):
        self.assertEqual(validate_password("12345678"), (True, None))
        self.assertEqual(validate_password("x" * 200), (True, None))
        for bad in ("", None, 12345678, "short", "1234567", "x" * 201):
            ok, error = validate_password(bad)
            self.assertFalse(ok, repr(bad))
            self.assertTrue(error)

    def test_display_name(self):
        self.assertEqual(validate_display_name("Ada"), (True, None))
        self.assertEqual(validate_display_name("x" * 50), (True, None))
        for bad in ("", "   ", None, 42, "x" * 51, "bad\x01name"):
            ok, error = validate_display_name(bad)
            self.assertFalse(ok, repr(bad))
            self.assertTrue(error)


class AccountsTestCase(unittest.TestCase):
    def setUp(self):
        self.conn = sqlite3.connect(":memory:", check_same_thread=False)
        self.lock = threading.RLock()
        self.accounts = Accounts(self.conn, self.lock)

    def tearDown(self):
        self.conn.close()


class GuestTests(AccountsTestCase):
    def test_create_guest(self):
        result = self.accounts.create_guest()
        user, token = result["user"], result["token"]
        self.assertTrue(user["id"])
        self.assertIsNone(user["email"])
        self.assertEqual(user["display_name"], "Guest")
        self.assertIs(user["is_guest"], True)
        self.assertTrue(token)
        _assert_no_secrets(self, result)
        self.assertEqual(self.accounts.user_for_token(token), user)
        self.assertEqual(self.accounts.get_user(user["id"]), user)

    def test_guest_display_name_cleaned(self):
        result = self.accounts.create_guest("  Ada   Lovelace  ")
        self.assertEqual(result["user"]["display_name"], "Ada Lovelace")
        blank = self.accounts.create_guest("   ")
        self.assertEqual(blank["user"]["display_name"], "Guest")
        long = self.accounts.create_guest("x" * 80)
        self.assertEqual(len(long["user"]["display_name"]), 50)

    def test_guests_are_distinct_and_coexist(self):
        a = self.accounts.create_guest()
        b = self.accounts.create_guest()
        self.assertNotEqual(a["user"]["id"], b["user"]["id"])
        self.assertNotEqual(a["token"], b["token"])

    def test_raw_token_never_stored(self):
        result = self.accounts.create_guest()
        rows = self.conn.execute(
            "SELECT token_hash, user_id FROM sessions"
        ).fetchall()
        self.assertEqual(len(rows), 1)
        self.assertNotEqual(rows[0][0], result["token"])
        self.assertEqual(
            rows[0][0],
            hashlib.sha256(result["token"].encode()).hexdigest(),
        )
        self.assertEqual(rows[0][1], result["user"]["id"])


class SignupLoginTests(AccountsTestCase):
    def test_signup_then_login_logout(self):
        result = self.accounts.signup("Ada@Example.com", "hunter2-hunter2", "Ada")
        user, token = result["user"], result["token"]
        self.assertEqual(user["email"], "ada@example.com")  # normalized
        self.assertEqual(user["display_name"], "Ada")
        self.assertIs(user["is_guest"], False)
        _assert_no_secrets(self, result)
        self.assertEqual(self.accounts.user_for_token(token), user)

        login = self.accounts.login("ADA@example.COM", "hunter2-hunter2")
        self.assertEqual(login["user"], user)
        self.assertNotEqual(login["token"], token)
        _assert_no_secrets(self, login)

        self.assertTrue(self.accounts.logout(login["token"]))
        self.assertIsNone(self.accounts.user_for_token(login["token"]))
        self.assertFalse(self.accounts.logout(login["token"]))  # already gone
        # The other session is untouched.
        self.assertEqual(self.accounts.user_for_token(token), user)

    def test_signup_validation_errors(self):
        for args in (
            ("not-an-email", "long-enough", "Ada"),
            ("ada@example.com", "short", "Ada"),
            ("ada@example.com", "long-enough", ""),
            ("ada@example.com", "long-enough", "x" * 51),
            (None, "long-enough", "Ada"),
            ("ada@example.com", None, "Ada"),
        ):
            result = self.accounts.signup(*args)
            self.assertIn("error", result, args)
            self.assertNotIn("token", result)
        self.assertEqual(
            self.conn.execute("SELECT COUNT(*) FROM users").fetchone()[0], 0
        )

    def test_signup_display_name_defaults_to_email_local_part(self):
        result = self.accounts.signup("ada@example.com", "long-enough", None)
        self.assertEqual(result["user"]["display_name"], "ada")

    def test_duplicate_email_rejected_case_insensitively(self):
        self.accounts.signup("ada@example.com", "long-enough", "Ada")
        dupe = self.accounts.signup("ADA@Example.com", "other-password", "Ada 2")
        self.assertIn("error", dupe)
        self.assertNotIn("token", dupe)
        # Original account still logs in with its own password only.
        self.assertIn("token", self.accounts.login("ada@example.com", "long-enough"))
        self.assertIn("error", self.accounts.login("ada@example.com", "other-password"))

    def test_duplicate_email_error_is_generic(self):
        # Regression: signup must not enumerate registered emails.
        self.accounts.signup("ada@example.com", "long-enough", "Ada")
        dupe = self.accounts.signup("ADA@example.com", "other-password", "Ada 2")
        self.assertEqual(
            dupe, {"error": "Could not create an account with that email."}
        )
        self.assertNotIn("already exists", dupe["error"])
        self.assertNotIn("registered", dupe["error"])
        # Same generic error on the guest-upgrade path.
        guest = self.accounts.create_guest()
        dupe_upgrade = self.accounts.signup(
            "ada@example.com", "long-enough", "Ada",
            guest_user_id=guest["user"]["id"],
        )
        self.assertEqual(dupe_upgrade, dupe)

    def test_login_errors_are_generic(self):
        self.accounts.signup("ada@example.com", "long-enough", "Ada")
        wrong_password = self.accounts.login("ada@example.com", "wrong-password")
        unknown_email = self.accounts.login("nobody@example.com", "long-enough")
        junk = self.accounts.login(None, None)
        self.assertEqual(wrong_password, unknown_email)
        self.assertEqual(wrong_password, junk)
        self.assertIn("error", wrong_password)

    def test_guest_cannot_login(self):
        guest = self.accounts.create_guest()
        self.assertIn("error", self.accounts.login(None, "whatever-123"))
        self.assertIsNotNone(self.accounts.user_for_token(guest["token"]))


class GuestUpgradeTests(AccountsTestCase):
    def test_upgrade_keeps_user_id(self):
        guest = self.accounts.create_guest("Ada")
        guest_id = guest["user"]["id"]
        result = self.accounts.signup(
            "ada@example.com", "long-enough", "Ada L.", guest_user_id=guest_id
        )
        self.assertEqual(result["user"]["id"], guest_id)
        self.assertIs(result["user"]["is_guest"], False)
        self.assertEqual(result["user"]["email"], "ada@example.com")
        self.assertEqual(result["user"]["display_name"], "Ada L.")
        _assert_no_secrets(self, result)
        # New token works, the old guest session is revoked by the upgrade,
        # and password login lands on the same id.
        self.assertEqual(self.accounts.user_for_token(result["token"])["id"], guest_id)
        self.assertIsNone(self.accounts.user_for_token(guest["token"]))
        login = self.accounts.login("ada@example.com", "long-enough")
        self.assertEqual(login["user"]["id"], guest_id)
        # Exactly one user row: upgraded in place, not duplicated.
        self.assertEqual(
            self.conn.execute("SELECT COUNT(*) FROM users").fetchone()[0], 1
        )

    def test_old_guest_tokens_invalid_after_upgrade(self):
        # Regression: a pre-upgrade guest token must not become a full
        # account token; every existing session is revoked on upgrade.
        guest = self.accounts.create_guest("Ada")
        guest_id = guest["user"]["id"]
        other = self.accounts.create_guest("Other")
        # A second live session for the same guest.
        second_token = "second-guest-session-token"
        future = (datetime.now(timezone.utc) + timedelta(days=1)).isoformat(
            timespec="seconds"
        )
        with self.lock:
            self.conn.execute(
                "INSERT INTO sessions (token_hash, user_id, created_at,"
                " expires_at) VALUES (?, ?, ?, ?)",
                (
                    hashlib.sha256(second_token.encode()).hexdigest(),
                    guest_id, future, future,
                ),
            )
            self.conn.commit()
        self.assertIsNotNone(self.accounts.user_for_token(guest["token"]))
        self.assertIsNotNone(self.accounts.user_for_token(second_token))

        result = self.accounts.signup(
            "ada@example.com", "long-enough", "Ada",
            guest_user_id=guest_id,
        )
        self.assertIn("token", result)
        self.assertNotEqual(result["token"], guest["token"])
        self.assertIsNone(self.accounts.user_for_token(guest["token"]))
        self.assertIsNone(self.accounts.user_for_token(second_token))
        self.assertFalse(self.accounts.logout(guest["token"]))
        # The newly issued token works, and other users are untouched.
        self.assertEqual(
            self.accounts.user_for_token(result["token"])["id"], guest_id
        )
        self.assertIsNotNone(self.accounts.user_for_token(other["token"]))

    def test_upgrade_with_duplicate_email_leaves_guest_intact(self):
        self.accounts.signup("ada@example.com", "long-enough", "Ada")
        guest = self.accounts.create_guest()
        result = self.accounts.signup(
            "ada@example.com", "long-enough", "Ada",
            guest_user_id=guest["user"]["id"],
        )
        self.assertIn("error", result)
        still_guest = self.accounts.get_user(guest["user"]["id"])
        self.assertIs(still_guest["is_guest"], True)
        self.assertIsNone(still_guest["email"])
        # A failed upgrade must not revoke the guest's session.
        self.assertEqual(
            self.accounts.user_for_token(guest["token"])["id"],
            guest["user"]["id"],
        )

    def test_unknown_or_account_guest_id_creates_new_user(self):
        existing = self.accounts.signup("ada@example.com", "long-enough", "Ada")
        for guest_user_id in ("no-such-id", existing["user"]["id"], None):
            result = self.accounts.signup(
                f"user-{guest_user_id}@example.com", "long-enough", "New",
                guest_user_id=guest_user_id,
            )
            self.assertIn("token", result)
            self.assertNotEqual(result["user"]["id"], existing["user"]["id"])
            self.assertIs(result["user"]["is_guest"], False)
        # The existing account was not overwritten.
        self.assertEqual(
            self.accounts.get_user(existing["user"]["id"])["email"],
            "ada@example.com",
        )


class SessionTests(AccountsTestCase):
    def test_unknown_and_junk_tokens(self):
        for token in (None, "", "not-a-token", 12345):
            self.assertIsNone(self.accounts.user_for_token(token))
            self.assertFalse(self.accounts.logout(token))

    def test_session_expiry(self):
        result = self.accounts.signup("ada@example.com", "long-enough", "Ada")
        token = result["token"]
        self.assertIsNotNone(self.accounts.user_for_token(token))

        # Tamper: move expiry into the past.
        past = (datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat(
            timespec="seconds"
        )
        with self.lock:
            self.conn.execute("UPDATE sessions SET expires_at = ?", (past,))
            self.conn.commit()
        self.assertIsNone(self.accounts.user_for_token(token))
        # Expired session row is cleaned up on sight.
        self.assertEqual(
            self.conn.execute("SELECT COUNT(*) FROM sessions").fetchone()[0], 0
        )

    def test_session_lifetime_is_thirty_days(self):
        self.accounts.create_guest()
        created_at, expires_at = self.conn.execute(
            "SELECT created_at, expires_at FROM sessions"
        ).fetchone()
        delta = datetime.fromisoformat(expires_at) - datetime.fromisoformat(created_at)
        self.assertEqual(delta, timedelta(days=30))


class DeleteAccountTests(AccountsTestCase):
    def test_delete_account_removes_user_and_sessions(self):
        result = self.accounts.signup("ada@example.com", "long-enough", "Ada")
        other = self.accounts.create_guest()
        user_id = result["user"]["id"]
        login = self.accounts.login("ada@example.com", "long-enough")

        self.assertTrue(self.accounts.delete_account(user_id))
        self.assertIsNone(self.accounts.get_user(user_id))
        self.assertIsNone(self.accounts.user_for_token(result["token"]))
        self.assertIsNone(self.accounts.user_for_token(login["token"]))
        self.assertIn("error", self.accounts.login("ada@example.com", "long-enough"))
        self.assertFalse(self.accounts.delete_account(user_id))
        # Other users untouched; the freed email can sign up again.
        self.assertIsNotNone(self.accounts.user_for_token(other["token"]))
        again = self.accounts.signup("ada@example.com", "long-enough", "Ada")
        self.assertIn("token", again)
        self.assertNotEqual(again["user"]["id"], user_id)

    def test_delete_unknown(self):
        self.assertFalse(self.accounts.delete_account("nope"))
        self.assertFalse(self.accounts.delete_account(None))
        self.assertIsNone(self.accounts.get_user("nope"))
        self.assertIsNone(self.accounts.get_user(None))


class CookieTests(unittest.TestCase):
    def test_make_session_cookie_flags(self):
        cookie = make_session_cookie("tok123")
        self.assertTrue(cookie.startswith("revive_session=tok123;"))
        self.assertIn("Path=/", cookie)
        self.assertIn("Max-Age=2592000", cookie)
        self.assertIn("HttpOnly", cookie)
        self.assertIn("SameSite=Lax", cookie)
        self.assertNotIn("Secure", cookie)

    def test_make_session_cookie_secure_and_max_age(self):
        cookie = make_session_cookie("tok123", secure=True, max_age=60)
        self.assertIn("Max-Age=60", cookie)
        self.assertTrue(cookie.endswith("; Secure"))

    def test_clear_session_cookie(self):
        cookie = clear_session_cookie()
        self.assertTrue(cookie.startswith("revive_session=;"))
        self.assertIn("Max-Age=0", cookie)
        self.assertIn("Path=/", cookie)
        self.assertIn("HttpOnly", cookie)
        self.assertIn("SameSite=Lax", cookie)

    def test_parse_cookies(self):
        self.assertEqual(
            parse_cookies("revive_session=abc; theme=dark; empty="),
            {"revive_session": "abc", "theme": "dark", "empty": ""},
        )
        self.assertEqual(parse_cookies("a=1;b=2"), {"a": "1", "b": "2"})
        self.assertEqual(parse_cookies('a="quoted value"'), {"a": "quoted value"})
        self.assertEqual(parse_cookies("no-equals; a=1"), {"a": "1"})
        self.assertEqual(parse_cookies("a=b=c"), {"a": "b=c"})
        for junk in (None, "", "   ", "; ;", 42):
            self.assertEqual(parse_cookies(junk), {})

    def test_cookie_round_trip(self):
        token = "abc-DEF_123"
        header = make_session_cookie(token).split(";")[0] + "; other=x"
        self.assertEqual(parse_cookies(header)["revive_session"], token)


class ClaimRevivalsTests(AccountsTestCase):
    def _make_revivals(self, with_owner=True):
        owner_col = ", owner_id TEXT" if with_owner else ""
        self.conn.execute(
            f"CREATE TABLE revivals (id TEXT PRIMARY KEY, title TEXT{owner_col})"
        )
        self.conn.commit()

    def _owners(self):
        return dict(
            self.conn.execute("SELECT id, owner_id FROM revivals").fetchall()
        )

    def test_claim_from_guest_only_by_default(self):
        self._make_revivals()
        self.conn.executemany(
            "INSERT INTO revivals (id, title, owner_id) VALUES (?, ?, ?)",
            [
                ("r1", "Guest's", "guest-1"),
                ("r2", "Also guest's", "guest-1"),
                ("r3", "Someone else's", "user-9"),
                ("r4", "Unowned null", None),
                ("r5", "Unowned empty", ""),
            ],
        )
        self.conn.commit()
        claimed = claim_revivals(self.conn, self.lock, "guest-1", "user-1")
        self.assertEqual(claimed, 2)
        self.assertEqual(
            self._owners(),
            {"r1": "user-1", "r2": "user-1", "r3": "user-9",
             "r4": None, "r5": ""},
        )

    def test_claim_include_unowned(self):
        self._make_revivals()
        self.conn.executemany(
            "INSERT INTO revivals (id, title, owner_id) VALUES (?, ?, ?)",
            [("r1", "Guest's", "guest-1"), ("r2", "Other", "user-9"),
             ("r3", "Unowned", None), ("r4", "Empty", "")],
        )
        self.conn.commit()
        claimed = claim_revivals(
            self.conn, self.lock, "guest-1", "user-1", include_unowned=True
        )
        self.assertEqual(claimed, 3)
        self.assertEqual(
            self._owners(),
            {"r1": "user-1", "r2": "user-9", "r3": "user-1", "r4": "user-1"},
        )

    def test_claim_unowned_only(self):
        self._make_revivals()
        self.conn.executemany(
            "INSERT INTO revivals (id, title, owner_id) VALUES (?, ?, ?)",
            [("r1", "Unowned", None), ("r2", "Owned", "user-9")],
        )
        self.conn.commit()
        self.assertEqual(
            claim_revivals(self.conn, self.lock, None, "user-1",
                           include_unowned=True),
            1,
        )
        self.assertEqual(self._owners(), {"r1": "user-1", "r2": "user-9"})
        # Without include_unowned and no source owner, nothing moves.
        self.assertEqual(claim_revivals(self.conn, self.lock, None, "user-2"), 0)
        self.assertEqual(self._owners()["r1"], "user-1")

    def test_claim_no_owner_column_or_table_returns_zero(self):
        # No revivals table at all.
        self.assertEqual(claim_revivals(self.conn, self.lock, "g", "u"), 0)
        # Table exists but coordinator has not added owner_id yet.
        self._make_revivals(with_owner=False)
        self.conn.execute("INSERT INTO revivals (id, title) VALUES ('r1', 'T')")
        self.conn.commit()
        self.assertEqual(
            claim_revivals(self.conn, self.lock, "g", "u", include_unowned=True), 0
        )

    def test_claim_same_owner_is_noop(self):
        self._make_revivals()
        self.conn.execute(
            "INSERT INTO revivals (id, title, owner_id) VALUES ('r1', 'T', 'u1')"
        )
        self.conn.commit()
        self.assertEqual(claim_revivals(self.conn, self.lock, "u1", "u1"), 0)
        self.assertEqual(claim_revivals(self.conn, self.lock, "u1", None), 0)


if __name__ == "__main__":
    unittest.main()
