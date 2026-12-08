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
from .breaks import ads_of, rj_of
from .jellyfin import key, valid_id
from .rj import LINK_KINDS, title_of

logger = logging.getLogger(__name__)

# Songs on a station from a sound: like an FM station's rotation, a few hours of music.
DEFAULT_SONGS, MIN_SONGS, MAX_SONGS = 40, 5, 200
# Tracks shorter than this (intros, skits) don't go on air from a sound or a playlist; longer
# ones are cut off here.
SHORTEST, LONGEST = 30.0, 24 * 60 * 60.0
# How many songs ahead the log is planned, and how long played entries are kept.
AHEAD = 4
# A change "now" takes effect this many seconds on, so every device tuned in has heard of it
# and plays what comes next from its start. Talking over a song needs a little longer: the
# mix is made in that time.
NOW_LEAD, OVER_LEAD = 4.0, 9.0
# What plays within the next minute is settled: the studio can't change it (devices have
# it loaded, and a change that close is heard as a jolt). Something can be played OVER
# what is on air instead, starting this long after it is asked for: time for every device
# tuned in to hear of it and load it, so they all start it together.
LOCK_SECONDS, OVER_START = 60.0, 5.0
# A station with breaks is planned at least this far ahead, so its rundown (songs, links,
# ads) can be shown on the dashboard as it will really air.
PLAN_SECONDS = 3600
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
# Songs that sound like others: how many of them are asked for similar songs (a random lot,
# a new one each time the songs are read).
LIKE_SEEDS = 8


def seconds(ticks):
    try:
        return max(0.0, float(ticks or 0) / 10_000_000)
    except (TypeError, ValueError):
        return 0.0


def slot_of(length, crossfade):
    """How long a song holds the air on a station that crossfades: its last `crossfade`
    seconds play under the start of what follows, so that starts as much sooner. A song
    too short for it is played whole."""
    return length - crossfade if crossfade and length >= max(30, 4 * crossfade) else length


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
    if source["type"] == "like":
        return f"Songs that sound like the {LISTS[source['of']][2]}s"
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
    devices = None  # the device list (set by the app): who is tuned in, and re-tuning them

    def __init__(self, catalogue, jellyfin, provider, breaks=None):
        self.catalogue, self.jellyfin, self.provider = catalogue, jellyfin, provider
        self.breaks = breaks  # the RJ's links and the ads (see breaks.py), if set up
        self._share_ads()
        self.recommendations = None  # for songs that sound like others; set by the app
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
                "rj": {k: v for k, v in rj_of(data).items() if k != "hosts"},
                "ads": ads_of(data),
                "crossfade": data.get("crossfade") or 0,
                "talk_fade": data.get("talk_fade"),
                "talk_over": data.get("talk_over") or 0,
                "talk_under": data.get("talk_under") or 35,
            })
        return out

    def stations(self, admin=False):
        return [self._describe(row, admin) for row in self._rows()]

    def admin_list(self, identity):
        """Every station with its settings, for the dashboard."""
        rows = self._rows()
        self.keep_fresh(identity, rows)
        stations = [self._describe(row, admin=True) for row in rows]
        for station in stations:
            station["listeners"] = (self.devices.fm_listeners(station["id"])
                                    if self.devices else 0)
        return {"stations": stations, "server_time": int(self.clock() * 1000)}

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
        elif kind == "like":
            names, items = await self._like(identity, source, library)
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
            if kind in ("vibe", "like") and len(songs) >= most:
                break
        if len(songs) < (MIN_SONGS if kind in ("vibe", "like") else 1):
            raise HTTPException(422, {
                "song": "That song can't be found, or Jellyfin doesn't know its length.",
                "playlist": "Those playlists have no songs that can go on air.",
                "artist": "Those artists have no songs that can go on air.",
                "genre": "Those genres have no songs that can go on air.",
                "album": "Those albums have no songs that can go on air.",
                "vibe": f"Only {len(songs)} songs match that sound; it takes at least "
                        f"{MIN_SONGS}. Try other words or another library.",
                "like": f"Only {len(songs)} songs sound like those; it takes at least "
                        f"{MIN_SONGS}. Pick more, or another library.",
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

    async def _like(self, identity, source, library):
        """Songs that sound like the songs of some picks (songs, playlists, artists, albums,
        genres): a random lot of those songs are each asked for similar ones (AudioMuse,
        else MĒDU's own analysis, else Jellyfin's instant mix), and the songs similar to
        the most of them come first. With `include`, the picks' own songs are mixed in."""
        if not self.recommendations:
            raise HTTPException(503, "Songs that sound like others aren't available here")
        names, seeds = await self._listed(identity, {"type": source["of"],
                                                     "ids": source["ids"]}, library)
        seeds = [i for i in seeds if i.get("Id") and i.get("Type", "Audio") == "Audio"]
        if not seeds:
            raise HTTPException(422, "Those picks have no songs to sound like.")
        size = source.get("size", DEFAULT_SONGS)
        chosen = self.rng.sample(seeds, min(LIKE_SEEDS, len(seeds)))
        votes, found = {}, {}
        for seed in chosen:
            try:
                result = await self.recommendations.similar(
                    identity, seed["Id"], limit=max(20, size), library_id=library,
                    record_exposure=False)
            except HTTPException:
                continue
            for rank, item in enumerate(result.get("items", [])):
                found.setdefault(key(item["Id"]), item)
                votes[key(item["Id"])] = votes.get(key(item["Id"]), 0) + 1 / (1 + rank / 10)
        mine = {key(i["Id"]) for i in seeds}
        ranked = sorted((i for k, i in found.items() if k not in mine),
                        key=lambda i: -votes[key(i["Id"])])
        if source.get("include"):
            own = self.rng.sample(seeds, min(len(seeds), max(1, size // 3)))
            ranked = [x for pair in zip(own, ranked) for x in pair] + ranked[len(own):] \
                + own[len(ranked):]
        return names, ranked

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

    def _dial_free(self, data, station_id=None):
        """Two stations can't be on one frequency."""
        mine = _dial(data.get("frequency"))
        if mine[0]:
            return
        for row in self._rows():
            other = json.loads(row["data"])
            if row["id"] != station_id and _dial(other.get("frequency")) == mine:
                raise HTTPException(409, f"{data['frequency']} is already "
                                    f"{other.get('name') or 'another station'}'s frequency: "
                                    "pick another.")

    async def create(self, identity, data):
        self._dial_free(data)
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
            if _dial(old.get("frequency")) != _dial(new.get("frequency")):
                self._dial_free(data, station_id)
            songs, state = json.loads(row["songs"]), row["state"]
            if any(old.get(k) != new.get(k) for k in ("sources", "library_id")):
                parts, _ = await self._pick(identity, data)
                songs = self._songs(parts)
                state = json.dumps(self._read(parts))
                self._replan(station_id)
            elif any(old.get(k) != new.get(k) for k in ("order", "rj", "ads", "crossfade", "talk_fade", "talk_over")):
                self._replan(station_id)  # its breaks are planned again too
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
        """Wait for the refreshes under way, and the breaks being made (for tests)."""
        await asyncio.gather(*list(self.refreshing.values()), return_exceptions=True)
        if self.breaks:
            await self.breaks.settle()

    async def close(self):
        tasks = list(self.refreshing.values())
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        if self.breaks:
            await self.breaks.close()

    def delete(self, station_id):
        self._row(station_id)
        task = self.refreshing.pop(station_id, None)
        if task:
            task.cancel()
        with self.catalogue.db() as db:
            db.execute("DELETE FROM fm_stations WHERE id=?", (station_id,))
            db.execute("DELETE FROM fm_log WHERE station_id=?", (station_id,))
            if self.breaks:
                self.breaks.forget(db, station_id)
        if self.breaks:
            self.breaks.delete_station_ads(station_id)

    def _replan(self, station_id):
        """Keep the song on air; forget what was planned after it."""
        with self.catalogue.db() as db:
            db.execute("DELETE FROM fm_log WHERE station_id=? AND start>?",
                       (station_id, self.clock()))
            if self.breaks:
                self.breaks.forget(db, station_id, after=self.clock())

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
        """What is on air now and next: [(start, item_id, seconds)], the first one playing.
        A station with an RJ or ads has breaks between its songs (see breaks.py): entries
        whose item is a break's id."""
        row = self._row(station_id)
        songs = json.loads(row["songs"])
        data = settings_of(json.loads(row["data"]))
        order = data.get("order", "shuffle")
        rj, ads = rj_of(data), ads_of(data)
        fade, talk_over = data.get("crossfade") or 0, data.get("talk_over") or 0
        breaks = self.breaks
        now = self.clock()
        with self.catalogue.db() as db:
            db.execute("DELETE FROM fm_log WHERE station_id=? AND start+seconds<?",
                       (station_id, now - KEEP_SECONDS))
            if breaks:
                breaks.forget(db, station_id, before=now - KEEP_SECONDS)
            kinds = breaks.ids(db, station_id) if breaks else {}
            talk = bool(breaks and rj["enabled"] and breaks.can_talk(rj))
            adverts = bool(breaks and ads["enabled"])
            log = [tuple(r) for r in db.execute(
                "SELECT start, item_id, seconds FROM fm_log WHERE station_id=? ORDER BY start",
                (station_id,))]

            def played():
                return [e for e in log if key(e[1]) not in kinds]

            def since(kind):
                """The songs since the last break of `kind` (all of them if none)."""
                run = []
                for entry in reversed(log):
                    if kinds.get(key(entry[1])) == kind:
                        break
                    if key(entry[1]) not in kinds:
                        run.append(entry[1])
                return run[::-1]

            added = []

            def add(entry):
                log.append(entry)
                added.append(entry)

            if not log or log[-1][0] + log[-1][2] <= now:
                # Off air since it was last asked about: back on air in the middle of a song.
                song = self._next_song(songs, [] if order == "in_order" else played(), order)
                add((now - self.rng.uniform(0, song[1] * 0.85), song[0],
                     slot_of(song[1], fade)))
            horizon = now + (PLAN_SECONDS if talk or adverts else 0)
            whole = (None, 0)  # the song planned last, at its full length
            segment_fade = data.get("talk_fade")  # a song's end under anything but a song

            def tail(into):
                """The song planned just now ends under what follows for `into` seconds
                (None: as songs crossfade), unless it is about to play."""
                last = log[-1]
                if (into is not None and into != fade and added and added[-1] is last
                        and last[1] == whole[0] and last[0] > now + LOCK_SECONDS):
                    log[-1] = added[-1] = (last[0], last[1], slot_of(whole[1], into))

            while (sum(1 for e in played() if e[0] + e[2] > now) < AHEAD + 1
                   or log[-1][0] + log[-1][2] < horizon):
                song = self._next_song(songs, played(), order)
                if adverts and len(since("ad")) >= ads["every"]:
                    recent = breaks.recent_ads(db, station_id)
                    spots = breaks.plan_ads(db, station_id, log[-1][0] + log[-1][2], ads,
                                            recent)
                    if spots:
                        tail(segment_fade)
                    for ad_id, length in spots:
                        kinds[ad_id] = "ad"
                        add((log[-1][0] + log[-1][2], ad_id, length))
                if talk and len(since("link")) >= rj["every"]:
                    link_id, length, kind = breaks.plan_link(
                        db, station_id, log[-1][0] + log[-1][2], rj, since("link"), song[0],
                        breaks.last_kind(db, station_id))
                    kinds[link_id] = "link"
                    own = (rj.get("mix") or {}).get(kind, {})
                    # The song before it fades out under its start, for as long as this kind
                    # of link has it (else as the station crossfades): that song, if it was
                    # planned just now and isn't about to play, gives up that much of its end.
                    into = own.get("fade")
                    tail(segment_fade if into is None else into)
                    # The hosts' last words go over the start of the song: it starts sooner,
                    # by as much as this kind of link is let (else as the station has it).
                    over = own.get("over")
                    over = talk_over if over is None else over
                    add((log[-1][0] + log[-1][2], link_id,
                         length - over if over and length >= over + 4 else length))
                add((log[-1][0] + log[-1][2], song[0], slot_of(song[1], fade)))
                whole = song
            db.executemany("INSERT OR REPLACE INTO fm_log VALUES (?, ?, ?, ?)",
                           [(station_id, *e) for e in added])
        return [e for e in log if e[0] + e[2] > now]

    async def on_air(self, identity, station_id, ahead=AHEAD, refresh=True, listed=False):
        """The station as this listener hears it, or None if they can't play any song it
        has planned.

        Each song comes as `{item, start, seconds}` with `start` in milliseconds of server
        time; `server_time` lets a device correct its own clock. A song this listener can't
        play is left out: `now` is then the first one they can, and its `start` is still to
        come.

        `listed`: the station is only being listed (an app's FM page, the dashboard), not
        tuned in to. Its links and ads are then made only if some device is tuned to it, so
        a station nobody hears costs no speech."""
        if refresh:
            self.keep_fresh(identity, [self._row(station_id)])
        async with self.locks.setdefault(station_id, asyncio.Lock()):
            entries = self.schedule(station_id)
        row = self._row(station_id)
        data = settings_of(json.loads(row["data"]))
        breaks = self.breaks
        heard = not listed or bool(self.devices and self.devices.fm_listeners(station_id))
        if breaks and heard:
            breaks.make_links(identity, station_id, data)
            breaks.refresh_ads()
        songs = [e[1] for e in entries if not (breaks and breaks.is_break(e[1]))]
        # The whole plan is looked at whatever `ahead` is, so a station doesn't come and go
        # from a listener's list with each song they can't see.
        items = await self.jellyfin.hydrate(identity, songs)
        visible = {key(i["Id"]): i for i in items}
        if breaks:
            for entry in entries:
                if breaks.is_break(entry[1]):
                    visible[key(entry[1])] = breaks.item(entry[1], data)
        heard = [{"item": visible[key(e[1])], "start": int(e[0] * 1000), "seconds": e[2]}
                 for e in entries if key(e[1]) in visible]
        # The mix: an item whose slot is shorter than its sound (see `schedule`) goes on
        # playing under the start of what follows, which is told for how long (`fade`). A
        # song's end fades out: under another song fading in, or under the hosts, an ad or a
        # jingle starting at full level (`cut_in`). The hosts' end stays at full level over
        # the start of the song, which plays at `under` of its level until they finish.
        fade = data.get("crossfade") or 0
        mix = (data.get("rj") or {}).get("mix") or {}
        if (fade or data.get("talk_over") or data.get("talk_fade")
                or any(m.get("over") or m.get("fade") for m in mix.values())):
            lengths = {key(s[0]): s[1] for s in json.loads(row["songs"])}
            spoken = breaks.link_lengths(station_id) if breaks else {}
            link_kind = breaks.link_mix(station_id) if breaks else {}
            starts = {int(e[0] * 1000): n for n, e in enumerate(entries)}
            for item in heard[1:]:
                n = starts[item["start"]]
                before = entries[n - 1]
                talk = key(before[1]) in spoken
                whole = spoken.get(key(before[1])) if talk else lengths.get(key(before[1]))
                # The hosts' tail is whatever their slot was cut by when it was planned.
                # (As for a song: its slot is its length less what fades under what follows.)
                tail = round(whole - before[2], 3) if whole else 0
                if not whole or not 0.5 <= tail <= 15.05:
                    continue
                item["fade"] = float(tail)
                if talk:
                    under = mix.get(link_kind.get(key(before[1])), {}).get("under")
                    item["under"] = (under or data.get("talk_under") or 35) / 100
                elif breaks and breaks.is_break(entries[n][1]):
                    item["cut_in"] = True
        if not any(key(e[1]) in visible for e in entries if e[1] in songs):
            return None  # not in a library this listener can see
        station = self._describe(row)
        station["now"], station["next"] = heard[0], heard[1:ahead + 1]
        station["server_time"] = int(self.clock() * 1000)
        station["over"] = [{k: o[k] for k in ("id", "start", "seconds", "duck", "name")}
                           for o in breaks.overs(station_id, self.clock())] if breaks else []
        return station

    async def rundown(self, identity, station_id):
        """The station's schedule as it will air, for the dashboard: every song, link and ad
        from the one on air to the end of the plan (an hour or more with breaks), with
        their times."""
        async with self.locks.setdefault(station_id, asyncio.Lock()):
            entries = self.schedule(station_id)
            read = time.monotonic_ns()  # which of two rundowns is the newer
        breaks = self.breaks
        made = {b["id"]: b for b in breaks.describe(station_id, self.clock())} if breaks else {}
        found = {key(i["Id"]): i for i in await self.jellyfin.hydrate(
            identity, [e[1] for e in entries if key(e[1]) not in made])}
        rows = []
        fixed = self.clock() + LOCK_SECONDS
        # How the entries overlap (as `on_air` tells the apps): an entry whose slot is
        # shorter than its sound plays on under the start of the next for `fade` seconds;
        # `fade_from` says what that is: a "song" fading out, or the hosts' "talk" going on.
        station_row = self._row(station_id)
        lengths = {key(s[0]): s[1] for s in json.loads(station_row["songs"])}
        spoken = breaks.link_lengths(station_id) if breaks else {}
        before = None
        for start, item_id, length in entries:
            row = {"start": int(start * 1000), "seconds": length, "id": item_id,
                   "locked": start < fixed}
            if before:
                talk = key(before[1]) in spoken
                whole = spoken.get(key(before[1])) if talk else lengths.get(key(before[1]))
                tail = round(whole - before[2], 3) if whole else 0
                if 0.5 <= tail <= 15.05:
                    row.update(fade=tail, fade_from="talk" if talk else "song")
            before = (start, item_id, length)
            info = made.get(key(item_id))
            if info:
                row.update(type=info["kind"], status=info["status"], text=info["text"],
                           error=info["error"], progress=info["progress"])
                if info["kind"] == "link":
                    row.update(kind=info["link"], label="Your words" if info["link"] == "say"
                               else LINK_KINDS.get(info["link"], ("",))[0])
                else:
                    item = breaks.item(item_id, {})
                    row.update(title=item["Name"])
                    if info["kind"] == "song":
                        row.update(artist=", ".join(item.get("Artists") or []), album="",
                                   resumed=True)
            else:
                item = found.get(key(item_id)) or {}
                row.update(type="song",
                           title=title_of(item) if item else "(not visible to you)",
                           artist=", ".join(item.get("Artists") or []),
                           album=item.get("Album") or "")
            rows.append(row)
        station = self._describe(self._row(station_id), admin=True)
        return {"station": station, "entries": rows, "server_time": int(self.clock() * 1000),
                "read": read, "lock_seconds": LOCK_SECONDS,
                "over": breaks.overs(station_id, self.clock()) if breaks else [],
                "listeners": self.devices.fm_listeners(station_id) if self.devices else 0}

    async def pulse(self, station_id):
        """What a studio page shows that can change, cheaply (no Jellyfin): compared from
        second to second to know when to send the page something new."""
        async with self.locks.setdefault(station_id, asyncio.Lock()):
            entries = self.schedule(station_id)
        breaks = self.breaks
        made = breaks.describe(station_id, self.clock()) if breaks else []
        return ([(round(e[0], 1), e[1], round(e[2], 1)) for e in entries],
                [(b["id"], b["status"], b["text"], b["error"], (b["progress"] or {}).get("stage"))
                 for b in made],
                self.devices.fm_listeners(station_id) if self.devices else 0,
                [o["id"] for o in breaks.overs(station_id, self.clock())] if breaks else [])

    # ------------------------------------------------------------------ the studio

    def _share_ads(self):
        """Ads used to belong to one station. They are made on their own now and any
        station can play them: each old one joins the library, and its station goes on
        playing it (it is added to the ads the station picked)."""
        with self.catalogue.db() as db:
            try:
                owned = db.execute("SELECT id, station_id FROM fm_ads WHERE station_id!=''"
                                   ).fetchall()
            except Exception:  # no ads table: nothing to move
                return
            for ad_id, station_id in owned:
                row = db.execute("SELECT data FROM fm_stations WHERE id=?",
                                 (station_id,)).fetchone()
                if row:
                    data = json.loads(row[0])
                    ads = data.setdefault("ads", {})
                    ads["ids"] = list(dict.fromkeys([*(ads.get("ids") or []), ad_id]))
                    db.execute("UPDATE fm_stations SET data=? WHERE id=?",
                               (json.dumps(data), station_id))
                db.execute("UPDATE fm_ads SET station_id='' WHERE id=?", (ad_id,))

    def spoken_by(self, station_id, speaker="", text=""):
        """The station's settings with `speaker` as its host: "rj:<id>" (one of the RJs
        made in the dashboard) or "voice:<id>" (a voice); "" for the station's own hosts.
        Lines of `text` that start with the name of another RJ or voice ("Zara: …") are
        spoken by them: they join as co-hosts. (settings, the speaker's name)."""
        station, name = self._speaker(station_id, speaker)
        ai = self.breaks.ai
        rj = rj_of(station)
        known = {h["name"].casefold() for h in rj["hosts"]}
        library = {r["name"].casefold(): {"name": r["name"], "voice_id": r.get("voice_id"),
                                          "persona": r.get("persona", "")}
                   for r in ai.settings().get("rjs", [])}
        for voice in ai.settings()["voices"]:
            if not voice.get("draft") and voice.get("ready"):
                library.setdefault(voice["name"].casefold(), {
                    "name": voice["name"], "voice_id": voice["id"], "persona": ""})
        extra, named = [], []
        for line in text.splitlines():
            who = line.partition(":")[0].strip().casefold() if ":" in line else ""
            if who and who not in known and who in library and library[who]["voice_id"]:
                known.add(who)
                extra.append(library[who])
            if who in known and who not in named:
                named.append(who)
        if named:  # who is heard, by their names as they are written
            spelled = {h["name"].casefold(): h["name"] for h in [*rj["hosts"], *extra]}
            name = ", ".join(spelled[who] for who in named)
        if extra:
            cohosts = [*(station.get("rj") or {}).get("cohosts", []), *extra]
            station = {**station, "rj": {**(station.get("rj") or {}), "enabled": True,
                                         "cohosts": cohosts}}
        return station, name

    def _speaker(self, station_id, speaker):
        station = settings_of(json.loads(self._row(station_id)["data"]))
        kind, _, ref = (speaker or "").partition(":")
        if not kind:
            return station, rj_of(station)["name"] or "The hosts"
        ai = self.breaks.ai
        if kind == "rj":
            rj = next((r for r in ai.settings().get("rjs", []) if r["id"] == ref), None)
            if not rj:
                raise HTTPException(404, "That RJ is gone.")
            as_host = {k: rj.get(k) for k in ("name", "voice_id", "persona", "style", "language")
                       if rj.get(k)}
        else:
            voice = ai.voice(ref)
            if not voice or voice.get("draft"):
                raise HTTPException(404, "That voice is gone.")
            as_host = {"name": voice["name"], "voice_id": ref,
                       "language": voice.get("language") or "English"}
        return ({**station, "rj": {**(station.get("rj") or {}), **as_host, "enabled": True,
                                   "cohosts": []}}, as_host["name"])

    async def talk(self, station_id, text, speaker=""):
        """Have someone say `text`, and keep it among the station's talks to put on air."""
        if not self.breaks:
            raise HTTPException(503, "The studio isn't available on this server")
        if not text.strip():
            raise HTTPException(422, "Write what to say.")
        station, name = self.spoken_by(station_id, speaker, text)
        return await self.breaks.make_talk(station_id, station, text.strip(), speaker, name)

    async def _play_over(self, identity, station_id, what, ref, text, duck):
        """Play something over what is on air, which carries on underneath at `duck`
        percent of its level: an "ad" (`ref` its id), a "jingle" (`ref` which one, or any)
        or words for the hosts to "say" (`text`). The schedule doesn't change: the devices
        tuned in are told, and each plays it on top, all starting at the same moment."""
        breaks = self.breaks
        spoken = None
        if what == "say":
            if not text.strip():
                raise HTTPException(422, "Write what the hosts should say.")
            station = settings_of(json.loads(self._row(station_id)["data"]))
            spoken = await breaks.speak_plain(station, text.strip())
        elif what not in ("ad", "jingle", "talk"):
            raise HTTPException(422, "An ad, a jingle or words can be played over the station.")
        async with self.locks.setdefault(station_id, asyncio.Lock()):
            now = self.clock()
            with self.catalogue.db() as db:
                if breaks.overs(station_id, now, db):
                    raise HTTPException(409, "Something is already playing over the station: "
                                        "wait for it to finish.")
                if what == "say":
                    new_id, _ = breaks.air_words(db, station_id, spoken)
                    name = "Announcement"
                elif what == "talk":
                    new_id, _ = breaks.air_talk(db, station_id, ref)
                    name = "Announcement"
                elif what == "ad":
                    new_id, _ = breaks.air_ad(db, station_id, ref or "")
                    name = json.loads(db.execute("SELECT data FROM fm_breaks WHERE id=?",
                                                 (new_id,)).fetchone()[0]).get("name") or "Ad"
                else:
                    new_id, _ = breaks.air_jingle(
                        db, station_id, int(ref) if str(ref or "").isdigit() else None)
                    name = "Jingle"
                breaks.air_over(db, station_id, new_id, now + OVER_START,
                                max(0, min(100, duck)) / 100, name)
        if self.devices:
            self.devices.retune(station_id)
        return await self.rundown(identity, station_id)

    async def studio(self, identity, station_id, action, item=None, start=None, by=0,
                     what=None, ref=None, text="", when="next", duck=30, after=60):
        """Change what the station plays, live. Everyone tuned in follows.

        What plays within the next minute (`LOCK_SECONDS`) is settled and can't be changed.
        `skip`: the item on air ends a minute from now. `remove`: an upcoming entry (`item`,
        `start` in ms) goes. `move`: it moves `by` places (-1 up, 1 down). `play`: put
        `what` on the schedule at the first place past the minute: an "ad" (`ref` its id),
        a "jingle" (`ref` which one, or any), a "song" (`ref` its Jellyfin id) or "say"
        (`text` for the hosts to say). `over`: play an "ad", a "jingle" or words to "say"
        over what is on air, in a few seconds, the station at `duck` percent of its level
        underneath. Returns the new rundown."""
        breaks = self.breaks
        if not breaks:
            raise HTTPException(503, "The studio isn't available on this server")
        if action == "over":
            return await self._play_over(identity, station_id, what, ref, text, duck)
        if when != "next":
            raise HTTPException(422, "Nothing changes within the next minute: play it over "
                                "what is on air, or put it next.")
        song_length = None
        if action == "play" and what == "song":
            found = await self.jellyfin.hydrate(identity, [ref or ""])
            song_length = seconds(found[0].get("RunTimeTicks")) if found else None
            if not song_length:
                raise HTTPException(404, "That song can't be found, or has no length.")
            song_length = min(song_length, LONGEST)
        spoken = None
        if action == "play" and what == "say":
            if not text.strip():
                raise HTTPException(422, "Write what the hosts should say.")
            station = settings_of(json.loads(self._row(station_id)["data"]))
            # Spoken first (some seconds), so it is ready when it goes on air.
            spoken = await breaks.speak(identity, station_id, station, text.strip())
        async with self.locks.setdefault(station_id, asyncio.Lock()):
            entries = self.schedule(station_id)
            now = self.clock()
            data = settings_of(json.loads(self._row(station_id)["data"]))
            current, rest = entries[0], list(entries[1:])
            dropped = []
            # The entries that start within the minute: they stay as they are.
            fixed = sum(1 for e in rest if e[0] < now + LOCK_SECONDS)
            settled = HTTPException(409, "That plays within the next minute: it "
                                    "can't be changed any more.")
            with self.catalogue.db() as db:
                kinds = breaks.ids(db, station_id)

                def find():
                    for n, entry in enumerate(rest):
                        if key(entry[1]) == key(item or "") and (
                                start is None or abs(entry[0] * 1000 - start) < 1500):
                            return n
                    raise HTTPException(404, "That isn't on the schedule any more.")

                if action == "skip":
                    # The item on air ends `after` seconds from now (the one way to change
                    # what plays within the minute: for when something must come off).
                    if current[0] + current[2] <= now + after + 1:
                        raise HTTPException(409, "It ends by then anyway.")
                    current = (current[0], current[1], now + after - current[0])
                elif action == "remove":
                    n = find()
                    if n < fixed:
                        raise settled
                    gone = rest.pop(n)
                    if key(gone[1]) in kinds:
                        dropped.append(gone[1])
                elif action == "move":
                    n = find()
                    to = max(fixed, min(len(rest) - 1, n + (by or 0)))
                    if n < fixed:
                        raise settled
                    rest.insert(to, rest.pop(n))
                elif action == "play":
                    if what == "ad":
                        new_id, length = breaks.air_ad(db, station_id, ref or "")
                    elif what == "jingle":
                        new_id, length = breaks.air_jingle(
                            db, station_id, int(ref) if str(ref or "").isdigit() else None)
                    elif what == "say":
                        new_id, length = breaks.air_words(db, station_id, spoken)
                    elif what == "talk":
                        new_id, length = breaks.air_talk(db, station_id, ref)
                    elif what == "song":
                        new_id, length = ref, song_length
                    else:
                        raise HTTPException(422, "Play an ad, a jingle, a song or words.")
                    # At the first place past the minute.
                    rest.insert(fixed, (0.0, new_id, length))
                else:
                    raise HTTPException(422, "Unknown studio action")
                # Everything after the item on air, back to back from its end.
                at = current[0] + current[2]
                timed = [current]
                for _, item_id, length in rest:
                    timed.append((at, item_id, length))
                    at += length
                db.execute("DELETE FROM fm_log WHERE station_id=? AND start>=?",
                           (station_id, entries[0][0] - 0.001))
                db.executemany("INSERT OR REPLACE INTO fm_log VALUES (?, ?, ?, ?)",
                               [(station_id, *e) for e in timed])
                breaks.drop(db, dropped)
                breaks.retime(db, station_id, timed, now)
        breaks.make_links(identity, station_id, data)
        if self.devices:
            self.devices.retune(station_id)
        return await self.rundown(identity, station_id)

    async def sample(self, identity, station_id, kind=None):
        """A link for the station written and spoken now, about the song on air and the next
        one, to hear how its RJ sounds. Nothing goes on air."""
        if not self.breaks:
            raise HTTPException(503, "The RJ isn't available on this server")
        async with self.locks.setdefault(station_id, asyncio.Lock()):
            entries = self.schedule(station_id)
        data = settings_of(json.loads(self._row(station_id)["data"]))
        rj = rj_of(data)
        songs = [e[1] for e in entries if not self.breaks.is_break(e[1])]
        kind = kind or self.breaks.next_kind(rj, None)
        name = f"samples/{uuid.uuid4().hex}.mp3"
        text, _ = await self.breaks.link(identity, data, {
            "kind": kind, "before": songs[:1], "after": songs[1] if len(songs) > 1 else None},
            float(rj["seconds"]), name, station_id)
        return {"text": text, "kind": kind,
                "audio": f"/backend/v1/admin/fm/{name}"}

    async def listing(self, identity):
        """Every station this listener can hear, with what's on air now and next."""
        found = []
        rows = self._rows()
        self.keep_fresh(identity, rows)
        for row in rows:
            station = await self.on_air(identity, row["id"], ahead=1, refresh=False, listed=True)
            if station:
                found.append(station)
        return {"stations": found, "server_time": int(self.clock() * 1000)}
