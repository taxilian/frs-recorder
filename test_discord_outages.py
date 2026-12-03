"""Exercise actual urllib sockets dropping mid-response, not just mocked errors."""

import http.server
import json
import socket
import threading
import unittest
import urllib.parse

from discord_api import DiscordClient, NetworkUnavailable
from discord_relay import Relay
import test_discord_relay as fixtures


class WireClient(DiscordClient):
    def ensure_thread(self, destination, refresh=False):
        # Permission calculation is covered separately. Keep HTTP send/history
        # and their failure handling real in these transport tests.
        pass


class OutageTests(unittest.TestCase):
    setUp = fixtures.RelayTests.setUp
    transcript = fixtures.RelayTests.transcript
    make_due = fixtures.RelayTests.make_due

    def wire(self):
        state = {"offline": False, "lose_ack": False, "messages": [], "requests": 0}

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def reply(self, value, broken=False):
                body = json.dumps(value).encode()
                self.send_response(200)
                self.send_header("Content-Length", str(len(body) + (100 if broken else 0)))
                self.end_headers()
                self.wfile.write(body)
                if broken:
                    self.wfile.flush()
                    self.connection.shutdown(socket.SHUT_RDWR)
                    self.connection.close()

            def do_GET(self):
                state["requests"] += 1
                self.reply(list(reversed(state["messages"])), state["offline"])

            def do_POST(self):
                state["requests"] += 1
                part = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                destination = urllib.parse.urlparse(self.path).path.split("/")[2]
                message = {"id": str(1000 + len(state["messages"])),
                           "channel_id": destination, "author": {"id": "999"}, **part}
                state["messages"].append(message)
                broken = state["lose_ack"]
                state["lose_ack"] = False
                self.reply(message, broken)

        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
        thread.start()

        def close():
            server.shutdown()
            server.server_close()
            thread.join()

        self.addCleanup(close)
        client = WireClient("test-only")
        client.bot_id = "999"
        client.BASE = f"http://127.0.0.1:{server.server_port}"
        return state, client

    def test_wifi_loss_queues_new_transcripts_then_drains_without_restart(self):
        state, client = self.wire()
        state["offline"] = True
        self.transcript()
        relay = Relay(self.config, client)
        relay.scan(self.stop)
        self.assertEqual(relay.status(), {"pending": 1})
        requests = state["requests"]
        self.transcript(name="120000-20", text="Received during the outage")
        relay.scan(self.stop)
        self.assertEqual(len(relay.load_jobs()), 2)
        self.assertEqual(state["requests"], requests)  # Backoff, but discovery continues.
        self.assertEqual(state["messages"], [])
        state["offline"] = False
        relay.network_retry_at = 0
        self.make_due(relay)
        relay.scan(self.stop)  # SAME worker/client, no process restart.
        self.assertEqual(relay.status(), {"delivered": 2})
        self.assertEqual(len(state["messages"]), 2)
        self.assertEqual(relay.network_failures, 0)

    def test_truncated_post_ack_reconciles_without_duplicate_after_restart(self):
        state, client = self.wire()
        state["lose_ack"] = True
        self.transcript()
        relay = Relay(self.config, client)
        relay.scan(self.stop)
        self.assertEqual(relay.status(), {"uncertain": 1})
        self.assertEqual(len(state["messages"]), 1)
        restarted = Relay(self.config, client)
        self.make_due(restarted)
        restarted.scan(self.stop)
        self.assertEqual(restarted.status(), {"delivered": 1})
        self.assertEqual(len(state["messages"]), 1)

    def test_truncated_http_response_is_a_retryable_network_failure(self):
        state, client = self.wire()
        state["offline"] = True
        with self.assertRaises(NetworkUnavailable):
            client.request("GET", "/channels/555/messages")
