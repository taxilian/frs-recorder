import hashlib
import io
import json
import unittest
from unittest.mock import MagicMock, patch

from discord_api import DiscordClient, DiscordError, NetworkUnavailable
from discord_relay import Relay
import test_discord_relay as fixtures


class AudioDiscord(fixtures.FakeDiscord):
    def __init__(self):
        super().__init__()
        self.edits = 0
        self.lose_edit_ack = False
        self.transcript_edits = 0
        self.lose_transcript_ack = False

    def attachment(self, upload):
        return {"id": str(9000 + self.edits), "filename": upload["filename"],
                "size": len(upload["data"]), "description": "FRS audio SHA256: " + upload["sha256"]}

    def send(self, destination, part, upload=None):
        lost = self.lose_ack_at
        self.lose_ack_at = None
        try:
            message = super().send(destination, part)
        finally:
            self.lose_ack_at = lost
        if upload is not None and not message.get("attachments"):
            message["attachments"] = [self.attachment(upload)]
        if self.attempts == lost:
            raise NetworkUnavailable("send response lost")
        return message

    def get_message(self, destination, message_id):
        self.ensure_thread(destination)
        message = next((m for m in self.messages if m["id"] == message_id
                        and m["channel_id"] == destination), None)
        if message is None:
            raise DiscordError("Discord HTTP 404: original message deleted", 404)
        message.setdefault("attachments", [])
        return message

    def attach_audio(self, destination, message, upload):
        self.edits += 1
        message.setdefault("attachments", []).append(self.attachment(upload))
        if self.lose_edit_ack:
            self.lose_edit_ack = False
            raise NetworkUnavailable("edit response lost after audio accepted")
        return message

    def edit_transcript(self, destination, message, content):
        self.transcript_edits += 1
        message["content"] = content
        if self.lose_transcript_ack:
            self.lose_transcript_ack = False
            raise NetworkUnavailable("transcript edit response lost")
        return message


class AudioTests(unittest.TestCase):
    setUp = fixtures.RelayTests.setUp
    transcript = fixtures.RelayTests.transcript
    make_due = fixtures.RelayTests.make_due

    def audio_relay(self):
        self.config["upload_audio"] = True
        self.client = AudioDiscord()
        return Relay(self.config, self.client)

    def historical(self, relay, source=None):
        self.transcript() if source is None else None
        relay.audio.enabled = False
        relay.scan(self.stop)
        relay.audio.enabled = True
        return relay.load_jobs()[0]

    def audio_due(self, relay):
        self.make_due(relay)
        relay.network_retry_at = 0
        for job in relay.load_jobs():
            if "audio" in job:
                job["audio"]["next_attempt"] = 0
                relay.save(job)

    def test_new_message_includes_audio_once_and_survives_restart(self):
        relay = self.audio_relay()
        self.transcript()
        relay.scan(self.stop)
        message = self.client.messages[0]
        self.assertEqual(len(message["attachments"]), 1)
        self.assertEqual(self.client.edits, 0)
        self.assertEqual(relay.load_jobs()[0]["audio"]["status"], "sent")
        Relay(self.config, self.client).scan(self.stop)
        self.assertEqual(len(self.client.messages), 1)
        self.assertEqual(len(message["attachments"]), 1)

    def test_multipart_attaches_only_to_first_part(self):
        relay = self.audio_relay()
        self.transcript(text="Long radio transmission. " * 200)
        relay.scan(self.stop)
        self.assertGreater(len(self.client.messages), 1)
        self.assertEqual(sum(len(m.get("attachments", [])) for m in self.client.messages), 1)
        self.assertTrue(self.client.messages[0]["attachments"])

    def test_backfill_edits_original_preserving_text_and_other_attachments(self):
        relay = self.audio_relay()
        self.historical(relay)
        message = self.client.messages[0]
        message["attachments"] = [{"id": "123", "filename": "existing.txt", "size": 42}]
        original_id, original_text = message["id"], message["content"]
        relay.scan(self.stop)
        self.assertEqual(len(self.client.messages), 1)
        self.assertEqual(message["id"], original_id)
        self.assertEqual(message["content"], original_text)
        self.assertEqual(len(message["attachments"]), 2)
        self.assertEqual(message["attachments"][0]["id"], "123")

    def test_lost_edit_ack_is_reconciled_without_second_upload(self):
        relay = self.audio_relay()
        self.historical(relay)
        self.client.lose_edit_ack = True
        relay.scan(self.stop)
        self.assertEqual(self.client.edits, 1)
        self.assertEqual(relay.load_jobs()[0]["audio"]["status"], "sending")
        restarted = Relay(self.config, self.client)
        self.audio_due(restarted)
        restarted.scan(self.stop)
        self.assertEqual(self.client.edits, 1)
        self.assertEqual(restarted.load_jobs()[0]["audio"]["status"], "sent")

    def test_lost_initial_send_ack_does_not_repost_or_reupload(self):
        relay = self.audio_relay()
        self.transcript()
        self.client.lose_ack_at = 1
        relay.scan(self.stop)
        self.audio_due(relay)
        relay.scan(self.stop)
        self.assertEqual(len(self.client.messages), 1)
        self.assertEqual(self.client.edits, 0)
        self.assertEqual(relay.load_jobs()[0]["audio"]["status"], "sent")

    def test_missing_audio_keeps_original_message_and_reports_pending(self):
        relay = self.audio_relay()
        source = self.transcript()
        self.historical(relay, source)
        source.with_suffix(".mp3").unlink()
        relay.scan(self.stop)
        self.assertEqual(len(self.client.messages), 1)
        self.assertEqual(self.client.edits, 0)
        job = relay.load_jobs()[0]
        self.assertIn("missing", job["audio"]["last_error"])
        self.assertEqual(relay.status()["audio_pending"], 1)
        source.with_suffix(".mp3").write_bytes(b"restored audio")
        self.audio_due(relay)
        relay.scan(self.stop)
        self.assertEqual(self.client.edits, 1)

    def test_oversized_audio_does_not_block_transcript(self):
        relay = self.audio_relay()
        self.config["audio_max_bytes"] = 2
        self.transcript()
        relay.scan(self.stop)
        self.assertEqual(len(self.client.messages), 1)
        job = relay.load_jobs()[0]
        self.assertTrue(job["completed"])
        self.assertIn("exceeds", job["audio"]["last_error"])
        self.assertEqual(self.client.edits, 0)

    def test_deleted_message_is_not_replaced(self):
        relay = self.audio_relay()
        self.historical(relay)
        self.client.messages.clear()
        relay.scan(self.stop)
        self.assertEqual(self.client.messages, [])
        self.assertEqual(self.client.edits, 0)
        self.assertIn("404", relay.load_jobs()[0]["audio"]["last_error"])

    def test_wrong_tone_historical_message_does_not_get_audio_backfill(self):
        relay = self.audio_relay()
        source = self.transcript()
        source.with_suffix(".json").write_text(json.dumps({"ctcss": {"talkabout_code": 23}}))
        self.historical(relay, source)
        self.config["required_tones"] = {15: 131.8}
        relay.scan(self.stop)
        self.assertEqual(self.client.edits, 0)
        self.assertNotIn("audio_pending", relay.status())

    def test_attachment_permission_failure_does_not_block_text(self):
        relay = self.audio_relay()
        self.transcript()
        original = self.client.send

        def send(destination, part, upload=None):
            if upload is not None:
                raise DiscordError("Attach Files permission missing", 403)
            return original(destination, part)

        with patch.object(self.client, "send", side_effect=send):
            with patch.object(self.client, "attach_audio", side_effect=DiscordError("Attach Files permission missing", 403)):
                relay.scan(self.stop)
                self.audio_due(relay)
                relay.scan(self.stop)
        self.assertEqual(len(self.client.messages), 1)
        self.assertTrue(relay.load_jobs()[0]["completed"])
        self.assertEqual(relay.status()["audio_pending"], 1)

    def test_spooled_audio_survives_original_deletion(self):
        relay = self.audio_relay()
        source = self.transcript()
        self.historical(relay, source)
        self.client.lose_edit_ack = True
        relay.scan(self.stop)
        source.with_suffix(".mp3").unlink()
        self.audio_due(relay)
        Relay(self.config, self.client).scan(self.stop)
        self.assertEqual(self.client.edits, 1)

    def test_snapshot_integrity_failure_does_not_upload_modified_audio(self):
        relay = self.audio_relay()
        self.transcript()
        relay.discover(self.stop)
        job = relay.load_jobs()[0]
        relay.audio.prepare(job)
        snapshot = self.config["state_directory"] / "audio" / (job["id"] + ".mp3")
        snapshot.write_bytes(b"modified")
        self.assertIsNone(relay.audio.for_send(job))
        self.assertIn("integrity", job["audio"]["last_error"])


class AudioAPITests(unittest.TestCase):
    def upload(self):
        data = b"test mp3 binary\x00\xff"
        return {"filename": "FRS15-abcd.mp3", "data": data,
                "sha256": hashlib.sha256(data).hexdigest()}

    def test_multipart_request_serializes_audio_and_payload(self):
        client = DiscordClient("secret-token")
        response = MagicMock()
        response.headers = {}
        response.read.return_value = b'{"id":"1","channel_id":"5"}'
        with patch.object(client.opener, "open") as opener:
            opener.return_value.__enter__.return_value = response
            client.send("5", {"nonce": "abc", "content": "hello"}, upload=self.upload())
        request = opener.call_args.args[0]
        self.assertIn("multipart/form-data", request.headers["Content-type"])
        self.assertIn(b'name="payload_json"', request.data)
        self.assertIn(b'name="files[0]"', request.data)
        self.assertIn(b"Content-Type: audio/mpeg", request.data)
        self.assertIn(self.upload()["data"], request.data)
        self.assertIn(b'"enforce_nonce": true', request.data)

    def test_edit_retains_attachments_and_does_not_modify_content(self):
        client = DiscordClient("secret-token")
        client.bot_id = "99"
        message = {"id": "1", "channel_id": "5", "author": {"id": "99"},
                   "content": "do not change", "attachments": [{"id": "123"}]}
        with patch.object(client, "request", return_value=message) as request:
            client.attach_audio("5", message, self.upload())
        method, path, payload = request.call_args.args
        self.assertEqual((method, path), ("PATCH", "/channels/5/messages/1"))
        self.assertNotIn("content", payload)
        self.assertEqual(payload["attachments"][0], {"id": "123"})
        self.assertEqual(payload["allowed_mentions"], {"parse": []})

    def test_another_bots_message_cannot_be_edited(self):
        client = DiscordClient("secret-token")
        client.bot_id = "99"
        with self.assertRaises(DiscordError):
            client.attach_audio("5", {"id": "1", "channel_id": "5",
                                     "author": {"id": "other"}, "attachments": []}, self.upload())
