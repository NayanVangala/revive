"""Revive: verify fictional demo game revivals against reference rules."""

from revive.catalog import GAMES, catalog_stats, get_game
from revive.verifier import (
    fidelity_score,
    regression_rejected,
    replay_rules,
    simulate_collect,
)

__all__ = [
    "GAMES",
    "catalog_stats",
    "fidelity_score",
    "get_game",
    "regression_rejected",
    "replay_rules",
    "simulate_collect",
]
