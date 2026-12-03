"""Audio-first posting followed by restart-safe edits of the original message."""

import math
import time

from discord_api import DiscordError, RateLimited
from process_utils import run_command


PENDING = "<Transcription pending>"
EMPTY = "<No speech recognized>"


def duration_seconds(source, metadata, stop):
    voice = metadata.get("voice_activity")
    measured = voice.get("audio_seconds") if isinstance(voice, dict) else None
    if isinstance(measured, (int, float)) and not isinstance(measured, bool) and math.isfinite(measured):
        return measured
    result = run_command([
        "/usr/bin/ffprobe", "-v", "error", "-f", "mp3", "-i", str(source),
        "-show_entries", "format=duration", "-of", "default=noprint_wrappers=1:nokey=1",
    ], stop, 20)
    duration = float(result.strip())
    if not math.isfinite(duration) or duration < 0:
        raise ValueError("Invalid MP3 duration; retained for retry")
    return duration


def accept_transcript(relay, old, new):
    """Snapshot the first completed transcript; later user edits don't repost."""
    if not old.get("awaiting_transcript") or old.get("transcript_ready"):
        return
    from discord_relay import message_parts
    old["text"] = new["text"]
    old["source_signature"] = new["source_signature"]
    old["transcript_ready"] = True
    if all(part["attempt_started"] is None for part in old["parts"]):
        # No placeholder could exist remotely: simply send the final text.
        old["awaiting_transcript"] = False
        if old["destination"] is not None:
            old["parts"] = message_parts(old)
    else:
        # Keep the placeholder receipt/content unchanged until its uncertain
        # send has been reconciled. Freeze the desired final contents separately.
        old["transcript_parts"] = message_parts(old)
    relay.save(old)


def finalize_transcript(relay, job):
    if (not job.get("awaiting_transcript") or not job.get("transcript_ready")
            or not job["completed"] or not relay.tone_allowed(job)):
        return
    update = job.setdefault("transcript_update", {"status": "pending", "next_attempt": 0,
                                                 "last_error": None})
    if update["next_attempt"] > time.time():
        return
    message_id = job["parts"][0]["message_id"]
    try:
        relay.ensure_account()
        message = relay.client.get_message(job["destination"], message_id)
        desired = job["transcript_parts"]
        if message.get("content") != desired[0]["content"]:
            update["status"] = "sending"
            relay.save(job)
            relay.client.edit_transcript(job["destination"], message, desired[0]["content"])
        # GET comparison also recovers an accepted edit whose response was lost.
        desired[0].update(status="sent", message_id=message_id,
                          attempt_started=job["parts"][0]["attempt_started"])
        job["parts"] = desired
        job.pop("transcript_parts")
        job["completed"] = len(desired) == 1
        job["awaiting_transcript"] = False
        job["next_attempt"], job["last_error"] = 0, None
        update.update(status="sent", next_attempt=0, last_error=None)
        relay.save(job)
        relay.log_transcript_update(job, message_id)
    except DiscordError as exc:
        changed = update.get("last_error") != str(exc)
        delay = exc.seconds if isinstance(exc, RateLimited) else relay.config["retry_seconds"]
        update.update(next_attempt=time.time() + delay, last_error=str(exc))
        relay.save(job)
        if changed:
            relay.log_transcript_error(job, exc)
