#!/usr/bin/env python3
"""Transcribe completed recordings locally or over a trusted VPN into sibling .txt files."""

import argparse
import fcntl
import logging
import os
from pathlib import Path
import re
import shutil
import signal
import tempfile
import threading
import time
import tomllib

import recorder
from process_utils import run_command
import remote_transcription


LOG = logging.getLogger("frs-transcriber")


def load_config(path):
    path = Path(path).resolve()
    with path.open("rb") as stream:
        raw = tomllib.load(stream)
    defaults = {
        "recorder_config": "config.toml",
        "binary": "/home/richard/whisper.cpp/build/bin/whisper-cli",
        "model": "models/ggml-base.en.bin",
        "language": "en",
        "threads": 2,
        "poll_seconds": 3,
        "retry_seconds": 60,
        "timeout_seconds": 1800,
        "prompt": "",
        "backend": "local",
        "server_url": "",
        "remote_timeout_seconds": 120,
        "remote_connect_timeout_seconds": 5,
        "fallback_to_local": False,
    }
    recorder.only_keys(raw, defaults.keys(), "transcription")
    config = {**defaults, **raw}
    if not isinstance(config["prompt"], str) or len(config["prompt"]) > 1000:
        raise ValueError("prompt must be a short string (at most 1000 characters)")
    config["prompt"] = " ".join(config["prompt"].split())
    if config["backend"] not in ("local", "remote"):
        raise ValueError("backend must be local or remote")
    if type(config["fallback_to_local"]) is not bool:
        raise ValueError("fallback_to_local must be true or false")
    if config["backend"] == "remote":
        config["server_url"] = remote_transcription.validate_url(config["server_url"])
    recorder.number(config["remote_timeout_seconds"], "remote_timeout_seconds", 1, 3600)
    recorder.number(config["remote_connect_timeout_seconds"], "remote_connect_timeout_seconds", 1, 120)
    for key in ("recorder_config", "binary", "model"):
        value = config[key]
        if not isinstance(value, str) or not value:
            raise ValueError(f"{key} must be a nonempty path")
        config[key] = (path.parent / value).resolve()
    needs_local = config["backend"] == "local" or config["fallback_to_local"]
    if needs_local and (not config["binary"].is_file() or not os.access(config["binary"], os.X_OK)):
        raise ValueError(f"Whisper executable not available: {config['binary']}")
    if needs_local and (not config["model"].is_file() or config["model"].stat().st_size == 0):
        raise ValueError(f"Whisper model not available: {config['model']}")
    if not isinstance(config["language"], str) or not re.fullmatch(
        r"[a-z]{2,3}|auto", config["language"]
    ):
        raise ValueError("language must be a language code such as en, or auto")
    recorder.number(config["threads"], "threads", 1, 4, integer=True)
    recorder.number(config["poll_seconds"], "poll_seconds", 1, 300)
    recorder.number(config["retry_seconds"], "retry_seconds", 1, 86400)
    recorder.number(config["timeout_seconds"], "timeout_seconds", 1, 86400)
    radio = recorder.load_config(config["recorder_config"])
    config["directory"] = radio["recording"]["directory"]
    config["minimum_free_mb"] = radio["recording"]["minimum_free_mb"]
    config["work_directory"] = config["directory"].parent / ".frs-transcriber"
    return config


def write_transcript(destination, text):
    with tempfile.NamedTemporaryFile(
        mode="w", encoding="utf-8", prefix=f".{destination.stem}-",
        suffix=".tmp", dir=destination.parent,
    ) as temporary:
        os.fchmod(temporary.fileno(), 0o640)
        temporary.write(text)
        temporary.flush()
        os.fsync(temporary.fileno())
        try:
            os.link(temporary.name, destination)
        except FileExistsError:
            return False
    return True


def recognize_local(source, config, stop):
    with tempfile.TemporaryDirectory(prefix="job-", dir=config["work_directory"]) as temporary:
        work = Path(temporary)
        wav = work / "audio.wav"
        output = work / "transcript"
        run_command(
            ["/usr/bin/ffmpeg", "-nostdin", "-v", "error", "-f", "mp3", "-i", str(source),
             "-ar", "16000", "-ac", "1", "-c:a", "pcm_s16le", str(wav)],
            stop, min(config["timeout_seconds"], 120),
        )
        run_command(
            [str(config["binary"]), "--model", str(config["model"]),
             "--file", str(wav), "--threads", str(config["threads"]),
             "--language", config["language"], "--no-gpu", "--no-fallback",
              "--suppress-nst", "--output-txt", "--output-file", str(output),
              "--no-prints", *(["--prompt", config["prompt"]] if config.get("prompt") else [])],
            stop, config["timeout_seconds"],
        )
        # whisper.cpp writes one line per decoding segment, not per audible pause
        # or paragraph. Do not expose those arbitrary boundaries as formatting.
        text = " ".join(output.with_suffix(".txt").read_text(encoding="utf-8").split())
        return text


def transcribe_file(source, config, stop):
    destination = source.with_suffix(".txt")
    if destination.exists():
        return False
    before = source.stat()
    if config.get("backend", "local") == "remote":
        try:
            text = remote_transcription.transcribe(source, config, stop)
        except InterruptedError:
            raise  # Explicit shutdown must never start another inference.
        except (OSError, ValueError, RuntimeError) as exc:
            if stop.is_set():
                raise InterruptedError("Transcription service stopping") from None
            if not config.get("fallback_to_local", False):
                raise
            LOG.warning("Remote transcription failed for %s (%s); using local %s for this "
                        "recording; the next recording will try remote again",
                        source, exc, config["model"].name)
            text = recognize_local(source, config, stop)
    else:
        text = recognize_local(source, config, stop)
    text = " ".join(text.split())
    after = source.stat()
    if (before.st_size, before.st_mtime_ns) != (after.st_size, after.st_mtime_ns):
        raise RuntimeError(f"Audio changed while being transcribed: {source}")
    if stop.is_set():
        raise InterruptedError("Transcription service stopping")
    return write_transcript(destination, text + "\n" if text else "")


class Transcriber:
    def __init__(self, config):
        self.config = config
        self.retry_after = {}
        self.remote_retry_at = 0
        self.remote_offline = False
        config["work_directory"].mkdir(parents=True, exist_ok=True)

    def check_disk(self):
        for path in (self.config["directory"], self.config["work_directory"]):
            if shutil.disk_usage(path).free < self.config["minimum_free_mb"] * 1024**2:
                raise RuntimeError(f"Low disk space at {path}; transcription paused. No files deleted.")

    def scan(self, stop):
        count = 0
        if not self.config.get("fallback_to_local", False) and time.monotonic() < self.remote_retry_at:
            return count
        candidates = []
        for path in self.config["directory"].rglob("*.mp3"):
            if stop.is_set():
                return count
            if path.is_symlink() or path.with_suffix(".txt").exists():
                continue
            if time.monotonic() < self.retry_after.get(str(path), 0):
                continue
            try:
                candidates.append((path.stat().st_mtime_ns, path))
            except FileNotFoundError:
                continue
        for _, path in sorted(candidates):
            if stop.is_set():
                break
            self.check_disk()
            started = time.monotonic()
            try:
                LOG.info("Transcribing %s", path)
                if transcribe_file(path, self.config, stop):
                    count += 1
                    self.retry_after.pop(str(path), None)
                    LOG.info("Saved %s (%.1fs processing)",
                             path.with_suffix(".txt"), time.monotonic() - started)
                    if self.remote_offline:
                        LOG.info("Transcription server recovered; draining queued recordings")
                        self.remote_offline = False
            except InterruptedError:
                break
            except (OSError, ValueError, RuntimeError) as exc:
                delay = getattr(exc, "retry_after", None) or self.config["retry_seconds"]
                self.retry_after[str(path)] = time.monotonic() + delay
                LOG.warning("Will retry %s: %s", path, exc)
                if (isinstance(exc, remote_transcription.RemoteError) and exc.retryable
                        and not self.config.get("fallback_to_local", False)):
                    self.remote_retry_at = time.monotonic() + min(30, delay)
                    self.remote_offline = True
                    LOG.warning("Remote transcription unavailable/busy; recordings retained; retry in %.1fs",
                                min(30, delay))
                    break
        return count


def run_foreground(config):
    worker = Transcriber(config)
    stop = threading.Event()
    handlers = {}
    with (config["work_directory"] / "transcriber.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise RuntimeError("Another transcription service is already running") from exc
        for sig in (signal.SIGTERM, signal.SIGINT):
            handlers[sig] = signal.signal(sig, lambda *_: stop.set())
        try:
            if config.get("backend", "local") == "remote":
                LOG.info("Watching %s; remote transcription via %s; originals retained on this Pi",
                         config["directory"], config["server_url"])
                if config.get("fallback_to_local", False):
                    LOG.info("Per-recording fallback: local %s; remote is attempted for every recording",
                             config["model"].name)
            else:
                LOG.info("Watching %s; model %s, %d threads, local processing only",
                         config["directory"], config["model"].name, config["threads"])
            while not stop.is_set():
                worker.scan(stop)
                stop.wait(config["poll_seconds"])
        finally:
            LOG.info("Stopped; recordings and completed transcripts are unchanged.")
            for sig, handler in handlers.items():
                signal.signal(sig, handler)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, default=Path(__file__).with_name("transcription.toml"))
    parser.add_argument("command", choices=("check", "run"))
    parser.add_argument("--online", action="store_true", help="check remote readiness and vocabulary budget without uploading audio")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    try:
        config = load_config(args.config)
        if args.command == "check":
            print(f"Configuration OK. {config['backend']} transcription of {config['directory']}")
            if args.online:
                if config["backend"] != "remote":
                    raise ValueError("--online requires backend=remote")
                health, prompt = remote_transcription.check(config)
                print(f"Server ready: {health['model']} "
                      f"({health.get('backend', 'unknown')}/{health.get('device', 'unknown')}); "
                      f"vocabulary {prompt['tokens']}/{prompt['limit']} tokens")
            return 0
        run_foreground(config)
        return 0
    except (OSError, ValueError, RuntimeError) as exc:
        LOG.error("%s", exc)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
