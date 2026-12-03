import hashlib
import base64
import fcntl
from contextlib import redirect_stdout
import io
import json
import os
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
import urllib.error

from discord_api import DiscordClient, DiscordError, RateLimited, permissions_for, receipt_marker, thread_id
import discord_relay


class FakeDiscord:
    def __init__(self):
        self.bot_id = "999"
        self.messages = []
        self.attempts = 0
        self.lose_ack_at = None
        self.offline = False
        self.denied = False
        self.rate_limit = False

    def identity(self):
        return self.bot_id

    def ensure_thread(self, destination, refresh=False):
        if self.offline:
            raise DiscordError("offline")
        if self.denied:
            raise DiscordError("Read Message History missing", 403)

    def latest_message_id(self, destination):
        return max((m["id"] for m in self.messages if m["channel_id"] == destination),
                   key=int, default=None)

    def send(self, destination, part):
        self.attempts += 1
        if self.rate_limit:
            self.rate_limit = False
            raise RateLimited(0.1)
        existing = next((m for m in self.messages if m["nonce"] == part["nonce"]), None)
        if existing:
            return existing
        message = {"id": str(1000 + len(self.messages)), "channel_id": destination,
                   "content": part["content"], "nonce": part["nonce"],
                   "author": {"id": self.bot_id}}
        self.messages.append(message)
        if self.attempts == self.lose_ack_at:
            raise DiscordError("response lost after Discord accepted the message")
        return message

    def find_sent(self, destination, nonce, anchor, stop):
        self.ensure_thread(destination, refresh=True)
        return next((m for m in self.messages if m["nonce"] == nonce), None)


class RelayTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(
            dir="/tmp/opencode" if Path("/tmp/opencode").is_dir() else None
        )
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.config = {
            "directory": self.root / "recordings",
            "state_directory": self.root / "state",
            "routes": {15: "555", 17: "777", 20: "888", 22: "999"},
            "uncertain_wait_seconds": 5, "retry_seconds": 1, "poll_seconds": 1,
            "upload_audio": False,
            "post_audio_immediately": False,
        }
        self.config["directory"].mkdir()
        self.client = FakeDiscord()
        self.stop = threading.Event()

    def transcript(self, channel=15, name="115017-20", text="Radio check."):
        path = self.config["directory"] / f"FRS{channel:02d}/2026-11-28/11/{name}.txt"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
        path.with_suffix(".mp3").write_bytes(b"audio")
        path.with_suffix(".json").write_text(json.dumps({
            "recording_id": hashlib.sha256(str(path).encode()).hexdigest(),
            "local_part_started_at": "2026-11-28T11:50:17-07:00",
            "ctcss": {"talkabout_code": 20},
        }))
        return path

    def make_due(self, relay):
        for job in relay.load_jobs():
            job["next_attempt"] = 0
            for part in job["parts"]:
                if part["attempt_started"] is not None:
                    part["attempt_started"] = time.time() - 60
            relay.save(job)

    def test_routes_and_no_duplicate_after_restart(self):
        self.transcript(15)
        self.transcript(17)
        relay = discord_relay.Relay(self.config, self.client)
        relay.scan(self.stop)
        self.assertEqual({m["channel_id"] for m in self.client.messages}, {"555", "777"})
        self.assertTrue(all(job["completed"] for job in relay.load_jobs()))
        restarted = discord_relay.Relay(self.config, self.client)
        restarted.scan(self.stop)
        self.assertEqual(len(self.client.messages), 2)
        self.assertIn("FRS 15/20 · Nov 28 11:50:17", self.client.messages[0]["content"])
        self.assertNotIn("1/1", self.client.messages[0]["content"])
        self.assertNotIn("MHz", self.client.messages[0]["content"])

    def test_compact_header_handles_old_queue_and_no_tone(self):
        self.assertEqual(discord_relay.compact_header(
            "FRS 17 · 462.600000 MHz · 2026-11-28T21:41:52-07:00 · Talkabout 20"),
            "FRS 17/20 · Nov 28 21:41:52")
        self.assertEqual(discord_relay.compact_header(
            "FRS 17 · 462.600000 MHz · 2026-01-02 03:04:05"),
            "FRS 17 · Jan 2 03:04:05")

    def test_segment_newlines_in_old_queued_text_are_not_sent(self):
        self.transcript(text="less noise\neach time.\r\n\n  This is channel 15.")
        relay = discord_relay.Relay(self.config, self.client)
        relay.scan(self.stop)
        content = self.client.messages[0]["content"]
        self.assertEqual(content.splitlines()[1],
                         "less noise each time. This is channel 15.")
        self.assertEqual(len(content.splitlines()), 3)  # Header, text, receipt marker.

    def test_unknown_destination_stays_queued_and_can_be_configured_later(self):
        self.transcript(1)
        relay = discord_relay.Relay(self.config, self.client)
        relay.scan(self.stop)
        self.assertEqual(relay.status(), {"unrouted": 1})
        self.assertEqual(self.client.messages, [])
        self.config["routes"][1] = "1234"
        self.make_due(relay)
        relay.scan(self.stop)
        self.assertEqual(self.client.messages[0]["channel_id"], "1234")

    def test_unrouted_jobs_wait_quietly_and_resume_when_route_is_added(self):
        self.transcript(1)
        self.transcript(2)
        relay = discord_relay.Relay(self.config, self.client)
        with self.assertLogs("frs-discord", level="WARNING") as logs:
            relay.scan(self.stop)
        self.assertEqual(len(logs.output), 1)
        self.assertIn("FRS 1: 1, FRS 2: 1", logs.output[0])
        paths = {path: path.read_bytes() for path in relay.jobs.glob("*.json")}
        with self.assertNoLogs("frs-discord", level="WARNING"):
            relay.scan(self.stop)
        self.assertEqual(paths, {path: path.read_bytes() for path in paths})
        self.assertEqual(relay.status(), {"unrouted": 2})
        self.assertEqual(self.client.messages, [])
        self.config["routes"][1] = "1234"
        with self.assertLogs("frs-discord", level="WARNING"):
            relay.scan(self.stop)
        self.assertEqual(len(self.client.messages), 1)
        self.assertEqual(self.client.messages[0]["channel_id"], "1234")
        self.assertEqual(relay.status(), {"delivered": 1, "unrouted": 1})

    def test_offline_queue_survives_restart_and_source_deletion(self):
        source = self.transcript()
        self.client.offline = True
        relay = discord_relay.Relay(self.config, self.client)
        relay.scan(self.stop)
        self.assertEqual(len(relay.load_jobs()), 1)
        source.unlink()
        self.client.offline = False
        restarted = discord_relay.Relay(self.config, self.client)
        self.make_due(restarted)
        restarted.scan(self.stop)
        self.assertEqual(len(self.client.messages), 1)
        self.assertTrue(restarted.load_jobs()[0]["completed"])

    def test_lost_ack_is_reconciled_instead_of_reposted(self):
        self.transcript()
        self.client.lose_ack_at = 1
        relay = discord_relay.Relay(self.config, self.client)
        relay.scan(self.stop)
        self.assertEqual(len(self.client.messages), 1)
        self.assertEqual(relay.status(), {"uncertain": 1})
        restarted = discord_relay.Relay(self.config, self.client)
        self.make_due(restarted)
        restarted.scan(self.stop)
        self.assertEqual(self.client.attempts, 1)
        self.assertEqual(len(self.client.messages), 1)
        self.assertTrue(restarted.load_jobs()[0]["completed"])

    def test_server_nonce_also_protects_a_retried_uncertain_request(self):
        self.transcript()
        self.client.lose_ack_at = 1
        relay = discord_relay.Relay(self.config, self.client)
        relay.scan(self.stop)
        self.make_due(relay)
        with patch.object(self.client, "find_sent", return_value=None):
            relay.scan(self.stop)
        self.assertEqual(self.client.attempts, 2)
        self.assertEqual(len(self.client.messages), 1)
        self.assertTrue(relay.load_jobs()[0]["completed"])

    def test_crash_after_sending_marker_before_request_does_not_drop_message(self):
        self.transcript()
        relay = discord_relay.Relay(self.config, self.client)
        relay.discover(self.stop)
        original = relay.save

        def crash(job):
            original(job)
            if job["parts"] and job["parts"][0]["status"] == "sending":
                raise RuntimeError("simulated process crash")

        with patch.object(relay, "save", side_effect=crash):
            with self.assertRaises(RuntimeError):
                relay.scan(self.stop)
        self.assertEqual(self.client.messages, [])
        restarted = discord_relay.Relay(self.config, self.client)
        self.make_due(restarted)
        restarted.scan(self.stop)
        self.assertEqual(len(self.client.messages), 1)

    def test_crash_after_http_ack_before_receipt_write_recovers(self):
        self.transcript()
        relay = discord_relay.Relay(self.config, self.client)
        original = relay.save

        def crash(job):
            if job["parts"] and job["parts"][0]["status"] == "sent":
                raise RuntimeError("receipt write interrupted")
            original(job)

        with patch.object(relay, "save", side_effect=crash):
            with self.assertRaises(RuntimeError):
                relay.scan(self.stop)
        self.assertEqual(len(self.client.messages), 1)
        restarted = discord_relay.Relay(self.config, self.client)
        self.make_due(restarted)
        restarted.scan(self.stop)
        self.assertEqual(len(self.client.messages), 1)
        self.assertTrue(restarted.load_jobs()[0]["completed"])

    def test_long_unicode_transcript_partial_failure_resumes_per_part(self):
        text = "Test 😀 " * 1000
        self.transcript(text=text)
        self.client.lose_ack_at = 2
        relay = discord_relay.Relay(self.config, self.client)
        relay.scan(self.stop)
        self.assertEqual(len(self.client.messages), 2)
        restarted = discord_relay.Relay(self.config, self.client)
        self.make_due(restarted)
        restarted.scan(self.stop)
        job = restarted.load_jobs()[0]
        self.assertTrue(job["completed"])
        self.assertEqual(len(self.client.messages), len(job["parts"]))
        self.assertEqual(len({m["nonce"] for m in self.client.messages}), len(job["parts"]))
        self.assertEqual("".join(discord_relay.text_chunks(text)), text)
        for message in self.client.messages:
            self.assertLessEqual(len(message["content"].encode("utf-16-le")) // 2, 2000)
            self.assertLessEqual(len(message["nonce"]), 25)

    def test_no_history_permission_does_not_allow_blind_resend(self):
        self.transcript()
        self.client.lose_ack_at = 1
        relay = discord_relay.Relay(self.config, self.client)
        relay.scan(self.stop)
        self.client.denied = True
        self.make_due(relay)
        relay.scan(self.stop)
        self.assertEqual(len(self.client.messages), 1)
        self.assertEqual(relay.status(), {"uncertain": 1})

    def test_rate_limit_keeps_part_for_later(self):
        self.transcript()
        self.client.rate_limit = True
        relay = discord_relay.Relay(self.config, self.client)
        relay.scan(self.stop)
        self.assertEqual(self.client.messages, [])
        self.assertEqual(relay.load_jobs()[0]["parts"][0]["status"], "pending")
        self.make_due(relay)
        relay.scan(self.stop)
        self.assertEqual(len(self.client.messages), 1)

    def test_route_change_and_transcript_edit_do_not_repost(self):
        source = self.transcript()
        relay = discord_relay.Relay(self.config, self.client)
        relay.scan(self.stop)
        self.config["routes"][15] = "777"
        source.write_text("edited transcript")
        discord_relay.Relay(self.config, self.client).scan(self.stop)
        self.assertEqual(len(self.client.messages), 1)
        self.assertEqual(self.client.messages[0]["channel_id"], "555")

    def test_new_recording_identity_at_reused_path_is_not_missed(self):
        source = self.transcript()
        relay = discord_relay.Relay(self.config, self.client)
        relay.scan(self.stop)
        source.write_text("different recording")
        source.with_suffix(".json").write_text(json.dumps({
            "recording_id": hashlib.sha256(b"new recording identity").hexdigest()
        }))
        relay.scan(self.stop)
        self.assertEqual(len(self.client.messages), 2)

    def test_route_correction_before_first_attempt_uses_new_thread(self):
        self.transcript()
        self.client.denied = True
        relay = discord_relay.Relay(self.config, self.client)
        relay.scan(self.stop)
        self.config["routes"][15] = "777"
        self.client.denied = False
        self.make_due(relay)
        relay.scan(self.stop)
        self.assertEqual(self.client.messages[0]["channel_id"], "777")

    def test_route_change_does_not_redirect_uncertain_send(self):
        self.transcript()
        self.client.lose_ack_at = 1
        relay = discord_relay.Relay(self.config, self.client)
        relay.scan(self.stop)
        self.config["routes"][15] = "777"
        self.make_due(relay)
        relay.scan(self.stop)
        self.assertEqual(len(self.client.messages), 1)
        self.assertEqual(relay.load_jobs()[0]["destination"], "555")

    def test_bot_identity_change_is_refused(self):
        self.transcript()
        relay = discord_relay.Relay(self.config, self.client)
        relay.scan(self.stop)
        self.transcript(name="115018-20")
        self.client.bot_id = "666"
        with self.assertRaises(RuntimeError):
            relay.scan(self.stop)
        self.assertEqual(len(self.client.messages), 1)

    def test_empty_transcripts_and_unrelated_text_are_not_posted(self):
        source = self.transcript(text="")
        (self.config["directory"] / "notes.txt").write_text("not a transcript")
        relay = discord_relay.Relay(self.config, self.client)
        relay.scan(self.stop)
        self.assertEqual(relay.load_jobs(), [])
        source.write_text("Now transcribed")
        relay.scan(self.stop)
        self.assertEqual(len(self.client.messages), 1)

    def test_corrupt_outbox_is_not_discarded_or_rebuilt(self):
        self.transcript()
        relay = discord_relay.Relay(self.config, self.client)
        relay.discover(self.stop)
        path = next(relay.jobs.glob("*.json"))
        path.write_text("invalid JSON")
        with self.assertRaises(ValueError):
            discord_relay.Relay(self.config, self.client)
        self.assertEqual(path.read_text(), "invalid JSON")

    def test_unreadable_metadata_remains_visible_and_is_retried(self):
        source = self.transcript()
        metadata = source.with_suffix(".json")
        metadata.write_text("invalid JSON")
        relay = discord_relay.Relay(self.config, self.client)
        relay.scan(self.stop)
        self.assertEqual(relay.status(), {"discovery_errors": 1})
        self.assertEqual(self.client.messages, [])
        self.assertTrue(source.exists())
        metadata.write_text("{}")
        relay.scan(self.stop)
        self.assertEqual(relay.status(), {"delivered": 1})

    def test_atomic_json_is_private_and_leaves_no_temporary_files(self):
        path = self.root / "private/job.json"
        discord_relay.atomic_json(path, {"state": "pending"})
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        discord_relay.atomic_json(path, {"state": "sent"})
        self.assertEqual(json.loads(path.read_text()), {"state": "sent"})
        self.assertEqual(list(path.parent.glob("*.tmp")), [])

    def test_status_remains_available_while_writer_lock_is_held(self):
        self.config["state_directory"].mkdir()
        with (self.config["state_directory"] / "relay.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with redirect_stdout(io.StringIO()) as output:
                discord_relay.run(self.config, "status")
            self.assertEqual(json.loads(output.getvalue()), {})


class DiscordAPITests(unittest.TestCase):
    def test_compact_marker_preserves_the_complete_nonce(self):
        nonce = "e544e27a16bc9838fdb7a566"
        marker = receipt_marker(nonce)
        compact = marker.split("`")[1]
        self.assertEqual(len(compact), 16)
        self.assertEqual(base64.urlsafe_b64decode(compact).hex(), nonce)
        self.assertNotIn("FRS-ID:", marker)

    def test_history_recovery_accepts_both_marker_formats(self):
        nonce = "e544e27a16bc9838fdb7a566"
        client = DiscordClient("test")
        client.bot_id = "99"
        for marker in (receipt_marker(nonce), f"-# `FRS-ID:{nonce}`"):
            message = {"id": "150", "author": {"id": "99"}, "content": "hello\n" + marker}
            with patch.object(client, "ensure_thread"), patch.object(client, "request", return_value=[message]):
                self.assertEqual(client.find_sent("5", nonce, "100", threading.Event())["id"], "150")

    def test_thread_links_and_ids(self):
        self.assertEqual(thread_id("https://discord.com/channels/123/456/789"), "456")
        self.assertEqual(thread_id("https://discord.com/channels/123/456"), "456")
        self.assertEqual(thread_id("456"), "456")
        self.assertIsNone(thread_id(""))
        for value in ("https://example.com/channels/1/2", "https://discord.com/channels/@me/2", 123, "0", "-1"):
            with self.assertRaises(ValueError):
                thread_id(value)

    def test_permissions_respect_role_and_member_overwrites(self):
        history, view, send = 1 << 16, 1 << 10, 1 << 38
        roles = [{"id": "10", "permissions": str(view | history | send)},
                 {"id": "20", "permissions": "0"}]
        overwrites = [{"id": "10", "type": 0, "deny": str(history), "allow": "0"},
                      {"id": "20", "type": 0, "deny": "0", "allow": str(history)},
                      {"id": "99", "type": 1, "deny": str(history), "allow": "0"}]
        result = permissions_for("99", "10", roles, ["20"], overwrites)
        self.assertFalse(result & history)
        self.assertTrue(result & view)
        self.assertTrue(result & send)
        self.assertTrue(permissions_for("99", "10", [{"id": "10", "permissions": "8"}], [], overwrites) & history)

    def test_http_send_uses_nonce_and_disables_mentions(self):
        client = DiscordClient("secret-not-to-be-logged")
        part = {"nonce": "abc123", "content": "@everyone hello"}
        with patch.object(client, "request", return_value={"id": "1", "channel_id": "5"}) as request:
            client.send("5", part)
            payload = request.call_args.args[2]
        self.assertTrue(payload["enforce_nonce"])
        self.assertEqual(payload["allowed_mentions"], {"parse": []})
        self.assertEqual(payload["nonce"], "abc123")

    def test_http_rate_limit_and_token_not_in_exception(self):
        client = DiscordClient("secret-not-to-be-logged")
        error = urllib.error.HTTPError(
            "https://discord.com", 429, "limited", {},
            io.BytesIO(b'{"retry_after":0.2}'),
        )
        with patch.object(client.opener, "open", side_effect=error):
            with self.assertRaises(RateLimited) as caught:
                client.request("GET", "/users/@me")
        self.assertNotIn(client.token, str(caught.exception))
        self.assertGreater(client.next_request_at, time.monotonic())

    def test_uncertain_network_error_contains_no_token(self):
        client = DiscordClient("secret-not-to-be-logged")
        with patch.object(client.opener, "open", side_effect=TimeoutError):
            with self.assertRaises(DiscordError) as caught:
                client.request("POST", "/channels/5/messages", {"content": "test"})
        self.assertIsNone(caught.exception.status)
        self.assertNotIn(client.token, str(caught.exception))

    def test_regular_user_tokens_are_not_accepted(self):
        client = DiscordClient("test")
        with patch.object(client, "request", return_value={"id": "99", "bot": False}):
            with self.assertRaises(DiscordError):
                client.identity()

    def test_history_reconciliation_paginates_beyond_first_hundred(self):
        client = DiscordClient("test")
        client.bot_id = "99"
        target = {"id": "150", "author": {"id": "99"}, "content": "message\n-# `FRS-ID:abc`"}
        pages = [
            [{"id": str(n), "author": {"id": "1"}, "content": "other"} for n in range(300, 200, -1)],
            [target],
        ]
        with patch.object(client, "ensure_thread") as permission_check:
            with patch.object(client, "request", side_effect=pages) as request:
                found = client.find_sent("5", "abc", "100", threading.Event())
        self.assertEqual(found["id"], "150")
        self.assertEqual(request.call_count, 2)
        self.assertIn("before=201", request.call_args.args[1])
        permission_check.assert_called_with("5", refresh=True)

    def test_history_search_stops_at_presend_anchor(self):
        client = DiscordClient("test")
        client.bot_id = "99"
        page = [{"id": "90", "author": {"id": "1"}, "content": "older"}]
        with patch.object(client, "ensure_thread"):
            with patch.object(client, "request", return_value=page) as request:
                self.assertIsNone(client.find_sent("5", "abc", "100", threading.Event()))
        request.assert_called_once()

    def test_voice_channel_is_not_accepted_as_destination(self):
        client = DiscordClient("test")
        client.bot_id = "99"
        with patch.object(client, "request", return_value={"type": 2}):
            with self.assertRaises(DiscordError):
                client.ensure_thread("5")

    def test_text_channel_uses_send_messages_permission(self):
        client = DiscordClient("test")
        client.bot_id = "99"
        responses = [
            {"type": 0, "guild_id": "10", "permission_overwrites": []},
            [{"id": "10", "permissions": str((1 << 10) | (1 << 16) | (1 << 11))}],
            {"roles": []},
        ]
        with patch.object(client, "request", side_effect=responses):
            client.ensure_thread("5")

    def test_missing_history_permission_is_detected_before_send(self):
        client = DiscordClient("test")
        client.bot_id = "99"
        responses = [
            {"type": 11, "guild_id": "10", "parent_id": "20"},
            {"permission_overwrites": []},
            [{"id": "10", "permissions": str((1 << 10) | (1 << 38))}],
            {"roles": []},
        ]
        with patch.object(client, "request", side_effect=responses):
            with self.assertRaisesRegex(DiscordError, "Read Message History"):
                client.ensure_thread("5")


class DiscordConfigTests(unittest.TestCase):
    def test_config_routes_and_secure_token_loading(self):
        with tempfile.TemporaryDirectory(
            dir="/tmp/opencode" if Path("/tmp/opencode").exists() else None
        ) as temporary:
            root = Path(temporary)
            (root / "config.toml").write_text('[[channels]]\nnumber=15\n')
            config_path = root / "discord.toml"
            config_path.write_text('[routes]\n"15"="https://discord.com/channels/1/555"\n"17"=""\n')
            config = discord_relay.load_config(config_path)
            self.assertEqual(config["routes"], {15: "555", 17: None})
            token = root / ".discord-token"
            token.write_text("test-token")
            token.chmod(0o600)
            with patch.dict(os.environ, {"DISCORD_BOT_TOKEN": ""}):
                self.assertEqual(discord_relay.load_token(config), "test-token")
                token.chmod(0o644)
                with self.assertRaises(ValueError):
                    discord_relay.load_token(config)
            with patch.dict(os.environ, {"DISCORD_BOT_TOKEN": "environment-token"}):
                self.assertEqual(discord_relay.load_token(config), "environment-token")


if __name__ == "__main__":
    unittest.main()
