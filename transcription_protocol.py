"""Small, versioned VPN transcription protocol; no external dependencies."""

import base64
import hashlib
import json
import re

VERSION = 1
MAX_AUDIO_BYTES = 25 * 1024 * 1024
MAX_REQUEST_BYTES = ((MAX_AUDIO_BYTES + 2) // 3) * 4 + 8192


def request_id(audio_sha256, language, prompt):
    return hashlib.sha256(json.dumps(
        [VERSION, audio_sha256, language, prompt], separators=(",", ":"), ensure_ascii=False,
    ).encode()).hexdigest()


def validate_options(language, prompt):
    if not isinstance(language, str) or not re.fullmatch(r"[a-z]{2,3}|auto", language):
        raise ValueError("language must be an ISO language code or auto")
    if not isinstance(prompt, str) or len(prompt) > 1000:
        raise ValueError("prompt must be a string of at most 1000 characters")


def make_request(audio, language, prompt):
    validate_options(language, prompt)
    if not audio or len(audio) > MAX_AUDIO_BYTES:
        raise ValueError("MP3 must be nonempty and at most 25 MiB")
    sha = hashlib.sha256(audio).hexdigest()
    return {"version": VERSION, "request_id": request_id(sha, language, prompt),
            "audio_sha256": sha, "language": language, "prompt": prompt,
            "audio_base64": base64.b64encode(audio).decode("ascii")}


def parse_request(value):
    if not isinstance(value, dict) or value.get("version") != VERSION:
        raise ValueError("Unsupported transcription protocol")
    language, prompt = value.get("language"), value.get("prompt")
    validate_options(language, prompt)
    encoded = value.get("audio_base64")
    if not isinstance(encoded, str) or len(encoded) > MAX_REQUEST_BYTES:
        raise ValueError("Missing or oversized audio_base64")
    try:
        audio = base64.b64decode(encoded, validate=True)
    except (ValueError, TypeError):
        raise ValueError("Invalid base64 audio") from None
    if not audio or len(audio) > MAX_AUDIO_BYTES:
        raise ValueError("MP3 must be nonempty and at most 25 MiB")
    sha = hashlib.sha256(audio).hexdigest()
    identity = request_id(sha, language, prompt)
    if value.get("audio_sha256") != sha or value.get("request_id") != identity:
        raise ValueError("Audio checksum or request identity mismatch")
    return audio, language, prompt, identity, sha


def validate_response(value, request):
    if (not isinstance(value, dict) or value.get("version") != VERSION
            or value.get("request_id") != request["request_id"]
            or value.get("audio_sha256") != request["audio_sha256"]
            or not isinstance(value.get("text"), str)
            or not isinstance(value.get("model"), str)):
        raise ValueError("Unexpected transcription response/checksum; result not saved")
    return value
