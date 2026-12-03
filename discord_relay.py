#!/usr/bin/env python3
"""Foreground Discord transcript relay with a durable filesystem outbox."""

import argparse
from collections import Counter
from datetime import datetime
import fcntl
import hashlib
import json
import logging
import os
from pathlib import Path
import re
import signal
import tempfile
import threading
import time
import tomllib

from discord_api import DiscordClient, DiscordError, NetworkUnavailable, RateLimited, receipt_marker, thread_id
from discord_audio import AudioUploads
from discord_pending import PENDING, EMPTY, accept_transcript, duration_seconds, finalize_transcript
import recorder
import talkabout


LOG = logging.getLogger("frs-discord")


class OutboxIdentityError(RuntimeError):
    """The configured bot is not the owner of these delivery receipts."""


def load_config(path):
    path = Path(path).resolve()
    with path.open("rb") as stream:
        raw = tomllib.load(stream)
    defaults = {
        "recorder_config": "config.toml", "token_env": "DISCORD_BOT_TOKEN",
        "token_file": ".discord-token", "poll_seconds": 3, "retry_seconds": 30,
        "uncertain_wait_seconds": 10, "routes": {}, "communications_role_id": "",
        "upload_audio": True, "audio_max_bytes": 10_000_000,
        "post_audio_immediately": True,
    }
    recorder.only_keys(raw, defaults.keys(), "Discord config")
    config = {**defaults, **raw}
    for key in ("upload_audio", "post_audio_immediately"):
        if type(config[key]) is not bool:
            raise ValueError(f"{key} must be true or false")
    recorder.number(config["audio_max_bytes"], "audio_max_bytes", 1, 100_000_000, integer=True)
    if (not isinstance(config["communications_role_id"], str)
            or (config["communications_role_id"] and not config["communications_role_id"].isdecimal())):
        raise ValueError("communications_role_id must be a quoted role ID or empty")
    for key in ("recorder_config", "token_file"):
        if not isinstance(config[key], str) or not config[key]:
            raise ValueError(f"{key} must be a nonempty path")
        config[key] = (path.parent / config[key]).resolve()
    if not isinstance(config["token_env"], str) or not re.fullmatch(r"[A-Za-z_][A-Za-z_0-9]*", config["token_env"]):
        raise ValueError("token_env must be an environment variable name")
    for key, minimum in (("poll_seconds", 1), ("retry_seconds", 1), ("uncertain_wait_seconds", 5)):
        recorder.number(config[key], key, minimum, 86400)
    recorder.only_keys(config["routes"], {str(n) for n in recorder.FREQUENCIES}, "routes")
    config["routes"] = {int(channel): thread_id(value) for channel, value in config["routes"].items()}
    radio = recorder.load_config(config["recorder_config"])
    config["required_tones"] = {channel["number"]: channel["ctcss_hz"]
                                for channel in radio["channels"] if "ctcss_hz" in channel}
    config["directory"] = radio["recording"]["directory"]
    config["state_directory"] = config["directory"].parent / ".frs-discord"
    return config


def load_token(config):
    token = os.environ.get(config["token_env"], "").strip()
    if not token and config["token_file"].exists():
        if config["token_file"].stat().st_mode & 0o077:
            raise ValueError("Token file must be private: chmod 600 " + str(config["token_file"]))
        token = config["token_file"].read_text().strip()
    if token.startswith("Bot "):
        token = token[4:]
    if not token:
        raise ValueError(f"Set {config['token_env']} or create the private token file; do not put tokens in discord.toml")
    if any(character.isspace() for character in token):
        raise ValueError("Bot token contains unexpected whitespace")
    return token


def atomic_json(path, value):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    descriptor, temporary = tempfile.mkstemp(dir=path.parent, prefix=".job-", suffix=".tmp")
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            json.dump(value, stream, ensure_ascii=False, indent=2)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        Path(temporary).unlink(missing_ok=True)
    directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(directory)
    finally:
        os.close(directory)


def text_chunks(text, limit=1500):
    chunk, units = [], 0
    for character in text:
        size = len(character.encode("utf-16-le")) // 2
        if units + size > limit:
            yield "".join(chunk)
            chunk, units = [], 0
        chunk.append(character)
        units += size
    if chunk:
        yield "".join(chunk)


def message_parts(job):
    # Also clean older snapshots whose Whisper segment newlines were preserved.
    chunks = list(text_chunks(" ".join(job["text"].split())))
    parts = []
    for index, chunk in enumerate(chunks, 1):
        nonce = hashlib.sha256(f"{job['id']}:{job['destination']}:{index}".encode()).hexdigest()[:24]
        numbering = f" · {index}/{len(chunks)}" if len(chunks) > 1 else ""
        content = f"**{compact_header(job['header'])[:180]}{numbering}**\n{chunk}\n{receipt_marker(nonce)}"
        if len(content.encode("utf-16-le")) // 2 > 2000:
            raise ValueError("Discord message exceeds the safe content limit")
        parts.append({"nonce": nonce, "content": content, "status": "pending",
                      "message_id": None, "history_anchor": None, "attempt_started": None})
    return parts


def compact_header(header):
    """Also render older queued snapshots without changing their identity."""
    match = re.fullmatch(r"FRS (\d+) · [\d.]+ MHz · (.+?)(?: · Talkabout (\d+))?", header)
    if not match:
        return header
    channel, when, tone = match.groups()
    timestamp = datetime.fromisoformat(when)
    month = ("Jan", "Feb", "Mar", "Apr", "May", "Jun",
             "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")[timestamp.month - 1]
    return (f"FRS {channel}{'/' + tone if tone else ''} · "
            f"{month} {timestamp.day} {timestamp:%H:%M:%S}")


def transcript_job(source, root, immediate=False, stop=None):
    relative = source.relative_to(root)
    if len(relative.parts) != 4 or not re.fullmatch(r"FRS\d{2}", relative.parts[0]):
        return None
    channel = int(relative.parts[0][3:])
    if channel not in recorder.FREQUENCIES or not source.with_suffix(".mp3").is_file():
        return None
    metadata_path = source.with_suffix(".json")
    metadata = json.loads(metadata_path.read_text()) if metadata_path.exists() else {}
    if not isinstance(metadata, dict) or not isinstance(metadata.get("ctcss", {}), dict):
        raise ValueError("Malformed recording metadata")
    awaiting = not source.is_file()
    measured_source = source.with_suffix(".mp3") if awaiting else source
    before = measured_source.stat()
    if awaiting:
        if not immediate or duration_seconds(measured_source, metadata, stop) <= 2:
            return None
        text = PENDING
    else:
        text = source.read_text(encoding="utf-8").strip()
        if not text:
            if not immediate:
                return None
            text = EMPTY
    after = measured_source.stat()
    if (before.st_size, before.st_mtime_ns) != (after.st_size, after.st_mtime_ns):
        return None
    recording_id = metadata.get("recording_id")
    if recording_id is not None and (
        not isinstance(recording_id, str) or not re.fullmatch(r"[0-9a-f]{64}", recording_id)
    ):
        raise ValueError("Invalid recording identity in metadata")
    identity = "recording:" + recording_id if isinstance(recording_id, str) and recording_id else "path:" + relative.as_posix()
    job_id = hashlib.sha256(identity.encode()).hexdigest()
    clock = relative.stem[:6]
    when = metadata.get("local_part_started_at") or (
        f"{relative.parts[1]} {clock[:2]}:{clock[2:4]}:{clock[4:6]}"
    )
    tone = metadata.get("ctcss", {}).get("talkabout_code")
    header = f"FRS {channel} · {recorder.FREQUENCIES[channel] / 1e6:.6f} MHz · {when}"
    if tone is not None:
        header += f" · Talkabout {tone}"
    header = " ".join(header.split())
    header = compact_header(header)
    return {
        "schema_version": 1, "id": job_id, "source": relative.as_posix(),
        "source_signature": ([-1] if awaiting else []) + [before.st_size, before.st_mtime_ns],
        "awaiting_transcript": awaiting, "transcript_ready": not awaiting,
        "channel": channel, "talkabout_code": tone, "header": header, "text": text,
        "destination": None, "parts": [], "completed": False,
        "created_at": time.time(), "next_attempt": 0, "last_error": None,
    }


class Relay:
    def __init__(self, config, client=None):
        self.config = config
        self.client = client
        self.jobs = config["state_directory"] / "jobs"
        self.jobs.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.discovery_errors = config["state_directory"] / "discovery-errors"
        self.known_sources = {job["source"]: tuple(job.get("source_signature", ()))
                              for job in self.load_jobs()}
        self.network_retry_at = 0
        self.network_failures = 0
        self.unrouted_counts = None
        self.audio = AudioUploads(config, client, self.save, LOG)

    def load_jobs(self):
        jobs = []
        for path in sorted(self.jobs.glob("*.json")):
            value = json.loads(path.read_text())
            if (not isinstance(value, dict) or value.get("schema_version") != 1
                    or value.get("id") != path.stem or not re.fullmatch(r"[0-9a-f]{64}", path.stem)
                    or not isinstance(value.get("parts"), list)
                    or type(value.get("completed")) is not bool
                    or not isinstance(value.get("source"), str)):
                raise ValueError(f"Invalid outbox state {path}; restore it rather than deleting receipts")
            for part in value["parts"]:
                if part.get("status") not in ("pending", "sending", "sent"):
                    raise ValueError(f"Invalid delivery state in {path}")
            jobs.append(value)
        return jobs

    def save(self, job):
        atomic_json(self.jobs / (job["id"] + ".json"), job)

    def ensure_account(self):
        identity = self.client.identity()
        path = self.config["state_directory"] / "account.json"
        if path.exists():
            if json.loads(path.read_text()).get("bot_id") != identity:
                raise OutboxIdentityError("Outbox belongs to a different Discord bot; restore the original bot token")
        else:
            atomic_json(path, {"bot_id": identity})

    def discover(self, stop):
        count = 0
        immediate = self.config.get("post_audio_immediately", True) and self.audio.enabled
        sources = (path.with_suffix(".txt") for path in self.config["directory"].rglob("*.mp3")) if immediate else self.config["directory"].rglob("*.txt")
        for source in sorted(sources):
            if stop.is_set():
                break
            relative = source.relative_to(self.config["directory"]).as_posix()
            error_path = self.discovery_errors / (hashlib.sha256(relative.encode()).hexdigest() + ".json")
            if source.is_symlink() or source.with_suffix(".mp3").is_symlink():
                continue
            try:
                awaiting = not source.is_file()
                stat = (source.with_suffix(".mp3") if awaiting else source).stat()
                signature = ((-1,) if awaiting else ()) + (stat.st_size, stat.st_mtime_ns)
                if self.known_sources.get(relative) == signature:
                    continue
                job = transcript_job(source, self.config["directory"], immediate, stop)
                if job is None:
                    if immediate:
                        self.known_sources[relative] = signature
                    error_path.unlink(missing_ok=True)
                    continue
                path = self.jobs / (job["id"] + ".json")
                if not path.exists():
                    if job["text"] == EMPTY:
                        # No placeholder exists to clear; preserve the previous
                        # behavior of not posting empty recognitions.
                        self.known_sources[relative] = signature
                        continue
                    self.save(job)
                    count += 1
                    LOG.info("Queued FRS %d transcript %s", job["channel"], job["source"])
                elif not awaiting:
                    accept_transcript(self, json.loads(path.read_text()), job)
                self.known_sources[relative] = signature
                error_path.unlink(missing_ok=True)
            except (OSError, ValueError, RuntimeError) as exc:
                atomic_json(error_path, {"source": relative, "error_type": type(exc).__name__})
                LOG.warning("Could not queue %s (%s); original retained for retry", relative, type(exc).__name__)
        return count

    def deliver(self, job, stop):
        if (job["completed"] or stop.is_set() or job["next_attempt"] > time.time()
                or not self.tone_allowed(job)):
            return
        configured = self.destination_for(job)
        if (job["destination"] is not None and configured != job["destination"]
                and all(part["attempt_started"] is None for part in job["parts"])):
            # Correct a bad route only if no POST was ever attempted. Once a send
            # might exist remotely, keep its destination fixed for reconciliation.
            job["destination"], job["parts"] = None, []
            self.save(job)
        if job["destination"] is None:
            destination = configured
            if destination is None:
                raise DiscordError(f"No thread configured for FRS {job['channel']}; transcript remains queued")
            job["destination"] = destination
            job["parts"] = message_parts(job)
            self.save(job)
        destination = job["destination"]
        if all(part["attempt_started"] is None for part in job["parts"]):
            # Reformat queued-but-never-attempted parts too. Never change content
            # or boundaries after a POST may have reached Discord.
            formatted = message_parts(job)
            if formatted != job["parts"]:
                job["parts"] = formatted
                self.save(job)
        self.ensure_account()
        self.client.ensure_thread(destination)
        for part in job["parts"]:
            if stop.is_set():
                return
            if part["status"] == "sent":
                continue
            if part["status"] == "sending":
                wait = self.config["uncertain_wait_seconds"] - (time.time() - part["attempt_started"])
                if wait > 0:
                    job["next_attempt"] = time.time() + wait
                    self.save(job)
                    return
                existing = self.client.find_sent(destination, part["nonce"], part["history_anchor"], stop)
                if existing is not None:
                    part["status"], part["message_id"] = "sent", str(existing["id"])
                    if part is job["parts"][0]:
                        self.audio.observe(job, existing)
                    job["last_error"] = None
                    self.save(job)
                    LOG.info("Recovered Discord acknowledgement for %s, message %s",
                             job["source"], part["message_id"])
                    continue
            else:
                part["history_anchor"] = self.client.latest_message_id(destination)
            upload = self.audio.for_send(job) if part is job["parts"][0] else None
            if (job.get("awaiting_transcript") and not job.get("transcript_ready")
                    and upload is None and job.get("audio", {}).get("status") != "sent"):
                # A placeholder without its audio is useless. Wait for a working
                # upload or for transcription, rather than post an empty promise.
                job["next_attempt"] = job.get("audio", {}).get(
                    "next_attempt", time.time() + self.config["retry_seconds"])
                self.save(job)
                return
            part["status"] = "sending"
            part["attempt_started"] = time.time()
            if upload is not None:
                job["audio"]["status"] = "sending"
            self.save(job)  # Durable before the request: a crash now requires reconciliation.
            try:
                response = self.client.send(destination, part, **({"upload": upload} if upload is not None else {}))
            except DiscordError as exc:
                if exc.status is not None and 400 <= exc.status < 500:
                    # Explicit rejection/rate limit means that request did not post.
                    part["status"] = "pending"
                    if upload is not None and exc.status != 429:
                        self.audio.failed(job, exc)
                        job["audio"]["defer_initial_upload"] = True
                    self.save(job)
                raise
            part["status"], part["message_id"] = "sent", str(response["id"])
            if part is job["parts"][0]:
                self.audio.observe(job, response)
            job["last_error"] = None
            self.save(job)
            LOG.info("Posted %s to thread %s, message %s",
                     job["source"], destination, part["message_id"])
        job["completed"], job["next_attempt"], job["last_error"] = True, 0, None
        self.save(job)
        self.audio.cleanup(job)

    def scan(self, stop):
        self.discover(stop)
        jobs = sorted(self.load_jobs(), key=lambda item: (item["created_at"], item["id"]))
        waiting = Counter()
        ready = []
        for job in jobs:
            if job["completed"] or not self.tone_allowed(job):
                continue
            if job["destination"] is None:
                if self.destination_for(job) is None:
                    waiting[job["channel"]] += 1
                    continue  # Park, don't rewrite/retry/log each job every 30s.
                if (job.get("last_error") or "").startswith("No thread configured"):
                    job["next_attempt"], job["last_error"] = 0, None
                    self.save(job)
            ready.append(job)
        if waiting != self.unrouted_counts:
            if waiting:
                summary = ", ".join(f"FRS {channel}: {count}" for channel, count in sorted(waiting.items()))
                LOG.warning("Transcripts waiting for Discord routes (%s); retained, not posted; "
                            "this notice repeats only when counts change", summary)
            elif self.unrouted_counts:
                LOG.info("No transcripts waiting for Discord routes")
            self.unrouted_counts = waiting
        # Continue snapshotting new transcripts while offline, but do not spend
        # one HTTP timeout on every queued job during the same outage.
        if time.monotonic() < self.network_retry_at:
            return
        for job in ready:
            if stop.is_set():
                break
            try:
                was_completed = job["completed"]
                self.deliver(job, stop)
                if not was_completed and job["completed"] and self.network_failures:
                    LOG.info("Discord delivery recovered; draining queued transcripts")
                    self.network_failures = 0
                    self.network_retry_at = 0
            except InterruptedError:
                break
            except DiscordError as exc:
                delay = exc.seconds if isinstance(exc, RateLimited) else self.config["retry_seconds"]
                if isinstance(exc, NetworkUnavailable):
                    self.network_failures += 1
                    delay = min(30, min(3, self.config["retry_seconds"]) *
                                2 ** min(self.network_failures - 1, 6))
                    self.network_retry_at = time.monotonic() + delay
                job["next_attempt"] = time.time() + delay
                job["last_error"] = str(exc)
                self.save(job)
                LOG.warning("%s: %s; retained for retry", job["source"], exc)
                if isinstance(exc, NetworkUnavailable):
                    LOG.warning("Discord offline; retrying in %.1fs; new transcripts will still be queued", delay)
                    break
        if not stop.is_set() and time.monotonic() >= self.network_retry_at:
            self.finalize_transcripts(stop)
            self.backfill_audio(stop)

    def finalize_transcripts(self, stop):
        for job in self.load_jobs():
            if stop.is_set():
                break
            finalize_transcript(self, job)

    def log_transcript_update(self, job, message_id):
        LOG.info("Updated original message %s with transcript for %s", message_id, job["source"])

    def log_transcript_error(self, job, error):
        LOG.warning("%s: transcript edit pending: %s", job["source"], error)

    def backfill_audio(self, stop):
        if not self.audio.enabled:
            return
        # New text has priority over historical audio. Limit old-message work
        # per poll so a large archive doesn't monopolize the REST client.
        attempted = 0
        for job in sorted(self.load_jobs(), key=lambda item: item["created_at"]):
            if stop.is_set() or attempted >= 2:
                break
            audio = job.get("audio", {})
            if (not job["completed"] or not self.tone_allowed(job) or audio.get("status") == "sent"
                    or audio.get("next_attempt", 0) > time.time()):
                continue
            attempted += 1
            try:
                self.ensure_account()
                self.audio.backfill(job)
            except (DiscordError, OSError) as exc:
                # Account lookups can fail before backfill's own retry tracking.
                if job.get("audio", {}).get("last_error") != str(exc):
                    self.audio.failed(job, exc)
                if isinstance(exc, (NetworkUnavailable, RateLimited)):
                    break

    def status(self):
        counts = Counter()
        for job in self.load_jobs():
            if job.get("awaiting_transcript") and self.tone_allowed(job):
                counts["transcription_pending"] += 1
            if (self.audio.enabled and job["completed"] and self.tone_allowed(job)
                    and job.get("audio", {}).get("status") != "sent"):
                counts["audio_pending"] += 1
            if job["completed"]:
                counts["delivered"] += 1
            elif not self.tone_allowed(job):
                counts["tone_filtered"] += 1
            elif job["destination"] is None and not self.destination_for(job):
                counts["unrouted"] += 1
            elif any(part["status"] == "sending" for part in job["parts"]):
                counts["uncertain"] += 1
            else:
                counts["pending"] += 1
        failures = sum(1 for _ in self.discovery_errors.glob("*.json"))
        if failures:
            counts["discovery_errors"] = failures
        return dict(counts)

    def job_code(self, job):
        code = job.get("talkabout_code")
        # Upgrade previously snapshotted jobs without changing text or receipts.
        if "talkabout_code" not in job:
            source = self.config["directory"] / job["source"]
            if source.with_suffix(".json").exists():
                metadata = json.loads(source.with_suffix(".json").read_text())
                code = metadata.get("ctcss", {}).get("talkabout_code")
        return code

    def tone_allowed(self, job):
        required = self.config.get("required_tones", {}).get(job["channel"])
        return required is None or talkabout.CODE_TO_HZ.get(self.job_code(job)) == required

    def destination_for(self, job):
        from discord_links import Links
        if not self.tone_allowed(job):
            return None
        return (Links(self.config["state_directory"]).resolve(job["channel"], self.job_code(job))
                or self.config["routes"].get(job["channel"]))


def run(config, command, online=False):
    if command == "status":
        print(json.dumps(Relay(config).status(), indent=2))
        return
    if command == "check":
        client = DiscordClient(load_token(config)) if online else None
        if online:
            print("Authenticated bot ID:", client.identity())
        for channel, destination in sorted(config["routes"].items()):
            print(f"FRS {channel}: {destination or 'UNCONFIGURED (will remain queued)'}")
            if destination and online:
                client.ensure_thread(destination)
                print("  Bot access and required role/channel permissions verified")
        from discord_links import Links
        for key, route in sorted(Links(config["state_directory"]).read().items()):
            print(f"Slash link {key}: {route['destination']} (server {route['guild_id']})")
            if online:
                client.ensure_thread(route["destination"])
        return
    state = config["state_directory"]
    state.mkdir(mode=0o700, parents=True, exist_ok=True)
    with (state / "relay.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise RuntimeError("Another Discord relay is running; stop it before this operation") from None
        client = DiscordClient(load_token(config)) if command == "run" else None
        relay = Relay(config, client)
        stop = threading.Event()
        handlers = {}
        for sig in (signal.SIGINT, signal.SIGTERM):
            handlers[sig] = signal.signal(sig, lambda *_: stop.set())
        try:
            if command == "queue":
                relay.discover(stop)
            if command == "queue":
                print(json.dumps(relay.status(), indent=2))
                return
            LOG.info("Discord relay watching %s; durable outbox %s",
                     config["directory"], state)
            while not stop.is_set():
                relay.scan(stop)
                stop.wait(config["poll_seconds"])
        finally:
            for sig, handler in handlers.items():
                signal.signal(sig, handler)
            LOG.info("Stopped; outbox and delivery receipts preserved")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, default=Path(__file__).with_name("discord.toml"))
    parser.add_argument("command", choices=("run", "check", "queue", "status"), nargs="?", default="run")
    parser.add_argument("--online", action="store_true", help="check thread access without posting")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    try:
        run(load_config(args.config), args.command, args.online)
        return 0
    except (OSError, ValueError, RuntimeError) as exc:
        LOG.error("%s", exc)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
