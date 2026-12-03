import json
import unittest
from unittest.mock import patch

from discord_api import DiscordClient, DiscordError
from discord_relay import Relay
from discord_pending import duration_seconds
import test_discord_audio as audio_fixtures
import test_discord_relay as fixtures


class PendingTests(unittest.TestCase):
    setUp = fixtures.RelayTests.setUp
    transcript = fixtures.RelayTests.transcript
    make_due = fixtures.RelayTests.make_due

    def pending(self, seconds=3, code=20, name="120000-20"):
        source = self.transcript(name=name)
        metadata = json.loads(source.with_suffix(".json").read_text())
        metadata["voice_activity"] = {"audio_seconds": seconds}
        metadata["ctcss"]["talkabout_code"] = code
        source.with_suffix(".json").write_text(json.dumps(metadata))
        source.unlink()
        return source

    def relay(self):
        self.config.update(upload_audio=True, post_audio_immediately=True,
                           required_tones={15: 131.8})
        self.client = audio_fixtures.AudioDiscord()
        return Relay(self.config, self.client)

    def test_audio_goes_first_and_original_message_is_updated(self):
        source = self.pending()
        relay = self.relay()
        relay.scan(self.stop)
        message = self.client.messages[0]
        original = message["id"]
        attachments = list(message["attachments"])
        self.assertIn("<Transcription pending>", message["content"])
        self.assertEqual(len(attachments), 1)
        source.write_text("First line\nsecond line.")
        relay.scan(self.stop)
        self.assertEqual(len(self.client.messages), 1)
        self.assertEqual(message["id"], original)
        self.assertIn("First line second line.", message["content"])
        self.assertNotIn("<Transcription pending>", message["content"])
        self.assertEqual(message["attachments"], attachments)
        self.assertEqual(self.client.transcript_edits, 1)
        self.assertNotIn("transcription_pending", relay.status())

    def test_two_seconds_or_less_waits_for_transcription(self):
        relay = self.relay()
        sources = [self.pending(seconds=n, name=f"12000{i}-20") for i, n in enumerate((1, 1.999, 2))]
        relay.scan(self.stop)
        self.assertEqual(self.client.messages, [])
        for source in sources:
            source.write_text("Short transmission.")
        relay.scan(self.stop)
        self.assertEqual(len(self.client.messages), 3)
        for message in self.client.messages:
            self.assertIn("Short transmission.", message["content"])
            self.assertNotIn("<Transcription pending>", message["content"])

    def test_duration_falls_back_to_explicit_mp3_probe_without_voice_metadata(self):
        source = self.pending()
        with patch("discord_pending.run_command", return_value="2.5\n") as probe:
            self.assertEqual(duration_seconds(source.with_suffix(".mp3"), {}, self.stop), 2.5)
        self.assertIn("mp3", probe.call_args.args[0])

    def test_empty_short_recognition_does_not_create_a_message(self):
        source = self.pending(seconds=1)
        source.write_text("")
        relay = self.relay()
        relay.scan(self.stop)
        self.assertEqual(self.client.messages, [])

    def test_unavailable_audio_does_not_post_a_bare_pending_placeholder(self):
        self.pending()
        relay = self.relay()
        self.config["audio_max_bytes"] = 1
        relay.scan(self.stop)
        self.assertEqual(self.client.messages, [])

    def test_strictly_more_than_two_seconds_posts_early(self):
        self.pending(seconds=2.001)
        relay = self.relay()
        relay.scan(self.stop)
        self.assertEqual(len(self.client.messages), 1)

    def test_wrong_or_missing_tone_cannot_post_placeholder(self):
        self.pending(code=23)
        self.pending(code=None, name="120001")
        relay = self.relay()
        relay.scan(self.stop)
        self.assertEqual(self.client.messages, [])
        self.assertEqual(relay.status(), {"tone_filtered": 2})

    def test_restart_before_transcript_arrival_reuses_receipt(self):
        source = self.pending()
        relay = self.relay()
        relay.scan(self.stop)
        source.write_text("Recovered after reboot.")
        Relay(self.config, self.client).scan(self.stop)
        self.assertEqual(len(self.client.messages), 1)
        self.assertIn("Recovered after reboot.", self.client.messages[0]["content"])

    def test_lost_pending_send_ack_then_transcript_reconciles_same_message(self):
        source = self.pending()
        relay = self.relay()
        self.client.lose_ack_at = 1
        relay.scan(self.stop)
        source.write_text("Final text.")
        relay = Relay(self.config, self.client)
        self.make_due(relay)
        relay.scan(self.stop)
        self.assertEqual(len(self.client.messages), 1)
        self.assertIn("Final text.", self.client.messages[0]["content"])

    def test_lost_edit_ack_is_idempotent_after_restart(self):
        source = self.pending()
        relay = self.relay()
        relay.scan(self.stop)
        source.write_text("Final text.")
        self.client.lose_transcript_ack = True
        relay.scan(self.stop)
        relay = Relay(self.config, self.client)
        job = relay.load_jobs()[0]
        job["transcript_update"]["next_attempt"] = 0
        relay.save(job)
        relay.scan(self.stop)
        self.assertEqual(len(self.client.messages), 1)
        self.assertEqual(self.client.transcript_edits, 1)
        self.assertFalse(relay.load_jobs()[0]["awaiting_transcript"])

    def test_long_transcript_edits_first_message_then_adds_remaining_parts(self):
        source = self.pending()
        relay = self.relay()
        relay.scan(self.stop)
        original = self.client.messages[0]["id"]
        source.write_text("A long radio transmission. " * 200)
        relay.scan(self.stop)
        relay.scan(self.stop)
        self.assertGreater(len(self.client.messages), 1)
        self.assertEqual(self.client.messages[0]["id"], original)
        self.assertIn("1/", self.client.messages[0]["content"])
        self.assertEqual(sum(len(m.get("attachments", [])) for m in self.client.messages), 1)
        self.assertTrue(relay.load_jobs()[0]["completed"])

    def test_empty_completed_transcript_clears_pending_marker(self):
        source = self.pending()
        relay = self.relay()
        relay.scan(self.stop)
        source.write_text("")
        relay.scan(self.stop)
        self.assertIn("<No speech recognized>", self.client.messages[0]["content"])

    def test_transcript_ready_before_placeholder_send_avoids_pending_post(self):
        source = self.pending()
        relay = self.relay()
        relay.discover(self.stop)
        source.write_text("Already transcribed.")
        relay.scan(self.stop)
        self.assertEqual(len(self.client.messages), 1)
        self.assertIn("Already transcribed.", self.client.messages[0]["content"])
        self.assertEqual(self.client.transcript_edits, 0)

    def test_deleted_placeholder_does_not_create_replacement_message(self):
        source = self.pending()
        relay = self.relay()
        relay.scan(self.stop)
        self.client.messages.clear()
        source.write_text("Final text.")
        relay.scan(self.stop)
        self.assertEqual(self.client.messages, [])
        self.assertIn("404", relay.load_jobs()[0]["transcript_update"]["last_error"])


class PendingAPITests(unittest.TestCase):
    def test_edit_content_omits_attachment_field_and_disables_mentions(self):
        client = DiscordClient("fake")
        client.bot_id = "99"
        message = {"id": "1", "channel_id": "5", "author": {"id": "99"},
                   "content": "pending", "attachments": [{"id": "123"}]}
        with patch.object(client, "request", return_value={**message, "content": "final"}) as request:
            client.edit_transcript("5", message, "final")
        method, path, payload = request.call_args.args
        self.assertEqual((method, path), ("PATCH", "/channels/5/messages/1"))
        self.assertNotIn("attachments", payload)
        self.assertEqual(payload["allowed_mentions"], {"parse": []})
