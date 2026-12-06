"""MĒDU FM: stations that are always on air, like FM radio.

An administrator sets a station up on the dashboard from any mix of sources: sounds ("late
night jazz", found with AudioMuse's vibe search), Jellyfin playlists, artists, genres and
albums, and single songs (one song alone plays on a loop), shuffled or in order. Its songs are
all of them together, each song once. The server reads its
songs and plays them on its own clock: the station keeps running whether anyone listens or
not. The songs are read again every so often (`refresh_hours`), so a station follows its
playlists and the library, and a station from a sound doesn't play the same songs for ever.
Tuning in gives you what is on air right now, part way through a song, and every listener
hears the same song at the same moment. There is no skipping or seeking.

The server streams nothing itself. It keeps each station's playout log (song, start time,
length). A device plays the current song from the position the clock gives and moves on to
the next one when it ends. The log is extended only when someone asks. A station that nobody
has asked about for a while doesn't wait where it stopped: it comes back on air part way
through a random song, as if it had been playing all along.
"""
import asyncio
import json
import logging
import math
import random
import time
import uuid

from fastapi import HTTPException

from .audiomuse import ProviderUnavailable
from .jellyfin import key, valid_id

logger = logging.getLogger(__name__)

# Songs on a station from a sound: like an FM station's rotation, a few hours of music.
DEFAULT_SONGS, MIN_SONGS, MAX_SONGS = 40, 5, 200
# Tracks shorter than this (intros, skits) don't go on air from a sound or a playlist; longer
# ones are cut off here.
SHORTEST, LONGEST = 30.0, 24 * 60 * 60.0
# How many songs ahead the log is planned, and how long played entries are kept.
AHEAD = 4
KEEP_SECONDS = 6 * 3600
# A match below this share of the best score is a different sound (as vibe search).
KEEP_RATIO = 0.6
# Sources made of picks in Jellyfin: the item types a pick may be, the filter that finds its
# songs (None: read another way), and its name in messages.
LISTS = {
    "playlist": ({"Playlist"}, None, "playlist"),
    "artist": ({"MusicArtist"}, "ArtistIds", "artist"),
    "genre": ({"MusicGenre", "Genre"}, "GenreIds", "genre"),
    "album": ({"MusicAlbum"}, "AlbumIds", "album"),
    "song": ({"Audio"}, None, "song"),
}
# The most songs one source of artists, genres or albums brings (as a sound), and the most a
# station has. With more to choose from, a random sample goes on air, a new one each time
# the songs are read.
MAX_STATION_SONGS = 1000
# How often a station's songs are read again unless its settings say otherwise (0: never).
# Single songs have nothing to read again.
DEFAULT_REFRESH_HOURS = 24
# After a refresh that failed, the next try waits this long, twice as long each time.
RETRY_SECONDS, RETRY_LONGEST = 15 * 60, 6 * 3600


def seconds(ticks):
    try:
        return max(0.0, float(ticks or 0) / 10_000_000)
    except (TypeError, ValueError):
        return 0.0


def artist_of(item):
    return " / ".join(item.get("Artists") or [item.get("AlbumArtist") or ""]).casefold()


def settings_of(data):
    """A station's settings as stored, with what older versions stored differently made
    new: they had one source (`source` with `query`, `playlist_id` or `item_id`) and no
    `refresh_hours`."""
    data = dict(data)
    if "sources" not in data:
        kind = data.get("source", "vibe")
        if kind == "vibe":
            only = {"type": "vibe", "query": data.get("query", ""),
                    "steering": data.get("steering", []),
                    "size": data.get("size", DEFAULT_SONGS)}
        else:
            pick = data.get("playlist_id" if kind == "playlist" else "item_id")
            only = {"type": kind, "ids": [pick] if pick else []}
        data["sources"] = [only]
    if all(source["type"] == "song" for source in data["sources"]):
        data["refresh_hours"] = 0
    elif data.get("refresh_hours") is None:
        data["refresh_hours"] = DEFAULT_REFRESH_HOURS
    return data


def a(word):
    return ("an " if word[0] in "aeiou" else "a ") + word


def named(source):
    """A source in a message about it."""
    if source["type"] == "vibe":
        return f'The sound "{source["query"]}"'
    return f"The {LISTS[source['type']][2]}s"


def retry_after(failures):
    return min(RETRY_LONGEST, RETRY_SECONDS * 2 ** max(0, failures - 1))


def next_refresh(data, state, read):
    """When the station's songs are due to be read again (Unix seconds), or None if never."""
    if not data["refresh_hours"]:
        return None
    due = read + data["refresh_hours"] * 3600
    if state.get("failures"):
        retry = state.get("tried", 0) + retry_after(state["failures"])
        # Nothing could be read: not before the retry. Some sources could: the retry, for
        # the ones that couldn't, if it comes first.
        due = max(due, retry) if read < state.get("tried", 0) else min(due, retry)
    return due


def parts_of(row):
    """What each source of a station brought when it was last read: [{songs: [[item_id,
    seconds, artist, title]], names: [{id, name}]}], one for each source. None for a
    station of several sources that has none stored (there is no such station)."""
    parts = json.loads(row["state"]).get("parts")
    sources = settings_of(json.loads(row["data"]))["sources"]
    if parts and len(parts) == len(sources):
        return parts
    if len(sources) == 1:  # stored before stations had several sources
        return [{"songs": [[*song, ""] for song in json.loads(row["songs"])], "names": []}]
    return None


def _dial(frequency):
    """Where a station sorts: by its frequency as a number, those without one last."""
    try:
        number = float(str(frequency or "").strip())
    except ValueError:
        return (1, 0.0)
    return (0, number) if math.isfinite(number) else (1, 0.0)


class FM:
    def __init__(self, catalogue, jellyfin, provider):
        self.catalogue, self.jellyfin, self.provider = catalogue, jellyfin, provider
        self.locks = {}
        self.reading = {}     # station -> lock: its songs are read by one caller at a time
        self.refreshing = {}  # station -> the task reading its songs again by itself
        # The administrator seen last, in memory only: refreshes run as them, as "Read songs
        # again" does, whoever's request finds the station due.
        self.admin = None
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
            if "state" not in {c["name"] for c in db.execute("PRAGMA table_info(fm_stations)")}:
                # state: {read, parts, tried, failures, error}: when the songs were last
                # read, what each source brought then (see parts_of), and the last refresh
                # that failed, if the one before this moment did.
                db.execute("ALTER TABLE fm_stations ADD COLUMN state TEXT NOT NULL DEFAULT '{}'")

    # ------------------------------------------------------------------ stations

    def _rows(self):
        with self.catalogue.db() as db:
            rows = db.execute("SELECT * FROM fm_stations ORDER BY created").fetchall()
        # Up the dial: by frequency, then those without a number, as they were made.
        return sorted(rows, key=lambda row: _dial(json.loads(row["data"]).get("frequency")))

    def _row(self, station_id):
        with self.catalogue.db() as db:
            row = db.execute("SELECT * FROM fm_stations WHERE id=?", (station_id,)).fetchone()
        if not row:
            raise HTTPException(404, "No such station")
        return row

    @staticmethod
    def _describe(row, admin=False):
        data = settings_of(json.loads(row["data"]))
        songs = json.loads(row["songs"])
        kinds = {source["type"] for source in data["sources"]}
        out = {"id": row["id"], "name": data["name"], "frequency": data.get("frequency", ""),
               "description": data.get("description", ""),
               # What it is made from: one kind of source, or a "mix" of several.
               "source": kinds.pop() if len(kinds) == 1 else "mix",
               "order": data.get("order", "shuffle"),
               "library_id": data.get("library_id") or "", "songs": len(songs),
               "seconds": round(sum(s[1] for s in songs))}
        if admin:
            state = json.loads(row["state"])
            parts = parts_of(row) or [{"songs": [], "names": []} for _ in data["sources"]]
            read = state.get("read", row["updated"])
            due = next_refresh(data, state, read)
            out.update({
                # Each source with what its picks are called and how many songs it brought.
                "sources": [{**source, "picks": part["names"], "songs": len(part["songs"])}
                            for source, part in zip(data["sources"], parts)],
                "refresh_hours": data["refresh_hours"],
                "updated": int(row["updated"] * 1000), "read": int(read * 1000),
                "next_refresh": int(due * 1000) if due is not None else None,
                "refresh_error": state.get("error", "") if state.get("failures") else "",
                "refresh_failed": int(state["tried"] * 1000) if state.get("failures") else None,
            })
        return out

    def stations(self, admin=False):
        return [self._describe(row, admin) for row in self._rows()]

    def admin_list(self, identity):
        """Every station with its settings, for the dashboard."""
        rows = self._rows()
        self.keep_fresh(identity, rows)
        return {"stations": [self._describe(row, admin=True) for row in rows],
                "server_time": int(self.clock() * 1000)}

    async def _pick(self, identity, data, vary=False, old=None):
        """What each source of the station brings (see parts_of), read with the admin's
        account, so only songs Jellyfin knows (with their lengths) go on air, and the
        sources that couldn't be read. `vary`: reading again, a sound brings other songs
        that match. `old`: what the sources brought last time; one that can't be read now
        keeps that, unless none can be read."""
        self._seen(identity)
        data = settings_of(data)
        library = data.get("library_id") or None
        parts, failed = [], []
        for n, source in enumerate(data["sources"]):
            try:
                parts.append(await self._source(identity, source, library, vary))
            except HTTPException as error:
                if not old or not isinstance(error.detail, str):
                    raise
                parts.append(old[n])
                failed.append((source, error))
        if failed and len(failed) == len(parts):
            raise failed[0][1]
        return parts, [f"{named(source)}: {error.detail}" for source, error in failed]

    def _songs(self, parts):
        """The station's songs, [[item_id, seconds, artist]]: every source's, in the order
        of the sources, each song once."""
        songs, seen = [], set()
        for part in parts:
            for item_id, length, artist, title in part["songs"]:
                recording = (title, artist) if title else key(item_id)
                if key(item_id) in seen or recording in seen:
                    continue
                seen.update((key(item_id), recording))
                songs.append([item_id, length, artist])
        if not songs:
            raise HTTPException(422, "Nothing there can go on air.")
        return self._sample(songs, MAX_STATION_SONGS)

    def _sample(self, songs, most):
        """Too many: a random sample (still in their order), not always the first ones."""
        if len(songs) <= most:
            return songs
        return [songs[i] for i in sorted(self.rng.sample(range(len(songs)), most))]

    async def _source(self, identity, source, library, vary):
        """One source's songs and what its picks are called (as parts_of)."""
        kind, names = source["type"], []
        if kind == "vibe":
            items = await self._vibe(identity, source, library, vary)
            most = source.get("size", DEFAULT_SONGS)
        else:
            names, items = await self._listed(identity, source, library)
            most = MAX_SONGS if LISTS[kind][1] else MAX_STATION_SONGS
        songs, seen = [], set()
        for item in items:
            length = seconds(item.get("RunTimeTicks"))
            recording = (item.get("Name", "").casefold(), artist_of(item))
            if not length or (length < SHORTEST and kind != "song") or recording in seen:
                continue
            seen.add(recording)
            songs.append([item["Id"], min(length, LONGEST), recording[1], recording[0]])
            if kind == "vibe" and len(songs) >= most:
                break
        if len(songs) < (MIN_SONGS if kind == "vibe" else 1):
            raise HTTPException(422, {
                "song": "That song can't be found, or Jellyfin doesn't know its length.",
                "playlist": "Those playlists have no songs that can go on air.",
                "artist": "Those artists have no songs that can go on air.",
                "genre": "Those genres have no songs that can go on air.",
                "album": "Those albums have no songs that can go on air.",
                "vibe": f"Only {len(songs)} songs match that sound; it takes at least "
                        f"{MIN_SONGS}. Try other words or another library.",
            }[kind])
        return {"songs": self._sample(songs, most), "names": names}

    async def _listed(self, identity, source, library):
        """What the picks of a source (playlists, artists, genres, albums or single songs)
        are called, and their songs."""
        kinds, by, word = LISTS[source["type"]]
        names, items, ids = [], [], []
        if word == "song":  # themselves, from whatever library
            items = await self.jellyfin.hydrate(identity, source["ids"])
            return [{"id": i["Id"], "name": " · ".join(filter(None, [
                i.get("Name"), ", ".join(i.get("Artists") or [])]))} for i in items], items
        for pick in source["ids"]:
            try:
                found = await self.jellyfin.item(identity, pick)
            except HTTPException as error:
                if error.status_code != 404:
                    raise
                raise HTTPException(404, f"One {word} of this station can't be found in "
                                    "Jellyfin. It may have been removed: pick again.") from None
            if found.get("Type") and found["Type"] not in kinds:
                raise HTTPException(422, f"\"{found.get('Name', pick)}\" is not {a(word)}.")
            names.append({"id": pick, "name": found.get("Name") or ""})
            if by is None:
                page = await self.jellyfin.request(
                    "GET", f"/Playlists/{valid_id(pick)}/Items", identity,
                    params={"UserId": identity.user_id})
                ids += [i["Id"] for i in page.get("Items", []) if i.get("Id")]
                continue
            # An album in its own order. Of an artist or a genre, which can be thousands of
            # songs, a random lot: more than the source brings, as some won't do.
            order = "ParentIndexNumber,IndexNumber,SortName" if word == "album" else "Random"
            page = await self.jellyfin.items(
                identity, **{by: valid_id(pick)}, SortBy=order, Limit=MAX_SONGS * 2,
                **({"ParentId": valid_id(library)} if library else {}))
            items += page.get("Items", [])
        if by is None:
            ids = list(dict.fromkeys(ids))
            if len(ids) > MAX_STATION_SONGS:  # hydrate() reads no more than this
                ids = self._sample(ids, MAX_STATION_SONGS)
            items = await self.jellyfin.hydrate(identity, ids, library)
        return names, items

    async def _vibe(self, identity, data, library, vary):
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
            if vary:
                # Read again: any of the songs with that sound, not the same best ones.
                self.rng.shuffle(strong)
            # Too few strong matches: keep the next best, a station needs a rotation.
            rest = [i for i in items if (score.get(key(i["Id"])) or 0) < floor]
            items = strong + rest[:max(0, MIN_SONGS * 2 - len(strong))]
        return items

    def _read(self, parts):
        """The state of a station whose songs have just been read."""
        return {"read": self.clock(), "parts": parts}

    async def create(self, identity, data):
        parts, _ = await self._pick(identity, data)
        songs = self._songs(parts)
        station_id = uuid.uuid4().hex
        stamp = self.clock()
        with self.catalogue.db() as db:
            db.execute("INSERT INTO fm_stations (id, data, songs, created, updated, state) "
                       "VALUES (?, ?, ?, ?, ?, ?)", (station_id, json.dumps(data),
                                                     json.dumps(songs), stamp, stamp,
                                                     json.dumps(self._read(parts))))
        return self._describe(self._row(station_id), admin=True)

    async def update(self, identity, station_id, data):
        """Change a station. New songs or a new order: the song on air plays to its end and
        what follows it is planned again."""
        async with self.reading.setdefault(station_id, asyncio.Lock()):
            row = self._row(station_id)
            old = settings_of(json.loads(row["data"]))
            new = settings_of(data)
            songs, state = json.loads(row["songs"]), row["state"]
            if any(old.get(k) != new.get(k) for k in ("sources", "library_id")):
                parts, _ = await self._pick(identity, data)
                songs = self._songs(parts)
                state = json.dumps(self._read(parts))
                self._replan(station_id)
            elif old.get("order") != data.get("order"):
                self._replan(station_id)
            with self.catalogue.db() as db:
                db.execute("UPDATE fm_stations SET data=?, songs=?, updated=?, state=? WHERE id=?",
                           (json.dumps(data), json.dumps(songs), self.clock(), state,
                            station_id))
            return self._describe(self._row(station_id), admin=True)

    async def refresh(self, identity, station_id):
        """Read the station's songs again: a playlist's changes, other songs for a sound,
        removed ones gone. The song on air plays to its end. A source that can't be read, or
        has too little left, keeps the songs it had, and the station remembers why. If none
        can be read this raises and the station is left as it was."""
        async with self.reading.setdefault(station_id, asyncio.Lock()):
            row = self._row(station_id)
            parts, failed = await self._pick(identity, json.loads(row["data"]), vary=True,
                                             old=parts_of(row))
            songs = self._songs(parts)
            state = self._read(parts)
            if failed:
                state.update(tried=state["read"], error=" ".join(failed),
                             failures=json.loads(row["state"]).get("failures", 0) + 1)
            self._replan(station_id)
            with self.catalogue.db() as db:
                db.execute("UPDATE fm_stations SET songs=?, updated=?, state=? WHERE id=?",
                           (json.dumps(songs), self.clock(), json.dumps(state), station_id))
            return self._describe(self._row(station_id), admin=True)

    # ------------------------------------------------------------------ refreshing by itself

    def _seen(self, identity):
        if identity.admin:
            self.admin = identity
        elif self.admin and identity.user_id == self.admin.user_id:
            self.admin = None  # no longer an administrator

    def keep_fresh(self, identity, rows=None):
        """Start reading again, in the background, the songs of every station that is due.
        Called when stations are asked about; the request itself never waits for it."""
        self._seen(identity)
        if not self.admin:
            return  # no administrator has been here since the server started
        now = self.clock()
        for row in self._rows() if rows is None else rows:
            if row["id"] in self.refreshing:
                continue  # already being read
            state = json.loads(row["state"])
            due = next_refresh(settings_of(json.loads(row["data"])), state,
                               state.get("read", row["updated"]))
            if due is not None and due <= now:
                self.refreshing[row["id"]] = asyncio.create_task(
                    self._refresh_itself(self.admin, row["id"]))

    async def _refresh_itself(self, identity, station_id):
        try:
            await self.refresh(identity, station_id)
        except Exception as error:  # the station keeps its songs; tried again later
            known = isinstance(error, HTTPException) and isinstance(error.detail, str)
            if not known:
                logger.exception("Could not refresh FM station %s", station_id)
            self._failed(station_id, error.detail if known else "The songs couldn't be read.")
        finally:
            self.refreshing.pop(station_id, None)

    def _failed(self, station_id, message):
        with self.catalogue.db() as db:
            row = db.execute("SELECT state FROM fm_stations WHERE id=?",
                             (station_id,)).fetchone()
            if not row:
                return  # deleted meanwhile
            state = json.loads(row["state"])
            state.update(tried=self.clock(), failures=state.get("failures", 0) + 1,
                         error=message)
            db.execute("UPDATE fm_stations SET state=? WHERE id=?",
                       (json.dumps(state), station_id))

    async def settle(self):
        """Wait for the refreshes under way (for tests)."""
        await asyncio.gather(*list(self.refreshing.values()), return_exceptions=True)

    async def close(self):
        tasks = list(self.refreshing.values())
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    def delete(self, station_id):
        self._row(station_id)
        task = self.refreshing.pop(station_id, None)
        if task:
            task.cancel()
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

    async def on_air(self, identity, station_id, ahead=AHEAD, refresh=True):
        """The station as this listener hears it, or None if they can't play any song it
        has planned.

        Each song comes as `{item, start, seconds}` with `start` in milliseconds of server
        time; `server_time` lets a device correct its own clock. A song this listener can't
        play is left out: `now` is then the first one they can, and its `start` is still to
        come."""
        if refresh:
            self.keep_fresh(identity, [self._row(station_id)])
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
        rows = self._rows()
        self.keep_fresh(identity, rows)
        for row in rows:
            station = await self.on_air(identity, row["id"], ahead=1, refresh=False)
            if station:
                found.append(station)
        return {"stations": found, "server_time": int(self.clock() * 1000)}
