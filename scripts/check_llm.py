#!/usr/bin/env python3
"""Print whether the Revive LLM provider is configured. Never prints the key.

Output is exactly three lines: provider, model, and ``configured`` or
``not configured``. Exit code 0 when configured, 2 when not.

Usage: python3 scripts/check_llm.py
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from revive.llm_env import llm_status  # noqa: E402


def main() -> int:
    status = llm_status()
    print(f"provider: {status['provider']}")
    print(f"model: {status['model']}")
    print("configured" if status["configured"] else "not configured")
    return 0 if status["configured"] else 2


if __name__ == "__main__":
    raise SystemExit(main())
