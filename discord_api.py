"""Small Discord REST client with thread permission and retry checks."""

import json
import base64
import http.client
import re
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid


class DiscordError(RuntimeError):
    def __init__(self, message, status=None):
        super().__init__(message)
        self.status = status


class NetworkUnavailable(DiscordError):
    """A request failed without a definitive acknowledgement from Discord."""


def receipt_marker(nonce):
    # Same 96-bit identity as the REST nonce, without the verbose label/hex.
    # Keep nonstandard nonces usable for imported state and tests.
    compact = (base64.urlsafe_b64encode(bytes.fromhex(nonce)).decode().rstrip("=")
               if re.fullmatch(r"[0-9a-f]{24}", nonce) else nonce)
    return f"-# `{compact}`"


class RateLimited(DiscordError):
    def __init__(self, seconds):
        super().__init__(f"Discord rate limit: retry in {seconds:.1f}s", 429)
        self.seconds = seconds


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, request, response, code, message, headers, url):
        # Bot credentials must never be forwarded to a redirect destination.
        return None


def thread_id(value):
    if not isinstance(value, str):
        raise ValueError("Discord routes must be quoted thread links or IDs")
    value = value.strip()
    if not value:
        return None
    if value.startswith("https://"):
        parsed = urllib.parse.urlparse(value)
        if parsed.hostname not in ("discord.com", "discordapp.com", "ptb.discord.com", "canary.discord.com"):
            raise ValueError("Expected a discord.com thread link")
        match = re.fullmatch(r"/channels/\d+/(\d+)(?:/\d+)?/?", parsed.path)
        if not match:
            raise ValueError("Expected a server thread link: https://discord.com/channels/SERVER/THREAD")
        value = match[1]
    if not value.isascii() or not value.isdecimal() or not 0 < int(value) < 2**64:
        raise ValueError("Invalid Discord thread ID")
    return value


def permissions_for(bot_id, guild_id, roles, member_roles, overwrites):
    role_ids = {str(role) for role in member_roles} | {str(guild_id)}
    permissions = 0
    for role in roles:
        if str(role["id"]) in role_ids:
            permissions |= int(role["permissions"])
    if permissions & (1 << 3):  # Administrator bypasses channel overwrites.
        return (1 << 64) - 1
    everyone = next((o for o in overwrites if str(o["id"]) == str(guild_id)), {})
    permissions = (permissions & ~int(everyone.get("deny", 0))) | int(everyone.get("allow", 0))
    allow, deny = 0, 0
    for overwrite in overwrites:
        if int(overwrite["type"]) == 0 and str(overwrite["id"]) in role_ids - {str(guild_id)}:
            allow |= int(overwrite["allow"])
            deny |= int(overwrite["deny"])
    permissions = (permissions & ~deny) | allow
    personal = next((o for o in overwrites if int(o["type"]) == 1 and str(o["id"]) == str(bot_id)), {})
    return (permissions & ~int(personal.get("deny", 0))) | int(personal.get("allow", 0))


class DiscordClient:
    BASE = "https://discord.com/api/v10"

    def __init__(self, token):
        self.token = token
        self.bot_id = None
        self.next_request_at = 0
        self.verified_threads = set()
        self.opener = urllib.request.build_opener(NoRedirect())

    def request(self, method, path, data=None, upload=None):
        remaining = self.next_request_at - time.monotonic()
        if remaining > 0:
            raise RateLimited(remaining)
        content_type = "application/json"
        body = None if data is None else json.dumps(data).encode("utf-8")
        if upload is not None:
            boundary = "frs-" + uuid.uuid4().hex
            filename = upload["filename"]
            if not re.fullmatch(r"[A-Za-z0-9_.-]+\.mp3", filename):
                raise ValueError("Unsafe attachment filename")
            content_type = "multipart/form-data; boundary=" + boundary
            body = (
                f'--{boundary}\r\nContent-Disposition: form-data; name="payload_json"\r\n'
                'Content-Type: application/json\r\n\r\n'.encode() + body +
                f'\r\n--{boundary}\r\nContent-Disposition: form-data; name="files[0]"; '
                f'filename="{filename}"\r\nContent-Type: audio/mpeg\r\n\r\n'.encode() +
                upload["data"] + f"\r\n--{boundary}--\r\n".encode()
            )
        request = urllib.request.Request(
            self.BASE + path, method=method,
            data=body,
            headers={"Authorization": "Bot " + self.token, "Content-Type": content_type,
                     "User-Agent": "FRSRecorder/1.0 (local transcript relay)"},
        )
        try:
            with self.opener.open(request, timeout=20) as response:
                body = response.read()
                if response.headers.get("X-RateLimit-Remaining") == "0":
                    delay = float(response.headers.get("X-RateLimit-Reset-After", "1"))
                    self.next_request_at = time.monotonic() + max(0.1, delay)
                return json.loads(body) if body else None
        except urllib.error.HTTPError as exc:
            if exc.code == 429:
                try:
                    delay = float(json.loads(exc.read()).get("retry_after", 1))
                except (ValueError, TypeError, AttributeError, OSError, http.client.HTTPException):
                    delay = 1
                delay = max(0.1, delay)
                self.next_request_at = time.monotonic() + delay
                raise RateLimited(delay) from None
            # Never print request headers/token or arbitrary response bodies.
            if exc.code >= 500:
                raise NetworkUnavailable(
                    f"Discord HTTP {exc.code} for {method} {path}; outcome may be uncertain",
                    exc.code,
                ) from None
            raise DiscordError(f"Discord HTTP {exc.code} for {method} {path}", exc.code) from None
        except (urllib.error.URLError, TimeoutError, OSError, http.client.HTTPException) as exc:
            # HTTPException includes IncompleteRead/BadStatusLine, which are NOT
            # OSError subclasses. Losing Wi-Fi during response.read() can raise
            # these after a POST has already been accepted remotely.
            raise NetworkUnavailable(
                f"Discord network failure ({type(exc).__name__}); outcome may be uncertain"
            ) from None
        except (ValueError, TypeError):
            raise DiscordError("Invalid Discord response; outcome may be uncertain") from None

    def identity(self):
        if self.bot_id is None:
            user = self.request("GET", "/users/@me")
            if not isinstance(user, dict) or not user.get("bot") or not str(user.get("id", "")).isdecimal():
                raise DiscordError("Token must identify a Discord bot")
            self.bot_id = str(user["id"])
        return self.bot_id

    def ensure_thread(self, destination, refresh=False):
        bot_id = self.identity()
        if destination in self.verified_threads and not refresh:
            return
        thread = self.request("GET", f"/channels/{destination}")
        is_thread = thread.get("type") in (10, 11, 12)
        if not is_thread and thread.get("type") != 0:
            raise DiscordError(f"Destination {destination} is not a text channel or thread", 400)
        guild = str(thread["guild_id"])
        parent = self.request("GET", f"/channels/{thread['parent_id']}") if is_thread else thread
        roles = self.request("GET", f"/guilds/{guild}/roles")
        member = self.request("GET", f"/guilds/{guild}/members/{bot_id}")
        permissions = permissions_for(bot_id, guild, roles, member["roles"],
                                      parent.get("permission_overwrites", []))
        required = {"View Channel": 1 << 10, "Read Message History": 1 << 16,
                    ("Send Messages in Threads" if is_thread else "Send Messages"):
                    (1 << 38) if is_thread else (1 << 11)}
        missing = [name for name, bit in required.items() if not permissions & bit]
        if missing:
            raise DiscordError(f"Thread {destination}: missing {', '.join(missing)}", 403)
        if thread.get("thread_metadata", {}).get("locked"):
            raise DiscordError(f"Thread {destination} is locked; unlock it before relaying", 403)
        if member.get("communication_disabled_until"):
            # A timeout can override otherwise sufficient role permissions.
            from datetime import datetime, timezone
            until = datetime.fromisoformat(member["communication_disabled_until"].replace("Z", "+00:00"))
            if until > datetime.now(timezone.utc):
                raise DiscordError("Discord bot is timed out in this server", 403)
        self.verified_threads.add(destination)

    def latest_message_id(self, destination):
        messages = self.request("GET", f"/channels/{destination}/messages?limit=1")
        if not isinstance(messages, list):
            raise DiscordError("Invalid Discord history response")
        return str(messages[0]["id"]) if messages else None

    def find_sent(self, destination, nonce, anchor, stop):
        # Missing READ_MESSAGE_HISTORY can look like an empty history, so verify
        # effective parent-channel permissions before treating absence as evidence.
        self.ensure_thread(destination, refresh=True)
        before = None
        markers = (receipt_marker(nonce), f"-# `FRS-ID:{nonce}`")
        while not stop.is_set():
            path = f"/channels/{destination}/messages?limit=100"
            if before is not None:
                path += "&before=" + before
            messages = self.request("GET", path)
            if not isinstance(messages, list):
                raise DiscordError("Invalid Discord history response")
            if not messages:
                return None
            for message in messages:
                if str(message.get("author", {}).get("id")) == self.bot_id and (
                    str(message.get("nonce", "")) == nonce or
                    message.get("content", "").rstrip().endswith(markers)
                ):
                    return message
            oldest = min(int(message["id"]) for message in messages)
            if anchor is not None and oldest <= int(anchor):
                return None
            if before is not None and oldest >= int(before):
                raise DiscordError("Discord history pagination did not advance; refusing blind resend")
            before = str(oldest)
        raise InterruptedError("Discord relay stopping")

    def send(self, destination, part, upload=None):
        payload = {
            "content": part["content"], "nonce": part["nonce"], "enforce_nonce": True,
            "allowed_mentions": {"parse": []}, "flags": 4,
        }
        if upload is not None:
            payload["attachments"] = [self.upload_metadata(upload)]
        response = self.request("POST", f"/channels/{destination}/messages", payload,
                                **({"upload": upload} if upload is not None else {}))
        if (not isinstance(response, dict) or not str(response.get("id", "")).isdecimal()
                or str(response.get("channel_id", "")) != destination):
            raise DiscordError("Unexpected send acknowledgement; outcome may be uncertain")
        return response

    @staticmethod
    def upload_metadata(upload):
        return {"id": 0, "filename": upload["filename"],
                "description": "FRS audio SHA256: " + upload["sha256"]}

    def get_message(self, destination, message_id):
        response = self.request("GET", f"/channels/{destination}/messages/{message_id}")
        self.validate_message(response, destination, message_id)
        return response

    def validate_message(self, response, destination, message_id):
        if (not isinstance(response, dict) or str(response.get("id")) != message_id
                or str(response.get("channel_id")) != destination
                or str(response.get("author", {}).get("id")) != self.identity()
                or not isinstance(response.get("attachments"), list)):
            raise DiscordError("Unexpected message/author; refusing to edit or assume attachment success")

    def attach_audio(self, destination, message, upload):
        message_id = str(message["id"])
        self.validate_message(message, destination, message_id)
        # Explicitly retain all existing attachments. Do not change content,
        # embeds, flags, or the original transcript formatting.
        attachments = [{"id": str(a["id"])} for a in message["attachments"]]
        if len(attachments) >= 10:
            raise DiscordError("Original message already has 10 attachments; audio retained for retry")
        attachments.append(self.upload_metadata(upload))
        response = self.request("PATCH", f"/channels/{destination}/messages/{message_id}",
                                {"attachments": attachments, "allowed_mentions": {"parse": []}},
                                upload=upload)
        self.validate_message(response, destination, message_id)
        return response

    def edit_transcript(self, destination, message, content):
        message_id = str(message["id"])
        self.validate_message(message, destination, message_id)
        # Omit attachments entirely: Discord retains the already uploaded audio.
        response = self.request("PATCH", f"/channels/{destination}/messages/{message_id}",
                                {"content": content, "allowed_mentions": {"parse": []}})
        self.validate_message(response, destination, message_id)
        if response.get("content") != content:
            raise DiscordError("Transcript edit acknowledgement differs; outcome uncertain")
        return response
