"""End-to-end tests for the listener using a fake EC2 and a fake Minecraft backend.

Run:  python -m pytest -q tests
"""

import asyncio
import collections
import csv
import json
import os
import sys
import time

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "listener"))

import mcproto as mc  # noqa: E402
from listener import Config, InstanceInfo, Listener  # noqa: E402


# ------------------------------------------------------------ protocol ----

def test_varint_roundtrip():
    for v in [0, 1, 127, 128, 255, 25565, 2097151, 2147483647, -1, -2147483648]:
        enc = mc.encode_varint(v)
        assert mc.decode_varint(enc)[0] == v
    assert mc.encode_varint(300) == bytes([0xAC, 0x02])
    assert mc.encode_varint(-1) == bytes([0xFF, 0xFF, 0xFF, 0xFF, 0x0F])


def test_handshake_roundtrip():
    pkt = mc.build_handshake(767, "mc.example.com", 25565, 2)
    length, pos = mc.decode_varint(pkt)
    pid, pos = mc.decode_varint(pkt, pos)
    hs = mc.parse_handshake(pkt[pos:])
    assert (pid, hs.protocol, hs.address, hs.port, hs.next_state) == (0, 767, "mc.example.com", 25565, 2)
    assert length == len(pkt) - 1


# ---------------------------------------------------------------- fakes ----

class FakeBackend:
    """Answers status pings with a 'REAL' MOTD and kicks logins with 'hello from real'."""

    def __init__(self, port):
        self.port = port
        self.server = None

    async def handle(self, reader, writer):
        try:
            _, payload = await mc.read_packet(reader)
            hs = mc.parse_handshake(payload)
            if hs.next_state == 1:
                await mc.read_packet(reader)
                writer.write(mc.build_status_response(mc.status_json("Paper", hs.protocol, "REAL", 0)))
                pid, ping = await mc.read_packet(reader)
                writer.write(mc.build_pong(ping))
            else:
                await mc.read_packet(reader)
                writer.write(mc.build_login_disconnect("hello from real"))
            await writer.drain()
        except Exception:
            pass
        finally:
            writer.close()

    async def start(self):
        self.server = await asyncio.start_server(self.handle, "127.0.0.1", self.port)

    async def stop(self):
        if self.server:
            self.server.close()
            await self.server.wait_closed()
            self.server = None


class FakeEc2:
    def __init__(self, backend: FakeBackend, boot_delay=0.3, mc_delay=0.3):
        self.state = "stopped"
        self.backend = backend
        self.boot_delay = boot_delay
        self.mc_delay = mc_delay
        self.starts = 0
        self.stops = 0

    async def describe(self):
        return InstanceInfo(self.state, "127.0.0.1", "c7i-flex.large", time.time() - 120 if self.state == "stopped" else None)

    async def start(self):
        assert self.state == "stopped", f"start called in state {self.state}"
        self.starts += 1
        self.state = "pending"

        async def boot():
            await asyncio.sleep(self.boot_delay)
            self.state = "running"
            await asyncio.sleep(self.mc_delay)
            await self.backend.start()

        asyncio.create_task(boot())

    async def stop(self):
        self.stops += 1
        self.state = "stopping"
        await self.backend.stop()

        async def finish():
            await asyncio.sleep(0.3)
            self.state = "stopped"

        asyncio.create_task(finish())

    async def status_ok(self):
        return self.state == "running"


def make_cfg(tmp_path, port, backend_port):
    os.environ["GAME_INSTANCE_ID"] = "i-test"
    cfg = Config()
    cfg.listen_host = "127.0.0.1"
    cfg.listen_port = port
    cfg.game_host = "127.0.0.1"
    cfg.game_port = backend_port
    cfg.poll_interval = 0.05
    cfg.check_interval = 0.1
    cfg.idle_minutes = 0.6 / 60   # 0.6 s
    cfg.setup_grace_minutes = 0.6 / 60
    cfg.wake_log = str(tmp_path / "wakes.csv")
    cfg.allowlist = frozenset({"trialbot", "player2", "player3", "player4", "steve"})
    cfg.trusted_ips = frozenset()  # tests connect from 127.0.0.1; don't exempt it
    cfg.verify_accounts = False     # the Mojang handshake has its own tests below
    cfg.proxy_protocol = "off"
    cfg.usage_file = str(tmp_path / "usage.json")
    cfg.state_file = str(tmp_path / "state.json")
    cfg.access_cache = str(tmp_path / "access.json")
    cfg.lockout_file = str(tmp_path / "lockout")
    cfg.rtt_log = str(tmp_path / "rtt.csv")
    cfg.transfer_join = False  # the transfer join has its own tests below
    return cfg


async def wait_for(cond, timeout=5.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if cond():
            return
        await asyncio.sleep(0.02)
    raise AssertionError("condition not met in time")


# --------------------------------------------------------------- flow ----

def test_full_sleep_wake_cycle(tmp_path):
    async def scenario():
        backend = FakeBackend(26001)
        ec2 = FakeEc2(backend)
        cfg = make_cfg(tmp_path, 26000, 26001)
        lst = Listener(cfg, ec2)
        await lst.start()
        watcher = asyncio.create_task(lst.idle_watch())
        try:
            # 1. Asleep: listener answers the server-list ping itself.
            status = await mc.status_ping("127.0.0.1", 26000, protocol=767)
            assert "asleep" in status["description"]["text"]
            assert status["version"]["protocol"] == 767

            # 2. Login while asleep: kicked with a "starting" message, instance started.
            pid, text = await mc.login_attempt("127.0.0.1", 26000, "trialbot")
            assert pid == 0x00 and "starting" in json.loads(text)["text"].lower()
            assert ec2.starts == 1

            # 3. A second login during the wake must not call StartInstances again.
            status = await mc.status_ping("127.0.0.1", 26000)
            assert "starting" in status["description"]["text"].lower()
            await mc.login_attempt("127.0.0.1", 26000, "player2")
            assert ec2.starts == 1

            # 4. Wake completes: row logged, connections now relayed to the real server.
            await wait_for(lambda: os.path.exists(cfg.wake_log))
            assert lst.ready
            status = await mc.status_ping("127.0.0.1", 26000)
            assert status["description"]["text"] == "REAL"
            pid, text = await mc.login_attempt("127.0.0.1", 26000, "player3")
            assert json.loads(text)["text"] == "hello from real"

            with open(cfg.wake_log) as fh:
                rows = list(csv.DictReader(fh))
            assert len(rows) == 1
            row = rows[0]
            assert row["trigger"] == "trial" and row["result"] == "ok"
            assert row["prev_state"] == "stopped" and row["stopped_for_s"]
            for col in ("t0", "t1", "t2", "t3", "t4", "total_t4_t0", "d_t2_t1"):
                assert row[col], col
            assert 0.4 < float(row["total_t4_t0"]) < 3

            # 5. Nobody plays: idle watch stops the instance.
            await wait_for(lambda: ec2.stops == 1, timeout=5)
            assert not lst.ready

            # 6. Login while still "stopping": listener waits for stopped, then starts.
            assert ec2.state == "stopping"
            pid, text = await mc.login_attempt("127.0.0.1", 26000, "player4")
            assert "starting" in json.loads(text)["text"].lower()
            await wait_for(lambda: ec2.starts == 2, timeout=5)
            await wait_for(lambda: lst.ready, timeout=5)
        finally:
            watcher.cancel()
            lst.server.close()
            await backend.stop()

    asyncio.run(scenario())


def test_listener_restart_finds_running_server(tmp_path):
    async def scenario():
        backend = FakeBackend(26011)
        await backend.start()
        ec2 = FakeEc2(backend)
        ec2.state = "running"
        cfg = make_cfg(tmp_path, 26010, 26011)
        lst = Listener(cfg, ec2)
        await lst.start()
        try:
            assert lst.ready  # did not assume asleep
            status = await mc.status_ping("127.0.0.1", 26010)
            assert status["description"]["text"] == "REAL"
        finally:
            lst.server.close()
            await backend.stop()

    asyncio.run(scenario())


def test_active_player_blocks_idle_stop(tmp_path):
    """A long-lived relayed connection must keep the server awake."""

    async def scenario():
        hold = asyncio.Event()

        async def slow_backend(reader, writer):
            await hold.wait()
            writer.close()

        backend_server = await asyncio.start_server(slow_backend, "127.0.0.1", 26021)
        backend = FakeBackend(26021)
        ec2 = FakeEc2(backend)
        ec2.state = "running"
        cfg = make_cfg(tmp_path, 26020, 26021)
        lst = Listener(cfg, ec2)
        lst.ready = lst.ever_ready = True
        await lst.start()
        watcher = asyncio.create_task(lst.idle_watch())
        try:
            r, w = await asyncio.open_connection("127.0.0.1", 26020)
            w.write(mc.build_handshake(767, "x", 26020, 2) + mc.build_login_start("steve"))
            await w.drain()
            await wait_for(lambda: lst.active_players == 1)
            await asyncio.sleep(1.5)  # well past the 0.6 s idle limit
            assert ec2.stops == 0
            w.close()
            hold.set()
            await wait_for(lambda: ec2.stops == 1, timeout=5)
        finally:
            watcher.cancel()
            lst.server.close()
            backend_server.close()

    asyncio.run(scenario())


# ------------------------------------------------------- abuse protection ----

def test_unlisted_name_cannot_wake(tmp_path):
    async def scenario():
        backend = FakeBackend(26031)
        ec2 = FakeEc2(backend)
        lst = Listener(make_cfg(tmp_path, 26030, 26031), ec2)
        await lst.start()
        try:
            pid, text = await mc.login_attempt("127.0.0.1", 26030, "RandomScanner")
            assert "not whitelisted" in json.loads(text)["text"]
            await asyncio.sleep(0.2)
            assert ec2.starts == 0 and not lst.waking()
        finally:
            lst.server.close()

    asyncio.run(scenario())


def test_unlisted_name_not_relayed_when_awake(tmp_path):
    async def scenario():
        backend = FakeBackend(26041)
        await backend.start()
        ec2 = FakeEc2(backend)
        ec2.state = "running"
        lst = Listener(make_cfg(tmp_path, 26040, 26041), ec2)
        await lst.start()
        try:
            assert lst.ready
            _, text = await mc.login_attempt("127.0.0.1", 26040, "intruder")
            assert "not whitelisted" in json.loads(text)["text"]
            _, text = await mc.login_attempt("127.0.0.1", 26040, "Steve")  # case-insensitive
            assert json.loads(text)["text"] == "hello from real"
        finally:
            lst.server.close()
            await backend.stop()

    asyncio.run(scenario())


def test_wake_rate_limit(tmp_path):
    async def scenario():
        backend = FakeBackend(26051)
        ec2 = FakeEc2(backend)
        cfg = make_cfg(tmp_path, 26050, 26051)
        cfg.max_wakes_per_hour = 2
        lst = Listener(cfg, ec2)
        lst.wake_times.extend([time.time() - 60, time.time() - 30])  # two wakes already this hour
        await lst.start()
        try:
            _, text = await mc.login_attempt("127.0.0.1", 26050, "steve")
            assert "too many" in json.loads(text)["text"].lower()
            assert ec2.starts == 0
        finally:
            lst.server.close()

    asyncio.run(scenario())


def test_per_ip_connection_rate_limit(tmp_path):
    async def scenario():
        backend = FakeBackend(26061)
        ec2 = FakeEc2(backend)
        cfg = make_cfg(tmp_path, 26060, 26061)
        cfg.per_ip_conns_per_min = 3
        lst = Listener(cfg, ec2)
        await lst.start()
        try:
            for _ in range(3):
                await mc.status_ping("127.0.0.1", 26060)
            try:
                await mc.status_ping("127.0.0.1", 26060, timeout=1)
                raise AssertionError("4th connection in a minute should be dropped")
            except (asyncio.IncompleteReadError, ConnectionError, asyncio.TimeoutError):
                pass
            assert lst.rejected["ip_rate"] == 1
        finally:
            lst.server.close()

    asyncio.run(scenario())


def test_idle_bot_connection_does_not_keep_server_awake(tmp_path):
    """A TCP connection that never logs in to the real server must not block idle stop."""

    async def scenario():
        backend = FakeBackend(26071)
        await backend.start()
        ec2 = FakeEc2(backend)
        ec2.state = "running"
        cfg = make_cfg(tmp_path, 26070, 26071)
        lst = Listener(cfg, ec2)
        await lst.start()
        watcher = asyncio.create_task(lst.idle_watch())
        try:
            lst.active_players = 1  # pretend a relayed socket is held open
            await wait_for(lambda: ec2.stops == 1, timeout=5)  # backend reports 0 online -> stop
        finally:
            watcher.cancel()
            lst.server.close()
            await backend.stop()

    asyncio.run(scenario())


# ------------------------------------------------ Mojang account check ----

import mojang  # noqa: E402
from cryptography.hazmat.primitives import serialization  # noqa: E402
from cryptography.hazmat.primitives.asymmetric import padding  # noqa: E402


async def genuine_login(host, port, name, protocol=767, tamper=False):
    """Act like a real client: answer the Encryption Request, read the encrypted reply."""
    reader, writer = await asyncio.open_connection(host, port)
    writer.write(mc.build_handshake(protocol, host, port, 2) + mc.build_login_start(name))
    await writer.drain()
    pid, payload = await mc.read_packet(reader)
    if pid == 0x00:  # plain disconnect (no encryption requested)
        writer.close()
        return None, json.loads(mc.decode_string(payload, 0)[0])["text"]
    assert pid == 0x01
    _, pos = mc.decode_string(payload, 0)
    n, pos = mc.decode_varint(payload, pos)
    pub_der = payload[pos:pos + n]
    pos += n
    m, pos = mc.decode_varint(payload, pos)
    token = payload[pos:pos + m]
    pos += m
    assert payload[pos:] == (b"\x01" if protocol >= 766 else b"")
    pub = serialization.load_der_public_key(pub_der)
    secret = os.urandom(16)
    enc = lambda b: pub.encrypt(b, padding.PKCS1v15())
    tok = token if not tamper else b"xxxx"
    body = mc.encode_varint(128) + enc(secret) + mc.encode_varint(128) + enc(tok)
    writer.write(mc.build_packet(0x01, body))
    await writer.drain()
    _, dec = mojang.cfb8(secret)
    data = b""
    while True:
        chunk = await reader.read(4096)
        if not chunk:
            break
        data += dec.update(chunk)
    writer.close()
    length, p2 = mc.decode_varint(data, 0)
    pid, p3 = mc.decode_varint(data, p2)
    text = mc.decode_string(data, p3)[0]
    return mojang.server_hash(b"", secret, pub_der), json.loads(text)["text"]


def verify_cfg(tmp_path, port):
    cfg = make_cfg(tmp_path, port, port + 1)
    cfg.verify_accounts = True
    cfg.allowlist = frozenset()  # public server
    return cfg


def test_genuine_account_wakes_server(tmp_path):
    async def scenario():
        ec2 = FakeEc2(FakeBackend(26081))
        lst = Listener(verify_cfg(tmp_path, 26080), ec2)
        seen = {}

        async def fake_mojang(username, server_id):
            seen["args"] = (username, server_id)
            return {"id": "uuid-steve", "name": "Steve"}

        lst.verifier = fake_mojang
        await lst.start()
        try:
            h, text = await genuine_login("127.0.0.1", 26080, "Steve")
            assert "starting" in text.lower()
            assert seen["args"] == ("Steve", h)  # listener computed the same hash as the client
            assert ec2.starts == 1
        finally:
            lst.server.close()
            await ec2.backend.stop()

    asyncio.run(scenario())


def test_fake_account_cannot_wake(tmp_path):
    async def scenario():
        ec2 = FakeEc2(FakeBackend(26091))
        lst = Listener(verify_cfg(tmp_path, 26090), ec2)

        async def mojang_says_no(username, server_id):
            return None  # 204: never authenticated with Mojang

        lst.verifier = mojang_says_no
        await lst.start()
        try:
            _, text = await genuine_login("127.0.0.1", 26090, "BotName")
            assert "could not verify" in text.lower()
            # A client sending the wrong token is refused before Mojang is even asked.
            _, text = await genuine_login("127.0.0.1", 26090, "BotName", tamper=True)
            assert "could not verify" in text.lower()
            # A scanner that never answers the encryption request just times out.
            assert ec2.starts == 0
        finally:
            lst.server.close()

    asyncio.run(scenario())


def test_old_client_told_to_upgrade(tmp_path):
    async def scenario():
        ec2 = FakeEc2(FakeBackend(26101))
        lst = Listener(verify_cfg(tmp_path, 26100), ec2)
        await lst.start()
        try:
            _, text = await genuine_login("127.0.0.1", 26100, "OldTimer", protocol=760)
            assert "1.19.3" in text and ec2.starts == 0
        finally:
            lst.server.close()

    asyncio.run(scenario())


def test_per_account_and_monthly_caps(tmp_path):
    async def scenario():
        ec2 = FakeEc2(FakeBackend(26111))
        cfg = verify_cfg(tmp_path, 26110)
        cfg.per_account_wakes_per_hour = 1
        lst = Listener(cfg, ec2)

        async def ok(username, server_id):
            return {"id": "uuid-" + username, "name": username}

        lst.verifier = ok
        lst.account_wakes["uuid-Steve"] = collections.deque([time.time() - 10])
        await lst.start()
        try:
            _, text = await genuine_login("127.0.0.1", 26110, "Steve")
            assert "too often" in text.lower() and ec2.starts == 0
            lst.usage[lst._month()] = cfg.max_hours_per_month * 3600
            _, text = await genuine_login("127.0.0.1", 26110, "Alex")
            assert "limit for the month" in text.lower() and ec2.starts == 0
        finally:
            lst.server.close()

    asyncio.run(scenario())


# ------------------------------------------------------- PROXY protocol ----

def test_proxy_v2_header_layout():
    h = mc.proxy_v2_header(("203.0.113.7", 50123), ("10.0.0.5", 25565))
    assert h[:12] == b"\r\n\r\n\x00\r\nQUIT\n" and h[12] == 0x21 and h[13] == 0x11
    assert h[14:16] == b"\x00\x0c" and h[16:20] == bytes([203, 0, 113, 7]) and h[20:24] == bytes([10, 0, 0, 5])
    assert int.from_bytes(h[24:26], "big") == 50123
    mapped = mc.proxy_v2_header(("::ffff:203.0.113.7", 1), ("10.0.0.5", 2))
    assert mapped[13] == 0x11
    assert mc.proxy_v2_local()[12:] == b"\x20\x00\x00\x00"


def test_relay_sends_proxy_header_when_backend_expects_it(tmp_path):
    """Backend that requires a PROXY header: listener auto-detects and forwards real IPs."""

    async def scenario():
        got = []

        async def proxy_backend(reader, writer):
            try:
                head = await asyncio.wait_for(reader.readexactly(16), 2)
                if head[:12] != b"\r\n\r\n\x00\r\nQUIT\n":
                    return writer.close()
                await reader.readexactly(int.from_bytes(head[14:16], "big"))
                got.append(head[12])
                _, payload = await mc.read_packet(reader)
                hs = mc.parse_handshake(payload)
                await mc.read_packet(reader)
                if hs.next_state == 1:
                    writer.write(mc.build_status_response(mc.status_json("Paper", hs.protocol, "REAL", 0)))
                else:
                    writer.write(mc.build_login_disconnect("hello from real"))
                await writer.drain()
            except Exception:
                pass
            finally:
                writer.close()

        server = await asyncio.start_server(proxy_backend, "127.0.0.1", 26121)
        ec2 = FakeEc2(FakeBackend(26121))
        ec2.state = "running"
        cfg = make_cfg(tmp_path, 26120, 26121)
        cfg.proxy_protocol = "auto"
        lst = Listener(cfg, ec2)
        lst.proxy_mode = None
        await lst.start()
        try:
            assert lst.ready and lst.proxy_mode is True
            _, text = await mc.login_attempt("127.0.0.1", 26120, "steve")
            assert json.loads(text)["text"] == "hello from real"
            assert 0x21 in got  # PROXY command with the player's address, not just LOCAL
        finally:
            lst.server.close()
            server.close()

    asyncio.run(scenario())


# ------------------------------------------------------ resource pack ----

def test_resource_pack_served_over_http_on_game_port(tmp_path):
    async def scenario():
        pack = tmp_path / "resource-pack.zip"
        pack.write_bytes(b"PK\x03\x04 fake zip bytes")
        ec2 = FakeEc2(FakeBackend(26131))
        cfg = make_cfg(tmp_path, 26130, 26131)
        cfg.resource_pack = str(pack)
        lst = Listener(cfg, ec2)
        await lst.start()

        async def get(path):
            r, w = await asyncio.open_connection("127.0.0.1", 26130)
            w.write(f"GET {path} HTTP/1.1\r\nHost: x\r\nUser-Agent: Minecraft\r\n\r\n".encode())
            await w.drain()
            data = await r.read()
            w.close()
            return data

        try:
            data = await get("/resource-pack.zip?v=1")
            assert data.startswith(b"HTTP/1.1 200") and data.endswith(pack.read_bytes())
            assert (await get("/etc/passwd")).startswith(b"HTTP/1.1 404")
            # Minecraft on the same port still works.
            status = await mc.status_ping("127.0.0.1", 26130)
            assert "asleep" in status["description"]["text"]
            assert ec2.starts == 0
        finally:
            lst.server.close()

    asyncio.run(scenario())


# ------------------------------------------------------------- TCP RTT ----

def test_parse_tcp_info_fields():
    import struct
    import listener as L
    u32 = [0] * 24
    u32[4], u32[15], u32[16], u32[18], u32[23] = 3, 87_500, 4_200, 10, 7   # unacked rtt(us) rttvar cwnd retrans
    buf = bytes(8) + struct.pack("=24I", *u32) + bytes(32) + bytes(8) + struct.pack("=2I", 1234, 81_000)
    info = L.parse_tcp_info(buf)
    assert info == {"unacked": 3, "rtt_ms": 87.5, "rttvar_ms": 4.2, "cwnd": 10, "total_retrans": 7,
                    "notsent_bytes": 1234, "min_rtt_ms": 81.0}
    assert "min_rtt_ms" not in L.parse_tcp_info(buf[:104])  # older kernels: base fields only
    assert L.tcp_rtt(None) is None


def test_rtt_sampler_logs_rows(tmp_path, monkeypatch):
    import listener as L

    class FakeWriter:
        def __init__(self, sock):
            self.sock = sock

        def get_extra_info(self, key):
            return self.sock if key == "socket" else None

    fake = {"client": {"rtt_ms": 120.0, "rttvar_ms": 6.0, "unacked": 1, "cwnd": 10, "total_retrans": 0,
                       "notsent_bytes": 0, "min_rtt_ms": 110.0},
            "backend": {"rtt_ms": 0.3}}
    monkeypatch.setattr(L, "tcp_rtt", lambda sock: fake.get(sock))

    async def scenario():
        cfg = make_cfg(tmp_path, 26130, 26131)
        cfg.rtt_interval = 0.05
        lst = Listener(cfg, FakeEc2(FakeBackend(26131)))
        task = asyncio.create_task(lst.sample_rtt(FakeWriter("client"), FakeWriter("backend"), ("198.51.100.4", 50000)))
        await asyncio.sleep(0.3)
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass

    asyncio.run(scenario())
    rows = list(csv.DictReader(open(tmp_path / "rtt.csv", newline="")))
    assert len(rows) >= 3
    assert rows[0]["client_ip"] == "198.51.100.4" and rows[0]["rtt_ms"] == "120.0"
    assert rows[0]["min_rtt_ms"] == "110.0" and rows[0]["backend_rtt_ms"] == "0.3"
