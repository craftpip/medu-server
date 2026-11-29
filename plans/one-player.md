# One player per account (Spotify Connect model)

Status: spec, 2026-11-19. Shared by the server, the desktop app (`~/space/medu`)
and the Android app (`~/space/medu-android`). It replaces the "pick a device to
control" model of `PARTY-PLAN.md` for what each device *shows* and *controls by
default*. The `/backend/v1/devices*` API and remote control over Jellyfin's
`/socket` stay as they are.

## The rule

**An account has one player at a time: the active device.** Every MĒDU app
signed in to that account shows the active device's playback and controls it
automatically, with nothing to pick.

- If I play a song on my desktop, my phone shows it within about a second ("Playing
  on Desktop"). The phone's play/pause, next, previous, seek bar, volume and
  every play action (album, playlist, track, radio, Play next, Add to queue) now
  control the desktop.
- **Play here:** in the device picker, "This phone · Play here" moves the music
  (queue and position) to this device. It becomes the active device, and every
  other device now follows it.
- **Moving to another device:** picking another device in the picker moves the music there.
- **One at a time:** only one device plays at once. The server already pauses the
  others when one starts (`EXCLUSIVE_PLAYBACK`).

## Server

1. **`active` in `GET /backend/v1/devices`.**
   - **New fields:** a top-level `active_device_id` (string or null), and `active: bool` on each device.
   - **Which device is active:**
     1. The online device that is **playing** (not paused). If several are, take the one that started most recently.
     2. Otherwise, the online device that **most recently played** and still has a now-playing item, paused, within the last 30 minutes.
     3. Otherwise `null`.
   - **Order:** the active device comes first in the list. Today's "current device first" ordering is fine to replace; clients don't depend on it.
2. **Push: `WS /backend/v1/devices/socket`.**
   - **Auth:** the `Authorization: MediaBrowser … Token="…"` header, as for Jellyfin's `/socket`.
   - **On connect** it sends `{"type":"devices", ...the GET body...}`. After that it sends the same message **whenever anything in it changes**, except positions that only moved forward with time.
   - **Change triggers:** a playback report through the gateway (start, progress with a changed paused, track, volume or queue, stop), a command, a transfer, a Capabilities post, and sessions appearing or disappearing.
   - **Polling:** while at least one listener is connected, poll Jellyfin `/Sessions` every 2 s to catch changes that don't pass through the gateway.
   - **Limits:** debounce at 250 ms. Ping every 25 s. Each user only receives their own devices.
   - **Fallback:** clients reconnect with backoff (1, 2, 5, 15, then 30 s). While the socket is down they poll `GET /devices` every 3 s.
3. **Volume and mute:** keep each device's last reported `VolumeLevel` and `IsMuted` (Jellyfin keeps them in `PlayState` only while something is playing) so the list always has `volume` for a controllable device.

4. **Shuffle and repeat on another device.**
   - **New actions:** `POST /devices/command` takes `shuffle` with `{"on": bool}` and `repeat` with `{"mode": "off"|"all"|"one"}`.
   - **What they send:** Jellyfin `GeneralCommand`s: `SetShuffleQueue` with `ShuffleMode` `Shuffle`/`Sorted`, and `SetRepeatMode` with `RepeatNone`/`RepeatAll`/`RepeatOne`.
   - **Device list:** each device gains `shuffle: bool` and `repeat: "off"|"all"|"one"`, from the last report (`ShuffleMode`, `RepeatMode`).
5. **The active device's queue:** `GET /backend/v1/devices/{device_id}/queue?limit=100`.
   - **Response:** `{"device_id", "index", "items": [Jellyfin audio DTOs…]}`.
   - **Source:** the queue the server recorded from that device's reports. Jellyfin itself drops `NowPlayingQueue`.
   - **Window:** it starts 10 tracks before the current one; `index` is the current track's position in `items`.
   - **Freshness:** the `devices` push already changes when the device's queue or track changes, so clients refetch the queue then.

6. **Account state, queue jump, mode transfer, device hygiene** (USER-REQUESTS C+, G2/G7/G8/G11).
   - **`last_state`** (top level of `GET /devices` and every socket push): the active device's
     state; else the most recently updated state any device remembers (online paused,
     online but stopped, or offline) within 7 days; else `null`. Shape:
     `{"device_id", "device_name", "track": {…now_playing.track…}, "position_seconds",
     "paused", "queue_length", "shuffle", "repeat", "updated"}`. Its position and
     `updated` alone moving on do not trigger a push.
   - **`POST /devices/transfer {"to": X}`** without `from` resumes exactly `last_state` on X,
     even when it came from X itself (online but stopped). 409 if X is already the active device.
   - **Transfer carries the modes:** after PlayNow it sends `SetShuffleQueue` (Shuffle) and/or
     `SetRepeatMode` when the source's remembered mode is on; failures are ignored.
   - **Queue indexes:** `GET /devices/{id}/queue` also returns `start` (queue index of
     `items[0]`), `indexes` (queue index of each item; hidden tracks are skipped, so use
     these), `current` (queue index of the current track) and `total`.
   - **`queue_jump`:** `POST /devices/command {"device_id", "action": "queue_jump", "index": N}`
     with a queue index. It sends PlayNow with up to 200 tracks (10 before N) and keeps the full
     recorded queue: when the device reports back exactly that window it is mapped into the
     whole queue. 422 when `index` is missing or outside the queue; 404 if no queue is known.
   - **`DELETE /devices/{id}`** forgets a remembered device: 204; 409 while online; 404 if
     unknown (per user). Offline devices with nothing to resume or last seen over 7 days ago
     are left out of the list.

## Clients (desktop and Android behave the same)

- **State:** `active` is the server's `active_device_id`.
  - **Following:** if it is another online, controllable device, this app **follows** it. The player shows that device's track, artwork, position (moved forward locally between updates), play/pause state and volume, under a "Playing on X" strip or label.
  - **Not following:** if it's null, or it's this device, the app plays locally as before.
- **While following:**
  - transport buttons, media keys, the notification or MPRIS controls, the seek bar and the volume control send `/devices/command` to the active device;
  - every play action sends `play`, `play_next` or `play_last` with the item ids (at most 200) and the start index;
  - radio and mixes send their first batch as `play`; the refill runs only on the device that plays.
- **Local queue:** this device's own paused queue is kept but not shown while following.
- **Queue panel:** while following, it shows **the active device's queue** (`GET /devices/{id}/queue`), as Spotify does. Clicking an entry sends `play` with those ids and that start index. Shuffle and repeat show and set the active device's state.
- **Spotify details to match:**
  - a "Playing on X" bar in the accent colour, and the devices button tinted while following;
  - the picker lists "Current device" first (the one playing), then "Select another device";
  - on Android the hardware volume keys and the notification, lock-screen and media-session controls act on the active device while following;
  - opening the app shows what is playing anywhere at once, from the first `devices` message.
- **Picker:**
  - "This device · Play here" calls `POST /devices/transfer {"to": own_id}`, or `{"to": own_id, "from": active}`;
  - another device calls `transfer {"to": id}`;
  - an offline device with `resume` gets "Continue here", which is a transfer from it to this device.
- **No auto-follow while playing here:** while this device is playing, it doesn't auto-follow another device. If another device starts playing, the server pauses this one, and then it follows.
- **When the active device goes away:** if it goes offline or stops, the app drops back to local and doesn't start playing by itself.
- **Getting updates:** subscribe to `/backend/v1/devices/socket`; poll `GET /devices` every 3 s only while the socket is down.
- **Plain Jellyfin (not a MĒDU Server):** no following; local only.

## Acceptance (live, on `http://your-server:8097`)

1. **Follow and control:** play on the desktop. Within 2 s the phone shows the track and "Playing on <desktop>". Pause, next, seek, volume and tapping an album on the phone all act on the desktop.
2. **Play here:** on the phone, open the picker and choose "Play here". Music continues on the phone at the same position, the desktop stops, and the desktop now shows "Playing on <phone>".
3. **Offline:** stop or kill the active device. The others drop back to local within about 5 s, without auto-playing.
4. **Volume both ways:** desktop → phone volume changes the phone's media volume; phone → desktop changes the desktop's volume, and both UIs show the new level.
