# Transcription on a faster computer over a VPN

The Raspberry Pi still receives/saves audio, screens for speech, and runs the
Discord bot. A **single persistent Whisper server** on another computer
loads a larger model once. The Pi uploads each completed MP3 and vocabulary
prompt, receives text, and atomically saves the normal sibling `.txt`. Discord
then updates the original audio/pending message. No Discord credentials are
needed on the server.

The server defaults to **Whisper `large-v3`**, not `small.en`. There is no
subscription or per-minute service charge; inference uses your hardware.

## 1. Copy the source to the fast computer

Clone your Git repository, or transfer a source archive. You do **not** need the
Pi's `data/`, `models/`, receiver binaries, or `.discord-token`. The server only
requires the source files and a Python capable of running `setup_server.py`
(Python 3.10+ is recommended). No live configuration or staff roster is in the
source repository; the Pi sends its private language/prompt with each request.

This is intentionally **not authenticated**. Bind to the computer's VPN IP and
allow the port only on the trusted VPN. Do not publish/forward it to the internet.
Plain HTTP is appropriate inside the encrypted VPN; a TLS reverse proxy can be
used if desired. No public service or cloud speech API receives the audio.

## 2. Install and start the server

### Automatic setup: macOS, Linux, Windows

```bash
python3 setup_server.py
.venv-server/bin/python transcription_server.py --host YOUR_SERVER_VPN_IP
```

Or, with `just`:

```bash
just transcription-server-install
just transcription-server YOUR_SERVER_VPN_IP
```

The setup script does **not** trust the `python3` version for ML dependencies:

- It uses `uv` (bootstrapped privately if needed) to obtain a **native Python 3.12**.
  No Homebrew/system Python replacement or root access is required.
- It creates `.venv-server` with that Python, including pip, and installs only
  the appropriate backend's dependencies.
- A failed/incompatible environment, such as Python 3.15, is renamed to
  `.venv-server.backup-TIMESTAMP`, **not deleted**. Compatible 3.12 environments
  are reused. Bootstrap and backup environments are Git-ignored.
- On **Apple Silicon macOS**, it installs **MLX Whisper**, not faster-whisper/
  ONNX Runtime. The server uses Apple's **Metal GPU** and the MLX conversion of
  `large-v3` automatically.
- On other systems, it installs **faster-whisper**. At server startup it chooses
  NVIDIA CUDA/float16 if CUDA is available, otherwise CPU/int8. If automatic CUDA
  model initialization fails, it warns and falls back to CPU/int8; an explicitly
  requested `--device cuda` fails instead of silently overriding your choice.
- Initial setup needs internet for uv, Python, and dependencies. Model download
  happens once at server startup. Failed setup can be rerun.

`venv` by itself cannot select/download an interpreter it does not have; `uv`
handles that step. Python 3.15 remains installed and unchanged on your machine.
Use a native ARM terminal/Python on Apple Silicon, not Rosetta; setup reports
that mismatch rather than silently choosing an Intel CPU backend.

The server logs its selected backend/device/model, also exposed in `/health`.
MLX imports, model loading, prompt checks, and inference run on one dedicated,
persistent owner thread. HTTP request threads never execute Metal operations;
this avoids MLX's thread-affine stream errors when handling multiple requests.
Apple MLX/Metal needs a macOS version supported by the installed MLX package;
large-v3 requires several GB of unified memory. `--model large-v3-turbo` is a
smaller/faster option and is mapped to the correct MLX repository automatically.

### Explicit overrides

NVIDIA:

```bash
.venv-server/bin/python transcription_server.py \
  --host YOUR_SERVER_VPN_IP --backend faster-whisper \
  --model large-v3 --device cuda --compute-type float16
```

The NVIDIA driver and CUDA/cuDNN runtime libraries required by CTranslate2 still
need to be installed; setup does not change GPU drivers. Current faster-whisper
releases generally need CUDA 12 and cuDNN 9; see the
[faster-whisper GPU instructions](https://github.com/SYSTRAN/faster-whisper#gpu).

CPU:

```bash
.venv-server/bin/python transcription_server.py \
  --host YOUR_SERVER_VPN_IP --backend faster-whisper --model large-v3 \
  --device cpu --compute-type int8 --cpu-threads 8
```

Adjust the thread count for that computer. Large-model CPU inference may still
be slow. To deliberately install the non-default backend on a Mac, run
`python3 setup_server.py --backend faster-whisper` first; normally leave backend
selection automatic. MLX does not implement beam search, so it uses greedy
temperature-0 decoding; faster-whisper uses the configured beam size (default 5).

### Windows

```powershell
py -3 setup_server.py
.\.venv-server\Scripts\python.exe transcription_server.py --host YOUR_SERVER_VPN_IP
```

The same automatic CUDA/CPU detection applies.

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
remote_connect_timeout_seconds = 5
fallback_to_local = true
```

Leave `language`, `prompt`, and the other existing settings in place. With
`fallback_to_local = true`, the existing `binary`/`model` paths must refer to a
working local Whisper installation; setup checks this before starting. The Pi
tries remote for **every recording**, but immediately uses local Whisper for
that recording if remote fails, times out, is busy, or returns an invalid result.
The next recording always tries remote again: there is no remote cooldown or
sticky local mode when fallback is enabled.

The connection timeout is separate from the longer inference/response timeout,
so an unreachable TCP endpoint does not get the full model-processing allowance.
DNS resolution follows the OS resolver; the cancellable transport subprocess
also imposes an overall deadline.

For a remote-only client without local models, leave `fallback_to_local = false`
(the neutral example's default). In that mode the local binary/model paths are
ignored and failed uploads remain queued with a remote retry cooldown.
If both remote and local recognition fail, the original stays queued. A deliberate
Ctrl+C/cancellation never starts a local fallback. A successful local fallback is
final for that clip; a later remote result does not overwrite it or repost Discord.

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
- DNS failure, VPN loss, timeouts, server errors, and a busy GPU never discard
  recordings. With local fallback enabled, try local for that clip and remote
  again on the next clip. Remote-only mode uses a cooldown and honors
  `Retry-After` before retrying.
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
- Both backends explicitly decode MP3 through PyAV, including tiny tagless
  receiver clips. They use the request's initial prompt and language (English by
  default), and no cross-recording conversational context. MLX uses greedy
  temperature-0 decoding; faster-whisper uses beam search 5 by default.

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
