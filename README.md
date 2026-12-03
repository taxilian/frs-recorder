# FRS recorder

Receive-only, simultaneous recording of up to four FRS channels on this Pi.
**Completed recordings are plain MP3 files in directories. A separate local
transcriber saves sibling `.txt` files. CTCSS information is saved in sibling
`.json` files. There is no database or network listener. An optional foreground
Discord relay can post transcript text to explicitly configured threads; recording
and transcription themselves do not upload audio or text. The Discord relay
uploads the recorded MP3 alongside its transcription.**

For completed recordings longer than two seconds, Discord posts the audio with
`<Transcription pending>` first, then edits that original message when recognition
finishes. Shorter clips wait for the transcript.

## Output directory

Monitor `/home/richard/frs-recorder/data/recordings/` recursively:

```text
recordings/
  FRS01/
    2026-11-25/
      14/
        143052.mp3
        143052.json
        143052.txt
        143217.mp3
      15/
        150012.mp3
  FRS02/
    2026-11-25/
      14/
        143105.mp3
```

Layout: **channel / date / hour / HHmmss[-tone-code].mp3**, using the **Pi's local timezone**
(currently `America/Denver`, Mountain Time), including daylight-saving changes.
The filename represents the recording's start time. Directories are created
automatically when audio is received. If a timestamp collides, the next file is
named `143052-dup02.mp3`, then `143052-dup03.mp3`; no existing audio is overwritten.
This also preserves both recordings when an hour repeats at the end of daylight
saving time. Previously saved files are not renamed. Restart the service after
changing the Pi's timezone.

When one detected CTCSS frequency matches a Motorola Talkabout subtone, its code
is appended: **131.8 Hz → code 20 → `143052-20.mp3`**. Its JSON and transcript
use the same stem (`143052-20.json`, `143052-20.txt`). A repeated timestamp/code
becomes `143052-20-dup02.mp3`. Uncertain, multiple, or unmapped tones leave the
plain timestamp; actual measurements remain in JSON. See the
[complete sourced Talkabout mapping](docs/talkabout-ctcss.md).

The receiver writes active recordings outside the output tree, under
`data/.frs-recorder/incoming/`. After a transmission ends, the service publishes
the completed MP3 into its final directory after local speech screening, normally
within a few seconds (long clips/backlogs can take longer).
Directory watchers see a complete file when it appears, not a growing recording.
On the normal same-filesystem setup, this is an atomic hard-link creation followed
by removal of the staging name; watchers should handle file **creation** events.

After a crash, completed staged files are picked up at startup. Unfinished
`.mp3.tmp` files are preserved in staging but are not published automatically.
Recordings exceeding ten minutes are split; each part uses its own start time
and hour directory. There is no automatic deletion of published recordings.
New temporary clips that fail the enabled speech gate are discarded before
publication; existing saved files are never screened or deleted automatically.

## Start everything

Live configuration is private and Git-ignored: `config.toml`,
`transcription.toml`, and `discord.toml`. On a fresh Pi checkout, use
`just init-config` to create neutral examples without overwriting existing
settings. Vocabulary stays in the private client configuration and is sent with
each remote transcription request; it is not built into the server.

For a persistent **`large-v3` transcription server on a faster VPN computer**,
see [remote transcription setup](docs/transcription-server.md). The Pi uploads
recordings, saves returned transcripts, and keeps the same Discord audio-first
workflow. Remote failures retain recordings for retry; no authentication is
added, so the endpoint must be reachable only over a trusted network/VPN.
An existing Pi can set `fallback_to_local = true`: attempt remote for every clip,
use local Whisper for just that clip on failure, then try remote on the next.
Server setup automatically provisions Python 3.12 and selects MLX/Metal on
Apple Silicon Macs, or faster-whisper with CUDA/CPU detection elsewhere.

From `/home/richard/frs-recorder`, run **`just start`** to start recording,
transcription, Discord delivery, and the slash-command bot in one terminal.
Logs are labeled `[record]`, `[transcribe]`, and `[discord]`. The Discord bot
handles slash commands and queued delivery together in one process.
**Ctrl+C stops the whole stack.** If any component exits unexpectedly—even with
status 0—the launcher restarts only that component after a fixed 5-second delay.
The others stay running, so a receiver exit cannot cancel Discord reconnection
or backlog delivery.

Combined, timestamped logs also go to `data/.frs-discord/stack.log` (private,
rotated, about 20 MiB maximum). Wi-Fi/DNS failures do not stop the bot: connection
retries continue, transcripts stay queued, and pending delivery resumes after
recovery. This does not diagnose or repair the underlying Wi-Fi problem.

Configure the private Discord token first; see [Discord setup](docs/discord.md).
`just start-check` checks local prerequisites without starting anything or
connecting to Discord. Stop individually running components before using the
combined launcher. It does not stop existing services automatically.
The individual `just record`, `just transcribe`, and `just discord` commands
remain available (`just discord-bot` is an alias, not a second worker).

## Settings and service

Settings: `/home/richard/frs-recorder/config.toml`.

Choose channels and any `ctcss_hz` tone requirements in your private configuration.
Discord also enforces those configured tone requirements against queued
transcripts and audio backfill; other/no-tone items are retained but not sent.

Change the `number` in each
`[[channels]]` table to select one to four distinct channels from **1–7 or 15–22**.
These are the U.S. FRS channels allowing up to 2 W ERP with compliant FRS radios.
All fit in one receiver capture. The SDR itself cannot transmit.

```bash
cd /home/richard/frs-recorder
python3 recorder.py check
sudo systemctl restart frs-recorder
sudo systemctl status frs-recorder
journalctl -u frs-recorder -f
```

The service starts at boot. Restarting briefly interrupts reception and closes
any active recording.

### Just commands

From `/home/richard/frs-recorder`, run `just` to list commands.
`just` 1.40.0 is installed at `~/.local/bin/just`. If this terminal predates
installation, add it to the current shell's PATH:

```bash
export PATH="$HOME/.local/bin:$PATH"
```

```bash
just check
just record
just transcribe
just discord
just test
```

`record`, `transcribe`, and `discord` run independently in the foreground with live logs;
use separate terminals and press Ctrl+C to stop each. If the recording service
is already running, `just record` refuses to start a second receiver. Run
`just stop-recorder-service` first (requires sudo). This does not disable the
service's boot-start setting. You can also leave recording as a service and run
only `just transcribe`.

Other commands: `just test-recorder`, `just test-transcriber`, `just test-model`,
`just test-voice`, and `just recorder-service-logs`.

- `recording.directory`: final MP3 directory, relative to `config.toml` or absolute.
  Working files are stored beside it in `.frs-recorder/`. If moving outside
  `data/`, update the unit's `ReadWritePaths` to allow both locations.
- `receiver.gain_db`: initially 25.4 dB; reduce if nearby radios overload reception.
- `receiver.correction_ppm`: tuner frequency correction.
- `receiver.binary`: locally patched receiver, initially `bin/rtl_airband`.
- `squelch_snr_db`: per-channel signal threshold above noise, currently 6 dB.
  Lower values admit weaker signals but may record noise.
- Alternatively set integer `squelch_dbfs = -35`, removing `squelch_snr_db` from
  that channel. Less-negative absolute thresholds require stronger signals.
- `hang_seconds = 0.5`: inactivity before ending a recording. Closely spaced
  transmissions can share a file.
- `minimum_file_seconds = 1.0`: required by the receiver's one-second timestamp
  resolution; very short, closely spaced transmissions may be combined.
- `maximum_file_seconds = 600.0`: split longer transmissions into parts.
- `drop_shorter_than_seconds = 0.0`: disabled; short transmissions are retained.
- `minimum_free_mb = 1024`: stop gracefully below this free-space threshold;
  systemd retries every 30 seconds. Nothing is deleted to make room.

CTCSS filtering is optional per channel (see below). DCS filtering/identification
is not implemented; CTCSS is not the same as a DCS "privacy code."
This version uses native receiver squelch buffering, without configurable pre-roll.
Check first-syllable capture and audio quality with your own radios.

Receiver diagnostics are in `data/.frs-recorder/receiver-stats.prom`, updated
every 15 seconds. Persistent buffer/output overruns indicate lost samples/audio.

## Save only clips containing speech

Local Silero voice-activity detection is enabled in `config.toml`:

```toml
[voice]
enabled = true
threshold = 0.5
min_speech_seconds = 0.15
min_speech_fraction = 0.01
```

A new staged clip must contain **at least 0.15 seconds of detected speech**, with
speech occupying **at least 1% of the clip**, before its MP3/JSON are exposed in
the output directory. The neural classifier's speech-probability threshold is
0.5. These settings apply to every selected channel, independently of CTCSS.
Transcription only sees accepted clips.

For stronger rejection, try `threshold = 0.8`, `min_speech_seconds = 0.6`, or
`min_speech_fraction = 0.15`. Higher settings also risk rejecting faint speech and
short words. If brief replies are missing, lower `min_speech_seconds` to `0.15`
or lower `threshold` carefully. Set `enabled = false` to bypass speech screening.
Run `just check`, then stop/restart `just record` to apply changes.

Squelch still controls when RF capture opens; increasing each channel's
`squelch_snr_db` from 10 to 15 can reduce false openings before speech screening,
but also loses weaker radios. Do not assume stronger squelch means voice detection.

The gate uses a temporary 16 kHz WAV and removes frequencies below 250 Hz for
classification only, reducing interference from subaudible CTCSS hum. Retained
MP3 audio and independently measured CTCSS metadata are unchanged. Accepted JSON
includes a `voice_activity` object with speech duration, fraction, detector version,
and acceptance thresholds.

Rejected clips are logged, for example:

```text
Rejected FRS01_...mp3: speech 0.00s / 2.10s (0.0%); CTCSS not_detected
```

Their newly staged audio/metadata are deleted; no final MP3/JSON is created.
Classifier errors do **not** publish or delete the clip: it remains staged and
is retried after 60 seconds. Missing model/executable fails startup rather than
silently saving everything. On Ctrl+C, an interrupted analysis is cancelled and
its completed staged recording is retained for the next run.

This is a speech classifier, not a guarantee. Radio distortion can hide real
speech, and unusual noise may still be misclassified. Existing saved recordings
remain untouched. Review a few accepted clips and watch rejection logs while
tuning with your actual radios.

Everything runs locally using the already installed whisper.cpp runtime:

- Executable: `/home/richard/whisper.cpp/build/bin/whisper-vad-speech-segments`.
- Model: `models/ggml-silero-v6.2.0.bin` (885,098 bytes).
- Verified model SHA-256:
  `2aa269b785eeb53a82983a20501ddf7c1d9c48e33ab63a41391ac6c9f7fb6987`.

The model/executable are already installed. To rebuild the executable:

```bash
nice -n 10 cmake --build /home/richard/whisper.cpp/build \
  --target whisper-vad-speech-segments -j2
```

For setup on a new machine, the upstream `models/download-vad-model.sh
silero-v6.2.0 /path/to/frs-recorder/models` downloads the model; normal reception
and screening never need network access.

Run `just test-voice` to test publication rules plus the real local model against
speech, silence, white/pink noise, and pure tones. Test fixtures are generated
outside the live output directory.

## CTCSS filtering and tone metadata

Detection/reporting is always enabled for new recordings, independently of the
optional required tone. In `config.toml`:

```toml
[[channels]]
number = 1
squelch_snr_db = 10.0
ctcss_hz = 100.0  # Record only signals passing the 100 Hz CTCSS squelch.

[[channels]]
number = 2
squelch_snr_db = 10.0
# No ctcss_hz: record traffic regardless of tone and report any detected tone.
```

Use a standard **frequency in Hz**, not a manufacturer's numbered privacy code.
Omitting `ctcss_hz` disables the tone gate, not the tone detector. Channels are
independent. Rejected transmissions do not create audio or metadata files. If
you want to retain/report all traffic, omit `ctcss_hz` and filter using metadata
later. Run `just check`, then stop/restart `just record` to apply changes.

Each completed MP3 has a matching JSON file, published **before** the MP3 appears
so audio-file watchers can immediately read it:

```text
FRS01/2026-11-25/14/143052-12.mp3
FRS01/2026-11-25/14/143052-12.json
FRS01/2026-11-25/14/143052-12.txt   # Written later by the transcription CLI.
```

The JSON includes channel, frequency, UTC and offset-qualified local timestamps,
a recording identifier, and a `ctcss` object such as:

```json
{
  "status": "detected",
  "tone_hz": 100.0,
  "talkabout_code": 12,
  "tones_hz": [100.0],
  "analyzed_seconds": 2.1,
  "windows": 3,
  "source": "pre_mp3_audio",
  "required_hz": null
}
```

The foreground recorder also logs the detected tone (for example,
`Saved .../143052-12.mp3 (CTCSS: 100 Hz / Talkabout 12)`) or the detection status.

`required_hz` describes configuration, not a measurement. `tone_hz` is independently
measured from uncompressed receiver audio **before MP3 encoding/high-pass filtering**.
The MP3 audio and format remain unchanged. Detection recognizes 51 tone
frequencies from 67.0 to 254.1 Hz.

Status meanings:

- `detected`: a standard tone was stable across two overlapping one-second windows.
- `multiple`: more than one stable tone was observed in the file; consult `tones_hz`.
- `not_detected`: sufficient audio was examined but no qualifying stable tone was found.
- `undetermined`: insufficient/ambiguous evidence. Shorter than roughly 1.5 seconds,
  weak signals, nonstandard tones, and interference can cause this. Never interpret
  a null `tone_hz` as proof that no tone was transmitted.

The detector is deliberately conservative, but human voice, interfering carriers,
and poor reception can still cause errors. This is not a calibrated radio analyzer.
Older staged recordings without detector metadata are marked `undetermined`; tone
information cannot be reliably reconstructed from already filtered MP3s.

### Patched receiver build

The upstream receiver supports CTCSS gating but does not export automatic tone
identification per recording. This project carries a small opt-in native extension:
`native/rtl-airband-ctcss.patch`, against upstream commit
`040caa693207e7fca0ef9fb2bc1048ea71bdc3f8`.

The receiver has already been built into `bin/rtl_airband`. Rebuild without sudo:

```bash
just build-receiver
```

The build helper fetches the pinned source into `data/build/RTLSDR-Airband`, applies
the checked-in patch, builds and runs native unit tests, then atomically installs
the binary. It refuses to reset an unexpected checkout or overwrite conflicting
source work. Initial setup needs GitHub access and the existing build dependencies
(cmake, compiler, librtlsdr, LAME, libconfig++, FFTW, libshout development packages).
Reception and tone detection do not need internet.

The CLI checks a capability marker at startup and refuses an old unpatched binary
rather than silently omitting metadata. Generated backend configuration always sets
`ctcss_metadata = true`; it cannot be disabled through the normal project settings.
The local extension would need upstream wiki documentation if submitted upstream;
its intended settings/schema and detection limits are described above.

## Verify

Transmit briefly with a compliant radio on channel 1, release PTT, then inspect:

```bash
find /home/richard/frs-recorder/data/recordings -type f -name '*.mp3'
```

Play the resulting MP3, checking the beginning and ending of speech. Repeat for
the other selected channels. Avoid transmitting right next to the SDR antenna.

## Local transcription

`transcriber.py` recursively checks the recorder's output directory every three
seconds and transcribes MP3s without sibling `.txt` files, including existing
recordings. It processes one recording at a time, oldest first, using local
**whisper.cpp / Whisper small.en** (English). Both new and existing recordings
remain on the Pi. After initial software/model setup, no internet is needed.

For `FRS01/2026-11-25/14/143052.mp3`, the result is:

```text
FRS01/2026-11-25/14/143052.txt
```

Transcripts contain plain UTF-8 text, not timestamps or JSON. They appear
atomically once complete. Existing `.txt` files, including user edits, are never
overwritten. An empty transcript means the model returned no speech. Delete a
`.txt` if you want its MP3 to be processed again. Failed files are logged and
retried after 60 seconds without blocking other recordings. Original MP3s are
never modified or deleted.

MP3 is retained because the receiver produces it directly and it saves disk
space. Transcription decodes a temporary mono 16 kHz PCM WAV, then deletes it.
Converting the retained MP3 to FLAC would not recover information already lost
in MP3 compression. A future lossless capture path could use WAV/FLAC if needed.

Settings: `/home/richard/frs-recorder/transcription.toml`. The recording directory
and free-space threshold are read from `config.toml`, so there is no second
directory setting to keep synchronized.

Run the transcription CLI in your terminal, with live logs:

```bash
cd /home/richard/frs-recorder
nice -n 10 python3 transcriber.py run
```

No sudo or transcription service is needed. Logs show the watched directory,
each file as processing starts, completed text files and processing times, and
any errors/retries. Press **Ctrl+C** to stop cleanly. Run the same command later
to resume; existing `.txt` files are skipped. Closing the terminal also ends the
foreground process unless you run it in a terminal multiplexer such as tmux.

Recording remains independent and continues if transcription is stopped, crashes,
or falls behind. The worker uses two threads; `nice -n 10` gives recording higher
CPU scheduling priority. The CLI does not impose the systemd-specific CPU/memory
limits or network sandbox previously proposed. The transcription code only calls
local ffmpeg and Whisper with the downloaded model; it makes no network requests.
Heavy simultaneous activity on four channels can build a transcription backlog;
recordings wait on disk until processed. The recording service is unchanged.

Short, noisy radio audio can produce transcription mistakes or hallucinated
words, especially around squelch noise. Treat text as a convenience and retain the
audio for verification. No-fallback decoding and non-speech-token suppression are
enabled, but these do not guarantee accuracy.

`prompt` in `transcription.toml` supplies short vocabulary/context hints to
Whisper's `--prompt` during decoding. The current hint contains the supplied staff,
team, and venue names plus example radio exchanges; keep your own list in the
Git-ignored `transcription.toml`. Check vocabulary against the selected model's
token budget; different model tokenizers can count the same vocabulary differently.
It is not a strict dictionary or
an after-the-fact replacement rule. Keep hints short; excessive prompting can
bias recognition. Restart the transcription worker after changing the prompt;
existing transcripts are never automatically rewritten.

Speech screening and transcription explicitly select MP3 decoding for MP3
inputs. Very short receiver clips can be valid audio even when FFmpeg's automatic
format detection rejects them. Actual decoding failures still retain the source
for retry rather than treating it as silence.

Local runtime:

- Source: `/home/richard/whisper.cpp`, release `v1.9.6`, commit
  `96ec4d9823e9d0211944172da35f9f29134af990`, unmodified.
- Executable: `/home/richard/whisper.cpp/build/bin/whisper-cli`, CPU-only,
  native ARM optimization, statically linked Whisper/ggml libraries.
- Model: `/home/richard/frs-recorder/models/ggml-small.en.bin`, 487,614,201 bytes.
- Model SHA-256 (verified after download):
  `c6138d6d58ecc8322097e0f987c32f1be8bb0a18532a3f88f734d1bbf9c41e5d`.

Manual validation and tests:

```bash
cd /home/richard/frs-recorder
python3 transcriber.py check
python3 -m unittest -v test_transcriber.TranscriberTests
WHISPER_SMOKE_TEST=1 nice -n 10 python3 -m unittest -v test_transcriber.RealWhisperTest
```

The real-model test uses the upstream JFK speech sample, temporarily encodes it
as MP3, runs the complete decode/transcription/text-file path, and checks the
recognized words. It keeps all test files outside the live recording directory.
On this Pi the approximately 11-second sample took about 8 seconds to process.

## Implementation and tests

### Discord destinations and reliable delivery

An optional third CLI, `just discord`, sends completed transcripts to a thread
chosen by FRS channel and optional Talkabout code. Run `just discord` and use
`/rftranscribe-link channel:15 code:20` inside the destination text channel/thread.
Only `@communications` members can change links. Keep the token only in a
private `.discord-token` file or the
`DISCORD_BOT_TOKEN` environment variable. Nothing is posted until these are set.

The relay uses a durable **file-based outbox**, per-part delivery receipts,
Discord nonces, and history reconciliation to handle retries/restarts without
normally duplicating or losing messages. Unconfigured routes stay queued.
See [Discord setup, permissions, and delivery guarantees](docs/discord.md).
Setup: `just discord-install`; role membership is checked by the bot, with no
per-command permission setup required. Commands: `just discord-check`, `just discord-check-online`,
`just discord-queue`, and `just discord-status`.

RTLSDR-Airband v7.0.1 handles NFM reception and MP3 encoding. The Python supervisor
only validates configuration, manages the receiver, checks disk space, and
publishes completed files. No audio conversion or database is involved.
The separate transcription worker decodes temporary WAVs for recognition; the
recording service itself does not change.

Reference checkout: `/home/richard/RTLSDR-Airband`, local branch
`dev/ctcss-metadata`, based on commit `040caa693207e7fca0ef9fb2bc1048ea71bdc3f8`.
Active project binary: `/home/richard/frs-recorder/bin/rtl_airband`; reproducible
source changes are retained in `native/rtl-airband-ctcss.patch`.
The original `/usr/local/bin/rtl_airband` remains installed but is no longer used
by the project's CLI.
Build flags: `-DNFM=TRUE -DSOAPYSDR=OFF -DPULSEAUDIO=OFF`.
USB device: Nooelec NESDR SMArt v5, serial `00000001`.

The service runs as `richard`, not root, with `plugdev` USB access. The systemd
sandbox permits AF_UNIX and AF_NETLINK for USB discovery, but no TCP/IP sockets.

```bash
cd /home/richard/frs-recorder
python3 -m unittest -v
```

Tests cover channel validation, hourly filenames, collisions, incomplete-file
isolation, retries, atomic publication, disk safety, and clean shutdown. Optional
NumPy tests replay generated IQ containing four simultaneous NFM channels and
verify eight MP3s, channel-specific tones, durations, and final directory layout.
They also test mixed channels spaced 12.5 kHz apart. Tests do not transmit RF.
