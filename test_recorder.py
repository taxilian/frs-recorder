import copy
import errno
import json
import os
from pathlib import Path
import subprocess
import tempfile
import time
import unittest
from unittest.mock import patch

import recorder


class RecorderTests(unittest.TestCase):
    def setUp(self):
        previous_tz = os.environ.get("TZ")
        os.environ["TZ"] = "UTC"
        time.tzset()

        def restore_timezone():
            if previous_tz is None:
                os.environ.pop("TZ", None)
            else:
                os.environ["TZ"] = previous_tz
            time.tzset()

        self.addCleanup(restore_timezone)
        self.temp = tempfile.TemporaryDirectory(
            dir="/tmp/opencode" if Path("/tmp/opencode").is_dir() else None
        )
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.settings = {
            "receiver": {"serial": "00000001", "gain_db": 25.4},
            "recording": {"directory": "audio"},
            "channels": [{"number": n} for n in (1, 2, 3, 4)],
        }
        self.config = self.load()
        recorder.prepare_directories(self.config)

    def load(self, settings=None):
        return recorder.validate_config(
            copy.deepcopy(self.settings if settings is None else settings), self.root
        )

    def source(self, filename="FRS01_462562500Hz_20261124_120000.mp3"):
        path = recorder.work_directory(self.config) / "incoming/FRS01" / filename
        path.write_bytes(b"completed audio")
        return path

    def test_allowed_channels_and_frequencies(self):
        self.assertEqual(recorder.FREQUENCIES[1], 462562500)
        self.assertEqual(recorder.FREQUENCIES[7], 462712500)
        self.assertEqual(recorder.FREQUENCIES[15], 462550000)
        self.assertEqual(recorder.FREQUENCIES[22], 462725000)
        for n in recorder.FREQUENCIES:
            self.settings["channels"] = [{"number": n}]
            self.assertEqual(self.load()["channels"][0]["number"], n)

    def test_rejects_invalid_channels_and_counts(self):
        for channels in ([], [1, 2, 3, 4, 5], [1, 1], [True], ["1"],
                         *([n] for n in range(8, 15)), [0], [23]):
            with self.subTest(channels=channels):
                self.settings["channels"] = [{"number": n} for n in channels]
                with self.assertRaises(ValueError):
                    self.load()

    def test_rejects_invalid_settings_and_unknown_keys(self):
        for section, key, value in (
            ("receiver", "gain_db", float("nan")),
            ("receiver", "gain_db", 60),
            ("receiver", "serial", 'bad";'),
            ("receiver", "correction_ppm", 1.2),
            ("recording", "hang_seconds", 0),
            ("recording", "minimum_file_seconds", 0.5),
            ("recording", "maximum_file_seconds", 1),
            ("recording", "drop_shorter_than_seconds", -1),
            ("recording", "minimum_free_mb", -1),
            ("recording", "database", "unwanted.sqlite3"),
        ):
            with self.subTest(key=key):
                settings = copy.deepcopy(self.settings)
                settings[section][key] = value
                with self.assertRaises(ValueError):
                    self.load(settings)

    def test_squelch_modes(self):
        self.settings["channels"][0]["squelch_dbfs"] = -35
        self.assertIn("squelch_threshold = -35;", recorder.render_config(self.load()))
        self.settings["channels"][0]["squelch_snr_db"] = 10
        with self.assertRaises(ValueError):
            self.load()

    def test_ctcss_is_optional_per_channel_and_validated(self):
        self.settings["channels"][0]["ctcss_hz"] = 100
        config = self.load()
        output = recorder.render_config(config)
        self.assertEqual(output.count("ctcss = 100.0;"), 1)
        self.assertEqual(output.count("ctcss_metadata = true;"), 4)
        for invalid in (True, "100.0", 0, 38, 105.0, float("nan")):
            self.settings["channels"][0]["ctcss_hz"] = invalid
            with self.assertRaises(ValueError):
                self.load()

    def test_detected_tone_sidecar_is_published_with_audio(self):
        source = self.source()
        Path(str(source) + ".json").write_text(json.dumps({
            "ctcss": {"status": "detected", "tone_hz": 88.5,
                      "tones_hz": [88.5], "source": "pre_mp3_audio"}
        }))
        with self.assertLogs("frs-recorder", level="INFO") as logs:
            self.assertEqual(recorder.publish_completed(self.config), 1)
        self.assertTrue(any("CTCSS: 88.5 Hz" in line for line in logs.output))
        target = self.root / "audio/FRS01/2026-11-24/12/120000-8.mp3"
        metadata = json.loads(target.with_suffix(".json").read_text())
        self.assertEqual(metadata["channel"], 1)
        self.assertEqual(metadata["ctcss"]["tone_hz"], 88.5)
        self.assertEqual(metadata["ctcss"]["talkabout_code"], 8)
        self.assertIsNone(metadata["ctcss"]["required_hz"])
        self.assertFalse(Path(str(source) + ".json").exists())

    def test_metadata_exists_before_audio_becomes_visible(self):
        self.source()
        link = os.link

        def check_link(source, destination):
            destination = Path(destination)
            if destination.suffix == ".mp3":
                self.assertTrue(destination.with_suffix(".json").exists())
            return link(source, destination)

        with patch("recorder.os.link", side_effect=check_link):
            self.assertEqual(recorder.publish_completed(self.config), 1)

    def test_existing_json_is_not_overwritten_and_reserves_filename(self):
        source = self.source()
        target = recorder.destination_path(self.root / "audio", source)
        target.parent.mkdir(parents=True)
        target.with_suffix(".json").write_text('{"manual":true}')
        self.assertEqual(recorder.publish_completed(self.config), 1)
        self.assertEqual(target.with_suffix(".json").read_text(), '{"manual":true}')
        self.assertTrue(target.with_name("120000-dup02.mp3").exists())

    def test_metadata_only_interruption_recovers_same_filename(self):
        source = self.source()
        target = recorder.destination_path(self.root / "audio", source)
        target.parent.mkdir(parents=True)
        recorder.write_metadata(target.with_suffix(".json"),
                                recorder.recording_metadata(source, self.config))
        self.assertEqual(recorder.publish_completed(self.config), 1)
        self.assertTrue(target.exists())
        self.assertFalse(target.with_name("120000-dup02.mp3").exists())

    def test_malformed_native_metadata_is_preserved_for_retry(self):
        source = self.source()
        Path(str(source) + ".json").write_text("[]")
        self.assertEqual(recorder.publish_completed(self.config), 0)
        self.assertTrue(source.exists())
        self.assertEqual(list((self.root / "audio").rglob("*.mp3")), [])

    def test_render_multichannel_nfm_and_private_staging(self):
        output = recorder.render_config(self.config)
        self.assertEqual(output.count('modulation = "nfm";'), 4)
        self.assertEqual(output.count("split_on_transmission = true;"), 4)
        self.assertIn('mode = "multichannel";', output)
        self.assertIn("centerfreq = 462.4;", output)
        self.assertIn("sample_rate = 1.2;", output)
        self.assertIn("freq = 462.562500;", output)
        self.assertIn(".frs-recorder/incoming/FRS01", output)
        self.assertNotIn('type = "icecast"', output)
        self.assertEqual(self.config["recording"]["directory"], self.root / "audio")

    def test_publish_hourly_directory_and_human_readable_name(self):
        source = self.source()
        self.assertEqual(recorder.publish_completed(self.config), 1)
        target = self.root / "audio/FRS01/2026-11-24/12/120000.mp3"
        self.assertEqual(target.read_bytes(), b"completed audio")
        self.assertFalse(source.exists())
        self.assertEqual(recorder.publish_completed(self.config), 0)
        self.assertEqual(list(self.root.rglob("*.sqlite3")), [])

    def test_unfinished_files_never_appear_in_output(self):
        source = self.source("FRS01_462562500Hz_20261124_120000.mp3.tmp")
        self.assertEqual(recorder.publish_completed(self.config), 0)
        self.assertTrue(source.exists())
        self.assertEqual(list((self.root / "audio").rglob("*")), [])

    def test_split_part_uses_its_own_date_and_hour(self):
        self.source("FRS01_462562500Hz_20261124_235900_20261125_000901.mp3")
        self.assertEqual(recorder.publish_completed(self.config), 1)
        self.assertTrue((self.root / "audio/FRS01/2026-11-25/00/000901.mp3").is_file())

    def test_local_timezone_winter_summer_and_date_boundary(self):
        os.environ["TZ"] = "America/Denver"
        time.tzset()
        for source_time, expected in (
            ("20261125_020304", "FRS01/2026-11-24/19/190304.mp3"),
            ("20260725_020304", "FRS01/2026-07-24/20/200304.mp3"),
        ):
            source = Path(f"FRS01_462562500Hz_{source_time}.mp3")
            result = recorder.destination_path(self.root, source)
            self.assertEqual(result.relative_to(self.root).as_posix(), expected)

    def test_daylight_saving_repeated_hour_preserves_both_recordings(self):
        os.environ["TZ"] = "America/Denver"
        time.tzset()
        self.source("FRS01_462562500Hz_20261101_073000.mp3")
        self.source("FRS01_462562500Hz_20261101_083000.mp3")
        self.assertEqual(recorder.publish_completed(self.config), 2)
        directory = self.root / "audio/FRS01/2026-11-01/01"
        self.assertEqual(
            sorted(path.name for path in directory.glob("*.mp3")),
            ["013000-dup02.mp3", "013000.mp3"],
        )

    def test_channels_have_separate_directories(self):
        self.source()
        self.source("FRS22_462725000Hz_20261124_120000.mp3")
        self.assertEqual(recorder.publish_completed(self.config), 2)
        self.assertTrue((self.root / "audio/FRS01/2026-11-24/12/120000.mp3").exists())
        self.assertTrue((self.root / "audio/FRS22/2026-11-24/12/120000.mp3").exists())

    def test_same_second_collision_never_overwrites(self):
        self.source()
        recorder.publish_completed(self.config)
        source = self.source()
        source.write_bytes(b"second transmission")
        self.assertEqual(recorder.publish_completed(self.config), 1)
        directory = self.root / "audio/FRS01/2026-11-24/12"
        self.assertEqual((directory / "120000.mp3").read_bytes(), b"completed audio")
        self.assertEqual((directory / "120000-dup02.mp3").read_bytes(), b"second transmission")

    def test_retry_after_restart_does_not_duplicate_linked_file(self):
        source = self.source()
        target = recorder.destination_path(self.root / "audio", source)
        target.parent.mkdir(parents=True)
        target.hardlink_to(source)
        recorder.publish_completed(self.config)
        self.assertFalse(source.exists())
        self.assertEqual(list(target.parent.glob("*.mp3")), [target])

    def test_publish_failure_preserves_source_for_retry(self):
        source = self.source()
        with patch("recorder.os.link", side_effect=PermissionError("test failure")):
            self.assertEqual(recorder.publish_completed(self.config), 0)
        self.assertTrue(source.exists())
        self.assertEqual(recorder.publish_completed(self.config), 1)

    def test_cross_filesystem_copy_is_private_until_complete(self):
        source = self.source()
        link = os.link

        def cross_device(source_path, destination):
            if Path(destination).suffix == ".json":
                return link(source_path, destination)
            if Path(source_path) == source:
                raise OSError(errno.EXDEV, "cross-device link")
            self.assertTrue(Path(source_path).name.startswith(".publish-"))
            self.assertEqual(Path(source_path).read_bytes(), b"completed audio")
            self.assertFalse(destination.exists())
            return link(source_path, destination)

        with patch("recorder.os.link", side_effect=cross_device):
            self.assertEqual(recorder.publish_completed(self.config), 1)
        self.assertFalse(source.exists())
        self.assertEqual(list((self.root / "audio").rglob("*.tmp")), [])

    def test_reject_unrecognized_or_incorrect_source_names(self):
        for name in (
            "FRS01_462725000Hz_20261124_120000.mp3",
            "FRS08_467562500Hz_20261124_120000.mp3",
            "FRS01_462562500Hz_20269999_120000.mp3",
            "120000.mp3",
        ):
            self.assertIsNone(recorder.destination_path(self.root, Path(name)))

    def test_old_layout_completed_audio_is_reorganized(self):
        source = self.root / "audio/FRS01/2026/11/24/FRS01_462562500Hz_20261124_120000.mp3"
        source.parent.mkdir(parents=True)
        source.write_bytes(b"old recording")
        self.assertEqual(recorder.publish_completed(self.config), 1)
        self.assertFalse(source.exists())
        self.assertEqual(
            (self.root / "audio/FRS01/2026-11-24/12/120000.mp3").read_bytes(),
            b"old recording",
        )

    def test_disk_safety_never_deletes_recordings(self):
        source = self.source()
        with patch("recorder.shutil.disk_usage") as usage:
            usage.return_value.free = 0
            with self.assertRaises(RuntimeError):
                recorder.check_disk(self.config)
        self.assertTrue(source.exists())

    def test_receiver_failure_is_propagated(self):
        self.source()
        fake = self.root / "fake_receiver"
        fake.write_text("#!/usr/bin/python3\nraise SystemExit(7)\n")
        fake.chmod(0o755)
        self.assertEqual(recorder.run_service(self.config, str(fake)), 7)
        self.assertTrue((self.root / "audio/FRS01/2026-11-24/12/120000.mp3").exists())

    def test_graceful_shutdown_publishes_final_audio(self):
        target = self.source()
        target.unlink()
        fake = self.root / "fake_receiver"
        fake.write_text(
            "#!/usr/bin/python3\n"
            "import pathlib, signal, time, sys\n"
            "if '-T' in sys.argv:\n"
            "    print('ctcss-metadata-v1')\n"
            "    raise SystemExit(0)\n"
            "def stop(*args):\n"
            f"    pathlib.Path({str(target)!r}).write_bytes(b'final audio')\n"
            "    raise SystemExit(0)\n"
            "signal.signal(signal.SIGTERM, stop)\n"
            f"pathlib.Path({str(self.root / 'ready')!r}).touch()\n"
            "while True: time.sleep(0.1)\n"
        )
        fake.chmod(0o755)
        config_file = self.root / "config.toml"
        config_file.write_text('[recording]\ndirectory="audio"\n[[channels]]\nnumber=1\n')
        process = subprocess.Popen([
            "/usr/bin/python3", str(Path(recorder.__file__)),
            "--config", str(config_file), "run", "--binary", str(fake),
        ], stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
        try:
            deadline = time.monotonic() + 10
            while not (self.root / "ready").exists() and time.monotonic() < deadline:
                if process.poll() is not None:
                    self.fail(process.communicate()[1])
                time.sleep(0.02)
            self.assertTrue((self.root / "ready").exists())
            process.terminate()
            _, errors = process.communicate(timeout=10)
            self.assertEqual(process.returncode, 0, errors)
            self.assertEqual(
                (self.root / "audio/FRS01/2026-11-24/12/120000.mp3").read_bytes(),
                b"final audio",
            )
        finally:
            if process.poll() is None:
                process.kill()
                process.wait()


if __name__ == "__main__":
    unittest.main()
