"""Send a WAV file (or a test tone) to your devices as a live MĒDU Echo stream.

Drives receivers (Android, desktop) before any app can send. It does what the desktop
sender will do (plans/echo.md): control socket, POST /backend/v1/echo, probes and UDP
audio to each receiver that answers, the WebSocket relay for receivers that ask for it,
PING/PONG latency readout, and BYE + DELETE at the end.

    python tests/echo_send.py --server http://your-server:8097 --user me music.wav
    python tests/echo_send.py --server http://localhost:8097 --token TOKEN --tone 440 --to all

Needs `cryptography` (pip install cryptography) plus the server's own dependencies.
The WAV must be 16-bit PCM; other rates are resampled to 48 kHz.
"""

import argparse
import asyncio
import getpass
import json
import socket
import struct
import sys
import time
import uuid
import wave
from urllib.parse import quote

import httpx
import numpy as np
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from websockets.asyncio.client import connect

PROBE, AUDIO, PING, PONG, BYE, AUDIO_REPEAT = 1, 2, 3, 4, 5, 6
RATE, FRAME_MS = 48000, 5
SAMPLES = RATE * FRAME_MS // 1000  # 240 per frame


# ---------------------------------------------------------------- packets


class Cipher:
    """AES-128-GCM packets: 12-byte plain header (the additional data), then the body.

    Nonce: tag | type | direction (0 = from the sender, 1 = from a receiver) | 0 0 | seq.
    All integers big-endian.
    """

    def __init__(self, key: bytes, tag: int, sender: bool = True):
        self.aead, self.tag, self.sender, self.seq = AESGCM(key), tag, sender, 0

    def _nonce(self, kind, sender, seq):
        return struct.pack(">IBBxxI", self.tag, kind, 0 if sender else 1, seq)

    def seal(self, kind, body=b"", flags=0):
        seq, self.seq = self.seq, (self.seq + 1) & 0xFFFFFFFF
        header = struct.pack(">IBBHI", self.tag, kind, flags, 0, seq)
        return header + self.aead.encrypt(self._nonce(kind, self.sender, seq), body, header)

    def open(self, data):
        """(type, flags, seq, body) from the other side, or None."""
        if len(data) < 28:
            return None
        tag, kind, flags, _, seq = struct.unpack_from(">IBBHI", data)
        if tag != self.tag:
            return None
        try:
            body = self.aead.decrypt(self._nonce(kind, not self.sender, seq), data[12:], data[:12])
        except Exception:
            return None
        return kind, flags, seq, body


def silent(frame: np.ndarray) -> bool:
    """Digital silence only (every sample within ±2 LSB): never a noise gate."""
    return frame.size == 0 or int(np.abs(frame.astype(np.int32)).max()) <= 2


def audio_packets(cipher, frame: np.ndarray, timestamp: int):
    """The AUDIO packet and its AUDIO_REPEAT copy for one 5 ms frame."""
    ts = struct.pack(">I", timestamp & 0xFFFFFFFF)
    if silent(frame):
        return cipher.seal(AUDIO, ts, 1), cipher.seal(AUDIO_REPEAT, ts, 1)
    body = ts + frame.astype("<i2").tobytes()
    return cipher.seal(AUDIO, body), cipher.seal(AUDIO_REPEAT, body)


def load_wav(path):
    """(int16 array shaped (frames, channels), channels) at 48 kHz."""
    with wave.open(path, "rb") as w:
        if w.getsampwidth() != 2:
            raise SystemExit("Only 16-bit PCM WAV files are supported")
        channels, rate = w.getnchannels(), w.getframerate()
        data = np.frombuffer(w.readframes(w.getnframes()), dtype="<i2").reshape(-1, channels)
    if channels > 2:
        data, channels = data[:, :2], 2
    if rate != RATE:
        n = int(len(data) * RATE / rate)
        x = np.linspace(0, len(data) - 1, n)
        data = np.stack([np.interp(x, np.arange(len(data)), data[:, c]) for c in
                         range(channels)], axis=1).astype(np.int16)
    return data, channels


def tone(hz, seconds=10.0):
    t = np.arange(int(RATE * seconds)) / RATE
    mono = (np.sin(2 * np.pi * hz * t) * 0.3 * 32767).astype(np.int16)
    return np.stack([mono, mono], axis=1), 2


def lan_addresses(server_host):
    """The address this machine reaches the server from: a good LAN candidate."""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect((socket.gethostbyname(server_host), 9))
            ip = s.getsockname()[0]
        return [] if ip.startswith(("127.", "169.254.")) else [ip]
    except OSError:
        return []


def authorization(device, name, token=None):
    value = (f'MediaBrowser Client="MEDU echo_send", Device="{quote(name)}", '
             f'DeviceId="{device}", Version="1"')
    return value + (f', Token="{token}"' if token else "")


# ---------------------------------------------------------------- the sender


class Receiver:
    def __init__(self, device, name):
        self.device, self.name = device, name
        self.candidates, self.addr, self.relay, self.latency = [], None, False, None


class Sender:
    def __init__(self, server, token, *, device=None, name="echo_send", to="all", ips=None,
                 relay_only=False, quiet=False):
        self.server = server.rstrip("/")
        self.token, self.to, self.relay_only, self.quiet = token, to, relay_only, quiet
        self.device = device or "echo-send-" + uuid.uuid4().hex[:8]
        self.name = name
        host = httpx.URL(self.server).host
        self.ips = ips if ips is not None else lan_addresses(host)
        self.receivers: dict[str, Receiver] = {}
        self.by_addr = {}
        self.stream = self.cipher = None
        self.relay = None
        self.relay_listeners = set()
        self.ended = asyncio.Event()
        self.started = asyncio.Event()
        self.sent = 0

    def log(self, *args):
        if not self.quiet:
            print(*args, file=sys.stderr, flush=True)

    @property
    def auth(self):
        return authorization(self.device, self.name, self.token)

    def ws_url(self, path):
        return self.server.replace("http", "ws", 1) + "/backend/v1/" + path

    # ---- network

    def datagram(self, data, addr):
        opened = self.cipher.open(data) if self.cipher else None
        if not opened:
            return
        kind, _, _, body = opened
        device = self.by_addr.get(addr)
        if kind == PROBE:
            device = body.decode(errors="replace")
            self.by_addr[addr] = device
        r = self.receivers.get(device) if device else None
        if r is None:
            return
        if r.addr is None:
            if self.relay_only:
                return
            r.addr = addr
            self.log(f"UDP path up: {r.name} at {addr[0]}:{addr[1]}")
            self.started.set()
        self.reply(r, kind, body)

    def reply(self, r, kind, body):
        if kind == PONG and len(body) >= 12:
            clock, buffer_ms, output_ms = struct.unpack_from(">QHH", body)
            rtt = (time.monotonic_ns() // 1000 - clock) / 1000
            r.latency = rtt / 2 + buffer_ms + output_ms
            self.log(f"{r.name} · {r.latency:.0f} ms (rtt {rtt:.1f}, buffer {buffer_ms}, "
                     f"output {output_ms}){' · relayed' if r.relay and not r.addr else ''}")
        elif kind == BYE:
            self.log(f"{r.name} left")
            self.receivers.pop(r.device, None)

    async def control(self, ws):
        async for text in ws:
            m = json.loads(text)
            kind = m.get("type")
            if kind == "echo.answer" and m.get("stream") == self.stream:
                r = self.receivers.setdefault(m["device"], Receiver(m["device"], m.get("name")))
                r.name = m.get("name") or m["device"]
                r.candidates = [(c["ip"], c["port"]) for c in m.get("candidates", [])]
                self.log(f"answer from {r.name}: {r.candidates}")
            elif kind == "echo.relay" and m.get("stream") == self.stream:
                r = self.receivers.setdefault(m["device"], Receiver(m["device"], m["device"]))
                r.relay = m["state"] == "joined"
                if r.relay:
                    self.relay_listeners.add(m["device"])
                    self.log(f"{r.name} is on the relay")
                    self.started.set()
                else:
                    self.relay_listeners.discard(m["device"])
            elif kind == "echo.end" and m.get("stream") == self.stream:
                self.log(f"stream ended by the server: {m.get('reason')}")
                self.ended.set()
                return

    async def keepalive(self, ws):
        while True:
            await ws.send('{"type":"ping"}')
            await asyncio.sleep(2)

    async def relay_link(self):
        """Open the sender relay once a receiver joined it; read PONG/BYE from it."""
        while not self.relay_listeners:
            await asyncio.sleep(0.02)
        async with connect(self.ws_url(f"echo/{self.stream}/send"), proxy=None,
                           additional_headers={"Authorization": self.auth}) as ws:
            self.relay = ws
            async for frame in ws:
                if isinstance(frame, str):
                    continue
                n = struct.unpack_from(">H", frame)[0]
                device = frame[2:2 + n].decode()
                opened = self.cipher.open(frame[2 + n:])
                r = self.receivers.get(device)
                if opened and r:
                    self.reply(r, opened[0], opened[3])

    async def probe(self, udp):
        while True:
            packet = self.cipher.seal(PROBE, self.device.encode())
            for r in list(self.receivers.values()):
                if r.addr is None and not self.relay_only:
                    for c in r.candidates:
                        udp.sendto(packet, c)
            await asyncio.sleep(0.02)

    def send(self, udp, packet, relay=True):
        for r in list(self.receivers.values()):
            if r.addr:
                udp.sendto(packet, r.addr)
        if relay and self.relay and self.relay_listeners:
            # Broadcast to every relay listener; TCP doesn't lose packets, so no repeats.
            asyncio.ensure_future(self.relay.send(b"\x00\x00" + packet))

    async def play(self, udp, data, channels, loop=False, wait=3.0):
        try:
            await asyncio.wait_for(self.started.wait(), wait)
        except TimeoutError:
            self.log("no receiver connected yet; sending anyway")
        clock = asyncio.get_running_loop().time
        start, n, ping_at = clock(), 0, 0.0
        frames = len(data) // SAMPLES
        while not self.ended.is_set():
            i = n % frames if loop else n
            if not loop and i >= frames:
                return
            packet, repeat = audio_packets(self.cipher, data[i * SAMPLES:(i + 1) * SAMPLES],
                                           n * SAMPLES)
            self.send(udp, packet)
            self.sent += 1
            await asyncio.sleep(max(0, start + (n + 0.5) * FRAME_MS / 1000 - clock()))
            self.send(udp, repeat, relay=False)
            now = clock()
            if now - ping_at >= 0.5:
                ping_at = now
                self.send(udp, self.cipher.seal(PING, struct.pack(">Q",
                                                                  time.monotonic_ns() // 1000)))
            n += 1
            await asyncio.sleep(max(0, start + n * FRAME_MS / 1000 - clock()))

    async def run(self, data, channels, *, loop=False, wait=3.0):
        loop_ = asyncio.get_running_loop()
        transport, _ = await loop_.create_datagram_endpoint(
            lambda: Protocol(self), local_addr=("0.0.0.0", 0))
        port = transport.get_extra_info("sockname")[1]
        tasks = []
        async with connect(self.ws_url("echo/socket"), proxy=None,
                           additional_headers={"Authorization": self.auth}) as ws:
            await ws.send(json.dumps({"type": "hello", "udp": True, "codecs": ["pcm_s16le"],
                                      "rates": [RATE], "low_latency": True, "send": True,
                                      "accept": "off"}))
            async with httpx.AsyncClient(base_url=self.server, trust_env=False,
                                         headers={"Authorization": self.auth}) as http:
                body = {"to": self.to, "kind": "system_audio",
                        "candidates": [{"ip": ip, "port": port} for ip in self.ips],
                        "format": {"codec": "pcm_s16le", "rate": RATE, "channels": channels,
                                   "frame_ms": FRAME_MS}}
                for _ in range(20):  # The hello must land before the POST.
                    r = await http.post("/backend/v1/echo", json=body)
                    if r.status_code != 409 or r.json().get("error") != "not_connected":
                        break
                    await asyncio.sleep(0.05)
                if r.status_code != 200 and r.status_code != 201:
                    raise SystemExit(f"POST /backend/v1/echo failed: {r.status_code} {r.text}")
                info = r.json()
                self.stream = info["stream"]
                self.cipher = Cipher(bytes.fromhex(info["key"]), info["tag"])
                self.log(f"stream {self.stream} → {info['receivers']}"
                         f" (offline {info['offline']}, off {info['off']})")
                tasks = [asyncio.create_task(c) for c in (
                    self.control(ws), self.keepalive(ws), self.probe(transport),
                    self.relay_link())]
                try:
                    await self.play(transport, data, channels, loop=loop, wait=wait)
                finally:
                    bye = self.cipher.seal(BYE)
                    for _ in range(3):
                        self.send(transport, bye)
                    await asyncio.sleep(0.05)
                    if not self.ended.is_set():
                        await http.delete(f"/backend/v1/echo/{self.stream}")
                    for t in tasks:
                        t.cancel()
                    await asyncio.gather(*tasks, return_exceptions=True)
                    transport.close()


class Protocol(asyncio.DatagramProtocol):
    def __init__(self, sender):
        self.sender = sender

    def datagram_received(self, data, addr):
        self.sender.datagram(data, addr[:2])


def login(server, user, password, device, name):
    r = httpx.post(server.rstrip("/") + "/Users/AuthenticateByName", trust_env=False,
                   json={"Username": user, "Pw": password},
                   headers={"Authorization": authorization(device, name)})
    r.raise_for_status()
    return r.json()["AccessToken"]


def main():
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    p.add_argument("wav", nargs="?", help="16-bit PCM WAV file")
    p.add_argument("--server", required=True, help="MĒDU Server URL, e.g. http://host:8097")
    p.add_argument("--token", help="Jellyfin access token")
    p.add_argument("--user", help="sign in with this Jellyfin user instead of --token")
    p.add_argument("--password", help="password for --user (prompted when left out)")
    p.add_argument("--to", nargs="+", default=["all"], help="target device IDs, or all")
    p.add_argument("--device-id", default=None, help="this sender's DeviceId")
    p.add_argument("--name", default="echo_send", help="shown in the receiver's banner")
    p.add_argument("--ip", action="append", help="candidate IP to announce (repeatable)")
    p.add_argument("--relay", action="store_true", help="don't probe UDP: force the relay")
    p.add_argument("--tone", type=float, help="send a sine tone at this frequency instead")
    p.add_argument("--seconds", type=float, default=10, help="tone length")
    p.add_argument("--loop", action="store_true", help="repeat until Ctrl-C")
    a = p.parse_args()
    if not a.wav and not a.tone:
        p.error("give a WAV file or --tone HZ")
    device = a.device_id or "echo-send-" + uuid.uuid4().hex[:8]
    token = a.token
    if not token:
        if not a.user:
            p.error("give --token or --user")
        token = login(a.server, a.user, a.password or getpass.getpass(), device, a.name)
    data, channels = tone(a.tone, a.seconds) if a.tone else load_wav(a.wav)
    to = "all" if a.to == ["all"] else a.to
    sender = Sender(a.server, token, device=device, name=a.name, to=to, ips=a.ip,
                    relay_only=a.relay)
    try:
        asyncio.run(sender.run(data, channels, loop=a.loop))
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
