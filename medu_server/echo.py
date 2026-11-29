"""MĒDU Echo: setup and relay for live audio between one user's devices (plans/echo.md).

The server never sits in the audio path on the LAN: it keeps a control socket per
device, creates streams with a per-stream key, forwards offers and answers, and,
when UDP can't connect, relays the still-encrypted packets over WebSockets.

Nothing here is stored: streams, keys and packets live only in memory and are
never logged.
"""

import asyncio
import ipaddress
import json
import logging
import secrets
import struct
import time
import uuid
from collections import deque
from typing import Annotated, Literal
from urllib.parse import unquote

from fastapi import APIRouter, HTTPException, Request, WebSocket
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from .devices import client_info
from .jellyfin import key

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/backend")

DEVICE_ID = r"^[^\x00-\x1f\x7f]{1,256}$"
HEADER = 12          # plain packet header
GCM_TAG = 16
MAX_PACKET = 2048    # a 5 ms PCM frame is ~1 KB; Opus is smaller
MAX_CANDIDATES = 16
MAX_CONTROL_MESSAGE = 16384


def error(status, code, detail, **extra):
    return JSONResponse({"error": code, "detail": detail, **extra}, status_code=status)


def device_of(connection):
    """(device_id, name) from the MediaBrowser header, or ?DeviceId= for browsers."""
    info = client_info(connection.headers)
    if info.get("device_id"):
        return info["device_id"], info.get("name") or info["device_id"]
    query = connection.query_params
    device = (query.get("DeviceId") or query.get("deviceId") or "")[:256]
    if not device or any(ord(c) < 32 or ord(c) == 127 for c in device):
        return None, None
    name = unquote(query.get("Device") or query.get("deviceName") or "")[:128]
    return device, name or device


def candidates(value):
    """Validated [{ip, port}], or None when malformed."""
    if not isinstance(value, list) or len(value) > MAX_CANDIDATES:
        return None
    out = []
    for item in value:
        if not isinstance(item, dict):
            return None
        ip, port = item.get("ip"), item.get("port")
        if not isinstance(ip, str) or not isinstance(port, int) or isinstance(port, bool):
            return None
        try:
            ip = str(ipaddress.ip_address(ip))
        except ValueError:
            return None
        if not 1 <= port <= 65535:
            return None
        out.append({"ip": ip, "port": port})
    return out


class Peer:
    """One WebSocket and its writer: every send goes through a queue, so nothing here
    ever waits on a slow client. With `drop_oldest` the queue keeps the newest packets
    (relay listeners); otherwise an overflowing client is disconnected."""

    def __init__(self, ws, limit, drop_oldest=False):
        self.ws, self.limit, self.drop_oldest = ws, limit, drop_oldest
        self.queue = deque(maxlen=limit if drop_oldest else None)
        self.wake = asyncio.Event()
        self.closing = None
        self.dropped = 0

    def send(self, item):
        if self.closing:
            return
        if len(self.queue) >= self.limit:
            if not self.drop_oldest:
                self.close(1013, "too slow")
                return
            self.dropped += 1
        self.queue.append(item)
        self.wake.set()

    def close(self, code=1000, reason=""):
        if not self.closing:
            self.closing = (code, reason)
            self.wake.set()

    async def run(self):
        try:
            while True:
                await self.wake.wait()
                self.wake.clear()
                while self.queue and not self.closing:
                    item = self.queue.popleft()
                    if isinstance(item, bytes):
                        await self.ws.send_bytes(item)
                    else:
                        await self.ws.send_text(json.dumps(item, separators=(",", ":")))
                if self.closing:
                    await self.ws.close(*self.closing)
                    return
        except Exception:  # The client went away; the reader notices and cleans up.
            return


class Bucket:
    """Token bucket: `rate` bytes per second, up to one second of burst."""

    def __init__(self, rate):
        self.rate, self.tokens, self.at = rate, float(rate), time.monotonic()

    def take(self, n):
        now = time.monotonic()
        self.tokens = min(self.rate, self.tokens + (now - self.at) * self.rate)
        self.at = now
        self.tokens -= n
        return self.tokens >= 0


class Control(Peer):
    def __init__(self, ws, user, device, name):
        super().__init__(ws, limit=256)
        self.user, self.device, self.name = user, device, name
        self.hello = {}
        self.connected = time.time()

    @property
    def accept(self):
        value = self.hello.get("accept")
        return value if value in {"auto", "ask", "off"} else "auto"

    def summary(self):
        h = self.hello
        return {"device": self.device, "name": self.name,
                "udp": bool(h.get("udp", True)), "send": h.get("send") is not False,
                "accept": self.accept, "codecs": h.get("codecs") or ["pcm_s16le"],
                "low_latency": bool(h.get("low_latency", False))}


class Stream:
    def __init__(self, user, sender, sender_name, targets, kind, fmt, cands):
        self.id = uuid.uuid4().hex
        self.user, self.sender, self.sender_name = user, sender, sender_name
        self.targets = list(targets)
        self.kind, self.format, self.candidates = kind, fmt, cands
        self.key = secrets.token_bytes(16)
        self.tag = secrets.randbits(32) or 1
        self.started = time.time()
        self.started_mono = self.alive = time.monotonic()
        self.answered = set()
        self.listeners = {}      # device -> Peer
        self.relay = None        # the sender's relay Peer

    def offer(self):
        return {"type": "echo.offer", "stream": self.id, "key": self.key.hex(), "tag": self.tag,
                "from": self.sender, "from_name": self.sender_name, "kind": self.kind,
                "format": self.format, "candidates": self.candidates, "relay": True}

    def summary(self):
        return {"stream": self.id, "from": self.sender, "from_name": self.sender_name,
                "kind": self.kind, "format": self.format, "started": self.started,
                "targets": self.targets, "answered": sorted(self.answered),
                "relayed": sorted(self.listeners)}

    def ours(self, packet):
        return HEADER + GCM_TAG <= len(packet) <= MAX_PACKET and (
            int.from_bytes(packet[:4], "big") == self.tag)


class Echo:
    """In-memory registry: `user → {device → Control}` and the live streams."""

    socket_timeout = 60.0     # control socket dropped after this long without a message
    sender_timeout = 5.0      # stream ended after this long without a sender keep-alive
    max_duration = 4 * 3600.0
    max_streams = 2           # per user, so at most 2 senders per receiver
    max_targets = 10
    relay_rate = 256 * 1024   # bytes/s from a relay sender
    listener_rate = 32 * 1024  # bytes/s from a relay listener (PONG, BYE)
    listener_queue = 8        # packets, 40 ms of 5 ms frames
    tick = 0.5

    def __init__(self):
        self.sockets: dict[str, dict[str, Control]] = {}
        self.streams: dict[str, Stream] = {}
        self._reaper = None

    # ------------------------------------------------------------ control sockets

    def online(self, user):
        return self.sockets.get(user, {})

    def attach(self, conn):
        devices = self.sockets.setdefault(conn.user, {})
        old = devices.get(conn.device)
        devices[conn.device] = conn
        if old:
            old.close(4000, "replaced")

    def detach(self, conn):
        devices = self.sockets.get(conn.user, {})
        if devices.get(conn.device) is not conn:
            return  # Replaced by a newer socket from the same device: keep its streams.
        del devices[conn.device]
        if not devices:
            self.sockets.pop(conn.user, None)
        for stream in list(self.streams.values()):
            if stream.user == conn.user and stream.sender == conn.device:
                self.end(stream, "sender_offline")

    def send_to(self, user, device, message):
        conn = self.online(user).get(device)
        if conn:
            conn.send(message)
        return conn is not None

    def touch(self, user, device):
        now = time.monotonic()
        for stream in self.streams.values():
            if stream.user == user and stream.sender == device:
                stream.alive = now

    def handle(self, conn, message):
        kind = message.get("type")
        self.touch(conn.user, conn.device)  # Any message is a sender keep-alive.
        if kind == "ping":
            conn.send({"type": "pong"})
        elif kind == "hello":
            conn.hello = {k: message[k] for k in
                          ("udp", "codecs", "rates", "low_latency", "send", "accept")
                          if k in message}
            # A receiver that reconnects mid-stream is offered it again.
            if conn.accept != "off":
                for stream in self.streams.values():
                    if stream.user == conn.user and conn.device in stream.targets:
                        conn.send(stream.offer())
        elif kind == "echo.answer":
            stream = self.streams.get(str(message.get("stream", "")))
            if not stream or stream.user != conn.user or conn.device not in stream.targets:
                conn.send({"type": "error", "error": "unknown_stream",
                           "stream": message.get("stream")})
                return
            cands = candidates(message.get("candidates", []))
            if cands is None:
                conn.send({"type": "error", "error": "invalid_candidates", "stream": stream.id})
                return
            stream.answered.add(conn.device)
            self.send_to(stream.user, stream.sender, {
                "type": "echo.answer", "stream": stream.id, "device": conn.device,
                "name": conn.name, "candidates": cands})
        elif kind == "echo.end":
            stream = self.streams.get(str(message.get("stream", "")))
            if stream and stream.user == conn.user and stream.sender == conn.device:
                self.end(stream, "sender")

    # ------------------------------------------------------------ streams

    def create(self, user, sender, sender_name, targets, kind, fmt, cands):
        stream = Stream(user, sender, sender_name, targets, kind, fmt, cands)
        self.streams[stream.id] = stream
        for device in stream.targets:
            self.send_to(user, device, stream.offer())
        if self._reaper is None or self._reaper.done():
            self._reaper = asyncio.get_running_loop().create_task(self._reap())
        return stream

    def end(self, stream, reason):
        if self.streams.pop(stream.id, None) is None:
            return
        message = {"type": "echo.end", "stream": stream.id, "reason": reason}
        for device in {*stream.targets, stream.sender}:
            self.send_to(stream.user, device, message)
        for peer in stream.listeners.values():
            peer.close(1000, "ended")
        stream.listeners.clear()
        if stream.relay:
            stream.relay.close(1000, "ended")
            stream.relay = None

    async def _reap(self):
        while self.streams:
            await asyncio.sleep(self.tick)
            now = time.monotonic()
            for stream in list(self.streams.values()):
                if now - stream.alive > self.sender_timeout:
                    self.end(stream, "timeout")
                elif now - stream.started_mono > self.max_duration:
                    self.end(stream, "max_duration")

    def close(self):
        for stream in list(self.streams.values()):
            self.end(stream, "shutdown")
        if self._reaper:
            self._reaper.cancel()

    # ------------------------------------------------------------ relay

    def listeners_changed(self, stream, device, state):
        self.send_to(stream.user, stream.sender, {
            "type": "echo.relay", "stream": stream.id, "device": device, "state": state})
        if stream.relay:
            stream.relay.send({"type": "listeners", "devices": sorted(stream.listeners)})

    def from_sender(self, stream, frame):
        """Sender relay frame: u16 length | device id | packet; length 0 = every listener."""
        if len(frame) < 2:
            return False
        n = struct.unpack_from(">H", frame)[0]
        if len(frame) < 2 + n:
            return False
        packet = frame[2 + n:]
        if not stream.ours(packet):
            return False
        if n == 0:
            for peer in stream.listeners.values():
                peer.send(packet)
        else:
            try:
                device = frame[2:2 + n].decode()
            except UnicodeDecodeError:
                return False
            peer = stream.listeners.get(device)
            if peer:
                peer.send(packet)
        return True

    def from_listener(self, stream, device, packet):
        if not stream.ours(packet):
            return False
        if stream.relay:
            name = device.encode()
            stream.relay.send(struct.pack(">H", len(name)) + name + packet)
        return True


def echo_of(connection) -> Echo:
    return connection.app.state.echo


# ---------------------------------------------------------------- REST


class Input(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class Candidate(Input):
    ip: str = Field(max_length=64)
    port: int = Field(ge=1, le=65535)

    @field_validator("ip")
    @classmethod
    def address(cls, value):
        return str(ipaddress.ip_address(value))


class Format(Input):
    codec: Literal["pcm_s16le", "opus"] = "pcm_s16le"
    rate: Literal[48000] = 48000
    channels: Literal[1, 2] = 2
    # PCM is always 5 ms; Opus may use 10 or 20 ms packets (fewer packets for weak Wi-Fi).
    frame_ms: Literal[5, 10, 20] = 5
    bitrate: int | None = Field(default=None, ge=6000, le=510000)

    @model_validator(mode="after")
    def pcm_frames(self):
        if self.codec == "pcm_s16le" and self.frame_ms != 5:
            raise ValueError("PCM frames are 5 ms")
        return self


class Start(Input):
    to: Annotated[list[Annotated[str, Field(pattern=DEVICE_ID)]],
                  Field(min_length=1, max_length=10)] | Literal["all"]
    kind: Literal["system_audio"] = "system_audio"
    candidates: list[Candidate] = Field(default_factory=list, max_length=MAX_CANDIDATES)
    format: Format = Field(default_factory=Format)


@router.get("/v1/echo")
async def echo_status(request: Request):
    """Your live streams (without keys) and which of your devices are on Echo now."""
    user = await request.app.state.jellyfin.identity(request)
    echo = echo_of(request)
    uid = key(user.user_id)
    return {"streams": [s.summary() for s in echo.streams.values() if s.user == uid],
            "devices": [c.summary() for c in echo.online(uid).values()]}


@router.post("/v1/echo", status_code=201)
async def echo_start(request: Request, body: Start):
    user = await request.app.state.jellyfin.identity(request)
    echo = echo_of(request)
    uid = key(user.user_id)
    sender, sender_name = device_of(request)
    if not sender:
        return error(400, "no_device_id", "The Authorization header must carry a DeviceId")
    online = echo.online(uid)
    conn = online.get(sender)
    if conn is None:
        return error(409, "not_connected", "Open the Echo control socket first")
    if conn.hello.get("send") is False:
        return error(409, "unsupported_os", "This device can't send live audio")
    if sum(s.user == uid for s in echo.streams.values()) >= echo.max_streams:
        return error(409, "too_many_streams", "At most 2 live streams at once")
    if body.to == "all":
        wanted = [d for d in online if d != sender]
    else:
        wanted = list(dict.fromkeys(d for d in body.to if d != sender))
        for device in wanted:
            if device not in online and any(device in devices for u, devices in
                                            echo.sockets.items() if u != uid):
                return error(403, "not_your_device", "That device belongs to another user")
    receivers, offline, off = [], [], []
    for device in wanted:
        target = online.get(device)
        if target is None:
            offline.append(device)
        elif target.accept == "off":
            off.append(device)
        else:
            receivers.append(device)
    receivers = receivers[:echo.max_targets]
    if not receivers:
        return error(409, "no_receivers", "None of those devices can receive now",
                     offline=offline, off=off)
    stream = echo.create(uid, sender, sender_name, receivers, body.kind,
                         body.format.model_dump(exclude_none=True),
                         [c.model_dump() for c in body.candidates])
    return {"stream": stream.id, "key": stream.key.hex(), "tag": stream.tag,
            "receivers": receivers, "offline": offline, "off": off}


@router.delete("/v1/echo/{stream_id}", status_code=204)
async def echo_stop(request: Request, stream_id: str):
    user = await request.app.state.jellyfin.identity(request)
    echo = echo_of(request)
    stream = echo.streams.get(stream_id)
    if not stream or stream.user != key(user.user_id):
        raise HTTPException(404, "Unknown stream")
    echo.end(stream, "sender")
    return Response(status_code=204)


# ---------------------------------------------------------------- WebSockets


async def deny(ws, status, code):
    try:
        await ws.send_denial_response(JSONResponse({"error": code}, status_code=status))
    except RuntimeError:  # The server can't send HTTP responses on a WebSocket route.
        await ws.close(code=1008)


async def authenticate(ws):
    """(user key, device, name), or None after refusing the handshake."""
    try:
        user = await ws.app.state.jellyfin.identity(ws)
    except HTTPException as e:
        await deny(ws, e.status_code if e.status_code in {401, 403} else 502, "unauthorized")
        return None
    device, name = device_of(ws)
    if not device:
        await deny(ws, 400, "no_device_id")
        return None
    return key(user.user_id), device, name


async def serve(ws, peer, on_message, idle=None):
    """Run `peer`'s writer and feed incoming frames to `on_message` until either side stops."""
    writer = asyncio.create_task(peer.run())
    try:
        while not writer.done():
            receive = asyncio.ensure_future(ws.receive())
            done, _ = await asyncio.wait({receive, writer}, timeout=idle,
                                         return_when=asyncio.FIRST_COMPLETED)
            if receive not in done:
                receive.cancel()
                if not done:  # Silent for too long.
                    peer.close(4408, "timeout")
                    await asyncio.wait_for(asyncio.shield(writer), 2)
                break
            event = receive.result()
            if event["type"] == "websocket.disconnect":
                break
            if on_message(event.get("bytes"), event.get("text")) is False:
                await asyncio.wait_for(asyncio.shield(writer), 2)
                break
    except Exception:
        pass
    finally:
        writer.cancel()
        await asyncio.gather(writer, return_exceptions=True)


@router.websocket("/v1/echo/socket")
async def echo_socket(ws: WebSocket):
    auth = await authenticate(ws)
    if not auth:
        return
    echo = echo_of(ws)
    await ws.accept()
    conn = Control(ws, *auth)
    echo.attach(conn)

    def message(data, text):
        if text is None:
            return True
        if len(text) > MAX_CONTROL_MESSAGE:
            conn.close(1009, "message too big")
            return False
        try:
            parsed = json.loads(text)
        except ValueError:
            return True
        if isinstance(parsed, dict):
            echo.handle(conn, parsed)
        return True

    try:
        await serve(ws, conn, message, idle=echo.socket_timeout)
    finally:
        echo.detach(conn)


async def relay_stream(ws, stream_id, role):
    auth = await authenticate(ws)
    if not auth:
        return None
    user, device, _ = auth
    stream = echo_of(ws).streams.get(stream_id)
    if not stream or stream.user != user:
        await deny(ws, 404, "unknown_stream")
        return None
    allowed = device == stream.sender if role == "send" else device in stream.targets
    if not allowed:
        await deny(ws, 403, "not_a_" + ("sender" if role == "send" else "target"))
        return None
    return stream, device


@router.websocket("/v1/echo/{stream_id}/listen")
async def echo_listen(ws: WebSocket, stream_id: str):
    found = await relay_stream(ws, stream_id, "listen")
    if not found:
        return
    stream, device = found
    echo = echo_of(ws)
    await ws.accept()
    peer = Peer(ws, limit=echo.listener_queue, drop_oldest=True)
    old = stream.listeners.get(device)
    stream.listeners[device] = peer
    if old:
        old.close(4000, "replaced")
    echo.listeners_changed(stream, device, "joined")
    bucket = Bucket(echo.listener_rate)

    def packet(data, text):
        if data is None:
            return True
        if not bucket.take(len(data)):
            peer.close(1008, "rate limit")
            return False
        echo.from_listener(stream, device, data)
        return True

    try:
        await serve(ws, peer, packet)
    finally:
        if stream.listeners.get(device) is peer:
            del stream.listeners[device]
            if stream.id in echo.streams:
                echo.listeners_changed(stream, device, "left")


@router.websocket("/v1/echo/{stream_id}/send")
async def echo_send(ws: WebSocket, stream_id: str):
    found = await relay_stream(ws, stream_id, "send")
    if not found:
        return
    stream, device = found
    echo = echo_of(ws)
    await ws.accept()
    # The sender's own queue: listener replies (PONG, BYE) are tiny; never block on them.
    peer = Peer(ws, limit=64, drop_oldest=True)
    if stream.relay:
        stream.relay.close(4000, "replaced")
    stream.relay = peer
    peer.send({"type": "listeners", "devices": sorted(stream.listeners)})
    bucket = Bucket(echo.relay_rate)

    def frame(data, text):
        if data is None:
            return True
        if not bucket.take(len(data)):
            peer.close(1008, "rate limit")
            return False
        stream.alive = time.monotonic()
        echo.from_sender(stream, data)
        return True

    try:
        await serve(ws, peer, frame)
    finally:
        if stream.relay is peer:
            stream.relay = None
