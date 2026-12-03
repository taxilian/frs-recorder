"""Durable slash-command routes shared by the Gateway bot and REST relay."""

import fcntl
import json
from pathlib import Path

from discord_relay import atomic_json
from recorder import FREQUENCIES
from talkabout import CODE_TO_HZ


def route_key(channel, code=None):
    if type(channel) is not int or channel not in FREQUENCIES:
        raise ValueError("Choose a supported 2 W FRS channel (1–7 or 15–22)")
    if code is not None and (type(code) is not int or code not in CODE_TO_HZ):
        raise ValueError("Talkabout code must be 1–38; omit it for all tones")
    return f"{channel}:{code if code is not None else '*'}"


class Links:
    def __init__(self, state):
        self.path = Path(state) / "links.json"

    def read(self):
        if not self.path.exists():
            return {}
        value = json.loads(self.path.read_text())
        if not isinstance(value, dict) or value.get("schema_version") != 1 or not isinstance(value.get("routes"), dict):
            raise ValueError("Invalid links.json; restore it rather than discarding routes")
        for key, route in value["routes"].items():
            channel, code = key.split(":")
            if route_key(int(channel), None if code == "*" else int(code)) != key:
                raise ValueError("Invalid route key")
            if (not isinstance(route, dict) or not str(route.get("destination", "")).isdecimal()
                    or not str(route.get("guild_id", "")).isdecimal()):
                raise ValueError("Invalid saved Discord link")
        return value["routes"]

    def link(self, channel, code, destination, guild_id, user_id):
        key = route_key(channel, code)
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        with self.path.with_suffix(".lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            routes = self.read()
            previous = routes.get(key)
            # A communications role in another server must not steal this route.
            if previous and previous["guild_id"] != str(guild_id):
                raise ValueError("This radio route is owned by another Discord server")
            routes[key] = {"destination": str(destination), "guild_id": str(guild_id),
                           "linked_by": str(user_id)}
            atomic_json(self.path, {"schema_version": 1, "routes": routes})

    def resolve(self, channel, code):
        routes = self.read()
        exact = routes.get(route_key(channel, code)) if code is not None else None
        route = exact or routes.get(route_key(channel))
        return route["destination"] if route else None


def authorized_role(roles, member_role_ids, configured_id=""):
    """Require membership in the role; administrator is deliberately irrelevant."""
    if configured_id:
        matches = [r for r in roles if str(r.id) == configured_id]
    else:
        matches = [r for r in roles if r.name.casefold() == "communications"]
    return len(matches) == 1 and matches[0].id in member_role_ids
