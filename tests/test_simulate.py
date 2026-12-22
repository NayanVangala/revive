import math
import unittest

from revive.simulate import SUPPORTED, simulate_template, verify_revival
from revive.verifier import fidelity_score

PARAMS = {"speed": 1, "enemy_count": 2, "collect_target": 5,
          "lives": 3, "timer_seconds": 60}


def _rules(*categories):
    return [{"id": f"r-{c}", "category": c} for c in categories]


def _by_id(result):
    return {r["rule_id"]: r for r in result["results"]}


class SupportedTests(unittest.TestCase):
    def test_supported_sets_match_contract(self):
        self.assertEqual(SUPPORTED["arena"],
                         {"movement", "collect", "enemy", "score", "win",
                          "multiplayer", "timer"})
        self.assertEqual(SUPPORTED["platformer"],
                         {"movement", "jump", "collect", "enemy", "score",
                          "win", "timer"})
        self.assertEqual(SUPPORTED["racer"],
                         {"movement", "lap", "collect", "enemy", "score",
                          "win", "timer", "multiplayer"})
        self.assertEqual(SUPPORTED["snake"],
                         {"movement", "collect", "grow", "enemy", "score",
                          "win", "timer"})


class TemplateSimTests(unittest.TestCase):
    def test_each_template_sim_runs_and_passes_supported_rules(self):
        for template, categories in SUPPORTED.items():
            with self.subTest(template=template):
                result = simulate_template(template, PARAMS, _rules(*sorted(categories)))
                self.assertEqual(result["template"], template)
                self.assertEqual(result["seed"], 7)
                self.assertEqual(result["total"], len(categories))
                self.assertEqual(result["passed"], len(categories), result["results"])
                self.assertEqual(result["fidelity"], 100.0)
                self.assertEqual(result["outcome"], "win")
                self.assertGreater(result["bot_score"], 0)
                self.assertGreater(result["ticks"], 0)
                ticks = [r["tick"] for r in result["results"]]
                self.assertEqual(ticks, sorted(ticks))
                self.assertEqual(len(set(ticks)), len(ticks))
                # log mirrors results
                self.assertEqual([e["rule_id"] for e in result["log"]],
                                 [r["rule_id"] for r in result["results"]])
                self.assertEqual([e["result"] for e in result["log"]],
                                 [r["status"] for r in result["results"]])
                self.assertEqual([e["tick"] for e in result["log"]], ticks)
                for entry in result["log"]:
                    self.assertTrue(entry["detail"])

    def test_template_specific_mechanics_exercised(self):
        jump = simulate_template("platformer", PARAMS, _rules("jump"))
        self.assertEqual(jump["results"][0]["status"], "pass")
        lap = simulate_template("racer", PARAMS, _rules("lap"))
        self.assertEqual(lap["results"][0]["status"], "pass")
        self.assertIn("lap", lap["results"][0]["reason"])
        grow = simulate_template("snake", PARAMS, _rules("grow"))
        self.assertEqual(grow["results"][0]["status"], "pass")
        self.assertIn("grew from length 3", grow["results"][0]["reason"])

    def test_determinism_same_seed_identical_output(self):
        rules = _rules("movement", "collect", "enemy", "win", "timer")
        for template in SUPPORTED:
            with self.subTest(template=template):
                first = simulate_template(template, PARAMS, rules, seed=42)
                second = simulate_template(template, PARAMS, rules, seed=42)
                self.assertEqual(first, second)


class VerdictHonestyTests(unittest.TestCase):
    def test_unsupported_rule_fails_jump_in_arena(self):
        result = simulate_template("arena", PARAMS, _rules("jump"))
        self.assertEqual(result["results"][0]["status"], "fail")
        self.assertEqual(result["results"][0]["reason"],
                         "template arena does not implement jump")
        self.assertEqual(result["passed"], 0)
        self.assertEqual(result["fidelity"], 0.0)

    def test_unsupported_lap_and_grow_fail_outside_their_templates(self):
        for template, category in [("arena", "lap"), ("snake", "lap"),
                                   ("racer", "grow"), ("platformer", "grow"),
                                   ("racer", "jump"), ("snake", "jump")]:
            with self.subTest(template=template, category=category):
                result = simulate_template(template, PARAMS, _rules(category))
                self.assertEqual(result["results"][0]["status"], "fail")
                self.assertIn(f"template {template} does not implement {category}",
                              result["results"][0]["reason"])

    def test_win_pending_when_target_unreachable_huge(self):
        params = dict(PARAMS, collect_target=100000)
        result = simulate_template("arena", params, _rules("win", "collect"))
        by_id = _by_id(result)
        self.assertEqual(by_id["r-win"]["status"], "pending")
        self.assertIn("of 100000 collectibles", by_id["r-win"]["reason"])
        self.assertEqual(by_id["r-collect"]["status"], "pass")
        self.assertNotEqual(result["outcome"], "win")

    def test_timer_pending_without_timer_and_pass_with_timer(self):
        no_timer = {k: v for k, v in PARAMS.items() if k != "timer_seconds"}
        result = simulate_template("snake", no_timer, _rules("timer"))
        self.assertEqual(result["results"][0]["status"], "pending")
        self.assertEqual(result["results"][0]["reason"], "no timer in spec")

        zero_timer = simulate_template("snake", dict(PARAMS, timer_seconds=0),
                                       _rules("timer"))
        self.assertEqual(zero_timer["results"][0]["status"], "pending")

        with_timer = simulate_template("snake", PARAMS, _rules("timer"))
        self.assertEqual(with_timer["results"][0]["status"], "pass")

    def test_multiplayer_pass_arena_racer_pending_platformer_snake(self):
        for template in ("arena", "racer"):
            result = simulate_template(template, PARAMS, _rules("multiplayer"))
            self.assertEqual(result["results"][0]["status"], "pass", template)
        for template in ("platformer", "snake"):
            result = simulate_template(template, PARAMS, _rules("multiplayer"))
            self.assertEqual(result["results"][0]["status"], "pending", template)

    def test_multiplayer_pending_when_spec_mode_is_solo(self):
        result = simulate_template("arena", dict(PARAMS, mode="solo"),
                                   _rules("multiplayer"))
        self.assertEqual(result["results"][0]["status"], "pending")

    def test_unknown_category_is_pending_not_guessed(self):
        result = simulate_template("arena", PARAMS,
                                   [{"id": "x1", "category": "teleport"}])
        self.assertEqual(result["results"][0]["status"], "pending")
        self.assertIn("unknown category teleport", result["results"][0]["reason"])

    def test_enemy_pending_when_no_enemies_in_spec(self):
        result = simulate_template("arena", dict(PARAMS, enemy_count=0),
                                   _rules("enemy", "win"))
        by_id = _by_id(result)
        self.assertEqual(by_id["r-enemy"]["status"], "pending")
        self.assertEqual(by_id["r-enemy"]["reason"], "no enemies in spec")
        self.assertEqual(by_id["r-win"]["status"], "pass")

    def test_rule_ids_preserved_from_id_and_rule_id(self):
        rules = [{"id": "alpha", "category": "movement"},
                 {"rule_id": "beta", "category": "collect"},
                 {"category": "score"}]
        result = simulate_template("arena", PARAMS, rules)
        self.assertEqual([r["rule_id"] for r in result["results"]],
                         ["alpha", "beta", "r3"])

    def test_category_inferred_from_rule_text(self):
        rules = [{"id": "a", "text": "Player can jump over gaps"},
                 {"id": "b", "text": "Collecting a coin adds a point"},
                 {"id": "c", "text": "Crossing the line after checkpoints increments the lap"}]
        result = simulate_template("platformer", PARAMS, rules)
        by_id = _by_id(result)
        self.assertEqual(by_id["a"]["status"], "pass")    # jump, platformer
        self.assertEqual(by_id["b"]["status"], "pass")    # collect
        self.assertEqual(by_id["c"]["status"], "fail")    # lap not in platformer


class FidelityTests(unittest.TestCase):
    def test_fidelity_math_matches_verifier(self):
        # movement pass, collect pass, jump fail (arena), teleport pending
        rules = _rules("movement", "collect", "jump") + [
            {"id": "r-x", "category": "teleport"}]
        result = simulate_template("arena", PARAMS, rules)
        self.assertEqual([r["status"] for r in result["results"]],
                         ["pass", "pass", "fail", "pending"])
        self.assertEqual(result["passed"], 2)
        self.assertEqual(result["total"], 4)
        self.assertEqual(result["fidelity"], 62.5)
        self.assertEqual(result["fidelity"], fidelity_score(result["results"]))

    def test_empty_rules_zero_fidelity_but_sim_still_runs(self):
        result = simulate_template("racer", PARAMS, [])
        self.assertEqual(result["total"], 0)
        self.assertEqual(result["passed"], 0)
        self.assertEqual(result["fidelity"], 0.0)
        self.assertEqual(result["results"], [])
        self.assertGreater(result["ticks"], 0)
        self.assertGreater(result["bot_score"], 0)


class ParamsInfluenceTests(unittest.TestCase):
    def test_speed_zero_bot_does_not_move_or_score(self):
        result = simulate_template("snake", dict(PARAMS, speed=0),
                                   _rules("movement", "collect", "win"))
        self.assertTrue(all(r["status"] == "pending" for r in result["results"]))
        self.assertEqual(result["bot_score"], 0)
        self.assertEqual(result["outcome"], "stalled")

    def test_higher_speed_finishes_in_fewer_ticks(self):
        slow = simulate_template("racer", dict(PARAMS, speed=0.5), _rules("win"))
        fast = simulate_template("racer", dict(PARAMS, speed=2), _rules("win"))
        self.assertEqual(slow["outcome"], "win")
        self.assertEqual(fast["outcome"], "win")
        self.assertLess(fast["ticks"], slow["ticks"])

    def test_short_timer_times_out_before_win(self):
        result = simulate_template("platformer", dict(PARAMS, timer_seconds=2),
                                   _rules("win", "timer"))
        by_id = _by_id(result)
        self.assertEqual(result["outcome"], "timeout")
        self.assertEqual(result["ticks"], 20)
        self.assertEqual(by_id["r-win"]["status"], "pending")
        self.assertEqual(by_id["r-timer"]["status"], "pass")

    def test_small_collect_target_wins(self):
        result = simulate_template("snake", dict(PARAMS, collect_target=1),
                                   _rules("win"))
        self.assertEqual(result["outcome"], "win")
        self.assertEqual(result["results"][0]["status"], "pass")


class BadInputTests(unittest.TestCase):
    def test_bad_params_never_crash(self):
        bad_param_sets = [
            None,
            "junk",
            42,
            {"speed": "fast", "enemy_count": None, "collect_target": "many",
             "lives": -5, "timer_seconds": math.inf, "mode": 123},
            {"speed": math.nan, "enemy_count": 10 ** 9,
             "collect_target": -3, "lives": 0, "timer_seconds": -10},
            {"speed": 10 ** 6, "enemy_count": "2", "collect_target": "3",
             "lives": "2", "timer_seconds": "30"},
        ]
        for params in bad_param_sets:
            with self.subTest(params=repr(params)):
                result = simulate_template("arena", params, _rules("movement", "win"))
                self.assertEqual(result["total"], 2)
                self.assertIsInstance(result["bot_score"], int)
                self.assertGreaterEqual(result["ticks"], 0)

    def test_bad_rules_never_crash(self):
        for rules in [None, "collect coins", 42, [None, 7, {"nope": True},
                                                   {"id": "ok", "category": "movement"}]]:
            with self.subTest(rules=repr(rules)):
                result = simulate_template("arena", PARAMS, rules)
                self.assertEqual(result["total"], len(result["results"]))
                for entry in result["results"]:
                    self.assertIn(entry["status"], {"pass", "fail", "pending"})
        mixed = simulate_template("arena", PARAMS,
                                  [None, {"id": "ok", "category": "movement"}])
        self.assertEqual(mixed["results"][0]["status"], "pending")
        self.assertEqual(mixed["results"][1]["status"], "pass")

    def test_bad_template_and_seed_never_crash(self):
        result = simulate_template("puzzle", PARAMS, _rules("movement"), seed="abc")
        self.assertEqual(result["outcome"], "unsupported template")
        self.assertEqual(result["results"][0]["status"], "pending")
        self.assertEqual(result["seed"], 7)
        self.assertEqual(simulate_template(None, None, None, seed=None)["total"], 0)


class VerifyRevivalTests(unittest.TestCase):
    def test_string_template(self):
        result = verify_revival("snake", PARAMS, _rules("grow", "win"))
        self.assertEqual(result["template"], "snake")
        self.assertEqual(result["passed"], 2)

    def test_spec_dict_with_nested_params_and_rules(self):
        spec = {"template": "racer", "params": dict(PARAMS),
                "rules": _rules("lap", "multiplayer", "jump")}
        result = verify_revival(spec)
        self.assertEqual(result["template"], "racer")
        by_id = _by_id(result)
        self.assertEqual(by_id["r-lap"]["status"], "pass")
        self.assertEqual(by_id["r-multiplayer"]["status"], "pass")
        self.assertEqual(by_id["r-jump"]["status"], "fail")

    def test_spec_dict_genre_and_top_level_params_explicit_override(self):
        spec = {"genre": "arena", "collect_target": 100000,
                "timer_seconds": 60, "rules": _rules("win")}
        pending = verify_revival(spec)
        self.assertEqual(pending["results"][0]["status"], "pending")
        overridden = verify_revival(spec, params={"collect_target": 2})
        self.assertEqual(overridden["results"][0]["status"], "pass")
        self.assertEqual(overridden["outcome"], "win")


if __name__ == "__main__":
    unittest.main()
