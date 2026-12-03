import hashlib
import os
from pathlib import Path
import signal
import subprocess
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

import transcriber
from remote_transcription import RemoteError
from test_voice_gate import short_mp3


class TranscriberTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(
            dir="/tmp/opencode" if Path("/tmp/opencode").is_dir() else None
        )
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.radio = self.root / "recorder.toml"
        self.radio.write_text('[recording]\ndirectory="audio"\n[[channels]]\nnumber=1\n')
        self.model = self.root / "model.bin"
        self.model.write_bytes(b"test model")
        self.binary = self.root / "fake-whisper"
        self.binary.write_text(
            "#!/usr/bin/python3\n"
            "from pathlib import Path\n"
            "import sys\n"
            "args = sys.argv\n"
            "wav = Path(args[args.index('--file')+1])\n"
            "assert wav.read_bytes()[:4] == b'RIFF'\n"
            "output = Path(args[args.index('--output-file')+1] + '.txt')\n"
            "output.write_text('  Radio check, one two three.\\n')\n"
        )
        self.binary.chmod(0o755)
        self.settings = self.root / "transcription.toml"
        self.settings.write_text(
            'recorder_config="recorder.toml"\nbinary="fake-whisper"\nmodel="model.bin"\n'
        )
        self.config = transcriber.load_config(self.settings)
        self.directory = self.config["directory"] / "FRS01/2026-11-25/14"
        self.directory.mkdir(parents=True)
        self.worker = transcriber.Transcriber(self.config)
        self.stop = threading.Event()

    def audio(self, name="143052.mp3"):
        source = self.directory / name
        subprocess.run(
            ["ffmpeg", "-v", "error", "-f", "lavfi", "-i",
             "sine=frequency=600:duration=0.5", "-ac", "1", "-ar", "16000",
             "-y", str(source)],
            check=True, timeout=10,
        )
        return source

    def test_loads_recording_directory_without_database(self):
        self.assertEqual(self.config["directory"], self.root / "audio")
        self.assertEqual(self.config["threads"], 2)
        self.assertEqual(self.config["model"], self.model)

    def test_bad_config_is_rejected(self):
        for value in ('threads=0', 'threads=true', 'unknown=2', 'language="!bad!"',
                      'prompt=42', 'prompt=true', 'prompt="' + 'x' * 1001 + '"'):
            self.settings.write_text(
                'recorder_config="recorder.toml"\nbinary="fake-whisper"\nmodel="model.bin"\n' + value
            )
            with self.assertRaises(ValueError):
                transcriber.load_config(self.settings)

    def test_missing_model_is_rejected(self):
        self.model.unlink()
        with self.assertRaises(ValueError):
            transcriber.load_config(self.settings)

    def test_remote_fallback_requires_a_working_local_install(self):
        with self.settings.open("a") as stream:
            stream.write('backend="remote"\nserver_url="http://127.0.0.1:8765"\nfallback_to_local=true\n')
        self.model.unlink()
        with self.assertRaisesRegex(ValueError, "model"):
            transcriber.load_config(self.settings)

    def test_fallback_flag_must_be_boolean(self):
        with self.settings.open("a") as stream:
            stream.write('fallback_to_local="yes"\n')
        with self.assertRaises(ValueError):
            transcriber.load_config(self.settings)

    def test_remote_is_tried_for_every_recording_despite_previous_fallbacks(self):
        sources = [self.audio(f"14305{i}.mp3") for i in range(3)]
        self.config.update(backend="remote", fallback_to_local=True,
                           server_url="http://127.0.0.1:1")
        with patch("transcriber.remote_transcription.transcribe", side_effect=[
            RemoteError("offline"), "Remote transcript.", TimeoutError("timed out"),
        ]) as remote:
            with patch("transcriber.recognize_local", return_value="Local transcript.") as local:
                self.assertEqual(self.worker.scan(self.stop), 3)
        self.assertEqual(remote.call_count, 3)
        self.assertEqual(local.call_count, 2)
        self.assertEqual(self.worker.remote_retry_at, 0)
        self.assertEqual([p.with_suffix(".txt").read_text() for p in sources],
                         ["Local transcript.\n", "Remote transcript.\n", "Local transcript.\n"])

    def test_cancellation_never_starts_local_fallback(self):
        source = self.audio()
        self.config.update(backend="remote", fallback_to_local=True)
        with patch("transcriber.remote_transcription.transcribe", side_effect=InterruptedError("stopped")):
            with patch("transcriber.recognize_local") as local:
                self.assertEqual(self.worker.scan(self.stop), 0)
                local.assert_not_called()
        self.assertFalse(source.with_suffix(".txt").exists())

    def test_failed_remote_and_local_keep_audio_for_retry(self):
        source = self.audio()
        self.config.update(backend="remote", fallback_to_local=True)
        with patch("transcriber.remote_transcription.transcribe", side_effect=RemoteError("offline")):
            with patch("transcriber.recognize_local", side_effect=RuntimeError("local failed")):
                self.assertEqual(self.worker.scan(self.stop), 0)
        self.assertTrue(source.exists())
        self.assertFalse(source.with_suffix(".txt").exists())
        self.assertIn(str(source), self.worker.retry_after)

    def test_vocabulary_hints_are_passed_to_decoder_without_postprocessing(self):
        prompt = "Radio terminology: North Desk, Station One, copy that, radio check."
        with self.settings.open("a") as stream:
            stream.write(f'prompt="{prompt}"\n')
        config = transcriber.load_config(self.settings)
        source = self.audio()
        original = transcriber.run_command
        commands = []

        def run(command, stop, timeout):
            commands.append(command)
            return original(command, stop, timeout)

        with patch("transcriber.run_command", side_effect=run):
            transcriber.transcribe_file(source, config, self.stop)
        whisper = next(command for command in commands if "--output-txt" in command)
        self.assertEqual(whisper[whisper.index("--prompt") + 1], prompt)
        # The hint isn't appended to the result and doesn't rewrite recognition.
        self.assertEqual(source.with_suffix(".txt").read_text(), "Radio check, one two three.\n")

    def test_empty_prompt_is_not_passed_to_whisper(self):
        source = self.audio()
        original = transcriber.run_command
        commands = []

        def run(command, stop, timeout):
            commands.append(command)
            return original(command, stop, timeout)

        with patch("transcriber.run_command", side_effect=run):
            transcriber.transcribe_file(source, self.config, self.stop)
        self.assertTrue(all("--prompt" not in command for command in commands))

    def test_multiline_vocabulary_keeps_names_and_normalizes_whitespace(self):
        with self.settings.open("a") as stream:
            stream.write('prompt="""North Desk, this is Station One, go ahead.\n'
                         'Station One, this is Station Two.\n'
                         'Example Desk, Example Station.\n'
                         'Main Hall, Conference Lounge."""\n')
        prompt = transcriber.load_config(self.settings)["prompt"]
        self.assertNotIn("\n", prompt)
        for name in ("North Desk", "Station One", "Station Two", "Example Desk",
                     "Example Station", "Main Hall", "Conference Lounge"):
            self.assertIn(name, prompt)

    def test_real_decode_and_sibling_text_original_audio_unchanged(self):
        source = self.audio()
        before = hashlib.sha256(source.read_bytes()).hexdigest()
        with self.assertLogs("frs-transcriber", level="INFO") as logs:
            self.assertEqual(self.worker.scan(self.stop), 1)
        self.assertTrue(any("Transcribing " in line for line in logs.output))
        self.assertTrue(any("Saved " in line for line in logs.output))
        self.assertEqual(source.with_suffix(".txt").read_text(), "Radio check, one two three.\n")
        self.assertEqual(hashlib.sha256(source.read_bytes()).hexdigest(), before)
        self.assertEqual(self.worker.scan(self.stop), 0)
        self.assertEqual(list(self.config["work_directory"].glob("job-*")), [])
        self.assertEqual(list(self.root.rglob("*.sqlite3")), [])

    def test_short_mp3_decodes_for_transcription_without_changing_source(self):
        source = self.directory / "143053.mp3"
        short_mp3(source)
        before = source.read_bytes()
        self.assertEqual(self.worker.scan(self.stop), 1)
        self.assertEqual(source.with_suffix(".txt").read_text(), "Radio check, one two three.\n")
        self.assertEqual(source.read_bytes(), before)

    def test_existing_transcript_including_empty_is_never_overwritten(self):
        for text in ("edited by user", ""):
            source = self.audio()
            source.with_suffix(".txt").write_text(text)
            with patch("transcriber.transcribe_file") as transcribe:
                self.assertEqual(self.worker.scan(self.stop), 0)
                transcribe.assert_not_called()
            self.assertEqual(source.with_suffix(".txt").read_text(), text)

    def test_whisper_segment_lines_are_joined_with_spaces(self):
        source = self.audio()
        self.binary.write_text(
            "#!/usr/bin/python3\n"
            "from pathlib import Path\nimport sys\n"
            "Path(sys.argv[sys.argv.index('--output-file')+1] + '.txt').write_text("
            "'  less noise\\neach time.\\r\\n\\n  This is channel 15.\\t\\n')\n"
        )
        self.assertEqual(self.worker.scan(self.stop), 1)
        self.assertEqual(source.with_suffix(".txt").read_text(),
                         "less noise each time. This is channel 15.\n")

    def test_talkabout_suffix_is_preserved_on_transcript(self):
        source = self.audio("143052-20.mp3")
        source.with_suffix(".json").write_text('{"ctcss":{"talkabout_code":20}}')
        self.assertEqual(self.worker.scan(self.stop), 1)
        self.assertEqual(source.with_suffix(".txt").name, "143052-20.txt")
        self.assertTrue(source.with_suffix(".txt").is_file())
        self.assertEqual(
            source.with_suffix(".json").read_text(), '{"ctcss":{"talkabout_code":20}}'
        )

    def test_existing_files_are_picked_up_after_restart(self):
        source = self.audio()
        worker = transcriber.Transcriber(self.config)
        self.assertEqual(worker.scan(self.stop), 1)
        self.assertTrue(source.with_suffix(".txt").exists())

    def test_only_completed_mp3s_are_processed(self):
        (self.directory / "143052.mp3.tmp").write_bytes(b"incomplete")
        (self.directory / "note.txt").write_text("manual note")
        with patch("transcriber.transcribe_file") as transcribe:
            self.assertEqual(self.worker.scan(self.stop), 0)
            transcribe.assert_not_called()

    def test_failure_retries_without_losing_audio_or_blocking_other_files(self):
        bad = self.directory / "143000.mp3"
        bad.write_bytes(b"not an mp3")
        good = self.audio()
        self.assertEqual(self.worker.scan(self.stop), 1)
        self.assertTrue(bad.exists())
        self.assertFalse(bad.with_suffix(".txt").exists())
        self.assertTrue(good.with_suffix(".txt").exists())
        self.assertIn(str(bad), self.worker.retry_after)
        with patch("transcriber.transcribe_file") as transcribe:
            self.assertEqual(self.worker.scan(self.stop), 0)
            transcribe.assert_not_called()
        self.worker.retry_after.clear()
        with patch("transcriber.transcribe_file", return_value=True) as transcribe:
            self.assertEqual(self.worker.scan(self.stop), 1)
            transcribe.assert_called_once()

    def test_empty_recognition_creates_empty_done_marker(self):
        source = self.audio()
        self.binary.write_text(
            "#!/usr/bin/python3\n"
            "from pathlib import Path\nimport sys\n"
            "Path(sys.argv[sys.argv.index('--output-file')+1] + '.txt').write_text('')\n"
        )
        self.assertEqual(self.worker.scan(self.stop), 1)
        self.assertEqual(source.with_suffix(".txt").read_bytes(), b"")
        self.assertEqual(self.worker.scan(self.stop), 0)

    def test_changed_audio_is_not_published(self):
        source = self.audio()
        original = transcriber.run_command

        def modify(command, stop, timeout):
            original(command, stop, timeout)
            if "--output-txt" in command:
                with source.open("ab") as stream:
                    stream.write(b"changed")

        with patch("transcriber.run_command", side_effect=modify):
            self.assertEqual(self.worker.scan(self.stop), 0)
        self.assertFalse(source.with_suffix(".txt").exists())

    def test_atomic_transcript_publication_does_not_overwrite(self):
        target = self.directory / "143052.txt"
        self.assertTrue(transcriber.write_transcript(target, "complete text\n"))
        self.assertFalse(transcriber.write_transcript(target, "replacement"))
        self.assertEqual(target.read_text(), "complete text\n")
        self.assertEqual(list(self.directory.glob("*.tmp")), [])

    def test_low_space_does_not_start_transcription(self):
        self.audio()
        with patch("transcriber.shutil.disk_usage") as usage:
            usage.return_value.free = 0
            with patch("transcriber.transcribe_file") as transcribe:
                with self.assertRaises(RuntimeError):
                    self.worker.scan(self.stop)
                transcribe.assert_not_called()

    def test_timeout_kills_child(self):
        started = time.monotonic()
        with self.assertRaises(TimeoutError):
            transcriber.run_command(
                ["/usr/bin/python3", "-c", "import time; time.sleep(20)"],
                self.stop, 0.1,
            )
        self.assertLess(time.monotonic() - started, 3)

    def test_shutdown_cancels_child_without_creating_transcript(self):
        timer = threading.Timer(0.1, self.stop.set)
        timer.start()
        try:
            with self.assertRaises(InterruptedError):
                transcriber.run_command(
                    ["/usr/bin/python3", "-c", "import time; time.sleep(20)"],
                    self.stop, 10,
                )
        finally:
            timer.cancel()
            timer.join()

    def test_stop_prevents_new_work(self):
        self.audio()
        self.stop.set()
        with patch("transcriber.transcribe_file") as transcribe:
            self.assertEqual(self.worker.scan(self.stop), 0)
            transcribe.assert_not_called()

    def test_foreground_cli_logs_and_exits_cleanly_on_ctrl_c(self):
        process = subprocess.Popen(
            ["/usr/bin/python3", str(Path(transcriber.__file__)),
             "--config", str(self.settings), "run"],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        timer = threading.Timer(0.5, lambda: process.send_signal(signal.SIGINT))
        timer.start()
        try:
            _, logs = process.communicate(timeout=5)
            self.assertEqual(process.returncode, 0, logs)
            self.assertIn("Watching ", logs)
            self.assertIn("Stopped;", logs)
        finally:
            timer.cancel()
            timer.join()
            if process.poll() is None:
                process.kill()
                process.communicate()


@unittest.skipUnless(os.environ.get("WHISPER_SMOKE_TEST") == "1",
                     "set WHISPER_SMOKE_TEST=1 for local real-model test")
class RealWhisperTest(unittest.TestCase):
    def test_jfk_speech_through_mp3_to_sibling_transcript(self):
        installed = transcriber.load_config(Path(__file__).with_name("transcription.toml"))
        with tempfile.TemporaryDirectory(dir="/tmp/opencode") as temporary:
            root = Path(temporary)
            config = {**installed, "directory": root / "recordings",
                      "work_directory": root / "work"}
            config["directory"].mkdir()
            audio = config["directory"] / "test.mp3"
            subprocess.run(
                ["ffmpeg", "-v", "error", "-i", "/home/richard/whisper.cpp/samples/jfk.wav",
                 "-ar", "16000", "-ac", "1", str(audio)],
                check=True, timeout=10,
            )
            worker = transcriber.Transcriber(config)
            started = time.monotonic()
            self.assertEqual(worker.scan(threading.Event()), 1)
            text = audio.with_suffix(".txt").read_text()
            self.assertIn("fellow americans", text.lower())
            self.assertIn("country", text.lower())
            print(f"\nReal local model test: {time.monotonic() - started:.1f}s\n{text}")


if __name__ == "__main__":
    unittest.main()
