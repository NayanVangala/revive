"""Deterministic verification helpers for Revive demo games."""

from __future__ import annotations

import random
from typing import Any, Iterable, Mapping

_STATUS_WEIGHTS = {"pass": 1.0, "pending": 0.5, "fail": 0.0}


def fidelity_score(rules: Iterable[Mapping[str, Any]]) -> float:
    """Return a 0-100 fidelity score: pass=1, pending=0.5, fail=0.

    An empty rule list scores 0.0. Unknown statuses count as 0 so a
    malformed rule can never inflate fidelity.
    """
    rules = list(rules)
    if not rules:
        return 0.0
    total = sum(_STATUS_WEIGHTS.get(str(rule.get("status", "")).lower(), 0.0) for rule in rules)
    return round((total / len(rules)) * 100.0, 2)


def regression_rejected(
    old_fidelity: float,
    new_fidelity: float,
    old_passed: int,
    new_passed: int,
) -> bool:
    """Reject a build if fidelity or the number of passing rules drops."""
    return new_fidelity < old_fidelity or new_passed < old_passed


def replay_rules(rules: Iterable[Mapping[str, Any]], seed: int = 7) -> list[dict[str, Any]]:
    """Replay rules deterministically, preserving each rule's status.

    Ticks are generated from ``random.Random(seed)`` and strictly increase,
    so the same seed and rules always produce the same replay log.
    """
    rng = random.Random(seed)
    tick = 0
    replay: list[dict[str, Any]] = []
    for rule in rules:
        tick += rng.randint(12, 90)
        status = str(rule.get("status", "pending")).lower()
        result = status if status in _STATUS_WEIGHTS else "pending"
        rule_id = str(rule.get("id", "unknown"))
        if result == "pass":
            detail = f"{rule_id} matched the reference behaviour at tick {tick}."
        elif result == "fail":
            detail = f"{rule_id} diverged from the reference behaviour at tick {tick}."
        else:
            detail = f"{rule_id} is awaiting verification at tick {tick}."
        replay.append(
            {"rule_id": rule_id, "tick": tick, "result": result, "detail": detail}
        )
    return replay


def simulate_collect(score: int, orbs_collected: int, win_score: int = 10) -> dict[str, Any]:
    """Apply collected orbs to a score and report win state / remaining."""
    new_score = score + orbs_collected
    return {
        "score": new_score,
        "win": new_score >= win_score,
        "remaining": max(0, win_score - new_score),
    }
