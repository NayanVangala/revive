"""Seed catalog of six fictional demo games for Revive.

All titles, blurbs, and provenance URLs are invented for demonstration.
No entry claims to be a real revival and no copyrighted assets are used.
Fidelity and pass counts are computed from the rules at import time via
``revive.verifier.fidelity_score`` so they can never drift from the rules.
"""

from __future__ import annotations

from typing import Any, Optional

from revive.verifier import fidelity_score


def _rule(rule_id: str, text: str, timestamp: str, status: str, check: str) -> dict[str, Any]:
    minutes, seconds = timestamp.split(":")
    return {
        "id": rule_id,
        "text": text,
        "timestamp": timestamp,
        "seconds": int(minutes) * 60 + int(seconds),
        "status": status,
        "check": check,
    }


def _game(
    game_id: str,
    title: str,
    year: int,
    platform: str,
    genre: str,
    status: str,
    hue: int,
    blurb: str,
    missing: list[str],
    rules: list[dict[str, Any]],
) -> dict[str, Any]:
    return {
        "id": game_id,
        "title": title,
        "year": year,
        "platform": platform,
        "genre": genre,
        "status": status,
        "fidelity": fidelity_score(rules),
        "rules_passed": sum(1 for rule in rules if rule["status"] == "pass"),
        "rules_total": len(rules),
        "hue": hue,
        "blurb": blurb,
        "provenance_url": f"https://example.org/revive-demo/{game_id}",
        "missing": missing,
        "rules": rules,
    }


GAMES: list[dict[str, Any]] = [
    _game(
        "neon-burrow",
        "Neon Burrow",
        2007,
        "Browser (demo)",
        "platformer",
        "revived",
        152,
        "Fictional demo title: a burrowing mole collects glow-orbs beneath a neon garden.",
        [],
        [
            _rule("nb-move", "Mole moves left and right at a constant speed", "00:08", "pass", "Replay input trace and compare x positions"),
            _rule("nb-dig", "Holding down digs through soft soil but not stone", "00:21", "pass", "Dig into both tile types and assert pass-through"),
            _rule("nb-orb", "Collecting a glow-orb adds exactly one point", "00:42", "pass", "simulate_collect from 0 with 1 orb"),
            _rule("nb-win", "Reaching 10 points opens the burrow gate", "01:15", "pass", "simulate_collect to the win score and check win flag"),
            _rule("nb-fall", "Falling more than 6 tiles stuns the mole for 1 second", "01:38", "pass", "Drop from a ledge and measure stun duration"),
            _rule("nb-save", "Checkpoint lanterns restore position after a stun", "02:04", "pass", "Trigger stun past a lantern and check respawn tile"),
        ],
    ),
    _game(
        "glimmer-kart-gp",
        "Glimmer Kart GP",
        2009,
        "Browser (demo)",
        "racer",
        "revived",
        36,
        "Fictional demo title: tiny crystal karts drift around a lantern-lit harbour circuit.",
        [],
        [
            _rule("gk-start", "Countdown locks steering until the green lantern", "00:05", "pass", "Hold accelerate during countdown, assert no movement"),
            _rule("gk-drift", "Drifting for 1 second grants a small speed boost", "00:33", "pass", "Hold drift through a corner and sample top speed"),
            _rule("gk-lap", "Crossing the line after all checkpoints increments the lap", "01:12", "pass", "Drive a full lap in replay and check lap counter"),
            _rule("gk-shortcut", "Skipping a checkpoint does not count the lap", "01:47", "pass", "Cut the harbour chicane and check lap counter"),
            _rule("gk-finish", "Third lap finish freezes the race timer", "02:31", "pass", "Finish race in replay and compare timer before/after"),
        ],
    ),
    _game(
        "clockwork-orchard",
        "Clockwork Orchard",
        2005,
        "Browser (demo)",
        "puzzle",
        "in-progress",
        96,
        "Fictional demo title: wind-up gardeners rotate gear-trees to route water to every sapling.",
        ["Original level 12 layout", "Menu music loop"],
        [
            _rule("co-rotate", "Clicking a gear-tree rotates it 90 degrees clockwise", "00:11", "pass", "Click once and assert rotation state"),
            _rule("co-flow", "Water flows only through aligned pipe openings", "00:29", "pass", "Misalign one tree and assert downstream stays dry"),
            _rule("co-win", "Watering every sapling completes the level", "00:58", "pass", "Solve level 1 in replay and check completion flag"),
            _rule("co-undo", "Undo restores the previous rotation state", "01:24", "pending", "Rotate, undo, and compare board hash"),
            _rule("co-timer", "Bonus gears are awarded for finishing under par time", "01:52", "fail", "Finish under par and check bonus count"),
            _rule("co-save", "Progress persists between sessions", "02:20", "pending", "Complete a level, reload, and check unlock state"),
        ],
    ),
    _game(
        "echo-circuit-arena",
        "Echo Circuit Arena",
        2011,
        "Browser (demo)",
        "arena",
        "in-progress",
        268,
        "Fictional demo title: sound-wave duelists bounce echoes off arena walls to tag rivals.",
        ["Ranked matchmaking", "Spectator mode"],
        [
            _rule("ec-move", "Duelist accelerates smoothly and caps at max speed", "00:07", "pass", "Hold a direction and sample velocity curve"),
            _rule("ec-echo", "Echo pulses reflect once off arena walls", "00:26", "pass", "Fire at a wall and trace the reflected path"),
            _rule("ec-tag", "A direct echo hit scores one tag", "00:49", "pass", "Land a hit in replay and check score"),
            _rule("ec-shield", "Shield blocks one echo then needs 5 seconds to recharge", "01:18", "fail", "Block two echoes in quick succession"),
            _rule("ec-round", "First duelist to 5 tags wins the round", "01:55", "pending", "Reach 5 tags in replay and check round state"),
            _rule("ec-spawn", "Tagged duelists respawn at the farthest spawn point", "02:22", "pending", "Get tagged and record respawn location"),
            _rule("ec-tie", "Simultaneous final tags trigger sudden death", "02:48", "pending", "Trade final tags on the same tick in replay"),
        ],
    ),
    _game(
        "paper-moon-post",
        "Paper Moon Post",
        2004,
        "Browser (demo)",
        "platformer",
        "worth",
        212,
        "Fictional demo title: a paper-plane courier glides between rooftops delivering moonlit mail.",
        ["Source assets", "Level editor files", "Sound effects"],
        [
            _rule("pm-glide", "Holding jump glides and halves fall speed", "00:14", "pass", "Glide from a rooftop and measure descent rate"),
            _rule("pm-updraft", "Chimney updrafts lift the plane while inside the column", "00:37", "pending", "Enter an updraft and sample vertical velocity"),
            _rule("pm-letter", "Delivering a letter adds time to the clock", "01:03", "pending", "Deliver one letter and compare clock before/after"),
            _rule("pm-rain", "Rain clouds slow the plane and blur the screen edge", "01:29", "pending", "Fly through rain and sample speed"),
            _rule("pm-roof", "Landing on a rooftop restores glide stamina", "01:57", "fail", "Exhaust stamina, land, and check stamina value"),
        ],
    ),
    _game(
        "tidepool-tactics",
        "Tidepool Tactics",
        2012,
        "Browser (demo)",
        "puzzle",
        "worth",
        188,
        "Fictional demo title: nudge shells and starfish around a tidepool grid before the tide returns.",
        ["Tutorial levels", "Original artwork"],
        [
            _rule("tt-push", "Pushing a shell moves it one tile if the tile beyond is free", "00:09", "pass", "Push a shell into open water and into a wall"),
            _rule("tt-tide", "The tide advances one row every 10 moves", "00:31", "pending", "Make 10 moves and check tide row"),
            _rule("tt-goal", "Parking every shell on a star tile wins the pool", "01:02", "pending", "Solve pool 1 in replay and check win flag"),
            _rule("tt-reset", "Reset restores the starting layout exactly", "01:26", "pending", "Move pieces, reset, and compare board hash"),
            _rule("tt-score", "Fewer moves earn more pearls at pool completion", "01:54", "pending", "Solve in par and over par, compare pearl counts"),
            _rule("tt-undo", "Undo is limited to the last 3 moves", "02:17", "fail", "Undo 4 times and check the fourth is refused"),
        ],
    ),
]


def get_game(game_id: str) -> Optional[dict[str, Any]]:
    """Return the catalog entry with ``game_id``, or None if unknown."""
    for game in GAMES:
        if game["id"] == game_id:
            return game
    return None


def catalog_stats() -> dict[str, Any]:
    """Aggregate stats: total games, revived count, mean fidelity, verified rules."""
    total = len(GAMES)
    return {
        "total": total,
        "revived": sum(1 for game in GAMES if game["status"] == "revived"),
        "avg_fidelity": round(sum(game["fidelity"] for game in GAMES) / total, 2) if total else 0.0,
        "rules_verified": sum(game["rules_passed"] for game in GAMES),
    }
