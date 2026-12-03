"""Durable MP3 snapshots and attachment backfill for saved Discord receipts."""

import hashlib
import os
from pathlib import Path
import tempfile
import time

from discord_api import DiscordError, NetworkUnavailable, RateLimited


class AudioUploads:
    def __init__(self, config, client, save, logger):
        self.config, self.client, self.save, self.log = config, client, save, logger
        self.enabled = config.get("upload_audio", True)
        self.spool = config["state_directory"] / "audio"

    def prepare(self, job):
        audio = job.get("audio")
        if audio is not None and audio["status"] == "sent":
            return None
        if audio is not None and audio.get("next_attempt", 0) > time.time():
            return None
        path = self.spool / (job["id"] + ".mp3")
        maximum = self.config.get("audio_max_bytes", 10_000_000)
        if audio is not None and audio.get("sha256") and path.is_file():
            if path.stat().st_size > maximum:
                raise DiscordError("Audio snapshot exceeds attachment limit; upload refused")
            data = path.read_bytes()
        else:
            root = self.config["directory"].resolve()
            source = (root / job["source"]).with_suffix(".mp3").resolve()
            if not source.is_relative_to(root):
                raise DiscordError("Audio source is outside recording directory; upload refused")
            try:
                before = source.stat()
                if before.st_size > maximum:
                    raise DiscordError(f"MP3 exceeds configured {maximum}-byte attachment limit; text retained")
                with source.open("rb") as stream:
                    data = stream.read(maximum + 1)
                after = source.stat()
            except FileNotFoundError:
                raise DiscordError("Local MP3 is missing; original message will not be reposted") from None
            if (before.st_size, before.st_mtime_ns) != (after.st_size, after.st_mtime_ns):
                raise DiscordError("Audio changed while snapshotting; retained for retry")
            if not data or len(data) > maximum:
                raise DiscordError("MP3 is empty or exceeds attachment limit; text retained")
            digest = hashlib.sha256(data).hexdigest()
            if audio is not None and audio.get("sha256") not in (None, digest):
                raise DiscordError("Local MP3 no longer matches the saved upload snapshot")
            self.spool.mkdir(mode=0o700, parents=True, exist_ok=True)
            descriptor, temporary = tempfile.mkstemp(prefix=".audio-", dir=self.spool)
            try:
                with os.fdopen(descriptor, "wb") as stream:
                    stream.write(data)
                    stream.flush()
                    os.fsync(stream.fileno())
                os.replace(temporary, path)
                directory = os.open(self.spool, os.O_RDONLY | os.O_DIRECTORY)
                try:
                    os.fsync(directory)
                finally:
                    os.close(directory)
            finally:
                Path(temporary).unlink(missing_ok=True)
            if audio is None or not audio.get("sha256"):
                audio = {"status": "pending", "sha256": digest, "size": len(data),
                         "filename": f"FRS{job['channel']:02d}-{job['id'][:24]}.mp3",
                         "attachment_id": None, "last_error": None, "next_attempt": 0}
                job["audio"] = audio
                self.save(job)
        if len(data) > maximum or hashlib.sha256(data).hexdigest() != audio["sha256"]:
            raise DiscordError("Audio snapshot failed integrity/size check; upload refused")
        return {**audio, "data": data}

    def failed(self, job, error):
        audio = job.setdefault("audio", {"status": "pending"})
        # A failed/lost response is not success. Read the saved message before
        # any future PATCH, and keep text delivery independent of audio errors.
        changed = audio.get("last_error") != str(error)
        audio["last_error"] = str(error)
        delay = error.seconds if isinstance(error, RateLimited) else max(30, self.config["retry_seconds"])
        audio["next_attempt"] = time.time() + delay
        self.save(job)
        if changed:
            self.log.warning("%s: audio pending: %s", job["source"], error)

    def for_send(self, job):
        if not self.enabled:
            return None
        if job.get("audio", {}).pop("defer_initial_upload", False):
            self.save(job)
            return None
        try:
            return self.prepare(job)
        except (DiscordError, OSError) as exc:
            self.failed(job, exc)
            return None

    def observe(self, job, message):
        audio = job.get("audio")
        if not audio or not audio.get("filename"):
            return False
        for attachment in message.get("attachments", []):
            if (attachment.get("filename") == audio["filename"]
                    and attachment.get("size") == audio["size"]):
                audio.update(status="sent", attachment_id=str(attachment["id"]),
                             last_error=None, next_attempt=0)
                return True
        return False

    def cleanup(self, job):
        # Only remove our private copy after the attachment receipt is durable.
        # Never remove the original recording.
        if job.get("audio", {}).get("status") == "sent":
            (self.spool / (job["id"] + ".mp3")).unlink(missing_ok=True)

    def backfill(self, job):
        if (not self.enabled or not job["completed"]
                or job.get("audio", {}).get("status") == "sent"
                or job.get("audio", {}).get("next_attempt", 0) > time.time()):
            return
        try:
            first = job["parts"][0] if job["parts"] else {}
            message_id = first.get("message_id")
            if not message_id:
                raise DiscordError("No original message receipt; refusing to post a replacement")
            upload = self.prepare(job)
            if upload is None:
                return
            # Always GET, including after a crash/lost PATCH response. This
            # checks the original message, not an arbitrary history search.
            message = self.client.get_message(job["destination"], message_id)
            if self.observe(job, message):
                self.save(job)
                self.cleanup(job)
                return
            job["audio"]["status"] = "sending"
            self.save(job)
            response = self.client.attach_audio(job["destination"], message, upload)
            if not self.observe(job, response):
                raise DiscordError("Upload acknowledgement lacks the expected MP3; outcome uncertain")
            self.save(job)
            self.cleanup(job)
            self.log.info("Attached audio to original message %s for %s", message_id, job["source"])
        except (DiscordError, OSError) as exc:
            self.failed(job, exc)
            if isinstance(exc, (NetworkUnavailable, RateLimited)):
                raise
