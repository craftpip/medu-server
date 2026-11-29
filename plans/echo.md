# MĒDU Echo: stream the desktop's sound to your other devices, with minimal latency

**Status (2026-11-19):** server side implemented (`medu_server/echo.py`, `tests/test_echo.py`, `tests/echo_send.py`); Android receiver built; desktop sender next. **"Wire protocol as implemented"** below is the contract where this plan and the code differ. This file is the shared protocol and the server side. The client plans are:
- desktop: `medu/docs/ECHO-PLAN.md`;
- Android: `medu-android/docs/ECHO-PLAN.md`.

## Who sends and who receives

- **The desktop is the only sender.**
- **Android and other desktops receive.**
- **Not for now:** streaming *out of* Android or macOS. Sending is Linux and Windows desktops only. The protocol stays symmetric, so either can be added later without server changes.

## What it does

A desktop streams **whatever it is playing** (its system audio: a video, a game, a browser tab, any app) live to one or more of the user's other devices. They **play it automatically and immediately**, on a separate low-latency audio channel **mixed over the music**. The music isn't paused, ducked or otherwise changed.

**What it captures (phase 2):**
- **By default:** everything the desktop outputs, MĒDU's own music included. This is "whatever is playing", literally.
- **Option:** "Leave out MĒDU's music".
- **Option:** one app only.

**Later, optional:** "Only on the other devices", which silences the desktop's own speakers while streaming (phase 3). There is no microphone source.

## The latency target

**Target:** about **30–60 ms from mouth to speaker** on the home LAN. That's below what people notice as delay; a phone call is about 150–300 ms.

**Where the time goes, and what this design does about each part:**

| Stage | Typical naive | This design |
| --- | --- | --- |
| Capture buffer | 20–40 ms | **5–10 ms**: desktop cpal input with a small fixed buffer |
| Frame size | 20 ms | **5 ms frames** (240 samples at 48 kHz) |
| Codec delay | Opus 20–26 ms | **None on the LAN**: raw 48 kHz stereo PCM; LAN bandwidth is free |
| Network | TCP/WebSocket via server: Wi-Fi retransmits stall everything behind them for 50–200 ms | **Direct UDP, device to device**: a late packet is skipped, never waited for. No server hop. |
| Packet loss | Retransmit (more delay) | **Redundancy**: every frame is sent twice, the copy 30 ms later in its own packet, so a lost packet (or a Wi-Fi burst of loss) costs nothing; receivers buffer that much only once a copy has had to stand in |
| Jitter buffer | 80 ms fixed | **Adaptive, 5–30 ms**: starts at 1 frame, grows only when packets actually arrive late, shrinks back |
| Wi-Fi power save | Adds 20–100 ms in bursts | **Low-latency Wi-Fi lock** on Android while live; documented for desktop Wi-Fi |
| Output buffer | 40–100 ms (Android deep buffer) | **5–20 ms**: Android low-latency (fast mixer) track at 48 kHz; desktop small cpal buffer |

**What can't be fixed, and the UI says so:**
- **Bluetooth speakers or headphones** add 100–250 ms on their own. The banner shows "Bluetooth adds delay".
- **Some budget Android phones** have no low-latency audio path, and land around 80–120 ms.
- **Across the internet** (not the same LAN): latency follows the network.

## Architecture: server for setup, devices talk directly

```
  sender ──(1) POST /echo, control socket──▶ MĒDU Server ──(2) offer + key──▶ receivers
     ▲                                                                           │
     └────────────(3) UDP audio, direct, encrypted (both sides probe first)──────┘
     fallback when UDP can't connect within 1 s: WebSocket relay through the server
```

- **The server never sits in the audio path on the LAN.** It handles authentication, picking targets, exchanging addresses and handing out keys.
- **The fallback** relay through the server is for when the devices can't reach each other: different networks, Wi-Fi client isolation, or a firewall. The banner then shows "relayed · higher delay".

## Protocol

### 1. Control socket (every MĒDU app, while online)

`GET /backend/v1/echo/socket` (WebSocket).
- **Auth:** the normal `Authorization: MediaBrowser … DeviceId, Token` header. Browsers use `?ApiKey=`.
- **The server keeps** `user → {device → socket}` in memory. A second socket from the same device replaces the first.
- **Keep-alive:** `ping` every 25 s; the server drops a socket after 60 s of silence.
- **Quality is the sender's setting** (PCM, or Opus at 96/160/256 kbit/s; stereo or mono), but a receiver can ask for Opus by listing it first in `codecs`. The server just forwards what each side says; the sender picks per receiver.
- **Unsupported senders:** a client that can't capture says `send: false` in `hello`, and the server rejects its `POST /echo` with `409 {"error": "unsupported_os"}`, so the app shows "not supported on this OS".
- **The client says what it supports** on connect:
  ```json
  {"type":"hello","udp":true,"codecs":["pcm_s16le","opus"],"rates":[48000],"low_latency":true}
  ```

### 2. Setup: four messages, about 10 ms on the LAN

1. **The sender opens a UDP socket** (any port) and calls `POST /backend/v1/echo`:
   ```json
   {"to": ["device-a"] | "all", "kind": "system_audio",
    "candidates": [{"ip": "192.168.1.20", "port": 50123}],
    "format": {"codec": "pcm_s16le", "rate": 48000, "channels": 2, "frame_ms": 5}}
   ```
   - **Candidates:** the sender's LAN addresses. Leave out loopback and link-local addresses, and VPN interfaces unless nothing else is available.
2. **The server creates the stream** with a random 128-bit **stream key** and a 32-bit **stream tag**.
   - **To the sender:** it returns `{stream, key, tag, receivers, offline}`.
   - **To each target:** it sends `echo.offer {stream, key, tag, from, kind, format, candidates}`.
3. **Each receiver** opens its UDP socket and **immediately sends PROBE packets** to the sender's candidates. It also posts `echo.answer {stream, candidates}` on its control socket; the server forwards that to the sender as `echo.answer {stream, device, candidates}`.
4. **The sender also probes** each receiver's candidates. Both sides send first, so stateful firewalls (Linux, Windows, routers) let the replies through.
   - **Once a PROBE arrives** in either direction, the path is up and audio starts flowing to that address.
   - **If no UDP path appears within 1 s,** that receiver opens `WS /backend/v1/echo/{S}/listen` (the relay) instead.

### 3. UDP packet format

Every packet is encrypted with **AES-128-GCM** under the stream key. AES has hardware support on every Android and desktop CPU, and adds microseconds.

```
plain header (12 B, authenticated as associated data):
  u32 tag      stream tag from the server; drop packets that don't match
  u8  type     1 = PROBE, 2 = AUDIO, 3 = PING, 4 = PONG, 5 = BYE,
               6 = AUDIO_REPEAT (the same frame again; a distinct type keeps the GCM nonce unique)
  u8  flags    AUDIO: bit0 = silence (no payload)
  u16 reserved
  u32 seq      per sender, increasing; also the GCM nonce counter (with the type byte)
encrypted body (+16 B tag):
  AUDIO / AUDIO_REPEAT: u32 timestamp (sample index) | frame (5 ms, interleaved L/R)
  PROBE: device_id     PING/PONG: u64 sender clock in µs (for the live latency readout)
```

- **Packet size:** 5 ms of 48 kHz stereo s16 is 960 B, so a packet is **about 1 KB** including the header and GCM tag. That stays under the 1472 B UDP payload of a 1500 MTU, so packets are **never fragmented**. This is why the repeat travels in its own packet instead of riding along.
- **Bandwidth:** 200 frames/s × 2 copies = 400 packets/s, about **3.2 Mbit/s per receiver**. That's easy on Gigabit or 5 GHz Wi-Fi. With 10 receivers on 2.4 GHz Wi-Fi it starts to matter, so the picker warns above 4 receivers.
- **Silence:** only *digital* silence (all samples within ±2 LSB for the whole frame) is sent as a `silence` frame with no payload. This is **not a noise gate**: music has quiet passages, and a gate would cut them. When nothing plays on the desktop, almost no bandwidth is used.
- **Several receivers:** the sender sends a unicast copy to each one (10 targets at most, so 16 Mbit/s at worst). Multicast was rejected: many Wi-Fi access points handle it badly, which would make latency worse.
- **Replay protection:** a receiver keeps the highest `seq` it has seen and drops anything more than 64 packets older.

### 4. Audio format

- **On the LAN:** `pcm_s16le`, 48 kHz, **stereo**, 5 ms frames.
  - **No codec,** so no encoding delay, no CPU cost and no native library.
  - **48 kHz** is the native rate of nearly every phone and PC. Any other rate pushes Android off its low-latency path, and adds a resampler on the desktop.
- **Relay or remote paths:** `opus` in `RESTRICTED_LOWDELAY` mode, with 5 ms frames (about 5 ms of codec delay) at 160 kbit/s stereo. It's used only when both ends listed `opus` in their `hello`.

### 5. Adaptive jitter buffer (both apps)

- **Start** playing after **1 frame** (5 ms).
- **Track lateness:** for each packet, record how late it arrived compared with its timestamp, over a 2 s window.
- **Grow** the target buffer to the 95th percentile of that lateness, plus 1 frame, capped at 30 ms.
- **Shrink** by 1 frame every 2 s of smooth delivery.
- **Adjust smoothly:** stretch or drop samples during silence. Fall back to dropping a single frame with a 1 ms crossfade, so nothing clicks.
- **Missing frame:** use its AUDIO_REPEAT copy if that has arrived. Otherwise repeat the last frame attenuated by 6 dB, then play silence.

### 6. Latency readout

Every 500 ms the sender sends a PING, and receivers answer with a PONG. The sender then shows each receiver's figure, for example "Living-room PC · 38 ms", and the receiver shows its own.

**The figure is:** `RTT/2` + the receiver's current jitter-buffer depth + the output latency the audio API reports (cpal's `StreamInstant`, or Android's `AudioTrack.getTimestamp`), plus the sender's capture latency.

### 7. End

- **The sender ends it** with `BYE` over UDP, three times, plus `DELETE /backend/v1/echo/{S}`. Closing the control socket also ends it.
- **The server ends it** after 5 s without a keep-alive from the sender: the sender pings the server every 2 s while live.
- **On end:** the server sends `echo.end` to the receivers, as a backup for a lost `BYE`.
- **A receiver leaves on its own** by sending `BYE` to the sender.

## Server side (small: setup only, plus the fallback relay)

- **New `medu_server/echo.py`:**
  - the control-socket registry;
  - streams in memory: `{user, sender, targets, key, tag, format, started}`;
  - `POST`/`DELETE`/`GET /backend/v1/echo`, and forwarding `echo.offer`, `echo.answer` and `echo.end`.
- **Relay fallback:** `WS /backend/v1/echo/{S}/send` and `WS /backend/v1/echo/{S}/listen`.
  - Frames are the same packets as UDP, still encrypted, so the server can't hear the audio.
  - The server forwards them with **no buffering**. Each listener has a queue of 8 packets (40 ms); when it's full, the oldest are dropped, so a slow receiver never builds up delay.
  - The sender uses the relay only for receivers that asked for it.
- **Routes:** add the WebSocket routes **before** the catch-all Jellyfin WebSocket proxy in `app.py`.
- **Rules:**
  - same user only;
  - targets must be online on the control socket;
  - at most 2 streams per user, 10 targets and 4 hours;
  - relay senders limited to 256 KB/s.
- **Nothing stored:** audio is never stored or logged, and the server never holds decrypted audio. Keys live only in memory for the stream's lifetime.
- **Capabilities:** add `"live_audio": {"udp": true, "relay": true, "codecs": ["pcm_s16le"]}` to `/backend/v1/capabilities`.
- **Dashboard:** a 🔴 badge per device in "Your devices" while it sends or receives. A browser can't do raw UDP, so the dashboard can only use the relay (WebAudio + `AudioWorklet`). That's a later extra.
- **Test tool:** `tests/echo_send.py` sends a WAV file as a live stream, over UDP or the relay, to drive receivers before any app can send.

## Wire protocol as implemented (server, 2026-11-19)

Where the sections above leave something open, or disagree with the Android receiver, this is what the server does. The Android receiver (`medu-android/.../player/EchoProtocol.kt`, `Echo.kt`) is the reference for packet details.

### Packets (fixed by the Android receiver)

- All integers big-endian; PCM samples little-endian s16.
- Header: `u32 tag | u8 type | u8 flags | u16 0 | u32 seq`, used as the GCM additional data.
- **GCM nonce:** `tag (4) | type (1) | direction (1: 0 = sender, 1 = receiver) | 0 0 | seq (4)`. Each side has its own `seq`, from 0.
- **Bodies:** AUDIO/AUDIO_REPEAT `u32 timestamp | PCM` (silence: flags bit 0, body is only the timestamp). PROBE: the device ID. PING `u64 µs`. PONG `u64 echoed | u16 jitter-buffer ms | u16 output ms`. BYE: empty.
- **Replay window:** per packet type.

### Auth and devices

Every endpoint uses the normal `Authorization: MediaBrowser … DeviceId="…", Token="…"` header (or `?ApiKey=` plus `?DeviceId=` for browsers). The user is resolved through Jellyfin `/Users/Me`, like the REST endpoints. A WebSocket that fails auth gets an HTTP `401`/`403`/`404` instead of the upgrade. Users only ever reach their own devices.

### REST

- `POST /backend/v1/echo` `{to: [device…] (1–10) | "all", kind: "system_audio", candidates: [{ip, port}] (≤16), format: {codec: "pcm_s16le"|"opus", rate: 48000, channels: 1|2, frame_ms: 5 (PCM) or 5|10|20 (Opus), bitrate?}}`
  - `201 {stream, key, tag, receivers, offline, off}`. `key` is 32 hex characters (16 bytes); `tag` a u32 integer. `off`: online targets whose `hello` said `accept: "off"`. They get no offer.
  - Errors are `{error, detail}`: `400 no_device_id`; `409 not_connected` (the sender has no control socket); `409 unsupported_os` (its `hello` said `send: false`); `409 too_many_streams` (2 per user, so at most 2 senders per receiver); `409 no_receivers` (+ `offline`, `off`); `403 not_your_device` (a target that is online under another user); `422` for a bad body.
  - `"all"` means every online device of the user except the sender, capped at 10.
- `DELETE /backend/v1/echo/{stream}`: `204`. Any device of the same user may stop it; others get `404`.
- `GET /backend/v1/echo`: `{streams: [{stream, from, from_name, kind, format, started, targets, answered, relayed}], devices: [{device, name, udp, send, accept, codecs, low_latency}]}`. It never includes keys.

### Control socket `WS /backend/v1/echo/socket`

Client → server:
- `hello {udp, codecs, rates, low_latency, send?, accept?: "auto"|"ask"|"off"}`. `send` defaults to true. A `hello` from a target of a live stream (one that reconnected) gets that stream's `echo.offer` again.
- `ping` → `pong`. **Any message is a keep-alive:** for the socket (dropped with close code `4408` after 60 s of silence) and for the sender's streams (ended after 5 s without one; the sender pings every 2 s).
- `echo.answer {stream, candidates}`, from a target only. Otherwise `error {error: "unknown_stream"|"invalid_candidates", stream}`.
- `echo.end {stream}`, from the sender: the same as `DELETE`.

Server → client:
- `echo.offer {stream, key, tag, from, from_name, kind, format, candidates, relay: true}`
- `echo.answer {stream, device, name, candidates}` (to the sender)
- `echo.relay {stream, device, state: "joined"|"left"}` (to the sender, when a receiver opens or closes the relay)
- `echo.end {stream, reason}` to the targets **and** the sender. Reasons: `sender`, `sender_offline` (the sender's control socket closed), `timeout`, `max_duration` (4 h), `shutdown`.
- A second socket from the same device replaces the first (closed with `4000`); the streams survive.

### Relay

- `WS /backend/v1/echo/{stream}/listen` (targets only): binary frames are **bare packets** both ways, as on UDP. The receiver's PONG and BYE go up the same socket. 8-packet queue; the oldest packets drop first.
- `WS /backend/v1/echo/{stream}/send` (the sender only): binary frames are `u16 n | device ID (n bytes, UTF-8) | packet`.
  - **Sender → server:** `n = 0` sends to every listener, otherwise to that device only.
  - **Server → sender:** a listener's packet, prefixed with its device ID.
  - **Text** `{"type":"listeners","devices":[…]}` on open and on every change.
- **Checks:** packets must carry the stream's tag and be 28–2048 bytes, otherwise they're dropped. Relay frames from the sender count as keep-alives.
- **Rate limit:** 256 KB/s from the sender (1 s burst), 32 KB/s from a listener. Over the limit, the socket is closed with `1008`.
- **Bandwidth note:** PCM with repeats is about 400 KB/s, over the limit. **On the relay the sender sends no AUDIO_REPEAT** (TCP doesn't lose packets), which is about 200 KB/s, and it uses `n = 0` broadcast unless receivers need different codecs.
- A stream's end closes its relay sockets with `1000`.

### Test sender

`tests/echo_send.py` (needs `pip install cryptography`):

```
python tests/echo_send.py --server http://HOST:8097 --user NAME music.wav
python tests/echo_send.py --server http://HOST:8097 --token TOKEN --tone 440 --seconds 30 --to DEVICE_ID
```

Add `--relay` to force the relay, `--ip` to set the announced candidates, and `--loop` to repeat. It prints UDP path-up, relay joins and each receiver's latency (`RTT/2` + buffer + output).

## Privacy and safety

- **Same user only:** only your own devices can send to you.
- **Opt-in on each device:** "Play live audio from my other devices": Automatically (default) / Ask first / Off.
- **Encrypted:** audio is encrypted end to end with a key that exists only for that stream. Nobody else on the LAN, and not the server's relay, can listen.
- **Visible on both ends:** a "🔴 Streaming this computer's sound" indicator on the desktop sender, and a "🔴 Echo from …" banner with mute and leave on every receiver.

## Phases

| Phase | What | Where | Size |
| --- | --- | --- | --- |
| 1 | Control socket, setup/answer/end, relay fallback, WAV test sender, tests | medu-server | ~1 day |
| 1 | Receiver: UDP + probes, AES-GCM, adaptive jitter buffer, low-latency overlay output, banner | desktop + Android | ~1.5 days each |
| 2 | System-audio sender (everything / leave out MĒDU / one app) + latency readout | desktop only | ~1.5 days |
| 3 | "Only on the other devices" (silence local speakers); Opus for relay and remote (desktop encodes, both decode) | desktop (+ Android Opus decode) | ~1 day + ~0.5 day |

## Server tests

- **Setup:** an offer reaches only the targets, with a key and tag; other users' devices are rejected (`403`).
- **Forwarding:** an answer from a receiver reaches the sender, and `echo.end` reaches everyone.
- **Relay:**
  - packets pass through byte-for-byte;
  - a listener that isn't a target is rejected;
  - a slow listener drops packets, and the sender isn't delayed;
  - a sender over the rate limit is closed.
- **Timeout:** the stream ends 5 s after the sender's keep-alives stop.
- **Nothing stored:** keys and audio never reach SQLite or the logs.
