import os
import tempfile
import unittest

from revive.rooms import RoomManager
from revive.store import Store


def _sample(**overrides):
    data = {
        "title": "Neon Burrow Revived",
        "youtube_url": "https://www.youtube.com/watch?v=abc123XYZ",
        "video_id": "abc123XYZ",
        "author": "Some Channel",
        "thumbnail_url": "https://img.example/thumb.jpg",
        "description": "A mole collects glow-orbs.",
        "transcript": "the mole digs left and collects an orb",
        "template": "collect",
        "genre": "platformer",
        "spec": {"template": "collect", "win_score": 10},
        "params": {"speed": 3, "gravity": 1},
        "rules": [
            {
                "id": "r1",
                "text": "Collecting an orb adds one point",
                "category": "scoring",
                "timestamp": "00:42",
                "seconds": 42,
                "source": "transcript",
                "confidence": 0.9,
                "status": "pass",
                "reason": "replay matched",
            },
            {
                "id": "r2",
                "text": "Falling stuns the mole",
                "category": "movement",
                "timestamp": "01:38",
                "source": "transcript",
                "confidence": 0.6,
                "status": "pending",
                "reason": "",
            },
        ],
        "fidelity": 75.0,
        "source": "youtube",
    }
    data.update(overrides)
    return data


class StoreRoomsTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self.tmp.name, "nested", "revive.db")
        self.store = Store(self.db_path)
        self.rooms = RoomManager(self.store)

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()


class RevivalCrudTests(StoreRoomsTestCase):
    def test_create_and_get_round_trip(self):
        created = self.store.create_revival(_sample())
        self.assertEqual(len(created["id"]), 12)
        self.assertEqual(created["title"], "Neon Burrow Revived")
        self.assertEqual(created["status"], "saved")
        self.assertIs(created["is_demo"], False)
        self.assertEqual(created["fidelity"], 75.0)
        self.assertEqual(created["params"], {"speed": 3, "gravity": 1})
        self.assertEqual(created["spec"]["win_score"], 10)
        self.assertEqual(created["missing"], [])
        self.assertEqual(created["provenance_url"], created["youtube_url"])
        self.assertEqual(created["blurb"], created["description"])
        self.assertEqual(created["rules_passed"], 1)
        self.assertEqual(created["rules_total"], 2)
        self.assertTrue(created["created_at"])

        fetched = self.store.get_revival(created["id"])
        self.assertEqual(fetched, created)
        rule = fetched["rules"][0]
        self.assertEqual(
            rule,
            {
                "id": "r1",
                "text": "Collecting an orb adds one point",
                "category": "scoring",
                "timestamp": "00:42",
                "seconds": 42,
                "source": "transcript",
                "confidence": 0.9,
                "status": "pass",
                "reason": "replay matched",
            },
        )
        # seconds derived from timestamp when not supplied
        self.assertEqual(fetched["rules"][1]["seconds"], 98)

    def test_create_with_explicit_id_and_defaults(self):
        created = self.store.create_revival({"id": "my-id", "title": "Bare"})
        self.assertEqual(created["id"], "my-id")
        self.assertEqual(created["rules"], [])
        self.assertEqual(created["params"], {})
        self.assertEqual(created["spec"], {})
        self.assertEqual(created["fidelity"], 0.0)

    def test_fidelity_computed_from_rules_when_not_given(self):
        data = _sample()
        del data["fidelity"]
        created = self.store.create_revival(data)
        # one pass + one pending out of two rules
        self.assertEqual(created["fidelity"], 75.0)

    def test_get_missing_returns_none(self):
        self.assertIsNone(self.store.get_revival("nope"))

    def test_list_newest_first(self):
        first = self.store.create_revival(_sample(title="First"))
        second = self.store.create_revival(_sample(title="Second"))
        third = self.store.create_revival(_sample(title="Third"))
        ids = [r["id"] for r in self.store.list_revivals()]
        self.assertEqual(ids, [third["id"], second["id"], first["id"]])

    def test_update_params_merges(self):
        created = self.store.create_revival(_sample())
        updated = self.store.update_params(created["id"], {"speed": 5, "lives": 3})
        self.assertEqual(updated["params"], {"speed": 5, "gravity": 1, "lives": 3})
        self.assertEqual(
            self.store.get_revival(created["id"])["params"], updated["params"]
        )
        self.assertIsNone(self.store.update_params("missing", {"speed": 1}))

    def test_update_rules_replaces_and_updates_fidelity(self):
        created = self.store.create_revival(_sample())
        self.store.update_rules(
            created["id"],
            [
                {"id": "r1", "text": "A", "timestamp": "00:01", "status": "pass"},
                {"id": "r2", "text": "B", "timestamp": "00:02", "status": "pass"},
                {"id": "r3", "text": "C", "timestamp": "00:03", "status": "fail"},
            ],
        )
        fetched = self.store.get_revival(created["id"])
        self.assertEqual([r["id"] for r in fetched["rules"]], ["r1", "r2", "r3"])
        self.assertEqual(fetched["rules_passed"], 2)
        self.assertEqual(fetched["rules_total"], 3)
        self.assertAlmostEqual(fetched["fidelity"], 66.67, places=2)

    def test_delete_cascades_rules_runs_rooms_players(self):
        created = self.store.create_revival(_sample())
        self.store.add_run(
            created["id"],
            {"seed": 1, "fidelity": 75.0, "passed": 1, "total": 2, "log": []},
        )
        room = self.rooms.create_room(created["id"], "Nayan")
        self.assertTrue(self.store.delete_revival(created["id"]))
        self.assertIsNone(self.store.get_revival(created["id"]))
        self.assertEqual(self.store.list_runs(created["id"]), [])
        self.assertIsNone(self.rooms.get_room(room["code"]))
        with self.store.lock:
            for table, column in (
                ("rules", "revival_id"),
                ("runs", "revival_id"),
                ("rooms", "revival_id"),
                ("players", "room_code"),
            ):
                count = self.store.conn.execute(
                    f"SELECT COUNT(*) AS n FROM {table}"
                ).fetchone()["n"]
                self.assertEqual(count, 0, table)
        self.assertFalse(self.store.delete_revival(created["id"]))

    def test_persistence_across_reopen(self):
        created = self.store.create_revival(_sample())
        self.store.close()
        self.store = Store(self.db_path)
        self.rooms = RoomManager(self.store)
        self.assertEqual(self.store.get_revival(created["id"])["title"], created["title"])


class RunTests(StoreRoomsTestCase):
    def setUp(self):
        super().setUp()
        self.revival = self.store.create_revival(_sample())

    def test_add_run_shape_and_fidelity_update(self):
        run = self.store.add_run(
            self.revival["id"],
            {
                "seed": 7,
                "fidelity": 88.5,
                "passed": 2,
                "total": 2,
                "log": [{"tick": 1, "result": "pass"}],
            },
        )
        self.assertEqual(run["revival_id"], self.revival["id"])
        self.assertEqual(run["seed"], 7)
        self.assertEqual(run["fidelity"], 88.5)
        self.assertEqual(run["passed"], 2)
        self.assertEqual(run["total"], 2)
        self.assertEqual(run["log"], [{"tick": 1, "result": "pass"}])
        self.assertIs(run["regression"], False)  # first run never regresses
        self.assertTrue(run["created_at"])
        self.assertEqual(
            self.store.get_revival(self.revival["id"])["fidelity"], 88.5
        )

    def test_regression_on_fidelity_or_passed_drop(self):
        rid = self.revival["id"]
        self.store.add_run(rid, {"seed": 1, "fidelity": 90.0, "passed": 2, "total": 2, "log": []})
        better = self.store.add_run(
            rid, {"seed": 2, "fidelity": 95.0, "passed": 2, "total": 2, "log": []}
        )
        self.assertIs(better["regression"], False)
        fidelity_drop = self.store.add_run(
            rid, {"seed": 3, "fidelity": 94.0, "passed": 2, "total": 2, "log": []}
        )
        self.assertIs(fidelity_drop["regression"], True)
        passed_drop = self.store.add_run(
            rid, {"seed": 4, "fidelity": 94.0, "passed": 1, "total": 2, "log": []}
        )
        self.assertIs(passed_drop["regression"], True)
        equal = self.store.add_run(
            rid, {"seed": 5, "fidelity": 94.0, "passed": 1, "total": 2, "log": []}
        )
        self.assertIs(equal["regression"], False)

    def test_list_runs_newest_first(self):
        rid = self.revival["id"]
        for seed in (1, 2, 3):
            self.store.add_run(
                rid,
                {"seed": seed, "fidelity": 50.0, "passed": 1, "total": 2, "log": [seed]},
            )
        runs = self.store.list_runs(rid)
        self.assertEqual([r["seed"] for r in runs], [3, 2, 1])
        self.assertEqual(runs[0]["log"], [3])
        self.assertEqual(self.store.list_runs("missing"), [])


class RoomTests(StoreRoomsTestCase):
    def setUp(self):
        super().setUp()
        self.revival = self.store.create_revival(_sample())

    def test_create_room_fills_bots_to_four(self):
        room = self.rooms.create_room(self.revival["id"], "Nayan")
        self.assertEqual(len(room["code"]), 6)
        self.assertTrue(set(room["code"]).isdisjoint(set("0O1I")))
        self.assertEqual(room["status"], "lobby")
        self.assertEqual(room["revival_id"], self.revival["id"])
        self.assertEqual(room["host_name"], "Nayan")
        self.assertEqual(len(room["players"]), 4)
        host = room["players"][0]
        self.assertEqual(host["name"], "Nayan")
        self.assertIs(host["is_bot"], False)
        self.assertEqual(room["player_id"], host["player_id"])
        self.assertEqual(len(host["player_id"]), 10)
        bots = room["players"][1:]
        self.assertEqual([b["name"] for b in bots], ["Bot Ada", "Bot Bo", "Bot Cy"])
        self.assertTrue(all(b["is_bot"] for b in bots))
        for player in room["players"]:
            self.assertTrue(0 <= player["x"] <= 720)
            self.assertTrue(0 <= player["y"] <= 440)
            self.assertEqual(player["score"], 0)
        self.assertEqual(room["shared_score"], 0)

    def test_room_codes_unique_and_case_insensitive(self):
        codes = {
            self.rooms.create_room(self.revival["id"], "Host")["code"]
            for _ in range(10)
        }
        self.assertEqual(len(codes), 10)
        code = codes.pop()
        self.assertEqual(self.rooms.get_room(code.lower())["code"], code)
        self.assertEqual(self.rooms.get_room(f" {code} ")["code"], code)

    def test_join_room_adds_player_and_sanitizes_name(self):
        room = self.rooms.create_room(self.revival["id"], "Host")
        joined = self.rooms.join_room(room["code"].lower(), "  Ada   Lovelace  ")
        self.assertIsNotNone(joined)
        self.assertEqual(len(joined["players"]), 5)
        newcomer = [p for p in joined["players"] if p["player_id"] == joined["player_id"]]
        self.assertEqual(len(newcomer), 1)
        self.assertEqual(newcomer[0]["name"], "Ada Lovelace")
        self.assertIs(newcomer[0]["is_bot"], False)

        long_name = self.rooms.join_room(room["code"], "x" * 40)
        names = [p["name"] for p in long_name["players"]]
        self.assertIn("x" * 24, names)
        blank = self.rooms.join_room(room["code"], "   ")
        self.assertIn("Player", [p["name"] for p in blank["players"]])

    def test_join_full_room_returns_none(self):
        room = self.rooms.create_room(self.revival["id"], "Host")
        for index in range(4):  # 4 existing + 4 joiners = 8 cap
            self.assertIsNotNone(self.rooms.join_room(room["code"], f"P{index}"))
        self.assertEqual(len(self.rooms.get_room(room["code"])["players"]), 8)
        self.assertIsNone(self.rooms.join_room(room["code"], "One Too Many"))

    def test_unknown_code_returns_none_everywhere(self):
        self.assertIsNone(self.rooms.get_room("ZZZZZZ"))
        self.assertIsNone(self.rooms.join_room("ZZZZZZ", "Ada"))
        self.assertIsNone(self.rooms.start_room("ZZZZZZ"))
        self.assertIsNone(self.rooms.update_player("ZZZZZZ", "abc", 1, 2, 3))
        self.assertIsNone(self.rooms.get_room(""))
        self.assertIsNone(self.rooms.get_room(None))

    def test_start_room_sets_playing(self):
        room = self.rooms.create_room(self.revival["id"], "Host")
        started = self.rooms.start_room(room["code"].lower())
        self.assertEqual(started["status"], "playing")
        self.assertEqual(self.rooms.get_room(room["code"])["status"], "playing")

    def test_update_player_clamps_and_updates_shared_score(self):
        room = self.rooms.create_room(self.revival["id"], "Host")
        updated = self.rooms.update_player(
            room["code"], room["player_id"], 9999, -50, 5000
        )
        host = [p for p in updated["players"] if p["player_id"] == room["player_id"]][0]
        self.assertEqual(host["x"], 720)
        self.assertEqual(host["y"], 0)
        self.assertEqual(host["score"], 999)
        self.assertEqual(updated["shared_score"], 999)

        updated = self.rooms.update_player(room["code"], room["player_id"], 10, 20, -5)
        host = [p for p in updated["players"] if p["player_id"] == room["player_id"]][0]
        self.assertEqual((host["x"], host["y"], host["score"]), (10, 20, 0))

    def test_update_player_ignores_bots_and_unknown_players(self):
        room = self.rooms.create_room(self.revival["id"], "Host")
        bot = [p for p in room["players"] if p["is_bot"]][0]
        unchanged = self.rooms.update_player(room["code"], bot["player_id"], 1, 1, 500)
        self.assertIsNotNone(unchanged)
        bot_after = [p for p in unchanged["players"] if p["player_id"] == bot["player_id"]][0]
        self.assertEqual(bot_after["score"], 0)
        self.assertEqual(unchanged["shared_score"], 0)
        self.assertIsNone(
            self.rooms.update_player(room["code"], "no-such-player", 1, 1, 1)
        )

    def test_bot_positions_drift_deterministically_within_arena(self):
        room = self.rooms.create_room(self.revival["id"], "Host")
        first = self.rooms.get_room(room["code"])
        second = self.rooms.get_room(room["code"])
        # Two reads at (nearly) the same instant agree; positions stay in arena.
        for a, b in zip(first["players"], second["players"]):
            self.assertAlmostEqual(a["x"], b["x"], delta=1.0)
            self.assertAlmostEqual(a["y"], b["y"], delta=1.0)
            self.assertTrue(0 <= a["x"] <= 720)
            self.assertTrue(0 <= a["y"] <= 440)

    def test_room_for_demo_id_not_in_store(self):
        # Rooms must also work for catalog/demo game ids with no revival row.
        room = self.rooms.create_room("neon-burrow", "Host")
        self.assertEqual(room["revival_id"], "neon-burrow")
        self.assertEqual(len(room["players"]), 4)


if __name__ == "__main__":
    unittest.main()
