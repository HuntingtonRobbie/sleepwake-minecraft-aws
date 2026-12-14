"""Verify that a connecting player owns a real Minecraft account BEFORE waking EC2.

This performs the same online-mode handshake a Minecraft server does (written
from scratch from the public protocol description):

  1. listener -> client  Encryption Request (our RSA public key + a random token)
  2. client -> Mojang    "joinServer" with a hash of the shared secret
  3. client -> listener  Encryption Response (secret + token, RSA-encrypted)
  4. listener -> Mojang  sessionserver hasJoined?username=..&serverId=<hash>
     200 + profile JSON = genuine account; 204 = not authenticated

After step 3 the connection is AES-128-CFB8 encrypted with the shared secret,
so the final disconnect message has to be encrypted too.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import urllib.parse
import urllib.request

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms

try:  # newer cryptography moved Minecraft's (old) cipher mode here
    from cryptography.hazmat.decrepit.ciphers.modes import CFB8
except ImportError:  # older versions, e.g. Amazon Linux 2023's package
    from cryptography.hazmat.primitives.ciphers.modes import CFB8

import mcproto as mc

SESSION_URL = "https://sessionserver.mojang.com/session/minecraft/hasJoined"
MIN_PROTOCOL = 761      # 1.19.3: Encryption Response is just (secret, token)
SHOULD_AUTH_FIELD = 766  # 1.20.5: Encryption Request gains a trailing "should authenticate" bool


class AuthError(Exception):
    def __init__(self, reason: str, encryptor=None):
        super().__init__(reason)
        self.reason = reason
        self.encryptor = encryptor  # set once encryption is on: replies must use it


class ServerKey:
    def __init__(self):
        self.private = rsa.generate_private_key(public_exponent=65537, key_size=1024)
        self.public_der = self.private.public_key().public_bytes(
            serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo)

    def decrypt(self, data: bytes) -> bytes:
        return self.private.decrypt(data, padding.PKCS1v15())


def server_hash(server_id: bytes, secret: bytes, public_der: bytes) -> str:
    """Minecraft's non-standard SHA-1 hex digest (two's-complement, may be negative)."""
    n = int.from_bytes(hashlib.sha1(server_id + secret + public_der).digest(), "big", signed=True)
    return format(n, "x") if n >= 0 else "-" + format(-n, "x")


def cfb8(secret: bytes):
    c = Cipher(algorithms.AES(secret), CFB8(secret))
    return c.encryptor(), c.decryptor()


def build_encryption_request(key: ServerKey, token: bytes, protocol: int) -> bytes:
    payload = (mc.encode_string("") + mc.encode_varint(len(key.public_der)) + key.public_der
               + mc.encode_varint(len(token)) + token)
    if protocol >= SHOULD_AUTH_FIELD:
        payload += b"\x01"
    return mc.build_packet(0x01, payload)


def parse_encryption_response(payload: bytes) -> tuple[bytes, bytes]:
    n, pos = mc.decode_varint(payload, 0)
    secret = payload[pos:pos + n]
    pos += n
    m, pos = mc.decode_varint(payload, pos)
    token = payload[pos:pos + m]
    if len(secret) != n or len(token) != m:
        raise mc.ProtocolError("truncated encryption response")
    return secret, token


def _has_joined_blocking(username: str, hash_hex: str) -> dict | None:
    q = urllib.parse.urlencode({"username": username, "serverId": hash_hex})
    req = urllib.request.Request(f"{SESSION_URL}?{q}", headers={"User-Agent": "sleepwake-listener/1.0"})
    with urllib.request.urlopen(req, timeout=8) as resp:
        if resp.status != 200:
            return None
        body = resp.read()
        return json.loads(body) if body else None


async def has_joined(username: str, hash_hex: str) -> dict | None:
    return await asyncio.to_thread(_has_joined_blocking, username, hash_hex)


async def authenticate(reader, writer, key: ServerKey, username: str, protocol: int,
                       verifier=has_joined, timeout: float = 15.0):
    """Run the online-mode handshake. Returns (profile, encryptor, decryptor).

    profile is Mojang's {"id": uuid, "name": ...}. encryptor must be used for
    anything sent afterwards. Raises AuthError if the account is not genuine.
    """
    if protocol < MIN_PROTOCOL:
        raise AuthError("old_client")
    token = os.urandom(4)
    writer.write(build_encryption_request(key, token, protocol))
    await writer.drain()
    pid, payload = await asyncio.wait_for(mc.read_packet(reader), timeout)
    if pid != 0x01:
        raise AuthError(f"unexpected packet {pid:#x}")
    enc_secret, enc_token = parse_encryption_response(payload)
    try:
        secret = key.decrypt(enc_secret)
    except ValueError as exc:
        raise AuthError("decrypt failed") from exc
    if len(secret) != 16:
        raise AuthError("bad secret length")
    # The client switches to encryption right after sending its response, so
    # every reply from here on (including a refusal) must be encrypted.
    encryptor, decryptor = cfb8(secret)
    try:
        token_ok = key.decrypt(enc_token) == token
    except ValueError:
        token_ok = False
    if not token_ok:
        raise AuthError("bad token", encryptor)
    try:
        profile = await asyncio.wait_for(verifier(username, server_hash(b"", secret, key.public_der)), 10)
    except Exception as exc:
        raise AuthError(f"session_error: {exc}", encryptor) from exc
    if not profile or not profile.get("id"):
        raise AuthError("not_authenticated", encryptor)
    return profile, encryptor, decryptor
