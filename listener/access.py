"""Ban list and whitelist for wake decisions, mirrored from the game server through S3.

While the game server is asleep the listener can't ask it who is banned, so the game server
publishes its lists (banned-players.json, banned-ips.json, whitelist.json, ops.json and the
whitelist switch from server.properties) to s3://<bucket>/state/access.json whenever they change
and when it shuts down (gameserver/publish_access.py). The listener reads that object every
minute and keeps a copy on disk, so a banned player or IP can't wake the (billed) server.

The game server still enforces everything itself once it's up; this only covers the gap
while it's asleep.
"""

from __future__ import annotations

import json
import logging
import os
import time
from datetime import datetime

log = logging.getLogger("listener")


def _norm_uuid(u: str | None) -> str:
    return (u or "").replace("-", "").lower()


def _active(expires: str | None, now: float) -> bool:
    """Ban entries carry "forever" or a timestamp like "2026-12-01 10:00:00 +0000"."""
    if not expires or str(expires).strip().lower() == "forever":
        return True
    try:
        return datetime.strptime(str(expires).strip(), "%Y-%m-%d %H:%M:%S %z").timestamp() > now
    except ValueError:
        return True  # unreadable expiry: treat as still banned


class AccessList:
    def __init__(self, cache_path: str | None = None):
        self.cache_path = cache_path
        self.data: dict = {}
        self.etag: str | None = None
        self.fetched_at = 0.0
        if cache_path:
            try:
                with open(cache_path) as fh:
                    self.data = json.load(fh)
            except Exception:
                pass

    def update(self, data: dict) -> None:
        if not isinstance(data, dict):
            raise ValueError("access list must be a JSON object")
        self.data = data
        if self.cache_path:
            try:
                os.makedirs(os.path.dirname(self.cache_path) or ".", exist_ok=True)
                tmp = self.cache_path + ".tmp"
                with open(tmp, "w") as fh:
                    json.dump(data, fh)
                os.replace(tmp, self.cache_path)
            except OSError as exc:
                log.warning("could not cache access list: %s", exc)

    def ip_refusal(self, ip: str, now: float | None = None) -> str | None:
        now = time.time() if now is None else now
        for e in self.data.get("banned_ips", []):
            if e.get("ip") == ip and _active(e.get("expires"), now):
                return "Your IP address is banned from this server." + (f"\n\n{e['reason']}" if e.get("reason") else "")
        return None

    def player_refusal(self, uuid: str | None, name: str, now: float | None = None) -> str | None:
        """Reason this (verified) player may not wake the server, or None."""
        now = time.time() if now is None else now
        u, n = _norm_uuid(uuid), name.lower()

        def matches(e):
            return (u and _norm_uuid(e.get("uuid")) == u) or (not u and str(e.get("name", "")).lower() == n)

        for e in self.data.get("banned_players", []):
            if matches(e) and _active(e.get("expires"), now):
                return "You are banned from this server." + (f"\n\n{e['reason']}" if e.get("reason") else "")
        if self.data.get("whitelist_enforced"):
            allowed = self.data.get("whitelist", []) + self.data.get("ops", [])  # ops bypass the whitelist
            if not any(matches(e) for e in allowed):
                return "You are not whitelisted on this server."
        return None
