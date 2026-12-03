import json
from pathlib import Path
import tempfile
import unittest

import recorder
import talkabout


class TalkaboutTests(unittest.TestCase):
    def test_verified_mapping(self):
        self.assertEqual(len(talkabout.CODE_TO_HZ), 38)
        self.assertEqual(len(talkabout.HZ_TO_CODE), 38)
        self.assertEqual(talkabout.CODE_TO_HZ[1], 67.0)
        self.assertEqual(talkabout.CODE_TO_HZ[8], 88.5)
        self.assertEqual(talkabout.CODE_TO_HZ[12], 100.0)
        self.assertEqual(talkabout.CODE_TO_HZ[20], 131.8)
        self.assertEqual(talkabout.CODE_TO_HZ[24], 151.4)
        self.assertEqual(talkabout.CODE_TO_HZ[38], 250.3)
        self.assertTrue(set(talkabout.HZ_TO_CODE).issubset(recorder.CTCSS_TONES))
        for code, tone in talkabout.CODE_TO_HZ.items():
            self.assertEqual(talkabout.detected_code(
                {"status": "detected", "tone_hz": tone, "tones_hz": [tone]}
            ), code)

    def test_unknown_multiple_or_unmapped_tones_are_not_labeled(self):
        for metadata in (
            {"status": "undetermined", "tone_hz": 131.8},
            {"status": "not_detected", "tone_hz": None},
            {"status": "multiple", "tone_hz": 131.8, "tones_hz": [131.8, 100.0]},
            {"status": "detected", "tone_hz": 131.8, "tones_hz": [131.8, 100.0]},
            {"status": "detected", "tone_hz": 69.3},
            {"status": "detected", "tone_hz": 254.1},
            {"status": "detected", "tone_hz": "131.8"},
            {"status": "detected", "tone_hz": True},
            {"required_hz": 131.8},
        ):
            self.assertIsNone(talkabout.detected_code(metadata))

    def test_tone_20_filename_siblings_and_collision_suffix(self):
        with tempfile.TemporaryDirectory(
            dir="/tmp/opencode" if Path("/tmp/opencode").is_dir() else None
        ) as temporary:
            root = Path(temporary)
            config = recorder.validate_config({"channels": [{"number": 1}]}, root)
            recorder.prepare_directories(config)
            for index in range(2):
                source = recorder.work_directory(config) / (
                    "incoming/FRS01/FRS01_462562500Hz_20261125_115017.mp3"
                )
                source.write_bytes(f"audio {index}".encode())
                Path(str(source) + ".json").write_text(json.dumps({
                    "ctcss": {"status": "detected", "tone_hz": 131.8, "tones_hz": [131.8]}
                }))
                self.assertEqual(recorder.publish_completed(config), 1)
            files = sorted(config["recording"]["directory"].rglob("*.mp3"))
            self.assertEqual(len(files), 2)
            self.assertTrue(files[0].stem.endswith("-20-dup02"))
            self.assertTrue(files[1].stem.endswith("-20"))
            for audio in files:
                metadata = json.loads(audio.with_suffix(".json").read_text())
                self.assertEqual(metadata["ctcss"]["talkabout_code"], 20)
                self.assertEqual(metadata["ctcss"]["tone_hz"], 131.8)

    def test_no_tone_keeps_plain_timestamp(self):
        source = Path("FRS01_462562500Hz_20261125_115017.mp3")
        destination = recorder.destination_path(Path("/recordings"), source)
        self.assertRegex(destination.name, r"^\d{6}\.mp3$")


if __name__ == "__main__":
    unittest.main()
