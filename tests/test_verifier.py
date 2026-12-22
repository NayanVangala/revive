import unittest

from revive.catalog import GAMES, catalog_stats, get_game
from revive.verifier import (
    fidelity_score,
    regression_rejected,
    replay_rules,
    simulate_collect,
)


def _rules(*statuses):
    return [{"id": f"r{i}", "status": status} for i, status in enumerate(statuses)]


class FidelityScoreTests(unittest.TestCase):
    def test_empty_rules_score_zero(self):
        self.assertEqual(fidelity_score([]), 0.0)

    def test_all_pass_scores_100(self):
        self.assertEqual(fidelity_score(_rules("pass", "pass", "pass")), 100.0)

    def test_pending_counts_half_and_fail_zero(self):
        self.assertEqual(fidelity_score(_rules("pass", "pending", "fail", "pass")), 62.5)

    def test_all_pending_scores_50(self):
        self.assertEqual(fidelity_score(_rules("pending", "pending")), 50.0)


class RegressionTests(unittest.TestCase):
    def test_fidelity_drop_rejected(self):
        self.assertTrue(regression_rejected(90.0, 85.0, 9, 9))

    def test_passed_drop_rejected_even_if_fidelity_equal(self):
        self.assertTrue(regression_rejected(80.0, 80.0, 8, 7))

    def test_improvement_and_equal_builds_accepted(self):
        self.assertFalse(regression_rejected(80.0, 90.0, 8, 9))
        self.assertFalse(regression_rejected(80.0, 80.0, 8, 8))


class ReplayRulesTests(unittest.TestCase):
    def test_replay_is_deterministic_for_a_seed(self):
        rules = _rules("pass", "fail", "pending", "pass")
        self.assertEqual(replay_rules(rules, seed=7), replay_rules(rules, seed=7))

    def test_replay_results_mirror_rule_statuses(self):
        replay = replay_rules(_rules("pass", "fail", "pending"))
        self.assertEqual([entry["result"] for entry in replay], ["pass", "fail", "pending"])
        self.assertEqual([entry["rule_id"] for entry in replay], ["r0", "r1", "r2"])
        for entry in replay:
            self.assertTrue(entry["detail"])

    def test_replay_ticks_strictly_increase(self):
        ticks = [entry["tick"] for entry in replay_rules(_rules(*["pass"] * 6), seed=3)]
        self.assertEqual(ticks, sorted(ticks))
        self.assertEqual(len(set(ticks)), len(ticks))

    def test_replay_empty_rules(self):
        self.assertEqual(replay_rules([]), [])


class SimulateCollectTests(unittest.TestCase):
    def test_collect_below_win_score(self):
        self.assertEqual(
            simulate_collect(3, 4),
            {"score": 7, "win": False, "remaining": 3},
        )

    def test_collect_reaching_win_score(self):
        self.assertEqual(
            simulate_collect(9, 1),
            {"score": 10, "win": True, "remaining": 0},
        )

    def test_collect_overshoot_and_custom_win_score(self):
        self.assertEqual(
            simulate_collect(18, 5, win_score=20),
            {"score": 23, "win": True, "remaining": 0},
        )


class CatalogTests(unittest.TestCase):
    def test_catalog_has_six_unique_fictional_games(self):
        self.assertEqual(len(GAMES), 6)
        self.assertEqual(len({game["id"] for game in GAMES}), 6)
        for game in GAMES:
            self.assertIn("Fictional demo title", game["blurb"])

    def test_catalog_entry_fields_and_enums(self):
        required = {
            "id", "title", "year", "platform", "genre", "status", "fidelity",
            "rules_passed", "rules_total", "hue", "blurb", "provenance_url",
            "missing", "rules",
        }
        for game in GAMES:
            self.assertTrue(required.issubset(game.keys()), game["id"])
            self.assertIn(game["genre"], {"platformer", "arena", "racer", "puzzle"})
            self.assertIn(game["status"], {"revived", "in-progress", "worth"})
            self.assertIsInstance(game["missing"], list)
            self.assertTrue(game["provenance_url"].startswith("https://"))

    def test_catalog_rules_consistent_with_verifier(self):
        for game in GAMES:
            self.assertTrue(5 <= len(game["rules"]) <= 7, game["id"])
            self.assertEqual(game["rules_total"], len(game["rules"]))
            self.assertEqual(
                game["rules_passed"],
                sum(1 for rule in game["rules"] if rule["status"] == "pass"),
            )
            self.assertAlmostEqual(game["fidelity"], fidelity_score(game["rules"]), places=2)
            for rule in game["rules"]:
                self.assertIn(rule["status"], {"pass", "fail", "pending"})
                minutes, seconds = rule["timestamp"].split(":")
                self.assertEqual(rule["seconds"], int(minutes) * 60 + int(seconds))
                self.assertTrue(rule["text"] and rule["check"])

    def test_get_game_found_and_missing(self):
        self.assertEqual(get_game(GAMES[0]["id"])["title"], GAMES[0]["title"])
        self.assertIsNone(get_game("no-such-game"))

    def test_catalog_stats_match_games(self):
        stats = catalog_stats()
        self.assertEqual(stats["total"], len(GAMES))
        self.assertEqual(
            stats["revived"],
            sum(1 for game in GAMES if game["status"] == "revived"),
        )
        self.assertEqual(
            stats["rules_verified"],
            sum(game["rules_passed"] for game in GAMES),
        )
        self.assertAlmostEqual(
            stats["avg_fidelity"],
            sum(game["fidelity"] for game in GAMES) / len(GAMES),
            places=2,
        )


if __name__ == "__main__":
    unittest.main()
