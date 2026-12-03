#!/usr/bin/env python3
"""Receive FRS transmissions and publish completed MP3s into hourly directories."""

import argparse
from datetime import datetime, timezone
import errno
import fcntl
import hashlib
from itertools import chain
import json
import logging
import math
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
import voice_gate
import talkabout


FREQUENCIES = {
    **{n: 462562500 + (n - 1) * 25000 for n in range(1, 8)},
    **{n: 462550000 + (n - 15) * 25000 for n in range(15, 23)},
}
CTCSS_TONES = (
    67.0, 69.3, 71.9, 74.4, 77.0, 79.7, 82.5, 85.4, 88.5, 91.5,
    94.8, 97.4, 100.0, 103.5, 107.2, 110.9, 114.8, 118.8, 123.0, 127.3,
    131.8, 136.5, 141.3, 146.2, 150.0, 151.4, 156.7, 159.8, 162.2, 165.5,
    167.9, 171.3, 173.8, 177.3, 179.9, 183.5, 186.2, 189.9, 192.8, 196.6,
    199.5, 203.5, 206.5, 210.7, 218.1, 225.7, 229.1, 233.6, 241.8, 250.3, 254.1,
)
NAME = re.compile(
    r"FRS(\d{2})_(\d+)Hz_(\d{8}_\d{6})(?:_(\d{8}_\d{6}))?\.mp3"
)
LOG = logging.getLogger("frs-recorder")


def only_keys(table, allowed, section):
    if not isinstance(table, dict):
        raise ValueError(f"{section} must be a table")
    unknown = table.keys() - allowed
    if unknown:
        raise ValueError(f"Unknown settings in {section}: {', '.join(sorted(unknown))}")


def number(value, name, minimum, maximum, integer=False):
    if (
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or not math.isfinite(value)
        or not minimum <= value <= maximum
        or (integer and type(value) is not int)
    ):
        raise ValueError(f"{name} must be {'an integer' if integer else 'a number'} "
                         f"between {minimum} and {maximum}")
    return value


def validate_config(raw, base):
    only_keys(raw, {"receiver", "recording", "channels", "voice"}, "config")
    receiver = raw.get("receiver", {})
    only_keys(receiver, {"serial", "gain_db", "correction_ppm", "binary"}, "receiver")
    receiver = dict(receiver)
    binary = receiver.setdefault("binary", "bin/rtl_airband")
    if not isinstance(binary, str) or not binary:
        raise ValueError("receiver.binary must be a nonempty path")
    receiver["binary"] = (base / binary).resolve()
    serial = receiver.setdefault("serial", "00000001")
    if not isinstance(serial, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", serial):
        raise ValueError("receiver.serial must contain only letters, digits, _ or -")
    number(receiver.setdefault("gain_db", 25.4), "gain_db", 0, 49.6)
    number(receiver.setdefault("correction_ppm", 0), "correction_ppm", -200, 200, True)

    recording = raw.get("recording", {})
    defaults = {
        "directory": "data/recordings",
        "hang_seconds": 0.5,
        "minimum_file_seconds": 1.0,
        "maximum_file_seconds": 600.0,
        "drop_shorter_than_seconds": 0.0,
        "minimum_free_mb": 1024,
    }
    only_keys(recording, defaults.keys(), "recording")
    recording = {**defaults, **recording}
    directory = recording["directory"]
    if not isinstance(directory, str) or not directory or any(ord(c) < 32 for c in directory):
        raise ValueError("recording.directory must be a nonempty path without control characters")
    recording["directory"] = (base / directory).resolve()
    number(recording["hang_seconds"], "hang_seconds", 0.05, 60)
    number(recording["minimum_file_seconds"], "minimum_file_seconds", 1, 3600)
    number(recording["maximum_file_seconds"], "maximum_file_seconds", 1, 86400)
    number(recording["drop_shorter_than_seconds"], "drop_shorter_than_seconds", 0, 86400)
    number(recording["minimum_free_mb"], "minimum_free_mb", 0, 1000000)
    if recording["maximum_file_seconds"] <= recording["minimum_file_seconds"]:
        raise ValueError("maximum_file_seconds must exceed minimum_file_seconds")
    if recording["drop_shorter_than_seconds"] >= recording["maximum_file_seconds"]:
        raise ValueError("drop_shorter_than_seconds must be less than maximum_file_seconds")

    channels = raw.get("channels", [])
    if not isinstance(channels, list) or not 1 <= len(channels) <= 4:
        raise ValueError("Select between one and four channels")
    seen = set()
    checked = []
    for channel in channels:
        only_keys(channel, {"number", "squelch_dbfs", "squelch_snr_db", "ctcss_hz"}, "channel")
        channel = dict(channel)
        n = channel.get("number")
        if type(n) is not int or n not in FREQUENCIES:
            raise ValueError("Allowed 2 W U.S. FRS channels are 1–7 and 15–22")
        if n in seen:
            raise ValueError(f"Channel {n} is selected twice")
        seen.add(n)
        if "ctcss_hz" in channel:
            tone = number(channel["ctcss_hz"], "ctcss_hz", 67, 254.1)
            if tone not in CTCSS_TONES:
                raise ValueError("ctcss_hz must be a standard CTCSS frequency in Hz, not a privacy-code number")
            channel["ctcss_hz"] = float(tone)
        if "squelch_dbfs" in channel and "squelch_snr_db" in channel:
            raise ValueError(f"Channel {n}: choose either absolute or SNR squelch, not both")
        if "squelch_dbfs" in channel:
            number(channel["squelch_dbfs"], "squelch_dbfs", -100, 0, True)
        else:
            number(channel.setdefault("squelch_snr_db", 10.0), "squelch_snr_db", 0.1, 60)
        checked.append(channel)
    voice = raw.get("voice", {})
    only_keys(voice, voice_gate.DEFAULTS.keys(), "voice")
    voice = {**voice_gate.DEFAULTS, **voice}
    if type(voice["enabled"]) is not bool:
        raise ValueError("voice.enabled must be true or false")
    for key in ("binary", "model"):
        if not isinstance(voice[key], str) or not voice[key]:
            raise ValueError(f"voice.{key} must be a nonempty path")
        voice[key] = (base / voice[key]).resolve()
    number(voice["threshold"], "voice.threshold", 0.05, 0.99)
    number(voice["min_speech_seconds"], "voice.min_speech_seconds", 0.05, 86400)
    number(voice["min_speech_fraction"], "voice.min_speech_fraction", 0, 1)
    return {"receiver": receiver, "recording": recording, "channels": checked, "voice": voice}


def load_config(path):
    path = Path(path).resolve()
    with path.open("rb") as stream:
        return validate_config(tomllib.load(stream), path.parent)


def work_directory(config):
    return config["recording"]["directory"].parent / ".frs-recorder"


def render_config(config):
    receiver = config["receiver"]
    recording = config["recording"]
    pieces = [
        "# Generated from config.toml; edit that file, not this one.",
        "localtime = false;",
        "fft_size = 256;",
        f"stats_filepath = {json.dumps(str(work_directory(config) / 'receiver-stats.prom'))};",
        "stats_update_interval = 15;",
        "devices: ({",
        '  type = "rtlsdr";',
        f"  serial = {json.dumps(receiver['serial'])};",
        '  mode = "multichannel";',
        "  centerfreq = 462.4;",
        "  sample_rate = 1.2;",
        f"  gain = {float(receiver['gain_db'])};",
        f"  correction = {receiver['correction_ppm']};",
        "  channels: (",
    ]
    blocks = []
    for channel in config["channels"]:
        n = channel["number"]
        frequency = FREQUENCIES[n]
        if "squelch_dbfs" in channel:
            squelch = f"squelch_threshold = {channel['squelch_dbfs']};"
        else:
            squelch = f"squelch_snr_threshold = {float(channel['squelch_snr_db'])};"
        directory = work_directory(config) / "incoming" / f"FRS{n:02d}"
        ctcss = f"      ctcss = {channel['ctcss_hz']};\n" if "ctcss_hz" in channel else ""
        blocks.append(
            "    {\n"
            f"      freq = {frequency / 1e6:.6f};\n"
            f'      label = "FRS {n}";\n'
            '      modulation = "nfm";\n'
            "      bandwidth = 12500;\n"
            f"      {squelch}\n"
            f"{ctcss}"
            "      outputs: ({\n"
            '        type = "file";\n'
            "        ctcss_metadata = true;\n"
            f"        directory = {json.dumps(str(directory))};\n"
            f'        filename_template = "FRS{n:02d}_{frequency}Hz";\n'
            "        continuous = false;\n"
            "        append = true;\n"
            "        dated_subdirectories = true;\n"
            "        split_on_transmission = true;\n"
            "        split_include_transmission_start = true;\n"
            f"        split_min_file_time = {float(recording['minimum_file_seconds'])};\n"
            f"        split_max_file_time = {float(recording['maximum_file_seconds'])};\n"
            f"        split_max_idle_time = {float(recording['hang_seconds'])};\n"
            f"        split_tx_drop_shorter_than = {float(recording['drop_shorter_than_seconds'])};\n"
            "      });\n"
            "    }"
        )
    return "\n".join(pieces) + "\n" + ",\n".join(blocks) + "\n  );\n});\n"


def destination_path(root, source):
    match = NAME.fullmatch(source.name)
    if not match:
        return None
    channel, frequency, start, part = match.groups()
    channel = int(channel)
    if FREQUENCIES.get(channel) != int(frequency):
        return None
    try:
        # Receiver staging names are UTC; convert the actual instant so historical
        # DST offsets, midnight boundaries and repeated hours are handled correctly.
        timestamp = datetime.strptime(part or start, "%Y%m%d_%H%M%S").replace(
            tzinfo=timezone.utc
        ).astimezone()
    except ValueError:
        return None
    return (
        root / f"FRS{channel:02d}" / timestamp.strftime("%Y-%m-%d")
        / timestamp.strftime("%H") / timestamp.strftime("%H%M%S.mp3")
    )


def recording_metadata(source, config):
    channel, frequency, start, part = NAME.fullmatch(source.name).groups()
    start = datetime.strptime(start, "%Y%m%d_%H%M%S").replace(tzinfo=timezone.utc)
    part = datetime.strptime(part, "%Y%m%d_%H%M%S").replace(tzinfo=timezone.utc) if part else start
    native = Path(str(source) + ".json")
    if native.exists():
        metadata = json.loads(native.read_text())
        if not isinstance(metadata, dict) or not isinstance(metadata.get("ctcss"), dict):
            raise ValueError(f"Invalid CTCSS metadata: {native}")
    else:
        metadata = {"ctcss": {"status": "undetermined", "tone_hz": None,
                              "tones_hz": [], "reason": "legacy_recording_or_missing_detector_metadata"}}
    stat = source.stat()
    metadata.update({
        "schema_version": 1,
        "recording_id": hashlib.sha256(
            f"{source.name}:{stat.st_size}:{stat.st_mtime_ns}".encode()
        ).hexdigest(),
        "channel": int(channel), "frequency_hz": int(frequency),
        "started_at": start.isoformat(), "part_started_at": part.isoformat(),
        "local_part_started_at": part.astimezone().isoformat(),
    })
    settings = next((c for c in config["channels"] if c["number"] == int(channel)), {})
    metadata["ctcss"]["required_hz"] = settings.get("ctcss_hz")
    metadata["ctcss"]["talkabout_code"] = talkabout.detected_code(metadata["ctcss"])
    return metadata


def write_metadata(path, metadata):
    with tempfile.NamedTemporaryFile(
        mode="w", prefix=".metadata-", suffix=".tmp", dir=path.parent, encoding="utf-8"
    ) as temporary:
        os.fchmod(temporary.fileno(), 0o640)
        json.dump(metadata, temporary, indent=2)
        temporary.write("\n")
        temporary.flush()
        os.fsync(temporary.fileno())
        os.link(temporary.name, path)


def publish_file(source, destination, metadata):
    destination.parent.mkdir(parents=True, exist_ok=True)
    base = destination
    suffix = 1
    while True:
        sidecar = destination.with_suffix(".json")
        audio_exists = destination.exists()
        same_audio = audio_exists and os.path.samefile(source, destination)
        metadata_matches = False
        if sidecar.exists():
            try:
                existing = json.loads(sidecar.read_text())
                metadata_matches = isinstance(existing, dict) and existing.get("recording_id") == metadata["recording_id"]
            except (ValueError, OSError):
                pass
        if ((audio_exists and not same_audio) or
                (sidecar.exists() and not metadata_matches) or
                (destination.with_suffix(".txt").exists() and not same_audio)):
            suffix += 1
            destination = base.with_name(f"{base.stem}-dup{suffix:02d}.mp3")
            continue
        try:
            # Publish metadata first so audio-file watchers can immediately read it.
            if not metadata_matches:
                write_metadata(sidecar, metadata)
            # A hard link exposes all audio at once, without overwriting an existing
            # file. It also makes a restart after publication but before unlink safe.
            try:
                os.link(source, destination)
            except OSError as exc:
                if exc.errno != errno.EXDEV:
                    raise
                with tempfile.NamedTemporaryFile(
                    prefix=".publish-", suffix=".tmp", dir=destination.parent
                ) as temporary:
                    shutil.copy2(source, temporary.name)
                    os.link(temporary.name, destination)
            source.unlink(missing_ok=True)
            Path(str(source) + ".json").unlink(missing_ok=True)
            tone = metadata["ctcss"].get("tone_hz")
            description = f"{tone:g} Hz" if isinstance(tone, (int, float)) else metadata["ctcss"]["status"]
            code = metadata["ctcss"].get("talkabout_code")
            if code is not None:
                description += f" / Talkabout {code}"
            LOG.info("Saved %s (CTCSS: %s)", destination, description)
            return destination
        except FileExistsError:
            if os.path.samefile(source, destination):
                source.unlink(missing_ok=True)
                Path(str(source) + ".json").unlink(missing_ok=True)
                return destination
            suffix += 1
            destination = base.with_name(f"{base.stem}-dup{suffix:02d}.mp3")


def publish_completed(config, stop=None, retry_after=None):
    root = config["recording"]["directory"]
    incoming = work_directory(config) / "incoming"
    count = 0
    retry_after = {} if retry_after is None else retry_after
    cancel = stop if stop is not None else threading.Event()
    # Also accept old-layout completed files during the transition. New-format
    # filenames do not match NAME, so already-published audio is never moved.
    for source in chain(incoming.rglob("*.mp3"), root.rglob("FRS*.mp3")):
        if stop is not None and stop.is_set():
            break
        destination = destination_path(root, source)
        if destination is None:
            continue
        if time.monotonic() < retry_after.get(str(source), 0):
            continue
        try:
            metadata = recording_metadata(source, config)
            code = metadata["ctcss"]["talkabout_code"]
            if code is not None:
                destination = destination.with_name(f"{destination.stem}-{code}.mp3")
            if config["voice"]["enabled"] and source.is_relative_to(incoming):
                activity = voice_gate.analyze(source, config["voice"], work_directory(config), cancel)
                if not activity["accepted"]:
                    LOG.info("Rejected %s: speech %.2fs / %.2fs (%.1f%%); CTCSS %s",
                             source.name, activity["speech_seconds"], activity["audio_seconds"],
                             100 * activity["speech_fraction"],
                             metadata["ctcss"].get("tone_hz") or metadata["ctcss"]["status"])
                    source.unlink()
                    Path(str(source) + ".json").unlink(missing_ok=True)
                    retry_after.pop(str(source), None)
                    continue
                metadata["voice_activity"] = activity
            publish_file(source, destination, metadata)
            retry_after.pop(str(source), None)
            count += 1
        except InterruptedError:
            break
        except (OSError, ValueError, RuntimeError) as exc:
            retry_after[str(source)] = time.monotonic() + 60
            LOG.warning("Will retry saving %s: %s", source, exc)
    return count


def prepare_directories(config):
    config["recording"]["directory"].mkdir(parents=True, exist_ok=True)
    for channel in config["channels"]:
        (work_directory(config) / "incoming" / f"FRS{channel['number']:02d}").mkdir(
            parents=True, exist_ok=True
        )


def check_disk(config):
    recording = config["recording"]
    for directory in (recording["directory"], work_directory(config)):
        free = shutil.disk_usage(directory).free
        if free < recording["minimum_free_mb"] * 1024 * 1024:
            raise RuntimeError(
                f"Low disk space at {directory}: {free / 1024**2:.0f} MiB free, "
                f"minimum {recording['minimum_free_mb']} MiB. No recordings were deleted."
            )


def stop_receiver(child):
    if child.poll() is None:
        child.terminate()
        try:
            child.wait(timeout=20)
        except subprocess.TimeoutExpired:
            LOG.error("Receiver did not stop within 20s; forcing shutdown. "
                      "Any unfinished .tmp files are preserved.")
            child.kill()
            child.wait()


def run_service(config, binary):
    prepare_directories(config)
    state = work_directory(config)
    stop = threading.Event()
    handlers = {}
    retry_after = {}
    with (state / "recorder.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise RuntimeError("Another recording service is already running") from exc
        check_disk(config)
        generated = state / "rtl_airband.conf"
        temporary = generated.with_suffix(".conf.new")
        temporary.write_text(render_config(config))
        temporary.replace(generated)
        for sig in (signal.SIGTERM, signal.SIGINT):
            handlers[sig] = signal.signal(sig, lambda *_: stop.set())
        child = None
        try:
            child = subprocess.Popen([binary, "-F", "-e", "-c", str(generated)])
            LOG.info("Monitoring FRS channels %s; receiver PID %d",
                     ", ".join(str(c["number"]) for c in config["channels"]), child.pid)
            if config["voice"]["enabled"]:
                LOG.info("Voice gate: threshold %.2f, at least %.2fs speech and %.1f%% of clip",
                         config["voice"]["threshold"], config["voice"]["min_speech_seconds"],
                         100 * config["voice"]["min_speech_fraction"])
            next_disk_check = time.monotonic() + 10
            try:
                while not stop.is_set():
                    if child.poll() is not None:
                        code = child.returncode
                        LOG.error("Receiver exited unexpectedly with status %d", code)
                        return code if code > 0 else 1
                    if time.monotonic() >= next_disk_check:
                        check_disk(config)
                        next_disk_check = time.monotonic() + 10
                    publish_completed(config, stop, retry_after)
                    stop.wait(2)
            finally:
                stop_receiver(child)
                publish_completed(config, stop if config["voice"]["enabled"] else None, retry_after)
            return 0
        finally:
            if child is not None:
                stop_receiver(child)
            for sig, handler in handlers.items():
                signal.signal(sig, handler)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, default=Path(__file__).with_name("config.toml"))
    subparsers = parser.add_subparsers(dest="command", required=True)
    subparsers.add_parser("check", help="validate settings without opening the receiver")
    subparsers.add_parser("render", help="print generated RTLSDR-Airband configuration")
    run = subparsers.add_parser("run", help="run the recording service")
    run.add_argument("--binary", help="override receiver.binary")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    try:
        config = load_config(args.config)
        if config["voice"]["enabled"]:
            voice_gate.check_resources(config["voice"])
        if args.command == "check":
            print("Configuration OK. Channels: " +
                  ", ".join(str(c["number"]) for c in config["channels"]))
        elif args.command == "render":
            print(render_config(config), end="")
        else:
            binary = args.binary or str(config["receiver"]["binary"])
            capability = subprocess.run(
                [binary, "-T"], capture_output=True, text=True, timeout=5
            )
            if capability.returncode or capability.stdout.strip() != "ctcss-metadata-v1":
                raise RuntimeError("Receiver lacks CTCSS metadata support. Run 'just build-receiver'.")
            return run_service(config, binary)
        return 0
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
        LOG.error("%s", exc)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
