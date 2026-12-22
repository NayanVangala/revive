"""Safe, composable mechanics DSL for Revive (phase 2).

A revival is described as a small declarative *config*: a template plus a
list of mechanic modules drawn from the fixed :data:`MODULES` registry.
There is no ``eval`` and no user code anywhere in this module -- text and
rule descriptions are only ever matched against keyword tuples, module
params are only ever numbers clamped to per-module ranges, and the
simulation is an abstract, deterministic tick model of each module.

Public API:

* :data:`MODULES` -- ``id -> {label, description, keywords, params,
  default_params}`` for the 15 supported mechanic modules.
* :data:`PRESETS` -- ``template -> [module id, ...]`` base modules that
  are always composed in for that template.
* :data:`UNSUPPORTED` -- ``name -> keywords`` for mechanics Revive
  honestly cannot build; they are reported by name, never silently
  dropped or faked.
* :func:`compose_mechanics` -- text + template + params + rules -> config.
* :func:`validate_config` -- clean any junk config into a safe config;
  never raises.
* :func:`simulate_mechanics` -- seeded abstract simulation of a config
  against rules, with per-rule verdicts and a fidelity score.
* :func:`module_chips` -- small UI-ready chip dicts for a config/sim.

Config shape::

    {"version": 1, "template": "arena",
     "modules": [{"id": "collect", "label": "Collect",
                  "params": {"target": 10, "points_each": 10}}, ...],
     "params": {speed/gravity/enemy_count/collect_target/lives/
                timer_seconds/mode/palette, clamped},
     "unsupported": ["crafting", ...], "palette": "lime"}

Rule verdicts in :func:`simulate_mechanics`: a rule whose text maps to a
module in the config passes when the simulation actually exercised that
module (and fails / stays pending when the module's params made it
impossible or unexercised, e.g. a boss with no shoot module); a rule
naming an unsupported mechanic fails by name; a rule mapping to a module
that is not composed fails naming that module; a rule that maps to
nothing is ``pending`` -- the sim does not guess. Fidelity is
pass=1, pending=0.5, fail=0, as a percentage rounded to 2dp.
"""

from __future__ import annotations

import math
import random
import re
from typing import Any

from revive.spec import clamp_params
from revive.verifier import fidelity_score

__all__ = [
    "MODULES",
    "PRESETS",
    "TEMPLATES",
    "UNSUPPORTED",
    "compose_mechanics",
    "module_chips",
    "simulate_mechanics",
    "validate_config",
]

TEMPLATES = ("arena", "platformer", "racer", "snake")

_TEMPLATE_ALIASES = {
    "arena": "arena",
    "platformer": "platformer",
    "platform": "platformer",
    "racer": "racer",
    "racing": "racer",
    "race": "racer",
    "kart": "racer",
    "snake": "snake",
}

_MAX_MODULES = 10
# Bounds for untrusted config input: only the first entries are even
# looked at, unsupported names are canonical-only, capped in count and
# length, so junk can neither bloat the stored config nor slow us down.
_MAX_UNSUPPORTED = 10
_MAX_UNSUPPORTED_NAME = 40
_MAX_INPUT_ENTRIES = 50
_TICKS_PER_SECOND = 10


def _module(label, description, keywords, params):
    return {
        "label": label,
        "description": description,
        "keywords": tuple(keywords),
        "params": dict(params),
        "default_params": dict(params),
    }


# id -> module definition. Compose slot order is _COMPOSE_PRIORITY below.
MODULES: dict[str, dict[str, Any]] = {
    "collect": _module(
        "Collect",
        "Pick up coins, gems, or orbs to reach a collect target.",
        ("collect", "collects", "collecting", "coin", "coins", "gem",
         "gems", "orb", "orbs", "pickup", "pickups", "pick up",
         "gather", "grab", "collectible", "collectibles"),
        {"target": 10, "points_each": 10},
    ),
    "avoid": _module(
        "Avoid",
        "Dodge obstacles and incoming threats to stay alive.",
        ("avoid", "avoids", "avoiding", "dodge", "dodges", "dodging",
         "evade", "evades", "obstacle", "obstacles"),
        {"dodge_chance": 0.7, "obstacle_count": 5},
    ),
    "chase": _module(
        "Chase",
        "Enemies chase the player around the playfield.",
        ("chase", "chases", "chasing", "pursue", "pursues", "pursuit",
         "hunt", "hunts", "hunting", "enemy", "enemies"),
        {"enemy_count": 3, "chase_speed": 1.0},
    ),
    "shoot": _module(
        "Shoot",
        "Fire projectiles that damage enemies and bosses.",
        ("shoot", "shoots", "shooting", "fire", "fires", "firing",
         "blast", "blasts", "laser", "lasers", "projectile",
         "projectiles", "gun", "blaster"),
        {"damage": 10, "fire_rate": 2.0, "shots": 12},
    ),
    "jump": _module(
        "Jump",
        "Jump between platforms under gravity.",
        ("jump", "jumps", "jumping", "leap", "leaps", "hop", "hops",
         "hopping", "platform", "platforms", "double jump"),
        {"jump_height": 3.0, "gravity": 0.3},
    ),
    "race": _module(
        "Race",
        "Race laps through checkpoints against the clock or rivals.",
        ("race", "races", "racing", "lap", "laps", "checkpoint",
         "checkpoints", "kart", "karts", "finish line", "circuit"),
        {"laps": 3, "checkpoints": 4, "speed": 1.0},
    ),
    "snake_growth": _module(
        "Snake Growth",
        "Eat food to grow longer; the tail is both score and hazard.",
        ("snake", "grow", "grows", "growing", "growth", "tail",
         "lengthens", "eat food", "eats food"),
        {"start_length": 3, "growth_per_food": 1, "food_count": 10},
    ),
    "timer": _module(
        "Timer",
        "A countdown limits how long the player has to finish.",
        ("timer", "countdown", "time limit", "clock", "seconds left",
         "time runs out", "against the clock"),
        {"seconds": 60},
    ),
    "lives": _module(
        "Lives",
        "The player has a limited number of lives and respawns on a hit.",
        ("lives", "extra life", "respawn", "respawns", "respawning",
         "three lives", "lives left"),
        {"count": 3, "respawn_seconds": 2.0},
    ),
    "combo": _module(
        "Combo",
        "Chain actions quickly to build a score multiplier.",
        ("combo", "combos", "chain", "chains", "streak", "multiplier",
         "combo meter"),
        {"window_seconds": 3.0, "max_multiplier": 4, "chain_target": 5},
    ),
    "powerup": _module(
        "Powerup",
        "Temporary boosts such as speed, shield, or double points.",
        ("powerup", "powerups", "power up", "power ups", "boost",
         "boosts", "shield", "star power"),
        {"duration_seconds": 8.0, "boost": 1.5, "count": 3},
    ),
    "patrol": _module(
        "Patrol",
        "Guards patrol fixed routes; slip past their vision range.",
        ("patrol", "patrols", "patrolling", "guard", "guards",
         "sentry", "sentries", "patrol route"),
        {"patrol_count": 2, "patrol_speed": 1.0, "vision_range": 4.0},
    ),
    "hazards": _module(
        "Hazards",
        "Static dangers such as spikes, lava, and traps damage on touch.",
        ("hazard", "hazards", "spike", "spikes", "lava", "trap",
         "traps", "pit", "pits"),
        {"hazard_count": 4, "damage": 1},
    ),
    "keys_doors": _module(
        "Keys & Doors",
        "Find keys to unlock doors and reach the goal.",
        ("key", "keys", "door", "doors", "locked", "unlock",
         "unlocks", "unlocking"),
        {"keys": 1, "doors": 1},
    ),
    "boss": _module(
        "Boss",
        "A high-health boss that must be defeated to win.",
        ("boss", "bosses", "final boss", "miniboss", "mini boss",
         "boss fight"),
        {"health": 100, "boss_damage": 2, "phases": 1},
    ),
}

# Base modules always composed in per template.
PRESETS: dict[str, list[str]] = {
    "arena": ["collect", "chase", "lives"],
    "platformer": ["jump", "collect", "patrol", "lives"],
    "racer": ["race", "timer", "avoid"],
    "snake": ["snake_growth", "collect", "avoid"],
}

# Order in which keyword-detected (non-preset) modules claim slots under
# the cap. Objective/structural modules come first so a rich spec cannot
# crowd out the win condition (keys/doors, boss, race, ...) with generic
# flavour modules (avoid/chase/powerup/combo/hazards), which fill any
# remaining slots last. Preset modules are always included ahead of
# this ordering, so they are never dropped by the cap.
_COMPOSE_PRIORITY = (
    "keys_doors", "boss", "race", "snake_growth", "shoot", "jump",
    "collect", "timer", "lives", "patrol",
    "avoid", "chase", "powerup", "combo", "hazards",
)

# Mechanics Revive cannot build, by canonical name -> detection keywords.
UNSUPPORTED: dict[str, tuple[str, ...]] = {
    "crafting": ("crafting", "craft", "crafts", "craftable"),
    "inventory": ("inventory", "item bag", "backpack system"),
    "dialogue trees": ("dialogue tree", "dialogue trees", "dialog tree",
                       "dialog trees", "branching dialogue"),
    "trading": ("trading", "trade system", "player trading"),
    "3d world": ("3d world", "3d", "three dimensional",
                 "three-dimensional"),
    "voxel building": ("voxel building", "voxel", "voxels"),
    "physics stacking": ("physics stacking", "stacking physics",
                         "stack objects", "physics objects"),
    "voice chat": ("voice chat", "voice-chat", "talk to other players"),
    "procedural world generation": (
        "procedural world generation", "procedural generation",
        "procedurally generated", "generated world", "infinite world"),
    "card deck building": ("card deck building", "deck building",
                           "deckbuilder", "deck builder",
                           "build a deck"),
}

# module id -> param -> (low, high, is_int). Defaults live in MODULES.
_PARAM_RANGES: dict[str, dict[str, tuple[float, float, bool]]] = {
    "collect": {"target": (1, 50, True), "points_each": (1, 100, True)},
    "avoid": {"dodge_chance": (0.0, 1.0, False),
              "obstacle_count": (0, 20, True)},
    "chase": {"enemy_count": (0, 8, True), "chase_speed": (0.1, 3.0, False)},
    "shoot": {"damage": (1, 100, True), "fire_rate": (0.1, 10.0, False),
              "shots": (1, 100, True)},
    "jump": {"jump_height": (0.5, 10.0, False), "gravity": (0.0, 1.0, False)},
    "race": {"laps": (1, 10, True), "checkpoints": (1, 20, True),
             "speed": (0.5, 2.0, False)},
    "snake_growth": {"start_length": (1, 20, True),
                     "growth_per_food": (1, 5, True),
                     "food_count": (0, 50, True)},
    "timer": {"seconds": (0, 600, True)},
    "lives": {"count": (1, 9, True), "respawn_seconds": (0.0, 10.0, False)},
    "combo": {"window_seconds": (0.5, 10.0, False),
              "max_multiplier": (1, 10, True),
              "chain_target": (2, 50, True)},
    "powerup": {"duration_seconds": (1.0, 60.0, False),
                "boost": (1.0, 3.0, False), "count": (0, 20, True)},
    "patrol": {"patrol_count": (0, 8, True),
               "patrol_speed": (0.1, 3.0, False),
               "vision_range": (1.0, 20.0, False)},
    "hazards": {"hazard_count": (0, 20, True), "damage": (0, 10, True)},
    "keys_doors": {"keys": (0, 10, True), "doors": (0, 10, True)},
    "boss": {"health": (1, 1000, True), "boss_damage": (0, 20, True),
             "phases": (1, 5, True)},
}

# Accepted aliases for module params (global param names included).
_PARAM_ALIASES = {
    "collect": {"collect_target": "target", "collectTarget": "target"},
    "timer": {"timer_seconds": "seconds", "timerSeconds": "seconds"},
    "lives": {"lives": "count"},
    "snake_growth": {"collect_target": "food_count"},
    "patrol": {"enemy_count": "patrol_count"},
}

# Global (template) params that seed module params when not set explicitly.
# Timer only seeds when positive: a global timer_seconds of 0 means "no
# limit set", so the timer module keeps its own 60s default.
def _global_seed(module_id: str, params: dict) -> dict:
    seeds = {
        "collect": {"target": params["collect_target"]},
        "chase": {"enemy_count": params["enemy_count"],
                  "chase_speed": params["speed"]},
        "jump": {"gravity": params["gravity"]},
        "race": {"speed": params["speed"]},
        "snake_growth": {"food_count": params["collect_target"]},
        "lives": {"count": params["lives"]},
        "patrol": {"patrol_count": params["enemy_count"]},
    }
    if module_id == "timer" and params["timer_seconds"] > 0:
        return {"seconds": params["timer_seconds"]}
    return seeds.get(module_id, {})


# --------------------------------------------------------------------------
# Text / rule normalisation helpers
# --------------------------------------------------------------------------

def _normalize_text(value: Any) -> str:
    if value is None:
        return ""
    if not isinstance(value, str):
        value = str(value)
    text = value.lower().replace("_", " ").replace("-", " ")
    return re.sub(r"\s+", " ", text).strip()


def _contains(haystack: str, keywords) -> bool:
    for keyword in keywords:
        needle = _normalize_text(keyword)
        if needle and re.search(r"\b" + re.escape(needle) + r"\b", haystack):
            return True
    return False


# Normalized unsupported name/variant -> canonical name. Exact-match
# lookup only: arbitrary unknown strings (script payloads, long junk)
# are dropped, never stored verbatim.
_UNSUPPORTED_VARIANTS: dict[str, str] = {}
for _canonical, _keywords in UNSUPPORTED.items():
    _UNSUPPORTED_VARIANTS[_normalize_text(_canonical)] = _canonical
    for _keyword in _keywords:
        _UNSUPPORTED_VARIANTS.setdefault(_normalize_text(_keyword),
                                         _canonical)
del _canonical, _keywords, _keyword


def _canonical_unsupported(name: Any):
    """Canonical unsupported name for an exact known variant, else None.

    Length is checked before any normalisation/regex work, so a huge
    junk string costs O(1) to reject.
    """
    if isinstance(name, dict):
        name = name.get("name") or name.get("id")
    if not isinstance(name, str) or len(name) > _MAX_UNSUPPORTED_NAME:
        return None
    return _UNSUPPORTED_VARIANTS.get(_normalize_text(name))


def _rule_entries(rules: Any) -> list[dict]:
    """Normalise rules (dicts / strings / junk) to [{rule_id, text}]."""
    if rules is None:
        return []
    if isinstance(rules, (dict, str)):
        rules = [rules]
    if not isinstance(rules, (list, tuple)):
        return []
    entries = []
    for index, rule in enumerate(rules):
        if isinstance(rule, dict):
            raw_id = rule.get("id", rule.get("rule_id"))
            parts = [rule.get(field) for field in
                     ("text", "description", "title", "name", "category")]
            text = " ".join(str(p) for p in parts if p)
        elif isinstance(rule, str):
            raw_id, text = None, rule
        else:
            raw_id, text = None, ""
        rule_id = str(raw_id).strip() if raw_id is not None else ""
        entries.append({"rule_id": rule_id or f"r{index + 1}",
                        "text": text})
    return entries


def _template(value: Any) -> str:
    if isinstance(value, str):
        return _TEMPLATE_ALIASES.get(value.strip().lower(), "arena")
    return "arena"


def _as_number(value: Any):
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        number = float(value)
    elif isinstance(value, str):
        try:
            number = float(value.strip())
        except ValueError:
            return None
    else:
        return None
    return number if math.isfinite(number) else None


def _clamp_module_params(module_id: str, raw: Any, global_params: dict) -> dict:
    """Known numeric params for a module, clamped; junk -> defaults."""
    supplied: dict[str, Any] = {}
    if isinstance(raw, dict):
        aliases = _PARAM_ALIASES.get(module_id, {})
        for index, (key, value) in enumerate(raw.items()):
            if index >= _MAX_INPUT_ENTRIES:
                break
            canonical = aliases.get(key, key)
            if canonical in _PARAM_RANGES[module_id]:
                supplied[canonical] = value
    merged = {**_global_seed(module_id, global_params), **supplied}
    cleaned = {}
    for key, (low, high, is_int) in _PARAM_RANGES[module_id].items():
        default = MODULES[module_id]["params"][key]
        number = _as_number(merged.get(key))
        if number is None:
            cleaned[key] = default
        elif is_int:
            cleaned[key] = int(min(high, max(low, int(number))))
        else:
            cleaned[key] = float(min(high, max(low, number)))
    return cleaned


def _module_entry(module_id: str, raw_params: Any, global_params: dict) -> dict:
    return {
        "id": module_id,
        "label": MODULES[module_id]["label"],
        "params": _clamp_module_params(module_id, raw_params, global_params),
    }


def _detect_unsupported(haystack: str) -> list[str]:
    return [name for name, keywords in UNSUPPORTED.items()
            if _contains(haystack, keywords)]


# --------------------------------------------------------------------------
# Compose / validate
# --------------------------------------------------------------------------

def compose_mechanics(text, template, params=None, rules=None) -> dict:
    """Compose a mechanics config from free text, a template, and rules.

    Preset base modules for the template are always included first, then
    modules detected by keyword in ``text`` plus the rule texts, in
    objective-first priority order (see ``_COMPOSE_PRIORITY``) so the
    cap drops generic modules before objective/structural ones.
    Deduped and capped at 10. Unsupported
    mechanics mentioned anywhere are reported by name in
    ``unsupported``. ``params`` are clamped via
    :func:`revive.spec.clamp_params` and seed matching module params.
    Never raises on junk input.
    """
    template = _template(template)
    global_params = clamp_params(params if isinstance(params, dict) else {})
    rule_text = " ".join(e["text"] for e in _rule_entries(rules))
    haystack = _normalize_text(f"{text or ''} {rule_text}")

    module_ids: list[str] = []
    for module_id in PRESETS[template]:
        if module_id not in module_ids:
            module_ids.append(module_id)
    # Detected modules claim the remaining slots objective-first; any
    # module missing from the priority list (none today) falls back to
    # registry order after it, keeping the result deterministic.
    detected_order = list(_COMPOSE_PRIORITY) + [
        module_id for module_id in MODULES
        if module_id not in _COMPOSE_PRIORITY]
    for module_id in detected_order:
        if module_id not in module_ids and _contains(
                haystack, MODULES[module_id]["keywords"]):
            module_ids.append(module_id)
    module_ids = module_ids[:_MAX_MODULES]

    return {
        "version": 1,
        "template": template,
        "modules": [_module_entry(m, None, global_params)
                    for m in module_ids],
        "params": global_params,
        "unsupported": _detect_unsupported(haystack),
        "palette": global_params["palette"],
    }


def validate_config(config) -> dict:
    """Clean any config-shaped junk into a safe config; never raises.

    Unknown modules / unsupported entries are kept only when they exactly
    match a known unsupported name or variant, reported by canonical
    name; arbitrary unknown strings are dropped entirely. Input lists
    are truncated to the first 50 entries before processing, unsupported
    is deduped (set) and capped at 10 names of at most 40 chars, module
    params are clamped to their sane ranges (non-numeric values fall
    back to defaults, unknown param keys are dropped), the template
    falls back to ``arena``, modules are deduped and capped at 10, and a
    config with no valid modules gets its template preset.
    """
    if not isinstance(config, dict):
        config = {}
    template = _template(config.get("template"))

    raw_params = config.get("params")
    raw_params = dict(raw_params) if isinstance(raw_params, dict) else {}
    if "palette" not in raw_params and isinstance(config.get("palette"), str):
        raw_params["palette"] = config["palette"]
    global_params = clamp_params(raw_params)

    unsupported: list[str] = []
    unsupported_seen: set[str] = set()

    def add_unsupported(name: Any) -> None:
        if len(unsupported) >= _MAX_UNSUPPORTED:
            return
        canonical = _canonical_unsupported(name)
        if canonical is not None and canonical not in unsupported_seen:
            unsupported_seen.add(canonical)
            unsupported.append(canonical)

    raw_unsupported = config.get("unsupported")
    if isinstance(raw_unsupported, (list, tuple)):
        for name in raw_unsupported[:_MAX_INPUT_ENTRIES]:
            add_unsupported(name)

    modules: list[dict] = []
    seen: set[str] = set()
    raw_modules = config.get("modules")
    if isinstance(raw_modules, (list, tuple)):
        for entry in raw_modules[:_MAX_INPUT_ENTRIES]:
            if isinstance(entry, str):
                if len(entry) > _MAX_UNSUPPORTED_NAME:
                    continue
                module_id, raw = entry.strip().lower(), None
            elif isinstance(entry, dict):
                raw_id = entry.get("id") or entry.get("module") \
                    or entry.get("name")
                if not isinstance(raw_id, str) \
                        or len(raw_id) > _MAX_UNSUPPORTED_NAME:
                    continue
                module_id = raw_id.strip().lower()
                raw = entry.get("params")
            else:
                continue
            if module_id not in MODULES:
                if module_id:
                    add_unsupported(module_id)
                continue
            if module_id in seen:
                continue
            seen.add(module_id)
            modules.append(_module_entry(module_id, raw, global_params))
            if len(modules) >= _MAX_MODULES:
                break
    if not modules:
        modules = [_module_entry(m, None, global_params)
                   for m in PRESETS[template]]

    return {
        "version": 1,
        "template": template,
        "modules": modules,
        "params": global_params,
        "unsupported": unsupported,
        "palette": global_params["palette"],
    }


# --------------------------------------------------------------------------
# Simulation
# --------------------------------------------------------------------------

# Specific modules win over generic ones when mapping a rule to a module:
# "collect keys to unlock doors" is keys_doors, not collect.
_RULE_MODULE_ORDER = (
    "keys_doors", "snake_growth", "boss", "shoot", "race", "jump",
    "powerup", "combo", "timer", "lives", "patrol", "hazards",
    "chase", "avoid", "collect",
)


def _seed(value: Any) -> int:
    number = _as_number(value)
    return 7 if number is None else int(number)


def simulate_mechanics(config, rules, seed=7) -> dict:
    """Deterministically simulate a config's modules against ``rules``.

    Each module is mirrored in abstract ticks (collect reaches its
    target unless the timer makes that impossible, shoot damage is
    applied to boss health, keys are collected before doors open, race
    checkpoints/laps complete, the snake grows, the timer expires,
    patrols/hazards are avoided at least sometimes, ...). The same
    config, rules, and seed always produce identical output.
    """
    config = validate_config(config)
    params = config["params"]
    modules = {m["id"]: m for m in config["modules"]}
    rng = random.Random(_seed(seed))

    def mp(module_id, key):
        return modules[module_id]["params"][key]

    # Cross-module quantities, computed up front so log order can simply
    # follow config order.
    timer_seconds = mp("timer", "seconds") if "timer" in modules \
        else params["timer_seconds"]
    timer_ticks = timer_seconds * _TICKS_PER_SECOND
    shoot_damage = mp("shoot", "damage") * mp("shoot", "shots") \
        if "shoot" in modules else 0
    threats = [m for m in ("chase", "patrol", "hazards") if m in modules]

    module_results: dict[str, dict] = {}
    log: list[str] = []
    ticks = 0
    bot_score = 0

    def record(module_id, status, detail, spent, score=0):
        nonlocal ticks, bot_score
        ticks += max(1, int(spent))
        bot_score += int(score)
        module_results[module_id] = {"status": status, "detail": detail}
        log.append(f"tick {ticks}: {module_id} {status} - {detail}")

    for entry in config["modules"]:
        module_id = entry["id"]
        p = entry["params"]
        jitter = rng.randint(0, 5)

        if module_id == "collect":
            needed = math.ceil(p["target"] * 4 / params["speed"])
            if timer_ticks and needed > timer_ticks:
                got = max(0, int(timer_ticks * params["speed"] // 4))
                record(module_id, "fail",
                       f"bot collected {got} of {p['target']} before the "
                       f"{timer_seconds}s timer expired",
                       timer_ticks, got * p["points_each"])
            else:
                record(module_id, "pass",
                       f"bot collected all {p['target']} collectibles",
                       needed + jitter, p["target"] * p["points_each"])
        elif module_id == "avoid":
            if p["obstacle_count"] == 0:
                record(module_id, "pending",
                       "no obstacles configured to avoid", 1)
            elif p["dodge_chance"] <= 0:
                record(module_id, "fail",
                       f"bot dodged 0 of {p['obstacle_count']} obstacles "
                       f"(dodge_chance is 0)", p["obstacle_count"] * 6)
            else:
                dodged = max(1, round(p["obstacle_count"]
                                      * p["dodge_chance"]))
                dodged = min(p["obstacle_count"], dodged)
                record(module_id, "pass",
                       f"bot dodged {dodged} of {p['obstacle_count']} "
                       f"obstacles", p["obstacle_count"] * 6 + jitter,
                       dodged * 5)
        elif module_id == "chase":
            if p["enemy_count"] == 0:
                record(module_id, "pending",
                       "no enemies configured to chase the bot", 1)
            else:
                record(module_id, "pass",
                       f"{p['enemy_count']} enemies chased the bot at "
                       f"speed {p['chase_speed']:g} and it stayed ahead",
                       30 + p["enemy_count"] * 8 + jitter,
                       p["enemy_count"] * 10)
        elif module_id == "shoot":
            record(module_id, "pass",
                   f"bot fired {p['shots']} shots for {shoot_damage} "
                   f"total damage at {p['fire_rate']:g} shots/s",
                   math.ceil(p["shots"] / p["fire_rate"]
                             * _TICKS_PER_SECOND) + jitter,
                   p["shots"] * 5)
        elif module_id == "jump":
            height = p["jump_height"] * (1 - p["gravity"] / 2)
            record(module_id, "pass",
                   f"bot jumped {height:.1f} units high under gravity "
                   f"{p['gravity']:g} and cleared the gaps",
                   24 + jitter, 20)
        elif module_id == "race":
            needed = math.ceil(p["laps"] * p["checkpoints"] * 15
                               / p["speed"])
            total_checks = p["laps"] * p["checkpoints"]
            if timer_ticks and needed > timer_ticks:
                done = max(0, int(timer_ticks * p["speed"] // 15))
                record(module_id, "fail",
                       f"bot cleared {done} of {total_checks} checkpoints "
                       f"before the {timer_seconds}s timer expired",
                       timer_ticks, done * 25)
            else:
                record(module_id, "pass",
                       f"bot finished {p['laps']} laps through "
                       f"{total_checks} checkpoints",
                       needed + jitter, total_checks * 25 + 100)
        elif module_id == "snake_growth":
            if p["food_count"] == 0:
                record(module_id, "pending",
                       "no food configured for the snake to eat", 1)
            else:
                final = p["start_length"] \
                    + p["food_count"] * p["growth_per_food"]
                record(module_id, "pass",
                       f"snake ate {p['food_count']} food and grew from "
                       f"length {p['start_length']} to {final}",
                       p["food_count"] * 7 + jitter, final * 10)
        elif module_id == "timer":
            if p["seconds"] <= 0:
                record(module_id, "pending",
                       "timer is set to 0 seconds, so nothing expires", 1)
            else:
                record(module_id, "pass",
                       f"countdown ran and expired after {p['seconds']}s",
                       p["seconds"] * _TICKS_PER_SECOND, 0)
        elif module_id == "lives":
            hits = (1 if threats else 0) + (
                1 if "hazards" in modules
                and mp("hazards", "hazard_count") >= 8 else 0)
            remaining = p["count"] - hits
            if remaining > 0:
                record(module_id, "pass",
                       f"bot took {hits} hit(s) and respawned with "
                       f"{remaining} of {p['count']} lives left",
                       10 + hits * math.ceil(
                           p["respawn_seconds"] * _TICKS_PER_SECOND),
                       remaining * 15)
            else:
                record(module_id, "fail",
                       f"bot took {hits} hit(s) and ran out of its "
                       f"{p['count']} lives", 10 + hits * 10, 0)
        elif module_id == "combo":
            if p["window_seconds"] < 1:
                record(module_id, "pending",
                       f"combo window of {p['window_seconds']:g}s is too "
                       f"short for the bot to chain actions", 8)
            else:
                chain = max(3, p["chain_target"] - rng.randint(0, 1))
                multiplier = min(p["max_multiplier"], 1 + chain // 3)
                record(module_id, "pass",
                       f"bot chained a {chain}-hit combo for a "
                       f"x{multiplier} multiplier",
                       chain * 5 + jitter, chain * multiplier * 5)
        elif module_id == "powerup":
            if p["count"] == 0:
                record(module_id, "pending",
                       "no powerups configured to pick up", 1)
            else:
                record(module_id, "pass",
                       f"bot picked up a powerup: x{p['boost']:g} boost "
                       f"for {p['duration_seconds']:g}s",
                       12 + jitter, 30 * p["count"])
        elif module_id == "patrol":
            if p["patrol_count"] == 0:
                record(module_id, "pending",
                       "no patrols configured to slip past", 1)
            else:
                encounters = p["patrol_count"] * 2
                avoided = max(1, encounters - rng.randint(0, encounters - 1))
                record(module_id, "pass",
                       f"bot slipped past {avoided} of {encounters} "
                       f"patrol encounters (vision range "
                       f"{p['vision_range']:g})",
                       encounters * 9 + jitter, avoided * 10)
        elif module_id == "hazards":
            if p["hazard_count"] == 0:
                record(module_id, "pending",
                       "no hazards configured to avoid", 1)
            else:
                avoided = max(1, p["hazard_count"]
                              - rng.randint(0, p["hazard_count"] - 1))
                record(module_id, "pass",
                       f"bot avoided {avoided} of {p['hazard_count']} "
                       f"hazards ({p['damage']} damage each)",
                       p["hazard_count"] * 6 + jitter, avoided * 5)
        elif module_id == "keys_doors":
            if p["doors"] == 0:
                record(module_id, "pending",
                       "no doors configured to unlock", 1)
            elif p["keys"] < p["doors"]:
                record(module_id, "fail",
                       f"bot found {p['keys']} key(s) for {p['doors']} "
                       f"locked doors and stayed locked out",
                       20 + p["keys"] * 10, p["keys"] * 25)
            else:
                record(module_id, "pass",
                       f"bot collected {p['keys']} key(s) before "
                       f"unlocking {p['doors']} door(s)",
                       20 + p["doors"] * 15 + jitter, p["doors"] * 50)
        elif module_id == "boss":
            if "shoot" not in modules:
                record(module_id, "fail",
                       f"boss kept all {p['health']} health: no shoot "
                       f"module to damage it", 30, 0)
            elif shoot_damage >= p["health"]:
                record(module_id, "pass",
                       f"shoot damage {shoot_damage} defeated the boss "
                       f"({p['health']} health, {p['phases']} phase(s))",
                       40 + p["phases"] * 10 + jitter, 500)
            else:
                record(module_id, "pending",
                       f"shoot damage {shoot_damage} only reduced boss "
                       f"health from {p['health']} to "
                       f"{p['health'] - shoot_damage}",
                       40 + jitter, shoot_damage)
        else:  # pragma: no cover - validate_config filters unknown ids
            record(module_id, "pending", "module not simulated", 1)

    results = []
    for rule in _rule_entries(rules):
        haystack = _normalize_text(rule["text"])
        unsupported = _detect_unsupported(haystack)
        if unsupported:
            name = unsupported[0]
            results.append({
                "rule_id": rule["rule_id"], "status": "fail",
                "reason": f"unsupported mechanic: {name} is not "
                          f"implemented by Revive",
                "module": None,
            })
            continue
        mapped = next(
            (m for m in _RULE_MODULE_ORDER
             if _contains(haystack, MODULES[m]["keywords"])), None)
        if mapped is None:
            results.append({
                "rule_id": rule["rule_id"], "status": "pending",
                "reason": "no mechanic module maps to this rule",
                "module": None,
            })
        elif mapped not in modules:
            results.append({
                "rule_id": rule["rule_id"], "status": "fail",
                "reason": f"module {mapped} is not in this config",
                "module": mapped,
            })
        else:
            outcome = module_results[mapped]
            results.append({
                "rule_id": rule["rule_id"], "status": outcome["status"],
                "reason": outcome["detail"], "module": mapped,
            })

    passed = sum(1 for r in results if r["status"] == "pass")
    any_fail = any(r["status"] == "fail"
                   for r in module_results.values())
    any_pass = any(r["status"] == "pass"
                   for r in module_results.values())
    outcome = "lose" if any_fail else "win" if any_pass else "pending"

    return {
        "results": results,
        "fidelity": fidelity_score(results),
        "passed": passed,
        "total": len(results),
        "bot_score": bot_score,
        "outcome": outcome,
        "log": log,
        "module_results": module_results,
        "ticks": ticks,
    }


def module_chips(config, sim=None) -> list[dict]:
    """UI-ready chips: one per module, plus one per unsupported mechanic.

    Each chip is ``{id, label, status, detail}``. With a ``sim`` result
    the status/detail come from its ``module_results``; without one the
    status is ``"ready"`` and the detail is the module description.
    Unsupported mechanics get ``id: None`` and status ``"unsupported"``.
    """
    config = validate_config(config)
    module_results = sim.get("module_results") if isinstance(sim, dict) \
        else None
    if not isinstance(module_results, dict):
        module_results = {}
    chips = []
    for entry in config["modules"]:
        result = module_results.get(entry["id"])
        if isinstance(result, dict):
            chips.append({
                "id": entry["id"], "label": entry["label"],
                "status": result.get("status", "pending"),
                "detail": result.get("detail", ""),
            })
        else:
            chips.append({
                "id": entry["id"], "label": entry["label"],
                "status": "ready",
                "detail": MODULES[entry["id"]]["description"],
            })
    for name in config["unsupported"]:
        chips.append({
            "id": None, "label": name, "status": "unsupported",
            "detail": f"{name} is not implemented by Revive",
        })
    return chips
