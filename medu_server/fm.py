"""MĒDU FM: stations that are always on air, like FM radio.

An administrator sets a station up on the dashboard from a sound ("late night jazz", found
with AudioMuse's vibe search), a Jellyfin playlist, or a single song on a loop, shuffled or
in order. The server reads its songs once and plays them on its own clock: the station keeps
running whether anyone listens or not. Tuning in gives you what is on air right now, part way
through a song, and every listener hears the same song at the same moment. There is no
skipping or seeking.

The server streams nothing itself. It keeps each station's playout log (song, start time,
length). A device plays the current song from the position the clock gives and moves on to
the next one when it ends. The log is extended only when someone asks. A station that nobody
has asked about for a while doesn't wait where it stopped: it comes back on air part way
through a random song, as if it had been playing all along.
"""
import asyncio
import json
import random
import time
import uuid

from fastapi import HTTPException

from .audiomuse import ProviderUnavailable
from .jellyfin import key, valid_id

# Songs on a station from a sound: like an FM station's rotation, a few hours of music.
DEFAULT_SONGS, MIN_SONGS, MAX_SONGS = 40, 5, 200
# Tracks shorter than this (intros, skits) don't go on air from a sound or a playlist; longer
# ones are cut off here.
SHORTEST, LONGEST = 30.0, 60 * 60.0
# How many songs ahead the log is planned, and how long played entries are kept.
AHEAD = 4
KEEP_SECONDS = 6 * 3600
# Changing any of these reads the station's songs again.
SOURCE_FIELDS = ("source", "query", "steering", "size", "playlist_id", "item_id", "library_id")
# A match below this share of the best score is a different sound (as vibe search).
KEEP_RATIO = 0.6


def seconds(ticks):
    try:
        return max(0.0, float(ticks or 0) / 10_000_000)
    except (TypeError, ValueError):
        return 0.0


def artist_of(item):
    return " / ".join(item.get("Artists") or [item.get("AlbumArtist") or ""]).casefold()


class FM:
    def __init__(self, catalogue, jellyfin, provider):
        self.catalogue, self.jellyfin, self.provider = catalogue, jellyfin, provider
        self.locks = {}
        self.rng = random.Random()
        self.clock = time.time  # tests move it
        with catalogue.db() as db:
            db.executescript("""
                -- data: the settings; songs: [[item_id, seconds, artist], ...]
                CREATE TABLE IF NOT EXISTS fm_stations (
                    id TEXT PRIMARY KEY, data TEXT NOT NULL, songs TEXT NOT NULL,
                    created REAL NOT NULL, updated REAL NOT NULL
                );
                -- The playout log: start and seconds are server time (Unix seconds).
                CREATE TABLE IF NOT EXISTS fm_log (
                    station_id TEXT, start REAL, item_id TEXT, seconds REAL,
                    PRIMARY KEY(station_id, start)
                );
            """)

    # ------------------------------------------------------------------ stations

    def _rows(self):
        with self.catalogue.db() as db:
            return db.execute("SELECT * FROM fm_stations ORDER BY created").fetchall()

    def _row(self, station_id):
        with self.catalogue.db() as db:
            row = db.execute("SELECT * FROM fm_stations WHERE id=?", (station_id,)).fetchone()
        if not row:
            raise HTTPException(404, "No such station")
        return row

    @staticmethod
    def _describe(row, admin=False):
        data = json.loads(row["data"])
        songs = json.loads(row["songs"])
        out = {"id": row["id"], "name": data["name"], "frequency": data.get("frequency", ""),
               "description": data.get("description", ""), "source": data["source"],
               "order": data.get("order", "shuffle"),
               "library_id": data.get("library_id") or "", "songs": len(songs),
               "seconds": round(sum(s[1] for s in songs))}
        if admin:
            for name, default in (("query", ""), ("steering", []), ("size", DEFAULT_SONGS),
                                  ("playlist_id", ""), ("item_id", "")):
                out[name] = data.get(name, default)
            out["updated"] = int(row["updated"] * 1000)
        return out

    def stations(self, admin=False):
        return [self._describe(row, admin) for row in self._rows()]

    async def _pick(self, identity, data):
        """The station's songs, [[item_id, seconds, artist]], read with the admin's account,
        so only songs Jellyfin knows (with their lengths) go on air."""
        source, library = data["source"], data.get("library_id") or None
        if source == "song":
            items = await self.jellyfin.hydrate(identity, [data["item_id"]])
        elif source == "playlist":
            page = await self.jellyfin.request(
                "GET", f"/Playlists/{valid_id(data['playlist_id'])}/Items", identity,
                params={"UserId": identity.user_id})
            ids = [i["Id"] for i in page.get("Items", []) if i.get("Id")]
            items = await self.jellyfin.hydrate(identity, ids, library)
        else:
            items = await self._vibe(identity, data, library)
        songs, seen = [], set()
        for item in items:
            length = seconds(item.get("RunTimeTicks"))
            recording = (item.get("Name", "").casefold(), artist_of(item))
            if not length or (length < SHORTEST and source != "song") or recording in seen:
                continue
            seen.add(recording)
            songs.append([item["Id"], min(length, LONGEST), artist_of(item)])
            if source == "vibe" and len(songs) >= data.get("size", DEFAULT_SONGS):
                break
        if len(songs) < (MIN_SONGS if source == "vibe" else 1):
            raise HTTPException(422, {
                "song": "That song can't be found, or Jellyfin doesn't know its length.",
                "playlist": "That playlist has no songs that can go on air.",
                "vibe": f"Only {len(songs)} songs match that sound; a station needs at least "
                        f"{MIN_SONGS}. Try other words or another library.",
            }[source])
        return songs

    async def _vibe(self, identity, data, library):
        size = data.get("size", DEFAULT_SONGS)
        try:
            pairs = await self.provider.vibe(data["query"], min(1000, max(200, size * 5)),
                                             data.get("steering", []))
        except ProviderUnavailable:
            if not self.provider.configured:
                raise HTTPException(503, "Stations from a sound need AudioMuse to be set "
                                    "up. A playlist or a single song works without it.") from None
            raise HTTPException(503, "Stations from a sound need AudioMuse's vibe search, "
                                "which isn't available right now") from None
        score = {key(i): s for i, s in pairs}
        items = await self.jellyfin.hydrate(identity, [i for i, _ in pairs], library)
        known = [score[key(i["Id"])] for i in items if score.get(key(i["Id"])) is not None]
        if known:
            floor = max(known) * KEEP_RATIO
            strong = [i for i in items if (score.get(key(i["Id"])) or 0) >= floor]
            # Too few strong matches: keep the next best, a station needs a rotation.
            rest = [i for i in items if (score.get(key(i["Id"])) or 0) < floor]
            items = strong + rest[:max(0, MIN_SONGS * 2 - len(strong))]
        return items

    async def create(self, identity, data):
        songs = await self._pick(identity, data)
        station_id = uuid.uuid4().hex
        stamp = self.clock()
        with self.catalogue.db() as db:
            db.execute("INSERT INTO fm_stations VALUES (?, ?, ?, ?, ?)",
                       (station_id, json.dumps(data), json.dumps(songs), stamp, stamp))
        return self._describe(self._row(station_id), admin=True)

    async def update(self, identity, station_id, data):
        """Change a station. New songs or a new order: the song on air plays to its end and
        what follows it is planned again."""
        row = self._row(station_id)
        old = json.loads(row["data"])
        songs = json.loads(row["songs"])
        if any(old.get(k) != data.get(k) for k in SOURCE_FIELDS):
            songs = await self._pick(identity, data)
            self._replan(station_id)
        elif old.get("order") != data.get("order"):
            self._replan(station_id)
        with self.catalogue.db() as db:
            db.execute("UPDATE fm_stations SET data=?, songs=?, updated=? WHERE id=?",
                       (json.dumps(data), json.dumps(songs), self.clock(), station_id))
        return self._describe(self._row(station_id), admin=True)

    async def refresh(self, identity, station_id):
        """Read the station's songs again: a playlist's changes, new songs for a sound,
        removed ones gone."""
        data = json.loads(self._row(station_id)["data"])
        songs = await self._pick(identity, data)
        self._replan(station_id)
        with self.catalogue.db() as db:
            db.execute("UPDATE fm_stations SET songs=?, updated=? WHERE id=?",
                       (json.dumps(songs), self.clock(), station_id))
        return self._describe(self._row(station_id), admin=True)

    def delete(self, station_id):
        self._row(station_id)
        with self.catalogue.db() as db:
            db.execute("DELETE FROM fm_stations WHERE id=?", (station_id,))
            db.execute("DELETE FROM fm_log WHERE station_id=?", (station_id,))

    def _replan(self, station_id):
        """Keep the song on air; forget what was planned after it."""
        with self.catalogue.db() as db:
            db.execute("DELETE FROM fm_log WHERE station_id=? AND start>?",
                       (station_id, self.clock()))

    # ------------------------------------------------------------------ the clock

    def _next_song(self, songs, log, order):
        """In order: the song after the last one (a random one to begin with). Shuffled: a
        song not heard lately, and not by the artist just played when there's a choice."""
        if order == "in_order":
            ids = [key(s[0]) for s in songs]
            last = key(log[-1][1]) if log else None
            at = ids.index(last) + 1 if last in ids else self.rng.randrange(len(songs))
            return songs[at % len(songs)]
        recent = {key(e[1]) for e in log[-max(1, len(songs) * 2 // 3):]}
        last_artist = next((s[2] for s in songs if log and key(s[0]) == key(log[-1][1])), None)
        fresh = [s for s in songs if key(s[0]) not in recent] or songs
        varied = [s for s in fresh if not last_artist or s[2] != last_artist] or fresh
        return self.rng.choice(varied)

    def schedule(self, station_id):
        """What is on air now and next: [(start, item_id, seconds)], the first one playing."""
        row = self._row(station_id)
        songs = json.loads(row["songs"])
        order = json.loads(row["data"]).get("order", "shuffle")
        now = self.clock()
        with self.catalogue.db() as db:
            db.execute("DELETE FROM fm_log WHERE station_id=? AND start+seconds<?",
                       (station_id, now - KEEP_SECONDS))
            log = [tuple(r) for r in db.execute(
                "SELECT start, item_id, seconds FROM fm_log WHERE station_id=? ORDER BY start",
                (station_id,))]
            added = []
            if not log or log[-1][0] + log[-1][2] <= now:
                # Off air since it was last asked about: back on air in the middle of a song.
                song = self._next_song(songs, [] if order == "in_order" else log, order)
                entry = (now - self.rng.uniform(0, song[1] * 0.85), song[0], song[1])
                log.append(entry)
                added.append(entry)
            while sum(1 for e in log if e[0] + e[2] > now) < AHEAD + 1:
                song = self._next_song(songs, log, order)
                entry = (log[-1][0] + log[-1][2], song[0], song[1])
                log.append(entry)
                added.append(entry)
            db.executemany("INSERT OR REPLACE INTO fm_log VALUES (?, ?, ?, ?)",
                           [(station_id, *e) for e in added])
        return [e for e in log if e[0] + e[2] > now]

    async def on_air(self, identity, station_id, ahead=AHEAD):
        """The station as this listener hears it, or None if they can't play any song it
        has planned.

        Each song comes as `{item, start, seconds}` with `start` in milliseconds of server
        time; `server_time` lets a device correct its own clock. A song this listener can't
        play is left out: `now` is then the first one they can, and its `start` is still to
        come."""
        async with self.locks.setdefault(station_id, asyncio.Lock()):
            entries = self.schedule(station_id)
        # The whole plan is looked at whatever `ahead` is, so a station doesn't come and go
        # from a listener's list with each song they can't see.
        items = await self.jellyfin.hydrate(identity, [e[1] for e in entries])
        visible = {key(i["Id"]): i for i in items}
        heard = [{"item": visible[key(e[1])], "start": int(e[0] * 1000), "seconds": e[2]}
                 for e in entries if key(e[1]) in visible]
        if not heard:
            return None  # not in a library this listener can see
        station = self._describe(self._row(station_id))
        station["now"], station["next"] = heard[0], heard[1:ahead + 1]
        station["server_time"] = int(self.clock() * 1000)
        return station

    async def listing(self, identity):
        """Every station this listener can hear, with what's on air now and next."""
        found = []
        for row in self._rows():
            station = await self.on_air(identity, row["id"], ahead=1)
            if station:
                found.append(station)
        return {"stations": found, "server_time": int(self.clock() * 1000)}
