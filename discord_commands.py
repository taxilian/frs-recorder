#!/usr/bin/env python3
"""One foreground Discord bot: slash commands and durable transcript delivery."""

import argparse
import asyncio
import fcntl
import logging
import random
import signal
import threading
import traceback
from contextlib import ExitStack

import aiohttp

import discord
from discord import app_commands

from discord_api import DiscordClient
from discord_links import Links, authorized_role, route_key
from discord_relay import OutboxIdentityError, Relay, load_config, load_token
from talkabout import CODE_TO_HZ


LOG = logging.getLogger("frs-discord-commands")


class CommandBot(discord.Client):
    def __init__(self, config, token):
        # Slash interactions carry member roles; no privileged intents needed.
        super().__init__(intents=discord.Intents.none())
        self.config = config
        self.rest = DiscordClient(token)
        self.links = Links(config["state_directory"])
        self.tree = app_commands.CommandTree(self)

        @self.tree.command(name="rftranscribe-link",
                           description="Send a radio channel/code's transcripts here")
        @app_commands.guild_only()
        @app_commands.describe(channel="FRS channel (1–7 or 15–22)",
                               code="Talkabout CTCSS code 1–38; omit for all tones")
        async def link(interaction: discord.Interaction, channel: int,
                       code: int | None = None):
            await self.handle_link(interaction, channel, code)

    async def setup_hook(self):
        # Sync only this command, not the full tree: preserve unrelated app commands.
        local = self.tree.get_command("rftranscribe-link").to_dict(self.tree)
        # CommandTree.sync bulk-overwrites, so use the single-command endpoint.
        await self.http.upsert_global_command(self.application_id, local)
        LOG.info("Registered /rftranscribe-link; waiting for Discord interactions")

    async def on_ready(self):
        LOG.info("Discord connected as %s (ID %s)", self.user.name, self.user.id)

    async def on_disconnect(self):
        LOG.warning("Discord Gateway disconnected; reconnecting automatically; outbox preserved")

    async def on_resumed(self):
        LOG.info("Discord Gateway session resumed")

    async def handle_link(self, interaction, channel, code):
        if interaction.guild is None or not isinstance(interaction.user, discord.Member):
            await interaction.response.send_message("Use this in a server channel or thread.", ephemeral=True)
            return
        try:
            await interaction.response.defer(ephemeral=True, thinking=True)
            # Fetch current roles/member, not a potentially stale Gateway cache.
            roles = await interaction.guild.fetch_roles()
            member = await interaction.guild.fetch_member(interaction.user.id)
            if not authorized_role(roles, {r.id for r in member.roles},
                                   self.config["communications_role_id"]):
                await interaction.followup.send("Only members of @communications can change radio links.",
                                                ephemeral=True)
                return
            route_key(channel, code)
            destination = interaction.channel
            if not isinstance(destination, (discord.TextChannel, discord.Thread)):
                raise ValueError("Use a text channel or an existing thread, not a forum parent or voice channel.")
            # REST validates history/send permissions used by the delivery client.
            await asyncio.to_thread(self.rest.ensure_thread, str(destination.id), True)
            await asyncio.to_thread(self.links.link, channel, code, destination.id,
                                    interaction.guild.id, member.id)
            tone = f"code {code} ({CODE_TO_HZ[code]} Hz)" if code is not None else "all tones"
            await interaction.followup.send(
                f"Linked FRS {channel}, {tone}, to <#{destination.id}>. "
                "Matching queued and future transcripts will be delivered here. "
                "Already attempted/delivered messages keep their original destination.",
                ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
        except (ValueError, RuntimeError, OSError, discord.HTTPException, aiohttp.ClientError) as exc:
            # Never include HTTP bodies/credentials in interaction error responses.
            LOG.warning("Link request failed (%s)", type(exc).__name__)
            message = str(exc) if isinstance(exc, (ValueError, RuntimeError)) else "Discord access or local storage failed; retry after checking the bot logs."
            try:
                if interaction.response.is_done():
                    await interaction.followup.send(message, ephemeral=True,
                                                    allowed_mentions=discord.AllowedMentions.none())
                else:
                    await interaction.response.send_message(message, ephemeral=True)
            except (discord.HTTPException, aiohttp.ClientError, OSError):
                LOG.warning("Could not acknowledge interaction; any saved link is preserved")


def delivery_worker(config, token, stop):
    # A single long-lived worker thread, not another process. Blocking REST/disk
    # work must not stall Gateway heartbeats or command responses on the Pi.
    relay = None
    while not stop.is_set():
        try:
            if relay is None:
                relay = Relay(config, DiscordClient(token))
            relay.scan(stop)
        except OSError as exc:
            # Disk full/removable storage errors: never discard the queue or
            # continue using in-memory acknowledgements; reload on the next scan.
            LOG.error("Outbox storage unavailable (%s); retrying, receipts preserved",
                      type(exc).__name__)
        except (ValueError, OutboxIdentityError):
            # Corrupt local state / wrong bot identity must not be silently
            # reconstructed. Normal network errors are handled inside Relay.
            raise
        except Exception as exc:
            # A library edge case must not kill delivery. Reload persisted state,
            # never infer send success from the failed in-memory operation.
            LOG.error("Delivery worker error (%s); reloading outbox and retrying\n%s",
                      type(exc).__name__, "".join(traceback.format_tb(exc.__traceback__)))
            relay = None
        stop.wait(config["poll_seconds"])


async def gateway_worker(config, token, stop, factory=CommandBot):
    delay = 1
    while not stop.is_set():
        started_at = asyncio.get_running_loop().time()
        try:
            bot = factory(config, token)
            async with bot:
                # Own the reconnect schedule: discord.py's built-in exponential
                # backoff can grow past ten minutes. Internal resumable Gateway
                # reconnect requests still work; transport failures return here.
                await bot.start(token, reconnect=False)
        except discord.LoginFailure:
            raise RuntimeError("Discord rejected the bot token; update .discord-token") from None
        except discord.ConnectionClosed as exc:
            if exc.code in (4004, 4010, 4011, 4013, 4014):
                raise RuntimeError(f"Discord rejected Gateway configuration (code {exc.code})") from None
            LOG.warning("Gateway closed (code %s); retrying", exc.code)
        except (aiohttp.ClientError, OSError, discord.HTTPException,
                discord.GatewayNotFound, asyncio.TimeoutError) as exc:
            LOG.warning("Discord connection/setup failed (%s); retrying; outbox preserved",
                        type(exc).__name__)
        except Exception as exc:
            # Includes SDK state/decoder errors after a broken websocket. A
            # fresh client discards closed sessions/sockets instead of crashing
            # the bot and taking the offline recorder down with it.
            LOG.error("Gateway client error (%s); recreating client and reconnecting\n%s",
                      type(exc).__name__, "".join(traceback.format_tb(exc.__traceback__)))
        if not stop.is_set():
            if asyncio.get_running_loop().time() - started_at >= 60:
                delay = 1
            wait = min(delay, 30) + random.uniform(0, 1)
            LOG.info("Reconnecting to Discord in %.1fs", wait)
            try:
                await asyncio.wait_for(stop.wait(), timeout=wait)
            except asyncio.TimeoutError:
                pass
            delay = min(delay * 2, 30)


async def run_bot(config, token):
    stop = asyncio.Event()
    delivery_stop = threading.Event()
    loop = asyncio.get_running_loop()
    previous_hup = signal.signal(signal.SIGHUP, signal.SIG_IGN)
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, stop.set)
    delivery = asyncio.create_task(asyncio.to_thread(delivery_worker, config, token, delivery_stop))
    gateway = asyncio.create_task(gateway_worker(config, token, stop))
    stopping = asyncio.create_task(stop.wait())
    try:
        done, _ = await asyncio.wait((delivery, gateway, stopping),
                                     return_when=asyncio.FIRST_COMPLETED)
        for task in done:
            if task is not stopping:
                task.result()  # Fatal state/config errors are visible, never silent.
                raise RuntimeError("Discord worker stopped unexpectedly")
    finally:
        stop.set()
        delivery_stop.set()
        gateway.cancel()
        stopping.cancel()
        await asyncio.gather(gateway, stopping, return_exceptions=True)
        # Wait for the bounded HTTP request / durable receipt write to finish.
        await delivery
        for sig in (signal.SIGINT, signal.SIGTERM):
            loop.remove_signal_handler(sig)
        signal.signal(signal.SIGHUP, previous_hup)
        LOG.info("Discord stopped; links, queued transcripts and receipts preserved")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", default="discord.toml")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    config = load_config(args.config)
    config["state_directory"].mkdir(mode=0o700, parents=True, exist_ok=True)
    with ExitStack() as stack:
        for filename in ("commands.lock", "relay.lock"):
            lock = stack.enter_context((config["state_directory"] / filename).open("a"))
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise SystemExit("Another Discord bot or outbox writer is already running")
        token = load_token(config)
        asyncio.run(run_bot(config, token))


if __name__ == "__main__":
    main()
