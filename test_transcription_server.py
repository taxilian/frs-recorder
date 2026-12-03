import base64
import json
from pathlib import Path
import socket
import tempfile
import threading
import unittest
from unittest.mock import MagicMock, patch
from http.server import ThreadingHTTPServer

import remote_transcription
from transcription_protocol import make_request, parse_request, validate_options, validate_response
from transcription_server import Service, handler_for
import transcriber


class FakeEngine:
    name = "test-large-v3"
    identity = ["test-large-v3", 5]

    def __init__(self):
        self.calls = 0
        self.fail = False
        self.hold = None
        self.started = threading.Event()

    def prompt_info(self, language, prompt):
        validate_options(language, prompt)
        return {"tokens": len(prompt.split()), "limit": 223,
                "within_budget": len(prompt.split()) <= 223}

    def transcribe(self, audio, language, prompt):
        self.calls += 1
        self.started.set()
        if self.hold is not None:
            self.hold.wait(10)
        if self.fail:
            raise RuntimeError("inference unavailable")
        return " Station One, this is Station Two.\nCopy that. ", "en"


class ServerFixture(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(dir="/tmp/opencode")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.engine = FakeEngine()
        self.service = Service(self.engine, self.root / "results")
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), handler_for(self.service))
        self.thread = threading.Thread(target=self.server.serve_forever,
                                       kwargs={"poll_interval": 0.01})
        self.thread.start()
        self.addCleanup(self.close_server)
        self.url = f"http://127.0.0.1:{self.server.server_port}"

    def close_server(self):
        if self.engine.hold:
            self.engine.hold.set()
        self.server.shutdown()
        self.server.server_close()
        self.thread.join()

    def request(self, audio=b"test audio"):
        return make_request(audio, "en", "Station One, Station Two, copy that.")

    def post(self, value):
        return remote_transcription.http_json(self.url + "/v1/transcribe", value, timeout=5)


class ServerTests(ServerFixture):
    def test_round_trip_caches_result_and_keeps_audio_out_of_cache(self):
        request = self.request()
        response = validate_response(self.post(request), request)
        self.assertEqual(response["text"], "Station One, this is Station Two. Copy that.")
        self.assertEqual(self.post(request), response)
        self.assertEqual(self.engine.calls, 1)
        cached = list(self.service.cache.glob("*.json"))
        self.assertEqual(len(cached), 1)
        self.assertEqual(cached[0].stat().st_mode & 0o777, 0o600)
        self.assertNotIn("audio_base64", cached[0].read_text())

    def test_restart_reuses_durable_result_without_another_inference(self):
        request = self.request()
        response = self.post(request)
        new_engine = FakeEngine()
        restarted = Service(new_engine, self.service.cache)
        self.assertEqual(restarted.process(request), response)
        self.assertEqual(new_engine.calls, 0)

    def test_lost_response_after_inference_is_recovered_from_cache(self):
        request = self.request()
        self.engine.hold = threading.Event()
        body = json.dumps(request).encode()
        connection = socket.create_connection(self.server.server_address, timeout=5)
        connection.sendall(
            b"POST /v1/transcribe HTTP/1.0\r\nHost: localhost\r\nContent-Length: " +
            str(len(body)).encode() + b"\r\n\r\n" + body)
        self.assertTrue(self.engine.started.wait(5))
        connection.close()  # A real dropped socket after upload, before the reply.
        self.engine.hold.set()
        # Wait for inference's lock via the same lock, not repeated polling.
        with self.service.lock:
            pass
        response = self.post(request)
        self.assertEqual(response["text"], "Station One, this is Station Two. Copy that.")
        self.assertEqual(self.engine.calls, 1)

    def test_busy_server_returns_retry_after_without_parallel_inference(self):
        self.service.lock.acquire()
        try:
            with self.assertRaises(remote_transcription.RemoteError) as caught:
                self.post(self.request())
            self.assertEqual(caught.exception.retry_after, 2)
            self.assertEqual(self.engine.calls, 0)
        finally:
            self.service.lock.release()

    def test_changed_prompt_or_model_uses_a_distinct_cache_key(self):
        first = self.request()
        self.post(first)
        self.post(make_request(b"test audio", "en", "New vocabulary."))
        self.assertEqual(self.engine.calls, 2)
        new_engine = FakeEngine()
        new_engine.identity = ["another-model", 5]
        Service(new_engine, self.service.cache).process(first)
        self.assertEqual(new_engine.calls, 1)

    def test_bad_checksum_is_rejected_before_inference(self):
        request = self.request()
        request["audio_sha256"] = "0" * 64
        with self.assertRaises(remote_transcription.RemoteError) as caught:
            self.post(request)
        self.assertIn("422", str(caught.exception))
        self.assertFalse(caught.exception.retryable)
        self.assertEqual(self.engine.calls, 0)

    def test_failed_inference_does_not_poison_cache(self):
        self.engine.fail = True
        with self.assertLogs("frs-transcription-server", level="ERROR"):
            with self.assertRaises(remote_transcription.RemoteError):
                self.post(self.request())
        self.assertEqual(list(self.service.cache.glob("*.json")), [])
        self.engine.fail = False
        self.assertIn("Station Two", self.post(self.request())["text"])

    def test_preflight_checks_model_and_prompt_without_audio_upload(self):
        config = {"server_url": self.url, "language": "en", "prompt": "Station One, Station Two."}
        health, prompt = remote_transcription.check(config)
        self.assertEqual(health["model"], "test-large-v3")
        self.assertTrue(prompt["within_budget"])
        self.assertEqual(self.engine.calls, 0)


class RemoteWorkerTests(ServerFixture):
    def config(self):
        radio = self.root / "radio.toml"
        radio.write_text('[recording]\ndirectory="audio"\n[[channels]]\nnumber=15\n')
        settings = self.root / "transcription.toml"
        settings.write_text(
            'backend="remote"\nrecorder_config="radio.toml"\n'
            f'server_url="{self.url}"\nremote_timeout_seconds=5\n'
            'prompt="Station One, Station Two, copy that."\nretry_seconds=1\n'
            'binary="/no/local/whisper"\nmodel="/no/local/model"\n'
        )
        config = transcriber.load_config(settings)
        config["directory"].mkdir()
        return config

    def audio(self, config):
        path = config["directory"] / "FRS15/2026-12-03/10/100000-20.mp3"
        path.parent.mkdir(parents=True)
        path.write_bytes(b"test audio")  # Decoder is fake; HTTP/subprocess/files are real.
        return path

    def test_real_transport_subprocess_writes_atomic_sibling_without_local_model(self):
        config = self.config()
        source = self.audio(config)
        worker = transcriber.Transcriber(config)
        self.assertEqual(worker.scan(threading.Event()), 1)
        self.assertEqual(source.with_suffix(".txt").read_text(),
                         "Station One, this is Station Two. Copy that.\n")
        self.assertEqual(source.read_bytes(), b"test audio")
        self.assertEqual(worker.scan(threading.Event()), 0)
        self.assertEqual(self.engine.calls, 1)

    def test_vpn_loss_retains_recording_then_recovers_without_worker_restart(self):
        config = self.config()
        source = self.audio(config)
        worker = transcriber.Transcriber(config)
        offline = "http://127.0.0.1:1"
        working = config["server_url"]
        config["server_url"] = offline
        self.assertEqual(worker.scan(threading.Event()), 0)
        self.assertFalse(source.with_suffix(".txt").exists())
        self.assertTrue(source.exists())
        config["server_url"] = working
        worker.remote_retry_at = 0
        worker.retry_after.clear()
        self.assertEqual(worker.scan(threading.Event()), 1)
        self.assertTrue(source.with_suffix(".txt").exists())

    def test_real_connection_failure_falls_back_and_next_upload_uses_server(self):
        config = self.config()
        config["fallback_to_local"] = True
        first = self.audio(config)
        second = first.with_name("100001-20.mp3")
        second.write_bytes(b"next recording")
        worker = transcriber.Transcriber(config)
        working = config["server_url"]
        config["server_url"] = "http://127.0.0.1:1"

        def local(source, settings, stop):
            # The server becomes reachable before the next queued recording.
            config["server_url"] = working
            return "Local fallback."

        with patch("transcriber.recognize_local", side_effect=local) as fallback:
            self.assertEqual(worker.scan(threading.Event()), 2)
        fallback.assert_called_once()
        self.assertEqual(first.with_suffix(".txt").read_text(), "Local fallback.\n")
        self.assertEqual(second.with_suffix(".txt").read_text(),
                         "Station One, this is Station Two. Copy that.\n")
        self.assertEqual(self.engine.calls, 1)

    def test_cancellation_stops_transport_without_publishing_a_transcript(self):
        config = self.config()
        config["remote_timeout_seconds"] = 30
        source = self.audio(config)
        stop = threading.Event()
        self.engine.hold = threading.Event()
        results = []
        worker = transcriber.Transcriber(config)
        thread = threading.Thread(target=lambda: results.append(worker.scan(stop)))
        thread.start()
        try:
            self.assertTrue(self.engine.started.wait(5))
            stop.set()
            thread.join(timeout=3)
            self.assertFalse(thread.is_alive())
            self.assertFalse(source.with_suffix(".txt").exists())
        finally:
            self.engine.hold.set()
            thread.join(timeout=5)


class ProtocolTests(unittest.TestCase):
    def test_connect_timeout_is_separate_from_inference_timeout(self):
        response = MagicMock()
        response.status = 200
        response.read.return_value = b'{"status":"ready"}'
        with patch("remote_transcription.http.client.HTTPConnection") as connection:
            connection.return_value.getresponse.return_value = response
            result = remote_transcription.http_json(
                "http://127.0.0.1:8765/health", timeout=120, connect_timeout=5)
        connection.assert_called_once_with("127.0.0.1", 8765, timeout=5)
        connection.return_value.sock.settimeout.assert_called_once_with(120)
        connection.return_value.close.assert_called_once()
        self.assertEqual(result["status"], "ready")

    def test_redirects_are_not_followed_with_private_audio(self):
        response = MagicMock()
        response.status = 302
        response.read.return_value = b'{}'
        response.getheader.return_value = ""
        with patch("remote_transcription.http.client.HTTPConnection") as connection:
            connection.return_value.getresponse.return_value = response
            with self.assertRaises(remote_transcription.RemoteError):
                remote_transcription.http_json("http://127.0.0.1:8765/v1/transcribe", {"audio": "private"})
        connection.return_value.request.assert_called_once()

    def test_invalid_audio_and_options_are_rejected(self):
        value = make_request(b"audio", "en", "hello")
        for update in ({"audio_base64": "invalid!"},
                       {"audio_base64": base64.b64encode(b"").decode()},
                       {"language": "../file"}, {"prompt": 42},
                       {"version": 99}):
            with self.assertRaises(ValueError):
                parse_request({**value, **update})

    def test_mismatched_server_response_is_not_accepted(self):
        request = make_request(b"audio", "en", "hello")
        response = {"version": 1, "request_id": "wrong", "audio_sha256": request["audio_sha256"],
                    "text": "wrong recording", "model": "large-v3"}
        with self.assertRaises(ValueError):
            validate_response(response, request)

    def test_url_validation(self):
        for url in ("", "file:///etc/passwd", "http://user:password@host",
                    "https://host/?query=1", "http://host:bad"):
            with self.assertRaises(ValueError):
                remote_transcription.validate_url(url)
        self.assertEqual(remote_transcription.validate_url("http://100.64.1.2:8765/"),
                         "http://100.64.1.2:8765")
