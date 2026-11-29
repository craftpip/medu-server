import asyncio
import json
import logging
import socket
import struct
from contextlib import asynccontextmanager

import httpx
import pytest
import uvicorn
from websockets.asyncio.client import connect
from websockets.exceptions import ConnectionClosed, InvalidStatus

from medu_server.app import create_app
from medu_server.config import Settings
from medu_server.echo import Peer, Stream

TOKENS = {"alice-token": "alice", "bob-token": "bob"}


def auth(device, token="alice-token", name=None):
    return {"Authorization": f'MediaBrowser Client="MEDU", Device="{name or device.title()}", '
                             f'DeviceId="{device}", Version="1", Token="{token}"'}


async def jellyfin(request):
    header = request.headers.get("authorization", "")
    user = next((u for t, u in TOKENS.items() if f'Token="{t}"' in header), None)
    if user is None:
        return httpx.Response(401)
    if request.url.path == "/Users/Me":
        return httpx.Response(200, json={"Id": user, "Policy": {"IsAdministrator": False}})
    return httpx.Response(404)


class Server:
    def __init__(self, app, port):
        self.app, self.port = app, port
        self.base = f"http://127.0.0.1:{port}"
        self.echo = app.state.echo
        self.http = httpx.AsyncClient(base_url=self.base, trust_env=False)

    def ws(self, path, device, token="alice-token", name=None):
        return connect(f"ws://127.0.0.1:{self.port}/backend/v1/{path}", proxy=None,
                       additional_headers=auth(device, token, name), open_timeout=5)

    async def device(self, device, token="alice-token", name=None, **hello):
        ws = await self.ws("echo/socket", device, token, name).__aenter__()
        await ws.send(json.dumps({"type": "hello", "udp": True, "codecs": ["pcm_s16le"],
                                  "rates": [48000], "low_latency": True, **hello}))
        async with asyncio.timeout(3):   # Wait until the server has the hello.
            while not getattr(self.echo.online(token.split("-")[0]).get(device), "hello", None):
                await asyncio.sleep(0.01)
        return ws

    async def start(self, device="desk", token="alice-token", **body):
        body = {"to": ["phone"], "kind": "system_audio",
                "candidates": [{"ip": "10.0.0.2", "port": 50123}],
                "format": {"codec": "pcm_s16le", "rate": 48000, "channels": 2,
                           "frame_ms": 5}, **body}
        return await self.http.post("/backend/v1/echo", json=body, headers=auth(device, token))


@asynccontextmanager
async def running(tmp_path):
    app = create_app(Settings(jellyfin_url="http://jellyfin.test",
                              database_path=tmp_path / "catalogue.sqlite3"),
                     transport=httpx.MockTransport(jellyfin))
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    server = uvicorn.Server(uvicorn.Config(app, log_level="error", access_log=False))
    task = asyncio.create_task(server.serve(sockets=[sock]))
    try:
        async with asyncio.timeout(10):
            while not server.started:
                if task.done():
                    task.result()
                await asyncio.sleep(0.01)
        s = Server(app, sock.getsockname()[1])
        yield s
        await s.http.aclose()
    finally:
        server.should_exit = True
        await asyncio.wait_for(task, timeout=10)
        sock.close()


async def recv(ws, timeout=3):
    message = await asyncio.wait_for(ws.recv(), timeout)
    return json.loads(message) if isinstance(message, str) else message


async def expect(ws, kind, timeout=3):
    """The next message of this type, skipping pongs."""
    async with asyncio.timeout(timeout):
        while True:
            m = await recv(ws, timeout)
            if isinstance(m, dict) and m.get("type") == kind:
                return m
            assert not isinstance(m, dict) or m.get("type") == "pong", m


async def silent(ws, wait=0.3):
    """Nothing but pongs arrives."""
    await ws.send('{"type":"ping"}')
    try:
        async with asyncio.timeout(wait):
            while True:
                m = await recv(ws, wait)
                assert m.get("type") == "pong", m
    except TimeoutError:
        pass


async def closed(ws, timeout=3):
    with pytest.raises(ConnectionClosed) as e:
        async with asyncio.timeout(timeout):
            while True:
                await ws.recv()
    return e.value.rcvd.code if e.value.rcvd else None


def packet(tag, body=b"x" * 40, kind=2):
    return struct.pack(">IBBHI", tag, kind, 0, 0, 1) + body


async def test_capability_flag(tmp_path):
    async with running(tmp_path) as s:
        caps = (await s.http.get("/backend/v1/capabilities")).json()
        assert caps["live_audio"] == {"udp": True, "relay": True, "codecs": ["pcm_s16le"]}


async def test_offer_answer_and_end(tmp_path):
    async with running(tmp_path) as s:
        desk = await s.device("desk")
        phone = await s.device("phone")
        tablet = await s.device("tablet")
        bob = await s.device("phone", token="bob-token")

        r = await s.start()
        assert r.status_code == 201, r.text
        info = r.json()
        assert len(info["key"]) == 32 and int(info["key"], 16) >= 0
        assert isinstance(info["tag"], int) and 0 < info["tag"] < 2**32
        assert info["receivers"] == ["phone"] and info["offline"] == [] and info["off"] == []

        offer = await expect(phone, "echo.offer")
        assert offer == {"type": "echo.offer", "stream": info["stream"], "key": info["key"],
                         "tag": info["tag"], "from": "desk", "from_name": "Desk",
                         "kind": "system_audio",
                         "format": {"codec": "pcm_s16le", "rate": 48000, "channels": 2,
                                    "frame_ms": 5},
                         "candidates": [{"ip": "10.0.0.2", "port": 50123}], "relay": True}
        await silent(tablet)
        await silent(bob)

        await phone.send(json.dumps({"type": "echo.answer", "stream": info["stream"],
                                     "candidates": [{"ip": "10.0.0.7", "port": 40000}]}))
        answer = await expect(desk, "echo.answer")
        assert answer == {"type": "echo.answer", "stream": info["stream"], "device": "phone",
                          "name": "Phone", "candidates": [{"ip": "10.0.0.7", "port": 40000}]}

        status = (await s.http.get("/backend/v1/echo", headers=auth("tablet"))).json()
        assert [x["stream"] for x in status["streams"]] == [info["stream"]]
        assert status["streams"][0]["answered"] == ["phone"]
        assert "key" not in json.dumps(status)
        assert {d["device"] for d in status["devices"]} == {"desk", "phone", "tablet"}
        bob_status = (await s.http.get("/backend/v1/echo", headers=auth("x", "bob-token"))).json()
        assert bob_status["streams"] == [] and [d["device"] for d in bob_status["devices"]] == [
            "phone"]

        r = await s.http.delete(f"/backend/v1/echo/{info['stream']}", headers=auth("desk"))
        assert r.status_code == 204
        assert (await expect(phone, "echo.end")) == {
            "type": "echo.end", "stream": info["stream"], "reason": "sender"}
        assert (await expect(desk, "echo.end"))["stream"] == info["stream"]
        await silent(tablet)
        assert (await s.http.get("/backend/v1/echo", headers=auth("desk"))).json()["streams"] == []
        for ws in (desk, phone, tablet, bob):
            await ws.close()


async def test_all_targets_offline_and_turned_off(tmp_path):
    async with running(tmp_path) as s:
        desk = await s.device("desk")
        phone = await s.device("phone")
        tv = await s.device("tv", accept="off")
        r = await s.start(to="all")
        assert r.status_code == 201
        assert r.json()["receivers"] == ["phone"] and r.json()["off"] == ["tv"]
        await expect(phone, "echo.offer")
        await silent(tv)
        await silent(desk)

        r = await s.start(to=["laptop", "tv"])
        assert r.status_code == 409
        assert r.json() == {"error": "no_receivers", "detail": r.json()["detail"],
                            "offline": ["laptop"], "off": ["tv"]}
        for ws in (desk, phone, tv):
            await ws.close()


async def test_sender_rules(tmp_path):
    async with running(tmp_path) as s:
        r = await s.start()
        assert r.status_code == 409 and r.json()["error"] == "not_connected"
        phone = await s.device("phone", send=False)
        r = await s.start("phone", to=["desk"])
        assert r.status_code == 409 and r.json()["error"] == "unsupported_os"
        r = await s.http.post("/backend/v1/echo", json={"to": ["phone"]},
                              headers={"Authorization": 'MediaBrowser Token="alice-token"'})
        assert r.status_code == 400 and r.json()["error"] == "no_device_id"
        r = await s.http.post("/backend/v1/echo", json={"to": ["phone"]}, headers={})
        assert r.status_code == 401
        desk = await s.device("desk")
        r = await s.start(to=[f"d{i}" for i in range(11)])
        assert r.status_code == 422
        r = await s.start(format={"codec": "flac"})
        assert r.status_code == 422
        r = await s.start(format={"codec": "pcm_s16le", "frame_ms": 20})
        assert r.status_code == 422
        r = await s.start(format={"codec": "opus", "frame_ms": 15, "bitrate": 160000})
        assert r.status_code == 422
        r = await s.start(candidates=[{"ip": "not-an-ip", "port": 1}])
        assert r.status_code == 422
        await desk.close()
        await phone.close()


async def test_users_only_reach_their_own_devices(tmp_path):
    async with running(tmp_path) as s:
        desk = await s.device("desk")
        phone = await s.device("phone")
        bob_phone = await s.device("bob-phone", token="bob-token")
        bob_desk = await s.device("bob-desk", token="bob-token")

        r = await s.start(to=["bob-phone"])
        assert r.status_code == 403 and r.json()["error"] == "not_your_device"
        await silent(bob_phone)

        info = (await s.start()).json()
        await expect(phone, "echo.offer")
        # Bob can't answer, stop, list or relay Alice's stream, even knowing its ID.
        await bob_phone.send(json.dumps({"type": "echo.answer", "stream": info["stream"],
                                         "candidates": []}))
        assert (await expect(bob_phone, "error"))["error"] == "unknown_stream"
        await silent(desk)
        r = await s.http.delete(f"/backend/v1/echo/{info['stream']}",
                                headers=auth("bob-desk", "bob-token"))
        assert r.status_code == 404
        for path in ("listen", "send"):
            with pytest.raises(InvalidStatus) as e:
                async with s.ws(f"echo/{info['stream']}/{path}", "bob-phone", "bob-token"):
                    pass
            assert e.value.response.status_code == 404
        # Bob's own stream can't target Alice's devices either.
        r = await s.start("bob-desk", "bob-token", to=["phone"])
        assert r.status_code == 403
        assert info["stream"] in s.echo.streams

        for bad in ({}, auth("x", "wrong-token")):
            with pytest.raises(InvalidStatus) as e:
                async with connect(f"ws://127.0.0.1:{s.port}/backend/v1/echo/socket",
                                   proxy=None, additional_headers=bad):
                    pass
            assert e.value.response.status_code == 401
        for ws in (desk, phone, bob_phone, bob_desk):
            await ws.close()


async def test_answers_only_from_targets(tmp_path):
    async with running(tmp_path) as s:
        desk = await s.device("desk")
        phone = await s.device("phone")
        tablet = await s.device("tablet")
        info = (await s.start()).json()
        await expect(phone, "echo.offer")
        await tablet.send(json.dumps({"type": "echo.answer", "stream": info["stream"],
                                      "candidates": []}))
        assert (await expect(tablet, "error"))["error"] == "unknown_stream"
        await phone.send(json.dumps({"type": "echo.answer", "stream": info["stream"],
                                     "candidates": [{"ip": "x", "port": 1}]}))
        assert (await expect(phone, "error"))["error"] == "invalid_candidates"
        await silent(desk)
        for ws in (desk, phone, tablet):
            await ws.close()


async def test_at_most_two_streams_per_user(tmp_path):
    async with running(tmp_path) as s:
        socks = [await s.device(d) for d in ("desk", "laptop", "pc", "phone")]
        assert (await s.start("desk")).status_code == 201
        assert (await s.start("laptop")).status_code == 201
        r = await s.start("pc")
        assert r.status_code == 409 and r.json()["error"] == "too_many_streams"
        bob = await s.device("bob-desk", token="bob-token")
        bob_phone = await s.device("bob-phone", token="bob-token")
        assert (await s.start("bob-desk", "bob-token", to=["bob-phone"])).status_code == 201
        for ws in (*socks, bob, bob_phone):
            await ws.close()


async def test_relay_forwards_packets_unchanged(tmp_path):
    async with running(tmp_path) as s:
        desk = await s.device("desk")
        phone = await s.device("phone")
        tablet = await s.device("tablet")
        info = (await s.start(to=["phone", "tablet"])).json()
        stream, tag = info["stream"], info["tag"]

        with pytest.raises(InvalidStatus) as e:
            async with s.ws(f"echo/{stream}/listen", "laptop"):
                pass
        assert e.value.response.status_code == 403
        with pytest.raises(InvalidStatus) as e:
            async with s.ws(f"echo/{stream}/send", "phone"):
                pass
        assert e.value.response.status_code == 403
        with pytest.raises(InvalidStatus) as e:
            async with s.ws("echo/nope/listen", "phone"):
                pass
        assert e.value.response.status_code == 404

        async with s.ws(f"echo/{stream}/listen", "phone") as listen:
            joined = await expect(desk, "echo.relay")
            assert joined == {"type": "echo.relay", "stream": stream, "device": "phone",
                              "state": "joined"}
            async with s.ws(f"echo/{stream}/listen", "tablet") as listen2:
                await expect(desk, "echo.relay")
                async with s.ws(f"echo/{stream}/send", "desk") as send:
                    first = await recv(send)
                    assert first == {"type": "listeners", "devices": ["phone", "tablet"]}
                    audio = packet(tag, bytes(range(256)) * 4)
                    await send.send(b"\x00\x00" + audio)          # every listener
                    assert await recv(listen) == audio
                    assert await recv(listen2) == audio
                    only = packet(tag, b"to the phone only" * 3)
                    await send.send(struct.pack(">H", 5) + b"phone" + only)
                    await send.send(b"\x00\x00" + packet(tag ^ 1))  # not this stream: dropped
                    await send.send(b"\x00\x00" + b"short")         # malformed: dropped
                    marker = packet(tag, b"marker" * 8)
                    await send.send(b"\x00\x00" + marker)
                    assert await recv(listen) == only
                    assert await recv(listen) == marker
                    assert await recv(listen2) == marker

                    pong = packet(tag, b"pong" * 10, kind=4)
                    await listen.send(pong)
                    assert await recv(send) == struct.pack(">H", 5) + b"phone" + pong

                    await listen2.close()
                    left = await expect(desk, "echo.relay")
                    assert left["device"] == "tablet" and left["state"] == "left"
                    assert await recv(send) == {"type": "listeners", "devices": ["phone"]}

                    await s.http.delete(f"/backend/v1/echo/{stream}", headers=auth("desk"))
                    assert await closed(listen) == 1000
                    assert await closed(send) == 1000
        for ws in (desk, phone, tablet):
            await ws.close()


async def test_slow_listener_drops_oldest_and_never_blocks_the_sender():
    class Stuck:
        sent = []

        async def send_bytes(self, data):
            await asyncio.Event().wait()   # A receiver that never reads.

    stream = Stream("alice", "desk", "Desk", ["phone"], "system_audio", {}, [])
    peer = Peer(Stuck(), limit=8, drop_oldest=True)
    writer = asyncio.create_task(peer.run())
    from medu_server.echo import Echo

    echo = Echo()
    stream.listeners["phone"] = peer
    packets = [packet(stream.tag, i.to_bytes(4, "big") * 10) for i in range(50)]
    async with asyncio.timeout(0.5):   # Forwarding is synchronous: no waiting on the listener.
        for p in packets:
            assert echo.from_sender(stream, b"\x00\x00" + p)
            await asyncio.sleep(0)
    assert len(peer.queue) == 8
    assert list(peer.queue) == packets[-8:]
    assert peer.dropped >= 41
    writer.cancel()


async def test_relay_rate_limit_closes_the_sender(tmp_path):
    async with running(tmp_path) as s:
        s.echo.relay_rate = 8 * 1024
        desk = await s.device("desk")
        phone = await s.device("phone")
        info = (await s.start()).json()
        async with s.ws(f"echo/{info['stream']}/send", "desk") as send:
            await recv(send)
            with pytest.raises(ConnectionClosed) as e:
                for _ in range(200):
                    await send.send(b"\x00\x00" + packet(info["tag"], b"a" * 1000))
                    await asyncio.sleep(0.001)
                await send.recv()
            assert e.value.rcvd.code == 1008
        await desk.close()
        await phone.close()


async def test_stream_times_out_without_sender_keepalives(tmp_path):
    async with running(tmp_path) as s:
        s.echo.sender_timeout, s.echo.tick = 0.4, 0.05
        desk = await s.device("desk")
        phone = await s.device("phone")
        info = (await s.start()).json()
        await expect(phone, "echo.offer")
        for _ in range(8):   # Keep-alives hold the stream open past the timeout.
            await desk.send('{"type":"ping"}')
            await asyncio.sleep(0.1)
        assert info["stream"] in s.echo.streams
        end = await expect(phone, "echo.end", timeout=2)
        assert end["reason"] == "timeout"
        assert not s.echo.streams
        await desk.close()
        await phone.close()


async def test_closing_the_sender_socket_ends_its_streams(tmp_path):
    async with running(tmp_path) as s:
        desk = await s.device("desk")
        phone = await s.device("phone")
        info = (await s.start()).json()
        await expect(phone, "echo.offer")
        await desk.close()
        end = await expect(phone, "echo.end")
        assert end == {"type": "echo.end", "stream": info["stream"], "reason": "sender_offline"}
        await phone.close()


async def test_replaced_socket_keeps_streams_and_receivers_get_reoffered(tmp_path):
    async with running(tmp_path) as s:
        desk = await s.device("desk")
        phone = await s.device("phone")
        info = (await s.start()).json()
        await expect(phone, "echo.offer")
        desk2 = await s.device("desk")
        assert await closed(desk) == 4000
        assert info["stream"] in s.echo.streams

        await phone.close()
        phone = await s.device("phone")   # The hello brings the offer back.
        assert (await expect(phone, "echo.offer"))["stream"] == info["stream"]
        await desk2.send(json.dumps({"type": "echo.end", "stream": info["stream"]}))
        assert (await expect(phone, "echo.end"))["reason"] == "sender"
        await desk2.close()
        await phone.close()


async def test_silent_control_socket_is_dropped(tmp_path):
    async with running(tmp_path) as s:
        s.echo.socket_timeout = 0.3
        phone = await s.device("phone")
        assert await closed(phone) == 4408
        assert not s.echo.sockets


async def test_keys_and_audio_are_never_stored_or_logged(tmp_path, caplog):
    caplog.set_level(logging.DEBUG)
    async with running(tmp_path) as s:
        desk = await s.device("desk")
        phone = await s.device("phone")
        info = (await s.start()).json()
        secret = b"secret audio frame" * 4
        async with s.ws(f"echo/{info['stream']}/listen", "phone") as listen:
            async with s.ws(f"echo/{info['stream']}/send", "desk") as send:
                await recv(send)
                await send.send(b"\x00\x00" + packet(info["tag"], secret))
                assert secret in await recv(listen)
        await desk.close()
        await phone.close()
    assert info["key"] not in caplog.text and "secret audio" not in caplog.text
    for f in tmp_path.rglob("*"):
        if f.is_file():
            data = f.read_bytes()
            assert bytes.fromhex(info["key"]) not in data and info["key"].encode() not in data
            assert secret not in data


# ---------------------------------------------------------------- the WAV test sender

echo_send = pytest.importorskip("tests.echo_send")


async def fake_receiver(s, relay):
    """What the Android receiver does: answer, probe, and decrypt AUDIO (UDP or relay)."""
    phone = await s.device("phone")
    offer = await expect(phone, "echo.offer")
    cipher = echo_send.Cipher(bytes.fromhex(offer["key"]), offer["tag"], sender=False)
    got = []
    loop = asyncio.get_running_loop()
    done = asyncio.Event()

    def handle(data, reply):
        opened = cipher.open(data)
        assert opened, "every packet decrypts"
        kind, flags, seq, body = opened
        got.append((kind, flags, body))
        if kind == echo_send.PING:
            reply(cipher.seal(echo_send.PONG, body[:8] + struct.pack(">HH", 10, 5)))
        if kind == echo_send.BYE:
            done.set()

    class UDP(asyncio.DatagramProtocol):
        def datagram_received(self, data, addr):
            handle(data, lambda p: self.transport.sendto(p, addr))

        def connection_made(self, transport):
            self.transport = transport

    transport, _ = await loop.create_datagram_endpoint(UDP, local_addr=("127.0.0.1", 0))
    port = transport.get_extra_info("sockname")[1]
    await phone.send(json.dumps({"type": "echo.answer", "stream": offer["stream"],
                                 "candidates": [{"ip": "127.0.0.1", "port": port}]}))
    if relay:
        async with s.ws(f"echo/{offer['stream']}/listen", "phone") as listen:
            async def pump():
                async for frame in listen:
                    handle(frame, lambda p: asyncio.ensure_future(listen.send(p)))
            task = asyncio.create_task(pump())
            await asyncio.wait_for(done.wait(), 10)
            task.cancel()
    else:
        async with asyncio.timeout(10):   # Probe every 20 ms until audio flows, as Android does.
            while not got:
                probe = cipher.seal(echo_send.PROBE, b"phone")
                for c in offer["candidates"]:
                    transport.sendto(probe, (c["ip"], c["port"]))
                await asyncio.sleep(0.02)
            await done.wait()
    transport.close()
    await phone.close()
    return got


@pytest.mark.parametrize("relay", [False, True])
async def test_wav_sender_reaches_a_receiver(tmp_path, relay):
    async with running(tmp_path) as s:
        phone_ready = asyncio.Event()
        orig = s.echo.attach

        def attach(conn):
            orig(conn)
            if conn.device == "phone":
                phone_ready.set()
        s.echo.attach = attach
        receiver = asyncio.create_task(fake_receiver(s, relay))
        await phone_ready.wait()
        await asyncio.sleep(0.1)
        data, channels = echo_send.tone(440, 0.6)
        data[48000 * 3 // 10:] = 0      # the second half is digital silence
        sender = echo_send.Sender(s.base, "alice-token", device="wav", to=["phone"],
                                  ips=["127.0.0.1"], relay_only=relay, quiet=True)
        await asyncio.wait_for(sender.run(data, channels, wait=3), 15)
        got = await asyncio.wait_for(receiver, 10)

    audio = [g for g in got if g[0] == echo_send.AUDIO]
    assert len(audio) >= 100
    loud = [g for g in audio if not g[1] & 1]
    quiet = [g for g in audio if g[1] & 1]
    assert loud and all(len(b) == 4 + 240 * 4 for _, _, b in loud)
    assert quiet and all(len(b) == 4 for _, _, b in quiet)
    repeats = [g for g in got if g[0] == echo_send.AUDIO_REPEAT]
    if relay:
        assert not repeats    # TCP doesn't lose packets: no repeats on the relay
    else:
        assert {b for _, _, b in repeats} <= {b for _, _, b in audio} and repeats
    assert any(g[0] == echo_send.PING for g in got)
    assert sender.receivers["phone"].latency is not None


async def test_opus_offer_with_larger_frames(tmp_path):
    """The desktop's Standard / Data saver tiers: Opus in 10 or 20 ms packets."""
    async with running(tmp_path) as s:
        desk = await s.device("desk", codecs=["pcm_s16le", "opus"])
        phone = await s.device("phone", codecs=["pcm_s16le", "opus"])
        status = (await s.http.get("/backend/v1/echo", headers=auth("desk", "alice-token"))).json()
        assert {d["device"]: d["codecs"] for d in status["devices"]}["phone"] == ["pcm_s16le", "opus"]
        fmt = {"codec": "opus", "rate": 48000, "channels": 2, "frame_ms": 20, "bitrate": 96000}
        r = await s.start(format=fmt)
        assert r.status_code == 201, r.text
        offer = await expect(phone, "echo.offer")
        assert offer["format"] == fmt
        await desk.close()
        await phone.close()
