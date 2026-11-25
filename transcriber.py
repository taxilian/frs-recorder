#!/usr/bin/env python3
"""Transcribe completed recordings locally into sibling .txt files."""

import argparse
import fcntl
import logging
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import tempfile
import threading
import time
import tomllib

import recorder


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
    }
    recorder.only_keys(raw, defaults.keys(), "transcription")
    config = {**defaults, **raw}
    for key in ("recorder_config", "binary", "model"):
        value = config[key]
        if not isinstance(value, str) or not value:
            raise ValueError(f"{key} must be a nonempty path")
        config[key] = (path.parent / value).resolve()
    if not config["binary"].is_file() or not os.access(config["binary"], os.X_OK):
        raise ValueError(f"Whisper executable not available: {config['binary']}")
    if not config["model"].is_file() or config["model"].stat().st_size == 0:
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


def run_command(command, stop, timeout):
    child = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    deadline = time.monotonic() + timeout
    try:
        while True:
            if stop.is_set():
                raise InterruptedError("Transcription service stopping")
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError(f"Command timed out: {command[0]}")
            try:
                _, stderr = child.communicate(timeout=min(0.5, remaining))
            except subprocess.TimeoutExpired:
                continue
            if child.returncode:
                raise RuntimeError(
                    f"{Path(command[0]).name} exited {child.returncode}: "
                    f"{stderr.decode(errors='replace')[-2000:]}"
                )
            return
    finally:
        if child.poll() is None:
            child.terminate()
            try:
                child.communicate(timeout=5)
            except subprocess.TimeoutExpired:
                child.kill()
                child.communicate()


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


def transcribe_file(source, config, stop):
    destination = source.with_suffix(".txt")
    if destination.exists():
        return False
    before = source.stat()
    with tempfile.TemporaryDirectory(prefix="job-", dir=config["work_directory"]) as temporary:
        work = Path(temporary)
        wav = work / "audio.wav"
        output = work / "transcript"
        run_command(
            ["/usr/bin/ffmpeg", "-nostdin", "-v", "error", "-i", str(source),
             "-ar", "16000", "-ac", "1", "-c:a", "pcm_s16le", str(wav)],
            stop, min(config["timeout_seconds"], 120),
        )
        run_command(
            [str(config["binary"]), "--model", str(config["model"]),
             "--file", str(wav), "--threads", str(config["threads"]),
             "--language", config["language"], "--no-gpu", "--no-fallback",
             "--suppress-nst", "--output-txt", "--output-file", str(output),
             "--no-prints"],
            stop, config["timeout_seconds"],
        )
        text = output.with_suffix(".txt").read_text(encoding="utf-8").strip()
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
        config["work_directory"].mkdir(parents=True, exist_ok=True)

    def check_disk(self):
        for path in (self.config["directory"], self.config["work_directory"]):
            if shutil.disk_usage(path).free < self.config["minimum_free_mb"] * 1024**2:
                raise RuntimeError(f"Low disk space at {path}; transcription paused. No files deleted.")

    def scan(self, stop):
        count = 0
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
            except InterruptedError:
                break
            except (OSError, ValueError, RuntimeError) as exc:
                self.retry_after[str(path)] = time.monotonic() + self.config["retry_seconds"]
                LOG.warning("Will retry %s: %s", path, exc)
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
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    try:
        config = load_config(args.config)
        if args.command == "check":
            print(f"Configuration OK. Local transcription of {config['directory']}")
            return 0
        run_foreground(config)
        return 0
    except (OSError, ValueError, RuntimeError) as exc:
        LOG.error("%s", exc)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
