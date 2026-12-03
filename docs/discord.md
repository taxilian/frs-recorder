# Discord transcript relay

The foreground relay watches completed `.txt` files and posts their text to a
Discord text channel or thread selected by FRS channel and optional Talkabout code.
The same bot process (discord.py) serves `/rftranscribe-link` and delivers the
durable outbox. Blocking delivery work uses one background thread so it cannot
stall Gateway heartbeats. There is one bot token, no database or public web server.

**Transcript text, its channel/time/subtone header, and the recorded MP3 are sent
to Discord.** This component needs internet; recording, tone detection, speech
screening, and transcription remain local and independent.

## 1. Link channels from Discord

The recorder is configured for these four simultaneous channels:

| FRS channel | Frequency |
|---:|---:|
| 15 | 462.550 MHz |
| 17 | 462.600 MHz |
| 20 | 462.675 MHz |
| 22 | 462.725 MHz |

After setting up the token and starting the clients below, run this **inside the
destination text channel or thread**:

```text
/rftranscribe-link channel:15 code:20
```

Discord presents named options; this is the `/rftranscribe-link 15 20` interaction.
It links **FRS 15, Talkabout code 20 (131.8 Hz)** to the current channel/thread.
Omit `code` to link **all tones** on that FRS channel, including no detected tone.
Exact-code links take precedence over all-tone links; each transcript goes to one
destination, not both. Only analog codes **1–38** are supported, not DCS.

The current installation requires **code 20 (131.8 Hz)** on FRS 15, 17, 20, and 22.
These receiver tone requirements also act as a Discord safety filter: other,
missing, or unknown detected codes are not sent, even for an already-assigned
queued job or historical audio backfill. They remain on disk; status counts
undelivered excluded jobs as `tone_filtered`. A wildcard link cannot override the
receiver's configured tone requirement. Already posted messages are not deleted.

Use the command again elsewhere to replace that exact route. Several radio routes
can share one Discord channel/thread. Forum parent channels and voice channels
are not valid destinations. This links delivery only; it does not change which
frequencies the receiver monitors.

Links are atomically saved in `data/.frs-discord/links.json` and loaded live by
the relay, normally within its next poll/retry. No restart is required. Unmatched
transcripts remain queued, including historical channels. A server cannot replace
a route already owned by another server.
Unrouted jobs wait without repeated per-file retries or state rewrites. The log
shows one grouped notice at startup or when the waiting counts change; adding a
route resumes delivery automatically.

Optional legacy `[routes]` entries in `discord.toml` remain frequency-only
fallbacks. Leave them empty for **only** slash-command routing. Slash-command
exact/all-tone routes take precedence. Editing TOML still requires a relay restart.

A route can be corrected for a queued message before any POST has been attempted.
Once a send might have occurred, its
destination is pinned for reconciliation; changing the config does not repost or
redirect it. Already delivered recordings are never reposted just because a
route or transcript was edited.

### Restrict the command to @communications

The bot requires membership in the server's unique `communications` role
(case-insensitive name). Duplicate names fail closed. For stronger identity
pinning, set `communications_role_id = "ROLE_ID"` in `discord.toml` and restart the
command bot. **Administrators without that role are denied too.** Authorization
uses freshly fetched roles/member data, not only cached Gateway state. Replies
are private/ephemeral.

The command is available by default; no per-command permission setup is required.
The runtime role check still denies everyone without `@communications`, including
administrators. Others may see the command in the menu but cannot change links.
Optionally, a server administrator can hide it from other members under
**Server Settings → Integrations → your bot → rftranscribe-link** by allowing
`@communications` and disabling `@everyone`. Members need the usual **Use
Application Commands** permission in the destination channel.

Ensure the application is installed with both `bot` and `applications.commands`
OAuth2 scopes (reauthorize it if necessary). The command bot registers/upserts
only this command and preserves unrelated application commands. Global command
visibility can take time to propagate; refresh Discord if needed. No privileged
Gateway intents are required.

## 2. Give the bot access

On each destination channel (or thread's parent), grant the bot:

- **View Channel**
- **Read Message History**
- **Send Messages** for text channels, or **Send Messages in Threads** for threads
- **Attach Files** for MP3 uploads

Add the bot to any private thread. Keep destination threads unlocked. An unlocked
archived thread can normally be automatically unarchived when Discord accepts a
message; if Discord refuses it, unarchive it manually. This tool does not create,
unlock, or change permissions on threads.

History access is essential for reliable recovery. Discord can return an empty
message list when Read Message History is missing, so the relay verifies effective
role/member/channel-overwrite permissions rather than blindly treating an empty
history as proof that nothing was sent.

No Message Content privileged intent is needed: reconciliation only matches this
bot's own messages, which are accessible to it.

## 3. Store the token privately

Do **not** put the bot token in a chat, `discord.toml`, the justfile, or Git.
From the project directory:

```bash
cd /home/richard/frs-recorder
python3 -c 'import getpass,pathlib; p=pathlib.Path(".discord-token"); p.touch(mode=0o600); p.chmod(0o600); p.write_text(getpass.getpass("Discord bot token: ").strip()+"\n")'
```

The prompt does not echo the token or put it in shell command history.
`.discord-token` is ignored by Git, and the tool refuses token files accessible to
group/other users. You can alternatively supply `DISCORD_BOT_TOKEN` through your
environment; it takes precedence. State/receipts never contain the token.

## 4. Check and run

For normal use, run **`just start`** from the project directory. It starts the
recorder, transcriber, delivery worker, and command client with combined labeled
logs. Ctrl+C stops them all. Discord slash commands and delivery run together in
**one bot process**, alongside the recorder and transcriber. `just start-check` checks local
prerequisites without starting the stack.

The commands below remain available for running individual components:

```bash
just discord-install        # Already installed locally; repeat on a fresh Pi.
just discord-check          # Offline config/routing check; no token needed.
just discord-check-online   # Verify bot identity/thread permissions; no posts.
just discord                # Register commands, reconnect, and deliver queued text.
```

Run these alongside `just record` and `just transcribe`. Press Ctrl+C
to stop the relay; it can take up to the HTTP timeout (20 seconds) to finish an
in-flight request. Recording/transcription continue independently.

```bash
just discord-status         # Counts, safe to inspect while the relay is running.
just discord-queue          # Discover/snapshot transcripts offline; no posts.
```

Only one writer (`discord` or `discord-queue`) can use an outbox at a time.
For an alternate configuration file:

```bash
python3 discord_relay.py --config discord.local.toml run
```

`*.local.toml` files are ignored by Git.

## Catch-up and message format

At startup and every three seconds, completed MP3s and their sibling transcripts
are discovered. **This includes historical recordings**, not only files created
after startup. Recordings/transcripts are never deleted.

With `post_audio_immediately = true`, a recording **strictly longer than 2 seconds**
is uploaded with `<Transcription pending>` as soon as the completed, speech-screened
MP3 is published—without waiting for Whisper. When its `.txt` appears, the bot
edits **that same message**, retaining its audio attachment and compact header.
Clips of **2 seconds or less** wait for transcription and post normally. Duration
uses the decoded audio measurement in metadata, with an MP3 probe fallback.
This is whole-transmission upload, not streaming while someone is still talking.

Pending send/edit state survives network failures and restarts. Lost edit
acknowledgements are recovered by fetching the original message and comparing
its text. If the final transcript is long, the original message becomes part 1;
additional numbered parts follow without uploading the MP3 again. An empty
completed recognition clears an existing placeholder to `<No speech recognized>`;
otherwise empty recognitions do not create new posts. Deleted original messages
are reported, not replaced. `just discord-status` includes `transcription_pending`.

Each message has a compact header such as **FRS 17/20 · Nov 28 21:41:52**,
followed by the transcript. Without a detected Talkabout code it says **FRS 17**.
Long transcripts are split into numbered parts below Discord's message-size limit;
single-part messages do not show `1/1`. Unicode is accounted for,
and text is not truncated. Whisper's segment line breaks are joined with spaces,
not treated as paragraphs. A small 16-character recovery footer is used for
reconciliation (older `FRS-ID:` footers remain supported).
Mentions are disabled, so spoken/transcribed `@everyone`, roles, or usernames
cannot ping Discord users. Link embeds are suppressed.

The transcript is snapshotted when queued. Subsequent edits do not automatically
send a second version. A genuinely new recording identity at a reused filename
is treated as a new recording.

### MP3 attachments and historical backfill

`upload_audio = true` in `discord.toml` enables MP3s on new transcripts and
automatically adds them to previously delivered messages. Restart the bot after
changing this setting. For multipart transcripts, only the **first** message
gets the recording.

We retain the original Discord message ID in each outbox receipt. Historical
backfill **edits that original message**; it does not repost, reply, or rewrite its
text. Existing attachments are retained. Before retrying an uncertain edit, the
bot fetches the original message and checks for its uniquely named MP3. Private,
fsynced upload snapshots survive restarts; after a durable attachment receipt is
saved, that temporary copy is removed, never the original recording.

Backfill processes up to two old messages per poll, after new text, and honors
Discord rate limits. `just discord-status` includes an **audio_pending** count.
Missing local MP3s, deleted remote messages, missing upload permissions, and
oversized files stay visibly pending; they do not cause replacement messages.
Transient failures retry automatically. A failed upload does not discard text.

The default `audio_max_bytes = 10000000` is a conservative per-file upload cap.
It can be changed, but Discord/server limits may still reject larger files.
Set `upload_audio = false` to stop new uploads/backfill; this does not remove
attachments already on Discord. Upload snapshots contain the original radio
audio and are stored privately under `data/.frs-discord/audio/` while pending.

## Connection loss, restarts, and errors

- The bot owns its network reconnect schedule instead of using the library's
  potentially ten-minute-plus backoff. After a transport failure it closes the
  broken client and creates a fresh connection. Internal Gateway resume requests
  are still handled by the library. Disconnect/reconnect events are logged.
- Startup DNS/network failures and transient command-registration errors are
  retried with exponential backoff (1–30 seconds plus up to one second jitter).
  These are delays between attempts, not limits on DNS/HTTP request duration. The delivery
  worker continues discovering/snapshotting transcripts while Gateway login is
  offline; failed deliveries stay queued.
- Delivery honors Discord rate limits and retries network, server, missing-route,
  and permission failures. A lost send acknowledgement is reconciled against
  history before resending, including after a Pi restart.
- DNS errors, reset sockets, and truncated HTTP responses (including Python's
  `IncompleteRead`) are retryable. Offline delivery backs off up to 30 seconds
  while still discovering new transcripts; it does not wait through one failing
  HTTP request per queued job. Recovery is logged and the queue drains normally.
- Temporary storage errors (including disk full) are logged and retried. A failed
  receipt write never counts as durable success. Corrupt state is a fatal error,
  not an excuse to discard receipts and resend everything.
- Failed interaction replies do not undo an already saved radio link. Retry the
  same command if its acknowledgement was lost.
- Invalid credentials and fatal Gateway configuration errors are reported instead
  of retrying an unusable token forever.
- Ctrl+C/SIGTERM stops Gateway activity and waits for the delivery request/state
  write to finish (HTTP timeout: 20 seconds). Both legacy writer locks are held to
  prevent accidentally starting an old relay alongside the unified bot.
- `just start` independently restarts exited components (including a receiver
  that unexpectedly returns status 0), with a fixed 5-second delay between
  restart attempts, rather than cancelling the whole stack.
  Timestamped combined logs are retained in `data/.frs-discord/stack.log` with
  private permissions and bounded rotation. A lost terminal/SIGHUP is not treated
  as Ctrl+C.

After power loss/reboot, run `just start` again; saved links, receipts and queued
text are reused. This foreground setup does **not** auto-start at boot. Abrupt
power loss can still damage an SD card/filesystem: maintain backups of recordings
and `data/.frs-discord/`.

## Durability and duplicate prevention

State is **plain JSON files**, not SQLite:

```text
data/.frs-discord/
  links.json                   # Live radio channel/code → Discord links.
  account.json                 # Bot identity, not its token.
  jobs/<recording-hash>.json    # Frozen text, target, per-part state and receipts.
  audio/<recording-hash>.mp3   # Private pending-upload snapshot; removed after receipt.
  discovery-errors/            # Files that could not yet be queued.
  relay.lock
```

Each state update writes a private temporary file, fsyncs it, atomically replaces
the old state, then fsyncs the directory. Delivery proceeds as follows:

1. Save the transcript snapshot before sending.
2. Save a per-part `sending` marker and the thread's previous newest message ID.
3. POST using a deterministic nonce with Discord's `enforce_nonce = true`.
4. Save the returned Discord message ID as a durable delivery receipt.
5. After an uncertain response/crash, wait briefly and search the bot's thread
   history back to the saved pre-send anchor. Pagination is not limited to the
   newest 100 messages.
6. If found, record the acknowledgement without reposting. If a complete,
   permission-verified search finds nothing, retry the same nonce. If history
   cannot be checked, keep the part uncertain and retry later, not blindly resend.

Each part is tracked independently: a failure in part 3 never resends acknowledged
parts 1–2. HTTP rate limits are respected; network/server/permission failures
remain queued. Already queued text survives deletion of its original source file.
Unreadable source/metadata files remain on disk and appear as `discovery_errors`
in status. A damaged outbox stops the relay rather than silently rebuilding and
reposting. Switching to a different bot identity is refused.

**Back up and preserve `data/.frs-discord/` along with recordings.** Do not delete
receipts, run against a separate fresh state directory for the same recordings,
or move recording roots without moving the associated state. Losing that state
can cause historical transcripts to be reposted. These runtime files are ignored
by Git; committing source is not a backup of delivery receipts.

### Limits of the guarantee

Discord does not provide a permanent exactly-once idempotency key: nonce
deduplication covers only the [past few minutes](https://docs.discord.com/developers/resources/message.md#create-message).
Persistent receipts plus history reconciliation protect normal restarts, lost
acknowledgements, rate limits, and offline periods, but cannot provide a mathematical
exactly-once guarantee across every possible server inconsistency or manual
deletion/editing of receipts/remote messages. Sent messages deleted by a Discord
moderator are not automatically restored. Keep source files until queued and
preserve outbox state. Inspect status/errors rather than assuming a quiet log
means all destinations are configured.

## Tests

```bash
python3 -m unittest -v test_discord_relay
.venv-discord/bin/python -m unittest -v test_discord_commands test_discord_links
python3 -m unittest -v test_discord_audio
python3 -m unittest -v test_discord_pending
```

Tests use fake Discord responses only; they never post to a real server. They
cover route parsing, effective permissions, lost acknowledgements, crashes before
requests and before receipt writes, multipart recovery, offline catch-up,
unconfigured routes, rate limits, Unicode limits, token privacy, and history
pagination. Live posting still needs your local bot token and actual thread links.
