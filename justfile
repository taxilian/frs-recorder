set shell := ["bash", "-eu", "-o", "pipefail", "-c"]

# Show available commands.
default:
    @just --list

# Receive radio traffic and save MP3s; Ctrl+C stops recording.
record:
    @if systemctl is-active --quiet frs-recorder.service; then echo "The recording service is already running. Run 'just stop-recorder-service' first." >&2; exit 1; fi
    python3 recorder.py run

# Watch completed MP3s and save sibling .txt files; Ctrl+C stops transcription.
transcribe:
    nice -n 10 python3 transcriber.py run

# Validate recorder and transcription settings without starting either.
check:
    python3 recorder.py check
    python3 transcriber.py check

# Run all automated tests (the optional real-model test is separate).
test:
    python3 -m unittest -v

# Run just the recording supervisor tests.
test-recorder:
    python3 -m unittest -v test_recorder

# Run just the transcription worker tests.
test-transcriber:
    python3 -m unittest -v test_transcriber.TranscriberTests

# Test the installed local Whisper model against a speech sample.
test-model:
    WHISPER_SMOKE_TEST=1 nice -n 10 python3 -m unittest -v test_transcriber.RealWhisperTest

# Stop the existing recording service before using foreground recording.
stop-recorder-service:
    sudo systemctl stop frs-recorder.service

# Follow logs from the existing recording service.
recorder-service-logs:
    journalctl -u frs-recorder -f
