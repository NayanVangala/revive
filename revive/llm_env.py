"""Environment / LLM configuration for Revive.

Single source of truth for whether a live LLM (vision) provider is
configured. Values come from the process environment first; a local
``.env`` file (app root by default, or ``REVIVE_ENV_FILE``) only fills in
variables that are not already set. Nothing in this module ever prints,
logs, or returns the API key itself: :func:`llm_status` exposes only
``{provider, configured, model}``, and :func:`get_api_key` is for internal
callers that need to build a request header.
"""

from __future__ import annotations

import os
import re
from pathlib import Path

DEFAULT_PROVIDER = "anthropic"
DEFAULT_MODEL = "claude-haiku-5-5"

_KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")

# Resolved once: <app root>/.env (this file lives in <app root>/revive/).
_DEFAULT_ENV_FILE = Path(__file__).resolve().parent.parent / ".env"


def default_env_path() -> Path:
    """Path of the ``.env`` file :func:`load_env` reads by default."""
    override = (os.environ.get("REVIVE_ENV_FILE") or "").strip()
    return Path(override).expanduser() if override else _DEFAULT_ENV_FILE


def parse_env_text(text: str) -> dict:
    """Parse ``KEY=VALUE`` lines from *.env* text into a dict.

    Blank lines and ``#`` comments are skipped, an optional ``export ``
    prefix is accepted, surrounding single/double quotes are stripped,
    and a trailing `` # comment`` is dropped from unquoted values. Lines
    without a valid key or ``=`` are ignored. Values are returned verbatim
    otherwise; nothing is logged.
    """
    parsed = {}
    for raw_line in str(text or "").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export "):].lstrip()
        key, sep, value = line.partition("=")
        if not sep:
            continue
        key = key.strip()
        if not _KEY_RE.match(key):
            continue
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
            value = value[1:-1]
        else:
            # Unquoted: drop a trailing " # comment" if present.
            value = re.sub(r"\s+#.*$", "", value).strip()
        parsed[key] = value
    return parsed


def load_env(path=None) -> list:
    """Load a ``.env`` file into ``os.environ`` without overriding it.

    *path* defaults to ``REVIVE_ENV_FILE`` if set, else the app-root
    ``.env``. A missing/unreadable file is not an error. Variables already
    present in the process environment always win. Returns the list of
    variable *names* that were set from the file (never their values).
    """
    env_path = Path(path).expanduser() if path else default_env_path()
    try:
        text = env_path.read_text(encoding="utf-8")
    except OSError:
        return []
    loaded = []
    for key, value in parse_env_text(text).items():
        if key not in os.environ:
            os.environ[key] = value
            loaded.append(key)
    return loaded


def get_provider() -> str:
    """Configured provider name (``REVIVE_LLM_PROVIDER``, default anthropic)."""
    load_env()
    return (os.environ.get("REVIVE_LLM_PROVIDER") or "").strip().lower() or DEFAULT_PROVIDER


def get_model() -> str:
    """Vision model name (``ANTHROPIC_VISION_MODEL``, default claude-haiku-5-5)."""
    load_env()
    return (os.environ.get("ANTHROPIC_VISION_MODEL") or "").strip() or DEFAULT_MODEL


def get_api_key() -> str:
    """Return the provider API key for internal request building only.

    Never print, log, or include the return value in any result dict or
    error message. Returns ``""`` when no key is configured or the
    provider is not anthropic.
    """
    load_env()
    if get_provider() != "anthropic":
        return ""
    return (os.environ.get("ANTHROPIC_API_KEY") or "").strip()


def llm_status() -> dict:
    """Return ``{provider, configured, model}`` and nothing else.

    ``configured`` is True only for the anthropic provider with a
    non-empty ``ANTHROPIC_API_KEY``. The key (or any fragment of it) is
    never part of the returned dict.
    """
    provider = get_provider()
    configured = provider == "anthropic" and bool(get_api_key())
    return {
        "provider": provider,
        "configured": configured,
        "model": get_model(),
    }
