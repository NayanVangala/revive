"""Tests for revive.pipeline and revive.live_spec.

Games are plain dicts built here, so these tests pass standalone without
revive.catalog / revive.verifier. The Anthropic API is never called: the
missing-key path is forced with patch.dict, and the live path is exercised
only through a mocked urllib.request.urlopen.
"""

import io
import json
import os
import unittest
from unittest import mock

from revive.live_spec import fallback_rules, spec_from_description
from revive.pipeline import AGENTS, STAGES, demo_events, parse_youtube_id

VIDEO_ID = "dQw4w9WgXcQ"  # 11 chars

GAME = {
    "title": "Coin Hopper",
    "youtube_url": f"https://www.youtube.com/watch?v={VIDEO_ID}",
    "rules": [
        {"id": "r1", "text": "Player can jump", "timestamp": "00:05", "status": "pass"},
        {"id": "r2", "text": "Collect coins", "timestamp": "00:20", "status": "fail"},
        {"id": "r3", "text": "Beat the timer", "timestamp": "00:45", "status": "pending"},
    ],
}

EVENT_KEYS = {
    "stage",
    "agent",
    "status",
    "message",
    "elapsed_ms",
    "rule_id",
    "fidelity",
    "delay_ms",
}


class ParseYoutubeIdTests(unittest.TestCase):
    def test_watch_url(self):
        self.assertEqual(
            parse_youtube_id(f"https://www.youtube.com/watch?v={VIDEO_ID}&t=42s"),
            VIDEO_ID,
        )
        self.assertEqual(
            parse_youtube_id(f"youtube.com/watch?v={VIDEO_ID}"), VIDEO_ID
        )
        self.assertEqual(
            parse_youtube_id(f"https://m.youtube.com/watch?v={VIDEO_ID}"), VIDEO_ID
        )

    def test_short_shorts_and_embed_urls(self):
        self.assertEqual(parse_youtube_id(f"https://youtu.be/{VIDEO_ID}?si=x"), VIDEO_ID)
        self.assertEqual(
            parse_youtube_id(f"https://www.youtube.com/shorts/{VIDEO_ID}"), VIDEO_ID
        )
        self.assertEqual(
            parse_youtube_id(f"https://www.youtube.com/embed/{VIDEO_ID}"), VIDEO_ID
        )

    def test_bare_id(self):
        self.assertEqual(parse_youtube_id(VIDEO_ID), VIDEO_ID)
        self.assertEqual(parse_youtube_id(f"  {VIDEO_ID}  "), VIDEO_ID)

    def test_rejects_non_youtube_and_garbage(self):
        for bad in (
            "",
            None,
            123,
            "not a url",
            "https://example.com/watch?v=" + VIDEO_ID,
            "https://www.youtube.com/watch?v=short",
            "https://www.youtube.com/watch?v=" + VIDEO_ID + "extra",
            "https://youtu.be/",
            "https://www.youtube.com/feed/subscriptions",
        ):
            self.assertIsNone(parse_youtube_id(bad), bad)


class DemoEventsTests(unittest.TestCase):
    def test_stages_and_agents(self):
        self.assertEqual(
            STAGES, ["ingest", "frames", "spec", "mechanics", "build", "playtest", "judge", "fix"]
        )
        self.assertEqual(sorted(AGENTS), sorted(STAGES))
        self.assertTrue(all(AGENTS[s] for s in STAGES))
        self.assertEqual(len(set(AGENTS.values())), len(STAGES))

    def test_event_shape_and_sequence(self):
        events = demo_events(GAME)
        for event in events:
            self.assertEqual(set(event), EVENT_KEYS)
            self.assertEqual(event["agent"], AGENTS[event["stage"]])
            self.assertIsInstance(event["elapsed_ms"], int)
            self.assertIsInstance(event["delay_ms"], int)
        stage_order = [STAGES.index(e["stage"]) for e in events]
        self.assertEqual(stage_order, sorted(stage_order))
        elapsed = [e["elapsed_ms"] for e in events]
        self.assertEqual(elapsed, sorted(elapsed))
        self.assertEqual(events[0]["stage"], "ingest")
        self.assertIn(VIDEO_ID, events[0]["message"])

    def test_spec_events_cite_timestamps_per_rule(self):
        spec = [e for e in demo_events(GAME) if e["stage"] == "spec"]
        self.assertEqual([e["rule_id"] for e in spec], ["r1", "r2", "r3"])
        self.assertIn("[00:05]", spec[0]["message"])
        self.assertIn("Player can jump", spec[0]["message"])
        self.assertIn("[00:45]", spec[2]["message"])

    def test_playtest_and_judge_fidelity(self):
        events = demo_events(GAME)
        playtest = [e for e in events if e["stage"] == "playtest"]
        self.assertEqual(
            [(e["rule_id"], e["status"]) for e in playtest],
            [("r1", "pass"), ("r2", "fail"), ("r3", "pending")],
        )
        judge = [e for e in events if e["stage"] == "judge"]
        self.assertEqual(len(judge), 1)
        # pass=1, pending=0.5, fail=0 -> 1.5 / 3 = 50%
        self.assertEqual(judge[0]["fidelity"], 50.0)
        self.assertTrue(
            all(e["fidelity"] is None for e in events if e["stage"] in STAGES[:4])
        )

    def test_fix_event_when_rules_fail(self):
        fix = [e for e in demo_events(GAME) if e["stage"] == "fix"]
        self.assertEqual(len(fix), 1)
        self.assertEqual(fix[0]["status"], "pass")
        self.assertIn("r2", fix[0]["message"])

    def test_fix_skipped_and_full_fidelity_when_all_pass(self):
        game = {
            "title": "Perfect",
            "rules": [
                {"id": "r1", "text": "Jump", "timestamp": "00:00", "status": "pass"},
                {"id": "r2", "text": "Score", "timestamp": "00:10", "status": "passed"},
            ],
        }
        events = demo_events(game)
        judge = next(e for e in events if e["stage"] == "judge")
        fix = next(e for e in events if e["stage"] == "fix")
        self.assertEqual(judge["fidelity"], 100.0)
        self.assertEqual(judge["status"], "pass")
        self.assertEqual(fix["status"], "skipped")

    def test_deterministic_and_empty_game(self):
        self.assertEqual(demo_events(GAME), demo_events(GAME))
        events = demo_events({})
        self.assertEqual([e["stage"] for e in events], STAGES)
        judge = next(e for e in events if e["stage"] == "judge")
        self.assertEqual(judge["fidelity"], 0.0)


class FallbackRulesTests(unittest.TestCase):
    def test_keyword_rules_in_mention_order(self):
        rules = fallback_rules(
            "A co-op platformer: jump over enemies, collect coins, "
            "beat the timer to win with a high score"
        )
        texts = " ".join(r["text"].lower() for r in rules)
        for word in ("together", "jump", "enemies", "collects", "timer", "score"):
            self.assertIn(word, texts)
        self.assertTrue(rules[0]["text"].lower().startswith("multiple players"))
        self.assertEqual([r["id"] for r in rules], [f"r{i + 1}" for i in range(len(rules))])
        self.assertTrue(all(r["status"] == "pending" for r in rules))
        self.assertEqual(rules[0]["timestamp"], "00:00")
        self.assertEqual(rules[1]["timestamp"], "00:15")

    def test_generic_rules_when_no_keywords(self):
        for text in ("", None, "a quiet little thing about clouds"):
            rules = fallback_rules(text)
            self.assertGreaterEqual(len(rules), 3)
            self.assertTrue(all(r["status"] == "pending" for r in rules))

    def test_fallback_is_deterministic(self):
        text = "Jump and collect gems while a boss chases you"
        self.assertEqual(fallback_rules(text), fallback_rules(text))


class SpecFromDescriptionTests(unittest.TestCase):
    def test_missing_key_uses_demo_fallback(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            self.assertNotIn("ANTHROPIC_API_KEY", os.environ)
            result = spec_from_description("Jump over enemies and collect coins")
        self.assertFalse(result["ok"])
        self.assertEqual(result["source"], "demo-fallback")
        self.assertIn("ANTHROPIC_API_KEY", result["error"])
        self.assertTrue(result["rules"])
        self.assertTrue(all(r["status"] == "pending" for r in result["rules"]))

    def test_live_path_with_mocked_api(self):
        payload = {
            "content": [
                {
                    "type": "text",
                    "text": json.dumps(
                        [
                            {
                                "id": "r1",
                                "text": "Player can double jump",
                                "timestamp": "00:03",
                                "status": "pending",
                            }
                        ]
                    ),
                }
            ]
        }
        fake_key = "test-key-not-real"
        captured = {}

        def fake_urlopen(request, timeout=None):
            captured["url"] = request.full_url
            captured["headers"] = dict(request.header_items())
            captured["body"] = json.loads(request.data.decode("utf-8"))
            return io.BytesIO(json.dumps(payload).encode("utf-8"))

        with mock.patch.dict(os.environ, {"ANTHROPIC_API_KEY": fake_key}, clear=True):
            with mock.patch(
                "revive.live_spec.urllib.request.urlopen", side_effect=fake_urlopen
            ):
                result = spec_from_description("A jumping game")

        self.assertTrue(result["ok"])
        self.assertEqual(result["source"], "anthropic")
        self.assertIsNone(result["error"])
        self.assertEqual(result["rules"][0]["text"], "Player can double jump")
        self.assertEqual(captured["url"], "https://api.anthropic.com/v1/messages")
        self.assertEqual(captured["body"]["model"], "claude-haiku-5-5")
        self.assertEqual(captured["body"]["max_tokens"], 1000)
        headers = {k.lower(): v for k, v in captured["headers"].items()}
        self.assertEqual(headers["x-api-key"], fake_key)
        self.assertEqual(headers["anthropic-version"], "2023-06-01")
        self.assertNotIn(fake_key, repr(result))

    def test_api_failure_falls_back_without_leaking_key(self):
        fake_key = "test-key-not-real"
        with mock.patch.dict(os.environ, {"ANTHROPIC_API_KEY": fake_key}, clear=True):
            with mock.patch(
                "revive.live_spec.urllib.request.urlopen",
                side_effect=OSError("boom " + fake_key),
            ):
                result = spec_from_description("Collect coins against the timer")
        self.assertFalse(result["ok"])
        self.assertEqual(result["source"], "demo-fallback")
        self.assertIn("OSError", result["error"])
        self.assertNotIn(fake_key, repr(result))
        self.assertTrue(result["rules"])


if __name__ == "__main__":
    unittest.main()
