#!/usr/bin/env python3
"""Sleep/wake front door for a Minecraft server on EC2 (written from scratch).

Players always connect here. While the game server instance is stopped this
program answers server-list pings itself; a login attempt starts the instance
and kicks the player with "starting, rejoin in ~N s". Once the real server
answers, every connection is relayed byte-for-byte to its private IP. After
IDLE_MINUTES with nobody relayed, the instance is stopped again.

Every wake writes one CSV row with the stage timestamps T0..T4:
  T0 login reaches the listener      T1 StartInstances returned
  T2 instance state is "running"     T3 EC2 status checks pass
  T4 Minecraft answers a status ping on the private IP

Configuration comes from environment variables (see Config below).
"""

from __future__ import annotations

import asyncio
import collections
import csv
import json
import logging
import os
import re
import signal
import socket
import struct
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone

import mcproto as mc

log = logging.getLogger("listener")


# ------------------------------------------------------------ TCP RTT ----

TCP_INFO = getattr(socket, "TCP_INFO", None)  # Linux only (value 11); None elsewhere, e.g. Windows tests
RTT_FIELDS = ["utc", "client_ip", "client_port", "rtt_ms", "rttvar_ms", "min_rtt_ms", "total_retrans",
              "unacked", "notsent_bytes", "cwnd", "backend_rtt_ms"]


def parse_tcp_info(buf: bytes) -> dict:
    """Fields of Linux struct tcp_info (include/uapi/linux/tcp.h) we care about; times in ms.

    8 one-byte fields, then u32s: rto ato snd_mss rcv_mss unacked sacked lost retrans fackets
    last_data_sent last_ack_sent last_data_recv last_ack_recv pmtu rcv_ssthresh rtt rttvar
    snd_ssthresh snd_cwnd advmss reordering rcv_rtt rcv_space total_retrans (offset 104), then
    four u64s, segs_out segs_in, and notsent_bytes (offset 144) and min_rtt (148).
    """
    if len(buf) < 104:
        raise ValueError(f"tcp_info too short: {len(buf)} bytes")
    u = struct.unpack_from("=24I", buf, 8)
    out = {"unacked": u[4], "rtt_ms": u[15] / 1000, "rttvar_ms": u[16] / 1000, "cwnd": u[18], "total_retrans": u[23]}
    if len(buf) >= 152:
        notsent, min_rtt = struct.unpack_from("=2I", buf, 144)
        out["notsent_bytes"] = notsent
        out["min_rtt_ms"] = min_rtt / 1000
    return out


def tcp_rtt(sock) -> dict | None:
    """The kernel's view of a TCP connection (smoothed RTT etc.), or None where unsupported."""
    if sock is None or TCP_INFO is None:
        return None
    try:
        return parse_tcp_info(sock.getsockopt(socket.IPPROTO_TCP, TCP_INFO, 232))
    except (OSError, ValueError):
        return None


# ----------------------------------------------------------------- Config ----

def _env(name: str, default: str | None = None) -> str:
    value = os.environ.get(name, default)
    if value is None:
        raise SystemExit(f"missing required environment variable {name}")
    return value


@dataclass
class Config:
    instance_id: str = field(default_factory=lambda: _env("GAME_INSTANCE_ID"))
    region: str = field(default_factory=lambda: _env("AWS_REGION", "us-east-1"))
    listen_host: str = field(default_factory=lambda: _env("LISTEN_HOST", "0.0.0.0"))
    listen_port: int = field(default_factory=lambda: int(_env("LISTEN_PORT", "25565")))
    game_port: int = field(default_factory=lambda: int(_env("GAME_PORT", "25565")))
    game_host: str = field(default_factory=lambda: _env("GAME_HOST", ""))  # override; normally the private IP from EC2
    idle_minutes: float = field(default_factory=lambda: float(_env("IDLE_MINUTES", "10")))
    setup_grace_minutes: float = field(default_factory=lambda: float(_env("SETUP_GRACE_MINUTES", "30")))
    check_interval: float = field(default_factory=lambda: float(_env("CHECK_INTERVAL", "30")))
    poll_interval: float = field(default_factory=lambda: float(_env("POLL_INTERVAL", "2")))
    mc_ready_timeout: float = field(default_factory=lambda: float(_env("MC_READY_TIMEOUT", "900")))
    status_ok_timeout: float = field(default_factory=lambda: float(_env("STATUS_OK_TIMEOUT", "600")))
    default_eta: float = field(default_factory=lambda: float(_env("DEFAULT_WAKE_ETA", "90")))
    wake_log: str = field(default_factory=lambda: _env("WAKE_LOG", "/var/lib/mc-listener/wakes.csv"))
    # {last_online} becomes e.g. "2h 5m ago" (the part from " §8· " on is dropped if unknown).
    motd_sleeping: str = field(default_factory=lambda: _env(
        "MOTD_SLEEPING", "§7Server is asleep §8· §7last online {last_online}\n§aJoin to wake it up"))
    motd_starting: str = field(default_factory=lambda: _env("MOTD_STARTING", "§eServer is starting §8- §frejoin in ~{eta}s"))
    max_players: int = field(default_factory=lambda: int(_env("MAX_PLAYERS", "10")))
    # --- abuse protection ---
    # Player names allowed to wake the server and to be relayed (case-insensitive,
    # comma-separated). Empty = anyone (not recommended on the open internet).
    allowlist: frozenset = field(default_factory=lambda: frozenset(
        n.strip().lower() for n in _env("ALLOWLIST", "").split(",") if n.strip()))
    max_wakes_per_hour: int = field(default_factory=lambda: int(_env("MAX_WAKES_PER_HOUR", "6")))
    per_ip_conns_per_min: int = field(default_factory=lambda: int(_env("PER_IP_CONNS_PER_MIN", "30")))
    per_ip_concurrent: int = field(default_factory=lambda: int(_env("PER_IP_CONCURRENT", "8")))
    max_concurrent: int = field(default_factory=lambda: int(_env("MAX_CONCURRENT", "200")))
    # Before waking, prove the player owns a real Minecraft account (Mojang session check).
    verify_accounts: bool = field(default_factory=lambda: _env("VERIFY_ACCOUNTS", "1") not in ("0", "false", "no"))
    per_account_wakes_per_hour: int = field(default_factory=lambda: int(_env("PER_ACCOUNT_WAKES_PER_HOUR", "3")))
    # Hard monthly ceiling on game-server running hours (the real cost driver).
    max_hours_per_month: float = field(default_factory=lambda: float(_env("MAX_HOURS_PER_MONTH", "120")))
    hard_over_hours: float = field(default_factory=lambda: float(_env("HARD_OVER_HOURS", "10")))
    usage_file: str = field(default_factory=lambda: _env("USAGE_FILE", "/var/lib/mc-listener/usage.json"))
    # Send a PROXY protocol v2 header so Paper sees real player IPs: auto | on | off
    proxy_protocol: str = field(default_factory=lambda: _env("PROXY_PROTOCOL", "auto"))
    # Optional server resource pack, served over plain HTTP on the same port (GET /<name>).
    resource_pack: str = field(default_factory=lambda: _env("RESOURCE_PACK", "/opt/mc-listener/resource-pack.zip"))
    # Addresses exempt from the limits above (the trial script runs on the listener itself).
    trusted_ips: frozenset = field(default_factory=lambda: frozenset(
        ip.strip() for ip in _env("TRUSTED_IPS", "127.0.0.1,::1").split(",") if ip.strip()))
    # --- transfer join: keep a verified player waiting while the server boots, then hand them over ---
    transfer_join: bool = field(default_factory=lambda: _env("TRANSFER_JOIN", "1") not in ("0", "false", "no"))
    park_timeout: float = field(default_factory=lambda: float(_env("PARK_TIMEOUT", "300")))
    keep_alive_interval: float = field(default_factory=lambda: float(_env("KEEP_ALIVE_INTERVAL", "10")))
    # Host the client is transferred to; blank = the address the client typed (from its handshake).
    transfer_host: str = field(default_factory=lambda: _env("TRANSFER_HOST", ""))
    # --- ban list / whitelist mirrored from the game server (s3://ACCESS_BUCKET/ACCESS_KEY) ---
    access_bucket: str = field(default_factory=lambda: _env("ACCESS_BUCKET", ""))
    access_key: str = field(default_factory=lambda: _env("ACCESS_KEY", "state/access.json"))
    access_refresh: float = field(default_factory=lambda: float(_env("ACCESS_REFRESH", "60")))
    access_cache: str = field(default_factory=lambda: _env("ACCESS_CACHE", "/var/lib/mc-listener/access.json"))
    # --- server list polish ---
    motd_stopping: str = field(default_factory=lambda: _env("MOTD_STOPPING", "§7Server is going to sleep §8- §ajoin to wake it again"))
    motd_lockout: str = field(default_factory=lambda: _env("MOTD_LOCKOUT", "§cServer is under maintenance §8- §7back soon"))
    state_file: str = field(default_factory=lambda: _env("STATE_FILE", "/var/lib/mc-listener/state.json"))
    # --- maintenance (lockout) mode: active while this file exists; its text is the kick message ---
    lockout_file: str = field(default_factory=lambda: _env("LOCKOUT_FILE", "/var/lib/mc-listener/lockout"))
    lockout_allow: frozenset = field(default_factory=lambda: frozenset(
        n.strip().lower() for n in _env("LOCKOUT_ALLOW", "").split(",") if n.strip()))
    # Stop with EC2 hibernation (RAM saved to EBS, much faster resume) when the instance supports it.
    hibernate: bool = field(default_factory=lambda: _env("HIBERNATE", "0") not in ("0", "false", "no"))
    # --- latency measurement: the kernel's TCP round-trip estimate per relayed player (blank = off) ---
    rtt_log: str = field(default_factory=lambda: _env("RTT_LOG", "/var/lib/mc-listener/rtt.csv"))
    rtt_interval: float = field(default_factory=lambda: float(_env("RTT_INTERVAL", "5")))


# -------------------------------------------------------------------- EC2 ----

_REASON_TIME = re.compile(r"\((\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}) GMT\)")


@dataclass
class InstanceInfo:
    state: str
    private_ip: str | None
    instance_type: str | None
    stopped_at: float | None  # epoch seconds, parsed from StateTransitionReason when stopped


class Ec2Controller:
    """Thin async wrapper over the four EC2 calls the listener needs."""

    def __init__(self, region: str, instance_id: str):
        import boto3  # imported here so tests can run without boto3

        self.instance_id = instance_id
        self.client = boto3.client("ec2", region_name=region)

    async def describe(self) -> InstanceInfo:
        resp = await asyncio.to_thread(self.client.describe_instances, InstanceIds=[self.instance_id])
        inst = resp["Reservations"][0]["Instances"][0]
        stopped_at = None
        match = _REASON_TIME.search(inst.get("StateTransitionReason", ""))
        if match and inst["State"]["Name"] == "stopped":
            stopped_at = datetime.strptime(match.group(1), "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc).timestamp()
        return InstanceInfo(inst["State"]["Name"], inst.get("PrivateIpAddress"), inst.get("InstanceType"), stopped_at)

    async def start(self) -> None:
        await asyncio.to_thread(self.client.start_instances, InstanceIds=[self.instance_id])

    async def stop(self, hibernate: bool = False) -> str:
        """Stop the instance; with hibernate, save RAM to EBS (falls back to a normal stop if EC2 refuses,
        e.g. right after launch while hibernation is still being prepared). Returns "hibernate" or "stop"."""
        if hibernate:
            try:
                await asyncio.to_thread(self.client.stop_instances, InstanceIds=[self.instance_id], Hibernate=True)
                return "hibernate"
            except Exception as exc:
                log.warning("hibernate refused (%s); doing a normal stop", exc)
        await asyncio.to_thread(self.client.stop_instances, InstanceIds=[self.instance_id])
        return "stop"

    async def status_ok(self) -> bool:
        resp = await asyncio.to_thread(
            self.client.describe_instance_status, InstanceIds=[self.instance_id], IncludeAllInstances=True
        )
        statuses = resp.get("InstanceStatuses", [])
        if not statuses:
            return False
        s = statuses[0]
        return s["InstanceStatus"]["Status"] == "ok" and s["SystemStatus"]["Status"] == "ok"


# --------------------------------------------------------------- Listener ----

class DecryptingReader:
    """Reads from a stream through a CFB8 decryptor (the client encrypts everything after the key exchange)."""

    def __init__(self, reader, decryptor):
        self.reader = reader
        self.decryptor = decryptor
        self.buf = bytearray()

    async def readexactly(self, n: int) -> bytes:
        while len(self.buf) < n:
            chunk = await self.reader.read(4096)
            if not chunk:
                raise asyncio.IncompleteReadError(bytes(self.buf), n)
            self.buf += self.decryptor.update(chunk)
        out = bytes(self.buf[:n])
        del self.buf[:n]
        return out


def ago(seconds: float) -> str:
    """Human "time since": 'just now', '7m ago', '2h 5m ago', '3d ago'."""
    s = int(max(0, seconds))
    if s < 60:
        return "just now"
    m, h, d = s // 60, s // 3600, s // 86400
    if d >= 1:
        return f"{d}d ago"
    if h >= 1:
        return f"{h}h {m % 60}m ago" if m % 60 else f"{h}h ago"
    return f"{m}m ago"


class PrefixedReader:
    """A StreamReader that first returns bytes already consumed while sniffing."""

    def __init__(self, prefix: bytes, reader: asyncio.StreamReader):
        self.prefix = bytearray(prefix)
        self.reader = reader

    async def readexactly(self, n: int) -> bytes:
        take = bytes(self.prefix[:n])
        del self.prefix[:n]
        if len(take) < n:
            take += await self.reader.readexactly(n - len(take))
        return take

    async def read(self, n: int = -1) -> bytes:
        if self.prefix:
            take = bytes(self.prefix if n < 0 else self.prefix[:n])
            del self.prefix[:len(take)]
            return take
        return await self.reader.read(n)


CSV_FIELDS = [
    "wake_id", "trigger", "player", "prev_state", "instance_type", "stopped_for_s",
    "t0", "t1", "t2", "t3", "t4",
    "d_t1_t0", "d_t2_t1", "d_t3_t2", "d_t4_t3", "d_t4_t2", "total_t4_t0", "result",
]


def _iso(ts: float | None) -> str:
    return "" if ts is None else datetime.fromtimestamp(ts, timezone.utc).isoformat(timespec="milliseconds")


def _gap(a: float | None, b: float | None) -> str:
    return "" if a is None or b is None else f"{a - b:.3f}"


class Listener:
    def __init__(self, cfg: Config, ec2):
        self.cfg = cfg
        self.ec2 = ec2
        self.ready = False            # real server confirmed answering on game_host
        self.ever_ready = False       # answered at least once during this running period
        self.backend: str | None = cfg.game_host or None
        self.wake_task: asyncio.Task | None = None
        self.wake_t0: float | None = None
        self.active_players = 0
        self.last_activity = time.monotonic()
        self.eta = cfg.default_eta
        self.recent_totals: list[float] = []
        self.server: asyncio.base_events.Server | None = None
        # abuse-protection state
        self.wake_times: collections.deque[float] = collections.deque()
        self.ip_recent: dict[str, collections.deque[float]] = {}
        self.ip_open: collections.Counter = collections.Counter()
        self.open_total = 0
        self.rejected = collections.Counter()  # reason -> count, summarized in the log
        self.account_wakes: dict[str, collections.deque[float]] = {}
        self.key = None
        self.verifier = None
        if cfg.verify_accounts:
            import mojang  # needs the 'cryptography' package
            self.key = mojang.ServerKey()
            self.verifier = mojang.has_joined
        self.proxy_mode: bool | None = {"on": True, "off": False}.get(cfg.proxy_protocol)
        self.usage = self._load_usage()
        self.last_state = "unknown"
        self.last_tick = time.monotonic()
        self.parked = 0                    # players waiting in the configuration state for a transfer
        self.last_wake_result = ""
        import access
        self.access = access.AccessList(cfg.access_cache)
        self.s3 = None
        self.state = self._load_state()    # last_online (epoch), favicon, version (cached from the real server)
        if not cfg.allowlist and not cfg.verify_accounts:
            log.warning("no ALLOWLIST and VERIFY_ACCOUNTS off: anyone can wake the server")

    # ---------------------------------------------------------- helpers ----

    def eta_remaining(self) -> int:
        if self.wake_t0 is None:
            return int(self.eta)
        return max(5, int(self.eta - (time.time() - self.wake_t0)))

    def waking(self) -> bool:
        return self.wake_task is not None and not self.wake_task.done()

    async def backend_status(self, timeout: float = 2.0) -> dict | None:
        """Status-ping the real server, detecting whether it expects a PROXY header."""
        if not self.backend:
            return None
        modes = [self.proxy_mode] if self.proxy_mode is not None else [True, False]
        for mode in modes:
            try:
                status = await mc.status_ping(self.backend, self.cfg.game_port, timeout=timeout,
                                              prefix=mc.proxy_v2_local() if mode else b"")
                if self.proxy_mode is None:
                    log.info("backend %s PROXY protocol headers", "accepts" if mode else "does not use")
                    self.proxy_mode = mode
                return status
            except Exception:
                continue
        return None

    async def backend_up(self) -> bool:
        status = await self.backend_status()
        if status is not None:
            self.remember_status(status)
        return status is not None

    # ------------------------------------------------------ cached state ----

    def _load_state(self) -> dict:
        try:
            with open(self.cfg.state_file) as fh:
                return json.load(fh)
        except Exception:
            return {}

    def _save_state(self) -> None:
        try:
            os.makedirs(os.path.dirname(self.cfg.state_file) or ".", exist_ok=True)
            tmp = self.cfg.state_file + ".tmp"
            with open(tmp, "w") as fh:
                json.dump(self.state, fh)
            os.replace(tmp, self.cfg.state_file)
        except OSError as exc:
            log.warning("could not save state: %s", exc)

    def remember_status(self, status: dict) -> None:
        """The real server answered: note when (for "last online") and cache its icon and version."""
        self.state["last_online"] = time.time()
        fav = status.get("favicon")
        if isinstance(fav, str) and fav.startswith("data:image/png;base64,") and len(fav) < 64 * 1024:
            self.state["favicon"] = fav
        name = status.get("version", {}).get("name")
        if isinstance(name, str):
            self.state["version"] = name[:64]
        self._save_state()

    def sleeping_motd(self) -> str:
        motd = self.cfg.motd_sleeping
        last = self.state.get("last_online")
        if "{last_online}" in motd:
            if last:
                motd = motd.replace("{last_online}", ago(time.time() - last))
            else:  # never seen online: drop the "· last online ..." part of the line
                motd = re.sub(r"\s*§8·[^\n]*\{last_online\}", "", motd).replace("{last_online}", "")
        return motd

    def lockout_message(self) -> str | None:
        """The maintenance message while lockout is on (the lockout file exists), else None."""
        try:
            with open(self.cfg.lockout_file) as fh:
                text = fh.read().strip()
        except FileNotFoundError:
            return None
        except OSError:
            text = ""
        return text or "The server is under maintenance. Please come back a little later."

    # ------------------------------------------------------- access list ----

    async def refresh_access(self, force: bool = False) -> None:
        """Re-read the game server's ban list / whitelist from S3 (cheap: 304 when unchanged)."""
        if not self.cfg.access_bucket:
            return
        if not force and time.time() - self.access.fetched_at < self.cfg.access_refresh:
            return
        self.access.fetched_at = time.time()
        try:
            if self.s3 is None:
                import boto3
                self.s3 = boto3.client("s3", region_name=self.cfg.region)
            params = {"Bucket": self.cfg.access_bucket, "Key": self.cfg.access_key}
            if self.access.etag:
                params["IfNoneMatch"] = self.access.etag
            resp = await asyncio.to_thread(self.s3.get_object, **params)
            data = json.loads(resp["Body"].read())
            self.access.update(data)
            self.access.etag = resp.get("ETag")
            log.info("access list updated: %d banned players, %d banned IPs, whitelist %s",
                     len(data.get("banned_players", [])), len(data.get("banned_ips", [])),
                     "on" if data.get("whitelist_enforced") else "off")
        except Exception as exc:
            code = getattr(exc, "response", {}).get("Error", {}).get("Code", "")
            if code not in ("304", "NotModified"):
                log.warning("could not refresh access list (%s); using the cached copy", code or exc)

    # ------------------------------------------------------------ usage ----

    @staticmethod
    def _month() -> str:
        return datetime.now(timezone.utc).strftime("%Y-%m")

    def _load_usage(self) -> dict:
        try:
            with open(self.cfg.usage_file) as fh:
                return json.load(fh)
        except Exception:
            return {}

    def hours_this_month(self) -> float:
        return self.usage.get(self._month(), 0) / 3600

    def tick_usage(self) -> None:
        now = time.monotonic()
        if self.last_state in ("pending", "running", "stopping") or self.waking():
            m = self._month()
            self.usage[m] = self.usage.get(m, 0) + (now - self.last_tick)
            try:
                os.makedirs(os.path.dirname(self.cfg.usage_file) or ".", exist_ok=True)
                tmp = self.cfg.usage_file + ".tmp"
                with open(tmp, "w") as fh:
                    json.dump(self.usage, fh)
                os.replace(tmp, self.cfg.usage_file)
            except OSError as exc:
                log.warning("could not save usage: %s", exc)
        self.last_tick = now

    # ------------------------------------------------- client handling ----

    def admit(self, ip: str) -> str | None:
        """Connection-level limits. Returns a rejection reason, or None to accept."""
        if ip in self.cfg.trusted_ips:
            return None
        if self.open_total >= self.cfg.max_concurrent:
            return "global_concurrency"
        if self.ip_open[ip] >= self.cfg.per_ip_concurrent:
            return "ip_concurrency"
        now = time.monotonic()
        recent = self.ip_recent.setdefault(ip, collections.deque())
        while recent and now - recent[0] > 60:
            recent.popleft()
        if len(recent) >= self.cfg.per_ip_conns_per_min:
            return "ip_rate"
        recent.append(now)
        return None

    def wake_refusal(self, ip: str, account: str) -> str | None:
        """Returns a message for the player if this wake is not allowed, else None."""
        if ip in self.cfg.trusted_ips or self.waking():
            return None
        if self.hours_this_month() >= self.cfg.max_hours_per_month:
            self.rejected["monthly_cap"] += 1
            return "This server's play-time limit for the month is used up. It resets on the 1st (UTC)."
        now = time.time()
        while self.wake_times and now - self.wake_times[0] > 3600:
            self.wake_times.popleft()
        if len(self.wake_times) >= self.cfg.max_wakes_per_hour:
            self.rejected["wake_limit"] += 1
            return "Too many wake-ups recently. Try again later."
        mine = self.account_wakes.setdefault(account, collections.deque())
        while mine and now - mine[0] > 3600:
            mine.popleft()
        if len(mine) >= self.cfg.per_account_wakes_per_hour:
            self.rejected["account_wake_limit"] += 1
            return "You have woken this server too often this hour. Try again later."
        return None

    @staticmethod
    async def kick(writer, message: str, encryptor=None) -> None:
        data = mc.build_login_disconnect(message)
        writer.write(encryptor.update(data) if encryptor else data)
        await writer.drain()

    def name_allowed(self, name: str, ip: str) -> bool:
        return ip in self.cfg.trusted_ips or not self.cfg.allowlist or name.lower() in self.cfg.allowlist

    async def handle_client(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        peer = writer.get_extra_info("peername") or ("?", 0)
        ip = peer[0]
        reason = self.admit(ip)
        if reason:
            self.rejected[reason] += 1
            writer.close()
            return
        self.open_total += 1
        self.ip_open[ip] += 1
        try:
            # Minecraft connections start with a binary length prefix; an HTTP request
            # starts with "GET ". That lets an optional resource pack share port 25565.
            head = await asyncio.wait_for(reader.readexactly(4), 10)
            if head == b"GET ":
                await self.serve_http(reader, writer)
                return
            reader = PrefixedReader(head, reader)
            raw = bytearray()
            packet_id, payload = await asyncio.wait_for(mc.read_packet(reader, raw), 10)
            t0 = time.time()
            if packet_id != 0x00:
                return
            hs = mc.parse_handshake(payload)

            if hs.next_state == 1:
                if self.ready and not self.lockout_message() and await self.relay(raw, reader, writer, False, peer):
                    return
                await self.answer_status(reader, writer, hs.protocol)
                return
            if hs.next_state not in (2, 3):
                return

            # Login: read Login Start so we know who it is before doing anything costly.
            lid, lpayload = await asyncio.wait_for(mc.read_packet(reader, raw), 5)
            if lid != 0x00:
                return
            name = mc.parse_login_start_name(lpayload)
            if not self.name_allowed(name, ip):
                self.rejected["not_allowlisted"] += 1
                log.info("rejected login %r from %s: not on allowlist", name[:16], ip)
                await self.kick(writer, "You are not whitelisted on this server.")
                return

            # Maintenance mode: everyone except LOCKOUT_ALLOW is turned away (asleep or awake).
            lockout = self.lockout_message()
            if lockout and name.lower() not in self.cfg.lockout_allow and ip not in self.cfg.trusted_ips:
                self.rejected["lockout"] += 1
                await self.kick(writer, lockout)
                return

            if self.ready and await self.relay(raw, reader, writer, True, peer):
                return

            # Asleep (or starting). Banned IPs never get further.
            ip_ban = None if ip in self.cfg.trusted_ips else self.access.ip_refusal(ip)
            if ip_ban:
                self.rejected["banned_ip"] += 1
                log.info("refused login %r from banned IP %s", name[:16], ip)
                await self.kick(writer, ip_ban)
                return

            # Only a genuine Minecraft account may start the (billed) game server. While a wake is
            # already running, players are still verified if they can wait for a transfer.
            encryptor = decryptor = profile = None
            account = name.lower()
            can_park = self.cfg.transfer_join and hs.protocol in mc.TRANSFER_PROTOCOLS
            if (self.cfg.verify_accounts and ip not in self.cfg.trusted_ips
                    and (not self.waking() or can_park)):
                import mojang
                try:
                    profile, encryptor, decryptor = await mojang.authenticate(
                        reader, writer, self.key, name, hs.protocol, self.verifier)
                    name, account = profile.get("name", name), profile["id"]
                except mojang.AuthError as exc:
                    self.rejected["unverified"] += 1
                    log.info("refused wake for %r from %s: %s", name[:16], ip, exc.reason)
                    msg = ("Use Minecraft 1.19.3 or newer to wake this server." if exc.reason == "old_client"
                           else "Could not verify your Minecraft account with Mojang.")
                    await self.kick(writer, msg, exc.encryptor)
                    return

            # Banned or (when the server enforces it) not whitelisted: no wake.
            if profile is not None:
                await self.refresh_access()
                refusal = self.access.player_refusal(account, name)
                if refusal:
                    self.rejected["banned_or_not_whitelisted"] += 1
                    log.info("refused wake for %s (%s): %s", name, ip, refusal.splitlines()[0])
                    await self.kick(writer, refusal, encryptor)
                    return

            refusal = self.wake_refusal(ip, account)
            if refusal:
                log.warning("refused wake for %s (%s): %s", name, ip, refusal)
                await self.kick(writer, refusal, encryptor)
                return

            if not self.waking():
                self.account_wakes.setdefault(account, collections.deque()).append(time.time())
            trigger = "trial" if name.lower().startswith("trial") else "login"
            log.info("login from %s (%s) while asleep -> wake", name, ip)
            self.request_wake(t0, trigger, name)
            if can_park and profile is not None and decryptor is not None:
                await self.park_and_transfer(reader, writer, encryptor, decryptor, profile, name, hs)
            else:
                await self.kick(writer, f"Server is starting up. Rejoin in about {self.eta_remaining()} seconds.", encryptor)
        except (asyncio.TimeoutError, asyncio.IncompleteReadError, ConnectionError, mc.ProtocolError):
            pass
        except Exception:
            log.exception("error handling %s", peer)
        finally:
            self.open_total -= 1
            self.ip_open[ip] -= 1
            if self.ip_open[ip] <= 0:
                del self.ip_open[ip]
            writer.close()
            try:
                await writer.wait_closed()
            except Exception:
                pass

    async def park_and_transfer(self, reader, writer, encryptor, decryptor, profile: dict, name: str, hs) -> None:
        """Finish the login ourselves, hold the client in the configuration state with keep-alives
        while the server boots, then send it a Transfer to our own address. The client reconnects
        by itself and logs in to the real server normally (one click on Join for the player)."""
        proto = hs.protocol
        r = DecryptingReader(reader, decryptor)

        def send(pkt: bytes) -> None:
            writer.write(encryptor.update(pkt))

        send(mc.build_login_finished(proto, profile["id"], name, os.urandom(16)))
        await writer.drain()
        while True:  # wait for Login Acknowledged; the client is then in the configuration state
            pid, _ = await asyncio.wait_for(mc.read_packet(r), 10)
            if pid == mc.LOGIN_ACKNOWLEDGED:
                break

        async def drain_client():  # client information, brand, keep-alive replies: not needed
            while True:
                await mc.read_packet(r)

        drainer = asyncio.create_task(drain_client())
        self.parked += 1
        log.info("holding %s while the server starts (%d waiting)", name, self.parked)
        started = time.time()
        last_keep_alive = 0.0
        try:
            while True:
                now = time.time()
                if drainer.done():
                    log.info("%s left while waiting", name)
                    return
                if self.ready:
                    host = self.cfg.transfer_host or hs.address.split("\x00")[0].rstrip(".") or self.cfg.listen_host
                    send(mc.build_transfer(proto, host, hs.port))
                    await writer.drain()
                    log.info("transferring %s to %s:%d after %.1fs", name, host, hs.port, now - started)
                    await asyncio.sleep(1)  # let the client read it before we close
                    return
                failed = (not self.waking() and now - started > 3
                          and (self.last_wake_result.startswith(("error", "mc_timeout", "cancelled"))
                               or self.last_state not in ("pending", "running", "stopping")))
                if failed or now - started > self.cfg.park_timeout:
                    log.warning("giving up holding %s (wake %s)", name, self.last_wake_result or "not running")
                    send(mc.build_config_disconnect("The server could not be started. Please try again in a minute."))
                    await writer.drain()
                    return
                if now - last_keep_alive >= self.cfg.keep_alive_interval:
                    send(mc.build_config_keep_alive(int(now * 1000)))
                    await writer.drain()
                    last_keep_alive = now
                await asyncio.sleep(0.25)
        finally:
            self.parked -= 1
            drainer.cancel()

    async def serve_http(self, reader, writer) -> None:
        request = await asyncio.wait_for(reader.readuntil(b"\r\n"), 10)
        path = request.split(b" ", 1)[0].split(b"?", 1)[0].decode("latin-1")
        pack = self.cfg.resource_pack
        if path == "/" + os.path.basename(pack) and os.path.isfile(pack):
            with open(pack, "rb") as fh:
                body = fh.read()
            head = (f"HTTP/1.1 200 OK\r\nContent-Type: application/zip\r\nContent-Length: {len(body)}\r\n"
                    "Cache-Control: no-cache\r\nConnection: close\r\n\r\n").encode()
            log.info("served resource pack to %s", writer.get_extra_info("peername"))
        else:
            body = b"not found\n"
            head = f"HTTP/1.1 404 Not Found\r\nContent-Length: {len(body)}\r\nConnection: close\r\n\r\n".encode()
        writer.write(head + body)
        await writer.drain()

    async def answer_status(self, reader, writer, protocol: int) -> None:
        if self.lockout_message():
            motd, name = self.cfg.motd_lockout, "Maintenance"
        elif self.waking():
            motd = self.cfg.motd_starting.format(eta=self.eta_remaining())
            name = "Starting"
        elif self.last_state == "stopping":
            motd, name = self.cfg.motd_stopping, "Sleeping"
        else:
            motd = self.sleeping_motd()
            name = "Sleeping"
        favicon = self.state.get("favicon")
        for _ in range(4):
            packet_id, payload = await asyncio.wait_for(mc.read_packet(reader), 10)
            if packet_id == 0x00:
                # Echo the client's own protocol number so the server list shows it as compatible.
                writer.write(mc.build_status_response(
                    mc.status_json(name, protocol, motd, 0, self.cfg.max_players, favicon)))
            elif packet_id == 0x01:
                writer.write(mc.build_pong(payload))
                await writer.drain()
                return
            await writer.drain()

    async def relay(self, first_bytes: bytes, reader, writer, is_login: bool, peer) -> bool:
        """Pipe the connection to the real server. Returns False if the backend is unreachable."""
        try:
            b_reader, b_writer = await asyncio.wait_for(
                asyncio.open_connection(self.backend, self.cfg.game_port), 3
            )
        except Exception:
            log.warning("backend %s unreachable; treating server as asleep", self.backend)
            self.ready = False
            return False

        sampler = None
        if is_login:
            self.active_players += 1
            self.last_activity = time.monotonic()
            log.info("relaying player %s (active=%d)", peer, self.active_players)
            if self.cfg.rtt_log and self.cfg.rtt_interval > 0:
                sampler = asyncio.create_task(self.sample_rtt(writer, b_writer, peer))
        try:
            if self.proxy_mode:
                local = b_writer.get_extra_info("sockname") or ("0.0.0.0", 0)
                b_writer.write(mc.proxy_v2_header(peer[:2], local[:2]))  # real player IP for Paper
            b_writer.write(first_bytes)
            await b_writer.drain()

            async def pipe(src: asyncio.StreamReader, dst: asyncio.StreamWriter):
                try:
                    while True:
                        data = await src.read(65536)
                        if not data:
                            break
                        dst.write(data)
                        await dst.drain()
                except Exception:
                    pass
                finally:
                    try:
                        dst.close()
                    except Exception:
                        pass

            await asyncio.gather(pipe(reader, b_writer), pipe(b_reader, writer))
        finally:
            if sampler:
                sampler.cancel()
            if is_login:
                self.active_players -= 1
                self.last_activity = time.monotonic()
                log.info("player %s left (active=%d)", peer, self.active_players)
        return True

    async def sample_rtt(self, writer, b_writer, peer) -> None:
        """Every rtt_interval s, log the player's TCP round trip (and the backend leg) to rtt_log."""
        rtts: list[float] = []
        try:
            while True:
                await asyncio.sleep(self.cfg.rtt_interval)
                info = tcp_rtt(writer.get_extra_info("socket"))
                if info is None:
                    continue
                back = tcp_rtt(b_writer.get_extra_info("socket")) or {}
                rtts.append(info["rtt_ms"])
                row = {k: "" for k in RTT_FIELDS}
                row.update({k: v for k, v in info.items() if k in row})
                row.update(utc=_iso(time.time()), client_ip=peer[0], client_port=peer[1],
                           backend_rtt_ms=back.get("rtt_ms", ""))
                self.append_rtt(row)
        except asyncio.CancelledError:
            if rtts:
                s = sorted(rtts)
                log.info("player %s TCP RTT: median %.0f ms, p95 %.0f ms, max %.0f ms over %d samples", peer,
                         s[len(s) // 2], s[min(len(s) - 1, int(0.95 * len(s)))], s[-1], len(s))
            raise

    def append_rtt(self, row: dict) -> None:
        try:
            new = not os.path.exists(self.cfg.rtt_log) or os.path.getsize(self.cfg.rtt_log) == 0
            with open(self.cfg.rtt_log, "a", newline="") as fh:
                w = csv.DictWriter(fh, fieldnames=RTT_FIELDS)
                if new:
                    w.writeheader()
                w.writerow(row)
        except OSError as e:
            log.warning("rtt log %s: %s", self.cfg.rtt_log, e)

    # ------------------------------------------------------------- wake ----

    def request_wake(self, t0: float, trigger: str, player: str) -> None:
        if self.waking():
            return
        self.wake_times.append(time.time())
        self.wake_t0 = t0
        self.wake_task = asyncio.create_task(self.wake_sequence(t0, trigger, player))

    async def wake_sequence(self, t0: float, trigger: str, player: str) -> dict:
        row = {k: "" for k in CSV_FIELDS}
        row.update(wake_id=datetime.fromtimestamp(t0, timezone.utc).strftime("%Y%m%dT%H%M%S"),
                   trigger=trigger, player=player, t0=_iso(t0))
        t1 = t2 = t3 = t4 = None
        result = "ok"
        try:
            info = await self.ec2.describe()
            row["prev_state"] = info.state
            row["instance_type"] = info.instance_type or ""
            if info.stopped_at:
                row["stopped_for_s"] = f"{t0 - info.stopped_at:.0f}"

            while info.state in ("stopping", "shutting-down"):
                log.info("instance is %s; waiting for it to finish before starting", info.state)
                await asyncio.sleep(self.cfg.poll_interval)
                info = await self.ec2.describe()

            if info.state == "stopped":
                await self.ec2.start()
            elif info.state not in ("pending", "running"):
                raise RuntimeError(f"cannot start instance in state {info.state}")
            t1 = time.time()
            log.info("StartInstances returned (%.1fs)", t1 - t0)

            while info.state != "running":
                await asyncio.sleep(self.cfg.poll_interval)
                info = await self.ec2.describe()
            t2 = time.time()
            if not self.cfg.game_host and info.private_ip:
                self.backend = info.private_ip
            log.info("instance running (%.1fs), backend %s", t2 - t0, self.backend)

            async def wait_mc() -> float | None:
                deadline = time.time() + self.cfg.mc_ready_timeout
                while time.time() < deadline:
                    if await self.backend_up():
                        return time.time()
                    await asyncio.sleep(self.cfg.poll_interval)
                return None

            async def wait_status() -> float | None:
                deadline = time.time() + self.cfg.status_ok_timeout
                while time.time() < deadline:
                    try:
                        if await self.ec2.status_ok():
                            return time.time()
                    except Exception as exc:  # keep going; T3 is informational
                        log.warning("DescribeInstanceStatus failed: %s", exc)
                    await asyncio.sleep(max(self.cfg.poll_interval, 5))
                return None

            status_task = asyncio.create_task(wait_status())
            t4 = await wait_mc()
            if t4 is None:
                result = "mc_timeout"
                log.error("Minecraft never answered within %ss", self.cfg.mc_ready_timeout)
            else:
                self.ready = True
                self.ever_ready = True
                self.last_activity = time.monotonic()
                total = t4 - t0
                self.recent_totals = (self.recent_totals + [total])[-5:]
                self.eta = sorted(self.recent_totals)[len(self.recent_totals) // 2] + 5
                log.info("Minecraft is up: total wake %.1fs; now relaying", total)
            t3 = await status_task
            if t3 is None and result == "ok":
                result = "status_timeout"
        except asyncio.CancelledError:
            result = "cancelled"
            raise
        except Exception as exc:
            result = f"error: {exc}"
            log.exception("wake failed")
        finally:
            row.update(t1=_iso(t1), t2=_iso(t2), t3=_iso(t3), t4=_iso(t4),
                       d_t1_t0=_gap(t1, t0), d_t2_t1=_gap(t2, t1), d_t3_t2=_gap(t3, t2),
                       d_t4_t3=_gap(t4, t3), d_t4_t2=_gap(t4, t2), total_t4_t0=_gap(t4, t0), result=result)
            self.write_row(row)
            self.wake_t0 = None
            self.last_wake_result = result
        return row

    def write_row(self, row: dict) -> None:
        path = self.cfg.wake_log
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        new = not os.path.exists(path) or os.path.getsize(path) == 0
        with open(path, "a", newline="") as fh:
            w = csv.DictWriter(fh, fieldnames=CSV_FIELDS)
            if new:
                w.writeheader()
            w.writerow(row)
        log.info("wake logged: %s", {k: row[k] for k in ("trigger", "total_t4_t0", "d_t3_t2", "result")})

    # ------------------------------------------------------- idle watch ----

    async def sync_state(self) -> InstanceInfo | None:
        try:
            info = await self.ec2.describe()
        except Exception as exc:
            log.warning("DescribeInstances failed: %s", exc)
            return None
        if not self.cfg.game_host and info.private_ip:
            self.backend = info.private_ip
        self.last_state = info.state
        if info.state != "running":
            if self.ready:
                log.info("instance is %s; marking asleep", info.state)
            self.ready = False
            self.ever_ready = False
            self.last_activity = time.monotonic()
        elif not self.ready and await self.backend_up():
            log.info("found server already running and answering; relaying")
            self.ready = True
            if not self.ever_ready:
                self.ever_ready = True
                self.last_activity = time.monotonic()
        return info

    def housekeeping(self) -> None:
        """Forget stale per-IP history (scanners would otherwise grow it forever) and
        summarize rejections instead of logging each one."""
        now = time.monotonic()
        for ip in [ip for ip, dq in self.ip_recent.items() if not dq or now - dq[-1] > 60]:
            del self.ip_recent[ip]
        if self.rejected:
            log.info("rejected connections since last check: %s", dict(self.rejected))
            self.rejected.clear()

    async def idle_watch(self) -> None:
        while True:
            await asyncio.sleep(self.cfg.check_interval)
            self.housekeeping()
            self.tick_usage()
            await self.refresh_access()
            if self.waking():
                continue
            info = await self.sync_state()
            if info is None or info.state != "running":
                continue
            # The real server's player count is the authority: it only counts players
            # who authenticated with Mojang and passed the whitelist. A raw TCP
            # connection held open by a bot must not keep the instance (and the bill) running.
            online = self.active_players
            if self.ready:
                status = await self.backend_status(timeout=3)
                if status is not None:
                    online = int(status.get("players", {}).get("online", 0))
                    self.remember_status(status)
            hard_cap = self.cfg.max_hours_per_month + self.cfg.hard_over_hours
            if self.hours_this_month() >= hard_cap:
                log.warning("monthly hard cap %.0f h reached; stopping even with %d online", hard_cap, online)
                self.ready = self.ever_ready = False
                await self.stop_server()
                continue
            if online > 0:
                self.last_activity = time.monotonic()
                continue
            limit = self.cfg.idle_minutes if self.ever_ready else self.cfg.setup_grace_minutes
            idle_min = (time.monotonic() - self.last_activity) / 60
            if idle_min >= limit:
                log.info("no players for %.1f min (limit %.1f); stopping instance", idle_min, limit)
                self.ready = False
                self.ever_ready = False
                await self.stop_server()

    async def stop_server(self) -> None:
        try:
            mode = await (self.ec2.stop(hibernate=True) if self.cfg.hibernate else self.ec2.stop())
            self.last_state = "stopping"  # show "going to sleep" right away
            log.info("game server %s", "hibernating" if mode == "hibernate" else "stopping")
        except Exception:
            log.exception("StopInstances failed")

    # ---------------------------------------------------------------- run ----

    async def start(self) -> None:
        await self.sync_state()  # listener restart: ask EC2 for the real state
        await self.refresh_access(force=True)
        self.server = await asyncio.start_server(self.handle_client, self.cfg.listen_host, self.cfg.listen_port)
        log.info("listening on %s:%s for instance %s", self.cfg.listen_host, self.cfg.listen_port, self.cfg.instance_id)

    async def run_forever(self) -> None:
        await self.start()
        watcher = asyncio.create_task(self.idle_watch())
        stop = asyncio.Event()
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGINT, signal.SIGTERM):
            loop.add_signal_handler(sig, stop.set)
        await stop.wait()
        watcher.cancel()
        self.server.close()


def main() -> None:
    logging.basicConfig(level=os.environ.get("LOG_LEVEL", "INFO"),
                        format="%(asctime)s %(levelname)s %(message)s")
    cfg = Config()
    asyncio.run(Listener(cfg, Ec2Controller(cfg.region, cfg.instance_id)).run_forever())


if __name__ == "__main__":
    main()
