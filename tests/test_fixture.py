import re
import shutil
import tempfile
import unittest
from pathlib import Path

from revive.fixture import (
    SYNTHETIC_TITLE,
    ensure_fixture,
    generate_synthetic_video,
    synthetic_description,
    synthetic_transcript,
)
from revive.spec import build_spec

HAS_FFMPEG = Path("/usr/bin/ffmpeg").exists() or shutil.which("ffmpeg") is not None


class SyntheticTextTests(unittest.TestCase):
    def test_transcript_has_timestamps_on_every_line(self):
        lines = [line for line in synthetic_transcript().splitlines() if line.strip()]
        self.assertGreaterEqual(len(lines), 8)
        for line in lines:
            self.assertRegex(line, r"^\[\d{2}:\d{2}\] ")
        stamps = [re.match(r"\[(\d{2}):(\d{2})\]", line).groups() for line in lines]
        seconds = [int(m) * 60 + int(s) for m, s in stamps]
        self.assertEqual(seconds, sorted(seconds))

    def test_transcript_mentions_mechanics(self):
        text = synthetic_transcript().lower()
        for keyword in (
            "collect 8 gems",
            "patrol robots",
            "avoid",
            "jump",
            "platforms",
            "key",
            "open the door",
            "shoot the boss",
            "health bar",
            "combo multiplier",
            "90 seconds",
            "timer",
            "3 lives",
        ):
            self.assertIn(keyword, text)

    def test_labels_are_clearly_synthetic(self):
        self.assertIn("synthetic", SYNTHETIC_TITLE.lower())
        description = synthetic_description().lower()
        self.assertIn("synthetic fixture", description)
        self.assertIn("generated locally", description)
        self.assertIn("no copyrighted footage", description)
        self.assertIn("synthetic", synthetic_transcript().lower())

    def test_spec_detection_finds_mechanics(self):
        spec = build_spec(
            title=SYNTHETIC_TITLE,
            description=synthetic_description(),
            transcript=synthetic_transcript(),
        )
        self.assertEqual(spec["template"], "platformer")
        self.assertEqual(spec["params"]["collect_target"], 8)
        self.assertEqual(spec["params"]["lives"], 3)
        self.assertEqual(spec["params"]["timer_seconds"], 90)
        categories = {rule["category"] for rule in spec["rules"]}
        self.assertTrue(
            {"movement", "jump", "collect", "enemy", "timer", "score", "win"}
            <= categories
        )


@unittest.skipUnless(HAS_FFMPEG, "ffmpeg not available")
class SyntheticVideoTests(unittest.TestCase):
    def test_generate_video_creates_nonempty_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "nested" / "synthetic.mp4"
            result = generate_synthetic_video(target, seconds=2, width=320, height=240)
            self.assertTrue(result["ok"], result["error"])
            self.assertIsNone(result["error"])
            self.assertEqual(result["path"], str(target))
            self.assertTrue(target.is_file())
            self.assertGreater(target.stat().st_size, 0)
            self.assertEqual(result["size"], target.stat().st_size)

    def test_ensure_fixture_generates_then_reuses(self):
        with tempfile.TemporaryDirectory() as tmp:
            first = ensure_fixture(tmp)
            self.assertTrue(first["ok"], first["error"])
            self.assertTrue(first["synthetic"])
            self.assertEqual(first["title"], SYNTHETIC_TITLE)
            self.assertEqual(first["transcript"], synthetic_transcript())
            self.assertEqual(first["description"], synthetic_description())
            video = Path(first["video_path"])
            self.assertEqual(video, Path(tmp) / "fixtures" / "synthetic-revival.mp4")
            self.assertGreater(video.stat().st_size, 0)
            mtime = video.stat().st_mtime_ns
            size = video.stat().st_size

            second = ensure_fixture(tmp)
            self.assertTrue(second["ok"], second["error"])
            self.assertEqual(second["video_path"], first["video_path"])
            self.assertEqual(video.stat().st_mtime_ns, mtime)
            self.assertEqual(video.stat().st_size, size)

    def test_ensure_fixture_regenerates_empty_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            video = Path(tmp) / "fixtures" / "synthetic-revival.mp4"
            video.parent.mkdir(parents=True)
            video.write_bytes(b"")
            result = ensure_fixture(tmp)
            self.assertTrue(result["ok"], result["error"])
            self.assertGreater(video.stat().st_size, 0)


class FixtureErrorTests(unittest.TestCase):
    def test_ensure_fixture_requires_data_dir(self):
        result = ensure_fixture("")
        self.assertFalse(result["ok"])
        self.assertTrue(result["synthetic"])
        self.assertIsNotNone(result["error"])

    def test_generate_rejects_nonpositive_seconds(self):
        with tempfile.TemporaryDirectory() as tmp:
            result = generate_synthetic_video(Path(tmp) / "x.mp4", seconds=0)
            self.assertFalse(result["ok"])
            self.assertEqual(result["size"], 0)
            self.assertIsNotNone(result["error"])


if __name__ == "__main__":
    unittest.main()
