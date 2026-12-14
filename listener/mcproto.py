"""Minimal Minecraft Java Edition protocol helpers (written from scratch).

Only what the sleep/wake listener needs:
  * VarInt / String encoding
  * reading one length-prefixed packet from an asyncio stream
  * parsing the handshake and Login Start packets
  * building status-response, pong and login-disconnect packets
  * the transfer join: login finished, configuration keep-alive / transfer / disconnect
  * a small status-ping client used to check whether the real server is up

Packet framing (uncompressed, which is all we ever see before login completes):
    VarInt length | VarInt packet id | payload
"""

from __future__ import annotations

import asyncio
import ipaddress
import json
import struct
from dataclasses import dataclass

MAX_PACKET = 2 * 1024 * 1024  # refuse anything absurd before login


class ProtocolError(Exception):
    pass


# ---------------------------------------------------------------- VarInt ----

def encode_varint(value: int) -> bytes:
    """Encode a signed 32-bit int as a Minecraft VarInt (7 bits per byte)."""
    value &= 0xFFFFFFFF
    out = bytearray()
    while True:
        byte = value & 0x7F
        value >>= 7
        if value:
            out.append(byte | 0x80)
        else:
            out.append(byte)
            return bytes(out)


def decode_varint(buf: bytes, pos: int = 0) -> tuple[int, int]:
    """Decode a VarInt from buf at pos. Returns (value, new_pos)."""
    result = 0
    for i in range(5):
        if pos >= len(buf):
            raise ProtocolError("truncated VarInt")
        byte = buf[pos]
        pos += 1
        result |= (byte & 0x7F) << (7 * i)
        if not byte & 0x80:
            if result & 0x80000000:
                result -= 1 << 32
            return result, pos
    raise ProtocolError("VarInt too long")


async def read_varint(reader: asyncio.StreamReader, raw: bytearray | None = None) -> int:
    """Read a VarInt from a stream. If raw is given, the bytes read are appended to it."""
    result = 0
    for i in range(5):
        b = await reader.readexactly(1)
        if raw is not None:
            raw += b
        result |= (b[0] & 0x7F) << (7 * i)
        if not b[0] & 0x80:
            if result & 0x80000000:
                result -= 1 << 32
            return result
    raise ProtocolError("VarInt too long")


def encode_string(s: str) -> bytes:
    data = s.encode("utf-8")
    return encode_varint(len(data)) + data


def decode_string(buf: bytes, pos: int) -> tuple[str, int]:
    length, pos = decode_varint(buf, pos)
    if length < 0 or pos + length > len(buf):
        raise ProtocolError("bad string length")
    return buf[pos:pos + length].decode("utf-8", errors="replace"), pos + length


# --------------------------------------------------------------- Packets ----

def build_packet(packet_id: int, payload: bytes = b"") -> bytes:
    body = encode_varint(packet_id) + payload
    return encode_varint(len(body)) + body


async def read_packet(reader: asyncio.StreamReader, raw: bytearray | None = None) -> tuple[int, bytes]:
    """Read one uncompressed packet. Returns (packet_id, payload).

    If raw is given, every byte consumed from the stream is appended to it, so the
    caller can replay the exact bytes to the real server when relaying.
    """
    length = await read_varint(reader, raw)
    if length <= 0 or length > MAX_PACKET:
        raise ProtocolError(f"bad packet length {length}")
    body = await reader.readexactly(length)
    if raw is not None:
        raw += body
    packet_id, pos = decode_varint(body, 0)
    return packet_id, body[pos:]


@dataclass
class Handshake:
    protocol: int
    address: str
    port: int
    next_state: int  # 1 = status, 2 = login, 3 = transfer (1.20.5+)


def parse_handshake(payload: bytes) -> Handshake:
    protocol, pos = decode_varint(payload, 0)
    address, pos = decode_string(payload, pos)
    if pos + 2 > len(payload):
        raise ProtocolError("truncated handshake")
    (port,) = struct.unpack_from(">H", payload, pos)
    pos += 2
    next_state, pos = decode_varint(payload, pos)
    return Handshake(protocol, address, port, next_state)


def build_handshake(protocol: int, address: str, port: int, next_state: int) -> bytes:
    payload = encode_varint(protocol) + encode_string(address) + struct.pack(">H", port) + encode_varint(next_state)
    return build_packet(0x00, payload)


def parse_login_start_name(payload: bytes) -> str:
    """First field of Login Start (0x00) is the player name in every modern version."""
    name, _ = decode_string(payload, 0)
    return name


def build_login_start(name: str) -> bytes:
    # Name + a zero UUID. Recent versions expect the UUID; we only ever send this
    # to our own listener, which reads just the name.
    return build_packet(0x00, encode_string(name) + b"\x00" * 16)


def status_json(version_name: str, protocol: int, motd: str, online: int = 0, max_players: int = 10,
                favicon: str | None = None) -> str:
    status = {
        "version": {"name": version_name, "protocol": protocol},
        "players": {"max": max_players, "online": online, "sample": []},
        "description": {"text": motd},
        "enforcesSecureChat": False,
    }
    if favicon and favicon.startswith("data:image/png;base64,"):
        status["favicon"] = favicon  # the real server's icon, cached while it was awake
    return json.dumps(status)


def build_status_response(json_text: str) -> bytes:
    return build_packet(0x00, encode_string(json_text))


def build_pong(payload: bytes) -> bytes:
    return build_packet(0x01, payload)


def build_login_disconnect(message: str) -> bytes:
    # In the login state the reason is still a JSON text component sent as a String.
    return build_packet(0x00, encode_string(json.dumps({"text": message})))


# ---------------------------------------------- Transfer join (park + hand over) ----
#
# Instead of kicking a player while the server boots, finish the login ourselves, keep the
# client waiting in the configuration state with keep-alives (no 30 s client timeout there),
# then send a Transfer packet (1.20.5+) pointing back at our own address. The client reconnects
# on its own and does a full, normal login with the real server.
#
# Packet layouts differ between versions, so only verified protocols are used:
#   777 (26.3): checked against the 26.3 source (ConfigurationProtocols, LoginProtocols,
#               ClientboundLoginFinishedPacket: profile + session UUID; Transfer = 0x0C)
#   766, 767 (1.20.5-1.21.1): login success ends with a strict-error-handling flag; Transfer = 0x0B
# Any other client version gets the old "rejoin in N seconds" message.

LOGIN_FINISHED = 0x02          # clientbound, login state
LOGIN_ACKNOWLEDGED = 0x03      # serverbound, login state -> configuration
CONFIG_DISCONNECT = 0x02       # clientbound, configuration state
CONFIG_KEEP_ALIVE = 0x04       # clientbound and serverbound, configuration state

TRANSFER_PROTOCOLS = {
    766: {"transfer": 0x0B, "strict_flag": True, "session_id": False},
    767: {"transfer": 0x0B, "strict_flag": True, "session_id": False},
    777: {"transfer": 0x0C, "strict_flag": False, "session_id": True},
}


def uuid_bytes(uuid: str) -> bytes:
    raw = bytes.fromhex(uuid.replace("-", ""))
    if len(raw) != 16:
        raise ProtocolError(f"bad UUID {uuid!r}")
    return raw


def build_login_finished(protocol: int, uuid: str, name: str, session_id: bytes = b"") -> bytes:
    """Login Success / Login Finished: UUID, name, no profile properties (+ version-specific tail)."""
    v = TRANSFER_PROTOCOLS[protocol]
    payload = uuid_bytes(uuid) + encode_string(name) + encode_varint(0)
    if v["strict_flag"]:
        payload += b"\x01"
    if v["session_id"]:
        payload += (session_id or bytes(16))[:16].ljust(16, b"\x00")
    return build_packet(LOGIN_FINISHED, payload)


def build_config_keep_alive(n: int) -> bytes:
    return build_packet(CONFIG_KEEP_ALIVE, struct.pack(">q", n))


def build_transfer(protocol: int, host: str, port: int) -> bytes:
    return build_packet(TRANSFER_PROTOCOLS[protocol]["transfer"], encode_string(host) + encode_varint(port))


def build_config_disconnect(message: str) -> bytes:
    """Disconnect in the configuration state: the reason is a network-NBT string tag."""
    raw = message.encode("utf-8")
    return build_packet(CONFIG_DISCONNECT, b"\x08" + struct.pack(">H", len(raw)) + raw)


# ------------------------------------------------------ PROXY protocol v2 ----

_PROXY_SIG = b"\r\n\r\n\x00\r\nQUIT\n"


def proxy_v2_header(src: tuple, dst: tuple) -> bytes:
    """HAProxy PROXY v2 header telling the backend the real client address."""
    try:
        s, d = ipaddress.ip_address(src[0]), ipaddress.ip_address(dst[0])
        if s.version == 6 and s.ipv4_mapped:
            s = s.ipv4_mapped
        if d.version == 6 and d.ipv4_mapped:
            d = d.ipv4_mapped
    except ValueError:
        return proxy_v2_local()
    if s.version == 4 and d.version == 4:
        fam = 0x11  # TCP over IPv4
    elif s.version == 6 and d.version == 6:
        fam = 0x21  # TCP over IPv6
    else:
        return proxy_v2_local()
    body = s.packed + d.packed + struct.pack(">HH", src[1], dst[1])
    return _PROXY_SIG + bytes([0x21, fam]) + struct.pack(">H", len(body)) + body


def proxy_v2_local() -> bytes:
    """PROXY v2 'LOCAL' header: a health check from the proxy itself, no client address."""
    return _PROXY_SIG + bytes([0x20, 0x00]) + b"\x00\x00"


# ----------------------------------------------------- Status ping client ----

async def status_ping(host: str, port: int, timeout: float = 3.0, protocol: int = -1, prefix: bytes = b"") -> dict:
    """Ask a Minecraft server for its status JSON. Raises on failure or timeout.

    prefix is sent first (a PROXY protocol header, when the server expects one).
    """

    async def _do() -> dict:
        reader, writer = await asyncio.open_connection(host, port)
        try:
            writer.write(prefix + build_handshake(protocol, host, port, 1) + build_packet(0x00))
            await writer.drain()
            packet_id, payload = await read_packet(reader)
            if packet_id != 0x00:
                raise ProtocolError(f"unexpected status packet id {packet_id}")
            text, _ = decode_string(payload, 0)
            return json.loads(text)
        finally:
            writer.close()
            try:
                await writer.wait_closed()
            except Exception:
                pass

    return await asyncio.wait_for(_do(), timeout)


async def login_attempt(host: str, port: int, name: str, timeout: float = 10.0, protocol: int = 767) -> tuple[int, str]:
    """Open a login connection and return (packet_id, payload text) of the first reply.

    Used by the trial script to trigger a wake exactly the way a player would.
    """

    async def _do() -> tuple[int, str]:
        reader, writer = await asyncio.open_connection(host, port)
        try:
            writer.write(build_handshake(protocol, host, port, 2) + build_login_start(name))
            await writer.drain()
            packet_id, payload = await read_packet(reader)
            try:
                text, _ = decode_string(payload, 0)
            except ProtocolError:
                text = payload.hex()
            return packet_id, text
        finally:
            writer.close()
            try:
                await writer.wait_closed()
            except Exception:
                pass

    return await asyncio.wait_for(_do(), timeout)
