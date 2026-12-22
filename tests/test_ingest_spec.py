"""Tests for revive.ingest and revive.spec. No real network, no real key."""

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from revive import ingest, spec
from revive.ingest import (
    fetch_oembed,
    parse_transcript_timestamps,
    save_upload,
    validate_upload,
)
from revive.spec import TEMPLATES, build_spec, clamp_params

PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32
JPEG = b"\xff\xd8\xff\xe0" + b"\x00" * 32
GIF = b"GIF89a" + b"\x00" * 32
WEBP = b"RIFF" + b"\x24\x00\x00\x00" + b"WEBP" + b"\x00" * 16
VIDEO_ID = "dQw4w9WgXcQ"


def rules_by_category(result):
    return {rule["category"]: rule for rule in result["rules"]}


class FetchOembedTests(unittest.TestCase):
    def test_success_via_mock_opener(self):
        seen = {}

        def opener(url, timeout):
            seen["url"] = url
            seen["timeout"] = timeout
            return json.dumps(
                {
                    "title": "Cool Game",
                    "author_name": "Some Channel",
                    "thumbnail_url": "https://i.ytimg.com/vi/x/hq.jpg",
                    "provider_name": "YouTube",
                }
            ).encode()

        result = fetch_oembed(VIDEO_ID, opener=opener, timeout=2.5)
        self.assertTrue(result["ok"])
        self.assertEqual(result["title"], "Cool Game")
        self.assertEqual(result["author"], "Some Channel")
        self.assertEqual(
            result["thumbnail_url"], "https://i.ytimg.com/vi/x/hq.jpg"
        )
        self.assertEqual(result["provider"], "YouTube")
        self.assertEqual(result["source"], "oembed")
        self.assertIsNone(result["error"])
        self.assertEqual(seen["timeout"], 2.5)
        self.assertIn("youtube.com/oembed", seen["url"])
        self.assertIn(f"watch?v={VIDEO_ID}", seen["url"])
        self.assertIn("format=json", seen["url"])

    def test_default_opener_sends_user_agent_and_timeout(self):
        captured = {}

        class FakeResponse:
            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def read(self):
                return json.dumps({"title": "T", "author_name": "A"}).encode()

        def fake_urlopen(request, timeout=None):
            captured["url"] = request.full_url
            captured["ua"] = request.get_header("User-agent")
            captured["timeout"] = timeout
            return FakeResponse()

        with mock.patch.object(ingest.urllib.request, "urlopen", fake_urlopen):
            result = fetch_oembed(VIDEO_ID)
        self.assertTrue(result["ok"])
        self.assertEqual(result["provider"], "YouTube")  # defaulted
        self.assertTrue(captured["ua"])
        self.assertEqual(captured["timeout"], 5.0)

    def test_failure_returns_offline_with_exception_type_only(self):
        def opener(url, timeout):
            raise TimeoutError("secret-ish detail that must not leak")

        result = fetch_oembed(VIDEO_ID, opener=opener)
        self.assertFalse(result["ok"])
        self.assertEqual(result["source"], "offline")
        self.assertEqual(result["error"], "TimeoutError")
        self.assertNotIn("secret", result["error"])
        for key in ("title", "author", "thumbnail_url", "provider"):
            self.assertEqual(result[key], "")

    def test_bad_json_is_failure(self):
        result = fetch_oembed(VIDEO_ID, opener=lambda u, t: b"not json")
        self.assertFalse(result["ok"])
        self.assertEqual(result["source"], "offline")
        self.assertEqual(result["error"], "JSONDecodeError")

    def test_invalid_video_ids_never_touch_network(self):
        calls = []

        def opener(url, timeout):
            calls.append(url)
            return b"{}"

        for bad in ("", "short", "waytoolongvideoid", "has space!!", None, 123,
                    "abc/def1234", "dQw4w9WgXc*"):
            result = fetch_oembed(bad, opener=opener)
            self.assertFalse(result["ok"], bad)
            self.assertEqual(result["error"], "invalid video id")
            self.assertEqual(result["source"], "offline")
        self.assertEqual(calls, [])


class ValidateUploadTests(unittest.TestCase):
    def test_good_images_each_format(self):
        cases = [
            ("frame.png", PNG, "png", "image/png"),
            ("frame.jpg", JPEG, "jpg", "image/jpeg"),
            ("frame.JPEG", JPEG, "jpeg", "image/jpeg"),
            ("frame.webp", WEBP, "webp", "image/webp"),
            ("frame.gif", GIF, "gif", "image/gif"),
            ("archive.tar.png", PNG, "png", "image/png"),
        ]
        for filename, data, ext, content_type in cases:
            result = validate_upload(filename, data)
            self.assertTrue(result["ok"], filename)
            self.assertEqual(result["ext"], ext)
            self.assertEqual(result["content_type"], content_type)
            self.assertEqual(result["size"], len(data))
            self.assertIsNone(result["error"])

    def test_bad_magic_rejected(self):
        for filename, data in [
            ("frame.png", JPEG),          # jpeg bytes, png name
            ("frame.jpg", PNG),
            ("frame.webp", b"RIFF" + b"\x00" * 20),  # RIFF but not WEBP
            ("frame.gif", b"GIF00a" + b"\x00" * 10),
            ("frame.png", b"plain text, definitely not an image"),
        ]:
            result = validate_upload(filename, data)
            self.assertFalse(result["ok"], filename)
            self.assertIn("match", result["error"])

    def test_oversize_and_empty_and_bad_ext_rejected(self):
        self.assertFalse(validate_upload("a.png", PNG, max_bytes=10)["ok"])
        self.assertIn(
            "maximum", validate_upload("a.png", PNG, max_bytes=10)["error"]
        )
        self.assertFalse(validate_upload("a.png", b"")["ok"])
        self.assertFalse(validate_upload("a.exe", PNG)["ok"])
        self.assertFalse(validate_upload("noextension", PNG)["ok"])
        self.assertFalse(validate_upload(".png", PNG)["ok"])
        self.assertFalse(validate_upload("a.png", "not bytes")["ok"])
        self.assertFalse(validate_upload(None, PNG)["ok"])
        # exactly at the limit is fine
        self.assertTrue(validate_upload("a.png", PNG, max_bytes=len(PNG))["ok"])


class SaveUploadTests(unittest.TestCase):
    def test_saves_under_uuid_name(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp) / "frames"
            result = save_upload(base, "My Screenshot.PNG", PNG)
            self.assertTrue(result["ok"])
            self.assertTrue(result["stored_name"].endswith(".png"))
            self.assertEqual(result["relative_path"], result["stored_name"])
            self.assertNotIn("Screenshot", result["stored_name"])
            self.assertEqual(result["size"], len(PNG))
            self.assertEqual(result["content_type"], "image/png")
            self.assertIsNone(result["error"])
            stored = base / result["stored_name"]
            self.assertEqual(stored.read_bytes(), PNG)

    def test_traversal_filename_cannot_escape(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp) / "frames"
            result = save_upload(base, "../../evil.png", PNG)
            self.assertTrue(result["ok"])
            self.assertNotIn("/", result["stored_name"])
            self.assertNotIn("evil", result["stored_name"])
            self.assertTrue((base / result["stored_name"]).is_file())
            self.assertFalse((Path(tmp) / "evil.png").exists())
            self.assertFalse((Path(tmp).parent / "evil.png").exists())

    def test_invalid_upload_writes_nothing(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp) / "frames"
            result = save_upload(base, "evil.png", b"not a png at all")
            self.assertFalse(result["ok"])
            self.assertEqual(result["stored_name"], "")
            self.assertEqual(result["relative_path"], "")
            self.assertTrue(result["error"])
            self.assertFalse(base.exists() and any(base.iterdir()))


class TranscriptTests(unittest.TestCase):
    def test_bracketed_plain_and_hour_formats(self):
        text = (
            "[00:05] Player jumps over the gap\n"
            "00:12 Collect the coins\n"
            "intro line without a stamp\n"
            "later at 1:02:03 the boss appears\n"
            "[75:20] long video marker\n"
        )
        entries = parse_transcript_timestamps(text)
        self.assertEqual(len(entries), 4)
        self.assertEqual(
            entries[0],
            {"timestamp": "00:05", "seconds": 5,
             "text": "Player jumps over the gap"},
        )
        self.assertEqual(entries[1]["timestamp"], "00:12")
        self.assertEqual(entries[1]["seconds"], 12)
        self.assertEqual(entries[1]["text"], "Collect the coins")
        self.assertEqual(entries[2]["timestamp"], "62:03")
        self.assertEqual(entries[2]["seconds"], 3723)
        self.assertIn("boss", entries[2]["text"])
        self.assertEqual(entries[3]["timestamp"], "75:20")
        self.assertEqual(entries[3]["seconds"], 4520)

    def test_separator_and_padding_and_empty(self):
        entries = parse_transcript_timestamps("1:05 - dash separated\n\nnope")
        self.assertEqual(entries[0]["timestamp"], "01:05")
        self.assertEqual(entries[0]["text"], "dash separated")
        self.assertEqual(parse_transcript_timestamps(""), [])
        self.assertEqual(parse_transcript_timestamps(None), [])
        self.assertEqual(parse_transcript_timestamps("no stamps here"), [])


class ClampParamsTests(unittest.TestCase):
    def test_defaults(self):
        self.assertEqual(
            clamp_params(None),
            {
                "speed": 1.0, "gravity": 0.3, "enemy_count": 3,
                "collect_target": 10, "lives": 3, "timer_seconds": 0,
                "mode": "versus", "palette": "lime",
            },
        )
        self.assertEqual(clamp_params("garbage"), clamp_params({}))

    def test_clamping_to_ranges(self):
        params = clamp_params(
            {"speed": 99, "gravity": -1, "enemy_count": 99,
             "collect_target": 0, "lives": 100, "timer_seconds": 99999}
        )
        self.assertEqual(params["speed"], 2.0)
        self.assertEqual(params["gravity"], 0.0)
        self.assertEqual(params["enemy_count"], 8)
        self.assertEqual(params["collect_target"], 1)
        self.assertEqual(params["lives"], 9)
        self.assertEqual(params["timer_seconds"], 600)
        params = clamp_params({"speed": 0.01, "gravity": 5, "lives": 0})
        self.assertEqual(params["speed"], 0.5)
        self.assertEqual(params["gravity"], 1.0)
        self.assertEqual(params["lives"], 1)

    def test_aliases_and_string_numbers(self):
        params = clamp_params(
            {"enemyCount": "5", "collectTarget": 25, "timerSeconds": "90",
             "speed": "1.5"}
        )
        self.assertEqual(params["enemy_count"], 5)
        self.assertEqual(params["collect_target"], 25)
        self.assertEqual(params["timer_seconds"], 90)
        self.assertEqual(params["speed"], 1.5)
        # canonical key wins when both present
        self.assertEqual(
            clamp_params({"enemy_count": 2, "enemyCount": 7})["enemy_count"], 2
        )

    def test_invalid_values_fall_back_never_raise(self):
        params = clamp_params(
            {"speed": "fast", "gravity": None, "enemy_count": [3],
             "collect_target": float("nan"), "lives": True,
             "timer_seconds": float("inf"), "mode": "deathmatch",
             "palette": "beige"}
        )
        self.assertEqual(params, clamp_params({}))

    def test_mode_and_palette(self):
        self.assertEqual(clamp_params({"mode": "COOP"})["mode"], "coop")
        self.assertEqual(clamp_params({"mode": "co-op"})["mode"], "coop")
        self.assertEqual(clamp_params({"mode": "versus"})["mode"], "versus")
        for palette in ("lime", "amber", "cyan", "magenta", "mono"):
            self.assertEqual(
                clamp_params({"palette": palette.upper()})["palette"], palette
            )


class BuildSpecGenreTests(unittest.TestCase):
    def test_templates_constant(self):
        self.assertEqual(TEMPLATES, ("arena", "platformer", "racer", "snake"))

    def test_each_template_selected(self):
        cases = [
            ("Jump Quest", "A platformer where you hop and jump", "platformer"),
            ("Kart Kings", "Race your car, drive fast, finish each lap", "racer"),
            ("Snake.io clone", "Eat dots, grow tail longer", "snake"),
            ("Battle Box", "Fight in the arena and collect gems", "arena"),
            ("", "", "arena"),
        ]
        for title, description, expected in cases:
            result = build_spec(title=title, description=description)
            self.assertTrue(result["ok"])
            self.assertEqual(result["template"], expected, title)
            self.assertEqual(result["genre"], expected)
            self.assertEqual(result["source"], "deterministic")
            self.assertIsNone(result["error"])

    def test_controls_scoring_win_mention_numbers(self):
        for description in ("jump platform", "race car lap", "snake",
                            "arena fight"):
            result = build_spec(
                description=description + " collect 7 coins, 4 lives"
            )
            self.assertIn("7", result["scoring"])
            self.assertIn("7", result["win_condition"])
            self.assertIn("4", result["win_condition"])
            self.assertTrue(result["controls"])


class BuildSpecNumberTests(unittest.TestCase):
    def test_number_parsing(self):
        result = build_spec(
            description=(
                "Collect 15 coins, you have 5 lives, dodge 6 enemies, "
                "90 seconds timer, co-op mode"
            )
        )
        params = result["params"]
        self.assertEqual(params["collect_target"], 15)
        self.assertEqual(params["lives"], 5)
        self.assertEqual(params["enemy_count"], 6)
        self.assertEqual(params["timer_seconds"], 90)
        self.assertEqual(params["mode"], "coop")

    def test_number_variants_and_clamping(self):
        result = build_spec(
            description="Score 500 points with 99 enemies and a timer of 9999"
        )
        self.assertEqual(result["params"]["collect_target"], 50)
        self.assertEqual(result["params"]["enemy_count"], 8)
        self.assertEqual(result["params"]["timer_seconds"], 600)

        result = build_spec(description="Reach 20 to win, 2 minute timer")
        self.assertEqual(result["params"]["collect_target"], 20)
        self.assertEqual(result["params"]["timer_seconds"], 120)

    def test_metadata_title_and_params(self):
        result = build_spec(
            metadata={"title": "Snake Game", "params": {"enemyCount": 1,
                                                        "palette": "cyan"}}
        )
        self.assertEqual(result["template"], "snake")
        self.assertEqual(result["params"]["enemy_count"], 1)
        self.assertEqual(result["params"]["palette"], "cyan")


class BuildSpecRuleTests(unittest.TestCase):
    def test_transcript_timestamp_rule_is_high_confidence(self):
        result = build_spec(
            description="A fun game",
            transcript="[00:05] you jump over spikes\n[00:20] collect coins",
        )
        by_cat = rules_by_category(result)
        self.assertEqual(by_cat["jump"]["source"], "transcript")
        self.assertEqual(by_cat["jump"]["confidence"], "high")
        self.assertEqual(by_cat["jump"]["timestamp"], "00:05")
        self.assertEqual(by_cat["jump"]["seconds"], 5)
        self.assertEqual(by_cat["collect"]["timestamp"], "00:20")
        self.assertEqual(by_cat["collect"]["seconds"], 20)
        self.assertEqual(result["confidence"], "high")
        for rule in result["rules"]:
            self.assertEqual(rule["status"], "pending")
            self.assertTrue(rule["id"].startswith("r"))

    def test_description_rule_is_medium(self):
        result = build_spec(description="Collect coins and avoid enemies")
        by_cat = rules_by_category(result)
        self.assertEqual(by_cat["collect"]["source"], "description")
        self.assertEqual(by_cat["collect"]["confidence"], "medium")
        self.assertIsNone(by_cat["collect"]["timestamp"])
        self.assertIsNone(by_cat["collect"]["seconds"])
        self.assertEqual(by_cat["enemy"]["source"], "description")
        self.assertEqual(result["confidence"], "medium")

    def test_title_only_rule_is_low(self):
        result = build_spec(title="Coin Collectors")
        # "collectors" is not the collect keyword; use explicit title word
        result = build_spec(title="Collect Everything")
        by_cat = rules_by_category(result)
        self.assertEqual(by_cat["collect"]["source"], "title")
        self.assertEqual(by_cat["collect"]["confidence"], "low")
        self.assertEqual(result["confidence"], "low")

    def test_generic_rules_when_nothing_matches(self):
        result = build_spec(title="Mystery", description="Something happens")
        categories = [rule["category"] for rule in result["rules"]]
        self.assertEqual(categories, ["movement", "collect", "win"])
        for rule in result["rules"]:
            self.assertEqual(rule["source"], "inferred")
            self.assertEqual(rule["confidence"], "low")
        self.assertEqual(result["confidence"], "low")
        self.assertEqual(
            [rule["id"] for rule in result["rules"]], ["r1", "r2", "r3"]
        )

    def test_movement_and_win_inferred_when_unmentioned(self):
        result = build_spec(description="Collect coins")
        by_cat = rules_by_category(result)
        self.assertEqual(by_cat["movement"]["source"], "inferred")
        self.assertEqual(by_cat["win"]["source"], "inferred")
        self.assertEqual(by_cat["collect"]["source"], "description")

    def test_mechanic_categories(self):
        result = build_spec(
            description=(
                "Move and jump, collect coins, avoid enemies, timer "
                "countdown, multiplayer versus, score points, pass the "
                "checkpoint each lap, grow longer, win the game"
            )
        )
        categories = {rule["category"] for rule in result["rules"]}
        self.assertTrue(
            {"movement", "jump", "collect", "enemy", "timer",
             "multiplayer", "score", "win", "lap", "grow"} <= categories
        )


class BuildSpecVisionTests(unittest.TestCase):
    def test_vision_mock_merges_ahead_and_dedupes(self):
        def caller(frame_paths):
            self.assertEqual(frame_paths, ["a.png", "b.png"])
            return [
                {"text": "Player can double jump", "category": "jump"},
                "Collect 10 items to progress",  # duplicates deterministic
                {"text": "Player can double jump"},  # duplicates itself
            ]

        result = build_spec(
            description="Collect coins",
            frame_paths=["a.png", "b.png"],
            vision_caller=caller,
        )
        self.assertEqual(result["source"], "vision+deterministic")
        self.assertIsNone(result["error"])
        texts = [rule["text"] for rule in result["rules"]]
        self.assertEqual(texts[0], "Player can double jump")
        self.assertEqual(texts.count("Player can double jump"), 1)
        self.assertEqual(texts.count("Collect 10 items to progress"), 1)
        vision_rule = result["rules"][0]
        self.assertEqual(vision_rule["source"], "frame")
        self.assertEqual(vision_rule["confidence"], "medium")
        self.assertEqual(vision_rule["category"], "jump")
        self.assertEqual(vision_rule["status"], "pending")
        # ids renumbered sequentially after merge
        self.assertEqual(
            [rule["id"] for rule in result["rules"]],
            [f"r{i + 1}" for i in range(len(result["rules"]))],
        )

    def test_vision_failure_falls_back_to_deterministic(self):
        def caller(frame_paths):
            raise ConnectionError("boom with details")

        result = build_spec(
            description="Collect coins",
            frame_paths=["a.png"],
            vision_caller=caller,
        )
        self.assertTrue(result["ok"])
        self.assertEqual(result["source"], "deterministic")
        self.assertIn("vision failed", result["error"])
        self.assertIn("ConnectionError", result["error"])
        self.assertNotIn("boom", result["error"])
        self.assertIn("collect", rules_by_category(result))

    def test_vision_empty_result_is_failure(self):
        result = build_spec(
            description="Collect coins",
            frame_paths=["a.png"],
            vision_caller=lambda frames: [],
        )
        self.assertEqual(result["source"], "deterministic")
        self.assertIn("vision failed", result["error"])

    def test_frames_without_key_or_caller_stay_deterministic(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            result = build_spec(
                description="Collect coins", frame_paths=["a.png"]
            )
        self.assertEqual(result["source"], "deterministic")
        self.assertIn("vision unavailable", result["error"])

    def test_anthropic_vision_call_mocked(self):
        captured = {}

        class FakeResponse:
            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def read(self):
                payload = {
                    "content": [
                        {"type": "text",
                         "text": json.dumps(
                             [{"text": "Lava floors hurt the player",
                               "category": "enemy"}]
                         )}
                    ]
                }
                return json.dumps(payload).encode()

        def fake_urlopen(request, timeout=None):
            captured["url"] = request.full_url
            captured["key"] = request.get_header("X-api-key")
            captured["timeout"] = timeout
            captured["body"] = json.loads(request.data.decode())
            return FakeResponse()

        with tempfile.TemporaryDirectory() as tmp:
            frame = Path(tmp) / "frame.png"
            frame.write_bytes(PNG)
            env = {"ANTHROPIC_API_KEY": "test-key-not-real",
                   "ANTHROPIC_MODEL": "claude-test-model"}
            with mock.patch.dict(os.environ, env, clear=True), \
                    mock.patch.object(
                        spec.urllib.request, "urlopen", fake_urlopen
                    ):
                result = build_spec(
                    title="Lava Game",
                    description="Collect coins",
                    frame_paths=[str(frame)],
                )

        self.assertEqual(result["source"], "vision+deterministic")
        self.assertEqual(result["rules"][0]["text"],
                         "Lava floors hurt the player")
        self.assertEqual(result["rules"][0]["source"], "frame")
        self.assertEqual(captured["key"], "test-key-not-real")
        self.assertEqual(captured["timeout"], 30)
        self.assertEqual(captured["body"]["model"], "claude-test-model")
        image_block = captured["body"]["messages"][0]["content"][0]
        self.assertEqual(image_block["source"]["media_type"], "image/png")
        self.assertTrue(image_block["source"]["data"])
        # key never leaks into the result
        self.assertNotIn("test-key-not-real", json.dumps(result))


if __name__ == "__main__":
    unittest.main()
