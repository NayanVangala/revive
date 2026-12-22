"""Tests for revive.mechanics: compose / validate / simulate / chips."""

import time
import unittest

from revive.mechanics import (
    MODULES,
    PRESETS,
    UNSUPPORTED,
    compose_mechanics,
    module_chips,
    simulate_mechanics,
    validate_config,
)


def _ids(config):
    return [m["id"] for m in config["modules"]]


def _rules(*texts):
    return [{"id": f"r{i + 1}", "text": text}
            for i, text in enumerate(texts)]


class RegistryTests(unittest.TestCase):
    def test_at_least_twelve_modules_with_required_shape(self):
        self.assertGreaterEqual(len(MODULES), 12)
        for required in ("collect", "avoid", "chase", "shoot", "jump",
                         "race", "snake_growth", "timer", "lives",
                         "combo", "powerup", "patrol", "hazards",
                         "keys_doors", "boss"):
            self.assertIn(required, MODULES)
        for module_id, definition in MODULES.items():
            with self.subTest(module=module_id):
                self.assertTrue(definition["label"])
                self.assertTrue(definition["description"])
                self.assertIsInstance(definition["keywords"], tuple)
                self.assertTrue(definition["keywords"])
                self.assertIsInstance(definition["params"], dict)
                self.assertTrue(definition["params"])
                self.assertEqual(definition["params"],
                                 definition["default_params"])

    def test_presets_cover_each_template_with_known_modules(self):
        self.assertEqual(set(PRESETS),
                         {"arena", "platformer", "racer", "snake"})
        for template, module_ids in PRESETS.items():
            with self.subTest(template=template):
                self.assertTrue(module_ids)
                for module_id in module_ids:
                    self.assertIn(module_id, MODULES)
        self.assertIn("collect", PRESETS["arena"])
        self.assertIn("chase", PRESETS["arena"])
        self.assertIn("jump", PRESETS["platformer"])
        self.assertIn("patrol", PRESETS["platformer"])
        self.assertIn("race", PRESETS["racer"])
        self.assertIn("timer", PRESETS["racer"])
        self.assertIn("snake_growth", PRESETS["snake"])


class ComposeTests(unittest.TestCase):
    def test_compose_each_preset_from_plain_text(self):
        cases = {
            "arena": "collect orbs while enemies chase you",
            "platformer": "jump across platforms and collect coins",
            "racer": "race laps through checkpoints against the clock",
            "snake": "the snake eats food and grows a longer tail",
        }
        for template, text in cases.items():
            with self.subTest(template=template):
                config = compose_mechanics(text, template)
                self.assertEqual(config["version"], 1)
                self.assertEqual(config["template"], template)
                # Preset base modules always present, first, deduped.
                self.assertEqual(_ids(config)[:len(PRESETS[template])],
                                 PRESETS[template])
                self.assertEqual(len(_ids(config)),
                                 len(set(_ids(config))))
                for entry in config["modules"]:
                    self.assertEqual(entry["label"],
                                     MODULES[entry["id"]]["label"])
                    self.assertIsInstance(entry["params"], dict)
                self.assertEqual(config["palette"],
                                 config["params"]["palette"])
                self.assertEqual(config["unsupported"], [])

    def test_at_least_eight_modules_detectable_from_text(self):
        text = (
            "collect coins, dodge obstacles, enemies chase you, shoot "
            "lasers, jump platforms, race laps, snake grows its tail, "
            "countdown timer, three lives and respawn, combo streak "
            "multiplier, powerup boost, guards patrol, spikes and lava "
            "hazards, find keys to unlock doors, defeat the final boss"
        )
        # Cap is 10, so detect in two halves to see every module.
        first = compose_mechanics(text, "arena")
        self.assertLessEqual(len(first["modules"]), 10)
        detected = set()
        for chunk in (text.split(", ")[:8], text.split(", ")[8:]):
            detected.update(_ids(compose_mechanics(", ".join(chunk),
                                                   "arena")))
        self.assertGreaterEqual(len(detected), 8)
        self.assertTrue(
            {"shoot", "jump", "race", "combo", "powerup", "patrol",
             "hazards", "keys_doors", "boss"} <= detected)

    def test_rich_spec_keeps_objective_modules_under_cap(self):
        # Regression: capping in MODULES order dropped keys_doors and
        # boss (last in the registry) from rich specs. Objective /
        # structural modules must claim slots before generic ones.
        text = (
            "platformer: collect 8 gems, avoid patrol robots while "
            "enemies chase you, jump across platforms, grab the key "
            "and open the door, shoot the boss and drain its health "
            "bar, chain a combo multiplier, grab a powerup shield, "
            "dodge spikes, beat the timer at 90 seconds, 3 lives"
        )
        config = compose_mechanics(text, "platformer")
        ids = _ids(config)
        self.assertLessEqual(len(ids), 10)
        # Preset modules stay included, first.
        self.assertEqual(ids[:len(PRESETS["platformer"])],
                         PRESETS["platformer"])
        self.assertIn("keys_doors", ids)
        self.assertIn("boss", ids)
        self.assertIn("shoot", ids)
        self.assertIn("timer", ids)
        # Deterministic: same input, same order.
        self.assertEqual(ids, _ids(compose_mechanics(text, "platformer")))

    def test_modules_detected_from_rule_texts_too(self):
        config = compose_mechanics(
            "a quiet game", "arena",
            rules=_rules("Player can jump", "Shoot the boss"))
        self.assertIn("jump", _ids(config))
        self.assertIn("shoot", _ids(config))
        self.assertIn("boss", _ids(config))

    def test_params_clamped_and_seed_module_params(self):
        config = compose_mechanics(
            "collect coins against the countdown", "arena",
            params={"speed": 99, "collect_target": 25, "lives": 5,
                    "timer_seconds": 45, "palette": "cyan",
                    "mode": "coop"})
        self.assertEqual(config["params"]["speed"], 2.0)
        self.assertEqual(config["palette"], "cyan")
        by_id = {m["id"]: m for m in config["modules"]}
        self.assertEqual(by_id["collect"]["params"]["target"], 25)
        self.assertEqual(by_id["lives"]["params"]["count"], 5)
        self.assertEqual(by_id["timer"]["params"]["seconds"], 45)

    def test_unsupported_detected_by_name(self):
        config = compose_mechanics(
            "collect coins, crafting gear, an inventory, dialogue "
            "trees, trading, a 3d world, voxel building, physics "
            "stacking, voice chat, procedural world generation and "
            "card deck building",
            "arena")
        for name in ("crafting", "inventory", "dialogue trees",
                     "trading", "3d world", "voxel building",
                     "physics stacking", "voice chat",
                     "procedural world generation",
                     "card deck building"):
            self.assertIn(name, config["unsupported"])
            self.assertIn(name, UNSUPPORTED)

    def test_compose_junk_never_raises(self):
        for text, template, params, rules in (
                (None, None, None, None), (42, "nope", "junk", "junk"),
                ("", "", {}, []), (["x"], 7, {"speed": "fast"}, [None, 3])):
            config = compose_mechanics(text, template, params=params,
                                       rules=rules)
            self.assertEqual(config["template"], "arena")
            self.assertEqual(_ids(config)[:3], PRESETS["arena"])


class ValidateTests(unittest.TestCase):
    def test_validate_junk_falls_back_to_arena_preset(self):
        for junk in (None, 42, "nope", [], {"modules": "junk"},
                     {"template": "spaceship", "modules": [None, 3, {}]}):
            config = validate_config(junk)
            self.assertEqual(config["version"], 1)
            self.assertEqual(config["template"], "arena")
            self.assertEqual(_ids(config), PRESETS["arena"])

    def test_unknown_modules_moved_to_unsupported(self):
        config = validate_config({
            "template": "platformer",
            "modules": ["jump", {"id": "teleport"}, "crafting",
                        {"id": "jump"}, {"name": "collect"}],
            "unsupported": ["voice chat", "voice chat"],
        })
        self.assertEqual(_ids(config), ["jump", "collect"])
        # Known unsupported kept by canonical name; arbitrary unknown
        # strings are dropped entirely, never stored verbatim.
        self.assertNotIn("teleport", config["unsupported"])
        self.assertIn("crafting", config["unsupported"])
        self.assertEqual(config["unsupported"].count("voice chat"), 1)

    def test_unsupported_variants_canonicalize(self):
        config = validate_config({
            "template": "arena",
            "modules": ["collect", "dialogue_tree", {"id": "deckbuilder"},
                        "3D", "voice-chat", "craft"],
            "unsupported": ["inventory", "voxel", "dialog trees"],
        })
        self.assertEqual(
            set(config["unsupported"]),
            {"dialogue trees", "card deck building", "3d world",
             "voice chat", "crafting", "inventory", "voxel building"})
        self.assertTrue(all(name in UNSUPPORTED
                            for name in config["unsupported"]))

    def test_massive_junk_is_fast_and_bounded(self):
        junk_modules = [f"junk-module-{i}" for i in range(5000)]
        junk_unsupported = [f"junk-unsupported-{i}" for i in range(5000)]
        start = time.perf_counter()
        config = validate_config({
            "template": "arena",
            "modules": ["crafting", "voice chat"] + junk_modules,
            "unsupported": junk_unsupported + list(UNSUPPORTED),
        })
        elapsed = time.perf_counter() - start
        self.assertLess(elapsed, 1.0)
        self.assertLessEqual(len(config["unsupported"]), 10)
        self.assertTrue(all(name in UNSUPPORTED
                            for name in config["unsupported"]))
        self.assertTrue(all(len(name) <= 40
                            for name in config["unsupported"]))
        # No valid modules in the bounded prefix: preset fallback.
        self.assertEqual(_ids(config), PRESETS["arena"])

    def test_script_strings_dropped(self):
        payload = "<script>alert(1)</script>"
        config = validate_config({
            "template": "arena",
            "modules": ["collect", payload, {"id": payload},
                        {"id": "crafting<script>"}],
            "unsupported": [payload, "crafting<script>alert(1)</script>",
                            {"name": payload}, "crafting"],
        })
        self.assertEqual(config["unsupported"], ["crafting"])
        self.assertNotIn("script", repr(config))

    def test_long_names_dropped_safely(self):
        long_name = "x" * 10000
        config = validate_config({
            "template": "arena",
            "modules": ["collect", long_name, {"id": long_name},
                        "crafting" + "x" * 100, "a" * 41],
            "unsupported": [long_name, "crafting" + " " * 100,
                            "b" * 41, "trading"],
        })
        self.assertEqual(_ids(config), ["collect"])
        self.assertEqual(config["unsupported"], ["trading"])
        self.assertTrue(all(len(name) <= 40
                            for name in config["unsupported"]))

    def test_input_lists_truncated_before_processing(self):
        # Entries past the first 50 are never processed, valid or not.
        config = validate_config({
            "template": "arena",
            "modules": [f"junk-{i}" for i in range(50)] + ["jump"],
            "unsupported": [f"junk-{i}" for i in range(50)] + ["crafting"],
        })
        self.assertNotIn("jump", _ids(config))
        self.assertEqual(config["unsupported"], [])

    def test_module_params_clamped_and_junk_dropped(self):
        config = validate_config({
            "template": "arena",
            "modules": [
                {"id": "collect",
                 "params": {"target": 9999, "points_each": "lots",
                            "evil": "eval(1)"}},
                {"id": "boss", "params": {"health": -5}},
                {"id": "avoid", "params": {"dodge_chance": 7}},
                {"id": "lives", "params": {"count": True}},
            ],
            "params": {"speed": 0.01, "palette": "neon"},
        })
        by_id = {m["id"]: m for m in config["modules"]}
        self.assertEqual(by_id["collect"]["params"]["target"], 50)
        self.assertEqual(by_id["collect"]["params"]["points_each"],
                         MODULES["collect"]["params"]["points_each"])
        self.assertNotIn("evil", by_id["collect"]["params"])
        self.assertEqual(by_id["boss"]["params"]["health"], 1)
        self.assertEqual(by_id["avoid"]["params"]["dodge_chance"], 1.0)
        self.assertEqual(by_id["lives"]["params"]["count"],
                         MODULES["lives"]["params"]["count"])
        self.assertEqual(config["params"]["speed"], 0.5)
        self.assertEqual(config["palette"], "lime")

    def test_validate_caps_modules_at_ten_and_is_idempotent(self):
        config = validate_config(
            {"template": "arena", "modules": list(MODULES)})
        self.assertEqual(len(config["modules"]), 10)
        composed = compose_mechanics("shoot the boss, jump, combo",
                                     "platformer",
                                     params={"collect_target": 7})
        self.assertEqual(validate_config(composed), composed)


class SimulateTests(unittest.TestCase):
    def test_simulate_shape_and_all_preset_rules_pass(self):
        config = compose_mechanics("collect orbs, enemies chase you",
                                   "arena")
        sim = simulate_mechanics(config, _rules(
            "Collect orbs to score", "Enemies chase the player",
            "Player has lives and can respawn"))
        self.assertEqual(sim["total"], 3)
        self.assertEqual(sim["passed"], 3)
        self.assertEqual(sim["fidelity"], 100.0)
        self.assertEqual(sim["outcome"], "win")
        self.assertGreater(sim["bot_score"], 0)
        self.assertGreater(sim["ticks"], 0)
        self.assertTrue(all(isinstance(line, str) for line in sim["log"]))
        self.assertEqual(set(sim["module_results"]), set(_ids(config)))
        for result in sim["results"]:
            self.assertEqual(set(result),
                             {"rule_id", "status", "reason", "module"})
            self.assertEqual(result["status"], "pass")
            self.assertTrue(result["reason"])

    def test_deterministic_same_seed(self):
        config = compose_mechanics(
            "guards patrol past spikes, combo powerup, shoot the boss",
            "platformer")
        rules = _rules("Guards patrol", "Avoid spikes", "Shoot the boss")
        first = simulate_mechanics(config, rules, seed=7)
        second = simulate_mechanics(config, rules, seed=7)
        self.assertEqual(first, second)
        self.assertEqual(first, simulate_mechanics(config, rules))

    def test_unsupported_rule_fails_by_name(self):
        config = compose_mechanics("collect coins with crafting", "arena")
        sim = simulate_mechanics(config, _rules(
            "Collect coins", "Crafting weapons from ore",
            "Something entirely unmapped happens"))
        by_id = {r["rule_id"]: r for r in sim["results"]}
        self.assertEqual(by_id["r1"]["status"], "pass")
        self.assertEqual(by_id["r2"]["status"], "fail")
        self.assertIn("crafting", by_id["r2"]["reason"])
        self.assertEqual(by_id["r3"]["status"], "pending")
        self.assertIsNone(by_id["r3"]["module"])
        # pass=1, pending=0.5, fail=0 over 3 rules.
        self.assertEqual(sim["fidelity"], 50.0)
        self.assertEqual(sim["passed"], 1)

    def test_mapped_module_absent_fails_by_name(self):
        config = compose_mechanics("collect orbs", "arena")
        sim = simulate_mechanics(config, _rules("Player can jump"))
        self.assertEqual(sim["results"][0]["status"], "fail")
        self.assertEqual(sim["results"][0]["module"], "jump")
        self.assertIn("jump", sim["results"][0]["reason"])

    def test_boss_needs_shoot_and_shoot_defeats_boss(self):
        rules = _rules("Shoot projectiles", "Defeat the final boss")
        with_shoot = compose_mechanics("shoot the final boss", "arena")
        sim = simulate_mechanics(with_shoot, rules)
        self.assertEqual([r["status"] for r in sim["results"]],
                         ["pass", "pass"])
        self.assertEqual(sim["module_results"]["boss"]["status"], "pass")
        self.assertIn("defeated the boss",
                      sim["module_results"]["boss"]["detail"])

        boss_only = validate_config(
            {"template": "arena", "modules": ["boss"]})
        sim = simulate_mechanics(boss_only, _rules("Defeat the boss"))
        self.assertEqual(sim["results"][0]["status"], "fail")
        self.assertIn("no shoot module", sim["results"][0]["reason"])
        self.assertEqual(sim["outcome"], "lose")

        weak = validate_config({"template": "arena", "modules": [
            {"id": "shoot", "params": {"damage": 1, "shots": 1}},
            {"id": "boss", "params": {"health": 500}}]})
        sim = simulate_mechanics(weak, _rules("Defeat the boss"))
        self.assertEqual(sim["results"][0]["status"], "pending")
        self.assertIn("reduced boss health", sim["results"][0]["reason"])

    def test_keys_before_doors_and_locked_out(self):
        config = compose_mechanics("find keys to unlock doors",
                                   "platformer")
        sim = simulate_mechanics(
            config, _rules("Collect keys to unlock doors"))
        self.assertEqual(sim["results"][0]["module"], "keys_doors")
        self.assertEqual(sim["results"][0]["status"], "pass")
        self.assertIn("before unlocking", sim["results"][0]["reason"])

        locked = validate_config({"template": "arena", "modules": [
            {"id": "keys_doors", "params": {"keys": 1, "doors": 3}}]})
        sim = simulate_mechanics(locked, _rules("Unlock every door"))
        self.assertEqual(sim["results"][0]["status"], "fail")
        self.assertIn("locked out", sim["results"][0]["reason"])

    def test_race_checkpoints_and_timer_expiry(self):
        config = compose_mechanics(
            "race laps through checkpoints against the countdown",
            "racer", params={"timer_seconds": 90})
        sim = simulate_mechanics(config, _rules(
            "Race laps through checkpoints", "Countdown timer runs out"))
        self.assertEqual([r["status"] for r in sim["results"]],
                         ["pass", "pass"])
        self.assertIn("checkpoints", sim["results"][0]["reason"])
        self.assertIn("expired after 90s", sim["results"][1]["reason"])

        too_slow = validate_config({"template": "racer", "modules": [
            {"id": "race", "params": {"laps": 10, "checkpoints": 20}},
            {"id": "timer", "params": {"seconds": 5}}]})
        sim = simulate_mechanics(too_slow, _rules("Finish every lap"))
        self.assertEqual(sim["results"][0]["status"], "fail")

    def test_snake_grows(self):
        config = compose_mechanics("snake eats food and grows", "snake")
        sim = simulate_mechanics(config, _rules(
            "Snake grows a longer tail", "Collect food"))
        self.assertEqual(sim["results"][0]["module"], "snake_growth")
        self.assertEqual(sim["results"][0]["status"], "pass")
        self.assertIn("grew from length 3", sim["results"][0]["reason"])
        self.assertEqual(sim["outcome"], "win")

    def test_impossible_collect_under_short_timer_fails(self):
        config = validate_config({"template": "arena", "modules": [
            {"id": "collect", "params": {"target": 50}},
            {"id": "timer", "params": {"seconds": 1}}]})
        sim = simulate_mechanics(config, _rules("Collect 50 coins"))
        self.assertEqual(sim["results"][0]["status"], "fail")
        self.assertIn("of 50", sim["results"][0]["reason"])
        self.assertEqual(sim["outcome"], "lose")

    def test_simulate_junk_never_raises(self):
        for config, rules, seed in ((None, None, None),
                                    ("junk", "junk", "junk"),
                                    ({}, [None, 3, {}], True)):
            sim = simulate_mechanics(config, rules, seed=seed)
            self.assertIn("fidelity", sim)
            self.assertGreater(sim["ticks"], 0)
        empty = simulate_mechanics(compose_mechanics("", "arena"), [])
        self.assertEqual(empty["total"], 0)
        self.assertEqual(empty["fidelity"], 0.0)


class ChipTests(unittest.TestCase):
    def test_module_chips_ready_then_simulated_plus_unsupported(self):
        config = compose_mechanics("collect coins, crafting", "arena")
        chips = module_chips(config)
        self.assertEqual([c["id"] for c in chips[:3]], PRESETS["arena"])
        self.assertTrue(all(c["status"] == "ready" for c in chips[:3]))
        self.assertEqual(chips[-1]["label"], "crafting")
        self.assertEqual(chips[-1]["status"], "unsupported")
        self.assertIsNone(chips[-1]["id"])

        sim = simulate_mechanics(config, _rules("Collect coins"))
        chips = module_chips(config, sim)
        collect = next(c for c in chips if c["id"] == "collect")
        self.assertEqual(collect["status"], "pass")
        self.assertIn("collected", collect["detail"])


if __name__ == "__main__":
    unittest.main()
