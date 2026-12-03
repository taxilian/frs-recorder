import copy
import json
import os
from pathlib import Path
import subprocess
import tempfile
import threading
import unittest
from unittest.mock import patch

import recorder
import voice_gate


def short_mp3(path):
    """A tiny tagless MP3, like a short RTLSDR-Airband transmission."""
    subprocess.run([
        "ffmpeg", "-nostdin", "-v", "error", "-f", "lavfi", "-i",
        "sine=frequency=600:duration=0.1", "-ar", "16000", "-ac", "1",
        "-b:a", "32k", "-write_xing", "0", "-id3v2_version", "0",
        "-y", str(path),
    ], check=True, timeout=10)


class VoiceGateTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(
            dir="/tmp/opencode" if Path("/tmp/opencode").is_dir() else None
        )
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.config = recorder.validate_config(
            {"channels": [{"number": 1}], "recording": {"directory": "audio"},
             "voice": {"enabled": True}}, self.root
        )
        recorder.prepare_directories(self.config)
        self.source = recorder.work_directory(self.config) / (
            "incoming/FRS01/FRS01_462562500Hz_20261125_120000.mp3"
        )
        self.source.write_bytes(b"staged audio")

    def test_centisecond_conversion_and_overlap_union(self):
        output = (
            "Detected 2 speech segments:\n"
            "Speech segment 0: start = 10.00, end = 50.00\n"
            "Speech segment 1: start = 40.00, end = 90.00\n"
        )
        self.assertAlmostEqual(voice_gate.speech_duration(output, 1), 0.8)
        self.assertEqual(voice_gate.speech_duration("Detected 0 speech segments:\n", 1), 0)

    def test_short_mp3_decodes_for_screening_without_changing_source(self):
        short_mp3(self.source)
        before = self.source.read_bytes()
        original = voice_gate.run_command

        def run(command, stop, timeout):
            if command[0] == "/usr/bin/ffmpeg":
                self.assertEqual(command[command.index("-f") + 1], "mp3")
                return original(command, stop, timeout)
            return "Detected 0 speech segments:\n"

        with patch("voice_gate.check_resources"), patch("voice_gate.run_command", side_effect=run):
            result = voice_gate.analyze(self.source, self.config["voice"],
                                        recorder.work_directory(self.config), threading.Event())
        self.assertGreater(result["audio_seconds"], 0)
        self.assertFalse(result["accepted"])
        self.assertEqual(self.source.read_bytes(), before)

    def test_invalid_output_is_not_silently_treated_as_no_speech(self):
        for output in (
            "", "error", "Detected 1 speech segments:\n",
            "Detected 1 speech segments:\nSpeech segment 0: start = 30.00, end = 20.00",
            "Detected 1 speech segments:\nSpeech segment 0: start = 0.00, end = 200.00",
        ):
            with self.assertRaises(ValueError):
                voice_gate.speech_duration(output, 1)

    def test_voice_settings_are_validated(self):
        for key, value in (
            ("enabled", "true"), ("threshold", 0), ("threshold", 1),
            ("threshold", float("nan")), ("min_speech_seconds", 0),
            ("min_speech_fraction", 1.1), ("typo", True),
        ):
            with self.subTest(key=key):
                with self.assertRaises(ValueError):
                    recorder.validate_config(
                        {"channels": [{"number": 1}], "voice": {key: value}}, self.root
                    )

    def test_noise_is_removed_from_staging_never_published(self):
        native = Path(str(self.source) + ".json")
        native.write_text('{"ctcss":{"status":"not_detected","tone_hz":null}}')
        result = {"accepted": False, "speech_seconds": 0, "audio_seconds": 2,
                  "speech_fraction": 0}
        with patch("recorder.voice_gate.analyze", return_value=result):
            with self.assertLogs("frs-recorder") as logs:
                self.assertEqual(recorder.publish_completed(self.config), 0)
        self.assertTrue(any("Rejected " in line for line in logs.output))
        self.assertFalse(self.source.exists())
        self.assertFalse(native.exists())
        self.assertEqual(list((self.root / "audio").rglob("*")), [])

    def test_accepted_speech_gets_json_measurement(self):
        result = {"accepted": True, "speech_seconds": 0.5, "audio_seconds": 2,
                  "speech_fraction": 0.25}
        with patch("recorder.voice_gate.analyze", return_value=result):
            self.assertEqual(recorder.publish_completed(self.config), 1)
        audio = next((self.root / "audio").rglob("*.mp3"))
        metadata = json.loads(audio.with_suffix(".json").read_text())
        self.assertEqual(metadata["voice_activity"], result)

    def test_classifier_error_preserves_audio_and_throttles_retry(self):
        retry = {}
        with patch("recorder.voice_gate.analyze", side_effect=RuntimeError("model error")) as analyze:
            self.assertEqual(recorder.publish_completed(self.config, retry_after=retry), 0)
            self.assertEqual(recorder.publish_completed(self.config, retry_after=retry), 0)
            analyze.assert_called_once()
        self.assertTrue(self.source.exists())
        self.assertEqual(list((self.root / "audio").rglob("*.mp3")), [])

    def test_cancellation_preserves_staged_recording(self):
        with patch("recorder.voice_gate.analyze", side_effect=InterruptedError("stopped")):
            self.assertEqual(recorder.publish_completed(self.config), 0)
        self.assertTrue(self.source.exists())

    def test_existing_saved_audio_is_not_screened_or_deleted(self):
        self.source.unlink()
        saved = self.root / "audio/FRS01/2026-11-25/12/120000.mp3"
        saved.parent.mkdir(parents=True)
        saved.write_bytes(b"existing saved audio")
        with patch("recorder.voice_gate.analyze") as analyze:
            self.assertEqual(recorder.publish_completed(self.config), 0)
            analyze.assert_not_called()
        self.assertEqual(saved.read_bytes(), b"existing saved audio")

    def test_legacy_saved_layout_is_not_subject_to_rejection(self):
        legacy = self.root / "audio" / self.source.name
        self.source.replace(legacy)
        with patch("recorder.voice_gate.analyze") as analyze:
            self.assertEqual(recorder.publish_completed(self.config), 1)
            analyze.assert_not_called()

    def test_disabled_gate_preserves_previous_behavior(self):
        self.config["voice"]["enabled"] = False
        with patch("recorder.voice_gate.analyze") as analyze:
            self.assertEqual(recorder.publish_completed(self.config), 1)
            analyze.assert_not_called()


@unittest.skipUnless(os.environ.get("VAD_SMOKE_TEST") == "1",
                     "set VAD_SMOKE_TEST=1 to test the installed Silero model")
class RealVoiceGateTests(unittest.TestCase):
    def test_speech_passes_and_noise_silence_tones_are_rejected(self):
        config = recorder.load_config(Path(__file__).with_name("config.toml"))
        voice_gate.check_resources(config["voice"])
        with tempfile.TemporaryDirectory(dir="/tmp/opencode") as temporary:
            root = Path(temporary)
            fixtures = {
                "speech": ["-i", "/home/richard/whisper.cpp/samples/jfk.wav"],
                "silence": ["-f", "lavfi", "-i", "anullsrc=r=16000:cl=mono", "-t", "3"],
                "white_noise": ["-f", "lavfi", "-i", "anoisesrc=color=white:amplitude=0.3:r=16000:d=3"],
                "pink_noise": ["-f", "lavfi", "-i", "anoisesrc=color=pink:amplitude=0.3:r=16000:d=3"],
                "tone": ["-f", "lavfi", "-i", "sine=frequency=100:duration=3:sample_rate=16000"],
                "voice_frequency_tone": ["-f", "lavfi", "-i", "sine=frequency=900:duration=3:sample_rate=16000"],
            }
            for name, arguments in fixtures.items():
                with self.subTest(name=name):
                    source = root / (name + ".mp3")
                    subprocess.run(
                        ["ffmpeg", "-v", "error", *arguments, "-ar", "16000", "-ac", "1", str(source)],
                        check=True, timeout=10,
                    )
                    before = source.read_bytes()
                    result = voice_gate.analyze(source, config["voice"], root, threading.Event())
                    print(f"\n{name}: {result}")
                    self.assertEqual(result["accepted"], name == "speech")
                    self.assertEqual(source.read_bytes(), before)

    def test_long_noise_with_too_little_speech_fails_fraction_requirement(self):
        config = recorder.load_config(Path(__file__).with_name("config.toml"))
        settings = copy.deepcopy(config["voice"])
        settings["min_speech_fraction"] = 0.99
        with tempfile.TemporaryDirectory(dir="/tmp/opencode") as temporary:
            root = Path(temporary)
            result = voice_gate.analyze(
                Path("/home/richard/whisper.cpp/samples/jfk.wav"),
                settings, root, threading.Event(),
            )
            self.assertGreater(result["speech_seconds"], settings["min_speech_seconds"])
            self.assertFalse(result["accepted"])


if __name__ == "__main__":
    unittest.main()
