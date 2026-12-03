set shell := ["bash", "-eu", "-o", "pipefail", "-c"]

# Show available commands.
default:
    @just --list

# Create neutral local configurations without overwriting existing private ones.
init-config:
    python3 -c 'from pathlib import Path; import shutil; [(shutil.copyfile(p, q), print("Created", q)) for p in Path(".").glob("*.example.toml") if not (q := p.with_name(p.name.replace(".example.toml", ".toml"))).exists()]'

# Start the complete stack with labeled logs; Ctrl+C stops everything.
start:
    python3 -u start.py

# Check all local prerequisites without receiving or connecting to Discord.
start-check:
    python3 start.py --check

# Receive radio traffic and save MP3s; Ctrl+C stops recording.
record:
    @if systemctl is-active --quiet frs-recorder.service; then echo "The recording service is already running. Run 'just stop-recorder-service' first." >&2; exit 1; fi
    python3 recorder.py run

# Watch completed MP3s and save sibling .txt files; Ctrl+C stops transcription.
transcribe:
    nice -n 10 python3 transcriber.py run

# Install the model server on the fast computer (not needed on the Pi).
transcription-server-install:
    python3 -m venv .venv-server
    .venv-server/bin/python -m pip install -r requirements-server.txt

# Foreground server; pass its VPN address, e.g. `just transcription-server 100.64.1.2`.
transcription-server host="127.0.0.1":
    .venv-server/bin/python -u transcription_server.py --host "{{host}}"

# Verify remote model/readiness/prompt budget, without uploading recordings.
transcription-server-check:
    python3 transcriber.py check --online

# One Discord bot: slash commands and durable delivery, with live logs.
discord:
    .venv-discord/bin/python -u discord_commands.py

# Install the optional Gateway command client in a project-local environment.
discord-install:
    python3 -m venv .venv-discord
    .venv-discord/bin/python -m pip install -r requirements-discord.txt

# Compatibility alias; do not run alongside `just discord`.
discord-bot: discord

# Show routes without connecting or posting.
discord-check:
    python3 discord_relay.py check

# Verify bot/thread permissions without posting (requires token).
discord-check-online:
    python3 discord_relay.py check --online

# Discover existing transcripts into the durable outbox without network access.
discord-queue:
    python3 discord_relay.py queue

# Show queued/delivered counts, including while the relay is running.
discord-status:
    python3 discord_relay.py status
# Validate recorder and transcription settings without starting either.
check:
    python3 recorder.py check
    python3 transcriber.py check

# Run all automated tests (the optional real-model test is separate).
test:
    python3 -m unittest -v

# Build/test the pinned receiver with pre-MP3 CTCSS detection (no sudo).
build-receiver:
    python3 build_receiver.py

# Test voice filtering, including the installed local Silero model.
test-voice:
    VAD_SMOKE_TEST=1 nice -n 10 python3 -m unittest -v test_voice_gate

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
