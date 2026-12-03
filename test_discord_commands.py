from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
import asyncio
import threading
from unittest.mock import AsyncMock, MagicMock, patch

try:
    import discord
    from discord_commands import CommandBot, delivery_worker, gateway_worker, run_bot
except ImportError:
    discord = None


@unittest.skipIf(discord is None, "run with .venv-discord/bin/python for command-client tests")
class CommandTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        temporary = tempfile.TemporaryDirectory(dir="/tmp/opencode")
        self.addCleanup(temporary.cleanup)
        self.bot = CommandBot({"state_directory": Path(temporary.name),
                               "communications_role_id": ""}, "fake-token")
        self.addAsyncCleanup(self.bot.close)
        self.interaction = SimpleNamespace(
            guild=SimpleNamespace(
                id=10,
                fetch_roles=AsyncMock(return_value=[SimpleNamespace(id=2, name="communications")]),
                fetch_member=AsyncMock(return_value=SimpleNamespace(
                    id=42, roles=[SimpleNamespace(id=2)]))),
            user=MagicMock(spec=discord.Member),
            channel=MagicMock(spec=discord.TextChannel),
            response=SimpleNamespace(defer=AsyncMock(), send_message=AsyncMock(),
                                     is_done=MagicMock(return_value=True)),
            followup=SimpleNamespace(send=AsyncMock()))
        self.interaction.user.id = 42
        self.interaction.channel.id = 456

    async def test_authorized_link_is_saved_and_acknowledged_privately(self):
        with patch.object(self.bot.rest, "ensure_thread") as access:
            await self.bot.handle_link(self.interaction, 15, 20)
        access.assert_called_once_with("456", True)
        self.assertEqual(self.bot.links.resolve(15, 20), "456")
        self.assertTrue(self.interaction.followup.send.call_args.kwargs["ephemeral"])

    async def test_nonmember_cannot_write_links_or_check_destination(self):
        self.interaction.guild.fetch_member.return_value.roles = []
        with patch.object(self.bot.rest, "ensure_thread") as access:
            await self.bot.handle_link(self.interaction, 15, 20)
        access.assert_not_called()
        self.assertEqual(self.bot.links.read(), {})
        self.assertIn("Only members", self.interaction.followup.send.call_args.args[0])

    async def test_invalid_code_and_missing_bot_access_never_save(self):
        with patch.object(self.bot.rest, "ensure_thread") as access:
            await self.bot.handle_link(self.interaction, 15, 39)
        access.assert_not_called()
        with patch.object(self.bot.rest, "ensure_thread", side_effect=RuntimeError("missing history")):
            await self.bot.handle_link(self.interaction, 15, 20)
        self.assertEqual(self.bot.links.read(), {})

    async def test_no_dm_link(self):
        self.interaction.guild = None
        await self.bot.handle_link(self.interaction, 15, 20)
        self.interaction.response.send_message.assert_awaited_once()
        self.assertEqual(self.bot.links.read(), {})

    async def test_registration_preserves_unrelated_commands_and_allows_default_visibility(self):
        self.bot._connection.application_id = 123
        with patch.object(self.bot.http, "upsert_global_command", new_callable=AsyncMock) as register:
            await self.bot.setup_hook()
        app_id, payload = register.call_args.args
        self.assertEqual(app_id, 123)
        self.assertEqual(payload["name"], "rftranscribe-link")
        self.assertIsNone(payload["default_member_permissions"])
        self.assertFalse(payload["dm_permission"])
        self.assertEqual([option["name"] for option in payload["options"]], ["channel", "code"])

    async def test_startup_network_failures_retry_with_our_bounded_backoff(self):
        stop = asyncio.Event()
        attempts = []
        delays = []

        class FakeBot:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *_):
                pass

            async def start(self, token, reconnect):
                attempts.append(reconnect)
                if len(attempts) < 3:
                    raise OSError("network down")
                stop.set()

        async def timeout(awaitable, timeout):
            awaitable.close()
            delays.append(timeout)
            raise asyncio.TimeoutError

        with patch("discord_commands.asyncio.wait_for", side_effect=timeout):
            with patch("discord_commands.random.uniform", return_value=0):
                await gateway_worker({}, "fake", stop, factory=lambda *_: FakeBot())
        self.assertEqual(attempts, [False, False, False])
        self.assertEqual(delays, [1, 2])

    async def test_prolonged_dns_outage_never_sleeps_for_ten_minutes(self):
        import socket
        import aiohttp
        stop = asyncio.Event()
        attempts, delays = [], []

        class FakeBot:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *_):
                pass

            async def start(self, token, reconnect):
                attempts.append(reconnect)
                if len(attempts) < 15:
                    raise aiohttp.ClientConnectorDNSError(
                        SimpleNamespace(host="gateway.discord.gg", port=443, ssl=True),
                        socket.gaierror(-3, "Temporary failure in name resolution"))
                stop.set()

        async def timeout(awaitable, timeout):
            awaitable.close()
            delays.append(timeout)
            raise asyncio.TimeoutError

        with patch("discord_commands.asyncio.wait_for", side_effect=timeout):
            with patch("discord_commands.random.uniform", return_value=0):
                await gateway_worker({}, "fake", stop, factory=lambda *_: FakeBot())
        self.assertEqual(len(attempts), 15)
        self.assertEqual(max(delays), 30)
        self.assertFalse(any(attempts))

    async def test_bad_token_is_not_retried_forever(self):
        bot = MagicMock()
        bot.__aenter__ = AsyncMock(return_value=bot)
        bot.__aexit__ = AsyncMock(return_value=False)
        bot.start = AsyncMock(side_effect=discord.LoginFailure("invalid"))
        with self.assertRaisesRegex(RuntimeError, "rejected the bot token"):
            await gateway_worker({}, "fake", asyncio.Event(), factory=lambda *_: bot)
        bot.start.assert_awaited_once()

    async def test_sdk_state_error_after_disconnect_recreates_client(self):
        stop = asyncio.Event()
        clients = []

        class FakeBot:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *_):
                pass

            async def start(self, token, reconnect):
                if len(clients) == 1:
                    raise RuntimeError("Session is closed")
                stop.set()

        def factory(*_):
            bot = FakeBot()
            clients.append(bot)
            return bot

        async def timeout(awaitable, timeout):
            awaitable.close()
            raise asyncio.TimeoutError

        with patch("discord_commands.asyncio.wait_for", side_effect=timeout):
            await gateway_worker({}, "fake", stop, factory=factory)
        self.assertEqual(len(clients), 2)
        self.assertIsNot(clients[0], clients[1])

    async def test_unexpected_delivery_error_reloads_receipts_and_retries(self):
        stop = threading.Event()
        calls = []

        def scan(_):
            calls.append(1)
            if len(calls) == 1:
                raise RuntimeError("response handler failed")
            stop.set()

        with patch("discord_commands.Relay") as relay:
            relay.return_value.scan.side_effect = scan
            await asyncio.to_thread(delivery_worker, {"poll_seconds": 0}, "fake", stop)
        self.assertEqual(len(calls), 2)
        self.assertEqual(relay.call_count, 2)

    async def test_disk_error_retries_without_discarding_outbox(self):
        stop = threading.Event()
        calls = []

        def scan(_):
            calls.append(1)
            if len(calls) == 1:
                raise OSError("disk full")
            stop.set()

        with patch("discord_commands.Relay") as relay:
            relay.return_value.scan.side_effect = scan
            await asyncio.to_thread(delivery_worker, {"poll_seconds": 0}, "fake", stop)
        self.assertEqual(len(calls), 2)

    async def test_fatal_gateway_error_stops_and_joins_delivery_thread(self):
        finished = threading.Event()

        def delivery(config, token, stop):
            stop.wait(3)
            finished.set()

        async def gateway(*_):
            raise RuntimeError("invalid configuration")

        with patch("discord_commands.delivery_worker", side_effect=delivery):
            with patch("discord_commands.gateway_worker", side_effect=gateway):
                with self.assertRaisesRegex(RuntimeError, "invalid configuration"):
                    await run_bot({}, "fake")
        self.assertTrue(finished.is_set())

    async def test_lost_interaction_reply_does_not_undo_saved_link(self):
        self.interaction.followup.send.side_effect = OSError("connection lost")
        with patch.object(self.bot.rest, "ensure_thread"):
            await self.bot.handle_link(self.interaction, 15, 20)
        self.assertEqual(self.bot.links.resolve(15, 20), "456")
