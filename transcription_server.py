#!/usr/bin/env python3
"""Persistent, hardware-selected Whisper transcription server for a trusted VPN."""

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
from concurrent.futures import ThreadPoolExecutor

from transcription_protocol import MAX_REQUEST_BYTES, VERSION, parse_request, validate_options, validate_response
from server_runtime import apple_silicon, select_backend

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
        import ctranslate2
        self.backend = "faster-whisper"
        automatic_device = device == "auto"
        if device == "auto":
            try:
                device = "cuda" if ctranslate2.get_cuda_device_count() > 0 else "cpu"
            except RuntimeError:
                device = "cpu"
        if device not in ("cpu", "cuda"):
            raise ValueError("faster-whisper requires device cpu, cuda, or auto")
        if compute_type == "default":
            compute_type = "float16" if device == "cuda" else "int8"
        self.name = model
        self.beam_size = beam_size
        try:
            self.model = WhisperModel(model, device=device, compute_type=compute_type,
                                      cpu_threads=cpu_threads, num_workers=1,
                                      download_root=str(download_root))
        except (RuntimeError, OSError):
            if not automatic_device or device != "cuda":
                raise
            LOG.warning("CUDA model initialization failed; falling back to CPU/int8. "
                        "Check GPU memory, driver, CUDA and cuDNN for GPU acceleration.")
            device, compute_type = "cpu", "int8"
            self.model = WhisperModel(model, device=device, compute_type=compute_type,
                                      cpu_threads=cpu_threads, num_workers=1,
                                      download_root=str(download_root))
        self.device = device
        # Include decode settings in cache identity, so switching models/settings
        # cannot accidentally serve results made by another model.
        self.identity = [model, device, compute_type, beam_size, "faster-whisper-v1"]

    def prompt_info(self, language, prompt):
        validate_options(language, prompt)
        tokens = len(self.model.hf_tokenizer.encode(" " + prompt.strip()).ids) if prompt.strip() else 0
        limit = self.model.max_length // 2 - 1
        return {"tokens": tokens, "limit": limit, "within_budget": tokens <= limit}

    def transcribe(self, audio, language, prompt):
        samples = decode_mp3(audio)
        segments, info = self.model.transcribe(
            samples, language=None if language == "auto" else language,
            initial_prompt=prompt or None, beam_size=self.beam_size,
            condition_on_previous_text=False, vad_filter=False,
        )
        # Consume the lazy generator while holding the inference lock.
        return " ".join(segment.text.strip() for segment in segments).strip(), info.language


def decode_mp3(audio):
    import av
    import numpy as np
    # Both engines share explicit MP3 demuxing, including tiny tagless clips.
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
        raise ValueError(f"Cannot decode MP3 ({type(exc).__name__})") from None
    if not chunks:
        raise ValueError("MP3 contains no decoded audio")
    return np.concatenate(chunks).astype(np.float32) / 32768.0


def mlx_model_name(model):
    if Path(model).exists() or "/" in model:
        return model
    if model == "large-v3-turbo":
        return "mlx-community/whisper-large-v3-turbo"
    supported = ("tiny", "tiny.en", "base", "base.en", "small", "small.en",
                 "medium", "medium.en", "large-v1", "large-v2", "large-v3")
    if model not in supported:
        raise ValueError("Unknown MLX model shorthand; pass an MLX Hugging Face repository or local path")
    return f"mlx-community/whisper-{model}-mlx"


class MlxWhisperEngine:
    def __init__(self, model, download_root):
        # MLX streams/compiled kernels have thread affinity. Model creation,
        # tokenization and all inference must share one persistent owner thread,
        # NOT the short-lived ThreadingHTTPServer request threads.
        self.executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="mlx-owner")
        try:
            self.executor.submit(self._load, model, download_root).result()
        except BaseException:
            self.executor.shutdown(wait=True)
            raise

    def _load(self, model, download_root):
        if not apple_silicon():
            raise ValueError("MLX requires native Apple Silicon macOS")
        os.environ.setdefault("HF_HUB_CACHE", str(download_root / "huggingface"))
        import mlx.core as mx
        import mlx_whisper
        from mlx_whisper.transcribe import ModelHolder
        from mlx_whisper.tokenizer import get_tokenizer
        if not mx.metal.is_available():
            raise RuntimeError("MLX Metal GPU is unavailable; check macOS/MLX compatibility")
        mx.set_default_device(mx.gpu)
        self.backend, self.device = "mlx", "metal"
        self.name = mlx_model_name(model)
        self.mx, self.transcriber, self.get_tokenizer = mx, mlx_whisper.transcribe, get_tokenizer
        # mlx-whisper caches through ModelHolder. Preload here so /health never
        # claims readiness while weights are still being downloaded/loaded.
        self.model = ModelHolder.get_model(self.name, mx.float16)
        mx.eval(self.model.parameters())
        self.identity = ["mlx-whisper-v1", self.name, "metal", "float16", "greedy-t0"]
        LOG.info("MLX uses greedy decoding; beam_size is not passed (unsupported by mlx-whisper)")

    def prompt_info(self, language, prompt):
        return self.executor.submit(self._prompt_info, language, prompt).result()

    def _prompt_info(self, language, prompt):
        validate_options(language, prompt)
        tokenizer = self.get_tokenizer(
            self.model.is_multilingual, num_languages=self.model.num_languages,
            language="en" if language == "auto" else language, task="transcribe",
        )
        tokens = len(tokenizer.encode(" " + prompt.strip())) if prompt.strip() else 0
        limit = self.model.dims.n_text_ctx // 2 - 1
        return {"tokens": tokens, "limit": limit, "within_budget": tokens <= limit}

    def transcribe(self, audio, language, prompt):
        return self.executor.submit(self._transcribe, audio, language, prompt).result()

    def _transcribe(self, audio, language, prompt):
        self.mx.set_default_device(self.mx.gpu)
        result = self.transcriber(
            decode_mp3(audio), path_or_hf_repo=self.name,
            language=None if language == "auto" else language,
            initial_prompt=prompt or None, condition_on_previous_text=False,
            temperature=0.0, fp16=True, verbose=None,
        )
        return result["text"], result["language"]

    def close(self):
        self.executor.shutdown(wait=True)


def create_engine(args):
    backend = select_backend(args.backend)
    if backend == "mlx":
        if args.device not in ("auto", "metal"):
            raise ValueError("Use --backend faster-whisper for CPU/CUDA; MLX uses the Apple Metal GPU")
        return MlxWhisperEngine(args.model, args.data_directory / "models")
    return WhisperEngine(args.model, args.device, args.compute_type, args.beam_size,
                         args.cpu_threads, args.data_directory / "models")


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
        cache_key = hashlib.sha256(json.dumps(
            [self.engine.identity, identity], sort_keys=True,
        ).encode()).hexdigest()
        path = self.cache / (cache_key + ".json")
        if path.exists():
            return self.cached(path, value)
        if not self.lock.acquire(blocking=False):
            raise Busy("Transcription server is busy; retry this recording")
        try:
            if not self.engine.prompt_info(language, prompt)["within_budget"]:
                raise ValueError("Vocabulary prompt exceeds this model's token budget; shorten it or check /v1/check-prompt")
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
                             "backend": getattr(service.engine, "backend", "unknown"),
                             "device": getattr(service.engine, "device", "unknown"),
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
                    if not service.lock.acquire(blocking=False):
                        raise Busy("Transcription server is busy; retry prompt check")
                    try:
                        result = service.engine.prompt_info(value.get("language"), value.get("prompt"))
                    finally:
                        service.lock.release()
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
    parser.add_argument("--backend", default="auto", choices=("auto", "mlx", "faster-whisper"))
    parser.add_argument("--device", default="auto", choices=("auto", "cpu", "cuda", "metal"))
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
    engine = create_engine(args)
    LOG.info("Selected backend %s; device %s; model %s", engine.backend, engine.device, engine.name)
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
        if hasattr(engine, "close"):
            engine.close()
        for sig, handler in previous.items():
            signal.signal(sig, handler)
        LOG.info("Server stopped; completed results retained")


if __name__ == "__main__":
    main()
