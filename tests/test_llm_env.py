"""Tests for revive.llm_env, live_spec LLM robustness, scripts/check_llm.

No real network, no real key: every API call goes through a mocked
opener, and the only key used is the obvious fake below.
"""

import json
import os
import subprocess
import sys
import tempfile
import urllib.error
import urllib.request
from pathlib import Path
from unittest import mock

import unittest

from revive import live_spec, llm_env
from revive.live_spec import reset_circuit, spec_from_description

APP_ROOT = Path(__file__).resolve().parent.parent
FAKE_KEY = "test-key-not-real-12345"


def api_payload(rules):
    return json.dumps(
        {"content": [{"type": "text", "text": json.dumps(rules)}]}
    ).encode()


class FakeResponse:
    def __init__(self, raw):
        self._raw = raw

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def read(self):
        return self._raw


def http_error(code):
    return urllib.error.HTTPError(
        "https://api.anthropic.com/v1/messages", code, "err", hdrs=None, fp=None
    )


class LlmEnvTests(unittest.TestCase):
    def test_status_shape_and_never_contains_key(self):
        with mock.patch.dict(os.environ, {"ANTHROPIC_API_KEY": FAKE_KEY}, clear=True):
            status = llm_env.llm_status()
        self.assertEqual(set(status), {"provider", "configured", "model"})
        self.assertEqual(status["provider"], "anthropic")
        self.assertTrue(status["configured"])
        self.assertEqual(status["model"], "claude-haiku-5-5")
        self.assertNotIn(FAKE_KEY, repr(status))
        self.assertNotIn(FAKE_KEY[:8], repr(status))

    def test_status_not_configured_without_key(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            status = llm_env.llm_status()
        self.assertFalse(status["configured"])
        self.assertEqual(status["provider"], "anthropic")

    def test_env_overrides_for_provider_and_model(self):
        env = {
            "ANTHROPIC_API_KEY": FAKE_KEY,
            "REVIVE_LLM_PROVIDER": "anthropic",
            "ANTHROPIC_VISION_MODEL": "claude-custom-1",
        }
        with mock.patch.dict(os.environ, env, clear=True):
            status = llm_env.llm_status()
        self.assertEqual(status["model"], "claude-custom-1")
        self.assertTrue(status["configured"])

    def test_env_file_parsing_and_no_override_of_process_env(self):
        with tempfile.TemporaryDirectory() as tmp:
            env_file = Path(tmp) / ".env"
            env_file.write_text(
                "# a comment\n"
                "\n"
                f"ANTHROPIC_API_KEY={FAKE_KEY}\n"
                'ANTHROPIC_VISION_MODEL="quoted-model-1"  # trailing\n'
                "export REVIVE_LLM_PROVIDER='anthropic'\n"
                "NOT A VALID LINE\n"
                "1BAD=nope\n"
            )
            with mock.patch.dict(
                os.environ, {"ANTHROPIC_VISION_MODEL": "process-wins"}, clear=True
            ):
                loaded = llm_env.load_env(env_file)
                self.assertIn("ANTHROPIC_API_KEY", loaded)
                self.assertNotIn("ANTHROPIC_VISION_MODEL", loaded)
                self.assertEqual(os.environ["ANTHROPIC_API_KEY"], FAKE_KEY)
                self.assertEqual(os.environ["ANTHROPIC_VISION_MODEL"], "process-wins")
                self.assertEqual(os.environ["REVIVE_LLM_PROVIDER"], "anthropic")
                self.assertNotIn("1BAD", os.environ)

    def test_env_file_override_variable(self):
        with tempfile.TemporaryDirectory() as tmp:
            env_file = Path(tmp) / "custom.env"
            env_file.write_text(f"ANTHROPIC_API_KEY={FAKE_KEY}\n")
            with mock.patch.dict(
                os.environ, {"REVIVE_ENV_FILE": str(env_file)}, clear=True
            ):
                self.assertEqual(llm_env.default_env_path(), env_file)
                self.assertTrue(llm_env.llm_status()["configured"])

    def test_missing_env_file_is_not_an_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(llm_env.load_env(Path(tmp) / "nope.env"), [])


class LiveSpecRobustnessTests(unittest.TestCase):
    def setUp(self):
        reset_circuit()
        self.sleeps = []

    def tearDown(self):
        reset_circuit()

    def run_spec(self, opener, text="Jump and collect coins"):
        with mock.patch.dict(os.environ, {"ANTHROPIC_API_KEY": FAKE_KEY}, clear=True):
            return spec_from_description(
                text, opener=opener, sleeper=self.sleeps.append
            )

    def test_not_configured_code_and_no_network(self):
        calls = []
        with mock.patch.dict(os.environ, {}, clear=True):
            result = spec_from_description(
                "Jump", opener=lambda req, timeout=None: calls.append(req)
            )
        self.assertFalse(result["ok"])
        self.assertEqual(result["source"], "demo-fallback")
        self.assertEqual(result["llm_error"]["code"], "not_configured")
        self.assertEqual(result["metadata"]["llm_error"]["code"], "not_configured")
        self.assertIn("ANTHROPIC_API_KEY", result["error"])
        self.assertEqual(calls, [])

    def test_retry_success_after_500(self):
        calls = []

        def opener(request, timeout=None):
            calls.append(timeout)
            if len(calls) == 1:
                raise http_error(500)
            return FakeResponse(api_payload([{"text": "Player can double jump"}]))

        result = self.run_spec(opener)
        self.assertTrue(result["ok"])
        self.assertEqual(result["source"], "anthropic")
        self.assertEqual(result["rules"][0]["text"], "Player can double jump")
        self.assertEqual(result["rules"][0]["confidence"], "medium")
        self.assertEqual(result["rules"][0]["status"], "pending")
        self.assertEqual(result["metadata"]["attempts"], 2)
        self.assertIsNone(result["llm_error"])
        self.assertEqual(len(self.sleeps), 1)
        self.assertNotIn(FAKE_KEY, repr(result))

    def test_retry_exhausted_falls_back_with_http_5xx(self):
        def opener(request, timeout=None):
            raise http_error(503)

        result = self.run_spec(opener)
        self.assertFalse(result["ok"])
        self.assertEqual(result["source"], "demo-fallback")
        self.assertTrue(result["rules"])
        self.assertEqual(result["llm_error"]["code"], "http_5xx")
        self.assertEqual(result["metadata"]["attempts"], 2)
        self.assertEqual(len(self.sleeps), 1)
        self.assertNotIn(FAKE_KEY, repr(result))

    def test_timeout_is_retried_and_coded(self):
        def opener(request, timeout=None):
            raise TimeoutError("timed out with " + FAKE_KEY)

        result = self.run_spec(opener)
        self.assertFalse(result["ok"])
        self.assertEqual(result["llm_error"]["code"], "timeout")
        self.assertEqual(result["metadata"]["attempts"], 2)
        self.assertNotIn(FAKE_KEY, repr(result))

    def test_invalid_json_no_retry(self):
        calls = []

        # content block is not JSON at all
        def opener2(request, timeout=None):
            calls.append(1)
            return FakeResponse(
                json.dumps({"content": [{"type": "text", "text": "not json"}]}).encode()
            )

        result = self.run_spec(opener2)
        self.assertFalse(result["ok"])
        self.assertEqual(result["llm_error"]["code"], "invalid_json")
        self.assertEqual(result["metadata"]["attempts"], 1)
        self.assertEqual(self.sleeps, [])

    def test_validation_clamps_and_skips_empty_rules(self):
        rules = [{"text": f"Rule number {i}"} for i in range(25)]
        rules.insert(0, {"text": "   "})
        rules.insert(1, {"nope": True})
        result = self.run_spec(
            lambda req, timeout=None: FakeResponse(api_payload(rules))
        )
        self.assertTrue(result["ok"])
        self.assertEqual(len(result["rules"]), live_spec.MAX_RULES)
        self.assertTrue(all(r["text"] for r in result["rules"]))

    def test_circuit_breaker_trips_and_reset_restores(self):
        calls = []

        def failing(request, timeout=None):
            calls.append(1)
            raise http_error(400)

        for _ in range(3):
            result = self.run_spec(failing)
            self.assertEqual(result["llm_error"]["code"], "http_error")
        self.assertEqual(len(calls), 3)

        # Circuit open: API is skipped entirely.
        result = self.run_spec(failing)
        self.assertEqual(result["llm_error"]["code"], "circuit_open")
        self.assertEqual(len(calls), 3)

        reset_circuit()
        result = self.run_spec(
            lambda req, timeout=None: FakeResponse(
                api_payload([{"text": "Back online rule"}])
            )
        )
        self.assertTrue(result["ok"])
        self.assertEqual(result["rules"][0]["text"], "Back online rule")


class CheckLlmScriptTests(unittest.TestCase):
    def run_script(self, extra_env):
        with tempfile.TemporaryDirectory() as tmp:
            env = {
                "PATH": os.environ.get("PATH", ""),
                "REVIVE_ENV_FILE": str(Path(tmp) / "missing.env"),
            }
            env.update(extra_env)
            proc = subprocess.run(
                [sys.executable, str(APP_ROOT / "scripts" / "check_llm.py")],
                capture_output=True,
                text=True,
                env=env,
                cwd=str(APP_ROOT),
                timeout=30,
            )
        return proc

    def test_no_key_exits_2_and_prints_no_key(self):
        proc = self.run_script({})
        self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
        self.assertIn("not configured", proc.stdout)
        self.assertIn("provider: anthropic", proc.stdout)
        self.assertIn("model: claude-haiku-5-5", proc.stdout)
        self.assertNotIn(FAKE_KEY, proc.stdout + proc.stderr)

    def test_with_key_exits_0_and_prints_no_key(self):
        proc = self.run_script({"ANTHROPIC_API_KEY": FAKE_KEY})
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("configured", proc.stdout)
        self.assertNotIn(FAKE_KEY, proc.stdout + proc.stderr)
        self.assertNotIn(FAKE_KEY[:8], proc.stdout + proc.stderr)


if __name__ == "__main__":
    unittest.main()
