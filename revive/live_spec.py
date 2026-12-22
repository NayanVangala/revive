"""Turn a game description into spec rules.

With a configured LLM provider (see :mod:`revive.llm_env`; Anthropic with
``ANTHROPIC_API_KEY`` set) rules come from the Anthropic Messages API.
Without it (or on any API failure) a deterministic keyword-based fallback
produces rules instead, so the demo always works offline. The API key is
only ever placed in the request header: it is never printed, logged, or
included in any returned value or error message.

Robustness: transient failures (HTTP 5xx, timeouts, ``URLError``) are
retried once; model output is validated as structured JSON; failures are
reported as stable error codes in ``llm_error``/``metadata`` (never with
key or response secrets); and a process-wide circuit breaker skips the
API after 3 consecutive failed calls until :func:`reset_circuit` runs.
"""

from __future__ import annotations

import json
import re
import socket
import time
import urllib.error
import urllib.request

try:  # package import (normal case)
    from revive import llm_env
except ImportError:  # pragma: no cover - direct module import
    import llm_env  # type: ignore

API_URL = "https://api.anthropic.com/v1/messages"
MODEL = llm_env.DEFAULT_MODEL

MAX_RULES = 20
_RETRY_DELAY_SECONDS = 0.25
_CIRCUIT_THRESHOLD = 3

# Process-wide circuit breaker state: consecutive failed live calls.
_consecutive_failures = 0


def reset_circuit() -> None:
    """Reset the circuit breaker (also used by tests)."""
    global _consecutive_failures
    _consecutive_failures = 0


def circuit_failure_count() -> int:
    """Current consecutive-failure count behind the circuit breaker."""
    return _consecutive_failures


def circuit_open() -> bool:
    """True once 3 consecutive live calls have failed in this process."""
    return _consecutive_failures >= _CIRCUIT_THRESHOLD


def _record_failure() -> None:
    global _consecutive_failures
    _consecutive_failures += 1


def _record_success() -> None:
    global _consecutive_failures
    _consecutive_failures = 0


# (keywords, rule text) in a fixed order; matched rules are then ordered by
# where their first keyword appears in the description.
_KEYWORD_RULES = [
    (
        ("jump", "jumps", "jumping", "hop", "leap", "platform", "platformer"),
        "Player can jump between platforms",
    ),
    (
        ("collect", "collects", "coin", "coins", "gem", "gems", "pickup", "pickups"),
        "Player collects items to progress",
    ),
    (
        ("enemy", "enemies", "boss", "hazard", "hazards", "monster", "monsters"),
        "Enemies threaten the player and must be avoided or defeated",
    ),
    (
        ("timer", "time limit", "countdown", "clock", "timed"),
        "A timer counts down and ends the run when it reaches zero",
    ),
    (
        ("multiplayer", "co-op", "coop", "cooperative", "two player", "2 player", "versus"),
        "Multiple players can play together cooperatively",
    ),
    (
        ("score", "points", "win", "wins", "victory", "goal"),
        "Player earns score and wins by reaching the goal",
    ),
]

_GENERIC_RULES = [
    "Player can move around the game world",
    "Player interacts with objects to make progress",
    "Player wins by completing the main objective",
]

_CONFIDENCES = ("low", "medium", "high")


def _timestamp(index: int) -> str:
    seconds = index * 15
    return f"{seconds // 60:02d}:{seconds % 60:02d}"


def _rule(index: int, text: str) -> dict:
    return {
        "id": f"r{index + 1}",
        "text": text,
        "timestamp": _timestamp(index),
        "status": "pending",
        "confidence": "medium",
    }


def fallback_rules(text) -> list[dict]:
    """Deterministic keyword-based rules for *text*.

    One rule per matched mechanic (jump, collect, enemy, timer,
    multiplayer/co-op, score/win), ordered by first mention. If nothing
    matches, returns three generic rules. All rules start ``pending`` with
    synthetic timestamps (``00:00``, ``00:15``, ...).
    """
    haystack = str(text or "").lower()
    matched = []
    for order, (keywords, rule_text) in enumerate(_KEYWORD_RULES):
        positions = []
        for keyword in keywords:
            match = re.search(r"\b" + re.escape(keyword) + r"\b", haystack)
            if match:
                positions.append(match.start())
        if positions:
            matched.append((min(positions), order, rule_text))

    if not matched:
        return [_rule(i, text_) for i, text_ in enumerate(_GENERIC_RULES)]

    matched.sort()
    return [_rule(i, rule_text) for i, (_, _, rule_text) in enumerate(matched)]


def _normalize_api_rules(payload) -> list[dict]:
    """Validate/normalize parsed model JSON (a list, or dict with ``rules``).

    Every kept rule has a non-empty string ``text``; the count is clamped
    to ``MAX_RULES``; ``confidence`` defaults to ``"medium"`` and
    ``status`` is forced to ``"pending"``. Raises ``ValueError`` when the
    payload shape is wrong or no usable rule remains.
    """
    if isinstance(payload, dict):
        payload = payload.get("rules")
    if not isinstance(payload, list) or not payload:
        raise ValueError("model returned no rules")

    rules = []
    for index, item in enumerate(payload):
        if isinstance(item, dict):
            text = item.get("text") or item.get("description") or item.get("title") or ""
            timestamp = item.get("timestamp") or item.get("time") or _timestamp(index)
            rule_id = item.get("id") or f"r{index + 1}"
            confidence = str(item.get("confidence") or "").strip().lower()
        elif isinstance(item, str):
            text, timestamp, rule_id, confidence = item, _timestamp(index), f"r{index + 1}", ""
        else:
            continue  # non-string/non-dict items are not usable rules
        if not isinstance(text, str):
            continue
        text = text.strip()
        if not text:
            continue
        rules.append(
            {
                "id": str(rule_id),
                "text": text,
                "timestamp": str(timestamp),
                "status": "pending",
                "confidence": confidence if confidence in _CONFIDENCES else "medium",
            }
        )
        if len(rules) >= MAX_RULES:
            break
    if not rules:
        raise ValueError("model returned no usable rules")
    return rules


def _parse_api_response(raw: bytes) -> list[dict]:
    data = json.loads(raw.decode("utf-8"))
    if not isinstance(data, dict):
        raise ValueError("model response was not a JSON object")
    blocks = data.get("content") or []
    text = "".join(
        block.get("text", "") for block in blocks if isinstance(block, dict)
    ).strip()
    # Tolerate a ```json fence even though the prompt forbids it.
    text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text).strip()
    return _normalize_api_rules(json.loads(text))


def _classify_error(exc: Exception) -> tuple:
    """Map an exception to ``(error_code, is_transient)``; leaks nothing."""
    if isinstance(exc, urllib.error.HTTPError):
        if 500 <= int(exc.code or 0) < 600:
            return "http_5xx", True
        return "http_error", False
    if isinstance(exc, (TimeoutError, socket.timeout)):
        return "timeout", True
    if isinstance(exc, urllib.error.URLError):
        reason = getattr(exc, "reason", None)
        if isinstance(reason, (TimeoutError, socket.timeout)) or "timed out" in str(reason).lower():
            return "timeout", True
        return "network", True
    if isinstance(exc, json.JSONDecodeError):
        return "invalid_json", False
    if isinstance(exc, UnicodeDecodeError):
        return "invalid_json", False
    if isinstance(exc, ValueError):
        return "invalid_response", False
    if isinstance(exc, OSError):
        return "network", True
    return "unknown", False


def _default_opener(request, timeout):
    # Looked up at call time so tests can patch urllib.request.urlopen.
    return urllib.request.urlopen(request, timeout=timeout)


def _read_response(response) -> bytes:
    if isinstance(response, (bytes, bytearray)):
        return bytes(response)
    if hasattr(response, "__enter__") and hasattr(response, "__exit__"):
        with response as resp:
            return resp.read()
    return response.read()


def _fallback_result(text, error, code, status, attempts=0) -> dict:
    llm_error = {
        "code": code,
        "provider": status.get("provider"),
        "model": status.get("model"),
    }
    return {
        "ok": False,
        "source": "demo-fallback",
        "rules": fallback_rules(text),
        "error": error,
        "llm_error": llm_error,
        "metadata": {
            "provider": status.get("provider"),
            "model": status.get("model"),
            "configured": bool(status.get("configured")),
            "attempts": attempts,
            "llm_error": llm_error,
        },
    }


def spec_from_description(text, opener=None, sleeper=None, timeout=30) -> dict:
    """Return ``{ok, source, rules, error, llm_error, metadata}``.

    Without a configured provider this returns ``ok=False``,
    ``source="demo-fallback"`` and the keyword fallback rules, with
    ``llm_error.code == "not_configured"``. With a key it asks the
    Anthropic API for JSON rules only, retrying once on transient
    failures; on any failure it falls back the same way, reporting only a
    stable error code and the exception type (never the key, the request,
    or response bodies). After 3 consecutive failed calls in this process
    the circuit breaker skips the API until :func:`reset_circuit`.

    *opener* (``opener(request, timeout=...) -> response``) and *sleeper*
    (``sleeper(seconds)``) are injectable for tests.
    """
    status = llm_env.llm_status()
    if not status["configured"]:
        if status["provider"] != "anthropic":
            return _fallback_result(
                text,
                f"REVIVE_LLM_PROVIDER '{status['provider']}' is not supported; "
                "using demo fallback rules.",
                "unsupported_provider",
                status,
            )
        return _fallback_result(
            text,
            "ANTHROPIC_API_KEY is not set; using demo fallback rules.",
            "not_configured",
            status,
        )

    if circuit_open():
        return _fallback_result(
            text,
            "Anthropic circuit breaker is open after repeated failures; "
            "using demo fallback rules.",
            "circuit_open",
            status,
        )

    api_key = llm_env.get_api_key()
    model = status["model"]
    prompt = (
        "Extract the gameplay rules from this game description. "
        "Reply with JSON only: a list of objects with keys "
        '"id" (like "r1"), "text" (one short rule), '
        '"timestamp" (like "00:00"), and "status" ("pending"). '
        "No prose, no markdown fences.\n\n"
        f"Description: {text}"
    )
    body = json.dumps(
        {
            "model": model,
            "max_tokens": 1000,
            "messages": [{"role": "user", "content": prompt}],
        }
    ).encode("utf-8")
    request = urllib.request.Request(
        API_URL,
        data=body,
        headers={
            "x-api-key": api_key,
            "anthropic-version": "2023-06-01",
            "content-type": "application/json",
        },
        method="POST",
    )

    open_fn = opener if opener is not None else _default_opener
    sleep_fn = sleeper if sleeper is not None else time.sleep

    attempts = 0
    last_exc = None
    last_code = "unknown"
    for attempt in range(2):  # initial try + one retry on transient errors
        attempts += 1
        try:
            response = open_fn(request, timeout=timeout)
            rules = _parse_api_response(_read_response(response))
        except Exception as exc:  # network, HTTP, or parse failure: fall back
            last_exc, (last_code, transient) = exc, _classify_error(exc)
            if transient and attempt == 0:
                sleep_fn(_RETRY_DELAY_SECONDS)
                continue
            break
        _record_success()
        return {
            "ok": True,
            "source": "anthropic",
            "rules": rules,
            "error": None,
            "llm_error": None,
            "metadata": {
                "provider": status["provider"],
                "model": model,
                "configured": True,
                "attempts": attempts,
                "llm_error": None,
            },
        }

    _record_failure()
    return _fallback_result(
        text,
        f"Anthropic request failed ({type(last_exc).__name__}); "
        "using demo fallback rules.",
        last_code,
        status,
        attempts=attempts,
    )
