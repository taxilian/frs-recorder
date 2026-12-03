import json
from types import SimpleNamespace
import unittest

from discord_links import Links, authorized_role, route_key
import test_discord_relay as fixtures
import discord_relay


class LinksTests(unittest.TestCase):
    setUp = fixtures.RelayTests.setUp
    transcript = fixtures.RelayTests.transcript
    make_due = fixtures.RelayTests.make_due

    def test_exact_code_precedence_and_live_reload(self):
        source = self.transcript()
        links = Links(self.config["state_directory"])
        links.link(15, None, "123", "10", "42")
        links.link(15, 20, "456", "10", "42")
        relay = discord_relay.Relay(self.config, self.client)
        relay.scan(self.stop)
        self.assertEqual(self.client.messages[0]["channel_id"], "456")
        self.transcript(name="120000", text="no tone")
        source.with_name("120000.json").write_text(json.dumps({}))
        relay.scan(self.stop)
        self.assertEqual(self.client.messages[1]["channel_id"], "123")
        links.link(15, 20, "789", "10", "42")
        self.transcript(name="130000")
        relay.scan(self.stop)
        self.assertEqual(self.client.messages[2]["channel_id"], "789")

    def test_wrong_code_stays_queued_without_wildcard(self):
        self.config["routes"] = {}
        self.transcript()
        links = Links(self.config["state_directory"])
        links.link(15, 19, "456", "10", "42")
        relay = discord_relay.Relay(self.config, self.client)
        relay.scan(self.stop)
        self.assertEqual(relay.status(), {"unrouted": 1})
        self.assertEqual(self.client.messages, [])
        links.link(15, 20, "789", "10", "42")
        self.make_due(relay)
        relay.scan(self.stop)
        self.assertEqual(self.client.messages[0]["channel_id"], "789")

    def test_routes_survive_restart_and_other_server_cannot_replace(self):
        links = Links(self.config["state_directory"])
        links.link(15, 20, "456", "10", "42")
        self.assertEqual(Links(self.config["state_directory"]).resolve(15, 20), "456")
        with self.assertRaises(ValueError):
            links.link(15, 20, "789", "11", "43")
        self.assertEqual(links.resolve(15, 20), "456")

    def test_link_change_preserves_uncertain_destination(self):
        self.transcript()
        links = Links(self.config["state_directory"])
        links.link(15, 20, "456", "10", "42")
        self.client.lose_ack_at = 1
        relay = discord_relay.Relay(self.config, self.client)
        relay.scan(self.stop)
        links.link(15, 20, "789", "10", "42")
        self.make_due(relay)
        relay.scan(self.stop)
        self.assertEqual(len(self.client.messages), 1)
        self.assertEqual(relay.load_jobs()[0]["destination"], "456")

    def test_old_outbox_jobs_get_tone_from_sibling_metadata(self):
        self.transcript()
        relay = discord_relay.Relay(self.config, self.client)
        relay.discover(self.stop)
        job = relay.load_jobs()[0]
        del job["talkabout_code"]
        relay.save(job)
        Links(self.config["state_directory"]).link(15, 20, "456", "10", "42")
        relay.scan(self.stop)
        self.assertEqual(self.client.messages[0]["channel_id"], "456")

    def test_required_tone_blocks_wrong_and_missing_codes_despite_wildcard(self):
        self.config["required_tones"] = {15: 131.8}
        good = self.transcript(name="120000-20")
        bad = self.transcript(name="120001-23")
        silent = self.transcript(name="120002")
        bad.with_suffix(".json").write_text(json.dumps({"ctcss": {"talkabout_code": 23}}))
        silent.with_suffix(".json").write_text(json.dumps({"ctcss": {"talkabout_code": None}}))
        Links(self.config["state_directory"]).link(15, None, "456", "10", "42")
        relay = discord_relay.Relay(self.config, self.client)
        relay.scan(self.stop)
        self.assertEqual(len(self.client.messages), 1)
        self.assertIn("FRS 15/20", self.client.messages[0]["content"])
        self.assertEqual(relay.status(), {"delivered": 1, "tone_filtered": 2})
        self.assertTrue(all(path.exists() for path in (good, bad, silent)))

    def test_required_tone_also_blocks_previously_assigned_pending_job(self):
        source = self.transcript()
        source.with_suffix(".json").write_text(json.dumps({"ctcss": {"talkabout_code": 23}}))
        self.client.denied = True
        relay = discord_relay.Relay(self.config, self.client)
        relay.scan(self.stop)
        self.assertEqual(relay.load_jobs()[0]["destination"], "555")
        self.config["required_tones"] = {15: 131.8}
        self.client.denied = False
        self.make_due(relay)
        relay.scan(self.stop)
        self.assertEqual(self.client.messages, [])
        self.assertEqual(relay.status(), {"tone_filtered": 1})


class RoleTests(unittest.TestCase):
    def test_role_membership_required_even_for_admin(self):
        roles = [SimpleNamespace(id=1, name="@everyone"),
                 SimpleNamespace(id=2, name="communications"),
                 SimpleNamespace(id=3, name="Administrator")]
        self.assertFalse(authorized_role(roles, {1, 3}))
        self.assertTrue(authorized_role(roles, {1, 2}))
        self.assertFalse(authorized_role(roles, {1}))

    def test_duplicate_role_names_fail_closed_and_role_id_can_pin(self):
        roles = [SimpleNamespace(id=2, name="communications"),
                 SimpleNamespace(id=3, name="Communications")]
        self.assertFalse(authorized_role(roles, {2}))
        self.assertTrue(authorized_role(roles, {2}, "2"))
        self.assertFalse(authorized_role(roles, {3}, "2"))

    def test_only_supported_channels_and_ctcss_codes(self):
        for channel, code in ((8, 20), (15, 0), (15, 39), (15, True)):
            with self.assertRaises(ValueError):
                route_key(channel, code)
        self.assertEqual(route_key(15, 20), "15:20")
        self.assertEqual(route_key(15), "15:*")
