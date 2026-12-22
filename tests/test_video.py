"""Tests for revive.video. Synthetic ffmpeg video, no network."""

import os
import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from revive import video
from revive.video import (
    ALLOWED_VIDEO_EXTS,
    MAX_VIDEO_BYTES,
    analyze_frames,
    delete_artifacts,
    extract_frames,
    probe_video,
    save_video,
    validate_video,
)

FFMPEG = shutil.which("ffmpeg") or (
    "/usr/bin/ffmpeg" if os.path.exists("/usr/bin/ffmpeg") else None
)
FFPROBE = shutil.which("ffprobe") or (
    "/usr/bin/ffprobe" if os.path.exists("/usr/bin/ffprobe") else None
)

# Header-only fixtures: enough for magic-byte validation.
MP4_HEADER = b"\x00\x00\x00\x18ftypisom\x00\x00\x00\x00isomiso2" + b"\x00" * 32
MOV_HEADER = b"\x00\x00\x00\x14ftypqt  \x00\x00\x00\x00qt  " + b"\x00" * 32
WEBM_HEADER = b"\x1a\x45\xdf\xa3" + b"\x00" * 32
HEX_COLOR = re.compile(r"^#[0-9a-f]{6}$")


@unittest.skipUnless(FFMPEG and FFPROBE, "ffmpeg/ffprobe not available")
class SyntheticVideoMixin:
    """Generate one tiny testsrc mp4 per class, shared by its tests."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls._tmp = tempfile.TemporaryDirectory()
        cls.workdir = Path(cls._tmp.name)
        cls.video_path = cls.workdir / "clip.mp4"
        completed = subprocess.run(
            [
                FFMPEG, "-v", "error", "-y",
                "-f", "lavfi",
                "-i", "testsrc=size=160x120:rate=10:duration=2",
                "-c:v", "mpeg4", "-pix_fmt", "yuv420p",
                str(cls.video_path),
            ],
            capture_output=True,
            timeout=30,
        )
        if completed.returncode != 0 or not cls.video_path.is_file():
            raise unittest.SkipTest("could not generate synthetic video")
        cls.raw = cls.video_path.read_bytes()

    @classmethod
    def tearDownClass(cls):
        cls._tmp.cleanup()
        super().tearDownClass()


class ValidateVideoTests(unittest.TestCase):
    def test_constants(self):
        self.assertEqual(MAX_VIDEO_BYTES, 50 * 1024 * 1024)
        self.assertEqual(set(ALLOWED_VIDEO_EXTS), {"mp4", "webm", "mov"})

    def test_good_headers(self):
        cases = [
            ("clip.mp4", MP4_HEADER, "mp4"),
            ("clip.MP4", MP4_HEADER, "mp4"),
            ("clip.mov", MOV_HEADER, "mov"),
            ("clip.webm", WEBM_HEADER, "webm"),
        ]
        for filename, raw, container in cases:
            with self.subTest(filename=filename):
                result = validate_video(filename, raw)
                self.assertTrue(result["ok"], result)
                self.assertIsNone(result["error"])
                self.assertEqual(result["container"], container)
                self.assertEqual(result["ext"], filename.rsplit(".", 1)[1].lower())

    def test_rejects_empty_bad_ext_and_wrong_magic(self):
        for filename, raw in [
            ("clip.mp4", b""),
            ("clip.avi", MP4_HEADER),
            ("clip", MP4_HEADER),
            ("clip.mp4", b"not a video at all, just text padding...."),
            ("clip.webm", b"\x00" * 64),
            ("clip.mp4", None),
        ]:
            with self.subTest(filename=filename):
                result = validate_video(filename, raw)
                self.assertFalse(result["ok"])
                self.assertTrue(result["error"])

    def test_rejects_extension_container_mismatch(self):
        self.assertFalse(validate_video("clip.mp4", WEBM_HEADER)["ok"])
        self.assertFalse(validate_video("clip.mov", WEBM_HEADER)["ok"])
        self.assertFalse(validate_video("clip.webm", MP4_HEADER)["ok"])
        self.assertFalse(validate_video("clip.webm", MOV_HEADER)["ok"])

    def test_oversize_rejected_with_patched_limit(self):
        with mock.patch.object(video, "MAX_VIDEO_BYTES", 16):
            result = validate_video("clip.mp4", MP4_HEADER)
        self.assertFalse(result["ok"])
        self.assertIn("size", result["error"])


class SaveProbeExtractTests(SyntheticVideoMixin, unittest.TestCase):
    def test_real_video_validates(self):
        result = validate_video("clip.mp4", self.raw)
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["container"], "mp4")

    def test_save_traversal_name_is_sanitized(self):
        with tempfile.TemporaryDirectory() as tmp:
            result = save_video(tmp, "../../evil.mp4", self.raw)
            self.assertTrue(result["ok"], result)
            self.assertEqual(result["size"], len(self.raw))
            self.assertEqual(result["ext"], "mp4")
            self.assertNotIn("/", result["stored_name"])
            self.assertNotIn("evil", result["stored_name"])
            stored = Path(tmp) / "videos" / result["stored_name"]
            self.assertTrue(stored.is_file())
            self.assertEqual(stored.read_bytes(), self.raw)
            # Nothing escaped the upload dir.
            self.assertFalse((Path(tmp).parent / "evil.mp4").exists())
            self.assertEqual(
                [p.name for p in Path(tmp).iterdir()], ["videos"]
            )

    def test_save_rejects_invalid_and_writes_nothing(self):
        with tempfile.TemporaryDirectory() as tmp:
            result = save_video(tmp, "clip.mp4", b"junk" * 16)
            self.assertFalse(result["ok"])
            self.assertEqual(result["stored_name"], "")
            self.assertEqual(list(Path(tmp).rglob("*")), [])

    def test_probe(self):
        result = probe_video(self.video_path)
        self.assertTrue(result["ok"], result)
        self.assertIsNone(result["error"])
        self.assertAlmostEqual(result["duration"], 2.0, delta=0.5)
        self.assertEqual(result["width"], 160)
        self.assertEqual(result["height"], 120)
        self.assertTrue(result["codec"])

    def test_probe_missing_and_corrupt(self):
        self.assertFalse(probe_video(self.workdir / "nope.mp4")["ok"])
        corrupt = self.workdir / "corrupt.mp4"
        corrupt.write_bytes(MP4_HEADER)
        result = probe_video(corrupt)
        self.assertFalse(result["ok"])
        self.assertTrue(result["error"])

    def test_extract_frames(self):
        frames_dir = self.workdir / "frames"
        frames = extract_frames(self.video_path, frames_dir, max_frames=4)
        self.assertEqual(len(frames), 4)
        seconds = [frame["seconds"] for frame in frames]
        self.assertEqual(seconds, sorted(seconds))
        for frame in frames:
            self.assertIsInstance(frame["seconds"], float)
            self.assertGreaterEqual(frame["seconds"], 0.0)
            self.assertLess(frame["seconds"], 2.0)  # never the exact end
            self.assertRegex(frame["timestamp"], r"^\d{2}:\d{2}$")
            self.assertTrue(Path(frame["path"]).is_file())
            self.assertGreater(Path(frame["path"]).stat().st_size, 0)
            self.assertEqual(Path(frame["path"]).name, frame["filename"])
        # Unique filenames, and a second call does not collide.
        again = extract_frames(self.video_path, frames_dir, max_frames=4)
        names = {frame["filename"] for frame in frames + again}
        self.assertEqual(len(names), 8)

    def test_extract_missing_video_returns_empty(self):
        frames = extract_frames(
            self.workdir / "nope.mp4", self.workdir / "frames2"
        )
        self.assertEqual(frames, [])


class AnalyzeFramesTests(SyntheticVideoMixin, unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.frames = extract_frames(
            cls.video_path, cls.workdir / "analysis-frames", max_frames=4
        )
        cls.frame_paths = [frame["path"] for frame in cls.frames]

    def assert_analysis_shape(self, result):
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["label"], "deterministic frame analysis")
        self.assertIn(result["method"], ("pillow", "ffmpeg-ppm"))
        self.assertGreaterEqual(len(result["palette"]), 1)
        self.assertLessEqual(len(result["palette"]), 5)
        for color in result["palette"]:
            self.assertRegex(color, HEX_COLOR)
        self.assertGreaterEqual(result["brightness"], 0.0)
        self.assertLessEqual(result["brightness"], 1.0)
        self.assertGreaterEqual(result["motion_estimate"], 0.0)
        self.assertLessEqual(result["motion_estimate"], 1.0)
        self.assertEqual(len(result["frames"]), len(self.frame_paths))
        for frame in result["frames"]:
            self.assertGreaterEqual(frame["brightness"], 0.0)
            self.assertLessEqual(frame["brightness"], 1.0)
            self.assertRegex(frame["dominant"], HEX_COLOR)

    def test_analyze_extracted_frames(self):
        self.assertEqual(len(self.frame_paths), 4)
        result = analyze_frames(self.frame_paths)
        self.assert_analysis_shape(result)
        # testsrc changes every frame, so motion and brightness are real.
        self.assertGreater(result["motion_estimate"], 0.0)
        self.assertGreater(result["brightness"], 0.0)
        # Deterministic: same input, same numbers.
        self.assertEqual(result, analyze_frames(self.frame_paths))

    def test_analyze_ffmpeg_ppm_fallback(self):
        with mock.patch.object(video, "_try_import_pillow", return_value=None):
            result = analyze_frames(self.frame_paths)
        self.assertEqual(result["method"], "ffmpeg-ppm")
        self.assert_analysis_shape(result)
        self.assertGreater(result["motion_estimate"], 0.0)

    def test_analyze_single_and_empty(self):
        single = analyze_frames(self.frame_paths[:1])
        self.assertTrue(single["ok"])
        self.assertEqual(single["motion_estimate"], 0.0)
        self.assertEqual(len(single["frames"]), 1)

        empty = analyze_frames([])
        self.assertFalse(empty["ok"])
        self.assertEqual(empty["palette"], [])
        self.assertEqual(empty["brightness"], 0.0)
        self.assertEqual(empty["motion_estimate"], 0.0)
        self.assertEqual(empty["frames"], [])

        missing = analyze_frames([str(self.workdir / "nope.jpg")])
        self.assertFalse(missing["ok"])
        self.assertEqual(missing["frames"], [])


class DeleteArtifactsTests(unittest.TestCase):
    def test_deletes_only_files_and_ignores_missing(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            one = root / "one.jpg"
            two = root / "two.mp4"
            subdir = root / "frames"
            subdir.mkdir()
            (subdir / "keep.jpg").write_bytes(b"x")
            one.write_bytes(b"x")
            two.write_bytes(b"x")

            deleted = delete_artifacts(
                [one, str(two), root / "missing.jpg", subdir, None]
            )
            self.assertEqual(deleted, 2)
            self.assertFalse(one.exists())
            self.assertFalse(two.exists())
            self.assertTrue((subdir / "keep.jpg").exists())

    def test_single_path_and_empty(self):
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "solo.jpg"
            target.write_bytes(b"x")
            self.assertEqual(delete_artifacts(target), 1)
            self.assertFalse(target.exists())
        self.assertEqual(delete_artifacts([]), 0)
        self.assertEqual(delete_artifacts(None), 0)


if __name__ == "__main__":
    unittest.main()
