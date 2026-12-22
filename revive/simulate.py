"""Deterministic bot simulation and honest rule verification for Revive.

A seeded bot actually plays a simplified version of each template, tick by
tick, and rule verdicts are derived from what that simulation exercised:

* ``arena``      -- grid chase: bot hunts orbs, dodges chasing enemies,
  rival bots fill the room. No jump, lap, or grow mechanic exists.
* ``platformer`` -- run/jump physics across gaps and platforms, collecting
  coins, patrolling enemies. Single-player: no lap, grow, or multiplayer.
* ``racer``      -- checkpoint circuit: pickups at checkpoints, laps on a
  full loop, track hazards, rival karts. No jump or grow mechanic.
* ``snake``      -- grid snake that eats and grows, hazards to avoid.
  Single-player: no jump, lap, or multiplayer.

Verdict honesty rules:

* A rule passes only if its category is in :data:`SUPPORTED` for the
  template *and* the simulation actually exercised it (e.g. ``win`` passes
  only when the bot reached ``collect_target``; ``timer`` only when the
  spec carries a positive ``timer_seconds``).
* A known category the template definitively does not implement fails,
  with reason ``"template X does not implement Y"``. The one exception is
  ``multiplayer`` on the single-player templates (platformer/snake): the
  sim simply never opens a room there, so that verdict is ``pending``
  rather than a claimed failure.
* An unknown category is ``pending`` -- the sim cannot verify what it does
  not understand, and must not guess.
* A supported category the bot did not reach is ``pending`` with the
  concrete shortfall (e.g. ``"bot reached 3 of 100000 collectibles"``).

Params (``speed``, ``enemy_count``, ``collect_target``, ``lives``,
``timer_seconds``, ``mode``) genuinely influence the sim and are clamped
defensively. Bad params, bad rules, and bad seeds never raise: they fall
back to defaults, become ``pending`` verdicts, or are normalised.
"""

from __future__ import annotations

import heapq
import math
import random
import re
from typing import Any

from revive.verifier import fidelity_score

__all__ = ["SUPPORTED", "simulate_template", "verify_revival"]

# Template -> rule categories that template genuinely implements.
SUPPORTED: dict[str, set[str]] = {
    "arena": {"movement", "collect", "enemy", "score", "win", "multiplayer", "timer"},
    "platformer": {"movement", "jump", "collect", "enemy", "score", "win", "timer"},
    "racer": {"movement", "lap", "collect", "enemy", "score", "win", "timer", "multiplayer"},
    "snake": {"movement", "collect", "grow", "enemy", "score", "win", "timer"},
}

_KNOWN_CATEGORIES = set().union(*SUPPORTED.values())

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

_CATEGORY_SYNONYMS = {
    "move": "movement",
    "moving": "movement",
    "controls": "movement",
    "control": "movement",
    "wasd": "movement",
    "steering": "movement",
    "jumping": "jump",
    "double_jump": "jump",
    "collectible": "collect",
    "collectibles": "collect",
    "coin": "collect",
    "coins": "collect",
    "orb": "collect",
    "orbs": "collect",
    "pickup": "collect",
    "pickups": "collect",
    "item": "collect",
    "items": "collect",
    "enemies": "enemy",
    "hazard": "enemy",
    "hazards": "enemy",
    "opponent": "enemy",
    "opponents": "enemy",
    "boss": "enemy",
    "scoring": "score",
    "points": "score",
    "point": "score",
    "tag": "score",
    "winning": "win",
    "victory": "win",
    "goal": "win",
    "complete": "win",
    "completion": "win",
    "multi_player": "multiplayer",
    "online": "multiplayer",
    "coop": "multiplayer",
    "co_op": "multiplayer",
    "versus": "multiplayer",
    "vs": "multiplayer",
    "room": "multiplayer",
    "rooms": "multiplayer",
    "time": "timer",
    "time_limit": "timer",
    "countdown": "timer",
    "clock": "timer",
    "laps": "lap",
    "checkpoint": "lap",
    "checkpoints": "lap",
    "growing": "grow",
    "growth": "grow",
    "length": "grow",
    "eat": "grow",
    "eating": "grow",
}

# Keyword inference, in priority order, for rules with no explicit category.
_INFERENCE = [
    ("multiplayer", r"multiplayer|multi-player|online|co-?op|versus|\bvs\b|room|lobby|other players?"),
    ("timer", r"timer|countdown|time limit|clock|seconds? (?:left|remaining)"),
    ("lap", r"\blaps?\b|checkpoint|finish line|crossing the line"),
    ("grow", r"\bgrow|growing|gets? longer|length increases|eating|eats?\b"),
    ("jump", r"\bjump|jumping|leap|hop\b"),
    ("win", r"\bwin|winning|victory|goal|gate opens|complet|reaching \d+"),
    ("collect", r"collect|coin|orb|pick ?up|gather|grab"),
    ("enemy", r"enemy|enemies|hazard|opponent|boss|patrol|chase"),
    ("score", r"score|scoring|points?|tags?\b"),
    ("movement", r"move|movement|walk|run|drive|steer|accelerat|speed"),
]

_TICKS_PER_SECOND = 10
_BASE_MAX_TICKS = 600
_HARD_MAX_TICKS = 900


# --------------------------------------------------------------------------
# Defensive parsing helpers
# --------------------------------------------------------------------------

def _normalize_template(value: Any) -> str:
    if isinstance(value, str):
        key = value.strip().lower().replace("-", "_").replace(" ", "_")
        return _TEMPLATE_ALIASES.get(key, key)
    return ""


def _normalize_seed(value: Any) -> int:
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, int):
        return value
    if isinstance(value, float) and math.isfinite(value):
        return int(value)
    if isinstance(value, str):
        try:
            return int(value.strip())
        except ValueError:
            return 7
    return 7


def _as_float(value: Any, default: float) -> float:
    if isinstance(value, bool) or value is None:
        return default
    try:
        number = float(value)  # accepts numeric strings
    except (TypeError, ValueError):
        return default
    if not math.isfinite(number):  # NaN / inf fall back, never propagate
        return default
    return number


def _clamp(value: float, low: float, high: float) -> float:
    return max(low, min(high, value))


def _first(params: dict[str, Any], *keys: str) -> Any:
    for key in keys:
        if key in params and params[key] is not None:
            return params[key]
    return None


def _parse_params(template: str, params: Any) -> dict[str, Any]:
    """Normalise/clamp params. Missing timer means *no timer* (0), so a
    timer rule honestly stays pending; other fields get playable defaults."""
    raw = params if isinstance(params, dict) else {}

    speed = _clamp(_as_float(_first(raw, "speed", "player_speed", "move_speed"), 1.0), 0.0, 4.0)
    enemy_count = int(_clamp(_as_float(_first(raw, "enemy_count", "enemies", "enemyCount"), 2.0), 0, 20))
    # Preserve a huge target in verdict reasons (clamped only at 1e6) so
    # "bot reached X of Y" reports the spec's real ask.
    collect_target = int(_clamp(_as_float(
        _first(raw, "collect_target", "target", "win_score", "collectibles"), 5.0), 1, 1_000_000))
    lives = int(_clamp(_as_float(_first(raw, "lives", "life", "health"), 3.0), 1, 10))
    timer_seconds = _clamp(_as_float(
        _first(raw, "timer_seconds", "timer", "time_limit_seconds", "time_limit"), 0.0), 0.0, 3600.0)

    mode_value = _first(raw, "mode", "game_mode")
    if mode_value is None and raw.get("multiplayer"):
        mode_value = "multiplayer"
    mode = str(mode_value).strip().lower().replace("-", "_").replace(" ", "_") if mode_value else ""

    # Rival bots/rooms only exist in the multiplayer templates. An explicit
    # solo mode opens no room, so a multiplayer rule stays pending there.
    rivals = 0
    if template in ("arena", "racer"):
        if mode in ("solo", "single", "singleplayer", "single_player", "offline"):
            rivals = 0
        elif mode in ("multiplayer", "coop", "co_op", "versus", "online", "bots", "room"):
            rivals = 3
        else:
            rivals = 2

    if timer_seconds > 0:
        max_ticks = min(_HARD_MAX_TICKS, max(1, math.ceil(timer_seconds * _TICKS_PER_SECOND)))
    else:
        max_ticks = _BASE_MAX_TICKS

    return {
        "speed": speed,
        "enemy_count": enemy_count,
        "collect_target": collect_target,
        "lives": lives,
        "timer_seconds": timer_seconds,
        "mode": mode,
        "rivals": rivals,
        "max_ticks": max_ticks,
    }


def _rule_category(rule: dict[str, Any]) -> str:
    """Explicit category wins; otherwise infer from text/check/id; else ''."""
    explicit = _first(rule, "category", "kind", "type", "rule_type", "mechanic")
    if explicit is not None and str(explicit).strip():
        key = str(explicit).strip().lower().replace("-", "_").replace(" ", "_")
        return _CATEGORY_SYNONYMS.get(key, key)
    haystack = " ".join(
        str(rule.get(field) or "")
        for field in ("text", "description", "title", "name", "check", "id", "rule_id")
    ).lower()
    for category, pattern in _INFERENCE:
        if re.search(pattern, haystack):
            return category
    return ""


def _normalize_rules(rules: Any) -> list[dict[str, Any]]:
    """Return [{rule_id, category}] preserving input order and ids.

    Non-dict entries become pending verdicts rather than crashing or
    silently shrinking the fidelity denominator.
    """
    if rules is None:
        raw_list: list[Any] = []
    elif isinstance(rules, dict):
        if isinstance(rules.get("rules"), (list, tuple)):
            raw_list = list(rules["rules"])
        elif any(k in rules for k in ("id", "rule_id", "category", "text", "description")):
            raw_list = [rules]
        else:  # mapping of id -> rule
            raw_list = [
                dict(value, id=key) if isinstance(value, dict) else value
                for key, value in rules.items()
            ]
    elif isinstance(rules, (list, tuple)):
        raw_list = list(rules)
    elif isinstance(rules, str):
        raw_list = [rules]
    else:
        try:
            raw_list = list(rules)
        except TypeError:
            raw_list = [rules]

    normalized = []
    for index, entry in enumerate(raw_list):
        if isinstance(entry, dict):
            rule_id = entry.get("id", entry.get("rule_id"))
            normalized.append({
                "rule_id": str(rule_id) if rule_id is not None and str(rule_id) else f"r{index + 1}",
                "category": _rule_category(entry),
            })
        elif isinstance(entry, str) and entry.strip():
            normalized.append({
                "rule_id": f"r{index + 1}",
                "category": _rule_category({"text": entry}),
            })
        else:
            normalized.append({"rule_id": f"r{index + 1}", "category": ""})
    return normalized


# --------------------------------------------------------------------------
# Simulation core. Each template runs a real tick loop; stats feed verdicts.
# --------------------------------------------------------------------------

def _new_stats(p: dict[str, Any]) -> dict[str, Any]:
    return {
        "ticks": 0,
        "collected": 0,
        "distance": 0.0,
        "jumps": 0,
        "laps": 0,
        "checkpoints": 0,
        "encounters": 0,
        "hits": 0,
        "lives_left": p["lives"],
        "initial_length": 3,
        "final_length": 3,
        "rival_moves": 0,
        "rivals": p["rivals"],
    }


def _manhattan(a: tuple[int, int], b: tuple[int, int]) -> int:
    return abs(a[0] - b[0]) + abs(a[1] - b[1])


def _greedy_step(
    pos: tuple[int, int],
    target: tuple[int, int],
    width: int,
    height: int,
    hazards: list[tuple[int, int]],
    rng: random.Random,
    blocked: set[tuple[int, int]] | None = None,
) -> tuple[int, int]:
    """First step of a Dijkstra path to target.

    Hazard cells are impassable (unless the target itself is one) and
    hazard-adjacent cells cost extra, so the bot routes around danger
    instead of freezing or orbiting a guarded collectible. Falls back to
    a greedy neighbour when no path exists (e.g. snake boxed by its body).
    """
    if pos == target:
        return pos
    blocked = blocked or set()
    hazard_set = set(hazards)

    def step_cost(cell: tuple[int, int]) -> float:
        cost = 1.0
        for hazard in hazards:
            dist = _manhattan(cell, hazard)
            if dist == 1:
                cost += 2.0
            elif dist == 2:
                cost += 0.5
        return cost

    dist: dict[tuple[int, int], float] = {pos: 0.0}
    prev: dict[tuple[int, int], tuple[int, int]] = {}
    heap: list[tuple[float, int, tuple[int, int]]] = [(0.0, 0, pos)]
    counter = 0
    while heap:
        cost_so_far, _, cell = heapq.heappop(heap)
        if cost_so_far > dist.get(cell, math.inf):
            continue
        if cell == target:
            break
        for dx, dy in ((1, 0), (-1, 0), (0, 1), (0, -1)):
            nxt = (cell[0] + dx, cell[1] + dy)
            if not (0 <= nxt[0] < width and 0 <= nxt[1] < height):
                continue
            if nxt in blocked or (nxt in hazard_set and nxt != target):
                continue
            new_cost = cost_so_far + step_cost(nxt)
            if new_cost < dist.get(nxt, math.inf):
                dist[nxt] = new_cost
                prev[nxt] = cell
                counter += 1
                heapq.heappush(heap, (new_cost, counter, nxt))

    if target in prev:
        cell = target
        while prev[cell] != pos:
            cell = prev[cell]
        return cell

    # No path: greedy neighbour (staying put is penalised, never free).
    candidates = [pos]
    for dx, dy in ((1, 0), (-1, 0), (0, 1), (0, -1)):
        nxt = (pos[0] + dx, pos[1] + dy)
        if 0 <= nxt[0] < width and 0 <= nxt[1] < height and nxt not in blocked:
            candidates.append(nxt)

    def fallback_cost(cell: tuple[int, int]) -> tuple[float, float]:
        penalty = 3.0 if cell == pos else 0.0
        for hazard in hazards:
            d = _manhattan(cell, hazard)
            if d == 0:
                penalty += 100.0
            elif d == 1:
                penalty += 4.0
        return (_manhattan(cell, target) + penalty, rng.random())

    return min(candidates, key=fallback_cost)


def _sim_arena(p: dict[str, Any], rng: random.Random) -> dict[str, Any]:
    width, height = 16, 12
    stats = _new_stats(p)
    bot = (width // 2, height // 2)

    def spawn_orb() -> tuple[int, int]:
        for _ in range(50):
            cell = (rng.randrange(width), rng.randrange(height))
            if cell != bot:
                return cell
        return (0, 0)

    orb = spawn_orb()
    enemies: list[tuple[int, int]] = []
    for i in range(p["enemy_count"]):
        if i == 0:
            # One enemy guards the first orb, so avoidance is exercised.
            enemies.append((min(width - 1, orb[0] + 1), orb[1]))
        else:
            enemies.append((rng.randrange(width), rng.randrange(height)))
    rivals = [(1, 1), (width - 2, 1), (1, height - 2)][: p["rivals"]]

    move_budget = 0.0
    invulnerable_until = -1
    last_encounter = -100
    for tick in range(1, p["max_ticks"] + 1):
        stats["ticks"] = tick
        # Rival bots wander/chase in the room (multiplayer presence).
        rivals = [
            _greedy_step(r, orb if tick % 2 else (rng.randrange(width), rng.randrange(height)),
                         width, height, [], rng)
            for r in rivals
        ]
        stats["rival_moves"] += len(rivals)
        # Enemy 0 guards the orb (moves to its guard post, then holds it,
        # so collecting means coming within encounter range). The rest
        # chase at half bot speed, stepping -- never teleporting.
        moved_enemies = []
        for i, enemy in enumerate(enemies):
            if i == 0:
                guard_post = (min(width - 1, orb[0] + 1), orb[1])
                moved_enemies.append(_greedy_step(enemy, guard_post, width, height, [], rng))
            elif tick % 2 == 0:
                moved_enemies.append(_greedy_step(enemy, bot, width, height, [], rng))
            else:
                moved_enemies.append(enemy)
        enemies = moved_enemies

        move_budget += p["speed"]
        steps = int(move_budget)
        move_budget -= steps
        for _ in range(steps):
            nxt = _greedy_step(bot, orb, width, height, enemies, rng)
            if nxt != bot:
                stats["distance"] += 1
                bot = nxt
            if bot == orb:
                stats["collected"] += 1
                orb = spawn_orb()

        if enemies and min(_manhattan(bot, e) for e in enemies) <= 2:
            if tick - last_encounter >= 5:
                stats["encounters"] += 1
                last_encounter = tick
            if bot in enemies and tick > invulnerable_until:
                stats["hits"] += 1
                stats["lives_left"] -= 1
                invulnerable_until = tick + 20
                bot = (width // 2, height // 2)
                if stats["lives_left"] <= 0:
                    break
        if stats["collected"] >= p["collect_target"]:
            break
    return stats


def _sim_platformer(p: dict[str, Any], rng: random.Random) -> dict[str, Any]:
    stats = _new_stats(p)
    x = y = vy = 0.0
    grounded = True
    # First coin floats high, forcing a genuine jump early.
    coin_x, coin_y = 6.0, 1.6
    enemies = [10.0 + 9.0 * i for i in range(p["enemy_count"])]  # patrol x
    enemy_dir = [1.0] * len(enemies)
    invulnerable_until = -1
    last_encounter = -100

    for tick in range(1, p["max_ticks"] + 1):
        stats["ticks"] = tick
        dx = 0.35 * p["speed"]
        gap_ahead = int(x + 1.2) % 16 in (10, 11)
        coin_high_ahead = coin_y > y + 0.6 and 0 < coin_x - x < 3.0
        enemy_ahead = any(0 < e - x < 2.5 for e in enemies)
        if grounded and dx > 0 and (gap_ahead or coin_high_ahead or enemy_ahead):
            vy = 0.85
            grounded = False
            stats["jumps"] += 1
        if not grounded:
            y += vy
            vy -= 0.12
            over_gap = int(x) % 16 in (10, 11)
            if y <= 0.0 and not over_gap:
                y, vy, grounded = 0.0, 0.0, True
            elif y < -2.0:  # fell in a gap
                stats["hits"] += 1
                stats["lives_left"] -= 1
                x, y, vy, grounded = x + 2.0, 0.0, 0.0, True
                if stats["lives_left"] <= 0:
                    break
        x += dx
        stats["distance"] += dx

        if abs(x - coin_x) < 0.9 and abs(y - coin_y) < 1.3:
            stats["collected"] += 1
            coin_x = x + rng.uniform(5.0, 8.0)
            coin_y = rng.choice([0.5, 1.6, 2.0])
        elif x > coin_x + 2.0:  # missed coin: next one spawns ahead
            coin_x = x + rng.uniform(5.0, 8.0)
            coin_y = rng.choice([0.5, 1.6, 2.0])

        for i in range(len(enemies)):
            enemies[i] += 0.15 * enemy_dir[i]
            if rng.random() < 0.05:
                enemy_dir[i] *= -1
            if enemies[i] < x - 6.0:  # respawn ahead so patrols keep coming
                enemies[i] = x + rng.uniform(10.0, 16.0)
        if enemies and min(abs(x - e) for e in enemies) <= 2.0 and y <= 2.0:
            if tick - last_encounter >= 5:
                stats["encounters"] += 1
                last_encounter = tick
            if (min(abs(x - e) for e in enemies) < 0.5 and y < 0.5
                    and tick > invulnerable_until):
                stats["hits"] += 1
                stats["lives_left"] -= 1
                invulnerable_until = tick + 20
                x = max(0.0, x - 2.0)
                if stats["lives_left"] <= 0:
                    break
        if stats["collected"] >= p["collect_target"] and stats["jumps"] > 0:
            break
    return stats


def _sim_racer(p: dict[str, Any], rng: random.Random) -> dict[str, Any]:
    stats = _new_stats(p)
    checkpoints = [(2, 2), (8, 2), (14, 2), (20, 2), (20, 8),
                   (20, 14), (14, 14), (8, 14), (2, 14), (2, 8)]
    width, height = 23, 17
    bot = checkpoints[0]
    next_idx = 1
    hazards = []
    hazard_anchors = []
    for i in range(p["enemy_count"]):
        anchor = checkpoints[(i * 3 + 2) % len(checkpoints)]
        post = (min(width - 1, anchor[0] + 1), anchor[1])
        hazard_anchors.append(post)
        hazards.append(post)
    rivals = [checkpoints[0]] * p["rivals"]
    rival_next = [1] * p["rivals"]
    move_budget = 0.0
    invulnerable_until = -1
    last_encounter = -100

    for tick in range(1, p["max_ticks"] + 1):
        stats["ticks"] = tick
        # Rival karts circulate at half pace.
        if tick % 2 == 0:
            for i in range(len(rivals)):
                rivals[i] = _greedy_step(rivals[i], checkpoints[rival_next[i]],
                                         width, height, [], rng)
                if rivals[i] == checkpoints[rival_next[i]]:
                    rival_next[i] = (rival_next[i] + 1) % len(checkpoints)
            stats["rival_moves"] += len(rivals)
        # Hazards patrol around their checkpoint anchor instead of
        # wandering off, so driving the circuit means encountering them.
        hazards = [
            _greedy_step(h, anchor, width, height, [], rng)
            if _manhattan(h, anchor) > 1
            else (max(0, min(width - 1, h[0] + rng.choice([-1, 0, 1]))),
                  max(0, min(height - 1, h[1] + rng.choice([-1, 0, 1]))))
            if rng.random() < 0.3 else h
            for h, anchor in zip(hazards, hazard_anchors)
        ]

        move_budget += p["speed"]
        steps = int(move_budget)
        move_budget -= steps
        for _ in range(steps):
            nxt = _greedy_step(bot, checkpoints[next_idx], width, height, hazards, rng)
            if nxt != bot:
                stats["distance"] += 1
                bot = nxt
            if bot == checkpoints[next_idx]:
                stats["checkpoints"] += 1
                stats["collected"] += 1  # pickup at each checkpoint
                next_idx += 1
                if next_idx >= len(checkpoints):
                    next_idx = 0
                if next_idx == 1 and stats["checkpoints"] >= len(checkpoints):
                    stats["laps"] += 1

        near = hazards + rivals
        if near and min(_manhattan(bot, c) for c in near) <= 2:
            if hazards and min(_manhattan(bot, h) for h in hazards) <= 2 \
                    and tick - last_encounter >= 5:
                stats["encounters"] += 1
                last_encounter = tick
            if bot in hazards and tick > invulnerable_until:
                stats["hits"] += 1
                stats["lives_left"] -= 1
                invulnerable_until = tick + 20
                bot = checkpoints[(next_idx - 1) % len(checkpoints)]
                if stats["lives_left"] <= 0:
                    break
        # Keep driving until a full lap is exercised, even past the
        # collect target, so lap verdicts are earned not assumed.
        if stats["collected"] >= p["collect_target"] and stats["laps"] >= 1:
            break
    return stats


def _sim_snake(p: dict[str, Any], rng: random.Random) -> dict[str, Any]:
    width, height = 18, 14
    stats = _new_stats(p)
    body: list[tuple[int, int]] = [(5, 7), (4, 7), (3, 7)]
    stats["initial_length"] = len(body)
    food = (9, 7)  # first food straight ahead: eat + grow exercised early
    hazards: list[tuple[int, int]] = []
    for i in range(p["enemy_count"]):
        if i == 0:
            hazards.append((food[0] + 2, food[1]))
        else:
            hazards.append((rng.randrange(width), rng.randrange(height)))

    def spawn_food() -> tuple[int, int]:
        for _ in range(50):
            cell = (rng.randrange(width), rng.randrange(height))
            if cell not in body and cell not in hazards:
                return cell
        return (0, 0)

    move_budget = 0.0
    invulnerable_until = -1
    last_encounter = -100
    for tick in range(1, p["max_ticks"] + 1):
        stats["ticks"] = tick
        # Hazard 0 guards the food from two cells away; eating means
        # coming within encounter range. Others drift slowly.
        guard_post = (min(width - 1, food[0] + 2), food[1])
        hazards = [
            _greedy_step(h, guard_post, width, height, [], rng) if i == 0
            else (max(0, min(width - 1, h[0] + rng.choice([-1, 0, 1]))),
                  max(0, min(height - 1, h[1] + rng.choice([-1, 0, 1]))))
            if rng.random() < 0.3 else h
            for i, h in enumerate(hazards)
        ]
        move_budget += p["speed"]
        steps = int(move_budget)
        move_budget -= steps
        eliminated = False
        for _ in range(steps):
            head = _greedy_step(body[0], food, width, height, hazards, rng,
                                blocked=set(body[1:]))
            if head == body[0]:
                continue  # boxed in this tick; no movement faked
            stats["distance"] += 1
            if head in hazards and tick > invulnerable_until:
                stats["hits"] += 1
                stats["lives_left"] -= 1
                invulnerable_until = tick + 20
                if stats["lives_left"] <= 0:
                    eliminated = True
                    break
            body.insert(0, head)
            if head == food:
                stats["collected"] += 1  # tail kept: snake grows
                food = spawn_food()
            else:
                body.pop()
        stats["final_length"] = len(body)
        if hazards and min(_manhattan(body[0], h) for h in hazards) <= 2 \
                and tick - last_encounter >= 5:
            stats["encounters"] += 1
            last_encounter = tick
        if eliminated:
            break
        if stats["collected"] >= p["collect_target"]:
            break
    stats["final_length"] = len(body)
    return stats


_SIMULATORS = {
    "arena": _sim_arena,
    "platformer": _sim_platformer,
    "racer": _sim_racer,
    "snake": _sim_snake,
}


# --------------------------------------------------------------------------
# Verdicts
# --------------------------------------------------------------------------

def _exercised(category: str, stats: dict[str, Any], p: dict[str, Any], bot_score: int) -> bool:
    return {
        "movement": stats["distance"] > 0,
        "jump": stats["jumps"] > 0,
        "collect": stats["collected"] > 0,
        "enemy": stats["encounters"] > 0,
        "score": bot_score > 0,
        "win": stats["collected"] >= p["collect_target"],
        "timer": p["timer_seconds"] > 0 and stats["ticks"] > 0,
        "multiplayer": stats["rivals"] > 0 and stats["rival_moves"] > 0,
        "lap": stats["laps"] > 0,
        "grow": stats["final_length"] > stats["initial_length"],
    }.get(category, False)


def _pass_reason(category: str, stats: dict[str, Any], p: dict[str, Any], bot_score: int) -> str:
    timer = p["timer_seconds"]
    timer_text = f"{timer:g}" if isinstance(timer, float) else str(timer)
    return {
        "movement": f"bot moved {stats['distance']:g} cells over {stats['ticks']} ticks",
        "jump": f"bot jumped {stats['jumps']} times in the platformer sim",
        "collect": f"bot collected {stats['collected']} collectibles",
        "enemy": (f"bot encountered enemies {stats['encounters']} times "
                  f"and took {stats['hits']} hits"),
        "score": f"bot scored {bot_score} points",
        "win": f"bot reached {stats['collected']} of {p['collect_target']} collectibles",
        "timer": f"timer of {timer_text}s ran for {stats['ticks']} ticks",
        "multiplayer": f"{stats['rivals']} rival bots shared the room for {stats['ticks']} ticks",
        "lap": f"bot completed {stats['laps']} lap(s) via {stats['checkpoints']} checkpoints",
        "grow": f"snake grew from length {stats['initial_length']} to {stats['final_length']}",
    }.get(category, "exercised in simulation")


def _pending_reason(category: str, template: str, stats: dict[str, Any],
                    p: dict[str, Any], bot_score: int) -> str:
    if category == "win":
        return f"bot reached {stats['collected']} of {p['collect_target']} collectibles"
    if category == "timer":
        return "no timer in spec"
    if category == "enemy" and p["enemy_count"] == 0:
        return "no enemies in spec"
    if category == "multiplayer":
        if template in ("platformer", "snake"):
            return f"template {template} is single-player in this build; no room exercised"
        return "spec mode is solo; no multiplayer room exercised"
    if category == "movement":
        return "bot did not move in simulation"
    if category == "collect":
        return "bot collected 0 collectibles in simulation"
    if category == "score":
        return "bot scored 0 points in simulation"
    if category == "jump":
        return "bot never jumped in simulation"
    if category == "lap":
        return f"bot completed 0 laps ({stats['checkpoints']} checkpoints) in simulation"
    if category == "grow":
        return "snake never grew in simulation"
    if category == "enemy":
        return "bot never encountered an enemy in simulation"
    return "not exercised in simulation"


def _verdict(category: str, template: str, stats: dict[str, Any],
             p: dict[str, Any], bot_score: int) -> tuple[str, str]:
    if template not in SUPPORTED:
        return "pending", f"unknown template {template or '(empty)'}; no simulation run"
    if category not in _KNOWN_CATEGORIES:
        label = category or "unknown"
        return "pending", f"unknown category {label}; cannot verify in simulation"
    if category == "multiplayer" and category not in SUPPORTED[template]:
        # Single-player template: absence of a room is pending, not a fail.
        return "pending", _pending_reason(category, template, stats, p, bot_score)
    if category not in SUPPORTED[template]:
        return "fail", f"template {template} does not implement {category}"
    if _exercised(category, stats, p, bot_score):
        return "pass", _pass_reason(category, stats, p, bot_score)
    return "pending", _pending_reason(category, template, stats, p, bot_score)


# --------------------------------------------------------------------------
# Public API
# --------------------------------------------------------------------------

def simulate_template(template: Any, params: Any = None, rules: Any = None,
                      seed: Any = 7) -> dict[str, Any]:
    """Run a deterministic seeded bot sim and judge ``rules`` against it.

    Returns ``{template, seed, fidelity, passed, total, results, log,
    bot_score, outcome, ticks}``. Same seed + inputs -> identical output.
    Never raises on bad params/rules/seed/template.
    """
    template_name = _normalize_template(template)
    seed_value = _normalize_seed(seed)
    p = _parse_params(template_name, params)
    normalized_rules = _normalize_rules(rules)

    simulator = _SIMULATORS.get(template_name)
    if simulator is None:
        stats = _new_stats(p)
        stats["rivals"] = 0
    else:
        stats = simulator(p, random.Random(seed_value))

    bot_score = int(stats["collected"] * 10 + stats["laps"] * 25)
    if template_name not in SUPPORTED:
        outcome = "unsupported template"
    elif stats["collected"] >= p["collect_target"]:
        outcome = "win"
    elif stats["lives_left"] <= 0:
        outcome = "eliminated"
    elif p["speed"] <= 0:
        outcome = "stalled"
    elif p["timer_seconds"] > 0 and stats["ticks"] >= p["max_ticks"]:
        outcome = "timeout"
    else:
        outcome = "incomplete"

    # Replay ticks: strictly increasing, spread across the sim's tick span
    # (extended past it only when there are more rules than ticks).
    count = len(normalized_rules)
    span = max(stats["ticks"], count + 1)
    results: list[dict[str, Any]] = []
    log: list[dict[str, Any]] = []
    previous_tick = 0
    for index, rule in enumerate(normalized_rules):
        status, reason = _verdict(rule["category"], template_name, stats, p, bot_score)
        tick = max(previous_tick + 1, round((index + 1) * span / (count + 1)))
        previous_tick = tick
        results.append({
            "rule_id": rule["rule_id"],
            "status": status,
            "reason": reason,
            "tick": tick,
        })
        log.append({
            "rule_id": rule["rule_id"],
            "tick": tick,
            "result": status,
            "detail": reason,
        })

    return {
        "template": template_name,
        "seed": seed_value,
        "fidelity": fidelity_score(results),
        "passed": sum(1 for r in results if r["status"] == "pass"),
        "total": len(results),
        "results": results,
        "log": log,
        "bot_score": bot_score,
        "outcome": outcome,
        "ticks": int(stats["ticks"]),
    }


def verify_revival(spec_or_template: Any, params: Any = None, rules: Any = None,
                   seed: Any = 7) -> dict[str, Any]:
    """Convenience wrapper accepting a template string or a spec dict.

    A spec dict may carry ``template``/``genre``, ``params`` (or top-level
    param fields), and ``rules``. Explicit ``params``/``rules`` arguments
    override the spec's.
    """
    if isinstance(spec_or_template, dict):
        spec = spec_or_template
        template = _first(spec, "template", "genre", "game_template", "template_id")
        spec_params: dict[str, Any] = {}
        for key in ("speed", "enemy_count", "collect_target", "lives",
                    "timer_seconds", "mode"):
            if key in spec:
                spec_params[key] = spec[key]
        nested = _first(spec, "params", "parameters", "config")
        if isinstance(nested, dict):
            spec_params.update(nested)
        if isinstance(params, dict):
            spec_params.update(params)
        effective_params: Any = spec_params if spec_params else params
        effective_rules = rules if rules is not None else spec.get("rules")
        return simulate_template(template, effective_params, effective_rules, seed=seed)
    return simulate_template(spec_or_template, params, rules, seed=seed)
