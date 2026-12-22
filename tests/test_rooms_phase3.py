import os
import tempfile
import unittest
from datetime import datetime, timedelta, timezone

from revive.anticheat import AntiCheat, log_flags
from revive.matchmaking import MatchmakingQueue
from revive.rooms import RoomManager, cleanup_idle_rooms
from revive.store import Store

T0 = datetime(2026, 12, 22, 12, 0, 0, tzinfo=timezone.utc)


def ago(seconds):
    return T0 - timedelta(seconds=seconds)


class AntiCheatUnitTests(unittest.TestCase):
    def setUp(self):
        self.ac = AntiCheat()

    def test_clean_update_ok(self):
        ok, flags, corrected = self.ac.validate_update(
            {"player_id": "p1", "x": 100, "y": 100, "score": 0},
            {"player_id": "p1", "x": 140, "y": 100, "score": 5},
            dt_seconds=1.0, now=T0)
        self.assertTrue(ok)
        self.assertEqual(flags, [])
        self.assertEqual((corrected["x"], corrected["score"]), (140, 5))

    def test_teleport_flagged_and_corrected(self):
        ok, flags, corrected = self.ac.validate_update(
            {"player_id": "p1", "x": 100, "y": 100, "score": 0},
            {"player_id": "p1", "x": 700, "y": 100, "score": 0},
            dt_seconds=0.1, now=T0)
        self.assertFalse(ok)
        self.assertIn("teleport", flags)
        # Allowed travel: 400 * 0.1 + 32 slack = 72px from x=100.
        self.assertAlmostEqual(corrected["x"], 172.0, places=1)
        self.assertEqual(corrected["y"], 100)

    def test_out_of_bounds_clamped(self):
        ok, flags, corrected = self.ac.validate_update(
            {"player_id": "p1", "x": 700, "y": 430, "score": 0},
            {"player_id": "p1", "x": 9999, "y": -50, "score": 0},
            dt_seconds=100.0, now=T0)
        self.assertIn("out_of_bounds", flags)
        self.assertEqual(corrected["x"], 720)
        self.assertEqual(corrected["y"], 0)

    def test_score_spoof_jump_and_decrease(self):
        ok, flags, corrected = self.ac.validate_update(
            {"player_id": "p1", "x": 0, "y": 0, "score": 10},
            {"player_id": "p1", "x": 0, "y": 0, "score": 500},
            dt_seconds=1.0, now=T0)
        self.assertIn("score_spoof", flags)
        self.assertEqual(corrected["score"], 20)  # prev + max increment 10

        ac2 = AntiCheat()
        ok, flags, corrected = ac2.validate_update(
            {"player_id": "p1", "x": 0, "y": 0, "score": 10},
            {"player_id": "p1", "x": 0, "y": 0, "score": 3},
            dt_seconds=1.0, now=T0)
        self.assertIn("score_spoof", flags)
        self.assertEqual(corrected["score"], 10)  # never decreases

    def test_timestamp_regression(self):
        ok, flags, _ = self.ac.validate_update(
            {"player_id": "p1", "x": 0, "y": 0, "score": 0, "ts": 100.0},
            {"player_id": "p1", "x": 0, "y": 0, "score": 0, "ts": 50.0},
            dt_seconds=None, now=T0)
        self.assertIn("timestamp_regression", flags)

    def test_rate_limit(self):
        prev = {"player_id": "p1", "x": 0, "y": 0, "score": 0}
        flagged = False
        for i in range(25):
            ok, flags, _ = self.ac.validate_update(
                prev, {"player_id": "p1", "x": i, "y": 0, "score": 0},
                dt_seconds=0.05, now=T0 + timedelta(milliseconds=40 * i))
            if "rate_limit" in flags:
                flagged = True
        self.assertTrue(flagged)

    def test_replay_flagged_after_three_repeats(self):
        prev = {"player_id": "p1", "x": 10, "y": 10, "score": 1, "ts": 7.0}
        new = {"player_id": "p1", "x": 10, "y": 10, "score": 1, "ts": 7.0}
        seen = []
        for i in range(5):
            ok, flags, _ = self.ac.validate_update(
                prev, new, dt_seconds=0.0, now=T0 + timedelta(seconds=i))
            seen.append("replay" in flags)
        self.assertEqual(seen[:3], [False, False, False])
        self.assertTrue(any(seen[3:]))

    def test_kick_threshold(self):
        self.assertFalse(self.ac.is_kicked("p1"))
        for i in range(3):
            self.ac.validate_update(
                {"player_id": "p1", "x": 0, "y": 0, "score": 0},
                {"player_id": "p1", "x": 700, "y": 400, "score": 0},
                dt_seconds=0.0, now=T0 + timedelta(seconds=10 * (i + 1)))
        self.assertGreaterEqual(self.ac.severe_count("p1"), 3)
        self.assertTrue(self.ac.is_kicked("p1"))
        self.assertTrue(self.ac.is_flagged("p1"))
        self.assertFalse(self.ac.is_kicked("someone-else"))


class Phase3StoreCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = Store(os.path.join(self.tmp.name, "revive.db"))
        self.rooms = RoomManager(self.store)
        self.room = self.rooms.create_room("collect", "Host")
        self.code = self.room["code"]
        self.host_id = self.room["player_id"]

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def _set_player_seen(self, player_id, when_iso):
        with self.store.lock:
            self.store.conn.execute(
                "UPDATE players SET updated_at = ?, last_seen_at = ?"
                " WHERE room_code = ? AND player_id = ?",
                (when_iso, when_iso, self.code, player_id))
            self.store.conn.commit()


class LogPersistenceTests(Phase3StoreCase):
    def test_log_flags_persisted(self):
        written = log_flags(self.store, self.code, self.host_id,
                            ["teleport", "score_spoof"], detail="test", now=T0)
        self.assertEqual(written, 2)
        with self.store.lock:
            rows = self.store.conn.execute(
                "SELECT flag FROM anticheat_log WHERE room_code = ?"
                " ORDER BY id ASC", (self.code,)).fetchall()
        self.assertEqual([r[0] for r in rows], ["teleport", "score_spoof"])

    def test_room_update_logs_and_kick_freezes_player(self):
        # Baseline position at spawn (120, 220); each jump below is a
        # teleport (dt derived from updated_at is ~0 in tests).
        for i in range(3):
            self.rooms.update_player(self.code, self.host_id, 700, 400, 0)
            self.rooms.update_player(self.code, self.host_id, 120, 220, 0)
        with self.store.lock:
            count = self.store.conn.execute(
                "SELECT COUNT(*) FROM anticheat_log WHERE flag = 'teleport'"
            ).fetchone()[0]
        self.assertGreaterEqual(count, 3)
        room = self.rooms.get_room(self.code)
        host = [p for p in room["players"] if p["player_id"] == self.host_id][0]
        self.assertTrue(host["anticheat_flagged"])
        self.assertTrue(host["flagged"])
        self.assertNotIn("secret", host)
        self.assertNotIn("player_secret", host)
        # Kicked: further updates are frozen out.
        before = (host["x"], host["y"])
        self.rooms.update_player(self.code, self.host_id, 10, 10, 0)
        host = [p for p in self.rooms.get_room(self.code)["players"]
                if p["player_id"] == self.host_id][0]
        self.assertEqual((host["x"], host["y"]), before)


class PresenceCleanupTests(Phase3StoreCase):
    def test_heartbeat_presence_online_then_offline(self):
        self._set_player_seen(self.host_id, ago(3600).isoformat(timespec="seconds"))
        room = self.rooms.get_room(self.code, now=T0)
        host = [p for p in room["players"] if p["player_id"] == self.host_id][0]
        self.assertEqual(host["presence"], "offline")
        self.assertFalse(host["online"])
        bot = [p for p in room["players"] if p["is_bot"]][0]
        self.assertEqual(bot["presence"], "online")  # bots always present

        room = self.rooms.heartbeat(self.code, self.host_id, now=T0)
        host = [p for p in room["players"] if p["player_id"] == self.host_id][0]
        self.assertEqual(host["presence"], "online")
        self.assertTrue(host["online"])
        self.assertEqual(host["last_seen_at"], T0.isoformat(timespec="seconds"))

        # 16s later without a heartbeat: outside the 15s window.
        room = self.rooms.get_room(self.code, now=T0 + timedelta(seconds=16))
        host = [p for p in room["players"] if p["player_id"] == self.host_id][0]
        self.assertEqual(host["presence"], "offline")
        self.assertIsNone(self.rooms.heartbeat("ZZZZZZ", self.host_id, now=T0))
        self.assertIsNone(self.rooms.heartbeat(self.code, "nope", now=T0))

    def test_idle_cleanup_deletes_stale_keeps_active(self):
        active = self.rooms.create_room("collect", "Active")
        stale_iso = ago(3600).isoformat(timespec="seconds")
        self._set_player_seen(self.host_id, stale_iso)
        with self.store.lock:
            self.store.conn.execute(
                "UPDATE players SET updated_at = ?, last_seen_at = ?"
                " WHERE room_code = ? AND player_id = ?",
                ((T0 + timedelta(seconds=3590)).isoformat(timespec="seconds"),
                 (T0 + timedelta(seconds=3590)).isoformat(timespec="seconds"),
                 active["code"], active["player_id"]))
            self.store.conn.execute(
                "UPDATE rooms SET updated_at = ? WHERE code = ?",
                (stale_iso, self.code))
            self.store.conn.commit()
        # At T0+1h the stale room's last human heartbeat is 2h old (idle),
        # the active room's is 10s old.
        deleted = self.rooms.cleanup_idle_rooms(max_idle_seconds=1800,
                                                now=T0 + timedelta(hours=1))
        self.assertEqual(deleted, 1)
        self.assertIsNone(self.rooms.get_room(self.code))
        self.assertIsNotNone(self.rooms.get_room(active["code"]))

    def test_module_level_cleanup_signature(self):
        self._set_player_seen(self.host_id, ago(7200).isoformat(timespec="seconds"))
        deleted = cleanup_idle_rooms(self.store, 1800, T0)
        self.assertEqual(deleted, 1)


class MatchmakingTests(Phase3StoreCase):
    def setUp(self):
        super().setUp()
        self.queue = MatchmakingQueue(self.store, self.rooms)

    def test_pair_creates_room_with_secrets_once(self):
        e1 = self.queue.join_queue(user_ref="u1", player_name="Ana",
                                   template="collect", mode="coop", now=T0)
        e2 = self.queue.join_queue(user_ref="u2", player_name="Ben",
                                   template="collect", mode="coop", now=T0)
        self.assertEqual(e1["status"], "waiting")
        self.assertEqual(e1["position"], 1)
        self.assertEqual(e2["position"], 2)

        matches = self.queue.tick(now=T0 + timedelta(seconds=1))
        self.assertEqual(len(matches), 1)
        match = matches[0]
        self.assertFalse(match["solo"])
        self.assertEqual(len(match["players"]), 2)
        secrets = [p["player_secret"] for p in match["players"]]
        self.assertTrue(all(secrets))
        self.assertNotEqual(secrets[0], secrets[1])
        room = self.rooms.get_room(match["room_code"])
        self.assertIsNotNone(room)
        names = [p["name"] for p in room["players"] if not p["is_bot"]]
        self.assertEqual(names, ["Ana", "Ben"])
        # Secrets actually authenticate against the room.
        for p in match["players"]:
            self.assertTrue(self.rooms.verify_player(
                match["room_code"], p["player_id"], p["player_secret"]))
        for entry in (e1, e2):
            status = self.queue.queue_status(entry["id"])
            self.assertEqual(status["status"], "matched")
            self.assertEqual(status["room_code"], match["room_code"])
            self.assertIsNone(status["position"])
        # Secrets are not persisted on the queue rows.
        with self.store.lock:
            rows = self.store.conn.execute(
                "SELECT * FROM queue_entries").fetchall()
            cols = rows[0].keys()
        self.assertNotIn("player_secret", cols)

    def test_different_templates_do_not_pair(self):
        self.queue.join_queue(player_name="Ana", template="collect", now=T0)
        self.queue.join_queue(player_name="Ben", template="race", now=T0)
        self.assertEqual(self.queue.tick(now=T0 + timedelta(seconds=1)), [])

    def test_solo_timeout_gets_bot_filled_room(self):
        entry = self.queue.join_queue(player_name="Solo", template="collect",
                                      now=T0)
        # Before the timeout: still waiting, no match.
        self.assertEqual(self.queue.tick(now=T0 + timedelta(seconds=5)), [])
        self.assertEqual(self.queue.queue_status(entry["id"])["status"], "waiting")
        matches = self.queue.tick(now=T0 + timedelta(seconds=21),
                                  timeout_seconds=20)
        self.assertEqual(len(matches), 1)
        self.assertTrue(matches[0]["solo"])
        room = self.rooms.get_room(matches[0]["room_code"])
        self.assertEqual(len(room["players"]), 4)  # 1 human + 3 bots
        self.assertEqual(sum(1 for p in room["players"] if p["is_bot"]), 3)
        self.assertEqual(self.queue.queue_status(entry["id"])["status"], "matched")

    def test_cancel_and_status(self):
        entry = self.queue.join_queue(player_name="Ana", template="collect",
                                      now=T0)
        status = self.queue.queue_status(entry["id"])
        self.assertEqual(status["status"], "waiting")
        self.assertEqual(status["position"], 1)
        self.assertTrue(self.queue.cancel_queue(entry["id"]))
        self.assertEqual(self.queue.queue_status(entry["id"])["status"], "cancelled")
        self.assertFalse(self.queue.cancel_queue(entry["id"]))  # already gone
        self.assertEqual(self.queue.tick(now=T0 + timedelta(hours=1)), [])
        self.assertIsNone(self.queue.queue_status(99999))

    def test_stateless_tick_signature(self):
        self.queue.join_queue(player_name="Ana", template="collect", now=T0)
        self.queue.join_queue(player_name="Ben", template="collect", now=T0)
        matches = MatchmakingQueue().tick(self.store, self.rooms,
                                          T0 + timedelta(seconds=1))
        self.assertEqual(len(matches), 1)


if __name__ == "__main__":
    unittest.main()
