# Transcription on a faster computer over a VPN

The Raspberry Pi still receives/saves audio, screens for speech, and runs the
Discord bot. A **single persistent faster-whisper server** on another computer
loads a larger model once. The Pi uploads each completed MP3 and vocabulary
prompt, receives text, and atomically saves the normal sibling `.txt`. Discord
then updates the original audio/pending message. No Discord credentials are
needed on the server.

The server defaults to **Whisper `large-v3`**, not `small.en`. There is no
subscription or per-minute service charge; inference uses your hardware.

## 1. Copy the source to the fast computer

Clone your Git repository, or transfer a source archive. You do **not** need the
Pi's `data/`, `models/`, receiver binaries, or `.discord-token`. The server only
requires Python 3.10+, `transcription_server.py`, `transcription_protocol.py`,
and `requirements-server.txt`. No live configuration or staff roster is in the
source repository; the Pi sends its private language/prompt with each request.
Python 3.11/3.12 is a conservative choice for
machine-learning package compatibility.

This is intentionally **not authenticated**. Bind to the computer's VPN IP and
allow the port only on the trusted VPN. Do not publish/forward it to the internet.
Plain HTTP is appropriate inside the encrypted VPN; a TLS reverse proxy can be
used if desired. No public service or cloud speech API receives the audio.

## 2. Install and start the server

### Linux / NVIDIA GPU

```bash
python3 -m venv .venv-server
.venv-server/bin/python -m pip install -r requirements-server.txt
.venv-server/bin/python transcription_server.py \
  --host YOUR_SERVER_VPN_IP --port 8765 \
  --model large-v3 --device cuda --compute-type float16
```

The NVIDIA driver and the CUDA/cuDNN runtime libraries required by CTranslate2
must be installed. Current faster-whisper releases generally need CUDA 12 and
cuDNN 9; follow the [faster-whisper installation instructions](https://github.com/SYSTRAN/faster-whisper#gpu)
for your actual installed version. An NVIDIA GPU with roughly 8 GB or more VRAM
is a reasonable starting point; actual memory/throughput depends on hardware
and settings. This project does not require a particular GPU.

If `just` is installed:

```bash
just transcription-server-install
just transcription-server YOUR_SERVER_VPN_IP
```

That recipe uses automatic device/compute selection. The explicit NVIDIA command
above makes the desired GPU settings clear.

### CPU, including macOS

```bash
.venv-server/bin/python transcription_server.py \
  --host YOUR_SERVER_VPN_IP --model large-v3 \
  --device cpu --compute-type int8 --cpu-threads 8
```

Adjust the thread count for that computer. Large-model CPU inference may still
be slow: measure against your radio traffic. This backend does not use Apple's
Metal GPU. If `large-v3` cannot keep up, `--model large-v3-turbo` is an alternative.

### Windows

```powershell
py -3 -m venv .venv-server
.\.venv-server\Scripts\python.exe -m pip install -r requirements-server.txt
.\.venv-server\Scripts\python.exe transcription_server.py --host YOUR_SERVER_VPN_IP --model large-v3 --device cuda --compute-type float16
```

Use CPU/int8 flags instead when there is no supported NVIDIA GPU.

### Startup and storage

First startup downloads the requested model from Hugging Face, so allow time,
disk space, and internet access for that step. The server logs **Ready** only
after the model has loaded. Subsequent inference does not need internet.

```bash
curl http://YOUR_SERVER_VPN_IP:8765/health
```

Model weights and result receipts go under `data/transcription-server/`, ignored
by Git. Use `--data-directory /some/persistent/path` to move them. The server logs
in the foreground; Ctrl+C stops it after active requests complete. Run it under
your preferred terminal/process supervisor if you want unattended restart or boot
startup. No system service is installed automatically.

## 3. Point the Pi at the server

In `/home/richard/frs-recorder/transcription.toml`:

```toml
backend = "remote"
server_url = "http://YOUR_SERVER_VPN_IP:8765"
remote_timeout_seconds = 120
```

Leave `language`, `prompt`, and the other existing settings in place. The remote
mode does not require a local Whisper binary/model; the existing `binary`/`model`
paths are ignored until you choose `backend = "local"` again.

Before starting/restarting the transcription worker:

```bash
just transcription-server-check
# Or: python3 transcriber.py check --online
```

This verifies server readiness, model, and **the actual vocabulary token budget
for the server's tokenizer**, without uploading any audio. A count measured
on English-only `small.en` does not necessarily apply to multilingual `large-v3`.
An oversized prompt is explicitly rejected, not silently
truncated; shorten the prompt if the online check reports it exceeds the limit.

Restart the transcription worker (or `just start`) to apply the backend change.
**Nothing switches to remote until you configure the VPN URL and backend.** The
checked-in Pi configuration remains local so an unconfigured server cannot stop
your current transcription.

The existing backlog is processed oldest first. Existing `.txt` files are not
overwritten or retranscribed, and Discord messages are not reposted merely
because the model/backend changed.

## Disconnections, retries, and durability

- Missing sibling `.txt` files are the Pi's persistent queue. MP3s remain local.
- DNS failure, VPN loss, timeouts, server errors, and a busy GPU retain the
  recording and retry. A server-wide cooldown avoids hammering every queued
  file during one outage; retry delays honor `Retry-After`.
- There is deliberately one inference slot, avoiding accidental GPU OOM from
  simultaneous uploads. A busy server returns HTTP 503 with `Retry-After: 2`.
- The request ID is a SHA-256 identity of the audio checksum, language, prompt,
  and protocol version. Server result-cache keys also include model/decode
  settings. Different prompts/models do not reuse an unrelated result.
- The server writes and fsyncs its result **before** replying. A lost response
  or Pi restart can retry the identical request and retrieve that result without
  another inference. A server restart reuses its filesystem cache.
- Client cancellation stops its HTTP transport subprocess promptly; an already
  uploaded server inference may finish and cache its result for the next retry.
- The Pi validates response identity/audio checksum, checks the MP3 has not
  changed, then uses the existing non-overwriting atomic `.txt` publication.
- Audio is not retained on the server after a request; cached results contain
  transcript text and metadata. Keep result caches private/backed up as needed.
- Cached results are private files, not a database. Damaged cache entries are
  reported rather than trusted. Restore/remove the specific damaged result if
  required; the Pi still has its original recording.
- If replacing weights at the same local model path or upgrading inference code,
  use a new server data directory or explicitly clear the corresponding result
  cache if you want new inference. Existing Pi `.txt` files remain unchanged.
- Requests are limited to 25 MiB of MP3 audio. Audio is base64-encoded in a bounded
  JSON body (roughly 33% wire overhead); normal radio clips are much smaller.
- The server explicitly decodes MP3 through PyAV, including tiny tagless receiver
  clips. It uses the provided initial prompt, English by default, beam search 5,
  and no cross-recording conversational context.

This makes transport restart-safe; it does not solve underlying Wi-Fi faults or
guarantee a particular model's accuracy. The Discord retry/attachment/edit queue
continues to operate independently.

## Tests

```bash
python3 -m unittest -v test_transcription_server test_transcriber.TranscriberTests
```

Tests run a real local HTTP server and real Pi transport subprocesses with a fake
inference engine. They cover offline recovery, cancelled requests, busy handling,
checksums, caching across server restarts, changed model/prompt identities, and
lost responses. They do not download or benchmark `large-v3` on the Pi; validate
the real model/GPU on the fast computer.
