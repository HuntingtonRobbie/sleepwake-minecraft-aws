"""Tests for the features adopted from lazymc's ideas: transfer join (hold the player, then hand
them over), ban/whitelist-aware wakes, maintenance mode, the richer sleeping MOTD, and hibernation.

Run:  python -m pytest -q tests
"""

import asyncio
import os
import struct
import time

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import padding

from test_listener import FakeBackend, FakeEc2, make_cfg, wait_for  # noqa: F401  (also sets sys.path)
import mcproto as mc  # noqa: E402
import mojang  # noqa: E402
from listener import DecryptingReader, Ec2Controller, Listener, ago  # noqa: E402

UUID = "0123456789abcdef0123456789abcdef"


def transfer_cfg(tmp_path, port):
    cfg = make_cfg(tmp_path, port, port + 1)
    cfg.verify_accounts = True
    cfg.allowlist = frozenset()
    cfg.transfer_join = True
    cfg.keep_alive_interval = 0.2
    return cfg


async def good_mojang(username, server_id):
    return {"id": UUID, "name": username}


async def encrypted_login(host, port, name, protocol):
    """Act like a real client up to the end of encryption. Returns (reader, writer, encryptor, decryptor)."""
    reader, writer = await asyncio.open_connection(host, port)
    writer.write(mc.build_handshake(protocol, "play.example.com", 25565, 2) + mc.build_login_start(name))
    await writer.drain()
    pid, payload = await mc.read_packet(reader)
    if pid != 0x01:
        return reader, writer, None, None
    _, pos = mc.decode_string(payload, 0)
    n, pos = mc.decode_varint(payload, pos)
    pub = serialization.load_der_public_key(payload[pos:pos + n])
    pos += n
    m, pos = mc.decode_varint(payload, pos)
    token = payload[pos:pos + m]
    secret = os.urandom(16)
    enc_rsa = lambda b: pub.encrypt(b, padding.PKCS1v15())  # noqa: E731
    writer.write(mc.build_packet(0x01, mc.encode_varint(128) + enc_rsa(secret) + mc.encode_varint(128) + enc_rsa(token)))
    await writer.drain()
    encryptor, decryptor = mojang.cfb8(secret)
    return reader, writer, encryptor, decryptor


async def parked_client(host, port, name, protocol=777):
    """Log in, acknowledge, sit in the configuration state; return what the listener sent."""
    reader, writer, enc, dec = await encrypted_login(host, port, name, protocol)
    r = DecryptingReader(reader, dec)
    events = {"keep_alives": 0}
    pid, payload = await asyncio.wait_for(mc.read_packet(r), 5)
    events["login_id"], events["login_payload"] = pid, payload
    writer.write(enc.update(mc.build_packet(mc.LOGIN_ACKNOWLEDGED)))
    writer.write(enc.update(mc.build_packet(0x00, mc.encode_string("en_us"))))  # client information (ignored)
    await writer.drain()
    while True:
        pid, payload = await asyncio.wait_for(mc.read_packet(r), 10)
        if pid == mc.CONFIG_KEEP_ALIVE:
            events["keep_alives"] += 1
            writer.write(enc.update(mc.build_packet(mc.CONFIG_KEEP_ALIVE, payload)))  # answer like a client
            await writer.drain()
            continue
        events["final_id"], events["final_payload"] = pid, payload
        break
    writer.close()
    return events


def test_ago():
    assert ago(5) == "just now"
    assert ago(7 * 60) == "7m ago"
    assert ago(2 * 3600 + 5 * 60) == "2h 5m ago"
    assert ago(3 * 3600) == "3h ago"
    assert ago(3 * 86400 + 10) == "3d ago"


def test_transfer_packets_match_26_3_and_1_21_1():
    # 26.3: profile (UUID, name, no properties) + session UUID; Transfer is 0x0C.
    p = mc.build_login_finished(777, UUID, "Steve", b"\x11" * 16)
    length, pos = mc.decode_varint(p)
    pid, pos = mc.decode_varint(p, pos)
    body = p[pos:]
    assert pid == 0x02 and body[:16] == bytes.fromhex(UUID)
    name, q = mc.decode_string(body, 16)
    assert name == "Steve" and body[q:] == b"\x00" + b"\x11" * 16
    # 1.21.1: no session UUID, strict-error-handling flag instead; Transfer is 0x0B.
    p = mc.build_login_finished(767, UUID, "Steve")
    assert p.endswith(b"Steve\x00\x01")
    assert mc.build_transfer(777, "play.example.com", 25565)[1] == 0x0C
    assert mc.build_transfer(767, "play.example.com", 25565)[1] == 0x0B
    # Configuration disconnect carries an NBT string tag.
    assert mc.build_config_disconnect("bye")[1:] == b"\x02\x08\x00\x03bye"


def test_transfer_join_holds_player_then_transfers(tmp_path):
    async def scenario():
        ec2 = FakeEc2(FakeBackend(26201), boot_delay=0.4, mc_delay=0.6)
        lst = Listener(transfer_cfg(tmp_path, 26200), ec2)
        lst.verifier = good_mojang
        await lst.start()
        watcher = asyncio.create_task(lst.idle_watch())
        try:
            ev = await parked_client("127.0.0.1", 26200, "Steve", 777)
            assert ev["login_id"] == mc.LOGIN_FINISHED and ev["login_payload"][:16] == bytes.fromhex(UUID)
            assert ev["keep_alives"] >= 2           # held with keep-alives while the server booted
            assert ev["final_id"] == 0x0C            # then a Transfer packet...
            host, pos = mc.decode_string(ev["final_payload"], 0)
            port, _ = mc.decode_varint(ev["final_payload"], pos)
            assert (host, port) == ("play.example.com", 25565)  # ...back to the address the player typed
            assert ec2.starts == 1 and lst.ready
        finally:
            watcher.cancel()
            lst.server.close()
            await ec2.backend.stop()

    asyncio.run(scenario())


def test_two_players_wait_on_one_wake_and_old_layout_works(tmp_path):
    async def scenario():
        ec2 = FakeEc2(FakeBackend(26211), boot_delay=0.3, mc_delay=0.5)
        lst = Listener(transfer_cfg(tmp_path, 26210), ec2)
        lst.verifier = good_mojang
        await lst.start()
        try:
            a, b = await asyncio.gather(parked_client("127.0.0.1", 26210, "Alex", 777),
                                        parked_client("127.0.0.1", 26210, "Steve", 767))
            assert a["final_id"] == 0x0C and b["final_id"] == 0x0B
            assert b["login_payload"].endswith(b"Steve\x00\x01")  # 1.21.1 login success layout
            assert ec2.starts == 1
        finally:
            lst.server.close()
            await ec2.backend.stop()

    asyncio.run(scenario())


def test_unsupported_client_version_gets_rejoin_message(tmp_path):
    async def scenario():
        ec2 = FakeEc2(FakeBackend(26221))
        lst = Listener(transfer_cfg(tmp_path, 26220), ec2)
        lst.verifier = good_mojang
        await lst.start()
        try:
            reader, writer, enc, dec = await encrypted_login("127.0.0.1", 26220, "Steve", 770)
            pid, payload = await mc.read_packet(DecryptingReader(reader, dec))
            assert pid == 0x00 and "starting" in mc.decode_string(payload, 0)[0].lower()
            writer.close()
            assert ec2.starts == 1
        finally:
            lst.server.close()
            await ec2.backend.stop()

    asyncio.run(scenario())


def test_failed_wake_disconnects_waiting_player(tmp_path):
    async def scenario():
        ec2 = FakeEc2(FakeBackend(26231), boot_delay=0.2, mc_delay=999)  # Minecraft never comes up
        cfg = transfer_cfg(tmp_path, 26230)
        cfg.mc_ready_timeout = 0.8
        lst = Listener(cfg, ec2)
        lst.verifier = good_mojang
        await lst.start()
        try:
            ev = await parked_client("127.0.0.1", 26230, "Steve", 777)
            assert ev["final_id"] == mc.CONFIG_DISCONNECT and b"could not be started" in ev["final_payload"]
        finally:
            lst.server.close()

    asyncio.run(scenario())


def kick_text(payload):
    import json
    return json.loads(mc.decode_string(payload, 0)[0])["text"]


def test_banned_players_and_ips_cannot_wake(tmp_path):
    async def scenario():
        ec2 = FakeEc2(FakeBackend(26241))
        lst = Listener(transfer_cfg(tmp_path, 26240), ec2)
        lst.verifier = good_mojang
        await lst.start()
        try:
            # Banned by UUID (dashed form, as in banned-players.json) with a reason.
            lst.access.update({"banned_players": [{"uuid": "01234567-89ab-cdef-0123-456789abcdef", "name": "Steve",
                                                   "expires": "forever", "reason": "griefing"}]})
            reader, writer, enc, dec = await encrypted_login("127.0.0.1", 26240, "Steve", 777)
            pid, payload = await mc.read_packet(DecryptingReader(reader, dec))
            assert "banned" in kick_text(payload) and "griefing" in kick_text(payload)
            writer.close()
            # An expired ban doesn't count; whitelist on and not listed does.
            lst.access.update({"banned_players": [{"uuid": UUID, "expires": "2001-01-01 00:00:00 +0000"}],
                               "whitelist_enforced": True, "whitelist": [{"uuid": "ffff", "name": "Other"}]})
            reader, writer, enc, dec = await encrypted_login("127.0.0.1", 26240, "Steve", 777)
            pid, payload = await mc.read_packet(DecryptingReader(reader, dec))
            assert "not whitelisted" in kick_text(payload)
            writer.close()
            # Banned IP: refused before the Mojang check (no encryption at all).
            lst.access.update({"banned_ips": [{"ip": "127.0.0.1", "expires": "forever"}]})
            reader, writer, enc, dec = await encrypted_login("127.0.0.1", 26240, "Steve", 777)
            assert enc is None
            writer.close()
            assert ec2.starts == 0
            # Ops bypass the whitelist (as in vanilla) and wake the server.
            lst.access.update({"whitelist_enforced": True, "whitelist": [], "ops": [{"uuid": UUID, "name": "Steve"}]})
            ev = await parked_client("127.0.0.1", 26240, "Steve", 777)
            assert ev["final_id"] == 0x0C and ec2.starts == 1
        finally:
            lst.server.close()
            await ec2.backend.stop()

    asyncio.run(scenario())


def test_maintenance_mode(tmp_path):
    async def scenario():
        ec2 = FakeEc2(FakeBackend(26251))
        cfg = make_cfg(tmp_path, 26250, 26251)
        cfg.lockout_allow = frozenset({"steve"})
        lst = Listener(cfg, ec2)
        await lst.start()
        try:
            with open(cfg.lockout_file, "w") as fh:
                fh.write("Updating the server, back in 10 minutes.")
            status = await mc.status_ping("127.0.0.1", 26250)
            assert "maintenance" in status["description"]["text"]
            pid, text = await mc.login_attempt("127.0.0.1", 26250, "player2")
            assert "Updating the server" in text and ec2.starts == 0
            pid, text = await mc.login_attempt("127.0.0.1", 26250, "steve")  # allowed: wakes as usual
            assert "starting" in text.lower() and ec2.starts == 1
            os.remove(cfg.lockout_file)
            status = await mc.status_ping("127.0.0.1", 26250)
            assert "maintenance" not in status["description"]["text"]
        finally:
            lst.server.close()
            await ec2.backend.stop()

    asyncio.run(scenario())


def test_sleeping_motd_shows_last_online_and_cached_icon(tmp_path):
    async def scenario():
        ec2 = FakeEc2(FakeBackend(26261))
        cfg = make_cfg(tmp_path, 26260, 26261)
        lst = Listener(cfg, ec2)
        await lst.start()
        try:
            status = await mc.status_ping("127.0.0.1", 26260)
            assert "last online" not in status["description"]["text"] and "favicon" not in status
            lst.remember_status({"favicon": "data:image/png;base64,AAAA", "version": {"name": "Paper 26.3"}})
            lst.state["last_online"] = time.time() - (2 * 3600 + 5 * 60)
            status = await mc.status_ping("127.0.0.1", 26260)
            assert "last online 2h 5m ago" in status["description"]["text"]
            assert status["favicon"] == "data:image/png;base64,AAAA"
            # Survives a listener restart.
            assert Listener(cfg, ec2).state["favicon"] == "data:image/png;base64,AAAA"
            lst.last_state = "stopping"
            status = await mc.status_ping("127.0.0.1", 26260)
            assert "going to sleep" in status["description"]["text"]
        finally:
            lst.server.close()

    asyncio.run(scenario())


def test_hibernate_falls_back_to_normal_stop():
    calls = []

    class FakeClient:
        def stop_instances(self, **kw):
            calls.append(kw)
            if kw.get("Hibernate"):
                raise RuntimeError("UnsupportedHibernationConfiguration")

    ctl = Ec2Controller.__new__(Ec2Controller)
    ctl.instance_id, ctl.client = "i-x", FakeClient()
    assert asyncio.run(ctl.stop(hibernate=True)) == "stop"
    assert calls == [{"InstanceIds": ["i-x"], "Hibernate": True}, {"InstanceIds": ["i-x"]}]
    calls.clear()
    FakeClient.stop_instances = lambda self, **kw: calls.append(kw)
    assert asyncio.run(ctl.stop(hibernate=True)) == "hibernate" and calls == [{"InstanceIds": ["i-x"], "Hibernate": True}]
