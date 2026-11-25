# FRS recorder

Receive-only, simultaneous recording of up to four FRS channels on this Pi.
**Completed recordings are plain MP3 files in directories. A separate local
transcriber saves sibling `.txt` files. There is no database, network listener,
or cloud upload.**

## Output directory

Monitor `/home/richard/frs-recorder/data/recordings/` recursively:

```text
recordings/
  FRS01/
    2026-11-25/
      14/
        143052.mp3
        143052.txt
        143217.mp3
      15/
        150012.mp3
  FRS02/
    2026-11-25/
      14/
        143105.mp3
```

Layout: **channel / date / hour / HHmmss.mp3**, using the **Pi's local timezone**
(currently `America/Denver`, Mountain Time), including daylight-saving changes.
The filename represents the recording's start time. Directories are created
automatically when audio is received. If a timestamp collides, the next file is
named `143052-02.mp3`, then `143052-03.mp3`; no existing audio is overwritten.
This also preserves both recordings when an hour repeats at the end of daylight
saving time. Previously saved files are not renamed. Restart the service after
changing the Pi's timezone.

The receiver writes active recordings outside the output tree, under
`data/.frs-recorder/incoming/`. After a transmission ends, the service publishes
the completed MP3 into its final directory, normally within two seconds.
Directory watchers see a complete file when it appears, not a growing recording.
On the normal same-filesystem setup, this is an atomic hard-link creation followed
by removal of the staging name; watchers should handle file **creation** events.

After a crash, completed staged files are picked up at startup. Unfinished
`.mp3.tmp` files are preserved in staging but are not published automatically.
Recordings exceeding ten minutes are split; each part uses its own start time
and hour directory. There is no automatic deletion of recordings.

## Settings and service

Settings: `/home/richard/frs-recorder/config.toml`.

Initially monitors **FRS 1, 2, 3, and 4**. Change the `number` in each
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
just test
```

`record` and `transcribe` run independently in the foreground with live logs;
use separate terminals and press Ctrl+C to stop each. If the recording service
is already running, `just record` refuses to start a second receiver. Run
`just stop-recorder-service` first (requires sudo). This does not disable the
service's boot-start setting. You can also leave recording as a service and run
only `just transcribe`.

Other commands: `just test-recorder`, `just test-transcriber`, `just test-model`,
and `just recorder-service-logs`.

- `recording.directory`: final MP3 directory, relative to `config.toml` or absolute.
  Working files are stored beside it in `.frs-recorder/`. If moving outside
  `data/`, update the unit's `ReadWritePaths` to allow both locations.
- `receiver.gain_db`: initially 25.4 dB; reduce if nearby radios overload reception.
- `receiver.correction_ppm`: tuner frequency correction.
- `squelch_snr_db`: per-channel signal threshold above noise, initially 10 dB.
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

No CTCSS/DCS filtering is applied, so traffic is not restricted by "privacy codes."
This version uses native receiver squelch buffering, without configurable pre-roll.
Check first-syllable capture and audio quality with your own radios.

Receiver diagnostics are in `data/.frs-recorder/receiver-stats.prom`, updated
every 15 seconds. Persistent buffer/output overruns indicate lost samples/audio.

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
**whisper.cpp / Whisper base.en** (English). Both new and existing recordings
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

Local runtime:

- Source: `/home/richard/whisper.cpp`, release `v1.9.6`, commit
  `96ec4d9823e9d0211944172da35f9f29134af990`, unmodified.
- Executable: `/home/richard/whisper.cpp/build/bin/whisper-cli`, CPU-only,
  native ARM optimization, statically linked Whisper/ggml libraries.
- Model: `/home/richard/frs-recorder/models/ggml-base.en.bin`, 147,964,211 bytes.
- Model SHA-256 (verified after download):
  `a03779c86df3323075f5e796cb2ce5029f00ec8869eee3fdfb897afe36c6d002`.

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

RTLSDR-Airband v7.0.1 handles NFM reception and MP3 encoding. The Python supervisor
only validates configuration, manages the receiver, checks disk space, and
publishes completed files. No audio conversion or database is involved.
The separate transcription worker decodes temporary WAVs for recognition; the
recording service itself does not change.

Upstream checkout: `/home/richard/RTLSDR-Airband`, unmodified commit
`040caa693207e7fca0ef9fb2bc1048ea71bdc3f8`.
Installed binary: `/usr/local/bin/rtl_airband`.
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
