"""Local Silero speech-activity screening before publication."""

from pathlib import Path
import re
import tempfile
import wave

from process_utils import run_command


DEFAULTS = {
    "enabled": False,
    "binary": "/home/richard/whisper.cpp/build/bin/whisper-vad-speech-segments",
    "model": "models/ggml-silero-v6.2.0.bin",
    "threshold": 0.65,
    "min_speech_seconds": 0.3,
    "min_speech_fraction": 0.05,
}


def check_resources(settings):
    import os
    if not settings["binary"].is_file() or not os.access(settings["binary"], os.X_OK):
        raise ValueError(f"VAD executable unavailable: {settings['binary']}")
    if not settings["model"].is_file() or settings["model"].stat().st_size == 0:
        raise ValueError(f"VAD model unavailable: {settings['model']}")


def speech_duration(output, duration):
    summary = re.search(r"Detected (\d+) speech segments:", output)
    segments = re.findall(
        r"Speech segment \d+: start = ([\d.]+), end = ([\d.]+)", output
    )
    if summary is None or int(summary[1]) != len(segments):
        raise ValueError("Unexpected VAD output; recording retained for retry")
    intervals = []
    for start, end in segments:
        # The pinned whisper-vad-speech-segments CLI uses centiseconds, not seconds.
        start, end = float(start) / 100, float(end) / 100
        if not 0 <= start < end <= duration + 0.05:
            raise ValueError("Invalid VAD timestamps; recording retained for retry")
        intervals.append((start, min(end, duration)))
    total, previous_end = 0.0, 0.0
    for start, end in sorted(intervals):
        total += max(0, end - max(start, previous_end))
        previous_end = max(previous_end, end)
    return total


def analyze(source, settings, work_directory, stop):
    check_resources(settings)
    work = work_directory / "voice-gate"
    work.mkdir(parents=True, exist_ok=True)
    before = source.stat()
    with tempfile.TemporaryDirectory(prefix="clip-", dir=work) as temporary:
        wav = Path(temporary) / "voice.wav"
        # Remove subaudible tones for classification only; retained audio and CTCSS
        # measurement are unchanged. Speech classification must not count CTCSS hum.
        # Short Airband MP3 clips can be too small for FFmpeg's format probe.
        # Keep autodetection for WAV fixtures/other supported inputs.
        input_format = ["-f", "mp3"] if source.suffix.lower() == ".mp3" else []
        run_command([
            "/usr/bin/ffmpeg", "-nostdin", "-v", "error", *input_format, "-i", str(source),
            "-af", "highpass=f=250,lowpass=f=3500", "-ar", "16000",
            "-ac", "1", "-c:a", "pcm_s16le", str(wav),
        ], stop, 120)
        with wave.open(str(wav), "rb") as audio:
            duration = audio.getnframes() / audio.getframerate()
        if duration <= 0:
            raise ValueError("Empty decoded audio; recording retained for retry")
        output = run_command([
            str(settings["binary"]), "--file", str(wav),
            "--vad-model", str(settings["model"]), "--threads", "1",
            "--vad-threshold", str(settings["threshold"]),
            "--vad-min-speech-duration-ms", "100",
            "--vad-min-silence-duration-ms", "100",
            "--vad-speech-pad-ms", "0", "--vad-samples-overlap", "0", "--no-prints",
        ], stop, 120)
        speech = speech_duration(output, duration)
    after = source.stat()
    if (before.st_size, before.st_mtime_ns) != (after.st_size, after.st_mtime_ns):
        raise ValueError("Recording changed during speech screening; retained for retry")
    fraction = speech / duration
    return {
        "detector": "silero-v6.2.0",
        "accepted": speech >= settings["min_speech_seconds"] and fraction >= settings["min_speech_fraction"],
        "speech_seconds": round(speech, 3), "audio_seconds": round(duration, 3),
        "speech_fraction": round(fraction, 4), "threshold": settings["threshold"],
        "min_speech_seconds": settings["min_speech_seconds"],
        "min_speech_fraction": settings["min_speech_fraction"],
    }
