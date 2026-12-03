#!/usr/bin/env python3
"""Persistent faster-whisper transcription server for a trusted VPN only."""

import argparse
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
import logging
import os
from pathlib import Path
import signal
import tempfile
import threading
import time

from transcription_protocol import MAX_REQUEST_BYTES, VERSION, parse_request, validate_options, validate_response

LOG = logging.getLogger("frs-transcription-server")


class Busy(RuntimeError):
    pass


def save_result(path, value):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    descriptor, temporary = tempfile.mkstemp(prefix=".result-", dir=path.parent)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            json.dump(value, stream, ensure_ascii=False)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        if hasattr(os, "O_DIRECTORY"):
            descriptor = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(descriptor)
            finally:
                os.close(descriptor)
    finally:
        Path(temporary).unlink(missing_ok=True)


class WhisperEngine:
    def __init__(self, model, device, compute_type, beam_size, cpu_threads, download_root):
        from faster_whisper import WhisperModel
        self.name = model
        self.beam_size = beam_size
        self.model = WhisperModel(model, device=device, compute_type=compute_type,
                                  cpu_threads=cpu_threads, num_workers=1,
                                  download_root=str(download_root))
        # Include decode settings in cache identity, so switching models/settings
        # cannot accidentally serve results made by another model.
        self.identity = [model, device, compute_type, beam_size, "faster-whisper-v1"]

    def prompt_info(self, language, prompt):
        validate_options(language, prompt)
        tokens = len(self.model.hf_tokenizer.encode(" " + prompt.strip()).ids) if prompt.strip() else 0
        limit = self.model.max_length // 2 - 1
        return {"tokens": tokens, "limit": limit, "within_budget": tokens <= limit}

    def transcribe(self, audio, language, prompt):
        import av
        import numpy as np
        # Explicit MP3 demuxing also accepts very short tagless Airband clips.
        chunks = []
        try:
            with av.open(io.BytesIO(audio), mode="r", format="mp3") as container:
                resampler = av.AudioResampler(format="s16", layout="mono", rate=16000)
                for frame in container.decode(audio=0):
                    for converted in resampler.resample(frame):
                        chunks.append(converted.to_ndarray().reshape(-1))
                for converted in resampler.resample(None):
                    chunks.append(converted.to_ndarray().reshape(-1))
        except Exception as exc:
            # A bad recording is request-specific, not a GPU/server outage.
            raise ValueError(f"Cannot decode MP3 ({type(exc).__name__})") from None
        if not chunks:
            raise ValueError("MP3 contains no decoded audio")
        samples = np.concatenate(chunks).astype(np.float32) / 32768.0
        segments, info = self.model.transcribe(
            samples, language=None if language == "auto" else language,
            initial_prompt=prompt or None, beam_size=self.beam_size,
            condition_on_previous_text=False, vad_filter=False,
        )
        # Consume the lazy generator while holding the inference lock.
        return " ".join(segment.text.strip() for segment in segments).strip(), info.language


class Service:
    def __init__(self, engine, cache):
        self.engine = engine
        self.cache = Path(cache)
        self.lock = threading.Lock()

    @staticmethod
    def cached(path, request):
        try:
            return validate_response(json.loads(path.read_text()), request)
        except (ValueError, TypeError) as exc:
            raise RuntimeError(f"Invalid cached result {path}; restore or remove that result file") from exc

    def process(self, value):
        audio, language, prompt, identity, sha = parse_request(value)
        if not self.engine.prompt_info(language, prompt)["within_budget"]:
            raise ValueError("Vocabulary prompt exceeds this model's token budget; shorten it or check /v1/check-prompt")
        cache_key = hashlib.sha256(json.dumps(
            [self.engine.identity, identity], sort_keys=True,
        ).encode()).hexdigest()
        path = self.cache / (cache_key + ".json")
        if path.exists():
            return self.cached(path, value)
        if not self.lock.acquire(blocking=False):
            raise Busy("Transcription server is busy; retry this recording")
        try:
            # Recheck after acquiring the lock; a preceding request may have
            # finished exactly between the first cache lookup and this acquire.
            if path.exists():
                return self.cached(path, value)
            started = time.monotonic()
            text, detected_language = self.engine.transcribe(audio, language, prompt)
            result = {"version": VERSION, "request_id": identity, "audio_sha256": sha,
                      "text": " ".join(text.split()), "model": self.engine.name,
                      "language": detected_language, "processing_seconds": round(time.monotonic() - started, 3)}
            save_result(path, result)  # Durable BEFORE attempting the HTTP reply.
            LOG.info("Transcribed %s: %d bytes, %.2fs processing",
                     identity[:12], len(audio), result["processing_seconds"])
            return result
        finally:
            self.lock.release()


def handler_for(service):
    class Handler(BaseHTTPRequestHandler):
        def setup(self):
            super().setup()
            self.connection.settimeout(30)

        def log_message(self, fmt, *args):
            LOG.info("%s %s", self.client_address[0], fmt % args)

        def reply(self, status, value, retry_after=None):
            body = json.dumps(value, ensure_ascii=False).encode()
            try:
                self.send_response(status)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")
                if retry_after is not None:
                    self.send_header("Retry-After", str(retry_after))
                self.end_headers()
                self.wfile.write(body)
            except OSError:
                # The Pi may lose Wi-Fi after inference. Cached success remains
                # available for the identical request when the VPN comes back.
                LOG.warning("Client disconnected before response delivery; cached results retained")

        def do_GET(self):
            if self.path != "/health":
                self.reply(404, {"error": "Not found"})
                return
            self.reply(200, {"version": VERSION, "status": "ready", "model": service.engine.name,
                             "busy": service.lock.locked()})

        def do_POST(self):
            if self.path not in ("/v1/transcribe", "/v1/check-prompt"):
                self.reply(404, {"error": "Not found"})
                return
            try:
                if self.headers.get("Transfer-Encoding"):
                    raise ValueError("Chunked uploads are not supported")
                length = int(self.headers.get("Content-Length", "-1"))
                maximum = 8192 if self.path.endswith("check-prompt") else MAX_REQUEST_BYTES
                if length <= 0 or length > maximum:
                    self.reply(413, {"error": "Missing/oversized request body"})
                    return
                body = self.rfile.read(length)
                if len(body) != length:
                    raise ValueError("Incomplete request body")
                value = json.loads(body)
                if self.path.endswith("check-prompt"):
                    if not isinstance(value, dict):
                        raise ValueError("Expected a JSON object")
                    result = service.engine.prompt_info(value.get("language"), value.get("prompt"))
                else:
                    result = service.process(value)
                self.reply(200, result)
            except Busy as exc:
                self.reply(503, {"error": str(exc)}, retry_after=2)
            except (ValueError, TypeError) as exc:
                self.reply(422, {"error": str(exc)})
            except OSError:
                LOG.warning("Upload/connection/storage failure; request may be retried")
                self.reply(503, {"error": "Temporary connection or storage failure"}, retry_after=5)
            except Exception:
                LOG.exception("Transcription failed; original recording remains on the Pi")
                self.reply(503, {"error": "Inference failed; check server logs"}, retry_after=5)

    return Handler


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", default="127.0.0.1", help="VPN IP, or 0.0.0.0 only with a VPN firewall")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--model", default="large-v3")
    parser.add_argument("--device", default="auto", choices=("auto", "cpu", "cuda"))
    parser.add_argument("--compute-type", default="default")
    parser.add_argument("--beam-size", type=int, default=5)
    parser.add_argument("--cpu-threads", type=int, default=4)
    parser.add_argument("--data-directory", type=Path, default=Path(__file__).with_name("data") / "transcription-server")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    if args.beam_size < 1 or args.cpu_threads < 1:
        parser.error("beam-size and cpu-threads must be positive")
    LOG.warning("NO AUTHENTICATION: bind/firewall this service to your trusted VPN only")
    LOG.info("Loading %s once; first startup may download model weights", args.model)
    engine = WhisperEngine(args.model, args.device, args.compute_type, args.beam_size,
                           args.cpu_threads, args.data_directory / "models")
    service = Service(engine, args.data_directory / "results")
    server = ThreadingHTTPServer((args.host, args.port), handler_for(service))
    server.daemon_threads = False
    previous = {}

    def stop(*_):
        # shutdown() must not run in the serve_forever thread.
        threading.Thread(target=server.shutdown, daemon=True).start()

    for sig in (signal.SIGINT, signal.SIGTERM):
        previous[sig] = signal.signal(sig, stop)
    try:
        LOG.info("Ready on %s:%d; model %s; result cache %s",
                 args.host, args.port, args.model, service.cache)
        server.serve_forever()
    finally:
        server.server_close()
        for sig, handler in previous.items():
            signal.signal(sig, handler)
        LOG.info("Server stopped; completed results retained")


if __name__ == "__main__":
    main()
