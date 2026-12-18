"""MĒDU Party: see and control every device a user is playing on.

Built on Jellyfin's own session remote control. Clients announce themselves with
`/Sessions/Capabilities/Full` and receive commands over `/socket`; this module adds
what Jellyfin lacks: devices that went offline keep their last queue and position,
playback can move between devices in one call, and (optionally) only one device
plays at a time.
"""

import asyncio
import hashlib
import json
import logging
import re
import time
import uuid
from datetime import datetime, timezone
from urllib.parse import quote, unquote

from fastapi import HTTPException, WebSocketDisconnect

from .jellyfin import ITEM_ID, key

logger = logging.getLogger(__name__)
# One line per Party event (reports that change a device's state, pauses sent by exclusive
# playback, transfers, commands, active-device changes), so a misbehaving device can be traced
# afterwards. Configured with timestamps in `__main__`.
party = logging.getLogger("medu_server.party")

AUTH_PARAM = re.compile(r'(\w+)="([^"]*)"')
TICKS = 10_000_000
QUEUE_LIMIT = 1000      # stored per device
SEND_LIMIT = 200        # item IDs per PlayNow: they travel in the query string
SEND_HISTORY = 10       # already-played tracks kept before the current one
HIDDEN_DEVICES = {"medu-indexer"}
REMEMBER_SECONDS = 30 * 86400
ACTIVE_PAUSED_SECONDS = 30 * 60   # a paused device stays the active one this long
EXTRA_COLUMNS = {"volume": "REAL", "muted": "INTEGER", "started": "REAL", "played": "REAL",
                 "shuffle": "INTEGER", "repeat": "TEXT", "fm": "TEXT"}
QUEUE_HISTORY = 10      # tracks before the current one in GET /devices/{id}/queue
REPEAT = {"RepeatNone": "off", "RepeatAll": "all", "RepeatOne": "one"}
TRUST_REPORT_SECONDS = 30         # our report counts unless Jellyfin saw one this much newer
ACTIVE_HOLD_SECONDS = 5           # the active device stays so this long after it stops
LAST_STATE_SECONDS = 7 * 86400    # `last_state` and offline devices in the list: this recent
# A move between devices, from the request until the device it went to reports playing it: the
# device list shows the moved music there (never what the device played before), a second
# request to the same device joins this one, and neither device pauses the other meanwhile.
# Jellyfin has taken ~10 s to pass a long queue on.
MOVE_SECONDS = 25
UNANSWERED_SECONDS = 10   # music sent to a device that hasn't started it by then goes back
LATE_START_SECONDS = 8    # a device starting the music this soon after it moved away was late
EXCLUSIVE_SETTLE_SECONDS = 0.6    # reports of devices starting together all arrive within this

PLAYSTATE = {"play_pause": "PlayPause", "pause": "Pause", "resume": "Unpause",
             "next": "NextTrack", "previous": "PreviousTrack", "stop": "Stop", "seek": "Seek"}
GENERAL = {"mute": "Mute", "unmute": "Unmute", "toggle_mute": "ToggleMute"}
REPEAT_COMMAND = {mode: name for name, mode in REPEAT.items()}
PLAY = {"play": "PlayNow", "play_next": "PlayNext", "play_last": "PlayLast"}


def short(value):
    """A device or item id, shortened for the log."""
    return str(value)[:8] if value else "-"


def described(session):
    """A Jellyfin session as the log shows it: name (id prefix)."""
    return f"{session.get('DeviceName') or '?'} ({short(session.get('DeviceId'))})"


def client_info(headers):
    """Device fields from a MediaBrowser authorization header; {} when absent."""
    for name in ("authorization", "x-emby-authorization"):
        value = headers.get(name) or ""
        if value.split(" ", 1)[0].lower() in {"mediabrowser", "emby"}:
            fields = {k: unquote(v) for k, v in AUTH_PARAM.findall(value)}
            if fields.get("DeviceId"):
                return {"device_id": fields["DeviceId"][:256],
                        "name": fields.get("Device", "")[:128],
                        "client": fields.get("Client", "")[:128]}
    return {}


def jellyfin_time(value):
    """Epoch seconds from Jellyfin's 7-digit-fraction ISO dates; None when unparsable."""
    if not isinstance(value, str) or not value:
        return None
    text = re.sub(r"(\.\d{6})\d+", r"\1", value.replace("Z", "+00:00"))
    try:
        moment = datetime.fromisoformat(text)
    except ValueError:
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.timestamp()


def ticks(value):
    try:
        return max(0.0, float(value or 0) / TICKS)
    except (TypeError, ValueError):
        return 0.0


def queue_ids(entries):
    ids = []
    for entry in entries if isinstance(entries, list) else []:
        value = entry.get("Id") if isinstance(entry, dict) else None
        if isinstance(value, str) and ITEM_ID.fullmatch(value):
            ids.append(value)
    return ids[:QUEUE_LIMIT]


def queue_index(entries, ids, item_id, playlist_item_id):
    if playlist_item_id and isinstance(entries, list):
        for index, entry in enumerate(entries[:len(ids)]):
            # Only where that entry is this song: Jellyfin keeps a queue reported earlier while
            # newer reports leave it out, so the same entry id may name a song from the old
            # queue (2026-12-17 17:58:41 moved "We Like to Party" while "Da Funk" played).
            if (isinstance(entry, dict) and entry.get("PlaylistItemId") == playlist_item_id
                    and key(ids[index]) == key(item_id)):
                return index
    return next((i for i, value in enumerate(ids) if key(value) == key(item_id)), None)


def follow(ids, previous, item_id):
    """Where `item_id` is in a known queue: the previous place or the next one if it is
    there (a queue may hold a track twice), else its first occurrence."""
    if isinstance(previous, int):
        for index in (previous, previous + 1):
            if 0 <= index < len(ids) and key(ids[index]) == key(item_id):
                return index
    return next((i for i, value in enumerate(ids) if key(value) == key(item_id)), 0)


def window_of(ids, index):
    """The slice of a queue sent in one PlayNow: up to 10 played tracks, then the rest."""
    start = max(0, index - SEND_HISTORY)
    return start, ids[start:start + SEND_LIMIT]


def volume_level(value):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return value if 0 <= value <= 100 else None


TUNE_SECONDS = 60


def tune_request(memory, now):
    """A station this device has been asked to tune in to, while the request is fresh."""
    tune = memory.get("tune")
    return tune if tune and now - tune["at"] < TUNE_SECONDS else None


def move_position(move, now):
    """Where the music of a move has got to: it plays on from where it left, unless it was
    paused on its way (`held`)."""
    held = move.get("held")
    return held if held is not None else move["position"] + max(0.0, now - move["at"])


def kept_station(row, item_id):
    """The station a device's stored state belongs to (it was on air there), or None."""
    if not row or not row.get("fm") or key(row["item_id"]) != key(item_id):
        return None
    return json.loads(row["fm"])


def fm_station(data):
    """The FM station a MĒDU app reports it is tuned to: `{"Id", "Name", "Frequency"}`."""
    if not isinstance(data, dict) or not isinstance(data.get("Id"), str) or not data["Id"]:
        return None
    text = lambda name: str(data.get(name) or "")[:80]
    return {"id": data["Id"][:64], "name": text("Name"), "frequency": text("Frequency")}


def shuffle_mode(data):
    """Shuffle on/off from a report or PlayState: `ShuffleMode` or newer `PlaybackOrder`."""
    for name in ("ShuffleMode", "PlaybackOrder"):
        value = data.get(name)
        if value in {"Shuffle", "Sorted", "Default"}:
            return value == "Shuffle"
    return None


def repeat_mode(data):
    return REPEAT.get(data.get("RepeatMode"))


def image_id(item):
    """The item whose Primary image shows this track: its own cover, else its album's."""
    if (item.get("ImageTags") or {}).get("Primary"):
        return item.get("Id")
    if item.get("AlbumPrimaryImageTag") and item.get("AlbumId"):
        return item.get("AlbumId")
    return item.get("Id")


def image_tag(item):
    """The tag of the image `image_id` names (clients put it in the URL so a changed cover refreshes)."""
    own = (item.get("ImageTags") or {}).get("Primary")
    if own:
        return own
    if item.get("AlbumPrimaryImageTag") and item.get("AlbumId"):
        return item.get("AlbumPrimaryImageTag")
    return None


def track(item):
    return {"id": item.get("Id"), "name": item.get("Name"),
            "artists": item.get("Artists") or ([item["AlbumArtist"]] if item.get("AlbumArtist")
                                               else []),
            "album": item.get("Album"), "album_id": item.get("AlbumId"),
            "image_id": image_id(item), "image_tag": image_tag(item),
            "duration_seconds": ticks(item.get("RunTimeTicks")) or None}


def one_per_device(sessions):
    """One session per device. Jellyfin can keep two for one device (an old one it hasn't
    dropped yet beside the live one); taken both, the device seemed to start and stop on each
    pass and the active device flipped back and forth. The one that is playing (or holds
    something), can be controlled and was active last is the device."""
    best = {}
    for s in sessions:
        rank = (bool(s.get("NowPlayingItem")) and not (s.get("PlayState") or {}).get("IsPaused"),
                bool(s.get("NowPlayingItem")), bool(s.get("SupportsRemoteControl")),
                jellyfin_time(s.get("LastActivityDate")) or 0)
        if s["DeviceId"] not in best or rank > best[s["DeviceId"]][0]:
            best[s["DeviceId"]] = (rank, s)
    return [s for s in sessions if best[s["DeviceId"]][1] is s]


class Devices:
    def __init__(self, settings, jellyfin, catalogue):
        self.settings, self.jellyfin, self.catalogue = settings, jellyfin, catalogue
        with self.catalogue.db() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS devices (
                    user_id TEXT, device_id TEXT, name TEXT, client TEXT, item_id TEXT,
                    position REAL, paused INTEGER, queue TEXT NOT NULL, queue_index INTEGER,
                    updated REAL NOT NULL, PRIMARY KEY(user_id, device_id)
                );
            """)
            columns = {row["name"] for row in db.execute("PRAGMA table_info(devices)")}
            for name, kind in EXTRA_COLUMNS.items():
                if name not in columns:
                    db.execute(f"ALTER TABLE devices ADD COLUMN {name} {kind}")
        # Per user, per device: when it last started and last played, whether it is
        # playing, and its last known volume. Seeded from the table after a restart.
        self.memory = {}
        self.names = {}  # what each device calls itself: {(user, device): name}
        self.active_seen = {}   # user -> active device id last computed, for the log
        self.moves = {}         # user -> the move under way (see MOVE_SECONDS)
        self.move_locks = {}    # user -> asyncio.Lock: one move at a time per account
        self.watches = set()   # Moves waiting to be answered (see give_back).
        self.pause_locks = {}   # user -> asyncio.Lock: one round of exclusive playback at a time
        self.hub = DeviceHub(self)
        self.prune()

    def prune(self):
        with self.catalogue.db() as db:
            db.execute("DELETE FROM devices WHERE updated < ?", (time.time() - REMEMBER_SECONDS,))

    def forget(self, user_id):
        with self.catalogue.db() as db:
            db.execute("DELETE FROM devices WHERE user_id=?", (user_id,))
        self.memory.pop(key(user_id), None)
        self.hub.changed(user_id)

    def stored(self, user_id):
        with self.catalogue.db() as db:
            rows = db.execute("SELECT * FROM devices WHERE user_id=?", (user_id,)).fetchall()
        return {row["device_id"]: {**dict(row), "queue": json.loads(row["queue"])} for row in rows}

    def recall(self, user_id, device_id, row=None):
        devices = self.memory.setdefault(key(user_id), {})
        if device_id not in devices:
            row = dict(row) if row is not None else {}
            devices[device_id] = {"playing": False, "started": row.get("started"),
                                  "played": row.get("played"), "volume": row.get("volume"),
                                  "muted": None if row.get("muted") is None
                                  else bool(row["muted"]),
                                  "shuffle": None if row.get("shuffle") is None
                                  else bool(row["shuffle"]),
                                  "repeat": row.get("repeat")}
        return devices[device_id]

    def move(self, user_id, now=None):
        """The move under way for this user, if one is (see MOVE_SECONDS)."""
        move = self.moves.get(key(user_id))
        now = time.time() if now is None else now
        if move and now - move["at"] < MOVE_SECONDS and not move["arrived"]:
            return move
        return None

    def lock(self, locks, user_id):
        return locks.setdefault(key(user_id), asyncio.Lock())

    def named(self, user_id, info):
        """A device says what it is called (in every request it makes). Jellyfin keeps the
        name a device signed in with, so a device renamed in its app would never show its
        new name: the device's own word is used instead."""
        if info.get("device_id") and info.get("name"):
            self.names[(key(user_id), info["device_id"])] = info["name"]
        return info.get("device_id")

    # ------------------------------------------------------------------ FM listeners

    def fm_listeners(self, station_id):
        """How many devices say they are tuned to the station."""
        return sum(1 for devices in self.memory.values() for memory in devices.values()
                   if (memory.get("fm") or {}).get("id") == station_id)

    def retune(self, station_id):
        """Ask every device tuned to the station to tune in again (its schedule changed:
        the studio skipped a song, or put something on air). How many were asked."""
        asked = 0
        for user, devices in self.memory.items():
            mine = [m for m in devices.values() if (m.get("fm") or {}).get("id") == station_id]
            for memory in mine:
                now = time.time()
                waiting = tune_request(memory, now)
                if waiting and not waiting.get("reread") and (
                        waiting["station_id"] != station_id or now - waiting["at"] < 5):
                    continue   # The listener just asked for a station: that stands.
                # `reread`: the schedule changed. A device paused on the station stays paused.
                memory["tune"] = {"station_id": station_id, "request": uuid.uuid4().hex,
                                  "at": now, "reread": True}
                asked += 1
            if mine:
                self.hub.changed(user)
        return asked

    # ------------------------------------------------------------------ reports

    async def observe(self, identity, device, payload, kind):
        """Remember a playback report; pause the user's other devices when this one starts."""
        item_id = payload.get("ItemId")
        if not device or not isinstance(item_id, str) or not ITEM_ID.fullmatch(item_id):
            return
        entries = payload.get("NowPlayingQueue")
        ids = queue_ids(entries)
        paused = kind == "stop" or bool(payload.get("IsPaused"))
        now = time.time()
        volume = volume_level(payload.get("VolumeLevel"))
        muted = payload.get("IsMuted") if isinstance(payload.get("IsMuted"), bool) else None
        shuffle, repeat = shuffle_mode(payload), repeat_mode(payload)
        with self.catalogue.db() as db:
            previous = db.execute("SELECT * FROM devices WHERE user_id=? AND device_id=?",
                                  (identity.user_id, device["device_id"])).fetchone()
            started = kind == "start" or (previous is not None and bool(previous["paused"]))
            move = self.move(identity.user_id, now)
            # Paused on its way there, it arrives paused: that counts too (a station only once
            # the device says it is on it, not on a report of the song it had before).
            there = not paused or (move and move.get("held") is not None and kind != "stop" and (
                move["item"] is not None or fm_station(payload.get("MeduFm"))))
            if move and device["device_id"] == move["to"] and there and (
                    move["item"] is None or key(item_id) == key(move["item"])):
                move["arrived"] = True   # It plays there: its own reports count again.
                party.info("transfer: %s plays it, %.1fs after the request", short(move["to"]),
                           now - move["at"])
            elif (move and device["device_id"] == move["to"] and kind == "start" and not paused
                    and (self.chosen_there(payload) not in move["over"] or now - move["at"] > 3)):
                # It started something else after the move: put on there since, so that is the
                # music there now. (Not what it had before, or was sent just before: that start
                # is only late.)
                self.moves.pop(key(identity.user_id), None)
            elif move and device["device_id"] == move["from"] and kind != "start":
                # A report the device sent before it was stopped, arriving late: not a start.
                started = False
            left = self.moves.get(key(identity.user_id))
            late = bool(left and left["from"] == device["device_id"]
                        and left["to"] != device["device_id"] and not paused
                        and now - left["at"] < LATE_START_SECONDS
                        and (left["item"] is None or key(item_id) == key(left["item"])))
            if late:
                # The music moved on from here while this device was still starting it (picked
                # and picked away again within a second, 2026-12-17 17:43:19): it plays where it
                # went. This device is stopped again and never pauses the device it went to.
                started = False
            memory = self.recall(identity.user_id, device["device_id"], previous)
            self.named(identity.user_id, device)
            if late:
                # Counts as started before the music moved, so the device it went to stays the
                # one playing until this one has stopped.
                memory["started"] = min(memory["started"] or left["at"], left["at"]) - 1
            elif not paused and (started or not memory["playing"] or not memory["started"]):
                memory["started"] = now
            if not paused or memory["playing"]:
                memory["played"] = now
            was_playing = memory["playing"]
            memory["playing"] = not paused
            if kind != "progress" or was_playing != (not paused):
                party.info("report %s from %s (%s): %s item %s at %.0fs", kind, device["name"] or "?",
                           short(device["device_id"]), "paused" if paused else "playing",
                           short(item_id), ticks(payload.get("PositionTicks")))
            if volume is not None:
                memory["volume"] = volume
            if muted is not None:
                memory["muted"] = muted
            if shuffle is not None:
                memory["shuffle"] = shuffle
            if repeat is not None:
                memory["repeat"] = repeat
            # A MĒDU app tuned to an FM station says which, so other devices show it as live.
            memory["fm"] = None if kind == "stop" else fm_station(payload.get("MeduFm"))
            if (kind == "start" and not paused and memory["fm"] is None and memory.get("tune")
                    and memory.get("tune_over") != key(item_id)):
                # It started a song of its own after the station was asked of it: the song is
                # what plays there, the station is not tuned in to after all.
                memory["tune"] = None
            # Kept with the device's state, so it comes back as the station, never as the song
            # that was on air: a station stopped on (the app closed, the connection went) stays
            # the device's station until it plays something else.
            station = memory["fm"]
            if (station is None and kind == "stop" and previous is not None and previous["fm"]
                    and key(previous["item_id"]) == key(item_id)):
                station = json.loads(previous["fm"])
            index = None
            window = memory.get("window")
            if ids and window:
                if [key(i) for i in ids] == [key(i) for i in window["ids"]]:
                    # We sent this device a window of a longer queue (queue_jump, transfer):
                    # keep the whole queue and place the report inside it.
                    local = queue_index(entries, ids, item_id, payload.get("PlaylistItemId"))
                    if local is not None:
                        ids, index = list(window["queue"]), window["start"] + local
                else:
                    memory["window"] = None   # Something else was played since.
            if index is None:
                if not ids and previous:
                    # Most progress reports omit the queue: keep the last one if it still fits.
                    kept = json.loads(previous["queue"])
                    if any(key(i) == key(item_id) for i in kept):
                        ids, index = kept, follow(kept, previous["queue_index"], item_id)
                ids = ids or [item_id]
                if index is None:
                    index = queue_index(entries, ids, item_id, payload.get("PlaylistItemId"))
                if index is None:
                    ids, index = [item_id], 0
            db.execute(
                "INSERT INTO devices (user_id, device_id, name, client, item_id, position, "
                "paused, queue, queue_index, updated, volume, muted, started, played, shuffle, "
                "repeat, fm) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(user_id, device_id) DO UPDATE SET name=excluded.name, "
                "client=excluded.client, item_id=excluded.item_id, position=excluded.position, "
                "paused=excluded.paused, queue=excluded.queue, queue_index=excluded.queue_index, "
                "updated=excluded.updated, volume=excluded.volume, muted=excluded.muted, "
                "started=excluded.started, played=excluded.played, shuffle=excluded.shuffle, "
                "repeat=excluded.repeat, fm=excluded.fm",
                (identity.user_id, device["device_id"], device["name"], device["client"], item_id,
                 min(86400.0, ticks(payload.get("PositionTicks"))), int(paused), json.dumps(ids),
                 index, now, memory["volume"],
                 None if memory["muted"] is None else int(memory["muted"]),
                 memory["started"], memory["played"],
                 None if memory["shuffle"] is None else int(memory["shuffle"]), memory["repeat"],
                 json.dumps(station) if station else None),
            )
        # Everyone hears of the report at once; pausing the others waits a moment (see there).
        self.hub.changed(identity.user_id)
        if late:
            party.info("transfer: %s started the music after it had moved to %s: stopping it",
                       short(device["device_id"]), short(left["to"]))
            await self.stop_late(identity, device["device_id"])
            return
        if self.settings.exclusive_playback and not paused and started:
            await self.pause_others(identity, device["device_id"])

    async def pause_others(self, identity, device_id):
        # Two devices starting together must not pause each other (2026-12-17 12:53:36 both
        # were, and nothing played). Their reports are handled apart: wait a moment so both are
        # in, then only the one that started last pauses the rest, one round at a time.
        try:
            sessions = await self.sessions(identity)
        except HTTPException:
            return
        if not any(s["DeviceId"] != device_id and s.get("NowPlayingItem")
                   and not (s.get("PlayState") or {}).get("IsPaused") for s in sessions):
            return   # Nothing else plays: nothing to pause, and no reason to wait.
        await asyncio.sleep(EXCLUSIVE_SETTLE_SECONDS)
        async with self.lock(self.pause_locks, identity.user_id):
            mine = self.memory.get(key(identity.user_id), {})
            me = mine.get(device_id) or {}
            if not me.get("playing") or any(
                    m.get("playing") and (m.get("started") or 0) > (me.get("started") or 0)
                    for other, m in mine.items() if other != device_id):
                return
            await self.pause_sessions(identity, device_id)

    async def pause_sessions(self, identity, device_id):
        try:
            sessions = await self.sessions(identity)
        except HTTPException:
            return
        move = self.move(identity.user_id)
        for session in sessions:
            if move and session["DeviceId"] == move["to"] and device_id != move["to"]:
                continue   # The music is on its way there: it must not be paused.
            if (session["DeviceId"] != device_id and session.get("NowPlayingItem")
                    and session.get("SupportsRemoteControl")
                    and not (session.get("PlayState") or {}).get("IsPaused")):
                try:
                    await self.send(identity, session, "Pause")
                    party.info("exclusive playback: paused %s because %s started",
                               described(session), short(device_id))
                except HTTPException:
                    party.warning("exclusive playback: could not pause %s", described(session))

    # ------------------------------------------------------------------ Jellyfin

    async def sessions(self, identity):
        data = await self.jellyfin.request("GET", "/Sessions", identity,
                                           params={"activeWithinSeconds": 960})
        # Administrators see every user's sessions; Party is about your own devices.
        mine = [s for s in data if isinstance(s, dict) and isinstance(s.get("DeviceId"), str)
                and s.get("Id") and key(s.get("UserId", "")) == key(identity.user_id)
                and s["DeviceId"] not in HIDDEN_DEVICES] if isinstance(data, list) else []
        return one_per_device(mine)

    async def send(self, identity, session, command, **params):
        await self.jellyfin.request(
            "POST", f"/Sessions/{quote(session['Id'], safe='')}/Playing/{command}", identity,
            params=params or None)

    async def play(self, identity, session, ids, start_index=0, position=0.0, command="PlayNow"):
        params = {"playCommand": command, "itemIds": ",".join(ids)}
        if command == "PlayNow":
            params |= {"startIndex": start_index,
                       "startPositionTicks": int(max(0.0, position) * TICKS)}
        await self.jellyfin.request(
            "POST", f"/Sessions/{quote(session['Id'], safe='')}/Playing", identity, params=params)

    async def general(self, identity, session, name, arguments=None):
        await self.jellyfin.request(
            "POST", f"/Sessions/{quote(session['Id'], safe='')}/Command", identity,
            json={"Name": name, "Arguments": arguments or {}})

    # ------------------------------------------------------------------ API

    async def overview(self, identity, current=None):
        return self.arrange(await self.snapshot(identity), current)

    @staticmethod
    def arrange(snapshot, current=None):
        """One listener's view of a snapshot: its own device marked, the active one first."""
        active = snapshot["active_device_id"]
        devices = [{**d, "current": d["device_id"] == current} for d in snapshot["devices"]]
        devices.sort(key=lambda d: (d["device_id"] != active, not d["current"],
                                    not d["now_playing"], not d["online"],
                                    -(d["last_seen"] or 0)))
        return {**{k: v for k, v in snapshot.items() if not k.startswith("_")},
                "devices": devices}

    async def snapshot(self, identity, sessions=None):
        """Every device of this user, with the active one picked (see plans/one-player.md)."""
        sessions = await self.sessions(identity) if sessions is None else sessions
        stored = self.stored(identity.user_id)
        now = time.time()
        devices, wanted, times = [], set(), {}
        for session in sessions:
            device_id = session["DeviceId"]
            controllable = bool(session.get("SupportsRemoteControl"))
            item = session.get("NowPlayingItem")
            state = session.get("PlayState") or {}
            memory = self.recall(identity.user_id, device_id, stored.get(device_id))
            playing = isinstance(item, dict) and bool(item.get("Id")) and not state.get("IsPaused")
            if playing:
                # Started outside the gateway (or before a restart): first seen playing now.
                if not memory["playing"] or not memory["started"]:
                    memory["started"] = now
                memory["played"] = now
            memory["playing"] = playing
            volume = volume_level(state.get("VolumeLevel"))
            if volume is not None:
                # Jellyfin keeps volume in PlayState only while something plays.
                memory["volume"] = volume
                memory["muted"] = bool(state.get("IsMuted"))
            if shuffle_mode(state) is not None:
                memory["shuffle"] = shuffle_mode(state)
            if repeat_mode(state) is not None:
                memory["repeat"] = repeat_mode(state)
            if not controllable and not isinstance(item, dict):
                continue  # Idle non-player sessions (dashboards, scripts) are noise.
            times[device_id] = memory
            entry = {
                "device_id": device_id, "session_id": session["Id"],
                "name": self.names.get((key(identity.user_id), device_id))
                or session.get("DeviceName") or device_id,
                "client": session.get("Client"),
                "online": True, "controllable": controllable, "current": False, "active": False,
                "last_seen": jellyfin_time(session.get("LastActivityDate")),
                "now_playing": None, "resume": None,
                "volume": volume if volume is not None else memory["volume"],
                "muted": bool(state.get("IsMuted")) if volume is not None
                else bool(memory["muted"]),
                "shuffle": bool(memory["shuffle"]), "repeat": memory["repeat"] or "off",
                "tune": tune_request(memory, now),
            }
            if isinstance(item, dict) and item.get("Id"):
                paused, position = self.clock(session, stored.get(device_id), now)
                entry["now_playing"] = {
                    "track": track(item), "paused": paused, "position_seconds": position,
                    "fm": memory.get("fm") or kept_station(stored.get(device_id), item["Id"]),
                    "queue_length": max(len(queue_ids(session.get("NowPlayingQueue"))),
                                        self.recorded_length(stored.get(device_id), item["Id"]))
                    or None,
                }
            elif device_id in stored:
                wanted.add(stored[device_id]["item_id"])
            devices.append(entry)
        online = {d["device_id"] for d in devices} | {s["DeviceId"] for s in sessions}
        for device_id, memory in self.memory.get(key(identity.user_id), {}).items():
            if device_id not in online:
                memory["playing"] = False
        offline = [row for device_id, row in stored.items() if device_id not in online]
        wanted.update(row["item_id"] for row in offline)
        move = self.move(identity.user_id, now)
        if move and move["item"]:
            wanted.add(move["item"])
        items = {key(i["Id"]): i for i in await self.jellyfin.hydrate(identity, list(wanted))}
        for entry in devices:
            row = stored.get(entry["device_id"])
            if entry["now_playing"] is None and row:
                entry["resume"] = self.resume(row, items)
        for row in offline:
            resume = self.resume(row, items)
            if resume is None or row["updated"] < now - LAST_STATE_SECONDS:
                continue  # Nothing (recent) to offer: the device is gone for our purposes.
            memory = self.recall(identity.user_id, row["device_id"], row)
            devices.append({
                "device_id": row["device_id"], "session_id": None,
                "name": self.names.get((key(identity.user_id), row["device_id"]))
                or row["name"] or row["device_id"],
                "client": row["client"],
                "online": False, "controllable": False, "current": False, "active": False,
                "last_seen": row["updated"], "now_playing": None, "resume": resume,
                "volume": None, "muted": False,
                "shuffle": bool(memory["shuffle"]), "repeat": memory["repeat"] or "off",
            })
        active = self.pick_active(devices, times, now)
        user = key(identity.user_id)
        heading = move and next((d for d in devices if d["device_id"] == move["to"]
                                 and d["online"]), None)
        if heading:
            # The music is on its way there: show it there already, playing from where it left
            # off, and the device as the active one. What the device played before (its own
            # paused song, or nothing) would say the move did nothing.
            if move["item"] and key(move["item"]) in items:
                # Even the same song, paused there before, is shown at the moved music's place.
                heading["now_playing"] = {
                    "track": track(items[key(move["item"])]), "paused": move.get("held") is not None,
                    "position_seconds": move_position(move, now),
                    "fm": None, "queue_length": move["result"]["queue_length"] or None}
                heading["resume"] = None
            heading["switching"] = True
            active = move["to"]
        # A device that stopped a moment ago is most likely changing what it plays (another
        # FM station, another queue): it stays the active one for a few seconds, so the
        # music isn't handed to a device that is only paused.
        before = self.active_seen.get(user)
        if before and active != before and not heading:
            chosen = next((d for d in devices if d["device_id"] == active), None)
            held = next((d for d in devices if d["device_id"] == before and d["online"]), None)
            parked = bool(chosen and chosen["now_playing"] and chosen["now_playing"]["paused"])
            played = times.get(before, {}).get("played") or 0
            if held and parked and now - played < ACTIVE_HOLD_SECONDS:
                active = before
        if self.active_seen.get(user, "unset") != active:
            if user in self.active_seen:
                name = next((d["name"] for d in devices if d["device_id"] == active), None)
                party.info("active device %s -> %s%s", short(self.active_seen[user]), short(active),
                           f" ({name})" if name else "")
            self.active_seen[user] = active
        for entry in devices:
            entry["active"] = entry["device_id"] == active
        # Not sent; part of the push signature so a reordered queue is a change too.
        queues = {d: hashlib.sha256(json.dumps([r["queue"], r["queue_index"]]).encode())
                  .hexdigest()[:16] for d, r in stored.items()}
        return {"devices": devices, "active_device_id": active,
                "last_state": self.last_state(devices, stored, active, now),
                "exclusive_playback": self.settings.exclusive_playback, "_queues": queues}

    @staticmethod
    def last_state(devices, stored, active, now):
        """The account's one player state: the active device's, else the most recently
        updated state any device remembers (playing elsewhere, paused, stopped or offline)
        within 7 days, else None. `POST /devices/transfer` without `from` resumes this."""
        candidates = []
        for entry in devices:
            row = stored.get(entry["device_id"])
            playing, resume = entry["now_playing"], entry["resume"]
            if playing:
                updated = row["updated"] if row else (entry["last_seen"] or now)
                state = (playing, bool(playing["paused"]), updated)
            elif resume:
                state = (resume, True, resume["updated"])
            else:
                continue
            if entry["device_id"] == active:
                candidates = [(entry, state)]
                break
            if state[2] >= now - LAST_STATE_SECONDS:
                candidates.append((entry, state))
        if not candidates:
            return None
        entry, (data, paused, updated) = max(candidates, key=lambda c: c[1][2])
        return {"device_id": entry["device_id"], "device_name": entry["name"],
                "track": data["track"], "position_seconds": data["position_seconds"],
                "paused": paused, "queue_length": data["queue_length"],
                "fm": data.get("fm"), "shuffle": entry["shuffle"], "repeat": entry["repeat"],
                "updated": updated}

    @staticmethod
    def recorded_length(row, item_id):
        if row and any(key(i) == key(item_id) for i in row["queue"]):
            return len(row["queue"])
        return 0

    @staticmethod
    def pick_active(devices, times, now):
        """The online device that is playing (latest start wins); else the one that most
        recently played and is still paused on something, within 30 minutes; else None."""
        online = [d for d in devices if d["online"] and d["now_playing"]]
        playing = [d for d in online if not d["now_playing"]["paused"]]
        if playing:
            return max(playing, key=lambda d: (times[d["device_id"]]["started"] or 0,
                                               d["last_seen"] or 0))["device_id"]
        paused = [d for d in online if (times[d["device_id"]]["played"] or 0)
                  >= now - ACTIVE_PAUSED_SECONDS]
        if paused:
            return max(paused, key=lambda d: times[d["device_id"]]["played"])["device_id"]
        return None

    @staticmethod
    def resume(row, items):
        item = items.get(key(row["item_id"]))
        if item is None:
            return None
        return {"track": track(item), "position_seconds": row["position"],
                "fm": kept_station(row, row["item_id"]),
                "queue_length": len(row["queue"]), "updated": row["updated"]}

    @staticmethod
    def clock(session, row, now=None):
        """(paused, position) of what a session is playing, from one clock per device.

        The latest report through the gateway wins: its position, plus the time since that
        report *arrived here* while playing. Jellyfin's PlayState and LastPlaybackCheckIn
        only count when no report of ours is as recent (the device reports elsewhere);
        mixing the two gave two position lines seconds apart.
        """
        now = time.time() if now is None else now
        item = session.get("NowPlayingItem") or {}
        checked = jellyfin_time(session.get("LastPlaybackCheckIn"))
        if (row and isinstance(item.get("Id"), str) and key(row["item_id"]) == key(item["Id"])
                and (checked is None or row["updated"] >= checked - TRUST_REPORT_SECONDS)):
            paused = bool(row["paused"])
            position = row["position"] + (0.0 if paused else max(0.0, now - row["updated"]))
            duration = ticks(item.get("RunTimeTicks"))
            return paused, min(position, duration) if duration else position
        return bool((session.get("PlayState") or {}).get("IsPaused")), Devices.position(session)

    @staticmethod
    def position(session):
        state = session.get("PlayState") or {}
        position = ticks(state.get("PositionTicks"))
        checked = jellyfin_time(session.get("LastPlaybackCheckIn"))
        if not state.get("IsPaused") and checked:
            # Reports arrive every ~10 s; move the clock forward, but never by much.
            position += min(30.0, max(0.0, time.time() - checked))
        duration = ticks((session.get("NowPlayingItem") or {}).get("RunTimeTicks"))
        return min(position, duration) if duration else position

    async def target(self, identity, device_id, sessions=None):
        sessions = await self.sessions(identity) if sessions is None else sessions
        session = next((s for s in sessions if s["DeviceId"] == device_id), None)
        if session is None:
            raise HTTPException(404, "That device is offline")
        if not session.get("SupportsRemoteControl"):
            raise HTTPException(409, "That device can't be controlled remotely")
        return session

    async def stop_late(self, identity, device_id):
        try:
            sessions = await self.sessions(identity)
        except HTTPException:
            return
        for session in sessions:
            if session["DeviceId"] == device_id and session.get("SupportsRemoteControl"):
                try:
                    await self.send(identity, session, "Stop")
                except HTTPException:
                    party.warning("transfer: could not stop %s", described(session))

    async def stop_source(self, identity, session, to, loading=False):
        """Stop the device the music moved away from. `loading`: the music was on its way
        there, so it may be starting it without having said so yet: it is stopped all the same."""
        if session and session["DeviceId"] != to and session.get("NowPlayingItem") and not session.get(
                "SupportsRemoteControl"):
            party.warning("transfer: %s can't be controlled now, so it was not stopped",
                          described(session))
        if session and session["DeviceId"] != to and (session.get("NowPlayingItem") or loading) and session.get(
                "SupportsRemoteControl"):
            try:
                await self.send(identity, session, "Stop")
                party.info("transfer: stopped %s", described(session))
            except HTTPException:
                party.warning("transfer: moved playback but could not stop %s", described(session))

    async def transfer(self, identity, to, source=None, current=None):
        """Move what is playing (or was last playing) to another device.

        One move at a time per account. A request to move to the device a move is already
        heading for joins it: pressed twice (or from two devices) while Jellyfin is slow, the
        music must not be sent again from an older place.
        """
        if source is not None and source == to:
            raise HTTPException(409, "Music is already on that device")

        def joined():
            move = self.move(identity.user_id)
            if move and move["to"] == to and source in (None, move["from"]):
                party.info("transfer -> %s: already on its way (by %s)", short(to), short(current))
                return move["result"]
            return None

        if (result := joined()) is not None:
            return result
        async with self.lock(self.move_locks, identity.user_id):
            if (result := joined()) is not None:
                return result
            return await self.transfer_now(identity, to, source, current)

    async def transfer_now(self, identity, to, source, current):
        requested = source
        sessions = await self.sessions(identity)
        target = await self.target(identity, to, sessions)
        by_device = {s["DeviceId"]: s for s in sessions}
        if source is not None and source == to:
            raise HTTPException(409, "Music is already on that device")
        last = None
        if source is None:
            # The account's state, exactly as GET /devices shows it in `last_state`.
            snapshot = await self.snapshot(identity, sessions)
            last = snapshot["last_state"]
            if last and last["device_id"] == to and snapshot["active_device_id"] == to:
                raise HTTPException(409, "Music is already on that device")
            if last:
                source = last["device_id"]   # May be `to` itself: it resumes its own state.
        stored = self.stored(identity.user_id)
        if source is None:
            playing = [s for s in sessions if s.get("NowPlayingItem") and s["DeviceId"] != to]
            playing.sort(key=lambda s: bool((s.get("PlayState") or {}).get("IsPaused")))
            if playing:
                source = playing[0]["DeviceId"]
            else:
                rows = [r for d, r in stored.items() if d != to]
                if not rows:
                    raise HTTPException(409, "Nothing is playing to move")
                source = max(rows, key=lambda r: r["updated"])["device_id"]
        state = self.source_state(by_device.get(source), stored.get(source))
        move = self.move(identity.user_id)
        loading = bool(move and move["to"] == source)
        song = bool(move and move["to"] == source and move["item"])
        if song:
            # Moved there a moment ago and not playing it yet: it is still that music, from where
            # it has got to by now. The device's own state is what it had before, even when that
            # was the same song (paused at an older place: 2026-12-17 13:32:54 went back 11 s).
            state = (move["ids"], move["index"], move_position(move, time.time()))
        modes = self.recall(identity.user_id, source, stored.get(source))
        asked = tune_request(modes, time.time())
        if asked:
            # A station was asked of that device and it hasn't tuned in yet: the station is what
            # the listener last put on there, so it is what moves (2026-12-17 19:06:24 the song
            # it was still playing moved instead).
            modes["tune"] = None
            state = state or ([asked["station_id"]], 0, 0.0)
        if state is None:
            raise HTTPException(409, "Nothing is playing on that device")
        ids, index, position = state
        noted = modes.get("fm")
        if asked:
            station = (noted if noted and noted["id"] == asked["station_id"]
                       else {"id": asked["station_id"], "name": "", "frequency": ""})
        elif song:
            station = None   # The station it was on is what that song replaces.
        else:
            station = noted or kept_station(stored.get(source), ids[index])
        user = key(identity.user_id)
        if station:
            # A station moves as a station: the device it goes to tunes in itself (it sees the
            # request in the device list), and joins it where it has got to, never as its song.
            # The same when a device takes up its own station again.
            party.info("transfer %s -> %s (requested from %s, by %s): FM station %s",
                       short(source), described(target), short(requested), short(current),
                       short(station["id"]))
            result = {"from": source, "to": to, "item_id": ids[index],
                      "station_id": station["id"], "position_seconds": 0.0, "queue_length": 0}
            self.tuned_over(identity.user_id, to)
            self.moves[user] = {"to": to, "from": source if source != to else None, "item": None,
                                "position": 0.0, "at": time.time(), "arrived": False,
                                "result": result, "station": station, "over": set()}
            self.recall(identity.user_id, to, stored.get(to))["tune"] = {
                "station_id": station["id"], "request": uuid.uuid4().hex, "at": time.time()}
            await self.stop_source(identity, by_device.get(source), to, loading)
            self.hub.changed(identity.user_id)
            self.watch(identity, self.moves.get(user), target)
            return result
        over = self.sent_before(identity.user_id, to)
        self.untune(identity.user_id, to)
        start, window = window_of(ids, index)
        shuffle, repeat = modes["shuffle"], modes["repeat"]
        party.info("transfer %s -> %s (requested from %s, by %s): item %s at %.0fs, %d of %d queued",
                   short(source), described(target), short(requested), short(current),
                   short(ids[index]), position, len(window), len(ids))
        result = {"from": source, "to": to, "item_id": ids[index],
                  "position_seconds": round(position, 1), "queue_length": len(window)}
        # From now until the device plays it, the device list shows the music there.
        self.moves[user] = {"to": to, "from": source if source != to else None,
                            "item": ids[index], "position": position, "at": time.time(),
                            "arrived": False, "result": result, "station": None,
                            "ids": list(ids), "index": index, "over": over}
        self.hub.changed(identity.user_id)
        # Before the device can report the window back: its first report keeps the whole queue.
        self.remember_window(identity, to, ids, start, window)
        sent = time.time()
        try:
            await self.play(identity, target, window, index - start, position)
        except BaseException:
            self.moves.pop(user, None)
            self.remember_window(identity, to, ids, 0, ids)   # Clears the window again.
            self.hub.changed(identity.user_id)
            raise
        took = time.time() - sent
        if took > 2:
            party.warning("transfer: Jellyfin took %.1fs to pass the music to %s", took,
                          described(target))

        async def set_modes():
            # Carry the modes over; the defaults (off) are what PlayNow starts with anyway.
            for wanted, name, arguments in (
                    (shuffle is True, "SetShuffleQueue", {"ShuffleMode": "Shuffle"}),
                    (repeat in {"all", "one"}, "SetRepeatMode",
                     {"RepeatMode": REPEAT_COMMAND.get(repeat)})):
                if wanted:
                    try:
                        await self.general(identity, target, name, arguments)
                    except HTTPException:
                        party.warning("transfer: moved playback but could not set %s", name)

        # The old device stops as soon as the new one has the music, not after the modes too.
        await asyncio.gather(self.stop_source(identity, by_device.get(source), to, loading), set_modes())
        self.hub.changed(identity.user_id)
        self.watch(identity, self.moves.get(user), target)
        return result

    def watch(self, identity, move, target):
        if not move or not move["from"] or move.get("returned") or move["arrived"]:
            return
        task = asyncio.create_task(self.give_back(identity, move, described(target)))
        self.watches.add(task)
        task.add_done_callback(self.watches.discard)

    async def give_back(self, identity, move, name):
        """The device the music went to never started it (its connection is gone, though Jellyfin
        still lists it): the music goes back to the device it came from, at the place it left,
        instead of playing nowhere (2026-12-18 12:24:24). Once: not back and forth."""
        await asyncio.sleep(UNANSWERED_SECONDS)
        user = key(identity.user_id)
        async with self.lock(self.move_locks, identity.user_id):
            # Arrived, moved on, replaced, or paused on the way: nothing to bring back.
            if (self.moves.get(user) is not move or self.move(identity.user_id) is not move
                    or move.get("held") is not None or move.get("returned")):
                return
            party.warning("transfer: %s did not start the music in %ds: back to %s", name,
                          UNANSWERED_SECONDS, short(move["from"]))
            move["position"] -= time.time() - move["at"]   # Nobody heard it go on.
            move["returned"] = True
            try:
                await self.transfer_now(identity, move["from"], move["to"], None)
            except HTTPException as error:
                party.warning("transfer: could not bring it back (%s)", error.detail)
                return
            if (back := self.moves.get(user)) is not None:
                back["returned"] = True

    def source_state(self, session, row):
        item = (session or {}).get("NowPlayingItem")
        if isinstance(item, dict) and isinstance(item.get("Id"), str):
            entries = session.get("NowPlayingQueue")
            ids = queue_ids(entries)
            index = queue_index(entries, ids, item["Id"], session.get("PlaylistItemId"))
            if row and any(key(i) == key(item["Id"]) for i in row["queue"]) and (
                    index is None or len(row["queue"]) > len(ids)):
                # The stored queue is the longer, fuller copy of the same queue.
                ids = row["queue"]
                index = queue_index(None, ids, item["Id"], None)
            if index is None:
                ids, index = [item["Id"]], 0
            return ids, index, self.clock(session, row)[1]
        if row and row["queue"]:
            index = min(max(0, row["queue_index"] or 0), len(row["queue"]) - 1)
            return row["queue"], index, row["position"]
        return None

    def remember_window(self, identity, device_id, ids, start, window):
        """Keep the whole queue when the device reports back just the window we sent."""
        memory = self.recall(identity.user_id, device_id, self.stored(identity.user_id)
                             .get(device_id))
        memory["window"] = ({"queue": list(ids), "start": start, "ids": list(window)}
                            if len(window) < len(ids) else None)

    @staticmethod
    def recorded(row, session):
        """A device's queue and current index: the recorded one, else its now-playing item."""
        if row and row["queue"]:
            return row["queue"], min(max(0, row["queue_index"] or 0), len(row["queue"]) - 1)
        item = (session or {}).get("NowPlayingItem")
        if isinstance(item, dict) and isinstance(item.get("Id"), str):
            return [item["Id"]], 0
        return None

    async def queue(self, identity, device_id, limit=100):
        """The queue recorded for a device, from 10 tracks before the current one.

        `start` is the queue index of `items[0]` and `indexes[i]` the queue index of
        `items[i]` (tracks the user can't see are skipped, so prefer `indexes`); `current`
        is the current track's queue index. `queue_jump` takes these queue indexes.
        """
        row = self.stored(identity.user_id).get(device_id)
        session = None
        if not row or not row["queue"]:
            session = next((s for s in await self.sessions(identity)
                            if s["DeviceId"] == device_id), None)
        recorded = self.recorded(row, session)
        if recorded is None:
            raise HTTPException(404, "No queue is known for that device")
        ids, current = recorded
        start = max(0, current - QUEUE_HISTORY)
        window = ids[start:start + limit]
        found = {key(i["Id"]): i for i in await self.jellyfin.hydrate(identity, window)}
        items, indexes, index = [], [], None
        for position, item_id in enumerate(window, start):
            if position == current and key(item_id) in found:
                index = len(items)
            if key(item_id) in found:
                items.append(found[key(item_id)])
                indexes.append(position)
        return {"device_id": device_id, "index": index, "items": items,
                "start": indexes[0] if indexes else start, "indexes": indexes,
                "current": current, "total": len(ids)}

    async def queue_jump(self, identity, session, device_id, index):
        """Play a device's recorded queue from queue index `index`."""
        row = self.stored(identity.user_id).get(device_id)
        recorded = self.recorded(row, session)
        if recorded is None:
            raise HTTPException(404, "No queue is known for that device")
        ids = recorded[0]
        if index is None or not 0 <= index < len(ids):
            raise HTTPException(422, "index is outside the device's queue")
        start, window = window_of(ids, index)
        await self.play(identity, session, window, index - start, 0.0)
        self.remember_window(identity, device_id, ids, start, window)
        if row:
            with self.catalogue.db() as db:
                db.execute("UPDATE devices SET item_id=?, queue_index=?, position=0, updated=? "
                           "WHERE user_id=? AND device_id=?",
                           (ids[index], index, time.time(), identity.user_id, device_id))

    async def remove(self, identity, device_id):
        """Forget a remembered device. Only offline devices: an online one would come back."""
        if any(s["DeviceId"] == device_id for s in await self.sessions(identity)):
            raise HTTPException(409, "That device is online")
        with self.catalogue.db() as db:
            removed = db.execute("DELETE FROM devices WHERE user_id=? AND device_id=?",
                                 (identity.user_id, device_id)).rowcount
        if not removed:
            raise HTTPException(404, "No such device")
        party.info("forgot device %s", short(device_id))
        self.memory.get(key(identity.user_id), {}).pop(device_id, None)
        self.hub.changed(identity.user_id)

    @staticmethod
    def chosen_there(payload):
        """What a start report says was put on: the station, or else the song."""
        station = fm_station(payload.get("MeduFm"))
        return station["id"] if station else key(payload["ItemId"])

    def sent_before(self, user_id, device_id):
        """What a new move to this device replaces: what it has, and what was still on its way
        there. Those may yet be reported started, late."""
        over = set()
        memory = self.memory.get(key(user_id), {}).get(device_id) or {}
        for station in (memory.get("fm"), memory.get("tune")):
            if station:
                over.add(station.get("id") or station.get("station_id"))
        row = self.stored(user_id).get(device_id)
        if row:
            station = row.get("fm")
            station = json.loads(station) if isinstance(station, str) else station
            over.add(station["id"] if station else key(row["item_id"]))
        move = self.move(user_id)
        if move and move["to"] == device_id:
            over |= move["over"]
            over.add(key(move["item"]) if move["item"] else move["station"]["id"])
        return over

    def tuned_over(self, user_id, device_id):
        """A station is asked of this device while a song may still be on its way there: the
        station replaces that song, whose start may yet be reported (and is no choice of the
        listener's after the station)."""
        move = self.move(user_id)
        song = move["item"] if move and move["to"] == device_id else None
        self.recall(user_id, device_id)["tune_over"] = key(song) if song else None
        if song:
            self.moves.pop(key(user_id), None)

    def untune(self, user_id, device_id):
        """Something else was asked of this device: a station on its way there stays away."""
        memory = self.memory.get(key(user_id), {}).get(device_id)
        if memory and memory.get("tune"):
            memory["tune"] = None
        move = self.move(user_id)
        if move and move["to"] == device_id and move["station"]:
            self.moves.pop(key(user_id), None)
        left = self.moves.get(key(user_id))
        if left and left["from"] == device_id:
            # Music is put on there now: what it starts next is that, never a late start of the
            # music that left it (2026-12-17 19:06:56 a song played there was stopped as one).
            left["from"] = None

    def hold(self, user_id, device_id, action):
        """Play or pause pressed on a device the music is still on its way to: the music
        arrives as asked. It is never called off by a pause: the device would be left on what
        it played before (2026-12-17 20:18)."""
        now = time.time()
        move = self.move(user_id, now)
        move = move if move and move["to"] == device_id else None
        tune = tune_request(self.memory.get(key(user_id), {}).get(device_id) or {}, now)
        if action == "play_pause":
            held = move.get("held") is not None if move else bool(tune and tune.get("paused"))
            action = "resume" if held else "pause"
        if tune:
            tune["paused"] = action == "pause"
        if move and action == "pause" and move.get("held") is None:
            move["held"] = move_position(move, now)
        elif move and action == "resume" and move.get("held") is not None:
            move["position"] = move.pop("held") - (now - move["at"])

    async def command(self, identity, device_id, action, *, position=None, volume=None,
                      item_ids=None, start_index=0, on=None, mode=None, index=None, station=None,
                      current=None):
        session = await self.target(identity, device_id)
        detail = {"position": position, "volume": volume, "on": on, "mode": mode, "index": index,
                  "items": len(item_ids) if item_ids else None}
        party.info("command %s -> %s (by %s)%s", action, described(session), short(current),
                   "".join(f" {k}={v}" for k, v in detail.items() if v is not None))
        if action in PLAYSTATE:
            if action == "stop":
                self.untune(identity.user_id, device_id)
            elif action in ("pause", "resume", "play_pause"):
                self.hold(identity.user_id, device_id, action)
            if action == "seek":
                if position is None:
                    raise HTTPException(422, "seek needs position_seconds")
                await self.send(identity, session, "Seek", seekPositionTicks=int(position * TICKS))
            else:
                await self.send(identity, session, PLAYSTATE[action])
        elif action == "volume":
            if volume is None:
                raise HTTPException(422, "volume needs a volume from 0 to 100")
            await self.general(identity, session, "SetVolume", {"Volume": str(int(volume))})
        elif action == "shuffle":
            if on is None:
                raise HTTPException(422, "shuffle needs on: true or false")
            await self.general(identity, session, "SetShuffleQueue",
                               {"ShuffleMode": "Shuffle" if on else "Sorted"})
        elif action == "repeat":
            if mode not in REPEAT_COMMAND:
                raise HTTPException(422, "repeat needs mode: off, all or one")
            await self.general(identity, session, "SetRepeatMode",
                               {"RepeatMode": REPEAT_COMMAND[mode]})
        elif action in GENERAL:
            await self.general(identity, session, GENERAL[action])
        elif action == "queue_jump":
            await self.queue_jump(identity, session, device_id, index)
        elif action == "tune":
            # An FM station moves to the device as a station, not as its song: the MĒDU app
            # there sees this request in the device list and tunes in itself.
            if not station:
                raise HTTPException(422, "tune needs a station_id")
            memory = self.recall(identity.user_id, device_id)
            self.tuned_over(identity.user_id, device_id)
            memory["tune"] = {"station_id": station, "request": uuid.uuid4().hex, "at": time.time()}
        elif action in PLAY:
            if not item_ids:
                raise HTTPException(422, f"{action} needs item_ids")
            over = self.sent_before(identity.user_id, device_id)
            if action == "play":
                self.untune(identity.user_id, device_id)
            if not 0 <= start_index < len(item_ids):
                raise HTTPException(422, "start_index is outside item_ids")
            user = key(identity.user_id)
            if action == "play":
                # Music on its way there, as a move is: until the device plays it, that is the
                # music there (shown there, and what moves on from there: 2026-12-17 19:24:12
                # picking another device 0.3 s later moved the song it played before).
                self.moves[user] = {
                    "to": device_id, "from": None, "item": item_ids[start_index],
                    "position": position or 0.0, "at": time.time(), "arrived": False,
                    "result": {"from": None, "to": device_id, "item_id": item_ids[start_index],
                               "position_seconds": round(position or 0.0, 1),
                               "queue_length": len(item_ids)},
                    "station": None, "ids": list(item_ids), "index": start_index,
                    "over": over}
            try:
                await self.play(identity, session, item_ids, start_index, position or 0.0,
                                PLAY[action])
            except BaseException:
                if action == "play" and self.moves.get(user, {}).get("to") == device_id:
                    self.moves.pop(user, None)
                raise
        else:
            raise HTTPException(422, "Unknown action")
        self.hub.changed(identity.user_id)
        return {"sent": True, "device_id": device_id, "action": action}


# ---------------------------------------------------------------------- push

def signature(snapshot):
    """What a listener must be told about: everything except time moving forward."""
    devices = []
    for device in sorted(snapshot["devices"], key=lambda d: d["device_id"]):
        device = {k: v for k, v in device.items() if k not in {"last_seen", "current"}}
        if device["now_playing"]:
            device["now_playing"] = {k: v for k, v in device["now_playing"].items()
                                     if k != "position_seconds"}
        devices.append(device)
    last = snapshot.get("last_state")
    if last:
        # The active device's position and report time move on their own; seeks are
        # caught through its now_playing, and a stopped device's resume carries both.
        last = {k: v for k, v in last.items() if k not in {"position_seconds", "updated"}}
    return json.dumps({**snapshot, "devices": devices, "last_state": last}, sort_keys=True,
                      default=str)


def positions(snapshot):
    return {d["device_id"]: (d["now_playing"]["track"]["id"], d["now_playing"]["paused"],
                             d["now_playing"]["position_seconds"])
            for d in snapshot["devices"] if d["now_playing"]}


class Listener:
    def __init__(self, websocket, identity, current):
        self.websocket, self.identity, self.current = websocket, identity, current
        self.lock = asyncio.Lock()
        self.signature = None
        self.positions = {}
        self.sent_at = 0.0
        self.closed = False

    def stale(self, snapshot, signed, now):
        if signed != self.signature:
            return True
        elapsed = now - self.sent_at
        for device_id, (item, paused, position) in positions(snapshot).items():
            old = self.positions.get(device_id)
            if old and old[0] == item:
                expected = old[2] + (0 if old[1] else elapsed)
                if abs(position - expected) > DeviceHub.seek_tolerance:
                    return True  # A seek, or the clock was wrong: not just time passing.
        return False

    async def send(self, message):
        if self.closed:
            return False
        async with self.lock:
            try:
                await asyncio.wait_for(self.websocket.send_text(json.dumps(message)), 10)
                return True
            except Exception:
                self.closed = True
                return False

    async def deliver(self, snapshot, signed, now):
        body = Devices.arrange(snapshot, self.current)
        if await self.send({"type": "devices", **body}):
            self.signature, self.positions, self.sent_at = signed, positions(snapshot), now

    async def close(self, code):
        self.closed = True
        try:
            await self.websocket.close(code=code)
        except Exception:
            pass


class Channel:
    """All of one user's listeners, and the task that keeps them current."""

    def __init__(self):
        self.listeners = []
        self.wake = asyncio.Event()
        self.task = None


class DeviceHub:
    """`WS /backend/v1/devices/socket`: push the device list whenever it changes."""

    debounce = 0.25
    poll_interval = 2.0
    ping_interval = 25.0
    seek_tolerance = 5.0

    def __init__(self, devices):
        self.devices = devices
        self.channels = {}

    @property
    def listening(self):
        return bool(self.channels)

    def changed(self, user_id):
        channel = self.channels.get(key(user_id))
        if channel:
            channel.wake.set()

    def join(self, listener):
        """Add a listener to its user's channel; it gets the list at once. Returns what
        `leave` needs: (user, channel)."""
        user = key(listener.identity.user_id)
        channel = self.channels.get(user)
        if channel is None:
            channel = self.channels[user] = Channel()
            channel.task = asyncio.create_task(self.run(user, channel))
        channel.listeners.append(listener)
        channel.wake.set()
        return user, channel

    async def serve(self, websocket, identity, current):
        """Run one accepted socket until it disconnects."""
        listener = Listener(websocket, identity, current)
        user, channel = self.join(listener)

        async def ping():
            while not listener.closed:
                await asyncio.sleep(self.ping_interval)
                await listener.send({"type": "ping"})

        pinger = asyncio.create_task(ping())
        try:
            while not listener.closed:
                message = await websocket.receive()
                if message["type"] == "websocket.disconnect":
                    break
                try:
                    incoming = json.loads(message.get("text") or "null")
                except ValueError:
                    incoming = None
                if isinstance(incoming, dict) and incoming.get("type") == "ping":
                    await listener.send({"type": "pong"})
        except (WebSocketDisconnect, RuntimeError):
            pass
        finally:
            listener.closed = True
            pinger.cancel()
            await self.leave(user, channel, listener)

    async def leave(self, user, channel, listener):
        if listener in channel.listeners:
            channel.listeners.remove(listener)
        if not channel.listeners and self.channels.get(user) is channel:
            del self.channels[user]
            if channel.task and channel.task is not asyncio.current_task():
                channel.task.cancel()

    async def run(self, user, channel):
        while channel.listeners:
            try:
                await asyncio.wait_for(channel.wake.wait(), self.poll_interval)
                if all(item.signature is not None for item in channel.listeners):
                    await asyncio.sleep(self.debounce)  # Let a burst of changes settle.
            except asyncio.TimeoutError:
                pass
            channel.wake.clear()
            try:
                await self.refresh(user, channel)
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.warning("Device list could not be pushed", exc_info=True)

    async def refresh(self, user, channel):
        for listener in [item for item in channel.listeners if item.closed]:
            await self.leave(user, channel, listener)
        while channel.listeners:
            # Any listener's credentials will do: they all belong to the same user.
            listener = channel.listeners[-1]
            try:
                snapshot = await self.devices.snapshot(listener.identity)
                break
            except HTTPException as error:
                if error.status_code not in {401, 403}:
                    return  # Jellyfin is unavailable: try again at the next poll.
                await listener.close(4401)  # Signed out: the client must authenticate again.
                await self.leave(user, channel, listener)
        else:
            return
        now = time.time()
        signed = signature(snapshot)
        waiting = [item for item in channel.listeners
                   if item.signature is None or item.stale(snapshot, signed, now)]
        await asyncio.gather(*(item.deliver(snapshot, signed, now) for item in waiting))

    async def close(self):
        channels, self.channels = list(self.channels.values()), {}
        for channel in channels:
            if channel.task:
                channel.task.cancel()
            for listener in channel.listeners:
                await listener.close(1001)
        await asyncio.gather(*(c.task for c in channels if c.task), return_exceptions=True)
